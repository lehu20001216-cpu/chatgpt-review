"""F-003, F-004, F-006, F-008: deterministic mocks only."""
import hashlib
import importlib.util
import json
import pathlib
import subprocess
import time
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / 'skills' / 'chatgpt-review' / 'scripts' / 'browser_relay.py'
spec = importlib.util.spec_from_file_location('browser_relay_guards', SCRIPT)
br = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = br
spec.loader.exec_module(br)


class FakeRelay(br.BrowserRelay):
    def __init__(self):
        with mock.patch('shutil.which', return_value='/mock/bsk'):
            super().__init__(bsk_executable='/mock/bsk')
        self.calls = []
        self.javascript = []
        self.value = ''
        self.preexisting = None

    def evaluate(self, session_id, expression, timeout=15):
        self.javascript.append(expression)
        if 'return new Promise' in expression:
            return json.dumps({'status':'COMPLETE','text':'OLD_ANSWER', 'length':10})
        if 'const main = document.querySelector' in expression:
            return json.dumps({'exists':True,'status':'OK','userText':self.value})
        return ''


class BrowserGuardTests(unittest.TestCase):
    def test_f003_same_request_id_modified_body_rejected(self):
        relay = FakeRelay()
        msg = 'request_id=X-1\nbody: approved'
        relay.value = 'request_id=X-1\nbody: tampered'
        data = relay.check_user_turn_exists('s', 'X-1',
                  expected_message_hash=hashlib.sha256(msg.encode()).hexdigest(), expected_message=msg)
        self.assertFalse(data['hash_matches'])

    def test_f003_truncated_body_rejected(self):
        relay = FakeRelay()
        msg = 'request_id=X-1\n' + 'critical content\n'*30
        relay.value = 'request_id=X-1\n' + 'critical content\n'*3
        data = relay.check_user_turn_exists('s','X-1', expected_message=msg)
        self.assertFalse(data['hash_matches'])

    def test_f003_exact_message_accepted(self):
        relay = FakeRelay()
        relay.value = 'request_id=X-1\nword  spaced'
        data = relay.check_user_turn_exists('s','X-1',expected_message=relay.value)
        self.assertTrue(data['hash_matches'])

    def test_f004_old_answer_not_current_response(self):
        relay = FakeRelay()
        with mock.patch.object(relay,'extract_response_for_request', return_value={
            'status':'WAITING_FOR_ASSISTANT', 'text':'', 'textLength':0, 'isGenerating':False}), \
            mock.patch.object(br, '_notify_hub'):
            data = relay.wait_for_response('s','new-X',timeout_secs=0.03,poll_interval=0.005)
        self.assertEqual(data['status'],'TIMEOUT')
        self.assertFalse(any('new Promise' in js for js in relay.javascript))

    def test_f004_generation_pause_not_complete(self):
        relay = FakeRelay()
        with mock.patch.object(relay,'extract_response_for_request', return_value={
            'status':'GENERATING', 'text':'partial answer', 'textLength':14,
            'isGenerating':True, 'hasCopyButton':False}), mock.patch.object(br, '_notify_hub'):
            data = relay.wait_for_response('s','X',timeout_secs=0.03,poll_interval=0.005)
        self.assertEqual(data['status'],'TIMEOUT')

    def test_f004_request_bound_complete_message(self):
        relay = FakeRelay()
        text = 'intro\n\nsection one\n\n```json:chatgpt-review\n{"decision":"PLAN_READY"}\n```'
        with mock.patch.object(relay,'extract_response_for_request', return_value={
            'status':'OK', 'text':text, 'textLength':len(text),
            'isGenerating':False, 'hasCopyButton':True}), mock.patch.object(br, '_notify_hub'):
            data = relay.wait_for_response('s','X',timeout_secs=0.1,poll_interval=0.005)
        self.assertEqual(data['status'],'COMPLETE')
        self.assertEqual(data['text'],text)

    def test_f006_unspecified_thinking_is_not_blocked(self):
        relay = FakeRelay()
        with mock.patch.object(relay,'evaluate',return_value=json.dumps({'model':'GPT-6','thinking_mode':''})):
            result = relay.check_model_and_thinking('s',expected_model='GPT-6')
        self.assertTrue(result['verified'])
        self.assertFalse(result['thinking_verified'])

    def test_f006_explicit_thinking_unknown_blocks(self):
        relay = FakeRelay()
        with mock.patch.object(relay,'evaluate',return_value=json.dumps({'model':'GPT-6','thinking_mode':''})):
            result = relay.check_model_and_thinking('s',expected_model='GPT-6',expected_thinking='high')
        self.assertFalse(result['verified'])

    def test_f006_explicit_thinking_mismatch_blocks(self):
        relay = FakeRelay()
        with mock.patch.object(relay,'evaluate',return_value=json.dumps({'model':'GPT-6','thinking_mode':'medium'})):
            result = relay.check_model_and_thinking('s',expected_thinking='high')
        self.assertFalse(result['verified'])

    def _inject_case(self, injected, readback, fill_rc):
        relay = FakeRelay()
        message='request_id=X\nHEADER\nfull exact body'
        conn={'calls':[],'checks':0}
        def run_bsk(*args,**kwargs):
            conn['calls'].append(args)
            if 'cooperate' == args[0] and 'sync' in args:
                return subprocess.CompletedProcess(args,0,json.dumps({
                    'context_id':'context','observation':{'text':'textbox ChatGPT @e1'}}),'')
            if args[0]=='fill':
                return subprocess.CompletedProcess(args,fill_rc,'','fill failed')
            return subprocess.CompletedProcess(args,0,'','')
        def evaluate(s,js,timeout=15):
            if 'const candidates = Array' in js:
                return injected
            if 'const xs = document.querySelectorAll' in js:
                return readback
            return '0'
        def check(*args,**kwargs):
            conn['checks'] += 1
            if conn['checks'] == 1:
                return {'exists':False,'status':'USER_TURN_NOT_FOUND'}
            return {'exists':True,'status':'OK','hash_matches':True}
        with mock.patch.object(relay,'_run_bsk',side_effect=run_bsk), \
             mock.patch.object(relay,'evaluate',side_effect=evaluate), \
             mock.patch.object(relay,'check_user_turn_exists',side_effect=check), \
             mock.patch.object(br.time,'sleep'):
            try:
                result=relay.send_prompt('s',message,'X',delivery_timeout=0.2)
            except br.DeliveryError:
                result=False
        return result,conn['calls']

    def test_f008_no_element_never_clicks_send(self):
        ok,calls=self._inject_case('NO_EL','',1)
        self.assertFalse(ok)
        self.assertFalse(any(call[0]=='click' for call in calls))

    def test_f008_truncated_composer_text_never_clicks(self):
        msg='request_id=X\nHEADER\nfull exact body'
        ok,calls=self._inject_case(f'INJECTED_{len(msg)}','request_id=X',0)
        self.assertFalse(ok)
        self.assertFalse(any(call[0]=='click' for call in calls))

    def test_f008_equal_length_wrong_text_never_clicks(self):
        msg='request_id=X\nHEADER\nfull exact body'
        altered=msg.replace('exact','exACT')
        self.assertEqual(len(msg),len(altered))
        ok,calls=self._inject_case(f'INJECTED_{len(msg)}',altered,0)
        self.assertFalse(ok)
        self.assertFalse(any(call[0]=='click' for call in calls))

    def test_f008_exact_composer_text_allows_one_send(self):
        msg='request_id=X\nHEADER\nfull exact body'
        ok,calls=self._inject_case(f'INJECTED_{len(msg)}',msg,0)
        self.assertTrue(ok)
        self.assertEqual(sum(call[0]=='click' for call in calls),1)

    def test_f011_bsk_executable_selection_and_invalid_path_rejected(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            arg_bsk = pathlib.Path(tmp) / 'arg_bsk.exe'
            env_bsk = pathlib.Path(tmp) / 'env_bsk.exe'
            arg_bsk.write_text('', encoding='utf-8')
            env_bsk.write_text('', encoding='utf-8')

            with mock.patch.dict(os.environ, {'CHATGPT_REVIEW_BSK': str(env_bsk)}), \
                 mock.patch('shutil.which', return_value=None):
                r_arg = br.BrowserRelay(bsk_executable=str(arg_bsk))
                self.assertEqual(r_arg.bsk, str(arg_bsk))
                r_env = br.BrowserRelay()
                self.assertEqual(r_env.bsk, str(env_bsk))

            with mock.patch.dict(os.environ, {'CHATGPT_REVIEW_BSK': str(pathlib.Path(tmp) / 'missing.exe'), 'BSK_BIN': ''}), \
                 mock.patch('shutil.which', return_value=None):
                with self.assertRaises(br.BrowserRelayError):
                    br.BrowserRelay()

    def test_f015_whitespace_changed_message_rejected(self):
        relay = FakeRelay()
        expected_message = 'request_id=R\nDo not send'
        relay.value = 'request_id=R\nDonot send'
        data = relay.check_user_turn_exists(
            's',
            'R',
            expected_message_hash=br.canonical_message_sha(expected_message),
            expected_message=expected_message,
        )
        self.assertFalse(data['hash_matches'])
        with mock.patch.object(br, '_notify_hub'):
            with self.assertRaises(br.DeliveryError):
                relay.send_prompt('s', expected_message, 'R')

    def test_f016_retry_uses_fresh_observation(self):
        with mock.patch('shutil.which', return_value='/mock/bsk'):
            relay = br.BrowserRelay(bsk_executable='/mock/bsk')
        recorded_cmds = []

        def fake_run_bsk(*args, timeout=15):
            recorded_cmds.append(args)
            if args[:2] == ('cooperate', '--session') and 'sync' in args:
                if '--policy' in args and args[args.index('--policy') + 1] == 'target':
                    return subprocess.CompletedProcess(args, 0, stdout=json.dumps({'context_id': 'ctx-1', 'observation_id': 'obs-1'}), stderr='')
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({'context_id': 'ctx-2', 'observation_id': 'obs-2'}), stderr='')
            if args[0] == 'evaluate':
                if '--observation' not in args:
                    return subprocess.CompletedProcess(args, 1, stdout='', stderr='error: observation_required in target policy without observation')
                if '--context' in args and args[args.index('--context') + 1] == 'ctx-1':
                    return subprocess.CompletedProcess(args, 1, stdout='', stderr='error: the control context no longer belongs to the current document or control state')
                if '--context' in args and args[args.index('--context') + 1] == 'ctx-2':
                    if '--observation' in args and args[args.index('--observation') + 1] == 'obs-2':
                        return subprocess.CompletedProcess(args, 0, stdout='OK_RESULT', stderr='')
                    return subprocess.CompletedProcess(args, 1, stdout='', stderr='error: observation mismatch')
                return subprocess.CompletedProcess(args, 1, stdout='', stderr='error: invalid context')
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

        with mock.patch.object(relay, '_run_bsk', side_effect=fake_run_bsk), \
             mock.patch('time.sleep'):
            res = relay.evaluate('sess-1', '(() => "OK_RESULT")()')

        self.assertEqual(res, 'OK_RESULT')
        eval_cmds = [c for c in recorded_cmds if c[0] == 'evaluate']
        self.assertEqual(len(eval_cmds), 2)
        # Attempt 1: ctx-1, obs-1, no expect
        self.assertIn('--observation', eval_cmds[0])
        self.assertEqual(eval_cmds[0][eval_cmds[0].index('--observation') + 1], 'obs-1')
        self.assertNotIn('--expect', eval_cmds[0])
        # Attempt 2: ctx-2, obs-2, fresh observation used, no expect
        self.assertIn('--observation', eval_cmds[1])
        self.assertEqual(eval_cmds[1][eval_cmds[1].index('--observation') + 1], 'obs-2')
        self.assertEqual(eval_cmds[1][eval_cmds[1].index('--context') + 1], 'ctx-2')
        self.assertNotIn('--expect', eval_cmds[1])
        sync_cmds = [c for c in recorded_cmds if c[:2] == ('cooperate', '--session') and 'sync' in c]
        self.assertEqual(sync_cmds[1][sync_cmds[1].index('--policy') + 1], 'auto')

    def test_browser_relay_guards_without_bsk_on_path(self):
        """F-017: Unit tests can construct and run FakeRelay without bsk on host PATH."""
        import os
        with mock.patch.dict(os.environ, {'BSK_BIN': '', 'CHATGPT_REVIEW_BSK': ''}), \
             mock.patch('shutil.which', return_value=None):
            relay = FakeRelay()
            self.assertEqual(relay.bsk, '/mock/bsk')
            relay.value = 'request_id=R-NOBSK\nbody'
            data = relay.check_user_turn_exists('s', 'R-NOBSK', expected_message=relay.value)
            self.assertTrue(data['hash_matches'])

    def test_f018_empty_paragraph_newline_preserved(self):
        """F-018: <p>A</p><p><br></p><p>B</p> extracts as 'A\\n\\nB' without extra newline."""
        import shutil
        if not shutil.which('node'):
            self.skipTest('node runtime not available')

        js_code = br.build_check_user_turn_js('REQ-F018')
        runner = f'''
const js = {json.dumps(js_code)};
function makeEl(tag, text = '', attrs = {{}}) {{
    const children = [];
    return {{
        nodeType: tag === '#text' ? 3 : 1,
        tagName: tag,
        nodeValue: tag === '#text' ? text : null,
        textContent: text,
        childNodes: children,
        getAttribute: (k) => attrs[k] || null,
        querySelector: (sel) => {{
            if (sel.includes('.whitespace-pre-wrap')) return preWrap;
            return null;
        }},
        querySelectorAll: () => [],
        cloneNode: function() {{ return this; }},
        matches: (sel) => sel.includes('.whitespace-pre-wrap')
    }};
}}
const preWrap = makeEl('DIV', 'REQ-F018\\nA\\n\\nB');
const p1 = makeEl('P', 'REQ-F018\\nA'); p1.childNodes.push({{ nodeType: 3, nodeValue: 'REQ-F018\\nA', textContent: 'REQ-F018\\nA', childNodes: [] }});
const pEmpty = makeEl('P', ''); pEmpty.childNodes.push({{ nodeType: 1, tagName: 'BR', textContent: '', childNodes: [] }});
const p2 = makeEl('P', 'B'); p2.childNodes.push({{ nodeType: 3, nodeValue: 'B', textContent: 'B', childNodes: [] }});
preWrap.childNodes.push(p1, pEmpty, p2);

const fakeTurn = {{
    nodeType: 1,
    tagName: 'ARTICLE',
    getAttribute: (k) => k === 'data-message-author-role' ? 'user' : null,
    querySelector: (sel) => {{
        if (sel.includes('.whitespace-pre-wrap')) return preWrap;
        return null;
    }},
    querySelectorAll: () => [],
    textContent: 'REQ-F018\\nA\\n\\nB',
    matches: () => false,
    childNodes: [preWrap]
}};

const mainEl = {{
    textContent: 'REQ-F018\\nA\\n\\nB',
    querySelectorAll: (sel) => {{
        if (sel.includes('article')) return [fakeTurn];
        return [];
    }}
}};

global.document = {{
    querySelector: (sel) => mainEl
}};

const res = eval(js);
console.log(res);
'''
        proc = subprocess.run(['node', '-e', runner], capture_output=True, text=True, check=True)
        data = json.loads(proc.stdout)
        self.assertTrue(data.get('exists'))
        self.assertEqual(data.get('userText'), 'REQ-F018\nA\n\nB')
        expected_raw = 'REQ-F018\nA\n\nB'
        self.assertEqual(br.canonical_message_sha(data.get('userText')), br.canonical_message_sha(expected_raw))

    def test_f019_persistent_browser_error_reports_blocked(self):
        """F-019: Persistent BrowserRelayError reports BLOCKED_BROWSER_EVALUATION with cause."""
        relay = FakeRelay()
        with mock.patch.object(relay, 'extract_response_for_request', side_effect=br.BrowserRelayError('browser session revoked')), \
             mock.patch.object(br, '_notify_hub'):
            res = relay.wait_for_response('s', 'req-f019', timeout_secs=10, poll_interval=0.001)

        self.assertEqual(res.get('status'), 'BLOCKED_BROWSER_EVALUATION')
        self.assertIn('browser session revoked', res.get('reason', ''))
        self.assertEqual(res.get('error'), 'browser session revoked')
        self.assertEqual(res.get('diagnostic', {}).get('consecutive_errors'), 3)

    def test_f019_transient_browser_error_recovers(self):
        """F-019: Transient BrowserRelayError does not block if extraction recovers within limit."""
        relay = FakeRelay()
        complete_payload = {
            'status': 'OK',
            'text': 'recovered response',
            'textLength': 18,
            'isGenerating': False,
            'hasCopyButton': True,
        }
        with mock.patch.object(relay, 'extract_response_for_request', side_effect=[
            br.BrowserRelayError('transient sync collision'),
            complete_payload,
            complete_payload,
            complete_payload,
            complete_payload,
        ]), mock.patch.object(br, '_notify_hub'):
            res = relay.wait_for_response('s', 'req-f019-transient', timeout_secs=10, poll_interval=0.001)

        self.assertEqual(res.get('status'), 'COMPLETE')
        self.assertEqual(res.get('text'), 'recovered response')


if __name__ == '__main__':
    unittest.main()
