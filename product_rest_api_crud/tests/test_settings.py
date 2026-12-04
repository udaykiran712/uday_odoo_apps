# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged

from .common import BASE, RestApiMixin


@tagged('post_install', '-at_install', 'product_rest_api_crud')
class TestSettings(RestApiMixin, TransactionCase):

    def setUp(self):
        super().setUp()
        self.setup_rest()
        self.Settings = self.env['res.config.settings']
        self.vals = {
            'product_rest_api_url': BASE + '/', 'product_rest_api_key': 'new-key',
            'product_rest_timeout': 20,
            'product_rest_auto_create': True, 'product_rest_auto_write': True,
            'product_rest_auto_unlink': True, 'product_rest_auto_pull': True,
            'product_rest_log_retention_days': 7,
        }

    def test_buttons_persist_unsaved_values(self):
        self.set_cfg(key='old-key', inbound_token='inbound-token-0123456789')
        cfg = self.Settings.create(self.vals)
        self.assertEqual(self.icp.get_param('product_rest_api.timeout'), '15', "nothing stored before a button")
        result = cfg.action_test_rest_connection()['params']
        self.assertEqual(result['type'], 'success')
        self.assertIn(' ms', result['message'])
        stored = {k: self.icp.get_param('product_rest_api.' + k) for k in (
            'url', 'key', 'timeout', 'auto_create', 'auto_write', 'auto_unlink', 'auto_pull', 'log_retention_days')}
        self.assertEqual(stored, {
            'url': BASE, 'key': 'new-key', 'timeout': '20', 'auto_create': 'True', 'auto_write': 'True',
            'auto_unlink': 'True', 'auto_pull': 'True', 'log_retention_days': '7'})
        self.assertEqual(self.icp.get_param('product_rest_api.inbound_token'), 'inbound-token-0123456789',
                         "the inbound token is never touched by the form")

    def test_emptying_the_key_really_clears_it(self):
        self.set_cfg(key='old-key')
        self.Settings.create(dict(self.vals, product_rest_api_key=False)).action_test_rest_connection()
        self.assertFalse(self.icp.get_param('product_rest_api.key'))

    def test_connection_failure_toasts_are_red_and_sticky(self):
        cfg = self.Settings.create(self.vals)
        for mode in ('http500', 'offline'):
            self.fake.mode = mode
            params = cfg.action_test_rest_connection()['params']
            self.assertEqual((params['type'], params['sticky']), ('danger', True), mode)

    def test_only_http_urls_are_accepted(self):
        with self.assertRaises(ValidationError):
            self.Settings.create(dict(self.vals, product_rest_api_url='file:///etc/passwd'))
        with self.assertRaises(ValidationError):
            self.Settings.create(dict(self.vals, product_rest_api_url='ftp://example.com/x'))

    def test_open_url_actions(self):
        self.isolate_catalog()
        cfg = self.Settings.create(self.vals)
        local = cfg.action_open_local_rest_api_products()
        self.assertEqual((local['url'], local['target']), ('/api/v1/products', 'new'))
        product = self.make_synced('Visible on API')
        external = cfg.action_open_external_rest_api_products()
        self.assertEqual(external['type'], 'ir.actions.act_url')
        self.assertIn('id=%s' % product.rest_external_id, external['url'])

    def test_sync_all_unsynced_skips_paused_products(self):
        self.isolate_catalog()
        cfg = self.Settings.create(self.vals)
        first, second = self.make_product('Bulk 1'), self.make_product('Bulk 2')
        paused = self.make_product('Bulk paused', rest_sync_enabled=False)
        self.fake.reset()
        toast = cfg.action_sync_all_unsynced_products()['params']
        self.assertEqual(toast['type'], 'success')
        self.assertTrue(first.rest_external_id and second.rest_external_id)
        self.assertFalse(paused.rest_external_id)
        self.assertEqual(self.fake.methods().count('POST'), 2)

    def test_clear_old_logs_button(self):
        cfg = self.Settings.create(dict(self.vals, product_rest_log_retention_days=7))
        product = self.make_synced('Log owner')
        self.env.cr.execute("UPDATE product_rest_api_log SET create_date = now() - interval '30 days' "
                            "WHERE product_tmpl_id = %s", [product.id])
        self.Log.invalidate_model()
        toast = cfg.action_clear_old_rest_logs()['params']
        self.assertEqual(toast['type'], 'success')
        self.assertFalse(self.Log.search([('product_tmpl_id', '=', product.id)]))

    # -- inbound token: never part of the form, shown in a copyable dialog ---------------------------
    OLD_TOKEN = 'old-inbound-token-0123456789'

    def test_the_token_is_not_a_field_of_the_settings_form(self):
        self.assertNotIn('product_rest_inbound_token', self.Settings._fields)
        self.set_cfg(inbound_token='')
        self.assertFalse(self.Settings.create(self.vals).product_rest_inbound_token_set)
        self.set_cfg(inbound_token=self.OLD_TOKEN)
        self.assertTrue(self.Settings.create(self.vals).product_rest_inbound_token_set)
        self.set_cfg(inbound_token='short')
        self.assertFalse(self.Settings.create(self.vals).product_rest_inbound_token_set,
                         "a token below the minimum length does not count as configured")

    def test_generate_shows_the_token_in_a_copyable_dialog(self):
        self.set_cfg(inbound_token=self.OLD_TOKEN)
        cfg = self.Settings.create(self.vals)
        action = cfg.action_generate_inbound_token()
        token = self.icp.get_param('product_rest_api.inbound_token')
        self.assertGreaterEqual(len(token), 32)
        self.assertNotEqual(token, self.OLD_TOKEN)
        self.assertEqual((action['type'], action['target'], action['res_model'], action['res_id']),
                         ('ir.actions.act_window', 'new', 'res.config.settings', cfg.id),
                         "the dialog is a view of the settings record itself: no extra model, no access rights")
        self.assertEqual(cfg.product_rest_inbound_token_display, token)
        self.assertEqual(cfg.action_token_dialog_done()['tag'], 'reload', "closing the dialog refreshes the settings page")
        self.assertNotEqual(token, self.icp.get_param('product_rest_api.key'), "tokens are independent")

    def test_a_stale_settings_form_can_never_overwrite_the_token(self):
        """Regression: the form record created before 'Generate' still held the old value."""
        self.set_cfg(inbound_token=self.OLD_TOKEN)
        stale = self.Settings.create(self.vals)
        stale.action_generate_inbound_token()
        new_token = self.icp.get_param('product_rest_api.inbound_token')
        stale.action_test_rest_connection()
        stale._persist_current_settings()
        stale.action_sync_all_unsynced_products()
        self.assertEqual(self.icp.get_param('product_rest_api.inbound_token'), new_token)

    def test_show_and_clear_the_token(self):
        self.set_cfg(inbound_token='')
        cfg = self.Settings.create(self.vals)
        self.assertEqual(cfg.action_show_inbound_token()['params']['type'], 'warning')
        self.set_cfg(inbound_token=self.OLD_TOKEN)
        action = cfg.action_show_inbound_token()
        self.assertEqual((action['res_model'], action['res_id']), ('res.config.settings', cfg.id))
        self.assertEqual(cfg.product_rest_inbound_token_display, self.OLD_TOKEN)
        self.assertEqual(cfg.action_clear_inbound_token()['tag'], 'reload')
        self.assertFalse(self.icp.get_param('product_rest_api.inbound_token'))

    # -- views: regression tests for what was reported in the browser -----------------------------------
    def _arch(self, xml_id):
        from lxml import etree
        return etree.fromstring(self.env.ref('product_rest_api_crud.' + xml_id).arch.encode())

    def test_every_auto_sync_switch_is_a_labelled_setting(self):
        """A boolean must be the field of its own <setting>, otherwise Odoo draws a bare checkbox."""
        arch = self._arch('res_config_settings_view_form_product_rest_api_crud')
        for name in ('product_rest_auto_create', 'product_rest_auto_write',
                     'product_rest_auto_unlink', 'product_rest_auto_pull'):
            owners = arch.xpath("//setting[field[@name='%s']]" % name)
            self.assertEqual(len(owners), 1, "%s must be the field of exactly one <setting>" % name)
            self.assertTrue(owners[0].get('help'), "%s needs a description" % name)
            self.assertFalse(arch.xpath("//div[contains(@class, 'content-group')]//field[@name='%s']" % name),
                             "%s must not sit inside a generic content block (renders without label)" % name)

    def test_the_token_dialog_uses_the_copy_widget_and_the_settings_form_has_no_token_input(self):
        dialog = self._arch('res_config_settings_view_form_product_rest_token_dialog')
        self.assertTrue(dialog.xpath("//field[@name='product_rest_inbound_token_display'][@widget='CopyClipboardChar']"))
        self.assertTrue(dialog.xpath("//button[@name='action_token_dialog_done']"))
        view = self.env.ref('product_rest_api_crud.res_config_settings_view_form_product_rest_token_dialog')
        self.assertGreater(view.priority, 16, "must never be picked as the default Settings form")
        self.assertNotIn('js_class', dialog.attrib)
        settings_arch = self._arch('res_config_settings_view_form_product_rest_api_crud')
        self.assertFalse(settings_arch.xpath("//field[@name='product_rest_inbound_token']"))
        self.assertFalse(settings_arch.xpath("//field[@name='product_rest_inbound_token_display']"),
                         "the token is never part of the Settings form")
        for button in ('action_generate_inbound_token', 'action_show_inbound_token', 'action_clear_inbound_token'):
            self.assertTrue(settings_arch.xpath("//button[@name='%s']" % button), button)

    # -- regression: the badge flipped to "No token" on every page load ---------------------------------------
    PAGE_LOAD_SPEC = {'product_rest_inbound_token_set': {}, 'product_rest_auto_create': {},
                      'company_id': {'fields': {'display_name': {}}}}

    def test_the_token_badge_is_correct_on_the_very_first_page_load(self):
        """The browser opens Settings with onchange({}, [], spec): a computed field WITHOUT a dependency
        keeps its initial False there, so the page said 'No token' although a token existed."""
        self.set_cfg(inbound_token=self.OLD_TOKEN)
        loaded = self.Settings.onchange({}, [], self.PAGE_LOAD_SPEC)['value']
        self.assertIs(loaded['product_rest_inbound_token_set'], True)
        self.set_cfg(inbound_token='')
        loaded = self.Settings.onchange({}, [], self.PAGE_LOAD_SPEC)['value']
        self.assertIs(loaded['product_rest_inbound_token_set'], False)
        self.set_cfg(inbound_token='too-short')
        loaded = self.Settings.onchange({}, [], self.PAGE_LOAD_SPEC)['value']
        self.assertIs(loaded['product_rest_inbound_token_set'], False, "a token below the minimum is not 'configured'")

    def test_every_computed_settings_field_of_this_module_declares_a_dependency(self):
        for name, field in self.Settings._fields.items():
            if name.startswith('product_rest') and field.compute and not field.store:
                self.assertTrue(self.registry.field_depends.get(field),
                                "%s needs @api.depends(...) or it is stuck at False after a page load" % name)

    def test_the_badge_survives_generate_then_page_load(self):
        self.set_cfg(inbound_token='')
        cfg = self.Settings.create(self.vals)
        cfg.action_generate_inbound_token()
        loaded = self.Settings.onchange({}, [], self.PAGE_LOAD_SPEC)['value']
        self.assertIs(loaded['product_rest_inbound_token_set'], True, "reload after Generate must show 'configured'")
        cfg.action_clear_inbound_token()
        loaded = self.Settings.onchange({}, [], self.PAGE_LOAD_SPEC)['value']
        self.assertIs(loaded['product_rest_inbound_token_set'], False)
