"""Authenticated, read-only bsk HTTP bridge (local opt-in service)."""
import argparse
import hashlib
import hmac
import http.server
import json
import os
import shutil
import subprocess

PORT = 28999
MAX_BODY = 65536
MAX_ARGS = 8
ALLOWED = {
    ("status", "--json"),
    ("browsers", "--json"),
}


def authorized(value, token):
    if not token:
        return False
    return hmac.compare_digest(value or "", "Bearer " + token)


class BridgeHandler(http.server.BaseHTTPRequestHandler):
    token = None
    executable = None

    def log_message(self, fmt, *args):
        # Do not log headers or request bodies.
        pass

    def reply(self, code, obj):
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/ping":
            self.reply(200, {"alive": True})
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/run":
            return self.reply(404, {"error": "not found"})
        if not authorized(self.headers.get("Authorization"), self.token):
            return self.reply(401, {"error": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            return self.reply(400, {"error": "invalid length"})
        if not 0 < n <= MAX_BODY:
            return self.reply(413, {"error": "request size rejected"})
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeError):
            return self.reply(400, {"error": "invalid json"})
        if not isinstance(data, dict):
            return self.reply(400, {"error": "invalid payload"})
        cmd = data.get("cmd")
        timeout = data.get("timeout", 10)
        if (not isinstance(cmd, list) or not (1 <= len(cmd) <= MAX_ARGS)
                or not all(isinstance(x, str) and 0 < len(x) <= 128 for x in cmd)):
            return self.reply(400, {"error": "invalid command"})
        if type(timeout) is not int or timeout < 1 or timeout > 30:
            return self.reply(400, {"error": "invalid timeout"})
        # Permit only server-controlled read-only bsk commands; never arbitrary executables.
        args = cmd[1:] if cmd[0] in ("bsk", self.executable) else cmd
        if tuple(args) not in ALLOWED:
            return self.reply(403, {"error": "operation not permitted"})
        try:
            res = subprocess.run(
                [self.executable, *args], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return self.reply(502, {"error": "bsk invocation failed"})
        # Bound diagnostic output returned by this local endpoint.
        self.reply(200, {
            "returncode": res.returncode,
            "stdout": res.stdout[:16384],
            "stderr": res.stderr[:4096],
        })


def main(argv=None):
    parser = argparse.ArgumentParser(description="Opt-in read-only local BSK bridge")
    parser.add_argument("--port", type=int, default=PORT)
    opts = parser.parse_args(argv)
    token = os.environ.get("BSK_BRIDGE_TOKEN", "")
    if len(token) < 32:
        parser.error("BSK_BRIDGE_TOKEN must be an unguessable secret of at least 32 characters")
    executable = shutil.which("bsk")
    if not executable:
        parser.error("bsk not found on PATH")
    handler = type("ConfiguredBridgeHandler", (BridgeHandler,), {
        "token": token,
        "executable": executable,
    })
    with http.server.ThreadingHTTPServer(("127.0.0.1", opts.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
