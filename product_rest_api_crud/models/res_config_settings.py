# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

import logging
import secrets
import time
from urllib.parse import urlparse

import requests

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from .product_template import REST_DEFAULT_URL, REST_MIN_INBOUND_TOKEN_LENGTH

_logger = logging.getLogger(__name__)


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    product_rest_api_url = fields.Char(
        string='REST API Base URL', config_parameter='product_rest_api.url', default=REST_DEFAULT_URL,
        help="Collection endpoint of the external API (http:// or https://).")
    product_rest_api_key = fields.Char(
        string='Outbound API Key / Bearer Token', config_parameter='product_rest_api.key',
        help="Credential of the EXTERNAL API. Sent as 'Authorization: Bearer <key>' with every outbound call "
             "and never accepted by Odoo's own inbound endpoints.")
    product_rest_inbound_token_set = fields.Boolean(
        string='Inbound API Token', compute='_compute_product_rest_inbound_token_set',
        help="Secret that callers must send as 'Authorization: Bearer <token>' to Odoo's own endpoints "
             "/api/v1/products. It is never sent to the external API and never shown in this form: use "
             "Generate / Show Token. While none is configured, inbound write requests are refused.")
    product_rest_inbound_token_display = fields.Char(
        string='Inbound API Token Value', compute='_compute_product_rest_inbound_token_display', readonly=True,
        help="Only used by the token dialog (Show / Copy Token); it is not part of the Settings form.")
    product_rest_timeout = fields.Integer(
        string='Request Timeout (seconds)', config_parameter='product_rest_api.timeout', default=15)
    product_rest_auto_create = fields.Boolean(
        string='Auto-Create (POST) on Product Create', config_parameter='product_rest_api.auto_create')
    product_rest_auto_write = fields.Boolean(
        string='Auto-Update (PUT) on Product Edit', config_parameter='product_rest_api.auto_write')
    product_rest_auto_unlink = fields.Boolean(
        string='Auto-Delete (DELETE) on Product Delete', config_parameter='product_rest_api.auto_unlink')
    product_rest_auto_pull = fields.Boolean(
        string='Auto-Pull (GET) every 15 minutes', config_parameter='product_rest_api.auto_pull')
    product_rest_log_retention_days = fields.Integer(
        string='Keep API Logs (days)', config_parameter='product_rest_api.log_retention_days', default=30,
        help="Older audit rows are purged by the retry-queue cron. 0 keeps them forever.")

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------
    @api.model
    def _rest_validate_url(self, url):
        parsed = urlparse((url or '').strip())
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValidationError(_('The REST API Base URL must start with http:// or https:// and contain a host name.'))
        return url.strip().rstrip('/')

    @api.constrains('product_rest_api_url')
    def _check_product_rest_api_url(self):
        for settings in self.filtered('product_rest_api_url'):
            self._rest_validate_url(settings.product_rest_api_url)

    @api.depends('company_id')      # without a dependency Odoo keeps the initial False on every page load
    @api.depends_context('uid')
    def _compute_product_rest_inbound_token_set(self):
        configured = self._rest_current_inbound_token() != ''
        for settings in self:
            settings.product_rest_inbound_token_set = configured

    @api.depends('company_id')      # without a dependency Odoo keeps the initial False on every page load
    @api.depends_context('uid')
    def _compute_product_rest_inbound_token_display(self):
        token = self._rest_current_inbound_token()
        for settings in self:
            settings.product_rest_inbound_token_display = token

    @api.model
    def _rest_current_inbound_token(self):
        token = (self.env['ir.config_parameter'].sudo().get_param('product_rest_api.inbound_token') or '').strip()
        return token if len(token) >= REST_MIN_INBOUND_TOKEN_LENGTH else ''

    # ------------------------------------------------------------------
    # Persist the on-screen values before a button runs
    # ------------------------------------------------------------------
    def _persist_current_settings(self):
        """Store the values currently shown in the form so a button never works with stale settings.

        Users often tick a box / edit the URL and press a button without clicking Save first.
        The inbound token is deliberately NOT handled here (nor by the form): it only changes through
        the Generate / Clear buttons, so a stale form can never overwrite it.
        """
        self.ensure_one()
        icp = self.env['ir.config_parameter'].sudo()
        url = self._rest_validate_url(self.product_rest_api_url or REST_DEFAULT_URL)
        icp.set_param('product_rest_api.url', url)
        icp.set_param('product_rest_api.key', (self.product_rest_api_key or '').strip())   # '' clears the key
        icp.set_param('product_rest_api.timeout', str(min(max(int(self.product_rest_timeout or 15), 5), 120)))
        icp.set_param('product_rest_api.log_retention_days', str(max(int(self.product_rest_log_retention_days or 0), 0)))
        for name in ('auto_create', 'auto_write', 'auto_unlink', 'auto_pull'):
            icp.set_param('product_rest_api.%s' % name, str(bool(self['product_rest_%s' % name])))
        return icp

    def _rest_toast(self, title, message, notif_type='info', sticky=False):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'title': title, 'message': message, 'type': notif_type, 'sticky': sticky},
        }

    def _rest_token_dialog(self, title):
        """Dialog showing the token with a Copy button.

        It is a view of this very ``res.config.settings`` record, so it needs no extra model, no access
        rights and no groups: only administrators can open the Settings in the first place.
        """
        view = self.env.ref('product_rest_api_crud.res_config_settings_view_form_product_rest_token_dialog')
        return {
            'type': 'ir.actions.act_window',
            'name': title,
            'res_model': 'res.config.settings',
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(view.id, 'form')],
            'target': 'new',
        }

    def action_token_dialog_done(self):
        """Close the token dialog and refresh the settings page."""
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_generate_inbound_token(self):
        """Create a strong random inbound token, store it and show it in a dialog with a Copy button."""
        self.ensure_one()
        self._persist_current_settings()
        token = secrets.token_urlsafe(32)
        self.env['ir.config_parameter'].sudo().set_param('product_rest_api.inbound_token', token)
        return self._rest_token_dialog(_('New Inbound API Token'))

    def action_show_inbound_token(self):
        """Show the configured inbound token (administrators only) so it can be copied again."""
        self.ensure_one()
        token = self._rest_current_inbound_token()
        if not token:
            return self._rest_toast(
                _('No Inbound Token'), _('Press "Generate Token" to create one.'), 'warning')
        return self._rest_token_dialog(_('Inbound API Token'))

    def action_clear_inbound_token(self):
        """Remove the token: inbound write requests are refused again."""
        self.ensure_one()
        self.env['ir.config_parameter'].sudo().set_param('product_rest_api.inbound_token', '')
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------
    def action_test_rest_connection(self):
        """Live GET on the base URL: green toast with latency or red toast with the reason."""
        self.ensure_one()
        self._persist_current_settings()
        cfg = self.env['product.template']._get_rest_api_config()
        headers = {'Accept': 'application/json'}
        if cfg['api_key']:
            headers['Authorization'] = 'Bearer %s' % cfg['api_key']
        started = time.monotonic()
        try:
            response = requests.get(cfg['base_url'], headers=headers, timeout=cfg['timeout'])
        except requests.exceptions.RequestException as exc:
            return self._rest_toast(_('Connection Failed'), str(exc), 'danger', True)
        latency = round((time.monotonic() - started) * 1000)
        if response.ok:
            return self._rest_toast(
                _('Connection Successful'),
                _('HTTP %(code)s from %(url)s in %(ms)s ms.', code=response.status_code, url=cfg['base_url'], ms=latency),
                'success')
        return self._rest_toast(
            _('Connection Failed'),
            _('HTTP %(code)s from %(url)s: %(body)s', code=response.status_code, url=cfg['base_url'],
              body=(response.text or '')[:200]),
            'danger', True)

    def action_sync_all_unsynced_products(self):
        self.ensure_one()
        self._persist_current_settings()
        return self.env['product.template'].action_sync_all_unsynced_products()

    def action_pull_all_synced_products(self):
        self.ensure_one()
        self._persist_current_settings()
        return self.env['product.template'].action_pull_all_synced_products()

    def action_open_local_rest_api_products(self):
        self.ensure_one()
        return self.env['product.template'].action_open_local_all_synced_url()

    def action_open_external_rest_api_products(self):
        self.ensure_one()
        self._persist_current_settings()
        return self.env['product.template'].action_open_external_all_synced_url()

    def action_clear_old_rest_logs(self):
        self.ensure_one()
        icp = self._persist_current_settings()
        days = int(icp.get_param('product_rest_api.log_retention_days', '30'))
        if days <= 0:
            return self._rest_toast(
                _('Nothing Purged'), _('Retention is 0: logs are kept forever.'), 'info')
        deleted = self.env['product.rest.api.log']._cleanup_old_logs(days=days)
        return self._rest_toast(
            _('API Logs Cleared'), _('%(n)s log row(s) older than %(d)s day(s) deleted.', n=deleted, d=days),
            'success')
