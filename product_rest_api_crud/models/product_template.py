# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

import json
import logging
import math
import time
from urllib.parse import quote, urlencode

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare

_logger = logging.getLogger(__name__)

REST_DEFAULT_URL = 'https://api.restful-api.dev/objects'
#: An inbound token shorter than this is ignored (inbound writes stay disabled): weak secrets fail closed.
REST_MIN_INBOUND_TOKEN_LENGTH = 16
#: Ids per batched GET (?id=..&id=..) when pulling.
REST_PULL_BATCH_SIZE = 20
#: Hard cap of products registered per "Sync All" click (keeps the request below the server time limit).
REST_BULK_PUSH_LIMIT = 100
#: Max ids put in the "View All on External API" URL.
REST_EXTERNAL_URL_LIMIT = 100

#: Technical/metadata fields: writing only these never triggers an API call.
_REST_METADATA_FIELDS = {
    'rest_external_id', 'rest_sync_enabled', 'rest_sync_status', 'rest_last_method',
    'rest_last_sync_date', 'rest_last_response', 'rest_error_message', 'rest_log_ids',
    'is_favorite', 'message_follower_ids', 'message_ids', 'activity_ids',
}
#: Business fields whose change must be pushed to the external API.
_REST_SYNCED_PAYLOAD_FIELDS = {
    'name', 'default_code', 'list_price', 'standard_price', 'type', 'categ_id', 'barcode', 'active',
}


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    # ------------------------------------------------------------------
    # Fields
    # ------------------------------------------------------------------
    rest_external_id = fields.Char(
        string='External API ID', copy=False, index=True, tracking=False,
        help="Identifier returned by the external REST API when the product was registered (POST).")
    rest_sync_enabled = fields.Boolean(
        string='Enable REST API Sync', default=True, copy=False,
        help="Uncheck to pause the synchronization of this product: no outbound call is made, "
             "it is hidden from /api/v1/products and every manual API action is blocked.")
    rest_sync_status = fields.Selection(
        [('not_synced', 'Not Synced'), ('success', 'Synced'),
         ('failed', 'Sync Failed'), ('deleted', 'Deleted on API')],
        string='REST API Status', default='not_synced', copy=False, readonly=True, index=True)
    rest_last_method = fields.Selection(
        [('POST', 'POST'), ('GET', 'GET'), ('PUT', 'PUT'), ('DELETE', 'DELETE')],
        string='Last HTTP Method', copy=False, readonly=True)
    rest_last_sync_date = fields.Datetime(string='Last Sync Date', copy=False, readonly=True)
    rest_last_response = fields.Text(
        string='Last External API JSON Response', copy=False, readonly=True,
        help="Last successful JSON snapshot exchanged with the API (also served by /api/v1/products).")
    rest_error_message = fields.Text(string='Last REST API Error', copy=False, readonly=True)
    rest_log_ids = fields.One2many('product.rest.api.log', 'product_tmpl_id', string='REST API Logs')
    rest_api_log_count = fields.Integer(string='API Logs', compute='_compute_rest_api_log_count')

    rest_auto_create = fields.Boolean(compute='_compute_rest_auto_flags')
    rest_auto_write = fields.Boolean(compute='_compute_rest_auto_flags')
    rest_auto_unlink = fields.Boolean(compute='_compute_rest_auto_flags')

    # ------------------------------------------------------------------
    # Computes / constraints
    # ------------------------------------------------------------------
    @api.depends('rest_log_ids')
    def _compute_rest_api_log_count(self):
        counts = {
            template.id: count
            for template, count in self.env['product.rest.api.log']._read_group(
                [('product_tmpl_id', 'in', self.ids)], ['product_tmpl_id'], ['__count'])
        }
        for template in self:
            template.rest_api_log_count = counts.get(template.id, 0)

    @api.depends_context('uid')
    def _compute_rest_auto_flags(self):
        """Expose the auto-sync switches to the form view (smart auto-hide of manual buttons)."""
        auto_create = self._rest_flag('auto_create')
        auto_write = self._rest_flag('auto_write')
        auto_unlink = self._rest_flag('auto_unlink')
        for template in self:
            template.rest_auto_create = auto_create
            template.rest_auto_write = auto_write
            template.rest_auto_unlink = auto_unlink

    @api.constrains('rest_external_id')
    def _check_rest_external_id_unique(self):
        """A remote record must map to exactly one product (otherwise pulls overwrite each other)."""
        for template in self.filtered('rest_external_id'):
            duplicate = self.sudo().with_context(active_test=False).search_count(
                [('rest_external_id', '=', template.rest_external_id), ('id', '!=', template.id)], limit=1)
            if duplicate:
                raise ValidationError(_(
                    'The External API ID "%s" is already linked to another product.', template.rest_external_id))

    # ------------------------------------------------------------------
    # Configuration helpers
    # ------------------------------------------------------------------
    @api.model
    def _rest_flag(self, name):
        """Boolean setting stored as 'True'/'False' in ir.config_parameter."""
        return self.env['ir.config_parameter'].sudo().get_param('product_rest_api.%s' % name, 'False') == 'True'

    @api.model
    def _get_rest_api_config(self):
        icp = self.env['ir.config_parameter'].sudo()
        try:
            timeout = min(max(int(icp.get_param('product_rest_api.timeout', '15')), 5), 120)
        except (TypeError, ValueError):
            timeout = 15
        return {
            'base_url': (icp.get_param('product_rest_api.url') or REST_DEFAULT_URL).strip().rstrip('/'),
            'api_key': (icp.get_param('product_rest_api.key') or '').strip(),
            'timeout': timeout,
        }

    @api.model
    def _rest_object_url(self, external_id, base_url=None):
        """URL of one remote object. The id is percent-encoded: it may come from a remote system."""
        base_url = base_url or self._get_rest_api_config()['base_url']
        return '%s/%s' % (base_url, quote(str(external_id), safe=''))

    # ------------------------------------------------------------------
    # Low level HTTP + parsing helpers
    # ------------------------------------------------------------------
    @api.model
    def _make_rest_request(self, method, endpoint_url, payload=None):
        """Single HTTP call. Returns ``(response, duration_ms)``; may raise RequestException."""
        cfg = self._get_rest_api_config()
        headers = {'Accept': 'application/json', 'Content-Type': 'application/json',
                   'User-Agent': 'Odoo-ProductRestApiCRUD/18.0'}
        if cfg['api_key']:
            headers['Authorization'] = 'Bearer %s' % cfg['api_key']
        started = time.monotonic()
        response = requests.request(
            method=method, url=endpoint_url,
            json=payload if method in ('POST', 'PUT') else None,
            headers=headers, timeout=cfg['timeout'])
        return response, round((time.monotonic() - started) * 1000.0, 1)

    @staticmethod
    def _rest_json(response):
        try:
            return response.json()
        except ValueError:
            return None

    @staticmethod
    def _format_response_text(response):
        """Pretty JSON when possible, raw text otherwise."""
        try:
            return json.dumps(response.json(), indent=2, ensure_ascii=False)
        except ValueError:
            return response.text or ''

    @staticmethod
    def _rest_to_float(raw):
        """Finite float or None (NaN / inf / garbage are rejected)."""
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _rest_to_bool(raw):
        if isinstance(raw, str):
            return raw.strip().lower() not in ('', '0', 'false', 'no', 'off', 'none', 'null')
        return bool(raw)

    def _prepare_rest_payload(self):
        """JSON body sent on POST / PUT."""
        self.ensure_one()
        return {
            'name': self.name or '',
            'data': {
                'sku': self.default_code or '',
                'list_price': self.list_price,
                'standard_price': self.standard_price,
                'type': self.type or '',
                'category': self.categ_id.display_name or '',
                'barcode': self.barcode or '',
                'active': bool(self.active),
                'odoo_id': self.id,
                'company': self.company_id.name or '',
            },
        }

    def _rest_notify(self, title, message, notif_type='info', sticky=False):
        """Standard client notification returned by buttons."""
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'title': title, 'message': message, 'type': notif_type, 'sticky': sticky},
        }

    def _send_auto_sync_bus_toast(self, title, message, notif_type='success', sticky=False):
        """Real-time browser toast for automatic (ORM hook) syncs."""
        partner = self.env.user.partner_id
        if partner:
            self.env['bus.bus']._sendone(partner, 'simple_notification', {
                'title': title, 'message': message, 'type': notif_type, 'sticky': sticky,
            })

    # ------------------------------------------------------------------
    # Audit log + metadata
    # ------------------------------------------------------------------
    def _log_rest_transaction(self, method, endpoint_url, payload=None, response=None, duration_ms=0.0,
                              error_message=None, external_id=None, status_code=None,
                              response_body_text=None, state=None, direction='outbound',
                              product_name=None, company_id=None):
        """Write one audit row (``sudo``: users can never forge or edit them).

        Works for a product that no longer exists (``product_name`` / ``company_id`` then come from the caller).
        """
        self.ensure_one()
        exists = bool(self.exists())
        if response is not None:
            status_code = response.status_code if status_code is None else status_code
            if response_body_text is None:
                response_body_text = self._format_response_text(response)
        status_code = status_code or 0
        if state is None:
            state = 'success' if 200 <= status_code < 300 and not error_message else 'failed'
        if payload is not None and not isinstance(payload, str):
            payload = json.dumps(payload, indent=2, ensure_ascii=False)
        return self.env['product.rest.api.log'].sudo().create({
            'product_tmpl_id': self.id if exists else False,
            'product_name': product_name or (self.name if exists else _('Deleted Product')),
            'company_id': company_id or (self.company_id.id if exists else False) or self.env.company.id,
            'direction': direction,
            'method': method,
            'endpoint_url': endpoint_url,
            'external_id': external_id or (self.rest_external_id if exists else False) or False,
            'request_payload': payload or False,
            'response_status': status_code,
            'response_body': response_body_text or False,
            'duration_ms': duration_ms or 0.0,
            'state': state,
            'error_message': error_message or False,
            'retry_count': self.env.context.get('rest_retry_count', 0),
        })

    def _rest_write_meta(self, status, method, response_text=None, error=None, **extra):
        """Persist the sync status columns (never triggers the outbound hooks)."""
        vals = {
            'rest_sync_status': status,
            'rest_last_method': method,
            'rest_last_sync_date': fields.Datetime.now(),
            'rest_error_message': error or False,
        }
        if response_text is not None:
            vals['rest_last_response'] = response_text
        vals.update(extra)
        self.with_context(skip_rest_sync=True).write(vals)

    def _rest_execute(self, method):
        """Run one outbound call for ONE product. Never raises for network/HTTP/JSON problems.

        Nothing is written here: the caller decides about the log row and the status columns.
        """
        self.ensure_one()
        cfg = self._get_rest_api_config()
        ext_id = self.rest_external_id
        payload = self._prepare_rest_payload() if method in ('POST', 'PUT') else None
        url = cfg['base_url'] if method == 'POST' else self._rest_object_url(ext_id, cfg['base_url'])
        res = {
            'method': method, 'url': url, 'payload': payload, 'ok': False, 'status_code': 0,
            'duration_ms': 0.0, 'error': None, 'data': None, 'formatted': '', 'external_id': ext_id,
        }
        try:
            response, duration = self._make_rest_request(method, url, payload=payload)
        except requests.exceptions.RequestException as exc:
            _logger.warning("REST %s %s failed: %s", method, url, exc)
            res['error'] = str(exc)
            return res
        res.update(
            status_code=response.status_code, duration_ms=duration, ok=response.ok,
            data=self._rest_json(response), formatted=self._format_response_text(response))
        if response.ok and method == 'POST':
            new_id = res['data'].get('id') if isinstance(res['data'], dict) else None
            if new_id in (None, ''):
                res['ok'] = False
                res['error'] = _("The API answered HTTP %s but its response contains no 'id', so the record "
                                 "cannot be tracked.", response.status_code)
            else:
                res['external_id'] = str(new_id)
        if not res['ok'] and not res['error']:
            res['error'] = 'HTTP %s: %s' % (response.status_code, (response.text or '')[:300])
        return res

    def _rest_log_result(self, res, state=None, error=None):
        return self._log_rest_transaction(
            res['method'], res['url'], payload=res['payload'], status_code=res['status_code'],
            response_body_text=res['formatted'], duration_ms=res['duration_ms'],
            error_message=res['error'] if error is None else error,
            external_id=res['external_id'], state=state)

    def _rest_lock_rows(self):
        """Serialize registrations (POST) of the same product.

        Two simultaneous "Create on API" clicks would both see no External ID and create two remote
        records. The lock is NOWAIT: the loser fails fast with a LockNotAvailable error that Odoo's RPC
        layer retries; on the retry it sees the new External ID and answers "Already Registered".
        """
        ids = tuple(i for i in self.ids if i)
        if ids:
            self.env.cr.execute(
                "SELECT id FROM product_template WHERE id IN %s FOR NO KEY UPDATE NOWAIT", [ids])
            self.invalidate_recordset(['rest_external_id', 'rest_sync_status'])

    def _rest_blocked(self):
        """Warning toast when the product is paused, else False."""
        self.ensure_one()
        if not self.rest_sync_enabled:
            return self._rest_notify(
                _('REST API Sync Disabled'),
                _('Sync is paused for "%s". Tick "Enable REST API Sync" to use the API.', self.name),
                'warning')
        return False

    def _rest_failure_title(self, res, label):
        if res['status_code']:
            return _('%s Failed (HTTP %s)', label, res['status_code'])
        return _('%s Connection Error', label)

    # ------------------------------------------------------------------
    # Outbound CRUD buttons
    # ------------------------------------------------------------------
    def action_rest_create_product(self):
        """POST: register the product on the external API."""
        self.ensure_one()
        blocked = self._rest_blocked()
        if blocked:
            return blocked
        self._rest_lock_rows()
        if self.rest_external_id:
            return self._rest_notify(
                _('Already Registered'),
                _('"%s" already has the External ID %s. Use Update (PUT) instead.',
                  self.name, self.rest_external_id), 'warning')
        res = self._rest_execute('POST')
        self._rest_log_result(res)
        if res['ok']:
            self._rest_write_meta('success', 'POST', res['formatted'], rest_external_id=res['external_id'])
            return self._rest_notify(
                _('POST (Create) Successful'),
                _('"%s" was registered on the API with ID %s (%s ms).',
                  self.name, res['external_id'], res['duration_ms']), 'success')
        self._rest_write_meta('failed', 'POST', error=res['error'])
        return self._rest_notify(self._rest_failure_title(res, _('POST (Create)')), res['error'], 'danger', True)

    def action_rest_fetch_product(self):
        """GET: pull the remote record into Odoo (no outbound loop)."""
        self.ensure_one()
        blocked = self._rest_blocked()
        if blocked:
            return blocked
        if not self.rest_external_id:
            return self._rest_notify(
                _('Missing External ID'), _('Create the product on the API (POST) first.'), 'warning')
        res = self._rest_execute('GET')
        error = res['error']
        changed = False
        if res['ok'] and not isinstance(res['data'], dict):
            error = _('Unexpected API response: a JSON object was expected.')
        elif res['ok']:
            try:
                with self.env.cr.savepoint():
                    changed = self._apply_remote_json_to_product(
                        res['data'], formatted_json=res['formatted'], method='GET')
            except (ValidationError, UserError) as exc:
                error = exc.args[0] if exc.args else str(exc)
        self._rest_log_result(res, state='success' if not error else 'failed', error=error)
        if not error:
            return self._rest_notify(
                _('GET (Pull) Successful'),
                _('"%(name)s" was %(what)s from the API (%(ms)s ms).', name=self.name,
                  what=_('updated') if changed else _('already up to date'), ms=res['duration_ms']), 'success')
        self._rest_write_meta('failed', 'GET', error=error)
        return self._rest_notify(self._rest_failure_title(res, _('GET (Pull)')), error, 'danger', True)

    def action_rest_update_product(self):
        """PUT: push the latest local data. HTTP 404 -> the remote record is gone: heal with POST."""
        self.ensure_one()
        blocked = self._rest_blocked()
        if blocked:
            return blocked
        if not self.rest_external_id:
            return self._rest_notify(
                _('Missing External ID'), _('Create the product on the API (POST) first.'), 'warning')
        res = self._rest_execute('PUT')
        log = self._rest_log_result(res)
        if res['ok']:
            self._rest_write_meta('success', 'PUT', res['formatted'])
            return self._rest_notify(
                _('PUT (Update) Successful'),
                _('"%s" was updated on the API (%s ms).', self.name, res['duration_ms']), 'success')
        if res['status_code'] == 404:
            # Self-healing: the remote record expired / was deleted -> forget the dead id and re-register.
            self.with_context(skip_rest_sync=True).write({'rest_external_id': False})
            outcome = self.action_rest_create_product()
            if self.rest_sync_status == 'success':
                log.sudo().write({'state': 'retried'})     # healed: do not leave an open failure behind
            return outcome
        self._rest_write_meta('failed', 'PUT', error=res['error'])
        return self._rest_notify(self._rest_failure_title(res, _('PUT (Update)')), res['error'], 'danger', True)

    def action_rest_delete_product(self):
        """DELETE: remove the remote record (the Odoo product is kept)."""
        self.ensure_one()
        blocked = self._rest_blocked()
        if blocked:
            return blocked
        if not self.rest_external_id:
            return self._rest_notify(
                _('Missing External ID'), _('This product is not registered on the API.'), 'warning')
        res = self._rest_execute('DELETE')
        already_gone = res['status_code'] == 404
        self._rest_log_result(
            res, state='success' if (res['ok'] or already_gone) else 'failed',
            error=_('The remote record was already deleted (HTTP 404).') if already_gone else None)
        if res['ok'] or already_gone:
            self._rest_write_meta('deleted', 'DELETE', res['formatted'], rest_external_id=False)
            return self._rest_notify(
                _('DELETE Successful'), _('"%s" was removed from the API.', self.name), 'success')
        self._rest_write_meta('failed', 'DELETE', error=res['error'])
        return self._rest_notify(self._rest_failure_title(res, _('DELETE')), res['error'], 'danger', True)

    def action_rest_bulk_sync(self):
        """Server action: POST unregistered products, PUT registered ones; paused products are skipped."""
        done = failed = skipped = 0
        for template in self:
            if not template.rest_sync_enabled:
                skipped += 1
                continue
            try:
                with self.env.cr.savepoint():
                    if template.rest_external_id:
                        template.action_rest_update_product()
                    else:
                        template.action_rest_create_product()
            except Exception:  # noqa: BLE001
                _logger.exception("Bulk REST sync crashed for product %s", template.id)
                failed += 1
                continue
            if template.rest_sync_status == 'success':
                done += 1
            else:
                failed += 1
        return self._rest_notify(
            _('REST API Bulk Sync'),
            _('Synced: %(done)s | Failed: %(failed)s | Skipped (paused): %(skipped)s',
              done=done, failed=failed, skipped=skipped),
            'success' if not failed else 'warning', bool(failed))

    # ------------------------------------------------------------------
    # Inbound: remote JSON -> Odoo
    # ------------------------------------------------------------------
    def _apply_remote_json_to_product(self, remote_data, formatted_json=None, method='GET', strict=False):
        """Write a remote JSON document on the product (no outbound loop). Returns True if data changed.

        ``strict`` (inbound HTTP endpoints) raises a ValidationError for invalid numbers instead of
        silently ignoring the field (pulls from a third-party API stay tolerant).
        """
        self.ensure_one()
        if not isinstance(remote_data, dict):
            raise ValidationError(_('The JSON document must be an object.'))
        nested = remote_data['data'] if isinstance(remote_data.get('data'), dict) else {}

        def pick(*keys):
            for source in (nested, remote_data):
                for key in keys:
                    if key in source:
                        return True, source[key]
            return False, None

        vals = {}
        name = remote_data.get('name')
        if name is not None and str(name).strip():
            vals['name'] = str(name).strip()
        found, raw = pick('sku', 'default_code')
        if found:
            vals['default_code'] = (str(raw).strip() or False) if raw is not None else False
        for fname in ('list_price', 'standard_price'):
            found, raw = pick(fname)
            if not found:
                continue
            number = self._rest_to_float(raw)
            if number is None:
                if strict:
                    raise ValidationError(_('"%s" must be a finite number.', fname))
                _logger.warning("Ignoring non-numeric %s=%r for product %s", fname, raw, self.id)
                continue
            vals[fname] = number
        found, raw = pick('barcode')
        if found:
            vals['barcode'] = (str(raw).strip() or False) if raw is not None else False
        found, raw = pick('active')
        if found:
            vals['active'] = self._rest_to_bool(raw)

        changed_vals = self._rest_changed_values(vals)
        if changed_vals:
            self.with_context(skip_rest_sync=True).write(changed_vals)
        snapshot = formatted_json or json.dumps(
            {'id': str(remote_data.get('id') or self.rest_external_id or self.id), **self._prepare_rest_payload()},
            indent=2, ensure_ascii=False)
        self._rest_write_meta('success', method, snapshot)
        return bool(changed_vals)

    def _rest_changed_values(self, vals):
        """Subset of ``vals`` that really differs from the current record (avoids useless writes)."""
        self.ensure_one()
        digits = self.env['decimal.precision'].precision_get('Product Price')
        changed = {}
        for fname, value in vals.items():
            current = self[fname]
            if fname in ('list_price', 'standard_price'):
                differs = float_compare(current, value, precision_digits=digits) != 0
            elif fname == 'active':
                differs = bool(current) != bool(value)
            else:
                differs = (current or False) != (value or False)
            if differs:
                changed[fname] = value
        return changed

    def _rest_pull(self, only_log_changes=False):
        """Pull the remote state of every enabled+registered product in ``self`` (batched GET).

        One bad record never aborts the others: each product is applied inside its own savepoint and
        failures are stored on the product + audit log. ``only_log_changes`` (scheduled pulls) writes an
        audit row only when data changed or the call failed, keeping the log table small.
        Returns ``{'updated': n, 'unchanged': n, 'failed': n}``.
        """
        counts = {'updated': 0, 'unchanged': 0, 'failed': 0}
        products = self.filtered(lambda p: p.rest_sync_enabled and p.rest_external_id)
        base_url = self._get_rest_api_config()['base_url']
        for start in range(0, len(products), REST_PULL_BATCH_SIZE):
            chunk = products[start:start + REST_PULL_BATCH_SIZE]
            remote_by_id = None
            batch_ms = 0.0
            try:
                query = urlencode([('id', ext_id) for ext_id in chunk.mapped('rest_external_id')])
                response, batch_ms = self._make_rest_request('GET', '%s?%s' % (base_url, query))
                data = self._rest_json(response) if response.ok else None
                if isinstance(data, list):
                    remote_by_id = {str(i['id']): i for i in data if isinstance(i, dict) and i.get('id') is not None}
            except requests.exceptions.RequestException as exc:
                _logger.warning("Batched REST pull failed (%s); falling back to single GETs.", exc)
            if remote_by_id is None:
                for product in chunk:
                    self._rest_pull_single(product, counts, only_log_changes)
                continue
            per_item_ms = round(batch_ms / max(len(chunk), 1), 1)
            for product in chunk:
                self._rest_pull_store(
                    product, remote_by_id.get(str(product.rest_external_id)), per_item_ms, counts, only_log_changes)
        return counts

    def _rest_pull_single(self, product, counts, only_log_changes):
        res = product._rest_execute('GET')
        if res['ok'] and isinstance(res['data'], dict):
            self._rest_pull_store(product, res['data'], res['duration_ms'], counts, only_log_changes)
            return
        error = res['error'] or _('Unexpected API response: a JSON object was expected.')
        product._rest_log_result(res, state='failed', error=error)
        product._rest_write_meta('failed', 'GET', error=error)
        counts['failed'] += 1

    def _rest_pull_store(self, product, item, duration_ms, counts, only_log_changes):
        url = self._rest_object_url(product.rest_external_id)
        ext_id = product.rest_external_id
        if item is None:
            error = _('Remote record not found on the API (it may have been deleted or expired).')
            product._log_rest_transaction('GET', url, status_code=404, duration_ms=duration_ms,
                                          error_message=error, external_id=ext_id, state='failed')
            product._rest_write_meta('failed', 'GET', error=error)
            counts['failed'] += 1
            return
        formatted = json.dumps(item, indent=2, ensure_ascii=False)
        try:
            with self.env.cr.savepoint():
                changed = product._apply_remote_json_to_product(item, formatted_json=formatted, method='GET')
        except Exception as exc:  # noqa: BLE001 - e.g. duplicate barcode: isolate this product only
            error = exc.args[0] if isinstance(exc, (ValidationError, UserError)) and exc.args else str(exc)
            product._log_rest_transaction('GET', url, status_code=200, response_body_text=formatted,
                                          duration_ms=duration_ms, error_message=error,
                                          external_id=ext_id, state='failed')
            product._rest_write_meta('failed', 'GET', error=error)
            counts['failed'] += 1
            return
        if changed or not only_log_changes:
            product._log_rest_transaction('GET', url, status_code=200, response_body_text=formatted,
                                          duration_ms=duration_ms, external_id=ext_id, state='success')
        counts['updated' if changed else 'unchanged'] += 1

    def action_pull_all_synced_products(self):
        """Pull the selected products, or every enabled synced product when called on an empty set."""
        products = self or self.search([('rest_sync_enabled', '=', True), ('rest_external_id', '!=', False)])
        products = products.filtered(lambda p: p.rest_sync_enabled and p.rest_external_id)
        if not products:
            return self._rest_notify(
                _('Nothing to Pull'), _('No enabled product is registered on the API.'), 'warning')
        counts = products._rest_pull()
        return self._rest_notify(
            _('GET (Bulk Pull) Finished'),
            _('Updated: %(updated)s | Already up to date: %(unchanged)s | Failed: %(failed)s',
              **counts),
            'success' if not counts['failed'] else 'warning', bool(counts['failed']))

    @api.model
    def _cron_auto_pull_synced_products(self):
        """Cron entry point (every 15 min). Does nothing unless "Auto-Pull" is enabled in Settings."""
        if not self._rest_flag('auto_pull'):
            return False
        products = self.search([('rest_sync_enabled', '=', True), ('rest_external_id', '!=', False)])
        products._rest_pull(only_log_changes=True)
        return True

    @api.model
    def action_sync_all_unsynced_products(self):
        """Register (POST) enabled products that have no External ID yet (max REST_BULK_PUSH_LIMIT per click)."""
        domain = [('rest_sync_enabled', '=', True), ('rest_external_id', '=', False)]
        total = self.search_count(domain)
        products = self.search(domain, limit=REST_BULK_PUSH_LIMIT)
        if not products:
            return self._rest_notify(
                _('Nothing to Sync'), _('Every enabled product already has an External API ID.'), 'info')
        created = failed = 0
        for product in products:
            try:
                with self.env.cr.savepoint():
                    product.action_rest_create_product()
            except Exception:  # noqa: BLE001
                _logger.exception("Bulk POST crashed for product %s", product.id)
                failed += 1
                continue
            if product.rest_sync_status == 'success':
                created += 1
            else:
                failed += 1
        remaining = total - len(products)
        message = _('Created (POST): %(created)s | Failed: %(failed)s', created=created, failed=failed)
        if remaining > 0:
            message += ' | ' + _('%s more remaining: click again.', remaining)
        return self._rest_notify(
            _('Bulk Sync Finished'), message, 'success' if not failed else 'warning', bool(failed or remaining))

    @api.model
    def action_open_external_all_synced_url(self):
        """Open ``<api>?id=..&id=..`` showing every active synced product on the external server."""
        products = self.search([
            ('rest_sync_enabled', '=', True), ('rest_external_id', '!=', False),
            ('rest_sync_status', '=', 'success')], limit=REST_EXTERNAL_URL_LIMIT)
        if not products:
            return self._rest_notify(
                _('Nothing to Show'), _('No active synced product was found.'), 'warning')
        query = urlencode([('id', ext_id) for ext_id in products.mapped('rest_external_id')])
        return {
            'type': 'ir.actions.act_url',
            'url': '%s?%s' % (self._get_rest_api_config()['base_url'], query),
            'target': 'new',
        }

    @api.model
    def action_open_local_all_synced_url(self):
        return {'type': 'ir.actions.act_url', 'url': '/api/v1/products', 'target': 'new'}

    # ------------------------------------------------------------------
    # ORM hooks (auto-sync)
    # ------------------------------------------------------------------
    def _rest_auto_push(self):
        """POST (no External ID) or PUT (registered) every product of ``self`` and toast one summary.

        The local save must never fail because of the remote API: every product runs in a savepoint
        and unexpected errors are logged and reported, not raised.
        """
        ok = failed = 0
        last_error = ''
        for template in self:
            method = 'PUT' if template.rest_external_id else 'POST'
            try:
                with self.env.cr.savepoint():
                    action = template.with_context(skip_rest_sync=True)
                    if template.rest_external_id:
                        action.action_rest_update_product()
                    else:
                        action.action_rest_create_product()
            except Exception as exc:  # noqa: BLE001
                _logger.exception("Auto REST sync crashed for product %s", template.id)
                last_error = str(exc)
                failed += 1
                continue
            if template.rest_sync_status == 'success':
                ok += 1
                method = template.rest_last_method or method
            else:
                failed += 1
                last_error = template.rest_error_message or last_error
        if len(self) == 1:
            label = {'POST': _('POST (Create)'), 'PUT': _('PUT (Update)')}.get(method, method)
            if ok:
                self._send_auto_sync_bus_toast(
                    _('Auto-Sync: %s Successful', label),
                    _('"%s" was synchronized with the REST API.', self.name), 'success')
            else:
                self._send_auto_sync_bus_toast(
                    _('Auto-Sync: %s Failed', label),
                    _('"%s" was saved in Odoo but NOT synchronized: %s', self.name, last_error),
                    'danger', True)
        else:
            self._send_auto_sync_bus_toast(
                _('Auto-Sync Finished'),
                _('%(ok)s product(s) synchronized, %(failed)s failed.', ok=ok, failed=failed),
                'success' if not failed else 'warning', bool(failed))

    @api.model_create_multi
    def create(self, vals_list):
        if self.env.context.get('skip_rest_sync'):
            return super().create(vals_list)
        # Odoo may call write() internally while it builds variants / related fields: keep the sync
        # hook quiet until the record is complete, then push once. with_env() restores our context so
        # the returned records do not carry the internal skip flag.
        templates = super(ProductTemplate, self.with_context(skip_rest_sync=True)).create(vals_list)
        templates = templates.with_env(self.env)
        if self._rest_flag('auto_create'):
            templates.filtered(lambda t: t.rest_sync_enabled and not t.rest_external_id)._rest_auto_push()
        return templates

    def write(self, vals):
        if self.env.context.get('skip_rest_sync') or not vals or set(vals) <= _REST_METADATA_FIELDS - {'rest_sync_enabled'}:
            return super().write(vals)
        payload_changed = bool(set(vals) & _REST_SYNCED_PAYLOAD_FIELDS)
        enabling = disabling = self.browse()
        if 'rest_sync_enabled' in vals:
            if vals['rest_sync_enabled']:
                enabling = self.filtered(lambda t: not t.rest_sync_enabled)      # real False -> True toggle
            else:
                disabling = self.filtered('rest_sync_enabled')
        res = super().write(vals)
        if not (payload_changed or enabling or disabling):
            return res

        if disabling:
            self._send_auto_sync_bus_toast(
                _('REST API Sync Paused'),
                _('Sync is now disabled for %s product(s). Changes stay in Odoo only.', len(disabling)),
                'warning')
        paused_edit = (self - disabling).filtered(lambda t: not t.rest_sync_enabled)
        if payload_changed and paused_edit:
            self._send_auto_sync_bus_toast(
                _('Saved Locally Only'),
                _('REST API sync is paused for %s product(s): changes were saved in Odoo only.', len(paused_edit)),
                'warning')

        auto_write = self._rest_flag('auto_write')
        auto_create = self._rest_flag('auto_create')
        to_push = resumed_manually = self.browse()
        for template in self.filtered('rest_sync_enabled'):
            if template in enabling:
                # Resuming counts as an edit: it pushes only what the enabled auto-sync switches allow,
                # so manual-mode users are never surprised by an HTTP call.
                if auto_write or (auto_create and not template.rest_external_id):
                    to_push |= template
                else:
                    resumed_manually |= template
            elif payload_changed and auto_write:
                to_push |= template
        if resumed_manually:
            self._send_auto_sync_bus_toast(
                _('REST API Sync Resumed'),
                _('Sync is enabled again for %s product(s). Nothing was sent automatically: use "Update on API (PUT)" '
                  'or "Create on API (POST)" to send the changes made while it was paused.', len(resumed_manually)),
                'info')
        if to_push:
            to_push._rest_auto_push()
        return res

    def unlink(self):
        pending = []
        if not self.env.context.get('skip_rest_sync') and self._rest_flag('auto_unlink'):
            pending = [(t.id, t.name, t.rest_external_id, t.company_id.id)
                       for t in self if t.rest_sync_enabled and t.rest_external_id]
        res = super().unlink()
        # Remote DELETE only AFTER Odoo accepted the deletion: if unlink raised (stock moves, ...)
        # nothing was removed from the external API.
        if pending:
            self._rest_delete_remote_after_unlink(pending)
        return res

    @api.model
    def _rest_delete_remote_after_unlink(self, pending):
        ok = failed = 0
        base_url = self._get_rest_api_config()['base_url']
        for tmpl_id, name, ext_id, company_id in pending:
            url = self._rest_object_url(ext_id, base_url)
            status, body, error, duration = 0, '', None, 0.0
            try:
                response, duration = self._make_rest_request('DELETE', url)
                status, body = response.status_code, self._format_response_text(response)
                if not response.ok and status != 404:
                    error = 'HTTP %s: %s' % (status, (response.text or '')[:300])
            except requests.exceptions.RequestException as exc:
                _logger.warning("Auto DELETE %s failed: %s", url, exc)
                error = str(exc)
            self.browse(tmpl_id)._log_rest_transaction(
                'DELETE', url, status_code=status, response_body_text=body, duration_ms=duration,
                error_message=error, external_id=ext_id, product_name=name, company_id=company_id,
                state='failed' if error else 'success')
            failed += bool(error)
            ok += not error
        if len(pending) == 1:
            name = pending[0][1]
            if ok:
                self._send_auto_sync_bus_toast(
                    _('Auto-Sync: DELETE Successful'), _('"%s" was removed from the REST API.', name), 'success')
            else:
                self._send_auto_sync_bus_toast(
                    _('Auto-Sync: DELETE Failed'),
                    _('"%s" was deleted in Odoo but the REST API call failed.', name), 'danger', True)
        else:
            self._send_auto_sync_bus_toast(
                _('Auto-Sync Finished'),
                _('%(ok)s remote record(s) deleted, %(failed)s failed.', ok=ok, failed=failed),
                'success' if not failed else 'warning', bool(failed))
