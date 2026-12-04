# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

import functools
import hmac
import json
import logging
import re

from psycopg2 import IntegrityError

from odoo import SUPERUSER_ID, fields, http
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import Response, request

from ..models.product_template import REST_MIN_INBOUND_TOKEN_LENGTH

_logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 1024 * 1024
_EXTERNAL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:~-]{0,127}$')
_PRODUCT_TYPES = ('consu', 'service', 'combo')


class _ApiError(Exception):
    """Raised inside a handler to answer with a JSON error."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _api_errors(func):
    """Turn every failure into a JSON answer without leaking internals."""
    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except _ApiError as exc:
            return self._error(exc.status, exc.message)
        except AccessError:
            return self._error(403, 'Access denied.')
        except (ValidationError, UserError) as exc:
            return self._error(400, exc.args[0] if exc.args else 'Invalid request.')
        except Exception:  # noqa: BLE001
            _logger.exception("Unhandled error in inbound product REST API")
            return self._error(500, 'Internal server error.')
    return wrapper


class ProductRestApiController(http.Controller):
    """Inbound REST API of Odoo: ``/api/v1/products``.

    Security model
    --------------
    * ``Authorization: Bearer <token>`` (the *Inbound API Token* of the module settings, never the outbound
      key of the external API) is required for POST / PUT / DELETE. While no token is configured the
      write endpoints answer 403 (fail closed).
    * GET also accepts the session of a logged-in *internal* user (the "View All Synced Products" button),
      evaluated with that user's own access rights. Sessions are never accepted for writes (CSRF).
    * Token holders act as the OdooBot integration user: products are created without company.
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _json_response(data, status=200, headers=None):
        return Response(
            json.dumps(data, ensure_ascii=False, default=str), status=status,
            headers=[('Content-Type', 'application/json; charset=utf-8'), ('Cache-Control', 'no-store')]
            + list((headers or {}).items()))

    def _error(self, status, message, headers=None):
        return self._json_response({'error': message, 'status': status}, status, headers)

    @staticmethod
    def _configured_token():
        token = (request.env['ir.config_parameter'].sudo().get_param('product_rest_api.inbound_token') or '').strip()
        return token if len(token) >= REST_MIN_INBOUND_TOKEN_LENGTH else ''

    def _authenticate(self, write):
        """Return the ``product.template`` model to use. Raises _ApiError when access is refused."""
        token = self._configured_token()
        auth_header = request.httprequest.headers.get('Authorization', '')
        if auth_header[:7].lower() == 'bearer ':
            supplied = auth_header[7:].strip()
            if token and hmac.compare_digest(supplied.encode(), token.encode()):
                return request.env['product.template'].with_user(SUPERUSER_ID)
            raise _ApiError(401, 'Invalid Bearer token.')
        if not write:
            user = request.env.user
            if user and not user._is_public() and user._is_internal():
                return request.env['product.template']
        if write and not token:
            raise _ApiError(403, 'Inbound write access is disabled: set an Inbound API Token in '
                                 'Settings > Product REST API CRUD Integration.')
        raise _ApiError(401, 'Authentication required: send "Authorization: Bearer <token>".')

    def _challenge(self, exc):
        return {'WWW-Authenticate': 'Bearer realm="product-rest-api"'} if exc.status == 401 else None

    @staticmethod
    def _parse_json_body():
        raw = request.httprequest.get_data()
        if len(raw) > _MAX_BODY_BYTES:
            raise _ApiError(413, 'Request body too large.')

        def _reject(constant):
            raise ValueError('%s is not allowed' % constant)
        try:
            data = json.loads(raw.decode('utf-8') or 'null', parse_constant=_reject)
        except (ValueError, UnicodeDecodeError):
            raise _ApiError(400, 'Invalid JSON body.')
        if not isinstance(data, dict) or not data:
            raise _ApiError(400, 'A non-empty JSON object is required.')
        return data

    @staticmethod
    def _serialize_product(product):
        """Clean JSON of a synced product (numeric Odoo id) built from its verified snapshot."""
        try:
            remote = json.loads(product.rest_last_response or '{}')
        except ValueError:
            remote = {}
        if not isinstance(remote, dict):
            remote = {}
        nested = remote.get('data') if isinstance(remote.get('data'), dict) else {}
        to_float = product._rest_to_float

        def number(key, fallback):
            value = to_float(nested.get(key))
            return fallback if value is None else value
        return {
            'id': product.id,
            'external_id': product.rest_external_id,
            'name': remote.get('name') or product.name,
            'data': {
                'sku': nested.get('sku', product.default_code or ''),
                'list_price': number('list_price', product.list_price),
                'standard_price': number('standard_price', product.standard_price),
                'barcode': nested.get('barcode', product.barcode or ''),
                'type': nested.get('type', product.type or ''),
                'category': nested.get('category', product.categ_id.display_name or ''),
                'active': nested.get('active', bool(product.active)),
            },
            'sync_status': product.rest_sync_status,
            'last_sync_date': fields.Datetime.to_string(product.rest_last_sync_date) or None,
        }

    @staticmethod
    def _clean_external_id(data):
        raw = data.get('id')
        if raw in (None, ''):
            return False
        ext_id = str(raw).strip()
        if not _EXTERNAL_ID_RE.match(ext_id):
            raise _ApiError(400, '"id" may only contain letters, digits and . _ : ~ - (max 128 characters).')
        return ext_id

    def _inbound_log(self, product, method, status, body, product_name=None, external_id=None, payload=None):
        product._log_rest_transaction(
            method, request.httprequest.path, payload=payload, status_code=status,
            response_body_text=json.dumps(body, indent=2, ensure_ascii=False, default=str),
            external_id=external_id, direction='inbound', state='success', product_name=product_name)

    def _find_product(self, Product, product_id):
        product = Product.with_context(active_test=False).search([('id', '=', product_id)], limit=1)
        if not product or not product.rest_external_id:
            raise _ApiError(404, 'Product not found or not synced.')
        if not product.rest_sync_enabled:
            raise _ApiError(403, 'REST API sync is disabled (paused) for this product.')
        return product

    def _wrap_auth(self, write):
        try:
            return self._authenticate(write), None
        except _ApiError as exc:
            return None, self._error(exc.status, exc.message, self._challenge(exc))

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------
    @http.route('/api/v1/products', type='http', auth='public', methods=['GET'], csrf=False)
    @_api_errors
    def get_synced_products(self, **kwargs):
        Product, denied = self._wrap_auth(write=False)
        if denied:
            return denied
        products = Product.with_context(active_test=True).search([
            ('rest_sync_enabled', '=', True),
            ('rest_external_id', '!=', False),
            ('rest_sync_status', '=', 'success'),
        ], order='id asc')
        return self._json_response([self._serialize_product(p) for p in products])

    @http.route('/api/v1/products/<int:product_id>', type='http', auth='public', methods=['GET'], csrf=False)
    @_api_errors
    def get_single_product(self, product_id, **kwargs):
        Product, denied = self._wrap_auth(write=False)
        if denied:
            return denied
        return self._json_response(self._serialize_product(self._find_product(Product, product_id)))

    # ------------------------------------------------------------------
    # POST
    # ------------------------------------------------------------------
    @http.route('/api/v1/products', type='http', auth='public', methods=['POST'], csrf=False)
    @_api_errors
    def create_product_inbound(self, **kwargs):
        Product, denied = self._wrap_auth(write=True)
        if denied:
            return denied
        data = self._parse_json_body()
        name = str(data.get('name') or '').strip()
        if not name:
            raise _ApiError(400, '"name" is required.')
        nested = data['data'] if isinstance(data.get('data'), dict) else data
        ptype = nested.get('type') or data.get('type') or 'consu'
        if ptype not in _PRODUCT_TYPES:
            raise _ApiError(400, '"type" must be one of: %s.' % ', '.join(_PRODUCT_TYPES))
        ext_id = self._clean_external_id(data)
        if ext_id and Product.with_context(active_test=False).search_count([('rest_external_id', '=', ext_id)], limit=1):
            raise _ApiError(409, 'A product with this "id" already exists.')

        with request.env.cr.savepoint():
            product = Product.with_context(skip_rest_sync=True).create({'name': name, 'type': ptype})
            product.write({'rest_external_id': ext_id or 'local_%s' % product.id, 'rest_sync_enabled': True})
            product._apply_remote_json_to_product(data, method='POST', strict=True)
        result = self._serialize_product(product)
        self._inbound_log(product, 'POST', 201, result, external_id=product.rest_external_id, payload=data)
        return self._json_response(result, 201, {'Location': '/api/v1/products/%s' % product.id})

    # ------------------------------------------------------------------
    # PUT
    # ------------------------------------------------------------------
    @http.route('/api/v1/products/<int:product_id>', type='http', auth='public', methods=['PUT'], csrf=False)
    @_api_errors
    def update_product_inbound(self, product_id, **kwargs):
        Product, denied = self._wrap_auth(write=True)
        if denied:
            return denied
        product = self._find_product(Product, product_id).with_context(skip_rest_sync=True)
        data = self._parse_json_body()
        with request.env.cr.savepoint():
            product._apply_remote_json_to_product(data, method='PUT', strict=True)
        result = self._serialize_product(product)
        self._inbound_log(product, 'PUT', 200, result, external_id=product.rest_external_id, payload=data)
        return self._json_response(result)

    # ------------------------------------------------------------------
    # DELETE
    # ------------------------------------------------------------------
    @http.route('/api/v1/products/<int:product_id>', type='http', auth='public', methods=['DELETE'], csrf=False)
    @_api_errors
    def delete_product_inbound(self, product_id, **kwargs):
        Product, denied = self._wrap_auth(write=True)
        if denied:
            return denied
        product = self._find_product(Product, product_id).with_context(skip_rest_sync=True)
        name, ext_id, company_id = product.name, product.rest_external_id, product.company_id.id
        archived = False
        with request.env.cr.savepoint():
            try:
                with request.env.cr.savepoint():
                    product.unlink()
            except (UserError, ValidationError, IntegrityError):
                # Referenced by stock moves / orders: archive instead of failing.
                product.write({'active': False})
                product._rest_write_meta('deleted', 'DELETE', rest_external_id=False)
                archived = True
        body = {'id': product_id, 'deleted': not archived, 'archived': archived}
        product._log_rest_transaction(
            'DELETE', request.httprequest.path, status_code=200,
            response_body_text=json.dumps(body, indent=2), external_id=ext_id,
            direction='inbound', state='success', product_name=name, company_id=company_id)
        return self._json_response(body)
