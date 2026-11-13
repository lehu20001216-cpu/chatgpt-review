import sys, json
sys.path.insert(0, r'C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts')
import browser_relay
relay = browser_relay.BrowserRelay()
status = relay.check_status()
s_id = relay.start_session(status.connected_browser_id, 'test-task')
tab = relay.find_target_tab(s_id, target_url_prefix='https://chatgpt.com/g/g-p-68d1848f372081918ae13ad310a7fff8-ove-phd/c/6af5cb00-1fd4-83ea-866b-acd8ea649665')
relay.borrow_tab(s_id, tab.tab_id)

try:
    read_full = """(() => {
        const assistantNodes = document.querySelectorAll('[data-message-author-role="assistant"]');
        if (assistantNodes.length > 0) {
            return assistantNodes[assistantNodes.length - 1].innerText;
        }
        return '';
    })()"""
    full_text = relay.evaluate(s_id, read_full)
    with open(r'D:\2\dev\revideo\handoffs\revideo-smart-workflow\logs\full_assistant_reply.txt', 'w', encoding='utf-8') as f:
        f.write(full_text)
    print("SAVED FULL ASSISTANT REPLY, LENGTH =", len(full_text))
finally:
    relay.return_tab(s_id, tab.tab_id)
    relay.stop_session(s_id)
