import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    sync_click = subprocess.run(['bsk', 'cooperate', '--session', s_id, 'sync', '--policy', 'target', '--json'], capture_output=True, text=True)
    click_json = json.loads(sync_click.stdout)
    ctx_click = click_json.get("context_id")
    click_obs_text = click_json.get("observation", {}).get("text", "")
    
    click_ref = None
    import re
    for line in click_obs_text.splitlines():
        if "button" in line.lower() and ("发送" in line or "send" in line.lower()):
            m = re.search(r'(@e[0-9]+)', line)
            if m:
                click_ref = m.group(1)
                break
    print("Found send button ref:", click_ref)
    
    click_cmd = ["bsk", "click", click_ref, "--session", s_id, "--context", ctx_click]
    res = subprocess.run(click_cmd, capture_output=True, text=True)
    print("Click stdout:", res.stdout)
    print("Click stderr:", res.stderr)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
