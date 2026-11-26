"""Attachment preparation must retain failures and never overwrite another input."""
import http.client
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from launcher_support import download_attachments


class LauncherAttachmentTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory=Path(temporary.name)/'attachments'

    def download(self,attachments):
        return download_attachments('C1',attachments,self.directory,'http://platform.invalid/',
                                    'private-fixture-token','competition')

    def test_duplicate_basenames_keep_both_contents_and_source_mapping(self):
        with patch('launcher_support.request_bytes',side_effect=[b'one',b'two']) as request:
            result=self.download(['a/data.bin',{'name':'b/data.bin'}])
        self.assertEqual([r['path'] for r in result],['data.bin','data-2.bin'])
        self.assertEqual([r['name'] for r in result],['a/data.bin','b/data.bin'])
        self.assertEqual((self.directory/'data.bin').read_bytes(),b'one')
        self.assertEqual((self.directory/'data-2.bin').read_bytes(),b'two')
        self.assertIn('/C1/attachments/a%2Fdata.bin?',request.call_args_list[0].args[0])
        self.assertEqual(request.call_args.kwargs,{'timeout':60,'maximum':32*1024*1024})

    def test_preexisting_input_is_never_overwritten(self):
        self.directory.mkdir()
        path=self.directory/'same.txt'
        path.write_text('existing')
        with patch('launcher_support.request_bytes',return_value=b'new'):
            result=self.download(['same.txt'])
        self.assertEqual(path.read_text(),'existing')
        self.assertEqual(result[0]['path'],'same-2.txt')

    def test_failed_download_is_explicit_and_does_not_block_other_files(self):
        with patch('launcher_support.request_bytes',side_effect=[TimeoutError('private-fixture-token timed out'),b'ok']):
            result=self.download(['failed.bin','working.bin'])
        self.assertEqual(result[0]['status'],'failed')
        self.assertNotIn('private-fixture-token',result[0]['error'])
        self.assertFalse((self.directory/'failed.bin').exists())
        self.assertEqual(result[1]['status'],'downloaded')

    def test_invalid_names_and_large_list_are_bounded(self):
        with patch('launcher_support.request_bytes',return_value=b'x') as request:
            result=self.download([None,{},'../','..','bad\x00name']+['a.txt']*30)
        self.assertEqual(request.call_count,15)
        self.assertTrue(all(item['status']=='failed' for item in result[:5]))
        self.assertEqual(result[-1],{'status':'omitted','count':15,'reason':'20 attachment limit'})

    def test_short_response_is_reported_without_creating_file(self):
        with patch('launcher_support.request_bytes',side_effect=http.client.IncompleteRead(b'partial')):
            result=self.download(['short.bin'])
        self.assertEqual(result[0]['status'],'failed')
        self.assertFalse((self.directory/'short.bin').exists())

    def test_incomplete_file_is_removed_after_write_failure(self):
        with patch('launcher_support.request_bytes',return_value=b'content'), \
                patch.object(Path,'chmod',side_effect=OSError('disk error')):
            result=self.download(['broken.bin'])
        self.assertEqual(result[0]['status'],'failed')
        self.assertFalse((self.directory/'broken.bin').exists())


if __name__=='__main__':unittest.main()
