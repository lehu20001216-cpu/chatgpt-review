import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    subprocess.run(['bsk', 'cooperate', '--session', s_id, 'wait', '--timeout-ms', '1000'])
    sync_res = subprocess.run(['bsk', 'cooperate', '--session', s_id, 'sync', '--policy', 'target', '--json'], capture_output=True, text=True)
    d = json.loads(sync_res.stdout)
    text = d.get('observation', {}).get('text', '')
    
    # 动态找到 textbox 的 ref
    input_ref = None
    for line in text.splitlines():
        if 'textbox "询问 ChatGPT"' in line or 'textbox "Ask ChatGPT"' in line or 'textbox' in line:
            import re
            m = re.search(r'(@e\d+)', line)
            if m:
                input_ref = m.group(1)
                break
    print("Found input ref:", input_ref)
    
    fill_proc = subprocess.run([
        'bsk', 'fill', input_ref,
        '--session', s_id,
        '--value', 'TEST_VALUE_TO_TEXTBOX_REF',
        '--context', d['context_id']
    ], capture_output=True, text=True)
    print("Fill stdout:", fill_proc.stdout)
    print("Fill stderr:", fill_proc.stderr)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
