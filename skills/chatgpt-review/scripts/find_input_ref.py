import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    subprocess.run(['bsk', 'cooperate', '--session', s_id, 'wait', '--timeout-ms', '1000'])
    sync_res = subprocess.run(['bsk', 'cooperate', '--session', s_id, 'sync', '--policy', 'target', '--json'], capture_output=True, text=True)
    d = json.loads(sync_res.stdout)
    text = d.get('observation', {}).get('text', '')
    for line in text.splitlines():
        if any(k in line.lower() for k in ['textbox', 'textarea', 'input', '询问 chatgpt', '发送']):
            print('MATCH:', line)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
