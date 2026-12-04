# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.
{
    'name': 'Product Catalog REST API Full CRUD Synchronizer',
    'version': '18.0.1.0.0',
    'category': 'Sales/Products',
    'summary': 'Two-way REST API sync (POST, GET, PUT, DELETE) for the product catalog, '
               'with audit logs, retry queue and secure inbound endpoints.',
    'author': 'Gardas Uday Kiran',
    'maintainer': 'Gardas Uday Kiran',
    'website': 'https://www.linkedin.com/in/udaykirangardas',
    'license': 'LGPL-3',
    'depends': ['product', 'stock', 'bus'],
    'external_dependencies': {'python': ['requests']},
    'data': [
        'security/ir.model.access.csv',
        'security/product_rest_api_security.xml',
        'data/ir_server_action_data.xml',
        'data/ir_cron_data.xml',
        'views/product_rest_api_log_views.xml',
        'views/product_template_views.xml',
        'views/res_config_settings_views.xml',
    ],
    'images': ['static/description/banner.gif'],
    'installable': True,
    'application': False,
    'auto_install': False,
}
