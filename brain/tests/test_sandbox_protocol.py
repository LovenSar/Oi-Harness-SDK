import os
import importlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aovs.sandbox import OUTPUT_CAP, remote_python, run_python
from aovs.util import AppError


class SandboxProtocolTests(unittest.TestCase):
    def test_operator_image_pin_is_used_for_probe_and_execution(self):
        import aovs.sandbox as sandbox
        pinned='sha256:'+'a'*64
        try:
            with patch.dict(os.environ,{'AOVS_SANDBOX_IMAGE':pinned,'AOVS_EXECUTION_GATEWAY':'0'}), tempfile.TemporaryDirectory() as folder:
                importlib.reload(sandbox)
                tools=MagicMock()
                tools.store.run.return_value={'project_id':'P1'}
                tools.workspace.files.return_value=[]
                tools.workspace.root.return_value=Path(folder)
                process=MagicMock(returncode=0);process.poll.return_value=0
                with patch('aovs.sandbox.shutil.which',return_value='docker'), \
                        patch('aovs.sandbox.subprocess.run',return_value=MagicMock(returncode=0)) as control, \
                        patch('aovs.sandbox.subprocess.Popen',return_value=process) as launch:
                    sandbox.run_python(tools,'R1','print(1)')
                self.assertEqual(sandbox.IMAGE,pinned)
                self.assertEqual(control.call_args_list[0].args[0],['docker','image','inspect',pinned])
                self.assertIn(pinned,launch.call_args.args[0])
        finally:importlib.reload(sandbox)

    def test_gateway_success_requires_typed_complete_execution_result(self):
        valid = {'exit_code': 0, 'timed_out': False, 'truncated': False, 'output': 'ok'}
        invalid = [None, {}, [], {**valid, 'exit_code': False}, {**valid, 'exit_code': 0.0},
                   {**valid, 'exit_code': None}, {**valid, 'exit_code': 2**40},
                   {**valid, 'timed_out': 0}, {**valid, 'truncated': ''},
                   {**valid, 'output': []}, {**valid, 'output': 'x' * (OUTPUT_CAP + 1)}]
        with patch('aovs.champion.champion_settings', return_value=('http://gateway', 'token')):
            for value in invalid:
                with self.subTest(value=str(value)[:80]), \
                        patch('aovs.champion.champion_request', return_value=value):
                    with self.assertRaises(AppError) as caught:
                        remote_python({}, 'print(1)')
                    self.assertEqual(caught.exception.code, 'protocol')
            with patch('aovs.champion.champion_request', return_value=valid):
                self.assertEqual(remote_python({}, 'print(1)'), valid)

    def test_model_code_execution_uses_same_gateway_response_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            tools = MagicMock()
            tools.store.run.return_value = {'project_id': 'P1'}
            tools.workspace.root.return_value = Path(folder)
            with patch.dict(os.environ, {'AOVS_EXECUTION_GATEWAY': '1'}), \
                    patch('aovs.champion.champion_settings', return_value=('http://gateway', 'token')), \
                    patch('aovs.champion.champion_request', return_value={'exit_code': False}):
                with self.assertRaises(AppError) as caught:
                    run_python(tools, 'R1', 'print(1)')
                self.assertEqual(caught.exception.code, 'protocol')

    def test_container_label_uses_configured_stack(self):
        with tempfile.TemporaryDirectory() as folder:
            tools = MagicMock()
            tools.store.run.return_value = {'project_id': 'P1'}
            tools.workspace.files.return_value = []
            tools.workspace.root.return_value = Path(folder)
            process = MagicMock(returncode=0)
            process.poll.return_value = 0
            with patch.dict(os.environ, {'AOVS_EXECUTION_GATEWAY': '0', 'CORTEX_STACK_ID': 'smoke-isolated'}), \
                    patch('aovs.sandbox.shutil.which', return_value='docker'), \
                    patch('aovs.sandbox.subprocess.run', return_value=MagicMock(returncode=0)), \
                    patch('aovs.sandbox.subprocess.Popen', return_value=process) as launch:
                run_python(tools, 'R1', 'print(1)')
            self.assertIn('--label=aovs.stack=smoke-isolated', launch.call_args.args[0])
            self.assertNotIn('--label=aovs.stack=binshao', launch.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
