import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    # 按照提示：cooperate wait -> cooperate sync -> fill
    subprocess.run(['bsk', 'cooperate', '--session', s_id, 'wait', '--timeout-ms', '1000'])
    sync_res = subprocess.run(['bsk', 'cooperate', '--session', s_id, 'sync', '--policy', 'target', '--json'], capture_output=True, text=True)
    d = json.loads(sync_res.stdout)
    ctx_id = d['context_id']
    obs_id = d['observation_id']

    fill_proc = subprocess.run([
        'bsk', 'fill', 'div[contenteditable="true"]',
        '--session', s_id,
        '--value', 'STABLE_FILL_TEST',
        '--context', ctx_id
    ], capture_output=True, text=True)
    print("Fill stdout:", fill_proc.stdout)
    print("Fill stderr:", fill_proc.stderr)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
