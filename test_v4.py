"""v4: HTTP recovery, light delivery check, language-free recipe, blocked files, notifications.

No network access: openers and responses are fakes.
"""
from datetime import datetime, timedelta, timezone
from email.message import Message
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import delivery
import update_policy as policy
from core import CommandResult, Store, Winget, notification_delta, active_snoozes, notify_token
from delivery import IntegrityError
from test_core import PACKAGE, RECIPE_TEXT, install_response, table


def http_error(status, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://cdn.example.com/a.exe", status, "error", headers, None)


class FakeResponse:
    def __init__(self, status=200, body=b"MZ" + b"\0" * 600, headers=None):
        self.status, self.body = status, body
        self.headers = Message()
        for key, value in (headers or {"Content-Type": "application/octet-stream"}).items():
            self.headers[key] = value

    def read(self, size=-1):
        chunk, self.body = (self.body, b"") if size < 0 else (self.body[:size], self.body[size:])
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HttpRecoveryTests(unittest.TestCase):
    def test_retry_after_forms(self):
        self.assertEqual(delivery.retry_after_seconds("7"), 7)
        self.assertIsNone(delivery.retry_after_seconds("soon"))
        self.assertIsNone(delivery.retry_after_seconds(""))
        future = (datetime.now(timezone.utc) + timedelta(seconds=90)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertTrue(80 <= delivery.retry_after_seconds(future) <= 90)

    def test_http_errors_are_classified(self):
        for status, kind in ((429, delivery.TransientError), (503, delivery.TransientError),
                             (404, delivery.HTTPStatusError), (403, delivery.HTTPStatusError)):
            with patch.object(delivery, "build_opener") as opener:
                opener.return_value.open.side_effect = http_error(status, "7")
                with self.assertRaises(kind) as caught:
                    delivery.open_release("https://cdn.example.com/a.exe")
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(caught.exception.host, "cdn.example.com")
            self.assertEqual(type(caught.exception) is delivery.TransientError, status in (429, 503))

    def test_429_waits_for_server_and_then_succeeds(self):
        sleeps, calls = [], []
        def action():
            calls.append(1)
            if len(calls) == 1:
                raise delivery.TransientError(429, "cdn.example.com", 7)
            return 42
        self.assertEqual(delivery.with_retry(action, sleep=sleeps.append), 42)
        self.assertEqual(sleeps, [7])

    def test_503_gives_up_after_limited_backoff(self):
        sleeps = []
        def action():
            raise delivery.TransientError(503, "cdn.example.com")
        with self.assertRaises(delivery.TransientError) as caught:
            delivery.with_retry(action, sleep=sleeps.append)
        self.assertEqual(sleeps, [5, 15])
        self.assertEqual(caught.exception.waits, [5, 15])

    def test_long_retry_after_is_not_waited(self):
        sleeps = []
        def action():
            raise delivery.TransientError(429, "cdn.example.com", 3600)
        with self.assertRaises(delivery.TransientError) as caught:
            delivery.with_retry(action, sleep=sleeps.append)
        self.assertEqual(sleeps, [])
        self.assertIn("3600초", str(caught.exception))

    def test_404_is_not_retried(self):
        sleeps = []
        def action():
            raise delivery.HTTPStatusError(404, "cdn.example.com")
        with self.assertRaises(delivery.HTTPStatusError):
            delivery.with_retry(action, sleep=sleeps.append)
        self.assertEqual(sleeps, [])


class ProbeTests(unittest.TestCase):
    def probe(self, response):
        with patch.object(delivery, "open_release", return_value=response) as opened:
            result = delivery.probe_file("https://cdn.example.com/a.exe")
        self.assertEqual(opened.call_args.args[2], {"Range": "bytes=0-511"})
        return result

    def test_partial_response_gives_total_size(self):
        response = FakeResponse(206, headers={"Content-Type": "application/x-msdownload", "Content-Range": "bytes 0-511/7028608"})
        self.assertEqual(self.probe(response), 7028608)

    def test_full_response_reads_only_the_start(self):
        response = FakeResponse(200, b"MZ" + b"\0" * 5000, {"Content-Type": "application/octet-stream", "Content-Length": "5002"})
        self.assertEqual(self.probe(response), 5002)
        self.assertEqual(len(response.body), 5002 - 512)

    def test_web_page_and_empty_are_rejected(self):
        with self.assertRaises(delivery.DeliveryError):
            self.probe(FakeResponse(200, b"<!DOCTYPE html><html>", {"Content-Type": "text/html"}))
        with self.assertRaises(delivery.DeliveryError):
            self.probe(FakeResponse(200, b"", {"Content-Type": "application/octet-stream"}))


class RecipeLanguageTests(unittest.TestCase):
    HASH = "b" * 64

    def test_unknown_language_labels_by_layout(self):
        text = ("Gefunden Beispiel [Vendor.App]\nVersion: 2.0\nVersionshinweise-URL: https://example.com/notes\n"
                "Installer:\n  Installertyp: inno\n  Installer-URL: https://example.com/setup.exe\n"
                f"  Installer-SHA256: {self.HASH}\n  Veröffentlichungsdatum: 2026-12-01\n")
        recipe = policy.parse_recipe(text)
        self.assertEqual(recipe, policy.Recipe("https://example.com/setup.exe", self.HASH, "inno"))

    def test_layout_with_two_installers_is_refused(self):
        text = (f"A: https://example.com/a.exe\nB: {self.HASH}\n"
                f"C: https://example.com/b.exe\nD: {'c' * 64}\n")
        self.assertIsNone(policy.parse_recipe(text))

    def test_known_labels_still_win(self):
        self.assertEqual(policy.parse_recipe(RECIPE_TEXT).url, "https://example.com/setup.exe")


class BackendV4Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    def backend(self, runner, **kwargs):
        kwargs.setdefault("verify_delivery", lambda *a, **k: 1)
        kwargs.setdefault("probe_delivery", lambda *a, **k: 1000)
        kwargs.setdefault("registry", lambda: [])
        kwargs.setdefault("free_space", lambda: 10**12)
        kwargs.setdefault("sleep", lambda s: None)
        return Winget(self.store, runner, "winget.exe", **kwargs)

    @staticmethod
    def upgrading_runner(commands):
        def runner(args, **kwargs):
            commands.append(args[1])
            version = PACKAGE["latest"] if "upgrade" in commands else PACKAGE["current"]
            if "list" in args:
                return CommandResult(args, 0, table([[PACKAGE["name"], PACKAGE["id"], version]], installed=True))
            return CommandResult(args, 0, RECIPE_TEXT if "show" in args else "ok")
        return runner

    def test_install_probes_instead_of_downloading(self):
        commands, probes = [], []
        def verify(*a, **k):
            raise AssertionError("install must not download the whole file")
        record = self.backend(self.upgrading_runner(commands), verify_delivery=verify,
                              probe_delivery=lambda url, **k: probes.append(url) or 5_000_000).install(PACKAGE)
        self.assertEqual(record["status"], "성공")
        self.assertEqual(probes, ["https://example.com/setup.exe"])
        self.assertEqual(record["download_size"], 5_000_000)
        self.assertIn("WinGet이 설치 전에 확인", record["attempts"][1]["result"])

    def test_429_then_success_installs(self):
        commands, sleeps, calls = [], [], []
        def probe(url, **k):
            calls.append(url)
            if len(calls) == 1:
                raise delivery.TransientError(429, "example.com", 3)
            return 1000
        record = self.backend(self.upgrading_runner(commands), probe_delivery=probe, sleep=sleeps.append).install(PACKAGE)
        self.assertEqual(record["status"], "성공")
        self.assertEqual(sleeps, [3])

    def test_persistent_503_is_held_with_reason_and_no_upgrade(self):
        commands, sleeps = [], []
        def probe(url, **k):
            raise delivery.TransientError(503, "example.com")
        record = self.backend(self.upgrading_runner(commands), probe_delivery=probe, sleep=sleeps.append).install(PACKAGE)
        self.assertEqual(record["status"], "설치 보류")
        self.assertEqual(record["category"], "전송")
        self.assertIn("HTTP 503", record["message"])
        self.assertIn("2회 다시 시도", record["message"])
        self.assertNotIn("upgrade", commands)
        self.assertNotIn("source", commands, "a transient error must not trigger a catalog refresh")

    def test_404_refreshes_catalog_for_new_address(self):
        commands, probes = [], []
        def runner(args, **kwargs):
            commands.append(args[1])
            if args[1] == "show" and "source" in commands:
                return CommandResult(args, 0, RECIPE_TEXT.replace("setup.exe", "moved.exe"))
            return self.upgrading_runner([])(args) if args[1] != "upgrade" else (commands.append("upgrade") or CommandResult(args, 0, "ok"))
        def probe(url, **k):
            probes.append(url)
            if url.endswith("setup.exe"):
                raise delivery.HTTPStatusError(404, "example.com")
            return 1000
        record = self.backend(runner, probe_delivery=probe).install(PACKAGE)
        self.assertEqual(probes, ["https://example.com/setup.exe", "https://example.com/moved.exe"])
        self.assertIn("upgrade", commands)
        self.assertTrue(any(a["stage"] == "카탈로그 갱신" for a in record["attempts"]))

    def test_low_disk_space_holds(self):
        commands = []
        record = self.backend(self.upgrading_runner(commands), probe_delivery=lambda *a, **k: 3 * 1024**3,
                              free_space=lambda: 1024**3).install(PACKAGE)
        self.assertEqual(record["category"], "공간 부족")
        self.assertNotIn("upgrade", commands)

    def test_calendartask_hash_mismatch_is_blocked_until_catalog_changes(self):
        package = {"name": "CalendarTask", "id": "Vendor.CalendarTask", "current": "1.0", "latest": "1.1", "source": "winget"}
        downloads = []
        def runner(args, **kwargs):
            if "list" in args:
                return CommandResult(args, 0, table([["CalendarTask", package["id"], "1.0"]], installed=True))
            return CommandResult(args, 0, RECIPE_TEXT)
        def verify(url, digest, **k):
            downloads.append(url)
            raise IntegrityError("설치 파일 SHA-256이 카탈로그와 일치하지 않습니다.")
        backend = self.backend(runner, verify_delivery=verify)
        first = backend.install(package, verify_only=True)
        second = backend.install(package, verify_only=True)
        self.assertEqual(first["category"], "무결성")
        self.assertEqual(second["category"], "무결성")
        self.assertEqual(len(downloads), 1, "the blocked file must not be downloaded again")
        self.assertIn("차단", second["message"])

        def changed(args, **kwargs):
            return runner(args) if "show" not in args else CommandResult(args, 0, RECIPE_TEXT.replace("a" * 64, "d" * 64))
        third = self.backend(changed, verify_delivery=lambda *a, **k: 7028608).install(package, verify_only=True)
        self.assertEqual(third["status"], "파일 검증 완료")
        self.assertTrue(any(a["stage"] == "차단 파일 재평가" for a in third["attempts"]))
        self.assertEqual(self.store.read("blocked-files"), {})

    def test_reappeared_offer_is_flagged_with_reason(self):
        self.store.history({**PACKAGE, "status": "성공", "time": "2026-12-01T10:00:00+09:00"})
        rows = [{**PACKAGE, "key": PACKAGE["id"]}, {"name": "B", "id": "Vendor.B", "current": "1", "latest": "2", "source": "winget"}]
        registry = [{"name": PACKAGE["name"], "version": "7.47", "arch": "x64", "scope": "machine", "product_code": "x", "location": ""}]
        marked = self.backend(lambda *a, **k: None, registry=lambda: registry).mark_reappeared(rows)
        self.assertEqual(marked[0]["reappeared"], "2026-12-01T10:00:00+09:00")
        self.assertIn("Windows 설치 목록에는 7.47", marked[0]["reappear_reason"])
        self.assertNotIn("reappeared", marked[1])


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    def test_offer_that_drops_out_and_returns_is_not_announced_again(self):
        settings = self.store.settings()
        fresh, settings["notified"] = notification_delta([PACKAGE], settings)
        self.assertEqual(len(fresh), 1)
        _, settings["notified"] = notification_delta([], settings)
        self.assertEqual(notification_delta([PACKAGE], settings)[0], [])

    def test_skip_this_version_only(self):
        settings = self.store.settings()
        settings["skipped"] = {"bandisoft.bandizip": "7.47"}
        self.assertEqual(notification_delta([PACKAGE], settings)[0], [])
        self.assertEqual(len(notification_delta([{**PACKAGE, "latest": "7.50"}], settings)[0]), 1)

    def test_snooze_announces_once_when_due(self):
        settings = self.store.settings()
        token = notify_token(PACKAGE)
        settings["notified"] = [token]
        settings["snoozed"] = {token: "2026-12-09T15:00:00"}
        self.assertEqual(notification_delta([PACKAGE], settings, at=datetime(2026, 12, 9, 14, 0))[0], [])
        due = datetime(2026, 12, 9, 15, 1)
        self.assertEqual(len(notification_delta([PACKAGE], settings, at=due)[0]), 1)
        settings["snoozed"] = active_snoozes(settings, at=due)
        self.assertEqual(notification_delta([PACKAGE], settings, at=due)[0], [])

    def test_reappeared_offer_is_not_announced(self):
        settings = self.store.settings()
        self.assertEqual(notification_delta([{**PACKAGE, "reappeared": "2026-12-01"}], settings)[0], [])

    def test_bad_saved_values_are_dropped(self):
        self.store.write("settings", {"skipped": ["x"], "snoozed": {"a@1": 5, "b@2": "2026-12-09T10:00:00"}})
        settings = self.store.settings()
        self.assertEqual(settings["skipped"], {})
        self.assertEqual(settings["snoozed"], {"b@2": "2026-12-09T10:00:00"})


if __name__ == "__main__":
    unittest.main()
