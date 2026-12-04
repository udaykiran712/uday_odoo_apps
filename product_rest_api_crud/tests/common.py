# -*- coding: utf-8 -*-
# Part of Odoo. See LICENSE file for full copyright and licensing details.
"""Shared test helpers: a fake remote REST API (same status codes as restful-api.dev)."""
import json
import re
from unittest import mock

import requests

BASE = 'https://api.restful-api.dev/objects'


class FakeRemote:
    """In-memory stand-in for the external API. ``mode``: ok | http500 | offline | noid."""

    def __init__(self):
        self.objs, self.calls, self.seq, self.mode = {}, [], 0, 'ok'
        self.headers = []

    def reset(self):
        self.calls.clear()
        self.headers.clear()

    def methods(self):
        return [c[0] for c in self.calls]

    @staticmethod
    def _resp(status, body):
        r = requests.models.Response()
        r.status_code = status
        r._content = json.dumps(body).encode()
        r.encoding = 'utf-8'
        r.headers['Content-Type'] = 'application/json'
        return r

    def request(self, method, url, **kw):
        method = method.upper()
        self.calls.append((method, url))
        self.headers.append(dict(kw.get('headers') or {}))
        if self.mode == 'offline':
            raise requests.exceptions.ConnectionError('simulated: connection refused')
        if self.mode == 'http500':
            return self._resp(500, {'error': 'simulated server error'})
        match = re.match(r'^https?://[^/]+/objects(?:/([^/?]+))?(?:\?(.*))?$', url)
        if not match:
            return self._resp(404, {'error': 'bad url'})
        oid, query = match.group(1), match.group(2)
        body = kw.get('json') or {}
        if method == 'POST':
            self.seq += 1
            if self.mode == 'noid':
                return self._resp(200, {'name': body.get('name'), 'data': body.get('data')})
            nid = 'zz%04d' % self.seq
            self.objs[nid] = {'id': nid, 'name': body.get('name'), 'data': body.get('data')}
            return self._resp(200, dict(self.objs[nid], createdAt='2026-01-01T00:00:00Z'))
        if method == 'GET':
            if oid:
                if oid in self.objs:
                    return self._resp(200, self.objs[oid])
                return self._resp(404, {'error': 'Oject with id=%s was not found.' % oid})
            ids = re.findall(r'id=([^&]+)', query or '')
            return self._resp(200, [self.objs[i] for i in ids if i in self.objs] if ids else list(self.objs.values()))
        if method == 'PUT':
            if oid not in self.objs:
                return self._resp(404, {'error': "The Object with id = %s doesn't exist." % oid})
            self.objs[oid] = {'id': oid, 'name': body.get('name'), 'data': body.get('data')}
            return self._resp(200, dict(self.objs[oid], updatedAt='2026-01-01T00:00:00Z'))
        if method == 'DELETE':
            if oid not in self.objs:
                return self._resp(404, {'error': "Object with id = %s doesn't exist." % oid})
            del self.objs[oid]
            return self._resp(200, {'message': 'Object with id = %s has been deleted.' % oid})
        return self._resp(405, {})


class RestApiMixin:
    """Patches ``requests`` with a FakeRemote and offers configuration / product helpers."""

    def setup_rest(self):
        self.fake = FakeRemote()
        for target in ('requests.request', 'requests.api.request'):
            patcher = mock.patch(target, side_effect=self.fake.request)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.icp = self.env['ir.config_parameter'].sudo()
        self.Product = self.env['product.template']
        self.Log = self.env['product.rest.api.log']
        self.set_cfg()

    def set_cfg(self, auto_create=False, auto_write=False, auto_unlink=False, auto_pull=False,
                key='', inbound_token='', url=BASE, retention='30', timeout='15'):
        for name, value in {
            'url': url, 'key': key, 'inbound_token': inbound_token, 'timeout': timeout, 'auto_create': str(auto_create),
            'auto_write': str(auto_write), 'auto_unlink': str(auto_unlink), 'auto_pull': str(auto_pull),
            'log_retention_days': retention,
        }.items():
            self.icp.set_param('product_rest_api.%s' % name, value)

    def isolate_catalog(self):
        """Pause every pre-existing product so catalog-wide actions only see the products of the test.

        Tests must pass on any database (demo data, a customer copy with thousands of products...).
        """
        self.env.cr.execute("UPDATE product_template SET rest_sync_enabled = false")
        self.Product.invalidate_model(['rest_sync_enabled'])

    def isolate_logs(self):
        """Close every pre-existing failed log so the retry queue only sees the logs of the test."""
        self.env.cr.execute("UPDATE product_rest_api_log SET state = 'retried' WHERE state = 'failed'")
        self.Log.invalidate_model(['state'])

    def make_product(self, name='Rest Test', **vals):
        """Product WITHOUT any API call (and without the internal skip flag on the returned record)."""
        base = {'name': name, 'list_price': 10.0, 'standard_price': 4.0}
        base.update(vals)
        created = self.Product.with_context(skip_rest_sync=True).create(base)
        return self.Product.browse(created.id)

    def make_synced(self, name='Rest Synced', **vals):
        """Product registered through POST on the fake remote (auto flags untouched)."""
        product = self.make_product(name, **vals)
        product.action_rest_create_product()
        return self.Product.browse(product.id)
