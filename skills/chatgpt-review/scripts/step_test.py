import sys, json, time
sys.path.insert(0, r'C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts')
import browser_relay

relay = browser_relay.BrowserRelay()
status = relay.check_status()
s_id = relay.start_session(status.connected_browser_id, 'test-task')
tab = relay.find_target_tab(s_id, target_url_prefix='https://chatgpt.com/g/g-p-68d1848f372081918ae13ad310a7fff8-ove-phd/c/6af5cb00-1fd4-83ea-866b-acd8ea649665')
relay.borrow_tab(s_id, tab.tab_id)

try:
    message = "req-test-1122 hello world test message"
    encoded_msg = json.dumps(message)
    inject_js = """(() => {
        const el = document.querySelector('div[contenteditable="true"], textarea');
        if (!el) return 'NO_INPUT';
        el.focus();
        if (el.tagName.toLowerCase() === 'textarea') {
            el.value = """ + encoded_msg + """;
            el.dispatchEvent(new Event('input', { bubbles: true }));
        } else {
            document.execCommand('selectAll', false, null);
            document.execCommand('insertText', false, """ + encoded_msg + """);
            el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: """ + encoded_msg + """ }));
        }
        return 'OK';
    })()"""

    res = relay.evaluate(s_id, inject_js)
    print("INJECT RESULT:", res)

    time.sleep(1)
    read_js = "(() => { const el = document.querySelector('div[contenteditable=\"true\"], textarea'); return el ? (el.innerText || el.value) : ''; })()"
    print("READ RESULT:", relay.evaluate(s_id, read_js))
finally:
    relay.return_tab(s_id, tab.tab_id)
    relay.stop_session(s_id)
