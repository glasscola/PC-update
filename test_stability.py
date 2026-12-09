"""Fixes from the code review: network failures are transfer errors, not address errors."""
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

import delivery
from core import CommandResult, Store, Winget
from test_core import PACKAGE, RECIPE_TEXT, table


class NetworkErrorTests(unittest.TestCase):
    def test_dns_failure_is_network_error(self):
        with patch.object(delivery, "build_opener") as opener:
            opener.return_value.open.side_effect = URLError("[Errno 11001] getaddrinfo failed")
            with self.assertRaises(delivery.NetworkError) as caught:
                delivery.open_release("https://cdn.example.com/a.exe")
        self.assertIn("cdn.example.com에 연결하지 못했습니다", str(caught.exception))

    def test_timeout_is_network_error(self):
        with patch.object(delivery, "build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError("timed out")
            with self.assertRaises(delivery.NetworkError):
                delivery.open_release("https://cdn.example.com/a.exe")

    def test_read_timeout_is_network_error(self):
        class Stalled:
            def read(self, size):
                raise TimeoutError("read timed out")
        with self.assertRaises(delivery.NetworkError):
            delivery.read_chunk(Stalled())


class NetworkHoldTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    def test_offline_holds_as_transfer_without_catalog_refresh(self):
        actions = []
        def runner(args, **kwargs):
            actions.append(args[1])
            if "list" in args:
                return CommandResult(args, 0, table([[PACKAGE["name"], PACKAGE["id"], PACKAGE["current"]]], installed=True))
            return CommandResult(args, 0, RECIPE_TEXT)
        def probe(url, **k):
            raise delivery.NetworkError("example.com에 연결하지 못했습니다.")
        record = Winget(self.store, runner, "winget.exe", probe_delivery=probe, registry=lambda: [],
                        free_space=lambda: 10**12, sleep=lambda s: None).install(PACKAGE)
        self.assertEqual(record["status"], "설치 보류")
        self.assertEqual(record["category"], "전송")
        self.assertNotIn("source", actions)
        self.assertNotIn("upgrade", actions)


if __name__ == "__main__":
    unittest.main()
