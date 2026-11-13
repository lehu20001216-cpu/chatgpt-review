import sys, json
sys.path.insert(0, r'C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts')
import browser_relay
relay = browser_relay.BrowserRelay()
status = relay.check_status()
s_id = relay.start_session(status.connected_browser_id, 'test-task')
tab = relay.find_target_tab(s_id, target_url_prefix='https://chatgpt.com/g/g-p-68d1848f372081918ae13ad310a7fff8-ove-phd/c/6af5cb00-1fd4-83ea-866b-acd8ea649665')
relay.borrow_tab(s_id, tab.tab_id)

try:
    print('3. test insertText:', relay.evaluate(s_id, '(() => { document.querySelector("div[contenteditable=\'true\']").focus(); return document.execCommand("insertText", false, "ABC_TEST_123"); })()'))
    print('4. read text:', relay.evaluate(s_id, 'document.querySelector("div[contenteditable=\'true\']").innerText'))
finally:
    relay.return_tab(s_id, tab.tab_id)
    relay.stop_session(s_id)
