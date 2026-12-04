# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.
"""Everything here runs as REAL users. A TransactionCase runs as the superuser, which skips every access
check: bugs such as a missing access right only show up when a genuine user clicks the button."""

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

from .common import RestApiMixin


@tagged('post_install', '-at_install', 'product_rest_api_crud')
class TestPermissions(RestApiMixin, TransactionCase):

    def setUp(self):
        super().setUp()
        self.setup_rest()
        self.admin = self._user('rest_perm_admin', 'base.group_user', 'base.group_system',
                                'product.group_product_manager')
        self.manager = self._user('rest_perm_manager', 'base.group_user', 'product.group_product_manager')
        self.plain = self._user('rest_perm_plain', 'base.group_user')

    def _user(self, login, *group_xmlids):
        return self.env['res.users'].create({
            'name': login, 'login': login,
            'groups_id': [(6, 0, [self.env.ref(x).id for x in group_xmlids])],
        })

    # -- administrator: every Settings button, no superuser powers -------------------------------------
    def test_administrator_can_use_every_settings_button(self):
        self.set_cfg(auto_create=False)
        self.make_product('Admin bulk target')
        Settings = self.env['res.config.settings'].with_user(self.admin)
        cfg = Settings.create({'product_rest_api_url': 'https://api.restful-api.dev/objects',
                               'product_rest_timeout': 15, 'product_rest_log_retention_days': 30})
        self.assertEqual(cfg.action_test_rest_connection()['params']['type'], 'success')
        self.assertTrue(cfg.action_sync_all_unsynced_products())
        self.assertTrue(cfg.action_pull_all_synced_products())
        self.assertEqual(cfg.action_open_local_rest_api_products()['type'], 'ir.actions.act_url')
        cfg.action_open_external_rest_api_products()
        cfg.action_clear_old_rest_logs()

    def test_administrator_can_generate_show_copy_and_clear_the_token_dialog(self):
        """Regression: the first version opened a wizard model that had no access rights ('Access Error')."""
        Settings = self.env['res.config.settings'].with_user(self.admin)
        cfg = Settings.create({'product_rest_api_url': 'https://api.restful-api.dev/objects'})
        generated = cfg.action_generate_inbound_token()
        token = self.icp.get_param('product_rest_api.inbound_token')
        self.assertEqual(generated['res_model'], 'res.config.settings')
        # what the browser does next: open the dialog form as that very user
        dialog = Settings.browse(generated['res_id'])
        self.assertEqual(dialog.read(['product_rest_inbound_token_display'])[0]['product_rest_inbound_token_display'], token)
        view = Settings.get_view(view_id=generated['views'][0][0], view_type='form')
        self.assertIn('CopyClipboardChar', view['arch'])
        self.assertEqual(dialog.action_token_dialog_done()['tag'], 'reload')
        shown = cfg.action_show_inbound_token()
        self.assertEqual(Settings.browse(shown['res_id']).product_rest_inbound_token_display, token)
        cfg.action_clear_inbound_token()
        self.assertFalse(self.icp.get_param('product_rest_api.inbound_token'))

    def test_only_administrators_reach_the_settings_and_so_the_token(self):
        for user in (self.manager, self.plain):
            with self.assertRaises(AccessError):
                self.env['res.config.settings'].with_user(user).create({})

    # -- product manager: the full auto-sync flow as a real user ---------------------------------------------
    def test_product_manager_runs_the_whole_auto_sync_flow(self):
        self.set_cfg(auto_create=True, auto_write=True, auto_unlink=True)
        Product = self.Product.with_user(self.manager)
        product = Product.create({'name': 'Created by a real user', 'list_price': 5})
        self.assertEqual(self.fake.methods(), ['POST'])
        self.assertEqual(product.rest_sync_status, 'success')
        product.write({'list_price': 9})
        self.assertEqual(self.fake.methods(), ['POST', 'PUT'])
        product.write({'rest_sync_enabled': False})
        product.write({'rest_sync_enabled': True})
        self.assertEqual(self.fake.methods(), ['POST', 'PUT', 'PUT'])
        logs = self.Log.with_user(self.manager).search([('product_tmpl_id', '=', product.id)])
        self.assertEqual(len(logs), 3, "the user reads the audit rows that the engine wrote for them")
        with self.assertRaises(AccessError):
            logs[0].write({'response_status': 1})
        ext_id = product.rest_external_id
        product.unlink()
        self.assertEqual(self.fake.methods()[-1], 'DELETE')
        self.assertNotIn(ext_id, self.fake.objs)

    def test_product_manager_manual_buttons_and_pull(self):
        product = self.make_product('Manual buttons').with_user(self.manager)
        product.action_rest_create_product()
        self.fake.objs[product.rest_external_id]['name'] = 'Changed remotely'
        product.action_rest_fetch_product()
        self.assertEqual(product.name, 'Changed remotely')
        product.action_rest_update_product()
        product.action_rest_delete_product()
        self.assertEqual(product.rest_sync_status, 'deleted')
        self.Product.with_user(self.manager).browse(product.id).action_pull_all_synced_products()

    def test_plain_internal_user_can_read_the_sync_state_but_not_the_secrets(self):
        product = self.make_synced('Readable by everyone')
        as_plain = product.with_user(self.plain)
        self.assertEqual(as_plain.rest_sync_status, 'success')
        self.assertEqual(as_plain.rest_api_log_count, 1)
        self.assertEqual(len(as_plain.rest_log_ids), 1)
        with self.assertRaises(AccessError):
            as_plain.rest_log_ids.write({'response_status': 500})
        self.assertNotIn('product_rest_api.key', as_plain.read(['name'])[0], "keys are never part of product data")

    def test_administrator_sees_the_right_token_badge_on_page_load(self):
        spec = {'product_rest_inbound_token_set': {}, 'company_id': {'fields': {'display_name': {}}}}
        Settings = self.env['res.config.settings'].with_user(self.admin)
        self.set_cfg(inbound_token='admin-visible-token-0123456789')
        self.assertIs(Settings.onchange({}, [], spec)['value']['product_rest_inbound_token_set'], True)
        self.set_cfg(inbound_token='')
        self.assertIs(Settings.onchange({}, [], spec)['value']['product_rest_inbound_token_set'], False)
