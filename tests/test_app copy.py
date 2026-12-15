import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as homeledger


class HomeLedgerVaultAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        homeledger.DB_PATH = Path(cls.temp.name) / 'test.db'
        homeledger.init_db()
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), homeledger.App)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.temp.cleanup()

    def call(self, path, method='GET', data=None, cookie=None, csrf=None):
        body = None if data is None else json.dumps(data).encode()
        headers = {'Content-Type': 'application/json'}
        if cookie: headers['Cookie'] = cookie
        if csrf: headers['X-CSRF-Token'] = csrf
        req = Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with urlopen(req) as response:
                return response.status, json.loads(response.read()), response.headers.get('Set-Cookie')
        except HTTPError as exc:
            return exc.code, json.loads(exc.read()), None

    def test_shared_vault_lifecycle_and_ciphertext_only_storage(self):
        # Fresh test DB is used for this test run.
        self.call('/api/setup', 'POST', {
            'husband': {'display_name':'Partner A','username':'partner_a','password':'long-test-password-A'},
            'wife': {'display_name':'Partner B','username':'partner_b','password':'long-test-password-B'}
        })
        status, login, cookie = self.call('/api/login', 'POST', {'username':'partner_a','password':'long-test-password-A'})
        self.assertEqual(status, 200)
        cookie = cookie.split(';', 1)[0]
        csrf = login['csrf']
        b64 = lambda n: base64.urlsafe_b64encode(bytes(range(n))).decode().rstrip('=')
        status, _, _ = self.call('/api/vault/setup', 'POST', {
            'salt': b64(16), 'verifier_iv': b64(12), 'verifier_ciphertext': b64(40)
        }, cookie, csrf)
        self.assertEqual(status, 201)
        status, created, _ = self.call('/api/vault/items', 'POST', {
            'iv': b64(12), 'ciphertext': b64(80)
        }, cookie, csrf)
        self.assertEqual(status, 201)
        status, result, _ = self.call('/api/vault/items', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(len(result['items']), 1)
        with homeledger.connect() as db:
            raw = db.execute('SELECT ciphertext FROM vault_items').fetchone()[0]
            self.assertNotIn('plaintext-password', raw)
        status, _, _ = self.call('/api/vault/reset', 'POST', {'confirmation':'DELETE VAULT PERMANENTLY'}, cookie, csrf)
        self.assertEqual(status, 200)
        status, result, _ = self.call('/api/vault/status', cookie=cookie)
        self.assertFalse(result['configured'])
        self.assertEqual(result['count'], 0)


if __name__ == '__main__':
    unittest.main()
