"""F-005: source-provenance and user-decision gates, with temp files only."""
import hashlib
import importlib.util
import json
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
        self.state['active_transaction'] = {
            'request_id':'req-x', 'kind':'review','round':1,'head_sha':SHA,
            'delivery_status':'CONFIRMED_USER_TURN','applied':False,
            'chat_url':self.state['chat_url'],
            'raw_response_path':'logs/round-1-review-chatgpt.txt',
            'raw_response_sha256':hashlib.sha256(b'legitimate original').hexdigest(),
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


if __name__=='__main__':
    unittest.main()
