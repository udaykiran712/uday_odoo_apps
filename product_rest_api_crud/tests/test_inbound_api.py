# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

import json
from unittest import mock

from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged

from .common import RestApiMixin

TOKEN = 'inbound-token-0123456789abcdef'
TEST_LOGIN = 'rest_api_inbound_tester'
TEST_PASSWORD = 'Rest-Api-Tester-9!x'


@tagged('post_install', '-at_install', 'product_rest_api_crud')
class TestInboundApi(RestApiMixin, HttpCase):

    def setUp(self):
        super().setUp()
        self.setup_rest()
        self.set_cfg(auto_create=True, auto_write=True, auto_unlink=True, inbound_token=TOKEN)
        # A dedicated internal user: independent of the real admin account / password of the database.
        self.env['res.users'].create({
            'name': 'REST API inbound tester', 'login': TEST_LOGIN, 'password': TEST_PASSWORD,
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id])],
        })
        self.env.flush_all()

    # -- helper ---------------------------------------------------------------------------------
    def api(self, method, path, token=TOKEN, body=None, raw=None, headers=None):
        hdrs = {'Content-Type': 'application/json'}
        if token:
            hdrs['Authorization'] = 'Bearer %s' % token
        hdrs.update(headers or {})
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        response = self.opener.request(method, self.base_url() + path, data=data, headers=hdrs, timeout=20)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return response.status_code, payload

    def new_synced(self, name='Inbound subject'):
        return self.make_synced(name)

    # -- authentication ---------------------------------------------------------------------------
    def test_writes_require_the_bearer_token(self):
        self.assertEqual(self.api('POST', '/api/v1/products', token=None, body={'name': 'x'})[0], 401)
        self.assertEqual(self.api('POST', '/api/v1/products', token='wrong', body={'name': 'x'})[0], 401)
        status, body = self.api('POST', '/api/v1/products', body={'name': 'Token ok'})
        self.assertEqual(status, 201, body)

    def test_write_endpoints_fail_closed_without_a_configured_key(self):
        self.set_cfg(inbound_token='')
        product = self.new_synced()
        self.assertEqual(self.api('POST', '/api/v1/products', token=None, body={'name': 'anon'})[0], 403)
        self.assertEqual(self.api('POST', '/api/v1/products', token='anything', body={'name': 'anon'})[0], 401)
        self.assertEqual(self.api('PUT', '/api/v1/products/%s' % product.id, token=None, body={'name': 'x'})[0], 403)
        self.assertEqual(self.api('DELETE', '/api/v1/products/%s' % product.id, token=None)[0], 403)
        self.assertTrue(product.exists())

    def test_reads_are_not_public(self):
        product = self.new_synced()
        self.assertEqual(self.api('GET', '/api/v1/products', token=None)[0], 401)
        self.assertEqual(self.api('GET', '/api/v1/products/%s' % product.id, token=None)[0], 401)
        self.set_cfg(inbound_token='')
        self.assertEqual(self.api('GET', '/api/v1/products', token=None)[0], 401)

    def test_logged_in_internal_user_can_browse_the_list(self):
        """"View All Synced Products" opens the endpoint in a browser tab: the session must be enough for GET."""
        product = self.new_synced()
        self.authenticate(TEST_LOGIN, TEST_PASSWORD)
        status, body = self.api('GET', '/api/v1/products', token=None)
        self.assertEqual(status, 200)
        self.assertIn(product.id, [item['id'] for item in body])

    def test_session_is_never_accepted_for_writes(self):
        """csrf=False routes must not be drivable by a browser cookie."""
        self.set_cfg(inbound_token='')
        self.authenticate(TEST_LOGIN, TEST_PASSWORD)
        self.assertEqual(self.api('POST', '/api/v1/products', token=None, body={'name': 'csrf'})[0], 403)
        self.set_cfg(inbound_token=TOKEN)
        self.assertEqual(self.api('POST', '/api/v1/products', token=None, body={'name': 'csrf'})[0], 401)

    def test_401_carries_a_challenge_header(self):
        response = self.opener.get(self.base_url() + '/api/v1/products')
        self.assertEqual(response.status_code, 401)
        self.assertIn('Bearer', response.headers.get('WWW-Authenticate', ''))

    # -- POST -------------------------------------------------------------------------------------
    def test_post_nested_and_flat_json(self):
        status, nested = self.api('POST', '/api/v1/products', body={
            'name': 'Nested', 'data': {'sku': 'N-1', 'list_price': 99, 'standard_price': 40, 'barcode': 'N-BAR'}})
        self.assertEqual(status, 201)
        product = self.Product.browse(nested['id'])
        self.assertEqual((product.default_code, product.list_price, product.barcode), ('N-1', 99, 'N-BAR'))
        self.assertTrue(product.rest_external_id.startswith('local_'))
        self.assertEqual(product.create_uid, self.env.ref('base.user_root'), "integration user, not the public user")
        status, flat = self.api('POST', '/api/v1/products', body={'name': 'Flat', 'list_price': 12.5})
        self.assertEqual((status, self.Product.browse(flat['id']).list_price), (201, 12.5))

    def test_post_is_logged_inbound_and_never_calls_the_external_api(self):
        self.fake.reset()
        status, body = self.api('POST', '/api/v1/products', body={'name': 'Logged'})
        self.assertEqual(status, 201)
        self.assertEqual(self.fake.calls, [], "inbound writes must not loop back to the external API")
        log = self.Log.search([('product_tmpl_id', '=', body['id'])])
        self.assertEqual((log.method, log.response_status, log.direction, log.state),
                         ('POST', 201, 'inbound', 'success'))

    def test_post_validation_errors_are_400_not_500(self):
        name = 'REST-REJECTED-SENTINEL'
        bad = [
            {'raw': '{not json'},
            {'raw': '[]'},
            {'body': {'list_price': 5}},                                   # no name
            {'body': {'name': name, 'list_price': 'abc'}},
            {'body': {'name': name, 'list_price': 'nan'}},
            {'raw': '{"name": "%s", "list_price": NaN}' % name},
            {'body': {'name': name, 'type': 'spaceship'}},
            {'body': {'name': name, 'id': '../etc/passwd'}},
        ]
        for case in bad:
            status, payload = self.api('POST', '/api/v1/products', **case)
            self.assertEqual(status, 400, (case, payload))
            self.assertIn('error', payload)
        self.assertFalse(self.Product.search([('name', '=', name)]), "nothing may be created by a rejected request")

    def test_post_duplicate_external_id_is_409(self):
        self.assertEqual(self.api('POST', '/api/v1/products', body={'name': 'A', 'id': 'rest-test-ext-unique-0001'})[0], 201)
        self.assertEqual(self.api('POST', '/api/v1/products', body={'name': 'B', 'id': 'rest-test-ext-unique-0001'})[0], 409)

    def test_internal_errors_do_not_leak_details(self):
        with mock.patch('odoo.addons.product.models.product_template.ProductTemplate.create',
                        side_effect=Exception('SECRET-INTERNAL-DETAIL relation x')):
            status, body = self.api('POST', '/api/v1/products', body={'name': 'boom'})
        self.assertEqual(status, 500)
        self.assertNotIn('SECRET', json.dumps(body))

    # -- GET --------------------------------------------------------------------------------------
    def test_get_list_and_single(self):
        product = self.new_synced('Listed')
        paused = self.new_synced('Paused')
        paused.write({'rest_sync_enabled': False})
        unsynced = self.make_product('Unsynced')
        status, body = self.api('GET', '/api/v1/products')
        ids = [item['id'] for item in body]
        self.assertEqual(status, 200)
        self.assertIn(product.id, ids)
        self.assertNotIn(paused.id, ids)
        self.assertNotIn(unsynced.id, ids)
        status, body = self.api('GET', '/api/v1/products?all=1')
        self.assertNotIn(unsynced.id, [item['id'] for item in body], "the ?all=1 dump no longer exists")
        status, one = self.api('GET', '/api/v1/products/%s' % product.id)
        self.assertEqual((status, one['id'], one['external_id']), (200, product.id, product.rest_external_id))
        self.assertEqual(self.api('GET', '/api/v1/products/%s' % paused.id)[0], 403)
        self.assertEqual(self.api('GET', '/api/v1/products/%s' % unsynced.id)[0], 404)
        self.assertEqual(self.api('GET', '/api/v1/products/999999999')[0], 404)

    # -- PUT --------------------------------------------------------------------------------------
    def test_put_updates_without_outbound_loop(self):
        product = self.new_synced('To update')
        self.fake.reset()
        status, body = self.api('PUT', '/api/v1/products/%s' % product.id,
                                body={'name': 'Updated', 'data': {'list_price': 150}})
        self.assertEqual(status, 200, body)
        self.assertEqual((product.name, product.list_price), ('Updated', 150))
        self.assertEqual(self.fake.calls, [])
        log = self.Log.search([('product_tmpl_id', '=', product.id), ('direction', '=', 'inbound')])
        self.assertEqual((log.method, log.response_status), ('PUT', 200))

    def test_put_rejects_bad_input_and_paused_products(self):
        product = self.new_synced('Strict')
        url = '/api/v1/products/%s' % product.id
        self.assertEqual(self.api('PUT', url, body={'list_price': 'nan'})[0], 400)
        self.assertEqual(self.api('PUT', url, raw='{}')[0], 400)
        self.assertEqual(self.api('PUT', url, raw='nope')[0], 400)
        self.assertEqual(product.list_price, 10.0)
        product.write({'rest_sync_enabled': False})
        self.assertEqual(self.api('PUT', url, body={'name': 'x'})[0], 403)

    # -- DELETE -----------------------------------------------------------------------------------
    def test_delete_removes_the_product_and_keeps_the_audit_row(self):
        product = self.new_synced('To delete')
        pid = product.id
        self.fake.reset()
        status, body = self.api('DELETE', '/api/v1/products/%s' % pid)
        self.assertEqual((status, body['deleted'], body['archived']), (200, True, False))
        self.assertFalse(self.Product.search([('id', '=', pid)]))
        self.assertNotIn('DELETE', self.fake.methods(), "no outbound DELETE for an inbound delete")
        log = self.Log.search([('method', '=', 'DELETE'), ('direction', '=', 'inbound'),
                               ('product_name', '=', 'To delete')])
        self.assertEqual((len(log), log.response_status, bool(log.product_tmpl_id)), (1, 200, False))

    def test_delete_archives_when_the_product_is_referenced(self):
        product = self.new_synced('Referenced')
        with mock.patch.object(type(self.Product), 'unlink', side_effect=UserError('used in stock moves')):
            status, body = self.api('DELETE', '/api/v1/products/%s' % product.id)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['archived'], True)
        self.assertFalse(product.active)
        self.assertFalse(product.rest_external_id)

    def test_the_outbound_key_is_not_accepted_by_the_inbound_api(self):
        self.set_cfg(key='OUTBOUND-KEY-0123456789', inbound_token=TOKEN)
        self.assertEqual(self.api('POST', '/api/v1/products', token='OUTBOUND-KEY-0123456789', body={'name': 'x'})[0], 401)
        self.assertEqual(self.api('GET', '/api/v1/products', token='OUTBOUND-KEY-0123456789')[0], 401)
        self.assertEqual(self.api('POST', '/api/v1/products', token=TOKEN, body={'name': 'right token'})[0], 201)

    def test_an_outbound_key_alone_does_not_enable_inbound_writes(self):
        self.set_cfg(key='OUTBOUND-KEY-0123456789', inbound_token='')
        self.assertEqual(self.api('POST', '/api/v1/products', token=None, body={'name': 'x'})[0], 403)
        self.assertEqual(self.api('POST', '/api/v1/products', token='OUTBOUND-KEY-0123456789', body={'name': 'x'})[0], 401)

    def test_a_too_short_token_is_ignored_and_fails_closed(self):
        self.set_cfg(inbound_token='short')
        self.assertEqual(self.api('POST', '/api/v1/products', token='short', body={'name': 'x'})[0], 401)
        self.assertEqual(self.api('POST', '/api/v1/products', token=None, body={'name': 'x'})[0], 403)
