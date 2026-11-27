import asyncio
import hashlib
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from terminal_launcher import state_directory
from web_security import CHART_SHA256, install_web_security, page_content

ROOT = Path(__file__).resolve().parents[1]


async def request(app, path='/', host='127.0.0.1:8790', method='GET'):
    events = []
    first = True
    async def receive():
        nonlocal first
        if first:
            first = False
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        await asyncio.sleep(1)
        return {'type': 'http.disconnect'}
    async def send(event):
        events.append(event)
    await app({'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
               'http_version': '1.1', 'method': method, 'scheme': 'http',
               'path': path, 'raw_path': path.encode(), 'query_string': b'',
               'root_path': '', 'headers': [(b'host', host.encode())],
               'client': ('127.0.0.1', 45000), 'server': ('127.0.0.1', 8790)}, receive, send)
    status = next(e for e in events if e['type'] == 'http.response.start')
    return status['status'], dict(status['headers']), b''.join(e.get('body', b'') for e in events)


class WebSecurityTests(unittest.TestCase):
    def test_chart_integrity_and_offline_html(self):
        self.assertEqual(hashlib.sha256((ROOT/'assets/lightweight-charts.js').read_bytes()).hexdigest(), CHART_SHA256)
        page, headers = page_content(ROOT)
        self.assertIn('src="/assets/lightweight-charts.js"', page)
        self.assertNotRegex(page, r'<script[^>]+src=[\"\']https?://')
        self.assertNotRegex(page, r'\son(?:click|change|input|submit|load)\s*=')
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertNotIn("script-src 'unsafe-inline'", headers['Content-Security-Policy'])
        self.assertIn('sha256-', headers['Content-Security-Policy'])

    def test_host_guard_applies_even_to_static_assets(self):
        app = FastAPI()
        install_web_security(app, ROOT)
        install_web_security(app, ROOT)
        for path in ('/', '/assets/lightweight-charts.js', '/api/status'):
            status, _, _ = asyncio.run(request(app, path, 'attacker.example'))
            self.assertEqual(status, 400)
        status, headers, body = asyncio.run(request(app))
        self.assertEqual(status, 200)
        self.assertIn(b'content-security-policy', headers)
        self.assertTrue(body)
        status, headers, body = asyncio.run(request(app, '/assets/lightweight-charts.js'))
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(body).hexdigest(), CHART_SHA256)

    def test_existing_private_state_is_preserved_in_place(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            legacy = root/'.local/state'
            legacy.mkdir(parents=True)
            sentinel = legacy/'private-marker'
            sentinel.write_text('untouched')
            self.assertEqual(state_directory(root), legacy)
            self.assertEqual(sentinel.read_text(), 'untouched')
            configured = root/'custom-private'
            os.environ['MCP_TERMINAL_HOME'] = str(configured)
            self.assertEqual(state_directory(root), configured)
            self.assertFalse(configured.exists())
            os.environ['MCP_TERMINAL_HOME'] = 'relative'
            with self.assertRaises(ValueError):
                state_directory(root)


if __name__ == '__main__':
    unittest.main()
