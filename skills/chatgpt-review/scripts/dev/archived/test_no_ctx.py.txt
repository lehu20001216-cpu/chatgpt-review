import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    fill_no_ctx = subprocess.run(['bsk', 'fill', 'div[contenteditable="true"]', '--session', s_id, '--value', 'DIRECT_TEST_VALUE'], capture_output=True, text=True)
    print("Fill no ctx stdout:", fill_no_ctx.stdout)
    print("Fill no ctx stderr:", fill_no_ctx.stderr)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
