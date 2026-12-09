"""v6: product kind, update provider, release notes, driver change tracking, quiet-time check."""
import tempfile
import unittest

import insight
import native
from core import Store

GIT_SHOW = """찾음 Git [Git.Git]
버전: 2.56.1.2
게시자: The Git Development Community
릴리스 정보:
  Changes since Git for Windows v2.56.1 (November 10th 2026)
  New Features
  - Comes with Bash v5.3.20.
  Bug Fixes
  - Fixes a crash when cloning over SSH.
  Documentation: https://git-scm.com/doc
릴리스 정보 URL: https://github.com/git-for-windows/git/releases/tag/v2.56.1.windows.2
설치 관리자:
  설치 관리자 유형: inno
"""


class KindProviderTests(unittest.TestCase):
    def test_nvidia_items_are_told_apart(self):
        self.assertEqual(insight.product_kind({"id": "Nvidia.CUDA"})[0], "CUDA 개발 도구")
        self.assertEqual(insight.product_kind({"id": "Nvidia.Nsight.Compute"})[0], "Nsight 개발 도구")
        kind, note = insight.product_kind({"id": "Nvidia.NvidiaApp"})
        self.assertEqual(kind, "NVIDIA App")
        self.assertIn("그래픽 드라이버는 바뀌지 않습니다", note)
        self.assertEqual(insight.product_kind({"source": "Windows Update", "name": "NVIDIA - Display - 32.0.15.7000"})[0], "그래픽 드라이버")
        self.assertEqual(insight.product_kind({"id": "Bandisoft.Bandizip"})[0], "프로그램")

    def test_providers(self):
        self.assertEqual(insight.update_provider({"id": "Anaconda.Miniconda3"})[0], "Conda 자체 업데이트")
        self.assertEqual(insight.update_provider({"id": "Notion.Notion"})[0], "앱 자체 업데이터 · WinGet")
        self.assertEqual(insight.update_provider({"id": "Microsoft.VisualStudio.Community.Insiders"})[0], "앱 자체 업데이터 · WinGet")
        self.assertEqual(insight.update_provider({"id": "7zip.7zip"})[0], "WinGet")
        self.assertEqual(insight.update_provider({"id": "REALiX.HWiNFO", "source": insight.hwinfo.SOURCE})[0], "제조사 공식 배포")
        self.assertEqual(insight.update_provider({"id": "REALiX.HWiNFO", "source": "winget"})[0], "WinGet")


class ReleaseNotesTests(unittest.TestCase):
    def test_korean_winget_show(self):
        notes, url = insight.release_notes(GIT_SHOW)
        self.assertIn("Comes with Bash v5.3.20.", notes)
        self.assertIn("Documentation: https://git-scm.com/doc", notes)
        self.assertNotIn("설치 관리자", notes)
        self.assertEqual(url, "https://github.com/git-for-windows/git/releases/tag/v2.56.1.windows.2")
        self.assertEqual(insight.change_summary(notes), ["오류 수정", "새 기능"])

    def test_english_and_missing(self):
        notes, url = insight.release_notes("Release Notes:\n  Security fix for CVE-2026-1234\nRelease Notes Url: https://x.example/n\n")
        self.assertEqual(insight.change_summary(notes), ["보안 수정", "오류 수정"])
        self.assertEqual(url, "https://x.example/n")
        self.assertEqual(insight.release_notes("버전: 1.0\n"), ("", ""))

    def test_long_notes_are_cut(self):
        notes, _ = insight.release_notes("Release Notes:\n" + "  line\n" * 400)
        self.assertTrue(notes.endswith(" …"))
        self.assertLessEqual(len(notes), 602)


class DriverChangeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()

    @staticmethod
    def inventory(version):
        return {"gpus": [{"Name": "NVIDIA GeForce RTX 4070", "DriverVersion": version},
                         {"Name": "Intel(R) UHD Graphics 770", "DriverVersion": "31.0.101.5000"}]}

    def test_first_scan_records_without_change(self):
        self.assertEqual(insight.track_driver_changes(self.store, self.inventory("32.0.15.6094"), at="2026-12-01T10:00:00+09:00"), [])

    def test_change_by_other_tool_is_noted(self):
        insight.track_driver_changes(self.store, self.inventory("32.0.15.6094"), at="2026-12-01T10:00:00+09:00")
        changes = insight.track_driver_changes(self.store, self.inventory("32.0.15.7000"), at="2026-12-08T10:00:00+09:00")
        self.assertEqual(len(changes), 1)
        self.assertEqual((changes[0]["before"], changes[0]["after"]), ("32.0.15.6094", "32.0.15.7000"))
        self.assertEqual(changes[0]["by"], "Windows Update 또는 다른 도구")
        recent = insight.recent_driver_changes(self.store, at=insight.datetime.fromisoformat("2026-12-09T10:00:00+09:00"))
        self.assertEqual(len(recent), 1)
        old = insight.recent_driver_changes(self.store, at=insight.datetime.fromisoformat("2027-03-01T10:00:00+09:00"))
        self.assertEqual(old, [])

    def test_change_applied_by_this_app(self):
        insight.track_driver_changes(self.store, self.inventory("32.0.15.6094"), at="2026-12-01T10:00:00+09:00")
        history = [{"source": "Windows Update", "status": "성공", "name": "NVIDIA GeForce RTX 4070", "time": "2026-12-05T10:00:00+09:00"}]
        changes = insight.track_driver_changes(self.store, self.inventory("32.0.15.7000"), history, at="2026-12-08T10:00:00+09:00")
        self.assertEqual(changes[0]["by"], "이 앱에서 적용")

    def test_no_gpu_information_changes_nothing(self):
        self.assertEqual(insight.track_driver_changes(self.store, {"gpus": []}), [])
        self.assertIsNone(self.store.read("driver-versions"))


class QuietTimeTests(unittest.TestCase):
    def test_user_busy_is_boolean(self):
        self.assertIsInstance(native.user_busy(), bool)

    def test_defer_setting_defaults_on(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            self.assertTrue(store.settings()["defer_while_busy"])
            for h in list(store.log.handlers):
                h.close()
                store.log.removeHandler(h)


if __name__ == "__main__":
    unittest.main()
