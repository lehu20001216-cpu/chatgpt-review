import subprocess, json

p = subprocess.run(['bsk', 'session', 'start', '--agent-name', 'ChatGPTReview', '--json'], capture_output=True, text=True)
s_id = json.loads(p.stdout)['session_id']
subprocess.run(['bsk', 'tab', 'borrow', '--session', s_id, '1587901651', '--timeout', '10s'])

try:
    # 直接在页面中对输入框回车提交，或调用 form.requestSubmit()
    submit_js = """(() => {
        const form = document.querySelector('form');
        if (form && typeof form.requestSubmit === 'function') {
            form.requestSubmit();
            return 'SUBMITTED_FORM';
        }
        const btn = document.querySelector('button[data-testid="send-button"]') ||
                    document.querySelector('button[aria-label="发送"]') ||
                    document.querySelector('button[aria-label="发送提示词"]');
        if (btn) {
            btn.click();
            return 'CLICKED_BTN';
        }
        return 'NO_TARGET';
    })()"""
    
    # 获取 context_id
    sync_res = subprocess.run(['bsk', 'cooperate', '--session', s_id, 'sync', '--policy', 'target', '--json'], capture_output=True, text=True)
    d = json.loads(sync_res.stdout)
    
    eval_proc = subprocess.run(['bsk', 'evaluate', '--session', s_id, submit_js, '--context', d['context_id'], '--observation', d['observation_id']], capture_output=True, text=True)
    print("Submit stdout:", eval_proc.stdout)
    print("Submit stderr:", eval_proc.stderr)
finally:
    subprocess.run(['bsk', 'tab', 'return', '--session', s_id, '1587901651'])
    subprocess.run(['bsk', 'session', 'stop', s_id])
