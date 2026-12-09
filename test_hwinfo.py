import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import hwinfo
from core import Store, Winget, CommandResult


class HardwareInfoUpdateTests(unittest.TestCase):
    def setUp(self):
        self.selected = dict(id=hwinfo.PACKAGE, name="HWiNFO® 64", current="8.48", latest="8.54", source="winget")

    def test_scan_replaces_stale_catalog_and_keeps_other_apps(self):
        unrelated = dict(id="A.B", latest="1.2", source="winget")
        with patch.object(hwinfo, "installed_version", return_value="8.48"), patch.object(hwinfo, "offered_version", return_value="8.60"):
            rows = hwinfo.merge_offers([self.selected, unrelated])
            self.assertIn(unrelated, rows)
            self.assertEqual(rows[-1]["source"], hwinfo.SOURCE)
            self.assertEqual(rows[-1]["latest"], "8.60")
            self.assertEqual(hwinfo.merge_offers([])[0]["current"], "8.48")

    def test_scan_preserves_newer_winget_offer(self):
        newer = dict(self.selected, latest="8.62")
        with patch.object(hwinfo, "installed_version", return_value="8.48"), patch.object(hwinfo, "offered_version", return_value="8.60"):
            self.assertEqual(hwinfo.merge_offers([newer]), [newer])

    def test_catalog_filters_portable_and_beta(self):
        html = b"hwi_990.zip hwi_961-6543x.exe hwi_862x.exe"
        with patch.object(hwinfo, "fetch", return_value=io.BytesIO(html)):
            self.assertEqual(hwinfo.offered_version(), "8.62")

    def test_hash_mismatch_never_launches(self):
        with patch.object(hwinfo, "fetch", side_effect=lambda *a: io.BytesIO(b"not an installer")), patch.object(hwinfo, "validate_and_run") as launch:
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                hwinfo.apply_update("8.60", None, lambda _: None)
            launch.assert_not_called()

    def test_installer_error_does_not_launch_second_copy(self):
        with patch.object(hwinfo, "fetch_installer", return_value="1" * 64) as fetch, patch.object(
                hwinfo, "validate_and_run", side_effect=["8.60", RuntimeError("cancelled")]) as validate:
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                hwinfo.apply_update("8.60", None, lambda _: None)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual([c.kwargs["install"] for c in validate.call_args_list], [False, True])

    def test_selection_uses_exact_version_after_403(self):
        with TemporaryDirectory() as folder:
            store = Store(Path(folder))
            try:
                backend = Winget(store, executable="winget.exe")
                with patch.object(backend, "run_upgrade", return_value=CommandResult([], 0x80190193, "Forbidden")), patch.object(
                        hwinfo, "installed_version", side_effect=["8.48", "8.48", "8.54"]), patch.object(hwinfo, "apply_update", return_value=0) as install:
                    result = backend.install(self.selected)
                    self.assertEqual(install.call_args.args[0], "8.54")
                    self.assertEqual(result["status"], "성공")
                    self.assertEqual(result["winget_code"], "0x80190193")
                    self.assertEqual(result["after"], "8.54")
            finally:
                for handler in list(store.log.handlers):
                    handler.close()
                    store.log.removeHandler(handler)

    def test_direct_offer_skips_stale_winget_download(self):
        with TemporaryDirectory() as folder:
            store = Store(Path(folder))
            try:
                backend = Winget(store, executable="winget.exe")
                with patch.object(backend, "execute") as winget, patch.object(
                        hwinfo, "installed_version", side_effect=["8.48", "8.48", "8.60"]), patch.object(hwinfo, "apply_update", return_value=0) as install:
                    record = backend.install(dict(self.selected, latest="8.60", source=hwinfo.SOURCE))
                    self.assertEqual(install.call_args.args[0], "8.60")
                    self.assertEqual(record["status"], "성공")
                    winget.assert_not_called()
            finally:
                for handler in list(store.log.handlers):
                    handler.close()
                    store.log.removeHandler(handler)
