from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import BackendError, Store, failure_details, installer_evidence, same_version, configured_root
from windows_updates import install_driver_update, scan_driver_updates, verify_driver_update


class UpdateRegressionTests(unittest.TestCase):
    def test_trailing_zero_versions(self):
        self.assertTrue(same_version("4.1.314.0", "4.1.314"))
        self.assertFalse(same_version("4.1.315", "4.1.314"))
        self.assertFalse(same_version("4.1.314-beta", "4.1.314"))

    def test_vendor_log_directory_explains_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "installer.log"
            path.mkdir()
            (path / "LOG.setup.exe.log").write_text("Another install instance is found.", encoding="utf-16")
            details = failure_details(0x8A150006, installer_evidence(path))
            self.assertIn("다른 설치", details["reason"])

    def test_location_copy_and_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            default = base / "default"
            with patch("core.default_data_root", return_value=default):
                store = Store(default)
                store.write("history", [{"name": "example"}])
                store.move_data(base / "other")
                for handler in list(store.log.handlers):
                    handler.close()
                    store.log.removeHandler(handler)
                self.assertEqual(configured_root(), base / "other")
                relocated = Store()
                self.assertEqual(relocated.read("history"), [{"name": "example"}])
                relocated.write("history", [{"name": "new record"}])
                relocated.move_data(default)
                self.assertEqual(configured_root(), default)
                self.assertEqual(Store().read("history"), [{"name": "new record"}])
                self.assertEqual(len(list(base.glob("default-backup-*"))), 1)
                for storage in (relocated, Store()):
                    for handler in list(storage.log.handlers):
                        handler.close()
                        storage.log.removeHandler(handler)

    def test_windows_update_uses_exact_id_and_revision(self):
        item = {"id": "01234567-1234-1234-1234-123456789abc", "revision": 3}
        with patch("windows_updates.powershell", return_value={"state": "installed"}) as runner:
            self.assertEqual(install_driver_update(item)["state"], "installed")
            script = runner.call_args.args[0]
            self.assertIn("UpdateID='" + item["id"] + "' and RevisionNumber=3", script)
            self.assertIn("Type='Driver'", script)
            self.assertNotIn("AcceptEula()", script)
            self.assertIsNone(runner.call_args.kwargs["timeout"])
        with patch("windows_updates.powershell", return_value=True):
            self.assertTrue(verify_driver_update(item))

    def test_rejects_untrusted_windows_update_id(self):
        with patch("windows_updates.powershell") as runner:
            with self.assertRaises(BackendError):
                install_driver_update({"id": "not a GUID", "revision": 1})
            runner.assert_not_called()

    def test_driver_search_with_no_candidates(self):
        with patch("windows_updates.powershell", return_value=[]) as runner:
            self.assertEqual(scan_driver_updates(), [])
            self.assertIn("IsInstalled=0 and IsHidden=0 and Type='Driver'", runner.call_args.args[0])
