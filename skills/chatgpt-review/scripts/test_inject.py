import sys, json, time
sys.path.insert(0, r'C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts')
import browser_relay

relay = browser_relay.BrowserRelay()
status = relay.check_status()
s_id = relay.start_session(status.connected_browser_id, 'test-task')
tab = relay.find_target_tab(s_id, target_url_prefix='https://chatgpt.com/g/g-p-68d1848f372081918ae13ad310a7fff8-ove-phd/c/6af5cb00-1fd4-83ea-866b-acd8ea649665')
relay.borrow_tab(s_id, tab.tab_id)

try:
    test_msg = "test_ping_123"
    encoded_msg = json.dumps(test_msg)
    inject_js = f"""(() => {{
        const el = document.querySelector('div[contenteditable="true"]');
        if (!el) return 'NO_EL';
        el.focus();
        document.execCommand('selectAll', false, null);
        const ok = document.execCommand('insertText', false, {encoded_msg});
        el.dispatchEvent(new InputEvent('input', {{ bubbles: true, inputType: 'insertText', data: {encoded_msg} }}));
        return ok ? 'INSERT_OK' : 'INSERT_FAIL';
    }})()"""
    res = relay.evaluate(s_id, inject_js)
    print("Direct inject result:", res)
    time.sleep(1)
    # 读回
    read_js = "(() => { const el = document.querySelector('div[contenteditable=\"true\"]'); return el ? el.innerText : ''; })()"
    read_back = relay.evaluate(s_id, read_js)
    print("Read back content:", read_back)
finally:
    relay.return_tab(s_id, tab.tab_id)
    relay.stop_session(s_id)
