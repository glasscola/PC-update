import os
from pathlib import Path
import tempfile
import unittest

from core import Store, failure_details, failure_text, record_failure
from app_icons import icon_reference, normalized_name, name_score, windows_icon_png


class FailureExplanationTests(unittest.TestCase):
    def test_file_in_use_is_explained_without_claiming_process_name(self):
        result = failure_details('0x80070020', '다운로드 중 https://example.com/file.msi\n0x80070020 : The process cannot access the file because it is being used by another process.')
        self.assertIn('다른 프로세스', result['reason'])
        self.assertIn('제공되지 않았습니다', result['reason'])
        self.assertEqual(result['stage'], '다운로드 / 설치 준비')
        self.assertIn('재부팅', result['action'])
        self.assertNotIn('로그를 확인', failure_text(result))
        self.assertIn('being used', result['evidence'])

    def test_installer_phase_and_unknown_code_preserve_actual_response(self):
        result = failure_details(0x8A150115, 'Starting package install\nInstaller failed: required component is missing.')
        self.assertEqual(result['stage'], '설치 프로그램 실행')
        self.assertIn('required component is missing', failure_text(result))

    def test_legacy_history_reads_its_output_without_rewriting_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            try:
                (store.root / 'logs' / 'example-command.txt').write_text('다운로드 중 file.msi\n0x80070020 : file is being used', encoding='utf-8')
                record = {'status': '실패', 'code': '0x80070020', 'log': 'example-command.txt', 'message': '로그를 확인하세요.'}
                detail = record_failure(record, store)
                self.assertIn('다른 프로세스', detail['reason'])
                self.assertIn('file is being used', detail['evidence'])
                self.assertNotIn('failure', record)
            finally:
                for handler in list(store.log.handlers):
                    handler.close()
                    store.log.removeHandler(handler)

    def test_cancellation_is_not_generic_failure(self):
        self.assertIn('취소', failure_details(0x800704C7)['reason'])


class LocalIconTests(unittest.TestCase):
    def test_quoted_executable_and_negative_resource_id(self):
        self.assertEqual(icon_reference('"C:\\Program Files\\App, Inc\\app.exe",-12'), ('C:\\Program Files\\App, Inc\\app.exe', -12))

    def test_unquoted_path_and_resource_id(self):
        self.assertEqual(icon_reference('C:\\Apps\\app.exe,0'), ('C:\\Apps\\app.exe', 0))

    def test_versions_and_architecture_do_not_prevent_matching(self):
        self.assertEqual(normalized_name('7-Zip 26.01 (x64)'), normalized_name('7-Zip'))
        self.assertEqual(normalized_name('CPUID HWMonitor 1.64'), normalized_name('CPUID HWMonitor'))
        self.assertEqual(name_score('bandizip', 'bandizip'), 100)
        self.assertEqual(name_score('chrome', 'unrelated'), 0)

    def test_windows_resource_renders_real_png(self):
        executable = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/notepad.exe'
        png = windows_icon_png(executable)
        self.assertTrue(png and png.startswith(b'\x89PNG'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
