"""F-005: source-provenance and user-decision gates, with temp files only."""
import hashlib
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / 'skills' / 'chatgpt-review' / 'scripts' / 'workflow.py'
spec = importlib.util.spec_from_file_location('review_workflow_transaction', SCRIPT)
wf = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = wf
spec.loader.exec_module(wf)
SHA = 'f7206a4c731394fa86aafc0dbb0f99bee556fe00'


class ReparseSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.task = self.root / 'handoffs' / 'task-x'
        self.logs = self.task / 'logs'
        self.logs.mkdir(parents=True)
        (self.root/'handoffs'/'.current-task').write_text('task-x', encoding='utf-8')
        self.state = {
            'task_id':'task-x', 'head_sha':SHA,
            'stage':wf.STAGE_BLOCKED,
            'business_stage':wf.STAGE_WAITING_REVIEW,
            'blocked_from_stage':wf.STAGE_WAITING_REVIEW,
            'round':1, 'chat_url':'https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc',
            'active_transaction':None, 'last_feedback':None,
        }
        self.file = self.logs/'round-1-review-chatgpt.txt'
        self.file.write_text('untrusted user-controlled JSON',encoding='utf-8')
        wf.save_state(self.task, self.state)
        self.fake_root = mock.patch.object(wf, 'project_root', return_value=self.root)
        self.fake_root.start()
        self.addCleanup(self.fake_root.stop)

    def test_f005_reparse_forged_file_without_transaction_rejected(self):
        with self.assertRaisesRegex(wf.WorkflowError, 'transaction'):
            wf.cmd_reparse(self.root, task_id='task-x', file_path=str(self.file))
        state = wf.load_state(self.task)
        self.assertIsNone(state.get('last_feedback'))
        self.assertNotEqual(state['stage'], wf.STAGE_WAITING_USER_DECISION)

    def test_f005_reparse_modified_raw_log_rejected(self):
        msg = 'req-task-x-r1-review\nfull review request'
        self.state['active_transaction'] = {
            'request_id': 'req-task-x-r1-review',
            'kind': 'review',
            'round': 1,
            'head_sha': SHA,
            'message': msg,
            'message_hash': wf.compute_hash(msg),
            'delivery_status': 'CONFIRMED_USER_TURN',
            'applied': False,
            'chat_url': self.state['chat_url'],
            'raw_response_path': 'logs/round-1-review-chatgpt.txt',
            'raw_response_sha256': hashlib.sha256(b'legitimate original').hexdigest(),
        }
        wf.save_state(self.task, self.state)
        with self.assertRaisesRegex(wf.WorkflowError, 'changed'):
            wf.cmd_reparse(self.root,task_id='task-x')
        self.assertIsNone(wf.load_state(self.task)['last_feedback'])

    def test_f005_reparse_already_applied_is_rejected(self):
        self.state['active_transaction'] = {
            'request_id':'req-x','kind':'review','round':1,'head_sha':SHA,
            'delivery_status':'CONFIRMED_USER_TURN','applied':True,
        }
        wf.save_state(self.task, self.state)
        with self.assertRaises(wf.WorkflowError):
            wf.cmd_reparse(self.root,task_id='task-x')

    def test_f005_new_review_cannot_run_while_waiting_user_decision(self):
        self.state['stage'] = wf.STAGE_WAITING_USER_DECISION
        wf.save_state(self.task, self.state)
        with mock.patch.object(wf, 'verify_source_identity',side_effect=AssertionError('should not run')):
            result = wf.execute_exchange(self.task, dry_run=True)
        self.assertEqual(result['status'],'BLOCKED')

    def test_f005_reparse_valid_pinned_response_succeeds(self):
        valid_reply = (
            'Reviewed the pinned commit.\n\n'
            '```json:chatgpt-review\n'
            + json.dumps({
                'task_id': 'task-x',
                'round': 1,
                'reviewed_head_sha': SHA,
                'decision': 'CHANGES_REQUESTED',
                'findings': [{
                    'id': 'F-001',
                    'description': 'Sample finding',
                    'severity': 'P2',
                    'file': 'skills/chatgpt-review/scripts/workflow.py',
                    'line': 10,
                    'evidence': 'Verified in test.',
                }],
                'next_action': 'Await user decision.',
            })
            + '\n```\n'
        )
        raw_bytes = valid_reply.encode('utf-8')
        self.file.write_bytes(raw_bytes)
        msg = 'req-task-x-r1-review\nfull review request'
        self.state['active_transaction'] = {
            'request_id': 'req-task-x-r1-review',
            'kind': 'review',
            'round': 1,
            'head_sha': SHA,
            'message': msg,
            'message_hash': wf.compute_hash(msg),
            'delivery_status': 'CONFIRMED_USER_TURN',
            'applied': False,
            'chat_url': self.state['chat_url'],
            'raw_response_path': 'logs/round-1-review-chatgpt.txt',
            'raw_response_sha256': hashlib.sha256(raw_bytes).hexdigest(),
        }
        wf.save_state(self.task, self.state)
        with mock.patch.object(wf, 'verify_source_identity'), \
             mock.patch.object(wf, 'check_remote_publish_status', return_value='PUSHED'):
            rc = wf.cmd_reparse(self.root, task_id='task-x')
        self.assertEqual(rc, 0)
        updated = wf.load_state(self.task)
        self.assertEqual(updated['stage'], wf.STAGE_WAITING_USER_DECISION)
        self.assertTrue(updated['active_transaction']['applied'])
        self.assertIsNotNone(updated.get('last_feedback'))
        self.assertEqual(updated['last_feedback']['decision'], 'CHANGES_REQUESTED')
        fb_id = updated['last_feedback']['feedback_id']

        with self.assertRaises(wf.WorkflowError):
            wf.cmd_reparse(self.root, task_id='task-x')

        with mock.patch.object(wf, 'verify_source_identity'), \
             mock.patch.object(wf, 'check_remote_publish_status', return_value='PUSHED'):
            wf.decide_user_feedback(
                project=self.root,
                task_id='task-x',
                feedback_id=fb_id,
                decision='CONTINUE',
                instructions='Fix selected finding',
                finding_ids=['F-001'],
            )
        after_decide = wf.load_state(self.task)
        self.assertEqual(after_decide['stage'], wf.STAGE_WAITING_FIX_OR_DIAGNOSIS)

    def test_f014_reparse_rejects_incomplete_transaction(self):
        valid_reply = (
            'Reviewed.\n\n'
            '```json:chatgpt-review\n'
            + json.dumps({
                'task_id': 'task-x',
                'round': 1,
                'reviewed_head_sha': SHA,
                'decision': 'CHANGES_REQUESTED',
                'findings': [{
                    'id': 'F-001',
                    'description': 'Sample',
                    'severity': 'P2',
                    'file': 'skills/chatgpt-review/scripts/workflow.py',
                    'line': 10,
                    'evidence': 'Direct.',
                }],
                'next_action': 'Await user.',
            })
            + '\n```\n'
        )
        raw_bytes = valid_reply.encode('utf-8')
        self.file.write_bytes(raw_bytes)
        self.state['active_transaction'] = {
            'request_id': 'req-task-x-r1-review',
            'kind': 'review',
            'round': 1,
            'head_sha': SHA,
            'delivery_status': 'CONFIRMED_USER_TURN',
            'applied': False,
            'chat_url': self.state['chat_url'],
            'raw_response_path': 'logs/round-1-review-chatgpt.txt',
            'raw_response_sha256': hashlib.sha256(raw_bytes).hexdigest(),
        }
        wf.save_state(self.task, self.state)
        with self.assertRaises((wf.WorkflowError, wf.DeliveryError)):
            wf.cmd_reparse(self.root, task_id='task-x')
        after = wf.load_state(self.task)
        self.assertIsNone(after.get('last_feedback'))
        self.assertNotEqual(after['stage'], wf.STAGE_WAITING_USER_DECISION)

    def test_f013_execute_exchange_dry_run_skips_fetch_and_preserves_state(self):
        (self.task / 'TASK_BRIEF.md').write_text('# Task\n\nDry run check.\n', encoding='utf-8')
        self.state.update({
            'stage': wf.STAGE_WAITING_PLAN,
            'business_stage': wf.STAGE_WAITING_PLAN,
            'blocked_from_stage': None,
            'planning_attempt': 1,
            'repo_url': 'https://github.com/example/repo',
            'active_transaction': None,
        })
        wf.save_state(self.task, self.state)
        before_state = wf.load_state(self.task)

        with mock.patch.object(wf, 'check_remote_publish_status', return_value='UNKNOWN') as mock_remote, \
             mock.patch.object(wf, 'verify_source_identity'), \
             mock.patch.object(wf, 'BrowserRelay', side_effect=AssertionError('should not instantiate BrowserRelay')):
            res = wf.execute_exchange(self.task, dry_run=True)

        self.assertEqual(res['status'], 'DRY_RUN')
        mock_remote.assert_called_once()
        self.assertIs(mock_remote.call_args.kwargs.get('allow_fetch'), False)
        after_state = wf.load_state(self.task)
        self.assertEqual(before_state, after_state)

    def test_f011_missing_bsk_blocks_without_send_attempted_and_allows_retry(self):
        (self.task / 'TASK_BRIEF.md').write_text('# Task\n\nFix F-011.\n', encoding='utf-8')
        self.state.update({
            'stage': wf.STAGE_WAITING_PLAN,
            'business_stage': wf.STAGE_WAITING_PLAN,
            'blocked_from_stage': None,
            'planning_attempt': 1,
            'repo_url': 'https://github.com/example/repo',
            'active_transaction': None,
        })
        wf.save_state(self.task, self.state)

        plan_reply = (
            'Plan ready.\n\n'
            '```json:chatgpt-review\n'
            + json.dumps({
                'task_id': 'task-x',
                'round': 1,
                'reviewed_head_sha': SHA,
                'decision': 'PLAN_READY',
                'steps': ['Inspect workflow'],
                'check': 'python -m unittest',
                'findings': [],
                'next_action': 'Wait for user decision.',
            })
            + '\n```\n'
        )

        with mock.patch.object(wf, 'check_remote_publish_status', return_value='PUSHED'), \
             mock.patch.object(wf, 'verify_source_identity'), \
             mock.patch('shutil.which', return_value=None), \
             mock.patch.dict(os.environ, {'CHATGPT_REVIEW_BSK': '', 'BSK_BIN': ''}):
            res1 = wf.execute_exchange(self.task)

        self.assertEqual(res1['status'], 'BLOCKED')
        self.assertIn('BLOCKED_NO_BROWSER', res1['reason'])
        st1 = wf.load_state(self.task)
        self.assertIsNone(st1.get('active_transaction'))

        with mock.patch.object(wf, 'check_remote_publish_status', return_value='PUSHED'), \
             mock.patch.object(wf, 'verify_source_identity'), \
             mock.patch.object(wf.BrowserRelay, '__init__', return_value=None), \
             mock.patch.object(wf.BrowserRelay, 'run_e2e_review', return_value={
                 'status': 'SUCCESS',
                 'response_text': plan_reply,
                 'chat_url': self.state['chat_url'],
             }) as mock_run:
            res2 = wf.execute_exchange(self.task)

        self.assertNotEqual(res2.get('status'), 'BLOCKED')
        mock_run.assert_called_once()
        self.assertFalse(mock_run.call_args.kwargs.get('skip_send'))
        st2 = wf.load_state(self.task)
        self.assertEqual(st2['stage'], wf.STAGE_WAITING_USER_DECISION)


if __name__=='__main__':
    unittest.main()
