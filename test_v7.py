"""v7: side-by-side environment impact, hardware support levels, firmware tracking, outcome metrics."""
from pathlib import Path
import tempfile
import unittest

import insight
from core import CommandResult, Store, Winget, diagnostic_files
from test_core import RECIPE_TEXT, table

INVENTORY = {
    "gpus": [{"Name": "NVIDIA GeForce RTX 4070", "DriverVersion": "32.0.15.6094"}],
    "bios": [{"Manufacturer": "American Megatrends Inc.", "SMBIOSBIOSVersion": "1801"}],
    "board": [{"Manufacturer": "ASUSTeK COMPUTER INC.", "Product": "PRIME B660M-A", "Version": "Rev 1.xx"}],
    "disks": [{"Index": 0, "Model": "Samsung SSD 990 PRO 2TB", "InterfaceType": "SCSI", "FirmwareRevision": "4B2QJXD7"},
              {"Index": 3, "Model": "WD Elements 25A3 USB Device", "InterfaceType": "USB", "FirmwareRevision": "1021"}],
}


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self):
        for h in list(self.store.log.handlers):
            h.close()
            self.store.log.removeHandler(h)
        self.temp.cleanup()


class EnvironmentImpactTests(unittest.TestCase):
    def test_cuda_paths_and_conda_envs(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".conda").mkdir()
            (Path(home) / ".conda" / "environments.txt").write_text("C:\\miniconda3\nC:\\miniconda3\\envs\\sd\n", encoding="utf-8")
            environ = {"CUDA_PATH": "C:\\CUDA\\v13.4", "CUDA_PATH_V13_1": "x", "CUDA_PATH_V13_4": "y"}
            lines = insight.environment_impact("Nvidia.CUDA", environ, home)
        text = "\n".join(lines)
        self.assertIn("CUDA_PATH(기본으로 쓰는 CUDA): C:\\CUDA\\v13.4", text)
        self.assertIn("13.1, 13.4", text)
        self.assertIn("Conda 환경 2개: miniconda3, sd", text)

    def test_ordinary_program_has_no_impact(self):
        self.assertEqual(insight.environment_impact("Bandisoft.Bandizip", {}, "C:\\nonexistent"), [])


class SupportMatrixTests(unittest.TestCase):
    def test_levels_and_usb_limit(self):
        storage = [{"device": "Samsung SSD 990 PRO 2TB"}]
        rows = insight.support_matrix(INVENTORY, [{"name": "NVIDIA - Display"}], [{"device": "x"}], storage)
        by = {r["device"]: r for r in rows}
        gpu = by["NVIDIA GeForce RTX 4070"]["levels"]
        self.assertTrue(gpu["정보 조회"] and gpu["후보 확인"] and gpu["적용 후 검증"])
        samsung = by["Samsung SSD 990 PRO 2TB"]["levels"]
        self.assertTrue(samsung["공식 도구 연결"])
        usb = by["WD Elements 25A3 USB Device"]
        self.assertFalse(usb["levels"]["적용 후 검증"])
        self.assertEqual(usb["note"], "USB 연결로 펌웨어 확인 제한")
        self.assertIn("BIOS", {r["category"] for r in rows})

    def test_uas_usb_drive_reported_as_scsi(self):
        inventory = {"disks": [{"Index": 5, "Model": "Seagate BUP Slim BK SCSI Disk Device", "InterfaceType": "SCSI", "FirmwareRevision": "0108"}],
                     "physicalDisks": [{"DeviceId": "5", "FriendlyName": "Seagate BUP Slim BK", "BusType": "USB"}]}
        row = insight.support_matrix(inventory)[0]
        self.assertEqual(row["note"], "USB 연결로 펌웨어 확인 제한")
        self.assertFalse(row["levels"]["적용 후 검증"])

    def test_empty_inventory(self):
        self.assertEqual(insight.support_matrix({}), [])


class FirmwareTrackingTests(StoreCase):
    def test_bios_and_disk_changes(self):
        insight.track_driver_changes(self.store, INVENTORY, at="2026-12-01T10:00:00+09:00")
        updated = {**INVENTORY, "bios": [{"Manufacturer": "American Megatrends Inc.", "SMBIOSBIOSVersion": "1903"}],
                   "disks": [dict(INVENTORY["disks"][0], FirmwareRevision="4B2QJXF7"), INVENTORY["disks"][1]]}
        changes = insight.track_driver_changes(self.store, updated, at="2026-12-08T10:00:00+09:00")
        kinds = {c["kind"]: c for c in changes}
        self.assertEqual((kinds["BIOS"]["before"], kinds["BIOS"]["after"]), ("1801", "1903"))
        self.assertEqual(kinds["저장장치 펌웨어"]["after"], "4B2QJXF7")
        self.assertNotIn("그래픽 드라이버", kinds)

    def test_history_without_name_does_not_claim_the_change(self):
        insight.track_driver_changes(self.store, INVENTORY, at="2026-12-01T10:00:00+09:00")
        history = [{"source": "Windows Update", "status": "성공", "name": "", "time": "2026-12-05T10:00:00+09:00"}]
        updated = {**INVENTORY, "gpus": [{"Name": "NVIDIA GeForce RTX 4070", "DriverVersion": "32.0.15.7000"}]}
        changes = insight.track_driver_changes(self.store, updated, history, at="2026-12-08T10:00:00+09:00")
        self.assertEqual(changes[-1]["by"], "Windows Update 또는 다른 도구")

    def test_v6_saved_gpu_names_still_compare(self):
        self.store.write("driver-versions", {"versions": {"NVIDIA GeForce RTX 4070": "32.0.15.6094"}, "time": "2026-12-01T10:00:00+09:00"})
        updated = {"gpus": [{"Name": "NVIDIA GeForce RTX 4070", "DriverVersion": "32.0.15.7000"}]}
        self.assertEqual(insight.track_driver_changes(self.store, updated)[-1]["before"], "32.0.15.6094")


class MetricsTests(StoreCase):
    def test_four_measures(self):
        history = [
            {"id": "A", "latest": "2", "status": "성공"},
            {"id": "B", "latest": "3", "status": "설치 보류", "category": "전송"},
            {"id": "B", "latest": "3", "status": "성공"},
            {"id": "C", "latest": "1", "status": "설치 후 확인 필요", "category": "설치본 구분"},
            {"id": "D", "latest": "5", "status": "파일 검증 완료"},
        ]
        result = insight.metrics(history, [{"id": "A", "reappeared": "2026-12-01"}, {"id": "E"}])
        self.assertEqual(result["wrong_installation"], 1)
        self.assertEqual((result["verified"], result["attempted"]), (2, 4))
        self.assertEqual(result["verified_ratio"], 0.5)
        self.assertEqual(result["retries"], 1)
        self.assertEqual(result["manual_steps"], 3)
        self.assertEqual(result["returned_offers"], 1)

    def test_no_history(self):
        self.assertIsNone(insight.metrics([])["verified_ratio"])

    def test_metrics_in_diagnostics(self):
        self.store.history({"id": "A", "latest": "2", "status": "성공"})
        files = diagnostic_files(self.store)
        self.assertIn('"verified": 1', files["metrics.json"])


class SideBySideHoldTests(StoreCase):
    def test_cuda_hold_names_official_installer(self):
        name = "NVIDIA CUDA Toolkit"
        installed = [[name, "Nvidia.CUDA", v] for v in ("13.1", "13.4")]
        def runner(args, **kwargs):
            if "list" in args:
                return CommandResult(args, 0, table(installed, installed=True))
            return CommandResult(args, 0, RECIPE_TEXT)
        registry = [{"name": name, "version": v, "arch": "x64", "scope": "machine", "product_code": v, "location": ""}
                    for v in ("13.1", "13.4")]
        package = {"name": name, "id": "Nvidia.CUDA", "current": "13.4", "latest": "13.5", "source": "winget"}
        record = Winget(self.store, runner, "winget.exe", registry=lambda: registry, probe_delivery=lambda *a, **k: 1,
                        free_space=lambda: 10**12).install(package)
        self.assertEqual(record["status"], "설치 보류")
        self.assertIn("CUDA 공식 설치기", record["failure"]["action"])
        self.assertIn("developer.nvidia.com/cuda-downloads", record["message"])



class ProgramLinkTests(unittest.TestCase):
    def test_vendor_prefixed_names_find_official_links(self):
        from support import program_support
        self.assertEqual(program_support("NVIDIA CUDA Toolkit 13.4")[1], "CUDA 공식 설치기")
        self.assertEqual(program_support("Eclipse Temurin JDK with Hotspot 17.0.20+8 (x64)")[1], "Eclipse Adoptium 공식 다운로드")
        self.assertEqual(program_support("Notion")[1], "")


if __name__ == "__main__":
    unittest.main()
