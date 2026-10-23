"""Windows integration regressions. Registry writes are mocked."""
import subprocess
import sys
import unittest
from unittest.mock import patch, MagicMock
import native


class NativeTests(unittest.TestCase):
    def test_frozen_startup_quotes_executable(self):
        executable = r'C:\Program Files\PC Update Manager\PCUpdateManager.exe'
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', executable):
            self.assertEqual(native.startup_command(), subprocess.list2cmdline([executable, '--background']))

    def test_startup_on_writes_current_user_only(self):
        handle = MagicMock()
        with patch.object(native.winreg, 'CreateKeyEx') as create, patch.object(native.winreg, 'SetValueEx') as write:
            create.return_value.__enter__.return_value = handle
            native.set_startup(True)
            self.assertEqual(create.call_args.args[0], native.winreg.HKEY_CURRENT_USER)
            self.assertEqual(write.call_args.args[1], native.RUN_NAME)
            self.assertIn('--background', write.call_args.args[4])

    def test_startup_off_removes_only_own_entry(self):
        with patch.object(native.winreg, 'CreateKeyEx'), patch.object(native.winreg, 'DeleteValue') as delete:
            native.set_startup(False)
            self.assertEqual(delete.call_args.args[1], native.RUN_NAME)

    def test_startup_off_without_entry_is_safe(self):
        with patch.object(native.winreg, 'CreateKeyEx'), patch.object(native.winreg, 'DeleteValue', side_effect=FileNotFoundError):
            native.set_startup(False)

    def test_single_instance_event_and_cleanup(self):
        # Test-specific object names, so an actual running app is unaffected.
        import os
        with patch.object(native, 'MUTEX_NAME', 'Local\\PCUM-Test-Mutex-' + str(os.getpid())), \
             patch.object(native, 'EVENT_NAME', 'Local\\PCUM-Test-Event-' + str(os.getpid())):
            first = native.SingleInstance()
            second = native.SingleInstance()
            try:
                self.assertFalse(first.existing)
                self.assertTrue(second.existing)
                self.assertTrue(first.requested())
                self.assertFalse(first.requested())
            finally:
                second.close()
                first.close()
            third = native.SingleInstance()
            try:
                self.assertFalse(third.existing)
            finally:
                third.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
