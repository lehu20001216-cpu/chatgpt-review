import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    sync_res = subprocess.run(['bsk', 'cooperate', '--session', s_id, 'sync', '--policy', 'target', '--settle', '--json'], capture_output=True, text=True)
    d = json.loads(sync_res.stdout)
    ctx_id = d['context_id']
    obs_id = d['observation_id']

    # 使用 bsk fill 原生命令填入
    fill_proc = subprocess.run([
        'bsk', 'fill', 'div[contenteditable="true"]',
        '--session', s_id,
        '--value', 'HELLO_FROM_BSK_FILL',
        '--context', ctx_id
    ], capture_output=True, text=True)
    print("FILL STDOUT:", fill_proc.stdout)
    print("FILL STDERR:", fill_proc.stderr)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
