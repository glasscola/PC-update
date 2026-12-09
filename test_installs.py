"""Several installations under one WinGet ID. All commands are fakes; nothing is installed."""
import tempfile
import unittest

import installs
from core import CommandResult, Store, Winget, notification_delta, parse_table, same_version
from test_core import RECIPE_TEXT, table


POT32 = "다음 팟플레이어"
POT64 = "다음 팟플레이어 (64-bit)"
POT_ID = "Daum.PotPlayer"


def entry(name, version, arch="x64", scope="machine", code=None):
    return {"name": name, "version": version, "arch": arch, "scope": scope,
            "product_code": code or f"{name}-{arch}", "location": ""}


def scan_row(rows, name):
    return next(p for p in parse_table(table(rows)) if p["name"] == name)


class FakeWinget:
    """Answers list/show/upgrade from an installed-state table that upgrade changes."""

    def __init__(self, installed, after):
        self.installed, self.after, self.commands = installed, after, []

    def __call__(self, args, **kwargs):
        self.commands.append(args)
        if "list" in args:
            return CommandResult(args, 0, table(self.installed, installed=True))
        if "show" in args:
            return CommandResult(args, 0, RECIPE_TEXT)
        if "upgrade" in args:
            self.installed = self.after
            return CommandResult(args, 0, "installed")
        return CommandResult(args, 0, "")

    def upgrade(self):
        return next((c for c in self.commands if "upgrade" in c), None)


class MultipleInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    def backend(self, runner, registry):
        return Winget(self.store, runner, "winget.exe", verify_delivery=lambda *a, **k: 1, registry=lambda: registry,
                      probe_delivery=lambda *a, **k: 1000, free_space=lambda: 10**12)

    def potplayer(self, after):
        package = scan_row([[POT32, POT_ID, "250909", "251022"], [POT64, POT_ID, "250909", "251022"]], POT64)
        fake = FakeWinget([[POT32, POT_ID, "250909"], [POT64, POT_ID, "250909"]], after)
        registry = [entry(POT32, "250909", "x86"), entry(POT64, "250909", "x64")]
        return package, fake, self.backend(fake, registry)

    def test_potplayer_64bit_is_targeted_by_architecture(self):
        package, fake, backend = self.potplayer([[POT32, POT_ID, "250909"], [POT64, POT_ID, "251022"]])
        record = backend.install(package)
        self.assertEqual(record["status"], "성공", record.get("message"))
        command = fake.upgrade()
        self.assertEqual(command[command.index("--architecture") + 1], "x64")
        self.assertEqual(record["installation"], "250909 · x64 · PC 전체")
        self.assertEqual(record["product_code"], POT64 + "-x64")

    def test_change_to_unselected_installation_is_reported(self):
        package, fake, backend = self.potplayer([[POT32, POT_ID, "251022"], [POT64, POT_ID, "251022"]])
        record = backend.install(package)
        self.assertEqual(record["status"], "설치 후 확인 필요")
        self.assertIn(POT32 + " 250909", record["message"])

    def test_cuda_side_by_side_same_arch_is_held_without_upgrading(self):
        name = "NVIDIA CUDA Toolkit"
        installed = [[name, "Nvidia.CUDA", v] for v in ("13.1", "13.3", "13.4")]
        package = scan_row([[name, "Nvidia.CUDA", "13.1", "13.5"], [name, "Nvidia.CUDA", "13.3", "13.5"]], name)
        fake = FakeWinget(installed, installed)
        record = self.backend(fake, [entry(name, v, code=v) for v in ("13.1", "13.3", "13.4")]).install(package)
        self.assertEqual(record["status"], "설치 보류")
        self.assertEqual(record["category"], "설치본 구분")
        self.assertIn("같은 아키텍처와 설치 범위", record["message"])
        self.assertIsNone(fake.upgrade())

    def test_unmatched_registry_holds(self):
        package, fake, _ = self.potplayer([])
        record = self.backend(fake, []).install(package)
        self.assertEqual(record["status"], "설치 보류")
        self.assertIn("Windows 설치 목록", record["message"])
        self.assertIsNone(fake.upgrade())

    def test_identical_rows_cannot_be_told_apart(self):
        rows = [["App", "Vendor.App", "1"], ["App", "Vendor.App", "1"]]
        fake = FakeWinget(rows, rows)
        package = {"name": "App", "id": "Vendor.App", "current": "1", "latest": "2", "source": "winget"}
        record = self.backend(fake, [entry("App", "1", "x86"), entry("App", "1", "x64")]).install(package)
        self.assertEqual(record["status"], "설치 보류")
        self.assertIsNone(fake.upgrade())

    def test_single_installation_needs_no_narrowing(self):
        rows = [["App", "Vendor.App", "1"]]
        fake = FakeWinget(rows, [["App", "Vendor.App", "2"]])
        def registry():
            raise OSError("registry unavailable")
        package = {"name": "App", "id": "Vendor.App", "current": "1", "latest": "2", "source": "winget"}
        record = Winget(self.store, fake, "winget.exe", verify_delivery=lambda *a, **k: 1, registry=registry,
                        probe_delivery=lambda *a, **k: 1000, free_space=lambda: 10**12).install(package)
        self.assertEqual(record["status"], "성공")
        self.assertNotIn("--architecture", fake.upgrade())
        self.assertNotIn("--scope", fake.upgrade())

    def location_install(self, after_location):
        fake = FakeWinget([["App", "Vendor.App", "1"]], [["App", "Vendor.App", "2"]])
        state = {"registry": [dict(entry("App", "1", code="{APP}"), location="C:\\Tools\\App\\")]}
        def registry():
            return state["registry"]
        def runner(args, **kwargs):
            result = fake(args, **kwargs)
            if "upgrade" in args:
                state["registry"] = [dict(entry("App", "2", code="{APP}"), location=after_location)]
            return result
        package = {"name": "App", "id": "Vendor.App", "current": "1", "latest": "2", "source": "winget"}
        return Winget(self.store, runner, "winget.exe", verify_delivery=lambda *a, **k: 1, registry=registry,
                      probe_delivery=lambda *a, **k: 1000, free_space=lambda: 10**12).install(package)

    def test_unchanged_location_is_quiet(self):
        record = self.location_install("c:\\tools\\app")
        self.assertEqual(record["status"], "성공")
        self.assertNotIn("설치 위치", record["message"])
        self.assertEqual(record["location_before"], "C:\\Tools\\App\\")

    def test_moved_location_is_reported(self):
        record = self.location_install("C:\\Program Files\\App")
        self.assertEqual(record["status"], "성공")
        self.assertIn("설치 위치가 바뀌었습니다", record["message"])
        self.assertEqual(record["location_after"], "C:\\Program Files\\App")

    def test_keys_are_stable_across_scans_and_notify_separately(self):
        rows = [[POT32, POT_ID, "250909", "251022"], [POT64, POT_ID, "250909", "251022"]]
        first, second = parse_table(table(rows)), parse_table(table(list(reversed(rows))))
        self.assertEqual({p["key"] for p in first}, {p["key"] for p in second})
        settings = self.store.settings()
        fresh, tokens = notification_delta(first, settings)
        self.assertEqual(len(fresh), 2)
        self.assertEqual(len(set(tokens)), 2)


class InstallMatchingTests(unittest.TestCase):
    def test_truncated_winget_name_matches_registry(self):
        self.assertTrue(installs.same_name("Microsoft Visual C++ 2015-2022 Redistrib…",
                                           "Microsoft Visual C++ 2015-2022 Redistributable (x64)"))
        self.assertFalse(installs.same_name(POT32, POT64))

    def test_match_uses_version(self):
        entries = [entry("App", "1.0"), entry("App", "2.0")]
        self.assertEqual(len(installs.match({"name": "App", "current": "2.0"}, entries, same_version)), 1)

    def test_narrowing_flags(self):
        self.assertEqual(installs.narrowing_flags(entry("A", "1", "x64"), [entry("A", "1", "x86")]), ["--architecture", "x64"])
        self.assertEqual(installs.narrowing_flags(entry("A", "1", "", "user"), [entry("A", "1", "x64", "machine")]), ["--scope", "user"])
        self.assertIsNone(installs.narrowing_flags(entry("A", "1"), [entry("A", "2")]))

    def test_registry_reader_returns_entries_on_windows(self):
        entries = installs.registry_entries()
        self.assertIsInstance(entries, list)
        for item in entries[:5]:
            self.assertTrue(item["name"])
            self.assertIn(item["scope"], ("machine", "user"))


if __name__ == "__main__":
    unittest.main()
