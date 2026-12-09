"""v5: upgrade table in any display language, wait progress."""
import tempfile
import unittest

import delivery
from core import CommandResult, Store, Winget, display_width, infer_columns, parse_table
from test_core import PACKAGE, RECIPE_TEXT, table


def build(headers, rows, widths, footer="2 upgrades available."):
    def line(values):
        return "".join(str(v) + " " * max(1, widths[i] - display_width(str(v))) for i, v in enumerate(values)).rstrip()
    return "\n".join([line(headers), "-" * sum(widths)] + [line(r) for r in rows] + [footer])


ROWS = [["Microsoft Visual Studio Code", "Microsoft.VisualStudioCode", "1.100.0", "1.101.2", "winget"],
        ["7-Zip 26.00 (x64)", "7zip.7zip", "26.00", "26.06", "winget"]]


class LanguageTableTests(unittest.TestCase):
    def check(self, headers, widths):
        rows = parse_table(build(headers, ROWS, widths))
        self.assertEqual([r["id"] for r in rows], ["Microsoft.VisualStudioCode", "7zip.7zip"])
        self.assertEqual(rows[0]["name"], "Microsoft Visual Studio Code")
        self.assertEqual(rows[1]["current"], "26.00")
        self.assertEqual(rows[1]["latest"], "26.06")

    def test_japanese_headers(self):
        self.check(["名前", "ID", "バージョン", "利用可能", "ソース"], [30, 28, 12, 12, 8])

    def test_german_multiword_header(self):
        # 'Verfügbare Version' is one column although it contains a space.
        self.check(["Name", "ID", "Version", "Verfügbare Version", "Quelle"], [30, 28, 9, 20, 8])

    def test_single_space_padding(self):
        widths = [max(display_width(str(r[i])) for r in ROWS + [["名前", "ID", "バージョン", "利用可能", "ソース"]]) + 1
                  for i in range(5)]
        self.check(["名前", "ID", "バージョン", "利用可能", "ソース"], widths)

    def test_inference_needs_rows(self):
        self.assertEqual(infer_columns("名前 ID バージョン 利用可能", []), [])

    def test_korean_and_english_unchanged(self):
        self.assertEqual(parse_table(table([["반디집", "Bandisoft.Bandizip", "7.44", "7.47"]]))[0]["latest"], "7.47")
        self.assertEqual(parse_table(table([["A", "Vendor.App", "1.0", "2.0"]], korean=False))[0]["id"], "Vendor.App")


class WaitProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    def test_wait_is_reported_and_recorded(self):
        calls, messages = [], []
        def probe(url, **k):
            calls.append(url)
            if len(calls) == 1:
                raise delivery.TransientError(429, "cdn.example.com", 7)
            return 1000
        def runner(args, **kwargs):
            if "list" in args:
                version = PACKAGE["latest"] if any("upgrade" in c for c in commands) else PACKAGE["current"]
                return CommandResult(args, 0, table([[PACKAGE["name"], PACKAGE["id"], version]], installed=True))
            commands.append(args)
            return CommandResult(args, 0, RECIPE_TEXT if "show" in args else "ok")
        commands = []
        backend = Winget(self.store, runner, "winget.exe", probe_delivery=probe, registry=lambda: [],
                         free_space=lambda: 10**12, sleep=lambda s: None)
        backend.progress = messages.append
        record = backend.install(PACKAGE)
        self.assertEqual(record["status"], "성공")
        self.assertEqual(len(messages), 1)
        self.assertIn("HTTP 429 · 7초", messages[0])
        self.assertTrue(any(a["stage"] == "서버 대기" for a in record["attempts"]))


if __name__ == "__main__":
    unittest.main()
