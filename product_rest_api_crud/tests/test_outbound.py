# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

from unittest import mock

from lxml import etree

from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, tagged

from .common import RestApiMixin


@tagged('post_install', '-at_install', 'product_rest_api_crud')
class TestOutbound(RestApiMixin, TransactionCase):

    def setUp(self):
        super().setUp()
        self.setup_rest()

    # -- auto create / write / unlink ------------------------------------------------------------
    def test_create_auto_posts_and_logs(self):
        self.set_cfg(auto_create=True, auto_write=True, auto_unlink=True)
        product = self.Product.create({'name': 'Auto POST', 'list_price': 10, 'default_code': 'SKU-1'})
        self.assertEqual(self.fake.methods(), ['POST'])
        self.assertTrue(product.rest_external_id)
        self.assertEqual(product.rest_sync_status, 'success')
        self.assertEqual(self.fake.objs[product.rest_external_id]['data']['sku'], 'SKU-1',
                         "payload must be built from the finished record")
        log = self.Log.search([('product_tmpl_id', '=', product.id)])
        self.assertEqual((log.method, log.state, log.response_status, log.direction),
                         ('POST', 'success', 200, 'outbound'))
        self.assertFalse(self.env.context.get('skip_rest_sync'))
        self.assertFalse(product.env.context.get('skip_rest_sync'), "returned records must not carry the skip flag")

    def test_write_is_scoped_to_payload_fields(self):
        self.set_cfg(auto_create=True, auto_write=True)
        product = self.Product.create({'name': 'Scoped'})
        self.fake.reset()
        product.write({'is_favorite': True})
        self.assertEqual(self.fake.calls, [], "favorite star must not call the API")
        product.write({'list_price': 25})
        self.assertEqual(self.fake.methods(), ['PUT'])
        self.assertEqual(self.fake.objs[product.rest_external_id]['data']['list_price'], 25)

    def test_write_on_unsynced_product_registers_it(self):
        self.set_cfg(auto_write=True)
        product = self.make_product('Legacy')
        product.write({'name': 'Legacy renamed'})
        self.assertEqual(self.fake.methods(), ['POST'])
        self.assertTrue(product.rest_external_id)

    def test_put_404_heals_itself_without_leaving_an_open_failure(self):
        self.set_cfg(auto_create=True, auto_write=True)
        product = self.Product.create({'name': 'Healer'})
        old_id = product.rest_external_id
        del self.fake.objs[old_id]
        self.fake.reset()
        product.write({'list_price': 30})
        self.assertEqual(self.fake.methods(), ['PUT', 'POST'])
        self.assertNotEqual(product.rest_external_id, old_id)
        self.assertEqual(product.rest_sync_status, 'success')
        self.assertFalse(self.Log.search([('product_tmpl_id', '=', product.id), ('state', '=', 'failed')]),
                         "the healed 404 must not stay as an open failure")

    def test_unlink_deletes_remote_after_odoo_and_keeps_audit(self):
        self.set_cfg(auto_create=True, auto_unlink=True)
        product = self.Product.create({'name': 'To delete'})
        ext_id = product.rest_external_id
        self.fake.reset()
        product.unlink()
        self.assertEqual(self.fake.methods(), ['DELETE'])
        self.assertNotIn(ext_id, self.fake.objs)
        log = self.Log.search([('external_id', '=', ext_id), ('method', '=', 'DELETE')])
        self.assertEqual((len(log), log.state, bool(log.product_tmpl_id), log.product_name),
                         (1, 'success', False, 'To delete'))

    def test_failed_unlink_does_not_touch_the_remote_record(self):
        self.set_cfg(auto_create=True, auto_unlink=True)
        product = self.Product.create({'name': 'Protected'})
        self.fake.reset()
        with mock.patch('odoo.models.BaseModel.unlink', side_effect=UserError('referenced')):
            with self.assertRaises(UserError):
                product.unlink()
        self.assertEqual(self.fake.calls, [])
        self.assertTrue(product.rest_external_id)

    def test_api_down_never_blocks_the_local_save(self):
        self.set_cfg(auto_create=True)
        self.fake.mode = 'offline'
        product = self.Product.create({'name': 'Offline save'})
        self.assertTrue(product.exists())
        self.assertEqual(product.rest_sync_status, 'failed')
        self.assertFalse(product.rest_external_id)

    # -- pause ------------------------------------------------------------------------------------
    def test_paused_product_is_fully_blocked_and_reenable_pushes(self):
        self.set_cfg(auto_create=True, auto_write=True, auto_unlink=True)
        product = self.Product.create({'name': 'Pausable'})
        self.fake.reset()
        product.write({'rest_sync_enabled': False})
        product.write({'name': 'Pausable v2', 'list_price': 99})
        self.assertEqual(self.fake.calls, [])
        toasts = [product.action_rest_create_product(), product.action_rest_fetch_product(),
                  product.action_rest_update_product(), product.action_rest_delete_product()]
        self.assertTrue(all(t['params']['type'] == 'warning' for t in toasts))
        self.assertEqual(self.fake.calls, [])
        bulk = product.action_rest_bulk_sync()['params']['message']
        self.assertIn('Skipped (paused): 1', bulk)
        product.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.methods(), ['PUT'], "re-enabling pushes the latest data")
        self.assertEqual(self.fake.objs[product.rest_external_id]['data']['list_price'], 99)

    def test_reenable_in_manual_mode_makes_no_call(self):
        product = self.make_synced('Manual mode')
        product.write({'rest_sync_enabled': False})
        product.write({'list_price': 77})
        self.fake.reset()
        product.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.calls, [], "manual-mode users are never surprised by an automatic HTTP call")
        self.assertNotEqual(self.fake.objs[product.rest_external_id]['data']['list_price'], 77)
        product.action_rest_update_product()      # the explicit button still pushes the paused-time edit
        self.assertEqual(self.fake.objs[product.rest_external_id]['data']['list_price'], 77)

    def test_reenable_follows_the_enabled_auto_sync_switches(self):
        registered = self.make_synced('Registered')
        unsynced = self.make_product('Unsynced')
        for product in (registered, unsynced):
            product.write({'rest_sync_enabled': False})
        self.set_cfg(auto_create=True)                       # auto-create only
        self.fake.reset()
        registered.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.calls, [], "registered product + only auto-create: nothing to push")
        unsynced.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.methods(), ['POST'], "unsynced product + auto-create: it is registered")
        registered.write({'rest_sync_enabled': False})
        self.set_cfg(auto_write=True)                        # auto-update only
        self.fake.reset()
        registered.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.methods(), ['PUT'])

    def test_writing_enabled_when_already_enabled_makes_no_call(self):
        self.set_cfg(auto_create=True, auto_write=True)
        product = self.Product.create({'name': 'Idempotent'})
        self.fake.reset()
        product.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.calls, [])

    # -- robustness -------------------------------------------------------------------------------
    def test_post_without_id_in_response_is_a_failure(self):
        product = self.make_product('No id')
        self.fake.mode = 'noid'
        product.action_rest_create_product()
        self.assertEqual(product.rest_sync_status, 'failed')
        self.assertFalse(product.rest_external_id)

    def test_post_is_never_sent_twice_for_the_same_product(self):
        product = self.make_synced('Once')
        before = len(self.fake.objs)
        toast = product.action_rest_create_product()['params']
        self.assertEqual(toast['type'], 'warning')
        self.assertEqual(len(self.fake.objs), before)

    def test_external_id_is_url_quoted(self):
        product = self.make_synced('Quoted')
        product.rest_external_id = 'a/../../evil?x=1'
        self.fake.reset()
        product.action_rest_update_product()
        url = self.fake.calls[0][1]
        self.assertNotIn('/../', url)
        self.assertNotIn('?x=1', url)

    def test_external_id_must_be_unique(self):
        first = self.make_synced('Unique 1')
        second = self.make_product('Unique 2')
        with self.assertRaises(ValidationError):
            second.rest_external_id = first.rest_external_id

    def test_http_500_marks_failed_and_keeps_data(self):
        product = self.make_product('Server error')
        self.fake.mode = 'http500'
        toast = product.action_rest_create_product()['params']
        self.assertEqual((toast['type'], toast['sticky']), ('danger', True))
        self.assertEqual(product.rest_sync_status, 'failed')
        self.assertIn('500', product.rest_error_message)

    def test_manual_delete_clears_the_external_id(self):
        product = self.make_synced('Manual delete')
        ext_id = product.rest_external_id
        product.action_rest_delete_product()
        self.assertEqual(product.rest_sync_status, 'deleted')
        self.assertFalse(product.rest_external_id)
        self.assertNotIn(ext_id, self.fake.objs)

    # -- view logic -------------------------------------------------------------------------------
    def test_header_button_visibility_truth_table(self):
        arch = etree.fromstring(self.env.ref(
            'product_rest_api_crud.product_template_form_view_inherit_rest_api_crud').arch.encode())
        names = ['action_rest_create_product', 'action_rest_fetch_product',
                 'action_rest_update_product', 'action_rest_delete_product']
        expr = {n: arch.xpath("(//xpath[1]/button[@name='%s'])[1]" % n)[0].get('invisible') for n in names}
        for auto_create in (False, True):
            for auto_write in (False, True):
                for auto_unlink in (False, True):
                    for enabled in (False, True):
                        for ext_id in (False, 'zz1'):
                            ctx = dict(id=1, rest_auto_create=auto_create, rest_auto_write=auto_write,
                                       rest_auto_unlink=auto_unlink, rest_sync_enabled=enabled,
                                       rest_external_id=ext_id)
                            visible = {n: not eval(expr[n], {}, ctx) for n in names}  # noqa: S307 - test only
                            expected = {
                                'action_rest_create_product': enabled and not ext_id and not auto_create,
                                'action_rest_update_product': enabled and bool(ext_id) and not auto_write,
                                'action_rest_delete_product': enabled and bool(ext_id) and not auto_unlink,
                                'action_rest_fetch_product': enabled and bool(ext_id) and not (
                                    auto_create and auto_write and auto_unlink),
                            }
                            self.assertEqual(visible, expected, ctx)
                            if auto_create and auto_write and auto_unlink:
                                self.assertFalse(any(visible.values()), "all auto-sync on: header must be empty")

    def test_bulk_server_actions_exist_and_are_bound(self):
        for xml_id in ('action_product_rest_api_bulk_sync', 'action_product_rest_api_bulk_pull'):
            action = self.env.ref('product_rest_api_crud.' + xml_id)
            self.assertEqual(action.binding_model_id.model, 'product.template')
        self.assertTrue(self.env.ref('product_rest_api_crud.ir_cron_product_rest_api_retry_queue'))
        self.assertTrue(self.env.ref('product_rest_api_crud.ir_cron_product_rest_api_auto_pull'))

    def test_bulk_sync_server_action_posts_and_puts(self):
        new, synced = self.make_product('Bulk new'), self.make_synced('Bulk old')
        self.fake.reset()
        toast = (new | synced).action_rest_bulk_sync()['params']
        self.assertEqual(sorted(self.fake.methods()), ['POST', 'PUT'])
        self.assertIn('Synced: 2', toast['message'])

    def test_registration_takes_a_nowait_row_lock(self):
        product = self.make_product('Lock me')
        with mock.patch.object(type(self.Product), '_rest_lock_rows', autospec=True,
                               side_effect=type(self.Product)._rest_lock_rows) as lock:
            product.action_rest_create_product()
        lock.assert_called_once()
        self.assertEqual(self.fake.methods(), ['POST'])

    def test_a_concurrent_registration_fails_fast_without_calling_the_api(self):
        from psycopg2.errors import LockNotAvailable
        product = self.make_product('Contended')
        with mock.patch.object(type(self.Product), '_rest_lock_rows', side_effect=LockNotAvailable('locked')):
            with self.assertRaises(LockNotAvailable):
                product.action_rest_create_product()
        self.assertEqual(self.fake.calls, [], "the loser must not POST: Odoo retries it after the winner committed")

    def test_the_outbound_key_is_sent_out_but_the_inbound_token_never(self):
        self.set_cfg(key='OUTBOUND-KEY-0123456789', inbound_token='INBOUND-TOKEN-0123456789')
        self.make_synced('Headers')
        sent = [h.get('Authorization') for h in self.fake.headers]
        self.assertEqual(sent, ['Bearer OUTBOUND-KEY-0123456789'])
        self.assertFalse(any('INBOUND-TOKEN' in str(v) for h in self.fake.headers for v in h.values()))
        self.assertTrue(all(h.get('User-Agent', '').startswith('Odoo-ProductRestApiCRUD') for h in self.fake.headers))
