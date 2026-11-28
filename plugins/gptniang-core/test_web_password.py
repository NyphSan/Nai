import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import visible_panel as panel
import web_password as passwords


class PasswordTests(unittest.TestCase):
    def test_verifier_persists_without_plaintext_and_refuses_invalid_data(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'password.json'
            passwords.set_password('fixture-password', path)
            self.assertNotIn('fixture-password', path.read_text())
            self.assertTrue(passwords.verify_password('fixture-password', path))
            self.assertFalse(passwords.verify_password('wrong', path))
            self.assertFalse(passwords.verify_password('\ud800', path))
            path.write_text('[]')
            self.assertFalse(passwords.verify_password('fixture-password', path))

    def test_real_http_password_session_csrf_origin_limit_and_legacy_shortcut(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / 'password.json'
            passwords.set_password('fixture-password', path)
            with patch.object(passwords, 'password_path', return_value=path), \
                 patch.object(panel, '_sessions', {}), patch.object(panel, '_pairings', {}), \
                 patch.object(panel, '_password_attempts', []), \
                 patch.object(panel, '_persona_snapshot', return_value={'status':'fixture'}):
                server = ThreadingHTTPServer(('127.0.0.1', 0), panel.Handler)
                port = server.server_address[1]
                with patch.object(panel, '_listener_descriptor', return_value={'port':port,'token':'local-'+'x'*40}):
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    def request(body=None, token=None, origin=True, csrf=True):
                        conn = http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                        headers = {'Content-Type':'application/json'}
                        if origin: headers['Origin']=f'http://127.0.0.1:{port}'
                        if token:
                            headers['Authorization']='Bearer '+token
                            if csrf: headers['X-CSRF-Token']=token
                        conn.request('POST' if body is not None else 'GET',
                                     '/api/session' if body is not None else '/api/persona-status',
                                     json.dumps(body) if body is not None else None, headers)
                        response=conn.getresponse(); status=response.status; data=json.loads(response.read());conn.close()
                        return status,data
                    try:
                        self.assertEqual(request({'password':'wrong'})[0],403)
                        self.assertEqual(request({'password':'fixture-password'},origin=False)[0],403)
                        status,data=request({'password':'fixture-password'})
                        self.assertEqual(status,200); token=data['token']
                        self.assertEqual(request(token=token)[0],200)
                        self.assertEqual(request(token=token,csrf=False)[0],403)
                        for _ in range(4):self.assertEqual(request({'password':'wrong'})[0],403)
                        self.assertEqual(request({'password':'wrong'})[0],429)
                        code='c'*43;panel._pairings[code]=time.monotonic()+30
                        self.assertEqual(request({'code':code})[0],200)
                    finally:
                        server.shutdown();server.server_close();thread.join(timeout=3)
