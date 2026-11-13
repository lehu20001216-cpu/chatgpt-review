"""F-009: archived debug scripts are inert and bsk lookup has no private fallback."""
import importlib.util
import os
import pathlib
import unittest
from unittest import mock

SCRIPTS=pathlib.Path(__file__).resolve().parents[1]/'skills'/'chatgpt-review'/'scripts'
spec=importlib.util.spec_from_file_location('browser_relay_debug_test',SCRIPTS/'browser_relay.py')
br=importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name]=br
spec.loader.exec_module(br)

LEGACY = ['check_chat_state','click_send','find_input_ref','patch_relay','patch_slice',
          'patch_vom_click','probe_input','read_input_text','save_assistant_reply',
          'save_main_reply','save_real_plan','step_test','submit_direct',
          'test_bsk_fill','test_dynamic_ref','test_focus','test_inject','test_insert',
          'test_no_ctx','test_ref','test_selector','test_wait_sync']


class DebugEntrypointTests(unittest.TestCase):
    def test_f009_legacy_scripts_not_importable_or_runnable(self):
        for name in LEGACY:
            with self.subTest(name=name):
                self.assertFalse((SCRIPTS/(name+'.py')).exists())
                self.assertTrue((SCRIPTS/'dev'/'archived'/(name+'.py.txt')).is_file())

    def test_f009_no_hardcoded_private_bsk_path(self):
        text=(SCRIPTS/'browser_relay.py').read_text('utf-8')
        self.assertNotIn(r'C:\Users\ASUS',text)

    def test_f009_missing_bsk_fails_cleanly(self):
        with mock.patch.object(br.shutil,'which',return_value=None):
            with self.assertRaisesRegex(br.BrowserRelayError,'bsk executable not found'):
                br.BrowserRelay()


if __name__=='__main__':
    unittest.main()
