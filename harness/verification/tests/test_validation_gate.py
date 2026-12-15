"""Unavailable verification tools must never produce a passing release gate."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from harness.tools.deployment import validate


class ValidationGateTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        (self.root/'probe.sh').write_text('#!/bin/sh\n', encoding='utf-8')
        self.enterContext(patch.object(validate,'ROOT',self.root))
        self.enterContext(patch.dict(validate.os.environ,{'BASH':''}))

    def run_gate(self, paths, process=None):
        with patch.object(validate.shutil,'which',side_effect=paths.get), \
                patch.object(validate.subprocess,'run',process or Mock(return_value=Mock(returncode=0))):
            code=validate.main()
        return code,json.loads((self.root/'verification'/'validation.json').read_text('utf-8'))

    def test_python_only_gate_does_not_require_node(self):
        code,report=self.run_gate({'bash':'bash'})
        self.assertEqual(code,0)
        self.assertTrue(report['offline_passed'])
        self.assertNotIn('frontend-tests', report['required_checks'])

    def test_missing_shell_fails_instead_of_silently_skipping(self):
        code,report=self.run_gate({'node':'node'})
        self.assertEqual(code,1)
        self.assertFalse(report['offline_passed'])

    def test_absent_docker_does_not_prevent_offline_gate_or_imply_production_acceptance(self):
        code,report=self.run_gate({'node':'node','bash':'bash'})
        self.assertEqual(code,0)
        self.assertTrue(report['offline_passed'])
        self.assertFalse(report['production_accepted'])
        self.assertEqual(next(c for c in report['checks'] if c['name']=='docker-acceptance')['status'],'unavailable')

    def test_bad_executable_is_recorded_as_failure_without_abandoning_report(self):
        def run(args,**kwargs):
            if args[0]=='missing-bash':raise FileNotFoundError('configured shell does not exist')
            return Mock(returncode=0)
        code,report=self.run_gate({'bash':'missing-bash'},Mock(side_effect=run))
        self.assertEqual(code,1)
        self.assertEqual(next(c for c in report['checks'] if c['name']=='shell-syntax')['status'],'failed')
        self.assertIn('FileNotFoundError',(self.root/'verification'/'shell-syntax.txt').read_text('utf-8'))

    def test_timed_out_checks_leave_an_explicit_failure(self):
        process=Mock(side_effect=subprocess.TimeoutExpired('test',1200))
        code,report=self.run_gate({'node':'node','bash':'bash'},process)
        self.assertEqual(code,1)
        self.assertFalse(report['offline_passed'])
        self.assertIn('TimeoutExpired',(self.root/'verification'/'core-tests.txt').read_text('utf-8'))

    def test_knowledge_suite_failure_cannot_disappear_from_gate(self):
        def run(args,**kwargs):
            failed = 'harness/knowledge/knowledge_engine/tests' in args
            return Mock(returncode=int(failed))
        code,report=self.run_gate({'bash':'bash'},Mock(side_effect=run))
        self.assertEqual(code,1)
        self.assertFalse(report['offline_passed'])
        self.assertEqual(next(c for c in report['checks'] if c['name']=='knowledge-tests')['status'],'failed')


if __name__=='__main__':unittest.main()
