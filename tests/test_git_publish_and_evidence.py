"""F-007, F-010: real local *temporary* Git remotes; no network or push to GitHub."""
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / 'skills' / 'chatgpt-review' / 'scripts' / 'workflow.py'
spec = importlib.util.spec_from_file_location('review_workflow_git_evidence', SCRIPT)
wf = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = wf
spec.loader.exec_module(wf)

SHA = 'f7206a4c731394fa86aafc0dbb0f99bee556fe00'


def git(where,*args):
    result=subprocess.run(['git',*args],cwd=where,capture_output=True,text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class GitRemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root=pathlib.Path(self.temp.name)
        self.work=root/'work'; self.work.mkdir()
        self.origin=root/'origin.git'; self.backup=root/'backup.git'
        git(root,'init','--bare',str(self.origin))
        git(root,'init','--bare',str(self.backup))
        git(self.work,'init')
        git(self.work,'config','user.name','Fixture Author')
        git(self.work,'config','user.email','fixture@example.invalid')
        (self.work/'a.txt').write_text('example',encoding='utf-8')
        git(self.work,'add','a.txt')
        git(self.work,'commit','-m','fixture')
        self.sha=git(self.work,'rev-parse','HEAD')
        git(self.work,'branch','-M','main')
        git(self.work,'remote','add','origin',str(self.origin))
        git(self.work,'remote','add','backup',str(self.backup))

    def test_f007_commit_on_other_remote_is_not_pushed_to_target(self):
        git(self.work,'push','backup','main')
        self.assertEqual(wf.check_remote_publish_status(self.work,self.sha,expected_repo_url=str(self.origin)), 'UNPUSHED')

    def test_f007_stale_origin_tracking_ref_does_not_prove_publish(self):
        git(self.work,'push','-u','origin','main')
        git(self.origin,'update-ref','-d','refs/heads/main')
        self.assertEqual(wf.check_remote_publish_status(self.work,self.sha,expected_repo_url=str(self.origin)), 'UNPUSHED')

    def test_f007_target_remote_has_commit(self):
        git(self.work,'push','origin','main')
        self.assertEqual(wf.check_remote_publish_status(self.work,self.sha,expected_repo_url=str(self.origin)), 'PUSHED')

    def test_f007_missing_remote_unknown(self):
        git(self.work,'remote','set-url','origin',str(self.work/'missing.git'))
        self.assertEqual(wf.check_remote_publish_status(self.work,self.sha), 'UNKNOWN')

    def test_f012_non_origin_remote_matching_repo_url_is_pushed(self):
        upstream = self.work.parent / 'upstream.git'
        git(self.work.parent, 'init', '--bare', str(upstream))
        git(self.work, 'remote', 'add', 'upstream', str(upstream))
        git(self.work, 'push', 'upstream', 'main')
        self.assertEqual(
            wf.check_remote_publish_status(self.work, self.sha, expected_repo_url=str(upstream)),
            'PUSHED',
        )
        self.assertEqual(
            wf.check_remote_publish_status(self.work, self.sha, expected_repo_url=str(self.origin)),
            'UNPUSHED',
        )
        self.assertEqual(
            wf.check_remote_publish_status(self.work, self.sha, remote='upstream', expected_repo_url=str(upstream)),
            'PUSHED',
        )
        self.assertEqual(
            wf.check_remote_publish_status(self.work, self.sha, remote='upstream', expected_repo_url=str(self.origin)),
            'UNKNOWN',
        )

    def test_f013_dry_run_never_fetches_or_mutates_remote_tracking_refs(self):
        git(self.work, 'push', '-u', 'origin', 'main')
        (self.work / 'b.txt').write_text('second', encoding='utf-8')
        git(self.work, 'add', 'b.txt')
        git(self.work, 'commit', '-m', 'second')
        second_sha = git(self.work, 'rev-parse', 'HEAD')
        # Push an extra branch on origin that local work does not have, then run allow_fetch=False
        git(self.work, 'push', 'origin', 'HEAD:refs/heads/extra')
        refs_before = git(self.work, 'show-ref')
        status = wf.check_remote_publish_status(
            self.work, second_sha, expected_repo_url=str(self.origin), allow_fetch=False
        )
        refs_after = git(self.work, 'show-ref')
        self.assertEqual(status, 'PUSHED')
        self.assertEqual(refs_before, refs_after)

        # Even when commit is not a branch tip (only an ancestor), allow_fetch=False must not fetch
        (self.work / 'c.txt').write_text('third', encoding='utf-8')
        git(self.work, 'add', 'c.txt')
        git(self.work, 'commit', '-m', 'third')
        git(self.work, 'push', 'origin', 'HEAD:refs/heads/extra')
        refs_before_2 = git(self.work, 'show-ref')
        status_2 = wf.check_remote_publish_status(
            self.work, second_sha, expected_repo_url=str(self.origin), allow_fetch=False
        )
        refs_after_2 = git(self.work, 'show-ref')
        self.assertEqual(status_2, 'UNKNOWN')
        self.assertEqual(refs_before_2, refs_after_2)


class TestEvidenceTests(unittest.TestCase):
    def evidence(self, **overrides):
        item={'command':'python -m unittest','exit_code':0,
              'tested_sha':SHA,'executed_at':'2026-11-13T12:30:00+02:00'}
        item.update(overrides)
        return json.dumps(item)

    def test_f010_missing_executed_at_rejected(self):
        item=json.loads(self.evidence()); del item['executed_at']
        with self.assertRaises(wf.WorkflowError):
            wf.parse_and_validate_test_evidence(json.dumps(item), SHA)

    def test_f010_text_evidence_without_timestamp_rejected(self):
        s=f'command: pytest\nexit_code: 0\ntested_sha: {SHA}\n'
        with self.assertRaises(wf.WorkflowError):
            wf.parse_and_validate_test_evidence(s,SHA)

    def test_f010_timestamp_alias_does_not_substitute_execution_time(self):
        item=json.loads(self.evidence()); item['timestamp']=item.pop('executed_at')
        with self.assertRaises(wf.WorkflowError):
            wf.parse_and_validate_test_evidence(json.dumps(item), SHA)

    def test_f010_false_exit_code_rejected(self):
        with self.assertRaises(wf.WorkflowError):
            wf.parse_and_validate_test_evidence(self.evidence(exit_code=False),SHA)

    def test_f010_timestamp_preserved(self):
        out=wf.parse_and_validate_test_evidence(self.evidence(),SHA)
        self.assertEqual(out['executed_at'],'2026-11-13T12:30:00+02:00')
        self.assertIn('recorded_at',out)

    def test_f010_sha_mismatch_rejected(self):
        with self.assertRaises(wf.WorkflowError):
            wf.parse_and_validate_test_evidence(self.evidence(tested_sha='a'*40),SHA)


if __name__=='__main__':
    unittest.main()
