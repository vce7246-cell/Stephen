"""Byte-exact patch application in disposable copies; no workspace Git changes."""
import subprocess
import tempfile
from pathlib import Path
import unittest


class SourceDiffTests(unittest.TestCase):
    def roundtrip(self,before,after):
        from tools.source_diff import file_patch
        patch=file_patch('sample.py',before,after)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);patch_file=root/'change.patch';patch_file.write_bytes(patch)
            if before is not None:(root/'sample.py').write_bytes(before)
            subprocess.run(['git','init','--quiet',str(root)],check=True,capture_output=True)
            command=['git','--no-optional-locks','-c','core.autocrlf=false','apply']
            subprocess.run(command+['--check',str(patch_file)],cwd=root,check=True,capture_output=True)
            subprocess.run(command+[str(patch_file)],cwd=root,check=True,capture_output=True)
            self.assertEqual(after,(root/'sample.py').read_bytes() if (root/'sample.py').exists() else None)
        return patch

    def test_missing_final_newline_in_old_file(self):
        data=self.roundtrip(b'first\nlast',b'first\nlast\n')
        self.assertIn(b'\n\\ No newline at end of file\n',data)
        self.assertNotIn(b'-last+last',data)

    def test_missing_final_newline_in_both_files(self):
        data=self.roundtrip(b'first\nold',b'first\nnew')
        self.assertEqual(2,data.count(b'\\ No newline at end of file'))

    def test_crlf_does_not_become_double_cr_or_whole_file_noise(self):
        before=b''.join(f'line{i}\r\n'.encode() for i in range(40))
        after=before.replace(b'line20\r\n',b'changed\r\n')
        data=self.roundtrip(before,after)
        self.assertNotIn(b'\r\r\n',data)
        self.assertEqual(1,sum(line.startswith(b'-') and not line.startswith(b'---') for line in data.splitlines()))

    def test_actual_line_ending_change_is_preserved(self):
        self.roundtrip(b'first\nlast',b'first\r\nlast\r\n')

    def test_added_file_without_final_newline(self):
        self.roundtrip(None,b'created')

    def test_deleted_file_without_final_newline(self):
        self.roundtrip(b'deleted',None)
