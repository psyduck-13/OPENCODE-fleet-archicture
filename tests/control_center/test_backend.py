import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
from control_center.backend import Backend
from control_center.core import SharedState,active_fraction
from control_center.registry import Endpoint

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        if self.path=='/denied': self.send_response(401); self.end_headers(); return
        if self.path=='/redirect': self.send_response(302); self.send_header('Location','/api/ps'); self.end_headers(); return
        self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers()
        self.wfile.write(json.dumps({'models':[]} if self.path in ('/api/ps','/api/tags') else {}).encode())

class BackendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler); cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True); cls.thread.start()
    @classmethod
    def tearDownClass(cls): cls.server.shutdown(); cls.server.server_close(); cls.thread.join()
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory(); self.state=SharedState()
        self.registry=SimpleNamespace(root=Path(self.folder.name),endpoints={'asus':Endpoint('asus','ASUS',f'http://127.0.0.1:{self.server.server_port}','test','Ollama','test-secret')})
        self.backend=Backend(self.registry,self.state,{},self.folder.name)
    def tearDown(self): self.backend.close(); self.folder.cleanup()
    def test_authenticated_api_and_idle(self):
        with patch.object(self.backend.services,'capability',return_value=(False,'test')): self.backend.poll('asus')
        ep=self.state.snapshot()['endpoints']['asus']; self.assertTrue(ep['connected']); self.assertFalse(ep['active']); self.assertFalse(ep['inference_ready'])
    def test_http_auth_failure(self):
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as caught: self.backend.request('asus','/denied')
        self.assertEqual(caught.exception.code,401)
    def test_credentials_not_redirected(self):
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError): self.backend.request('asus','/redirect')
    def test_stop_protects_tracked_requests(self):
        self.state.event('asus',dict(type='request_start',request='active'))
        with patch.object(self.backend,'poll'),patch.object(self.backend.services,'action') as action:
            self.backend.operate('asus','stop',confirmed=True); action.assert_not_called()
        self.assertIn('Active inference',self.state.events['asus'][-1]['error'])
    def test_unknown_activity_requires_confirmation(self):
        with patch.object(self.backend,'poll'),patch.object(self.backend.services,'action') as action:
            self.backend.operate('asus','stop'); action.assert_not_called()
        self.assertIn('confirmation',self.state.events['asus'][-1]['error'])
    def test_interval_union(self): self.assertAlmostEqual(active_fraction([(0,2),(1,3),(5,7)],1,6),.6)
    def test_short_request_not_lost_between_samples(self):
        import time
        now=time.time(); self.backend.last_sample=now-1
        self.state.event('asus',dict(type='request_start',request='a',ts=now-.8))
        self.state.event('asus',dict(type='request_end',request='a',ts=now-.3))
        self.backend.sample(); self.assertGreater(self.state.samples[-1]['engagement'],0)

if __name__=='__main__': unittest.main()
