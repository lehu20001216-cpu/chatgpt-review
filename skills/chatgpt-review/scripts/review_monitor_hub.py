"""Lightweight SSE Live Monitor Hub for ChatGPT Review.
Zero dependencies (standard library only).
Provides:
  - POST /update: updates current turn state and broadcasts SSE to connected clients
  - GET /events: Server-Sent Events (SSE) stream for real-time frontend typing & status
  - GET /: single-page modern dashboard with live typewriter, timeline & status pills
"""
import http.server
import base64
import hmac
import os
import json
import threading
import time
from typing import List

PORT = 8922
CLIENTS: List[http.server.BaseHTTPRequestHandler] = []
CLIENTS_LOCK = threading.Lock()

CURRENT_STATE = {
    "stage": "IDLE", # IDLE, PROMPT_SENT, GENERATING, COMPLETE, ERROR
    "request_id": "",
    "prompt_snippet": "",
    "assistant_text": "",
    "tokens_count": 0,
    "start_time": 0,
    "elapsed_sec": 0,
    "last_update": time.time()
}

HTML_DASHBOARD = """<!DOCTYPE html>
<html lang="zh">
<head>
    <meta charset="UTF-8">
    <title>ChatGPT Review 实时全景观测面板</title>
    <style>
        :root {
            --bg: #0f172a;
            --panel: #1e293b;
            --border: #334155;
            --text: #f8fafc;
            --muted: #94a3b8;
            --accent: #38bdf8;
            --success: #22c55e;
            --warn: #eab308;
            --err: #ef4444;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, monospace;
            background: var(--bg);
            color: var(--text);
            padding: 18px;
            font-size: 13px;
        }
        header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            margin-bottom: 16px;
            padding-bottom: 12px;
            border-bottom: 1px solid var(--border);
        }
        .title {
            font-size: 16px;
            font-weight: 700;
            display: flex;
            align-items: center;
            gap: 8px;
        }
        .indicator {
            width: 10px;
            height: 10px;
            border-radius: 50%;
            background: var(--muted);
            box-shadow: 0 0 8px currentColor;
        }
        .grid {
            display: grid;
            grid-template-columns: 280px 1fr;
            gap: 16px;
        }
        .card {
            background: var(--panel);
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 14px;
        }
        .card-title {
            font-size: 12px;
            color: var(--muted);
            text-transform: uppercase;
            letter-spacing: 0.5px;
            margin-bottom: 10px;
            font-weight: 600;
        }
        .stat-val {
            font-size: 22px;
            font-weight: 700;
            color: var(--accent);
            margin-bottom: 4px;
        }
        .stat-sub { font-size: 11px; color: var(--muted); }
        .typewriter {
            background: #020617;
            border: 1px solid var(--border);
            border-radius: 6px;
            padding: 12px;
            height: 480px;
            overflow-y: auto;
            font-family: Consolas, monospace;
            white-space: pre-wrap;
            line-height: 1.5;
            color: #e2e8f0;
            word-break: break-all;
        }
        .pill {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 4px;
            font-size: 11px;
            font-weight: 600;
            background: #334155;
            color: #f1f5f9;
        }
        .pill.GENERATING { background: #0369a1; color: #bae6fd; }
        .pill.COMPLETE { background: #15803d; color: #bbf7d0; }
        .pill.ERROR { background: #b91c1c; color: #fecaca; }
        .cursor {
            display: inline-block;
            width: 8px;
            height: 15px;
            background: var(--accent);
            animation: blink 0.9s infinite;
            vertical-align: text-bottom;
        }
        @keyframes blink { 0%, 100% { opacity: 1; } 50% { opacity: 0; } }
    </style>
</head>
<body>
    <header>
        <div class="title">
            <div id="statusDot" class="indicator"></div>
            <span>ChatGPT-Review 实时全景流式看板</span>
            <span id="stageBadge" class="pill">IDLE</span>
        </div>
        <div id="connStatus" style="font-size: 11px; color: var(--muted);">SSE 已连接</div>
    </header>

    <div class="grid">
        <div style="display: flex; flex-direction: column; gap: 12px;">
            <div class="card">
                <div class="card-title">当前审查耗时</div>
                <div id="elapsedSec" class="stat-val">0.0 s</div>
                <div class="stat-sub">自省引擎驱动（零轮询）</div>
            </div>
            <div class="card">
                <div class="card-title">捕获内容字数</div>
                <div id="tokenCount" class="stat-val">0</div>
                <div class="stat-sub">动态自省采样校验</div>
            </div>
            <div class="card">
                <div class="card-title">请求事务 ID</div>
                <div id="reqId" style="font-size: 11px; word-break: break-all; color: var(--text);">暂无活动任务</div>
            </div>
        </div>

        <div class="card">
            <div class="card-title">ChatGPT 实时流式吐字视窗 (Typewriter)</div>
            <div id="output" class="typewriter"><span style="color: var(--muted);">等待新的代码审查任务到达...</span></div>
        </div>
    </div>

    <script>
        const es = new EventSource('/events');
        const output = document.getElementById('output');
        const statusDot = document.getElementById('statusDot');
        const stageBadge = document.getElementById('stageBadge');
        const elapsedSec = document.getElementById('elapsedSec');
        const tokenCount = document.getElementById('tokenCount');
        const reqId = document.getElementById('reqId');

        es.onmessage = (e) => {
            try {
                const data = JSON.parse(e.data);
                stageBadge.innerText = data.stage;
                stageBadge.className = 'pill ' + (data.stage || 'IDLE');
                
                if (data.stage === 'GENERATING') {
                    statusDot.style.background = '#38bdf8';
                } else if (data.stage === 'COMPLETE') {
                    statusDot.style.background = '#22c55e';
                } else if (data.stage === 'ERROR') {
                    statusDot.style.background = '#ef4444';
                } else {
                    statusDot.style.background = '#94a3b8';
                }

                reqId.innerText = data.request_id || '无';
                elapsedSec.innerText = (data.elapsed_sec || 0).toFixed(1) + ' s';
                tokenCount.innerText = data.tokens_count || 0;

                if (data.assistant_text) {
                    output.innerText = data.assistant_text;
                    if (data.stage === 'GENERATING') {
                        const cur = document.createElement('span');
                        cur.className = 'cursor';
                        output.appendChild(cur);
                    }
                    output.scrollTop = output.scrollHeight;
                }
            } catch (err) {}
        };

        es.onerror = () => {
            document.getElementById('connStatus').innerText = '重连中...';
            statusDot.style.background = '#eab308';
        };
    </script>
</body>
</html>
"""

def _auth_token():
    return os.environ.get("REVIEW_MONITOR_TOKEN", "")


def public_state():
    # Never expose full prompt/reply content in the default SSE payload.
    public = {k: CURRENT_STATE.get(k) for k in (
        "stage", "tokens_count", "start_time", "elapsed_sec", "last_update")}
    public["request_id"] = str(CURRENT_STATE.get("request_id", ""))[:12]
    if os.environ.get("REVIEW_MONITOR_INCLUDE_REPLY") == "1":
        public["assistant_text"] = CURRENT_STATE.get("assistant_text", "")
    return public


class MonitorHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _deny(self, code=401):
        self.send_response(code)
        if code == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="Local review monitor"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _basic_authorized(self):
        token = _auth_token()
        if not token:
            return False
        expected = "Basic " + base64.b64encode(("monitor:" + token).encode()).decode()
        return hmac.compare_digest(self.headers.get("Authorization", ""), expected)

    def _bearer_authorized(self):
        token = _auth_token()
        return bool(token) and hmac.compare_digest(
            self.headers.get("Authorization", ""), "Bearer " + token)

    def do_GET(self):
        if self.path not in ("/", "/events"):
            return self._deny(404)
        if not self._basic_authorized():
            return self._deny()
        if self.path == "/":
            content = HTML_DASHBOARD.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            return self.wfile.write(content)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        msg = f"data: {json.dumps(public_state())}\n\n".encode("utf-8")
        try:
            self.wfile.write(msg)
            self.wfile.flush()
        except (OSError, ConnectionError):
            return
        with CLIENTS_LOCK:
            CLIENTS.append(self)
        try:
            while True:
                time.sleep(1)
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (OSError, ConnectionError):
            pass
        finally:
            with CLIENTS_LOCK:
                if self in CLIENTS:
                    CLIENTS.remove(self)

    def do_POST(self):
        if self.path != "/update":
            return self._deny(404)
        if not self._bearer_authorized():
            return self._deny()
        origin = self.headers.get("Origin")
        if origin and origin not in (
            f"http://127.0.0.1:{self.server.server_port}",
            f"http://localhost:{self.server.server_port}",
        ):
            return self._deny(403)
        try:
            n = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            return self._deny(400)
        if not 0 < n <= 65536:
            return self._deny(413)
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeError):
            return self._deny(400)
        if not isinstance(payload, dict):
            return self._deny(400)
        allowed = set(CURRENT_STATE) - {"last_update"}
        if any(k not in allowed for k in payload):
            return self._deny(400)
        with CLIENTS_LOCK:
            CURRENT_STATE.update(payload)
            CURRENT_STATE["last_update"] = time.time()
            sse = f"data: {json.dumps(public_state())}\n\n".encode("utf-8")
            dead = []
            for client in CLIENTS:
                try:
                    client.wfile.write(sse)
                    client.wfile.flush()
                except (OSError, ConnectionError):
                    dead.append(client)
            for client in dead:
                CLIENTS.remove(client)
        result = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        self.wfile.write(result)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    if len(_auth_token()) < 32:
        parser.error("Set REVIEW_MONITOR_TOKEN to at least 32 random characters")
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), MonitorHandler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
