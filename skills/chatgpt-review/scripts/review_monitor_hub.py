"""Lightweight SSE Live Monitor Hub for ChatGPT Review.
Zero dependencies (standard library only).
Provides:
  - POST /update: updates current turn state and broadcasts SSE to connected clients
  - GET /events: Server-Sent Events (SSE) stream for real-time frontend typing & status
  - GET /: single-page modern dashboard with live typewriter, timeline & status pills
"""
import http.server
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

class MonitorHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == '/':
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(HTML_DASHBOARD.encode('utf-8'))
        elif self.path == '/events':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            
            # 立即发送当前初始状态
            initial_msg = f"data: {json.dumps(CURRENT_STATE)}\\n\\n"
            try:
                self.wfile.write(initial_msg.encode('utf-8'))
                self.wfile.flush()
            except Exception:
                return

            with CLIENTS_LOCK:
                CLIENTS.append(self)
                
            # 保持长连接
            while True:
                try:
                    time.sleep(1)
                    # 发送轻量保活 ping
                    self.wfile.write(b": keepalive\\n\\n")
                    self.wfile.flush()
                except Exception:
                    with CLIENTS_LOCK:
                        if self in CLIENTS:
                            CLIENTS.remove(self)
                    break
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == '/update':
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body.decode('utf-8'))
                CURRENT_STATE.update(payload)
                CURRENT_STATE["last_update"] = time.time()
                
                # 广播给所有已连接的 SSE 客户端
                sse_data = f"data: {json.dumps(CURRENT_STATE)}\\n\\n".encode('utf-8')
                with CLIENTS_LOCK:
                    dead = []
                    for c in CLIENTS:
                        try:
                            c.wfile.write(sse_data)
                            c.wfile.flush()
                        except Exception:
                            dead.append(c)
                    for d in dead:
                        CLIENTS.remove(d)
                
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
            except Exception as e:
                self.send_response(500)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

def main():
    server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), MonitorHandler)
    print(f"SSE Live Monitor Hub running on http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()

if __name__ == '__main__':
    main()
