"""F-001, F-002: isolated loopback HTTP tests; no browser/real bsk calls."""
import base64
import contextlib
import http.client
import importlib.util
import json
import os
import pathlib
import threading
import unittest
from unittest import mock
from http.server import ThreadingHTTPServer

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / 'skills' / 'chatgpt-review' / 'scripts'


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def server_for(handler):
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def send(port, method, path, data=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    conn.request(method, path, body=json.dumps(data) if data is not None else None,
                 headers=headers or {})
    response = conn.getresponse()
    status = response.status
    body = response.read()
    conn.close()
    return status, body


class HttpSecurityTests(unittest.TestCase):
    def setUp(self):
        self.bridge = load('bsk_bridge')
        self.hub = load('review_monitor_hub')
        self.token = 't' * 40
        self.bridge_handler = type('TestBridge', (self.bridge.BridgeHandler,), {
            'token': self.token, 'executable': 'bsk'})

    def test_f001_unauthorized_command_is_never_spawned(self):
        with server_for(self.bridge_handler) as port, mock.patch.object(self.bridge.subprocess, 'run') as spawned:
            status, _ = send(port, 'POST', '/run', {'cmd':['python', '-c', 'print(1)']},
                             {'Content-Type':'application/json'})
        self.assertEqual(status, 401)
        spawned.assert_not_called()

    def test_f001_authenticated_non_bsk_program_is_rejected(self):
        h = {'Authorization': 'Bearer ' + self.token, 'Content-Type':'application/json'}
        with server_for(self.bridge_handler) as port, mock.patch.object(self.bridge.subprocess, 'run') as spawned:
            status, _ = send(port, 'POST', '/run', {'cmd':['python', '-c', 'print(1)']}, h)
        self.assertEqual(status, 403)
        spawned.assert_not_called()

    def test_f001_allowlisted_bsk_operation_works(self):
        h = {'Authorization': 'Bearer ' + self.token, 'Content-Type':'application/json'}
        fake = mock.Mock(returncode=0, stdout='{}', stderr='')
        with server_for(self.bridge_handler) as port, mock.patch.object(self.bridge.subprocess, 'run', return_value=fake) as spawned:
            status, body = send(port, 'POST', '/run', {'cmd':['bsk','status','--json']}, h)
        self.assertEqual(status, 200, body)
        self.assertEqual(spawned.call_args.args[0], ['bsk','status','--json'])

    def test_f002_events_requires_auth(self):
        with mock.patch.dict(os.environ, {'REVIEW_MONITOR_TOKEN':self.token}):
            with server_for(self.hub.MonitorHandler) as port:
                status, _ = send(port, 'GET', '/events')
        self.assertEqual(status, 401)

    def test_f002_update_rejects_cross_origin_and_unauthenticated(self):
        self.hub.CURRENT_STATE['stage'] = 'IDLE'
        with mock.patch.dict(os.environ, {'REVIEW_MONITOR_TOKEN':self.token}):
            with server_for(self.hub.MonitorHandler) as port:
                s1, _ = send(port, 'POST', '/update', {'stage':'COMPLETE'}, {'Content-Type':'application/json'})
                s2, _ = send(port, 'POST', '/update', {'stage':'COMPLETE'}, {
                    'Content-Type':'application/json',
                    'Authorization':'Bearer '+self.token,
                    'Origin':'https://evil.example'})
        self.assertEqual((s1, s2), (401, 403))
        self.assertEqual(self.hub.CURRENT_STATE['stage'], 'IDLE')

    def test_f002_authenticated_sse_stream_and_redaction(self):
        self.hub.CURRENT_STATE.update({'stage':'COMPLETE', 'assistant_text':'SECRET_REPLY_CONTENT'})
        basic = base64.b64encode(('monitor:'+self.token).encode()).decode()
        with mock.patch.dict(os.environ, {'REVIEW_MONITOR_TOKEN':self.token}, clear=False):
            os.environ.pop('REVIEW_MONITOR_INCLUDE_REPLY', None)
            with server_for(self.hub.MonitorHandler) as port:
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                conn.request('GET', '/events', headers={'Authorization':'Basic '+basic})
                res = conn.getresponse()
                line = res.fp.readline()
                self.assertEqual(res.status, 200)
                self.assertIn(b'COMPLETE', line)
                self.assertNotIn(b'SECRET_REPLY_CONTENT', line)
                conn.close()


if __name__ == '__main__':
    unittest.main()
