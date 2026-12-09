"""Regression checks. All install commands use fakes; no real updates run."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import zipfile
from delivery import IntegrityError

from core import (Store, Winget, BackendError, CommandResult, parse_table, display_width,
                  notification_delta, official_links, export_diagnostics, redact, NO_UPDATE,
                  atomic_json, demo_scan)


def table(rows, korean=True, installed=False):
    headers = (["이름", "장치 ID", "버전"] if installed else ["이름", "장치 ID", "버전", "사용 가능"]) if korean else (["Name", "Id", "Version"] if installed else ["Name", "Id", "Version", "Available"])
    widths = [54, 45, 25, 25]
    def line(values):
        return "".join(str(v) + " " * max(1, widths[i] - display_width(str(v))) for i, v in enumerate(values)).rstrip()
    return "\n".join([line(headers), "-" * 149] + [line(row) for row in rows] + [f"{len(rows)} 업그레이드를 사용할 수 있습니다."])


PACKAGE = {"name": "반디집", "id": "Bandisoft.Bandizip", "current": "7.44", "latest": "7.47", "source": "winget"}
RECIPE_TEXT = "Installer URL: https://example.com/setup.exe\nInstaller SHA256: " + "a" * 64


def install_response(args, code):
    if "show" in args:
        return CommandResult(args, 0, RECIPE_TEXT)
    if "list" in args:
        return CommandResult(args, 0, table([[PACKAGE["name"], PACKAGE["id"], PACKAGE["current"]]], installed=True))
    return CommandResult(args, code, "test installer")


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    def backend(self, *args, **kwargs):
        kwargs.setdefault("verify_delivery", lambda *a, **k: 1)
        kwargs.setdefault("registry", lambda: [])
        kwargs.setdefault("probe_delivery", lambda *a, **k: 1000)
        kwargs.setdefault("sleep", lambda seconds: None)
        kwargs.setdefault("free_space", lambda: 10**12)
        return Winget(self.store, *args, **kwargs)

    def test_korean_columns_and_single_space_name(self):
        rows = parse_table(table([["반디집 버전 7.44", "Bandisoft.Bandizip", "7.44", "7.47"],
                                 ["Windows 터미널", "Microsoft.WindowsTerminal", "1.24.0", "1.25.0"]]))
        self.assertEqual(rows[0]["id"], "Bandisoft.Bandizip")
        self.assertEqual(rows[1]["current"], "1.24.0")

    def test_english_and_unknown_version(self):
        rows = parse_table(table([["A software", "Vendor.App", "Unknown", "2.0"]], korean=False))
        self.assertEqual(rows[0]["current"], "Unknown")

    def test_ansi_progress_is_ignored(self):
        rows = parse_table("\x1b[32m-\x1b[0m\r|\r" + table([["A", "Vendor.App", "1", "2"]]))
        self.assertEqual(len(rows), 1)

    def test_unrecognized_output_is_failure(self):
        with self.assertRaises(BackendError):
            parse_table("Network connection failed")

    def test_truncated_id_is_failure(self):
        with self.assertRaises(BackendError):
            parse_table(table([["A", "Vendor.Ap…", "1", "2"]]))

    def test_missing_target_is_failure(self):
        with self.assertRaises(BackendError):
            parse_table(table([["A", "Vendor.App", "1", ""]]))

    def test_installed_table(self):
        rows = parse_table(table([["반디집", "Bandisoft.Bandizip", "7.47"]], installed=True), require_available=False)
        self.assertEqual(rows[0]["current"], "7.47")

    def test_real_single_space_korean_columns(self):
        output = '이름     장치 ID            버전 사용 가능\n------------------------------------------\nBandizip Bandisoft.Bandizip 7.44 7.47\n'
        rows = parse_table(output)
        self.assertEqual(rows[0]["current"], "7.44")
        self.assertEqual(rows[0]["latest"], "7.47")
        self.assertEqual(parse_table(output, require_available=False)[0]["current"], "7.44")

    def test_single_space_english_columns(self):
        output = 'Name Id Version Available\n---------------------------\nApp  A.B 1.0     2.0\n'
        self.assertEqual(parse_table(output)[0]["current"], "1.0")

    def test_scan_failure_never_returns_empty_success(self):
        backend = self.backend(lambda *a, **k: CommandResult([], 5, "denied"), "winget.exe")
        with self.assertRaises(BackendError):
            backend.scan()

    def test_no_update_hresult(self):
        backend = self.backend(lambda *a, **k: CommandResult([], NO_UPDATE, "없음"), "winget.exe")
        self.assertEqual(backend.scan(), [])

    def test_notification_dedup_and_new_version(self):
        settings = self.store.settings()
        fresh, tokens = notification_delta([PACKAGE], settings)
        self.assertEqual(len(fresh), 1)
        settings["notified"] = tokens
        self.assertEqual(notification_delta([PACKAGE], settings)[0], [])
        self.assertEqual(len(notification_delta([{**PACKAGE, "latest": "8.0"}], settings)[0]), 1)

    def test_ignored_is_case_insensitive(self):
        settings = self.store.settings()
        settings["ignored"] = ["bandisoft.bandizip"]
        self.assertEqual(notification_delta([PACKAGE], settings), ([], []))

    def test_install_exact_only_selected_package(self):
        commands = []
        def runner(args, **kwargs):
            commands.append(args)
            version = PACKAGE["latest"] if any("upgrade" in a for a in commands) else PACKAGE["current"]
            output = table([["반디집", "Bandisoft.Bandizip", version]], installed=True) if "list" in args else RECIPE_TEXT
            return CommandResult(args, 0, output)
        record = self.backend(runner, "winget.exe").install(PACKAGE)
        self.assertEqual(record["status"], "성공")
        command = next(args for args in commands if "upgrade" in args)
        for flag in ("--exact", "--version", "--log"):
            self.assertIn(flag, command)
        for forbidden in ("--all", "--force", "--ignore-security-hash", "--allow-reboot", "--include-unknown"):
            self.assertNotIn(forbidden, command)
        self.assertEqual(command[command.index("--id") + 1], PACKAGE["id"])
        self.assertEqual(command[command.index("--version") + 1], PACKAGE["latest"])

    def test_duplicate_installs_are_kept_as_separate_rows(self):
        issues = []
        rows = parse_table(table([["A", "Vendor.App", "1", "3"], ["A", "Vendor.App", "2", "3"],
                                  ["B", "Vendor.Other", "1", "2"]]), issues=issues)
        self.assertEqual([p["id"] for p in rows], ["Vendor.App", "Vendor.App", "Vendor.Other"])
        self.assertEqual(issues, [])
        self.assertEqual(len({p["key"] for p in rows}), 3)
        self.assertEqual(rows[2]["key"], "Vendor.Other")
        self.assertEqual(rows[0]["shared_id"], 2)

    def test_missing_recipe_never_starts_upgrade(self):
        actions = []
        def runner(args, **kwargs):
            actions.append(args[1])
            if args[1] == "list":
                return install_response(args, 0)
            return CommandResult(args, 0, "no installer")
        result = self.backend(runner, "winget.exe").install(PACKAGE)
        self.assertEqual(actions, ["list", "show", "source", "show"])
        self.assertEqual(result["status"], "설치 보류")

    def test_verify_only_reads_file_and_never_upgrades(self):
        calls = []
        def runner(args, **kwargs):
            calls.append(args[1])
            return install_response(args, 0)
        def verify(url, digest):
            self.assertEqual(url, "https://example.com/setup.exe")
            self.assertEqual(digest, "a" * 64)
            return 123
        result = self.backend(runner, "winget.exe", verify_delivery=verify).install(PACKAGE, verify_only=True)
        self.assertEqual(calls, ["list", "show"])
        self.assertEqual(result["status"], "파일 검증 완료")

    def test_file_integrity_failure_holds_before_launch(self):
        calls = []
        def runner(args, **kwargs):
            calls.append(args[1])
            return install_response(args, 0)
        def verify(*args):
            raise IntegrityError("bad hash")
        result = self.backend(runner, "winget.exe", verify_delivery=verify).install(PACKAGE, verify_only=True)
        self.assertEqual(calls, ["list", "show"])
        self.assertEqual(result["category"], "무결성")
        self.assertEqual(self.store.read("blocked-files")["bandisoft.bandizip@7.47"]["sha256"], "a" * 64)

    def test_conflict_detected_after_file_verification(self):
        calls = []
        def runner(args, **kwargs):
            calls.append(args[1])
            return install_response(args, 0)
        result = self.backend(runner, "winget.exe", readiness=lambda: "MSI busy").install(PACKAGE)
        self.assertEqual(calls, ["list", "show", "list"])
        self.assertEqual(result["status"], "다른 설치 대기")

    def test_copied_stale_offer_does_not_upgrade_changed_install(self):
        def runner(args, **kwargs):
            self.assertEqual(args[1], "list")
            return CommandResult(args, 0, table([[PACKAGE["name"], PACKAGE["id"], "7.46"]], installed=True))
        result = self.backend(runner, "winget.exe").install(PACKAGE)
        self.assertEqual(result["category"], "설치 상태")

    def test_endpoint_recovery_requires_changed_recipe(self):
        for changed in (False, True):
            actions = []
            def runner(args, **kwargs):
                actions.append(args[1])
                if args[1] == "show":
                    recipe = RECIPE_TEXT.replace("setup.exe", "new.exe") if changed and "source" in actions else RECIPE_TEXT
                    return CommandResult(args, 0, recipe)
                if args[1] == "upgrade":
                    return CommandResult(args, 0 if actions.count("upgrade") == 2 else 0x80190193, "installer response")
                return install_response(args, 0)
            result = self.backend(runner, "winget.exe").install(PACKAGE)
            self.assertEqual(actions.count("upgrade"), 2 if changed else 1)
            self.assertTrue(all(a["result"] for a in result["attempts"]))

    def test_incompatible_installer_is_held_without_download(self):
        actions = []
        def runner(args, **kwargs):
            actions.append(args[1])
            if args[1] == "show":
                return CommandResult(args, 0x8A150010, "No applicable installer")
            return install_response(args, 0)
        result = self.backend(runner, "winget.exe").install(PACKAGE)
        self.assertEqual(actions, ["list", "show"])
        self.assertEqual(result["category"], "호환성")

    def test_success_without_verified_version_is_not_success(self):
        def runner(args, **kwargs):
            return CommandResult(args, 0, RECIPE_TEXT if "show" in args else table([["반디집", "Bandisoft.Bandizip", "7.44"]], installed=True))
        record = self.backend(runner, "winget.exe").install(PACKAGE)
        self.assertEqual(record["status"], "설치 후 확인 필요")

    def test_hash_failure_records_history(self):
        record = self.backend(lambda args, **k: install_response(args, 0x8A150011), "winget.exe").install(PACKAGE)
        # WinGet refused the file before running the installer: held, and the file is blocked.
        self.assertEqual(record["status"], "설치 보류")
        self.assertIn("bandisoft.bandizip@7.47", self.store.read("blocked-files"))
        self.assertIn("해시", record["message"])
        self.assertEqual(self.store.read("history")[0]["code"], "0x8A150011")
        self.assertEqual(self.store.read("active-install"), {})

    def test_reboot_results(self):
        for code in (3010, 0x8A150109):
            record = self.backend(lambda args, **k: install_response(args, code), "winget.exe").install(PACKAGE)
            self.assertEqual(record["status"], "재부팅 필요")

    def test_invalid_package_never_executes(self):
        def runner(*a, **k):
            self.fail("Invalid package must not run")
        backend = self.backend(runner, "winget.exe")
        for bad in ("x;calc", "--all", "A B", "A\nB"):
            with self.assertRaises(BackendError):
                backend.install({**PACKAGE, "id": bad})
        with self.assertRaises(BackendError):
            backend.install({**PACKAGE, "source": "untrusted"})

    def test_corrupt_config_uses_defaults(self):
        (self.store.root / "settings.json").write_text("{broken", encoding="utf-8")
        self.assertTrue(self.store.settings()["notifications"])

    def test_settings_value_validation(self):
        self.store.write("settings", {"interval_minutes": "bad", "notified": None, "background": "false"})
        self.assertEqual(self.store.settings()["interval_minutes"], 360)
        self.assertEqual(self.store.settings()["notified"], [])
        self.assertTrue(self.store.settings()["background"])

    def test_concurrent_history_and_settings(self):
        def append(index):
            self.store.history({"id": str(index)})
        workers = [threading.Thread(target=append, args=(i,)) for i in range(20)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(len(self.store.read("history")), 20)
        self.assertEqual(len({x["id"] for x in self.store.read("history")}), 20)

    def test_intel_never_offers_amd_chipset(self):
        inv = {"cpu": [{"Manufacturer": "GenuineIntel"}], "gpus": [], "board": []}
        self.assertFalse(any("AMD" in x["device"] for x in official_links(inv)))
        self.assertTrue(any("Intel" in x["device"] for x in official_links(inv)))

    def test_driver_links_do_not_claim_latest(self):
        links = official_links(demo_scan()["inventory"])
        self.assertTrue(links)
        self.assertTrue(all(x["url"].startswith("https://") for x in links))
        self.assertTrue(all("latest" not in x for x in links))

    def test_export_omits_inventory_and_masks_paths(self):
        self.store.write("scan", {"inventory": {"programs": [{"Name": "PRIVATE_APP"}], "drivers": [{"DeviceID": "PRIVATE_ID"}]}})
        self.store.history({"message": str(Path.home()) + "\\private.txt email@example.com"})
        destination = self.store.root / "report.zip"
        export_diagnostics(self.store, destination)
        with zipfile.ZipFile(destination) as report:
            merged = "\n".join(report.read(name).decode() for name in report.namelist())
        self.assertNotIn("PRIVATE_APP", merged)
        self.assertNotIn("PRIVATE_ID", merged)
        self.assertNotIn("email@example.com", merged)
        self.assertNotIn(str(Path.home()), merged)

    def test_json_escaped_path_redaction(self):
        raw = json.dumps({"path": str(Path.home() / "AppData" / "file.txt")})
        self.assertNotIn(str(Path.home()).replace("\\", "\\\\"), redact(raw))


if __name__ == "__main__":
    unittest.main(verbosity=2)
