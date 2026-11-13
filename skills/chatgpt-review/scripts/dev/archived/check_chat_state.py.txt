import sys, json
sys.path.insert(0, r'C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts')
import browser_relay
relay = browser_relay.BrowserRelay()
status = relay.check_status()
s_id = relay.start_session(status.connected_browser_id, 'test-task')
tab = relay.find_target_tab(s_id, target_url_prefix='https://chatgpt.com/g/g-p-68d1848f372081918ae13ad310a7fff8-ove-phd/c/6af5cb00-1fd4-83ea-866b-acd8ea649665')
relay.borrow_tab(s_id, tab.tab_id)

try:
    check_js = """(() => {
        const streaming = Boolean(document.querySelector('.result-thinking, button[aria-label="停止生成"], button[data-testid="stop-button"], button[aria-label="Stop generating"]'));
        const turns = document.querySelectorAll('main [data-message-author-role="assistant"]');
        let lastText = '';
        if (turns.length > 0) {
            lastText = turns[turns.length - 1].innerText;
        }
        return JSON.stringify({
            streaming: streaming,
            assistantTurns: turns.length,
            lastTextHead: lastText.slice(0, 150),
            lastTextLen: lastText.length
        });
    })()"""
    print("CHAT STATE:", relay.evaluate(s_id, check_js))
finally:
    relay.return_tab(s_id, tab.tab_id)
    relay.stop_session(s_id)
