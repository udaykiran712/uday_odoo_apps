# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

from odoo.tests import TransactionCase, tagged

from .common import RestApiMixin


@tagged('post_install', '-at_install', 'product_rest_api_crud')
class TestPull(RestApiMixin, TransactionCase):

    def setUp(self):
        super().setUp()
        self.setup_rest()

    def test_single_pull_maps_fields_without_outbound_loop(self):
        self.set_cfg(auto_write=True)
        product = self.make_synced('Pull me')
        self.fake.objs[product.rest_external_id].update({
            'name': 'Remote name',
            'data': {'sku': 'R-1', 'list_price': 77.5, 'standard_price': 33.0, 'barcode': 'R-BAR-1', 'active': True}})
        self.fake.reset()
        product.action_rest_fetch_product()
        self.assertEqual(self.fake.methods(), ['GET'], "a pull must never trigger a PUT")
        self.assertEqual((product.name, product.default_code, product.list_price, product.standard_price,
                          product.barcode), ('Remote name', 'R-1', 77.5, 33.0, 'R-BAR-1'))
        self.assertEqual(product.rest_last_method, 'GET')

    def test_flat_json_is_understood(self):
        product = self.make_synced('Flat')
        changed = product._apply_remote_json_to_product({'name': 'Flat 2', 'list_price': 5, 'sku': 'F2'})
        self.assertTrue(changed)
        self.assertEqual((product.name, product.list_price, product.default_code), ('Flat 2', 5.0, 'F2'))

    def test_invalid_numbers_are_ignored_when_pulling_and_rejected_when_strict(self):
        product = self.make_synced('Numbers', list_price=11)
        product._apply_remote_json_to_product({'data': {'list_price': 'nan', 'standard_price': 'abc'}})
        self.assertEqual(product.list_price, 11)
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            product._apply_remote_json_to_product({'list_price': 'nan'}, strict=True)

    def test_bulk_pull_uses_one_batched_get(self):
        first, second = self.make_synced('Batch 1'), self.make_synced('Batch 2')
        self.fake.objs[first.rest_external_id]['name'] = 'Batch 1 remote'
        self.fake.reset()
        toast = (first | second).action_pull_all_synced_products()['params']
        self.assertEqual(self.fake.methods(), ['GET'])
        self.assertIn('id=', self.fake.calls[0][1])
        self.assertEqual(first.name, 'Batch 1 remote')
        self.assertIn('Updated: 1', toast['message'])

    def test_vanished_remote_record_is_flagged_failed(self):
        product = self.make_synced('Vanished')
        del self.fake.objs[product.rest_external_id]
        product.action_pull_all_synced_products()
        self.assertEqual(product.rest_sync_status, 'failed')
        self.assertIn('not found', product.rest_error_message)

    def test_one_constraint_violation_does_not_abort_the_pull(self):
        first, bad = self.make_synced('Fine'), self.make_synced('Bad')
        self.make_product('Barcode owner', barcode='DUP-BAR')
        self.fake.objs[first.rest_external_id]['name'] = 'Fine remote'
        self.fake.objs[bad.rest_external_id]['data']['barcode'] = 'DUP-BAR'
        self.fake.objs[bad.rest_external_id]['name'] = 'Bad remote'
        (first | bad).action_pull_all_synced_products()
        self.assertEqual(first.name, 'Fine remote', "the healthy product is still updated")
        self.assertEqual(bad.rest_sync_status, 'failed')
        self.assertEqual(bad.name, 'Bad', "the failing product keeps its previous values")

    def test_single_pull_with_constraint_violation_is_a_toast_not_a_crash(self):
        product = self.make_synced('Single bad')
        self.make_product('Owner', barcode='DUP-2')
        self.fake.objs[product.rest_external_id]['data']['barcode'] = 'DUP-2'
        toast = product.action_rest_fetch_product()['params']
        self.assertEqual(toast['type'], 'danger')
        self.assertEqual(product.rest_sync_status, 'failed')

    def test_cron_only_logs_changes_and_respects_the_switch(self):
        self.isolate_catalog()
        product = self.make_synced('Cron')
        self.set_cfg(auto_pull=False)
        self.fake.reset()
        self.assertFalse(self.Product._cron_auto_pull_synced_products())
        self.assertEqual(self.fake.calls, [])
        self.set_cfg(auto_pull=True)
        logs_before = self.Log.search_count([('product_tmpl_id', '=', product.id), ('method', '=', 'GET')])
        self.Product._cron_auto_pull_synced_products()
        self.assertEqual(self.Log.search_count([('product_tmpl_id', '=', product.id), ('method', '=', 'GET')]),
                         logs_before, "unchanged products must not flood the audit log")
        self.fake.objs[product.rest_external_id]['name'] = 'Cron changed'
        self.Product._cron_auto_pull_synced_products()
        self.assertEqual(product.name, 'Cron changed')
        self.assertEqual(self.Log.search_count([('product_tmpl_id', '=', product.id), ('method', '=', 'GET')]),
                         logs_before + 1)
