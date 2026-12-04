# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

import logging
from datetime import timedelta

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

#: A failed call is retried automatically at most this many times.
REST_MAX_RETRIES = 3
#: Rows processed per cron run / purged per batch.
REST_RETRY_BATCH = 50
REST_CLEANUP_BATCH = 5000


class ProductRestApiLog(models.Model):
    """Audit trail of every REST call made by (or to) Odoo for a product.

    Rows are created by the sync engine with ``sudo()``; end users can only read them
    (see ``security/ir.model.access.csv``) so the trail cannot be tampered with.
    """
    _name = 'product.rest.api.log'
    _description = 'Product REST API Transaction Log'
    _order = 'create_date desc, id desc'

    product_tmpl_id = fields.Many2one(
        'product.template', string='Product', ondelete='set null', index=True,
        help="Cleared (set null) when the product is deleted; the audit row is kept.")
    product_name = fields.Char(string='Product Name', required=True)
    company_id = fields.Many2one(
        'res.company', string='Company', default=lambda self: self.env.company, index=True)
    direction = fields.Selection(
        [('outbound', 'Outbound (Odoo → API)'), ('inbound', 'Inbound (API → Odoo)')],
        string='Direction', default='outbound', required=True, index=True)
    method = fields.Selection(
        [('POST', 'POST (Create)'), ('GET', 'GET (Read)'),
         ('PUT', 'PUT (Update)'), ('DELETE', 'DELETE (Delete)')],
        string='HTTP Method', required=True, index=True)
    endpoint_url = fields.Char(string='Endpoint URL', required=True)
    external_id = fields.Char(string='External API ID', index=True)
    request_payload = fields.Text(string='Request JSON Payload', readonly=True)
    response_status = fields.Integer(
        string='HTTP Status Code', readonly=True, help="0 means no HTTP answer (network error / timeout).")
    response_body = fields.Text(string='Response JSON Body', readonly=True)
    duration_ms = fields.Float(string='Latency (ms)', digits=(12, 1), readonly=True)
    state = fields.Selection(
        [('pending', 'Pending'), ('success', 'Success'),
         ('failed', 'Failed'), ('retried', 'Retried')],
        string='Status', default='pending', required=True, index=True,
        help="Retried: this failed call was superseded by a newer attempt (manual retry, "
             "retry queue or self-healing).")
    error_message = fields.Text(string='Error Details', readonly=True)
    retry_count = fields.Integer(
        string='Retry Attempts', default=0, readonly=True,
        help="Number of automatic/manual retries that led to this row (stops at %s)." % REST_MAX_RETRIES)
    create_date = fields.Datetime(string='Timestamp', readonly=True, index=True)

    # ------------------------------------------------------------------
    # Display
    # ------------------------------------------------------------------
    @api.depends('method', 'product_name', 'response_status')
    def _compute_display_name(self):
        for log in self:
            log.display_name = '%s %s [%s]' % (log.method or '', log.product_name or '', log.response_status)

    # ------------------------------------------------------------------
    # Retry
    # ------------------------------------------------------------------
    def action_retry(self):
        """Re-run the failed call of the selected log rows.

        The original row is flagged ``retried`` *before* the new attempt, so it can never be picked up a
        second time; the new attempt writes its own row and inherits ``retry_count + 1``. A POST is never
        re-sent for a product that already owns an External ID (that would create a duplicate remote record).
        """
        retried = skipped = 0
        for log in self.filtered(lambda log: log.state == 'failed' and log.direction == 'outbound'):
            product = log.product_tmpl_id
            if not product or not product.exists() or not product.rest_sync_enabled:
                skipped += 1
                continue
            log.sudo().write({'state': 'retried'})
            attempt = product.with_context(rest_retry_count=log.retry_count + 1)
            if log.method in ('POST', 'PUT'):
                if product.rest_external_id and log.method == 'POST':
                    skipped += 1            # already registered meanwhile: nothing to re-send
                    continue
                if product.rest_external_id:
                    attempt.action_rest_update_product()
                else:
                    attempt.action_rest_create_product()
            elif log.method == 'GET':
                if product.rest_external_id:
                    attempt.action_rest_fetch_product()
                else:
                    skipped += 1
                    continue
            elif log.method == 'DELETE':
                if product.rest_external_id:
                    attempt.action_rest_delete_product()
                else:
                    skipped += 1            # nothing left to delete remotely
                    continue
            retried += 1
        if not retried and not skipped:
            return self._notify(_('Nothing to Retry'), _('Only failed outbound calls can be retried.'), 'warning')
        return self._notify(
            _('Retry Finished'),
            _('%(done)s call(s) re-sent, %(skipped)s skipped (product paused, deleted or already synced).',
              done=retried, skipped=skipped),
            'success' if retried else 'warning')

    @api.model
    def _notify(self, title, message, notif_type='info', sticky=False):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'title': title, 'message': message, 'type': notif_type, 'sticky': sticky},
        }

    @api.model
    def _process_retry_queue(self):
        """Cron: retry failed outbound POST/PUT/DELETE calls (max ``REST_MAX_RETRIES`` per call chain).

        At most one retry per product and per run, each isolated in a savepoint so a crash on one
        product cannot block the others. Also applies the log retention policy.
        """
        failed = self.search([
            ('state', '=', 'failed'),
            ('direction', '=', 'outbound'),
            ('method', '!=', 'GET'),            # pulls are re-run by the auto-pull cron anyway
            ('retry_count', '<', REST_MAX_RETRIES),
            ('product_tmpl_id', '!=', False),
            ('product_tmpl_id.rest_sync_enabled', '=', True),
        ], order='id asc', limit=REST_RETRY_BATCH)
        seen = set()
        for log in failed:
            if log.product_tmpl_id.id in seen:
                continue
            seen.add(log.product_tmpl_id.id)
            try:
                with self.env.cr.savepoint():
                    log.action_retry()
            except Exception:  # noqa: BLE001 - one bad product must not stop the queue
                _logger.exception("REST retry failed for log %s (product %s)", log.id, log.product_tmpl_id.id)
        self._cleanup_old_logs()
        return True

    # ------------------------------------------------------------------
    # Retention
    # ------------------------------------------------------------------
    @api.model
    def _cleanup_old_logs(self, days=None):
        """Delete audit rows older than the retention period (0 = keep forever). Returns the count."""
        if days is None:
            raw = self.env['ir.config_parameter'].sudo().get_param('product_rest_api.log_retention_days', '30')
            try:
                days = int(raw)
            except (TypeError, ValueError):
                days = 30
        if days <= 0:
            return 0
        limit_date = fields.Datetime.now() - timedelta(days=days)
        deleted = 0
        for _i in range(100):                   # bounded: 100 x 5000 rows per call
            batch = self.sudo().search([('create_date', '<', limit_date)], limit=REST_CLEANUP_BATCH)
            if not batch:
                break
            deleted += len(batch)
            batch.unlink()
        if deleted:
            _logger.info("Product REST API: purged %s log row(s) older than %s day(s).", deleted, days)
        return deleted
