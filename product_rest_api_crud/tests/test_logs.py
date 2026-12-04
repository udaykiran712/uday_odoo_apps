# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

from .common import RestApiMixin


@tagged('post_install', '-at_install', 'product_rest_api_crud')
class TestLogs(RestApiMixin, TransactionCase):

    def setUp(self):
        super().setUp()
        self.setup_rest()

    def _rows(self, product):
        return self.Log.search_count([('product_tmpl_id', '=', product.id)])

    def test_retry_queue_gives_up_after_three_attempts(self):
        self.isolate_logs()
        self.set_cfg(auto_create=True)
        self.fake.mode = 'http500'
        product = self.Product.create({'name': 'Never works'})
        self.assertEqual(self._rows(product), 1)
        sizes = []
        for _i in range(6):
            self.Log._process_retry_queue()
            sizes.append(self._rows(product))
        self.assertEqual(sizes[-1], 4, "1 original + exactly 3 retries, got %s" % sizes)
        self.assertEqual(sizes[-1], sizes[-2], "no more attempts after the third retry")
        last = self.Log.search([('product_tmpl_id', '=', product.id), ('state', '=', 'failed')])
        self.assertEqual(last.retry_count, 3)

    def test_retry_never_creates_a_duplicate_remote_record(self):
        self.isolate_logs()
        self.set_cfg(auto_create=True)
        self.fake.mode = 'http500'
        product = self.Product.create({'name': 'Recovers'})
        self.Log._process_retry_queue()
        self.fake.mode = 'ok'
        self.fake.reset()
        self.Log._process_retry_queue()
        self.Log._process_retry_queue()
        mine = [o for o in self.fake.objs.values() if (o.get('data') or {}).get('odoo_id') == product.id]
        self.assertEqual(len(mine), 1, "exactly one remote object, got %s" % len(mine))
        self.assertEqual(product.rest_sync_status, 'success')
        self.assertFalse(self.Log.search([('product_tmpl_id', '=', product.id), ('state', '=', 'failed')]))

    def test_retry_skips_paused_products_and_gets_ignored_by_the_queue(self):
        self.isolate_logs()
        self.set_cfg(auto_create=True)
        self.fake.mode = 'http500'
        product = self.Product.create({'name': 'Paused later'})
        product.with_context(skip_rest_sync=True).rest_sync_enabled = False
        self.fake.mode = 'ok'
        self.fake.reset()
        self.Log._process_retry_queue()
        self.assertEqual(self.fake.calls, [])

    def test_manual_retry_button(self):
        self.set_cfg(auto_create=True)
        self.fake.mode = 'http500'
        product = self.Product.create({'name': 'Manual retry'})
        log = self.Log.search([('product_tmpl_id', '=', product.id)])
        self.fake.mode = 'ok'
        toast = log.action_retry()['params']
        self.assertEqual(toast['type'], 'success')
        self.assertEqual(log.state, 'retried')
        self.assertEqual(product.rest_sync_status, 'success')

    def test_retention_cleanup(self):
        product = self.make_synced('Retention')
        self.env.cr.execute("UPDATE product_rest_api_log SET create_date = now() - interval '45 days' "
                            "WHERE product_tmpl_id = %s", [product.id])
        self.Log.invalidate_model()
        self.assertEqual(self.Log._cleanup_old_logs(days=0), 0, "0 = keep forever")
        self.assertGreaterEqual(self.Log._cleanup_old_logs(days=30), 1)
        self.assertFalse(self.Log.search([('product_tmpl_id', '=', product.id)]), "the old row is purged")

    # -- security -----------------------------------------------------------------------------------
    def test_company_isolation_and_read_only_access(self):
        company_a = self.env.company
        company_b = self.env['res.company'].create({'name': 'REST Test Company B'})
        user = self.env['res.users'].create({
            'name': 'REST internal user', 'login': 'rest_internal_user',
            'company_id': company_a.id, 'company_ids': [(6, 0, [company_a.id])],
            'groups_id': [(6, 0, [self.env.ref('base.group_user').id])],
        })
        vals = {'product_name': 'iso', 'endpoint_url': 'x', 'method': 'GET', 'state': 'success'}
        log_a = self.Log.sudo().create(dict(vals, company_id=company_a.id))
        log_b = self.Log.sudo().create(dict(vals, company_id=company_b.id))
        seen = self.Log.with_user(user).search([('id', 'in', (log_a | log_b).ids)])
        self.assertEqual(seen, log_a, "a user must not see another company's audit rows")
        with self.assertRaises(AccessError):
            log_a.with_user(user).write({'response_status': 200})
        with self.assertRaises(AccessError):
            self.Log.with_user(user).create(dict(vals))
        with self.assertRaises(AccessError):
            log_a.with_user(user).unlink()
