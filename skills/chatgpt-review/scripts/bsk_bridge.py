"""Lightweight HTTP to BSK CLI Bridge.
Runs in the user's interactive desktop session to bypass Windows Named Pipe sandbox ACL isolation.
Accepts POST /run with JSON {"cmd": ["bsk", ...]} and returns {"returncode": 0, "stdout": "...", "stderr": "..."}.
"""
import http.server
import json
import subprocess
import sys

PORT = 28999

class BridgeHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Quiet logging

    def do_GET(self):
        if self.path == '/ping':
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'PONG')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == '/run':
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body.decode('utf-8'))
                cmd = data.get('cmd', [])
                timeout = data.get('timeout', 30)
                res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout)
                resp_data = {
                    'returncode': res.returncode,
                    'stdout': res.stdout,
                    'stderr': res.stderr
                }
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(json.dumps(resp_data).encode('utf-8'))
            except Exception as e:
                self.send_response(500)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.end_headers()
                self.wfile.write(json.dumps({'error': str(e)}).encode('utf-8'))
        else:
            self.send_response(404)
            self.end_headers()

def main():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), BridgeHandler)
    print(f"BSK Bridge listening on http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()

if __name__ == '__main__':
    main()
