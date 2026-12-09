"""PC Update Manager backend. No installation or scan occurs on import."""
from __future__ import annotations

import json
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
import hwinfo
import delivery
import installs
import insight
import support
import update_policy as policy
from datetime import datetime
from dataclasses import dataclass

from version import VERSION
APP_NAME = "PC Update Manager"
DEFAULTS = {"background": True, "notifications": True, "interval_minutes": 360,
            "close_to_tray": True, "check_on_launch": True, "ignored": [], "notified": [], "driver_notified": [],
            "skipped": {}, "snoozed": {}, "defer_while_busy": True}
NO_UPDATE = 0x8A15002B
REBOOT_FINISH = {3010, 0x8A150109}
REBOOT_BLOCKED = {1641, 0x8A15010A, 0x8A15010B}
PACKAGE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]{1,199}\Z")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
HEADER_LABEL = re.compile(r"(?<!\S)(이름|장치\s+ID|버전|사용\s+가능|원본|Name|Id|Version|Available|Source)(?!\S)", re.I)


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def default_data_root():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PCUpdateManager"


def location_file():
    return default_data_root().with_name("PCUpdateManager-location.json")


def configured_root():
    try:
        root = Path(json.loads(location_file().read_text(encoding="utf-8"))["directory"])
    except FileNotFoundError:
        return default_data_root()
    if not root.is_absolute() or not root.is_dir():
        raise OSError(f"데이터 위치에 연결할 수 없습니다. 드라이브를 연결하세요.\n{root}")
    return root


class Store:
    def __init__(self, root=None):
        self.root = Path(root) if root is not None else configured_root()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "logs").mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.log = logging.getLogger("PCUpdateManager." + str(self.root))
        self.log.setLevel(logging.INFO)
        self.log.propagate = False
        if not self.log.handlers:
            handler = RotatingFileHandler(self.root / "logs" / "application.log",
                                          maxBytes=2_000_000, backupCount=4, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self.log.addHandler(handler)

    def read(self, name, fallback=None):
        with self.lock:
            path = self.root / (name + ".json")
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return fallback
            except (ValueError, OSError):
                self.log.exception("Cannot read %s; using defaults", name)
                return fallback

    def write(self, name, value):
        with self.lock:
            atomic_json(self.root / (name + ".json"), value)

    def settings(self):
        result = dict(DEFAULTS)
        saved = self.read("settings", {})
        if isinstance(saved, dict):
            result.update({k: v for k, v in saved.items() if k in DEFAULTS})
        for key in ("background", "notifications", "close_to_tray", "check_on_launch", "defer_while_busy"):
            if not isinstance(result[key], bool):
                result[key] = DEFAULTS[key]
        try:
            result["interval_minutes"] = max(30, min(10080, int(result["interval_minutes"])))
        except (ValueError, TypeError):
            result["interval_minutes"] = 360
        for key in ("ignored", "notified", "driver_notified"):
            result[key] = [x for x in result[key] if isinstance(x, str)] if isinstance(result[key], list) else []
        for key in ("skipped", "snoozed"):
            value = result[key]
            result[key] = {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(value, dict) else {}
        return result

    def update_settings(self, **changes):
        with self.lock:
            settings = self.settings()
            settings.update(changes)
            self.write("settings", settings)
            return settings

    def history(self, record):
        with self.lock:
            records = self.read("history", [])
            if not isinstance(records, list):
                records = []
            records.append(record)
            self.write("history", records[-500:])

    def move_data(self, target):
        """Create a verified copy before switching the default profile."""
        source = self.root.resolve()
        target = Path(target).resolve()
        if source == target:
            return
        if target.is_relative_to(source) or source.is_relative_to(target):
            raise ValueError("현재 데이터 폴더와 겹치지 않는 위치를 선택하세요.")
        restoring = target == default_data_root().resolve()
        if target.exists() and (not target.is_dir() or (any(target.iterdir()) and not restoring)):
            raise ValueError("기존 기록과 충돌하지 않도록 비어 있는 폴더를 선택하세요.")
        with self.lock:
            if self.read("active-install", {}):
                raise ValueError("진행 중인 설치가 끝난 뒤 데이터 위치를 변경하세요.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".pc-update-move-", dir=target.parent) as temporary:
                copy = Path(temporary) / "data"
                copy.mkdir()
                def digest(path):
                    with path.open("rb") as stream:
                        return hashlib.file_digest(stream, "sha256").digest()
                for file in source.rglob("*"):
                    relative = file.relative_to(source)
                    if file.is_symlink() or file.is_junction():
                        raise ValueError("데이터 폴더의 연결 경로를 확인한 뒤 다시 시도하세요.")
                    if file.is_dir() or relative.parts[0] == "icons" or file.name.startswith("application.log"):
                        continue
                    dest = copy / relative
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file, dest)
                    if digest(dest) != digest(file):
                        raise OSError(f"복사본을 검증할 수 없습니다. {relative}")
                backup = None
                if target.exists():
                    if restoring:
                        backup = target.with_name(target.name + "-backup-" + uuid.uuid4().hex[:8])
                        target.rename(backup)
                    else:
                        target.rmdir()
                try:
                    copy.rename(target)
                    try:
                        atomic_json(location_file(), {"directory": str(target)})
                    except OSError:
                        target.rename(copy)
                        raise
                except OSError:
                    if backup and not target.exists():
                        backup.rename(target)
                    raise


class SpaceError(RuntimeError):
    pass


def friendly(value):
    try:
        return datetime.fromisoformat(str(value)).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return "이전 검사"


def local_time(value):
    moment = datetime.fromisoformat(value)
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


@dataclass
class CommandResult:
    args: list
    code: int
    output: str

    @property
    def unsigned(self):
        return self.code & 0xFFFFFFFF


class BackendError(RuntimeError):
    pass


def clean_text(text):
    return ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n").replace("\x08", "")


def log_tail(path, limit=128_000):
    with path.open("rb") as stream:
        prefix = stream.read(3)
        encoding = "utf-16-le" if prefix.startswith(b"\xff\xfe") else (
            "utf-16-be" if prefix.startswith(b"\xfe\xff") else "utf-8-sig")
        size = stream.seek(0, 2)
        start = max(0, size - limit)
        stream.seek(start - start % 2 if encoding.startswith("utf-16") else start)
        return stream.read().decode(encoding, errors="replace").lstrip("\ufeff")


def installer_evidence(path):
    files = [path]
    if path.is_dir():
        files = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in (".txt", ".log"))[:16]
    evidence = []
    for file in files:
        try:
            lines = log_tail(file).splitlines()
        except OSError:
            continue
        matches = [line.strip() for line in lines if re.search(
            r"error|failed|failure|another install instance|global install event|not responding|오류|실패", line, re.I)]
        if matches:
            evidence.append(file.name + "\n" + "\n".join(matches[-16:])[-5000:])
    return "\n".join(evidence)[-12000:]


def same_version(actual, expected):
    def normalize(version):
        if re.fullmatch(r"\d+(?:\.\d+)+", version):
            parts = [int(part) for part in version.split(".")]
            while len(parts) > 1 and parts[-1] == 0:
                parts.pop()
            return parts
        return version
    return bool(actual and expected and normalize(actual) == normalize(expected))


def numeric_newer(actual, expected):
    def parts(value):
        return tuple(map(int, value.split("."))) if re.fullmatch(r"\d{1,12}(?:\.\d{1,12}){1,5}", value) else ()
    a, b = parts(actual), parts(expected)
    return bool(a and b and not same_version(actual, expected) and a > b)


def install_readiness():
    try:
        pending = powershell(r"""
$keys=@('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending',
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired')
(@($keys | Where-Object {Test-Path -LiteralPath $_}).Count -gt 0) | ConvertTo-Json -Compress
""", timeout=12)
    except BackendError:
        pending = None
    if pending:
        return "Windows 업데이트가 재부팅을 기다리고 있습니다. 다시 시작한 뒤 검사하세요."
    from native import msi_busy
    if msi_busy():
        return "Windows Installer에서 다른 설치가 진행 중입니다. 완료 후 다시 시도하세요."
    return ""


def run_command(args, timeout=180, log_file=None):
    """No shell, no string interpolation, always drain pipes into a file."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with tempfile.TemporaryFile() as sink:
        process = subprocess.Popen([str(x) for x in args], stdout=sink, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, creationflags=flags)
        try:
            code = process.wait(timeout=timeout) if timeout is not None else process.wait()
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            sink.seek(0)
            text = sink.read().decode("utf-8-sig", errors="replace")
            if log_file:
                Path(log_file).write_text(text, encoding="utf-8")
            raise BackendError("명령 응답 시간이 초과됐습니다. 네트워크와 실행 상태를 확인하세요.")
        sink.seek(0)
        text = clean_text(sink.read().decode("utf-8-sig", errors="replace"))
    if log_file:
        Path(log_file).write_text(text, encoding="utf-8")
    return CommandResult(list(map(str, args)), code, text)


def powershell(script, timeout=150):
    prefix = "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); "
    executable = str(Path(os.environ.get("SystemRoot", "C:/Windows")) /
                     "System32/WindowsPowerShell/v1.0/powershell.exe")
    # A literal argument to powershell.exe, never passed through cmd.exe. Keep
    # this human-readable for systems that restrict encoded command payloads.
    result = run_command([executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", prefix + script], timeout)
    if result.code:
        raise BackendError("Windows 정보 조회 실패: " + result.output[-1600:])
    try:
        return json.loads(result.output.strip())
    except ValueError as exc:
        raise BackendError("Windows 정보 응답을 해석하지 못했습니다.") from exc


INVENTORY_SCRIPT = r"""
$warnings = [System.Collections.Generic.List[string]]::new()
function Read-Cim($class) {
    try { @(Get-CimInstance -ClassName $class -ErrorAction Stop) }
    catch { $warnings.Add("${class}: $($_.Exception.Message)"); @() }
}
$computer = @(Read-Cim 'Win32_ComputerSystem') | Select-Object -First 1
$cpu = @(Read-Cim 'Win32_Processor') | Select-Object Name,Manufacturer,NumberOfCores,NumberOfLogicalProcessors
$board = @(Read-Cim 'Win32_BaseBoard') | Select-Object Manufacturer,Product,Version
$bios = @(Read-Cim 'Win32_BIOS') | Select-Object Manufacturer,SMBIOSBIOSVersion,ReleaseDate
$osInfo = @(Read-Cim 'Win32_OperatingSystem') | Select-Object Caption,Version,OSArchitecture,BuildNumber
$gpus = @(Read-Cim 'Win32_VideoController') | Select-Object Name,PNPDeviceID,DriverVersion,DriverDate
$drivers = @(Read-Cim 'Win32_PnPSignedDriver') | Where-Object {$_.DeviceName -and $_.DriverVersion} |
    Select-Object DeviceName,DeviceID,HardWareID,Manufacturer,DriverProviderName,DriverVersion,DriverDate,DeviceClass,InfName,IsSigned
$disks = @(Read-Cim 'Win32_DiskDrive') | Select-Object Model,Size,InterfaceType,Index,PNPDeviceID,FirmwareRevision,MediaType
$physical = @()
try { $physical = @(Get-PhysicalDisk -ErrorAction Stop | Select-Object DeviceId,FriendlyName,MediaType,BusType,FirmwareVersion) }
catch { $warnings.Add("저장장치 상세 정보: $($_.Exception.Message)") }
$devices = @()
try { $devices = @(Get-PnpDevice -PresentOnly -ErrorAction Stop | Select-Object FriendlyName,Class,Status,InstanceId) }
catch { $warnings.Add("장치 상세 정보: $($_.Exception.Message)") }
$programs = [System.Collections.Generic.List[object]]::new()
$paths = @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
           'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
           'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
           'HKCU:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')
foreach ($path in $paths) {
    Get-ItemProperty -Path $path -ErrorAction SilentlyContinue | Where-Object {$_.DisplayName} | ForEach-Object {
        $programs.Add([pscustomobject]@{Name=$_.DisplayName;Version=$_.DisplayVersion;Publisher=$_.Publisher;Kind='데스크톱';Icon=$_.DisplayIcon;Location=$_.InstallLocation})
    }
}
try {
    Get-AppxPackage -ErrorAction Stop | Where-Object {-not $_.IsFramework -and -not $_.IsResourcePackage} | ForEach-Object {
        $programs.Add([pscustomobject]@{Name=$_.Name;Version=$_.Version.ToString();Publisher=$_.Publisher;Kind='Store / MSIX';Location=$_.InstallLocation})
    }
} catch { $warnings.Add("Store 앱 목록: $($_.Exception.Message)") }
[pscustomobject]@{
    computer=[pscustomobject]@{Manufacturer=$computer.Manufacturer;Model=$computer.Model;MemoryBytes=$computer.TotalPhysicalMemory}
    cpu=@($cpu);board=@($board);bios=@($bios);os=@($osInfo);gpus=@($gpus);drivers=@($drivers);disks=@($disks)
    physicalDisks=@($physical);devices=@($devices);programs=@($programs | Sort-Object Name,Version -Unique);warnings=@($warnings)
} | ConvertTo-Json -Depth 7 -Compress
"""


def inventory():
    result = powershell(INVENTORY_SCRIPT)
    if not isinstance(result, dict):
        raise BackendError("PC 정보 응답 형식이 올바르지 않습니다.")
    for key in ("cpu", "board", "bios", "os", "gpus", "drivers", "disks", "programs", "warnings"):
        if not isinstance(result.get(key), list):
            result[key] = [result[key]] if result.get(key) else []
    return result


def display_width(text):
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def visual_slice(text, begin, end=None):
    width, result = 0, []
    for ch in text:
        if width >= begin and (end is None or width < end):
            result.append(ch)
        width += display_width(ch)
    return "".join(result).strip()


DATA_ROW = re.compile(r"[A-Za-z0-9][\w+\-]*\.[\w.+\-]*\w")


def table_rows(lines, start):
    """Data rows under a table's dashed line: up to a blank line, rows that carry a dotted ID or version."""
    rows = []
    for line in lines[start:]:
        if not line.strip() or re.fullmatch(r"\s*-{8,}\s*", line):
            break
        if DATA_ROW.search(line):
            rows.append(line)
    return rows


def char_at_width(line, position):
    width = 0
    for ch in line:
        step = display_width(ch)
        if width <= position < width + max(step, 1):
            return ch
        width += step
    return " "


def columns_fit(starts, rows):
    """Each column start has a space before it in every row and a value starting there in some row."""
    return all(position == 0 or (all(char_at_width(row, position - 1) == " " for row in rows)
                                 and any(char_at_width(row, position) != " " for row in rows))
               for position in starts)


def infer_columns(header, rows):
    """Column starts for any label language.

    A header word starts a column only if every data row has a space just
    before it. Words inside one label ('장치 ID', 'Verfügbare Version') fail
    that test because the column's values run underneath them.
    """
    if not rows:
        return []
    starts = []
    for match in re.finditer(r"(?<!\S)\S", header):
        position = display_width(header[:match.start()])
        if position == 0 or all(char_at_width(row, position - 1) == " " for row in rows):
            if any(char_at_width(row, position) != " " for row in rows):
                starts.append(position)
    return starts if starts and starts[0] == 0 else []


def parse_table(text, require_available=True, issues=None):
    """Read column positions from headers, accounting for Korean display width.

    Never infer update availability from numeric version comparison. Reject a
    partial/unrecognized table rather than silently returning no updates.
    """
    lines = clean_text(text).splitlines()
    tables = []
    for index, line in enumerate(lines):
        if index and re.fullmatch(r"\s*-{8,}\s*", line):
            header = lines[index - 1]
            # A short table can have only ONE padding space between columns.
            # Korean '장치 ID' and '사용 가능' are each a single column label.
            needed = 4 if require_available else 3
            spans = list(HEADER_LABEL.finditer(header))
            starts = [display_width(header[:s.start()]) for s in spans]
            rows_below = table_rows(lines, index + 1)
            if len(starts) < needed or not columns_fit(starts, rows_below):
                # Labels in another display language, or a known word inside a longer
                # label ('Verfügbare Version'): read the column edges from the rows.
                inferred = infer_columns(header, rows_below)
                if len(inferred) >= needed:
                    starts = inferred
            if len(starts) < needed:
                spans = list(re.finditer(r"\S(?:.*?\S)?(?=\s{2,}|$)", header))
                starts = [display_width(header[:s.start()]) for s in spans]
            if len(starts) >= needed:
                tables.append((index + 1, starts))
    if not tables:
        raise BackendError("WinGet 목록 형식을 인식하지 못했습니다. 검사 실패로 기록했습니다.")
    rows, seen = [], {}
    for start, positions in tables:
        for line in lines[start:]:
            if not line.strip():
                continue
            if re.fullmatch(r"\s*-{8,}\s*", line):
                break
            values = [visual_slice(line, a, positions[i + 1] if i + 1 < len(positions) else None)
                      for i, a in enumerate(positions)]
            if len(values) < 3 or not PACKAGE_ID.fullmatch(values[1]):
                # Summaries and prose have no values in the ID column. A broken
                # data row must not turn a real update into 'up to date'.
                if len(values) > 1 and values[1] and values[0]:
                    message = "WinGet 항목을 정확히 읽지 못했습니다: " + line[:200]
                    if issues is None:
                        raise BackendError(message)
                    issues.append(message)
                continue
            if any(x in values[1] for x in ("…", "...")):
                if issues is None:
                    raise BackendError("WinGet 패키지 ID가 잘렸습니다.")
                issues.append("WinGet 패키지 ID가 잘렸습니다.")
                continue
            if require_available and (len(values) < 4 or not values[3]):
                message = "업데이트할 버전을 읽지 못했습니다: " + values[1]
                if issues is None:
                    raise BackendError(message)
                issues.append(message)
                continue
            row = {"name": values[0], "id": values[1], "current": values[2],
                   "latest": values[3] if require_available else "", "source": "winget"}
            # Several installations can share one package ID (CUDA 13.1/13.3,
            # PotPlayer 32/64-bit). Keep each one; only drop exact repeats.
            identity = (values[1].casefold(), row["name"], row["current"], row["latest"])
            if not require_available:
                identity = len(seen)
            if identity not in seen:
                seen[identity] = row
    rows = list(seen.values())
    assign_keys(rows)
    return rows


def assign_keys(rows):
    """A row key names one installation. It is the package ID when the ID is unique."""
    counts = {}
    for row in rows:
        counts[row["id"].casefold()] = counts.get(row["id"].casefold(), 0) + 1
    for row in rows:
        if counts[row["id"].casefold()] == 1:
            row["key"] = row["id"]
        else:
            digest = hashlib.sha1(f"{row['name']}|{row['current']}".encode("utf-8")).hexdigest()[:8]
            row["key"] = f"{row['id']}#{digest}"
            row["shared_id"] = counts[row["id"].casefold()]
    return rows


def row_key(row):
    return row.get("key") or row["id"]


def error_hint(code):
    code &= 0xFFFFFFFF
    return {
        0x8A150011: "다운로드 파일의 해시가 일치하지 않아 중단했습니다. 나중에 다시 검사하세요.",
        0x8A15002D: "설치 파일의 보안 검증에 실패했습니다.",
        0x8A150019: "관리자 권한이 필요합니다. 설치 시 권한 요청을 확인하세요.",
        0x80070005: "접근 권한이 없습니다. Windows 권한과 정책을 확인하세요.",
        0x80070020: "다른 프로세스가 파일을 사용 중이어서 접근하지 못했습니다. 중복 설치 작업이 끝난 뒤 다시 시도하세요.",
        0x80070021: "다른 프로세스가 파일의 일부를 잠가서 접근하지 못했습니다. 관련 작업이 끝난 뒤 다시 시도하세요.",
        0x800704C7: "사용자가 권한 요청 또는 설치를 취소했습니다.",
        0x8A150008: "다운로드에 실패했습니다. 인터넷 연결과 공식 배포 상태를 확인하세요.",
        0x8A150101: "프로그램이 실행 중입니다. 작업을 저장하고 프로그램을 닫은 뒤 다시 시도하세요.",
        0x8A150102: "다른 설치가 진행 중입니다. 완료 후 다시 시도하세요.",
        0x8A150103: "사용 중인 파일이 있습니다. 관련 프로그램을 닫고 다시 시도하세요.",
        0x8A150105: "저장 공간이 부족합니다.",
        0x8A150107: "인터넷 연결이 필요합니다.",
        0x8A15010C: "사용자가 설치를 취소했습니다.",
        0x8A150068: "WinGet에서 버전이 고정된 항목입니다. 고정 설정을 확인하세요.",
        0x8A15002B: "선택한 업데이트를 더 이상 적용할 수 없습니다. 다시 검사하세요.",
        0x8A150030: "설치기가 이전 버전 제거 작업을 완료하지 못했습니다.",
        0x8A150114: "이 설치기는 WinGet을 통한 기존 설치의 업그레이드를 지원하지 않습니다.",
        0x80190193: "다운로드 서버가 요청을 거부했습니다 (HTTP 403).",
        0x80190194: "배포처에서 설치 파일을 찾을 수 없습니다 (HTTP 404).",
        0x8019019A: "배포처에서 설치 파일을 내렸습니다 (HTTP 410).",
        0x801901AD: "서버가 다운로드 요청 횟수를 제한했습니다 (HTTP 429).",
        0x8A150010: "이 PC에 적용할 수 있는 설치 파일이 없습니다.",
        0x8A15008E: "설치된 프로그램과 후보의 설치 방식이 다릅니다.",
        0x8A150014: "패키지가 현재 카탈로그에 없습니다.",
        0x8A150017: "선택한 버전의 설치 정보가 카탈로그에 없습니다.",
        0x8A150046: "패키지 원본 약관을 확인해야 합니다. 수동 검사를 실행하세요.",
    }.get(code, f"설치 프로그램이 오류 0x{code:08X}를 반환했습니다. 아래 응답에서 실패 내용을 확인하세요.")


def failure_details(code, output="", package=None):
    """Explain the observed error without guessing which process owns a file."""
    if isinstance(code, str):
        try:
            code = int(code, 16 if code.lower().startswith("0x") else 10)
        except ValueError:
            code = 0
    number = int(code or 0) & 0xFFFFFFFF
    text = clean_text(output)
    lower = text.casefold()
    stage = "설치 작업"
    installing = any(word in lower for word in ("starting package install", "설치 시작", "설치를 시작", "msiexec", "installer failed", "설치 관리자"))
    if any(word in lower for word in ("다운로드 중", "downloading")) and not installing:
        stage = "다운로드 / 설치 준비"
    elif installing:
        stage = "설치 프로그램 실행"
    child = re.findall(r"(?:failed with exit code|종료 코드로 인해 실패함|설치 관리자 종료 코드)\s*:?\s*(-?\d+)", lower)
    installer_code = int(child[-1]) & 0xFFFFFFFF if child else None
    reason = error_hint(number)
    action = "작업을 저장하고 관련 프로그램을 닫은 뒤 다시 검사·시도하세요. 계속 실패하면 아래 설치 응답을 지원 담당자에게 전달하세요."
    if "another install instance is found" in lower or "another installer instance is already running" in lower or "global install event already exists" in lower:
        reason = "제조사 설치기가 다른 설치 작업을 감지해 중단했습니다."
        action = "다른 설치가 끝난 뒤 다시 검사하고 해당 항목만 재시도하세요."
    elif "install server not responding" in lower:
        reason = "설치 서비스가 응답하지 않았습니다."
        action = "진행 중인 설치가 있는지 확인한 후 재부팅하고 해당 항목만 다시 시도하세요."
    elif installer_code in {0xC0000005, 0xC000041D}:
        reason = f"설치 프로그램 자체가 충돌했습니다. 설치기 예외 0x{installer_code:08X}"
        action = "앱에서 같은 설치기를 자동 재실행하지 않습니다. 제조사 자체 업데이트 경로를 확인하세요."
    elif number == 0x80190193:
        stage = "다운로드"
        action = "제조사 공식 다운로드에서 같은 제품과 설치 종류를 확인하세요."
    elif number == 0x8A150114:
        action = "제조사의 자체 업데이트 또는 설치된 패키지 관리 도구를 사용하세요."
    elif number in (0x80070020, 0x80070021, 0x8A150101, 0x8A150103):
        reason = "다른 프로세스가 업데이트에 필요한 파일을 사용하거나 잠그고 있어 접근하지 못했습니다."
        action = "다른 업데이트·설치 작업이 끝날 때까지 기다리세요. 관련 프로그램에서 작업을 저장하고 종료한 뒤 다시 시도하세요. 계속되면 Windows를 재부팅한 뒤 시도하세요."
        if number in (0x80070020, 0x80070021):
            reason += " 파일을 점유한 프로세스 이름은 이 응답에 제공되지 않았습니다."
    elif number == 0x8A150102 or number == 1618:
        reason = "다른 프로그램의 설치가 진행 중이어서 설치를 시작할 수 없습니다."
        action = "다른 설치가 끝난 뒤 다시 시도하세요. 중복으로 설치 버튼을 누르지 않아도 됩니다."
    elif number in (0x8A150011, 0x8A15002D):
        action = "현재 파일은 설치하지 않습니다. 나중에 다시 검사하세요. 검증 우회는 필요하지 않습니다."
    elif number in (0x800704C7, 0x8A15010C, 1602):
        reason = "사용자가 설치 또는 관리자 권한 요청을 취소했습니다."
        action = "설치를 원하면 다시 시도하고 설치창·권한 요청을 확인하세요."
    elif number in (0x80070005, 0x8A150019, 0x8A15010F):
        action = "설치 시 나타나는 관리자 권한 요청과 PC의 조직 정책을 확인하세요. 관리되는 PC라면 관리자에게 요청하세요."
    elif number in (0x8A150008, 0x8A150107, 0x80072EE7, 0x80072EFD, 0x80072EE2):
        reason = "배포 서버에 연결하거나 설치 파일을 내려받지 못했습니다."
        action = "인터넷 연결을 확인한 뒤 잠시 후 다시 시도하세요. VPN·회사 네트워크를 사용 중이면 연결 정책도 확인하세요."
    elif number in (0x8A150105, 0x80070070):
        reason = "다운로드 또는 설치에 필요한 디스크 공간이 부족합니다."
        action = "Windows 드라이브와 설치 드라이브의 여유 공간을 확보한 뒤 다시 시도하세요."
    elif number == 1603 or number == 0x80070643 or installer_code == 1603:
        reason = "Windows Installer가 설치 중 치명적인 오류를 보고했습니다. 이 코드만으로 세부 원인을 확정할 수 없습니다."
    elif number not in (0x8A15002B, 0x8A150068, 0x8A150046):
        # Windows describes unknown Win32 HRESULTs locally; no network lookup.
        if number & 0xFFFF0000 == 0x80070000:
            try:
                import ctypes
                system = ctypes.FormatError(number & 0xFFFF).strip()
                if system:
                    reason = system
            except Exception:
                pass
    lines = [line.strip() for line in text.splitlines() if line.strip() and line.strip() not in ("-", "|", "/", "\\")]
    evidence = "\n".join(lines[-18:])[-4500:]
    if not evidence:
        evidence = "설치 프로그램이 자세한 오류 응답을 제공하지 않았습니다. 오류 코드에 따른 원인을 위에 표시했습니다."
    return {"reason": reason, "action": action, "stage": stage, "evidence": evidence,
            "installer_code": f"0x{installer_code:08X}" if installer_code is not None else None,
            "code": f"0x{number:08X}" if code is not None else "제공되지 않음"}


def record_failure(record, store):
    """Also explain v1.0 history in-place on screen, without rewriting it."""
    if record.get("failure"):
        return record["failure"]
    output = ""
    filename = str(record.get("log") or "")
    if filename and Path(filename).name == filename:
        path = store.root / "logs" / filename
        try:
            output = log_tail(path, 24000)
        except OSError:
            pass
        if path.name.endswith("-command.txt"):
            output += "\n" + installer_evidence(path.with_name(path.name[:-12] + "-installer.log"))
    details = failure_details(record.get("code"), output, record)
    if not record.get("code") and record.get("message"):
        details["reason"] = record["message"]
    return details


def failure_text(details):
    return (f"실패 이유: {details['reason']}\n\n실패 단계: {details['stage']}\n"
            f"해결 방법: {details['action']}\n\n오류 코드: {details['code']}\n\n"
            f"설치 프로그램 응답:\n{details['evidence']}")


class Winget:
    def __init__(self, store, runner=run_command, executable=None, *, verify_delivery=None, readiness=None, registry=None,
                 probe_delivery=None, sleep=time.sleep, free_space=None):
        self.store, self.runner = store, runner
        self.executable = executable or shutil.which("winget")
        self.source_refreshed = None
        self.refresh_ok = False
        self.scan_issues = []
        self.command_lock = threading.Lock()
        self.verify_delivery = verify_delivery or delivery.verify_file
        self.readiness = readiness or (lambda: "")
        self.registry = registry or installs.registry_entries
        self.probe_delivery = probe_delivery or delivery.probe_file
        self.sleep = sleep
        self.progress = lambda text: None
        self.free_space = free_space or (lambda: shutil.disk_usage(tempfile.gettempdir()).free)

    def execute(self, args, timeout=180, log_file=None):
        if not self.executable:
            raise BackendError("WinGet을 찾지 못했습니다. Microsoft Store에서 '앱 설치 관리자'를 설치하거나 업데이트하세요.")
        try:
            with self.command_lock:
                return self.runner([self.executable] + args, timeout=timeout, log_file=log_file)
        except OSError as exc:
            raise BackendError("WinGet을 실행할 수 없습니다. 앱 설치 관리자와 Windows 앱 실행 별칭을 확인하세요. " + str(exc)) from exc

    def scan(self):
        self.scan_issues = []
        path = self.store.root / "logs" / "last-scan.txt"
        result = self.execute(["upgrade", "--source", "winget", "--accept-source-agreements", "--disable-interactivity"], log_file=path)
        if result.unsigned == NO_UPDATE:
            return []
        if result.code:
            raise BackendError(error_hint(result.code) + "\n" + result.output[-1000:])
        rows = parse_table(result.output, issues=self.scan_issues)
        if self.scan_issues:
            self.store.log.warning("WinGet 검사 일부 보류: %s", " / ".join(self.scan_issues[:10]))
            if not rows:
                raise BackendError(self.scan_issues[0])
        return rows

    def scan_software(self):
        try:
            return self.mark_reappeared(hwinfo.merge_offers(self.scan()))
        except BackendError as exc:
            offers = hwinfo.merge_offers([])
            if not offers:
                raise
            self.scan_issues.append("WinGet 검사 미완료 · " + str(exc))
            return offers

    def mark_reappeared(self, rows):
        """Flag offers whose exact installation and version were already installed successfully."""
        done = {}
        for record in self.store.read("history", []) or []:
            if isinstance(record, dict) and record.get("status") == "성공" and record.get("id") and record.get("latest"):
                done[row_key(record).casefold() + "@" + str(record["latest"])] = record
        if not done:
            return rows
        entries = None
        for row in rows:
            record = done.get(row_key(row).casefold() + "@" + str(row.get("latest")))
            if not record:
                continue
            row["reappeared"] = record.get("time", "")
            if entries is None:
                try:
                    entries = self.registry()
                except OSError:
                    entries = []
            registered = [e for e in entries if installs.same_name(row.get("name"), e["name"])]
            if any(same_version(e["version"], row["latest"]) for e in registered):
                row["reappear_reason"] = (f"Windows 설치 목록에는 {row['latest']}이(가) 등록되어 있지만 WinGet은 {row['current']}(으)로 "
                                          "인식합니다. 버전 표기 차이일 수 있어 같은 버전을 다시 설치하지 않도록 알림에서 뺐습니다.")
            elif registered:
                versions = ", ".join(sorted({e["version"] for e in registered if e["version"]})) or "버전 미등록"
                row["reappear_reason"] = (f"설치에 성공했지만 Windows 설치 목록의 버전은 {versions}입니다. "
                                          "프로그램 자체 업데이터나 다른 설치본이 버전을 되돌렸을 수 있습니다.")
            else:
                row["reappear_reason"] = "설치에 성공한 버전이 다시 후보로 나타났습니다. Windows 설치 목록에서 해당 설치본을 찾지 못했습니다."
        return rows

    def refresh_source(self):
        if self.source_refreshed is None or time.monotonic() - self.source_refreshed >= 60:
            self.source_refreshed = time.monotonic()
            self.refresh_ok = False
            response = self.execute(["source", "update", "--name", "winget", "--disable-interactivity"], timeout=45)
            self.refresh_ok = not response.code
        return self.refresh_ok

    def resolve_recipe(self, package, log_file=None):
        response = self.execute(["show", "--id", package["id"], "--exact", "--version", package["latest"],
                                 "--source", "winget", "--accept-source-agreements", "--disable-interactivity"], timeout=45, log_file=log_file)
        if response.code:
            return None, response.unsigned
        return policy.parse_recipe(response.output), 0

    def can_apply_now(self, record):
        waiting = self.readiness()
        if waiting:
            record.update(status="다른 설치 대기", category="설치 준비", message=waiting)
        return not waiting

    def check_delivery(self, package, recipe, record, output_path, preflight, verify_only):
        stage = "설치 파일 전체 검증" if verify_only else "배포 주소 확인"

        def report_wait(delay, exc):
            text = f"{package['name']} · {exc.host} HTTP {exc.status} · {delay}초 기다린 뒤 다시 시도합니다"
            record.setdefault("attempts", []).append({"stage": "서버 대기", "result": text})
            self.progress(text)

        def verify(selected):
            if verify_only:
                size = delivery.with_retry(lambda: self.verify_delivery(selected.url, selected.sha256), sleep=self.sleep, on_wait=report_wait)
                record["attempts"].append({"stage": stage, "result": f"SHA-256 일치 · {size:,}바이트"})
                return selected
            size = delivery.with_retry(lambda: self.probe_delivery(selected.url), sleep=self.sleep, on_wait=report_wait)
            record["download_size"] = size
            free = self.free_space()
            if size and free < size * 2 + 200 * 1024**2:
                raise SpaceError(f"다운로드 {size / 1024**2:,.0f}MB와 설치 작업에 필요한 공간이 부족합니다. "
                                 f"임시 폴더 드라이브 여유 공간 {free / 1024**2:,.0f}MB.")
            shown = f"{size:,}바이트" if size else "크기 미제공"
            record["attempts"].append({"stage": stage, "result": f"응답 정상 · {shown} · SHA-256은 WinGet이 설치 전에 확인"})
            return selected

        try:
            return verify(recipe)
        except SpaceError as exc:
            category, reason = "공간 부족", str(exc)
        except delivery.IntegrityError as exc:
            category, reason = "무결성", str(exc)
            self.block_file(package, recipe)
        except delivery.NetworkError as exc:
            category, reason = "전송", str(exc)
        except delivery.TransientError as exc:
            category, reason = "전송", str(exc)
            if exc.waits:
                reason += " " + ", ".join(f"{w}초" for w in exc.waits) + f" 기다려 {len(exc.waits)}회 다시 시도했지만 같은 응답이었습니다."
        except (delivery.DeliveryError, OSError, ValueError, TimeoutError) as exc:
            category, reason = "배포 주소", str(exc)
        record["attempts"].append({"stage": stage, "result": reason})
        if category == "배포 주소":
            try:
                if self.refresh_source():
                    newer, _ = self.resolve_recipe(package, preflight.with_name(output_path.stem + "-delivery-refresh.txt"))
                    if newer and newer != recipe and newer.kind == recipe.kind:
                        recipe = newer
                        record["attempts"].append({"stage": "카탈로그 갱신", "result": "같은 버전의 새 주소 확인"})
                        return verify(recipe)
                if package["id"].casefold() == "winscp.winscp":
                    mirror = delivery.winscp_mirror(package["latest"], recipe)
                    with tempfile.TemporaryDirectory(prefix="PCUpdateManager-WinSCP-") as tmp:
                        file = Path(tmp) / "WinSCP-Setup.exe"
                        with file.open("wb") as output:
                            self.verify_delivery(mirror, recipe.sha256, output=output, hosts={"cdn.winscp.net"})
                        delivery.validate_winscp(file, recipe.sha256, powershell, install=False)
                        record["attempts"].append({"stage": "공식 대체 파일", "result": "동일 SHA-256 및 게시자 서명 확인"})
                        if verify_only:
                            record.update(status="파일 검증 완료", route="WinSCP 공식 CDN", message="공식 대체 파일을 검증했습니다.")
                            return None
                        observed = self.installed_version(package)
                        if not same_version(observed, record["observed_before"]):
                            raise delivery.DeliveryError("설치 상태가 검사 이후 바뀌었습니다. 다시 검사하세요.")
                        if not self.can_apply_now(record):
                            return None
                        record["route"] = "WinSCP 공식 CDN"
                        exit_code = delivery.validate_winscp(file, recipe.sha256, powershell, install=True)
                        return CommandResult([], exit_code, f"WinSCP 설치 관리자 종료 코드 {exit_code}")
            except (delivery.DeliveryError, BackendError, OSError, ValueError) as exc:
                if record.get("route"):
                    raise
                if isinstance(exc, delivery.IntegrityError):
                    category = "무결성"
                reason += " / 대체 경로 확인 결과 · " + str(exc)
        action = {"전송": "배포 서버가 요청을 제한하거나 일시적으로 응답하지 않습니다. 잠시 뒤 다시 시도하세요.",
                  "공간 부족": "임시 폴더가 있는 드라이브의 공간을 확보한 뒤 다시 시도하세요.",
                  "무결성": "이 파일은 차단했습니다. 배포 정보가 바뀌면 다음 검사에서 다시 확인합니다."}.get(category, "배포 정보가 바뀐 뒤 다시 검사하세요.")
        record.update(status="설치 보류", category=category, message=reason,
                      failure={"reason": reason, "action": action,
                               "stage": "설치 전 파일 확인", "evidence": "", "code": None})
        return None

    @staticmethod
    def file_key(package):
        return package["id"].casefold() + "@" + package["latest"]

    def block_file(self, package, recipe):
        """Remember a file whose SHA-256 did not match, so it is not fetched again until the catalog changes."""
        blocked = self.store.read("blocked-files", {}) or {}
        blocked[self.file_key(package)] = {"sha256": recipe.sha256, "url": recipe.url, "time": now()}
        self.store.write("blocked-files", blocked)

    def blocked_file(self, package, recipe, history):
        blocked = self.store.read("blocked-files", {}) or {}
        entry = blocked.get(self.file_key(package))
        if not isinstance(entry, dict):
            return None
        if entry.get("sha256") == recipe.sha256:
            return entry
        blocked.pop(self.file_key(package))
        self.store.write("blocked-files", blocked)
        history.append({"stage": "차단 파일 재평가", "result": "카탈로그의 SHA-256이 바뀌어 다시 확인"})
        return None

    def run_upgrade(self, package, args, output_path, record, *, verify_only=False):
        """Resolve a compatible installer and recover once from pre-launch errors."""
        history = record.setdefault("attempts", [])
        preflight = output_path.with_name(output_path.stem + "-preflight.txt")
        recipe, code = self.resolve_recipe(package, preflight)
        history.append({"stage": "호환성·주소", "result": f"0x{code:08X}" if code else ("확인" if recipe else "정보 없음")})
        if recipe is None and (not code or code in policy.SOURCE_STALE or code == 0x8A150001):
            updated = self.refresh_source()
            if updated:
                recipe, code = self.resolve_recipe(package, preflight.with_name(output_path.stem + "-refreshed.txt"))
            history.append({"stage": "카탈로그 갱신", "result": "갱신 후 재확인" if updated else "갱신 미완료"})
        if recipe is None:
            reason = error_hint(code) if code else "WinGet이 설치 파일 주소와 해시를 제공하지 않았거나 응답 형식을 읽지 못했습니다."
            record.update(status="설치 보류", code=f"0x{code:08X}" if code else None, message=reason,
                          category=policy.category(code) if code else "배포 주소")
            return None

        blocked = self.blocked_file(package, recipe, history)
        if blocked:
            reason = (f"이 버전의 설치 파일은 {friendly(blocked.get('time'))}에 SHA-256이 카탈로그와 달라 차단했습니다. "
                      "카탈로그의 해시가 바뀌면 다음 검사에서 다시 확인합니다.")
            history.append({"stage": "차단 파일", "result": "같은 SHA-256 · 다시 받지 않음"})
            record.update(status="설치 보류", category="무결성", message=reason,
                          failure={"reason": reason, "action": "배포 정보가 바뀔 때까지 기다리거나 제조사 공식 경로를 확인하세요.",
                                   "stage": "설치 전 파일 확인", "evidence": blocked.get("url", ""), "code": None})
            return None

        recipe = self.check_delivery(package, recipe, record, output_path, preflight, verify_only)
        if recipe is None or isinstance(recipe, CommandResult):
            return recipe
        if verify_only:
            record.update(status="파일 검증 완료", message="이 PC용 후보의 전체 파일이 카탈로그 SHA-256과 일치합니다.")
            return None

        installed = self.installed_version(package)
        if not same_version(installed, record["observed_before"]):
            record.update(status="설치 보류", category="설치 상태",
                          message="파일 검증 중 기존 설치 상태가 바뀌었습니다. 다시 검사하세요.")
            return None

        if not self.can_apply_now(record):
            return None

        result = self.execute(args, timeout=None, log_file=output_path)
        history.append({"stage": "WinGet 적용", "result": f"0x{result.unsigned:08X}"})
        code = result.unsigned
        if code in policy.INTEGRITY:
            self.block_file(package, recipe)
        recovery_errors = policy.SOURCE_STALE | policy.ENDPOINT | policy.TRANSIENT | {0x8A150008}
        if code not in recovery_errors:
            return result
        try:
            latest, lookup_code = self.resolve_recipe(package, preflight.with_name(output_path.stem + "-refreshed.txt")) if self.refresh_source() else (None, 0)
            retry = policy.can_retry(code, recipe, latest)
            history.append({"stage": "같은 버전 재조회",
                            "result": "복구 재시도" if retry else f"재시도 보류 · 0x{lookup_code:08X}"})
            if not retry:
                return result
            delivery.with_retry(lambda: self.probe_delivery(latest.url), sleep=self.sleep)
            installed = self.installed_version(package)
            if same_version(installed, package["latest"]):
                history.append({"stage": "재시도 전 설치 확인", "result": "대상 버전 확인"})
                return CommandResult([], 0, result.output)
            if not same_version(installed, record["observed_before"]):
                history.append({"stage": "재시도 전 설치 확인", "result": "설치 상태 변경 또는 미확인"})
                return result
            if not self.can_apply_now(record):
                return None
            second = self.execute(args, timeout=None, log_file=output_path.with_name(output_path.stem + "-retry.txt"))
            history.append({"stage": "WinGet 복구 시도", "result": f"0x{second.unsigned:08X}"})
            return CommandResult([], second.code, result.output + "\n\n복구 시도 응답\n" + second.output)
        except (OSError, BackendError, delivery.DeliveryError) as exc:
            history.append({"stage": "복구 중단", "result": str(exc)})
            return result

    @staticmethod
    def validate(package):
        if package.get("source") == hwinfo.SOURCE and package.get("id") == hwinfo.PACKAGE and hwinfo.version_key(package.get("latest")):
            return
        if not PACKAGE_ID.fullmatch(str(package.get("id", ""))) or package.get("source") != "winget":
            raise BackendError("정확한 패키지 ID와 지원 원본을 확인하지 못했습니다.")
        version = package.get("latest", "")
        if not version or len(version) > 150 or any(ch in version for ch in "\r\n\x00") or "…" in version:
            raise BackendError("설치 대상 버전이 올바르지 않습니다.")

    def details(self, package):
        self.validate(package)
        if package["id"].casefold() == "anaconda.miniconda3":
            return ("Miniconda는 Python과 Conda 환경을 관리하는 배포판입니다.\n"
                    "Conda 자체 업데이트 경로에서 기존 base 환경의 변경 내용을 먼저 확인하세요.\n"
                    "미리보기 명령 · conda update --name base conda --dry-run\n\n"
                    "https://docs.conda.io/projects/conda/en/stable/user-guide/tasks/manage-conda.html")
        if package["source"] == hwinfo.SOURCE:
            return (f"HWiNFO {package['latest']} · REALiX, s.r.o.\nWindows 64비트 설치판\n"
                    "제조사가 안내한 SAC 미러에서 선택한 버전을 받고 Windows 코드 서명, 제품명, 버전을 확인합니다.\n"
                    "개인 비상업용 무료 · 상업용은 제조사 라이선스 적용\n\n"
                    "https://www.hwinfo.com/download/\nhttps://www.hwinfo.com/licenses/\n" + hwinfo.urls(package["latest"])[0])
        result = self.execute(["show", "--id", package["id"], "--exact", "--version", package["latest"],
                               "--source", "winget", "--accept-source-agreements", "--disable-interactivity"])
        if result.code:
            raise BackendError(error_hint(result.code) + "\n" + result.output[-1500:])
        return result.output

    def installed_rows(self, package_id):
        """Every installation WinGet reports for this exact ID, or None if the query failed."""
        result = self.execute(["list", "--id", package_id, "--exact", "--source", "winget",
                               "--accept-source-agreements", "--disable-interactivity"])
        if result.code:
            return None
        return [p for p in parse_table(result.output, require_available=False)
                if p["id"].casefold() == package_id.casefold()]

    @staticmethod
    def pick_installed(rows, package):
        """The selected installation's version. Several rows are told apart by displayed name."""
        if not rows:
            return ""
        if len(rows) == 1:
            return rows[0]["current"]
        named = [r for r in rows if r["name"] == package.get("name")]
        if len(named) > 1:
            # Side-by-side versions often share one name; the scanned version tells them apart.
            named = [r for r in named if same_version(r["current"], package.get("current", ""))]
        return named[0]["current"] if len(named) == 1 else ""

    def installed_state(self, package):
        if isinstance(package, str):
            package = {"id": package}
        if package["id"].casefold() == hwinfo.PACKAGE.casefold():
            current = hwinfo.installed_version()
            if current:
                return current, []
        rows = self.installed_rows(package["id"]) or []
        return self.pick_installed(rows, package), rows

    def installed_version(self, package):
        return self.installed_state(package)[0]

    def target_flags(self, package, rows, record):
        """Options that make WinGet act on the selected installation only, or None to hold."""
        def hold(message):
            record.update(status="설치 보류", category="설치본 구분", message=message)
            return None
        targets = [r for r in rows if r["name"] == package.get("name") and same_version(r["current"], package.get("current", ""))]
        if len(targets) != 1:
            return hold(f"같은 ID({package['id']})의 설치본 {len(rows)}개 중 선택한 '{package.get('name')}' "
                        f"{package.get('current')}을(를) 하나로 다시 찾지 못했습니다. 전체 검사 후 다시 선택하세요.")
        others = [r for r in rows if r is not targets[0]]
        record["siblings_before"] = [[r["name"], r["current"]] for r in others]
        try:
            entries = self.registry()
        except OSError:
            entries = []
        target = installs.match(targets[0], entries, same_version)
        matched = [installs.match(r, entries, same_version) for r in others]
        listing = ", ".join(r["name"] if r["current"] in r["name"] else f"{r['name']} {r['current']}" for r in rows)
        if len(target) != 1 or any(len(m) != 1 for m in matched):
            return hold(f"같은 ID의 설치본 {len(rows)}개({listing})를 Windows 설치 목록에서 하나씩 구분하지 못했습니다. "
                        "다른 설치본이 바뀔 수 있어 보류했습니다.")
        record["installation"] = installs.describe(target[0])
        record["product_code"] = target[0]["product_code"]
        flags = installs.narrowing_flags(target[0], [m[0] for m in matched])
        if flags is None:
            _, link_title, link = support.program_support(package.get("name"))
            impact = insight.environment_impact(package["id"])
            action = (f"{link_title}({link})에서 새 버전을 기존 버전 옆에 설치할 수 있습니다." if link
                      else "제조사 설치기에서 병행 설치 또는 갱신 방식을 확인하세요.")
            message = (f"같은 ID의 설치본 {len(rows)}개({listing})가 같은 아키텍처와 설치 범위에 있어, WinGet 명령으로 "
                       f"선택한 설치본({installs.describe(target[0])})만 지정할 수 없습니다. 다른 설치본이 바뀔 수 있어 보류했습니다. "
                       + action)
            hold(message + ("\n" + "\n".join(impact) if impact else ""))
            record["failure"] = {"reason": message, "action": action, "stage": "설치본 구분",
                                 "evidence": "\n".join(impact), "code": None}
            return None
        return flags

    def read_registry(self):
        try:
            return self.registry()
        except OSError:
            return []

    def remember_location(self, package, before, record):
        """Keep where a single installation lives, to notice an update that moved it."""
        matched = installs.match({"name": package.get("name"), "current": before}, self.read_registry(), same_version)
        if len(matched) != 1:
            return
        record["installation"] = installs.describe(matched[0])
        record["product_code"] = matched[0]["product_code"]
        if matched[0]["location"]:
            record["location_before"] = matched[0]["location"]

    def location_change(self, package, record):
        """A short warning when the installation folder changed during the update, else ''."""
        before = record.get("location_before")
        if not before:
            return ""
        entries = self.read_registry()
        same_code = [e for e in entries if e["product_code"] == record.get("product_code")]
        candidates = same_code or [e for e in entries if installs.same_name(package.get("name"), e["name"])
                                   and same_version(e["version"], package["latest"])]
        if len(candidates) != 1 or not candidates[0]["location"]:
            return ""
        after = candidates[0]["location"]
        record["location_after"] = after
        def normal(path):
            return path.replace("/", "\\").rstrip("\\").casefold()
        if normal(after) == normal(before):
            return ""
        return f"설치 위치가 바뀌었습니다: {before} → {after}. 설치 옵션이 기본값으로 돌아갔는지 확인하세요."

    def siblings_changed(self, record, rows):
        """Installations the user did not select that disappeared or changed version."""
        present = {(r["name"], r["current"]) for r in rows}
        return [f"{name} {version}" for name, version in record.get("siblings_before", [])
                if (name, version) not in present]

    def install(self, package, *, verify_only=False):
        self.validate(package)
        token = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        stem = re.sub(r"[^A-Za-z0-9_.-]", "_", package["id"])
        output_path = self.store.root / "logs" / f"{token}-{stem}-command.txt"
        installer_path = self.store.root / "logs" / f"{token}-{stem}-installer.log"
        record = {**package, "time": now(), "app_version": VERSION, "status": "설치 중", "after": "", "code": None,
                  "message": "", "log": output_path.name}
        args = ["upgrade", "--id", package["id"], "--exact", "--version", package["latest"],
                "--source", "winget", "--accept-source-agreements", "--accept-package-agreements",
                "--disable-interactivity", "--log", str(installer_path)]
        try:
            self.store.write("active-install", record)
            before, rows = self.installed_state(package)
            if same_version(before, package["latest"]):
                record.update(status="이미 설치됨", after=before, message="대상 버전이 이미 설치되어 있습니다.")
                return record
            # Never kill an installer on an arbitrary timeout. The user can stop
            # the remaining queue without terminating the active installation.
            direct = package["source"] == hwinfo.SOURCE
            is_hwinfo = package["id"].casefold() == hwinfo.PACKAGE.casefold()
            if package["id"].casefold() == "anaconda.miniconda3":
                record.update(status="제조사 방식 필요", category="업데이트 방식",
                              message="Miniconda는 WinGet에서 기존 설치 업그레이드를 지원하지 않습니다. Conda 자체 업데이트 경로에서 base 환경의 변경 사항을 먼저 확인하세요.")
                return record
            if is_hwinfo and hwinfo.version_key(before) and hwinfo.version_key(before) > hwinfo.version_key(package["latest"]):
                record.update(status="이미 설치됨", after=before, message="선택한 버전보다 새 버전이 이미 설치되어 있습니다.")
                return record
            record["observed_before"] = before
            if not direct and not verify_only and len(rows) > 1:
                flags = self.target_flags(package, rows, record)
                if flags is None:
                    return record
                args = args + flags
            elif not direct and not verify_only:
                self.remember_location(package, before, record)
            if not direct and (not before or not same_version(before, package.get("current", ""))):
                record.update(status="설치 보류", category="설치 상태",
                              message="설치된 버전이 검사 당시와 다르거나 확인되지 않았습니다. 전체 검사로 대상을 다시 확인하세요.")
                return record
            result = None if direct else self.run_upgrade(package, args, output_path, record, verify_only=verify_only)
            if direct or (is_hwinfo and ((result is not None and result.unsigned in policy.ENDPOINT)
                                         or (result is None and record.get("category") == "배포 주소"))):
                def log_route(line):
                    with output_path.open("a", encoding="utf-8") as output:
                        output.write("\n" + line + "\n")
                record["route"] = hwinfo.SOURCE
                previous_code = result.unsigned if result is not None else None
                if previous_code:
                    record["winget_code"] = f"0x{previous_code:08X}"
                try:
                    current = hwinfo.installed_version()
                    if not hwinfo.version_key(current):
                        raise BackendError("기존 HWiNFO 64 설치를 확인할 수 없습니다. 전체 검사를 다시 실행하세요.")
                    if hwinfo.version_key(current) >= hwinfo.version_key(package["latest"]):
                        record.update(status="이미 설치됨", after=current, message="선택한 버전 이상이 설치되어 있습니다.")
                        return record
                    if not verify_only and not self.can_apply_now(record):
                        return record
                    exit_code = hwinfo.apply_update(package["latest"], powershell, log_route, install=not verify_only)
                    if verify_only:
                        record.update(status="파일 검증 완료", message="공식 설치기의 제품명, 버전, SHA-256 및 게시자 서명을 확인했습니다.")
                        record.pop("failure", None)
                        return record
                    result = CommandResult([], exit_code, f"HWiNFO 공식 설치기 종료 코드 {exit_code}")
                    record.pop("failure", None)
                    record.pop("category", None)
                except (OSError, RuntimeError, ValueError) as exc:
                    log_route(str(exc))
                    record["failure"] = dict(reason=str(exc), action="전체 검사 후 현재 제공되는 버전을 선택하세요.",
                                             stage="HWiNFO 공식 배포 경로", code=record.get("winget_code", "공식 설치 경로"),
                                             evidence=log_tail(output_path, 4500))
                    raise
            if result is None:
                return record
            record["code"] = f"0x{result.unsigned:08X}"
            if result.unsigned in REBOOT_FINISH:
                record.update(status="재부팅 필요", message="설치를 완료하려면 Windows를 다시 시작해야 합니다.")
            elif result.unsigned in REBOOT_BLOCKED:
                record.update(status="재부팅 후 확인 필요", message="재부팅이 필요합니다. 남은 설치를 중단했습니다.")
            elif result.code:
                response = result.output
                evidence = installer_evidence(installer_path)
                if evidence:
                    response += "\n\n설치 상세 응답:\n" + evidence
                details = failure_details(result.code, response, package)
                category = policy.category(result.unsigned)
                status = "실패"
                if category in ("카탈로그", "배포 주소", "전송", "호환성", "취소", "권한", "사용 중", "공간 부족", "무결성"):
                    status = "설치 보류" if category != "취소" else "취소됨"
                record.update(status=status, category=category, message=details["reason"], failure=details)
            else:
                after_rows = None
                try:
                    record["after"], after_rows = self.installed_state(package)
                    if record.get("siblings_before") and not same_version(record["after"], package["latest"]):
                        # The selected row's name can change with its version (side-by-side products).
                        if any(same_version(r["current"], package["latest"]) for r in after_rows):
                            record["after"] = package["latest"]
                    if package["id"].casefold().startswith("microsoft.dotnet.sdk.") and not same_version(record["after"], package["latest"]):
                        dotnet = shutil.which("dotnet")
                        if dotnet:
                            sdks = run_command([dotnet, "--list-sdks"], timeout=25)
                            if not sdks.code and any(line.startswith(package["latest"] + " [") for line in sdks.output.splitlines()):
                                record["after"] = package["latest"]
                except Exception:
                    self.store.log.exception("Post-install version check failed")
                changed = self.siblings_changed(record, after_rows) if after_rows is not None else []
                if changed:
                    record.update(status="설치 후 확인 필요", category="설치본 구분",
                                  message="선택하지 않은 설치본이 바뀌었거나 사라졌습니다: " + ", ".join(changed))
                elif same_version(record["after"], package["latest"]):
                    record.update(status="성공", message=(record["route"] + " · " if record.get("route") else "") +
                                  "선택한 버전의 설치를 확인했습니다.")
                    moved = self.location_change(package, record)
                    if moved:
                        record["message"] += " " + moved
                elif package["id"].casefold() == "logitech.optionsplus" and numeric_newer(record["after"], package["latest"]):
                    record.update(status="성공", message="Logi 자체 설치기가 선택 버전보다 새 버전을 설치했습니다. 적용 버전을 확인했습니다.")
                else:
                    record.update(status="설치 후 확인 필요", message="설치 명령은 완료됐지만 대상 버전을 확인하지 못했습니다. 재부팅 후 다시 검사하세요.")
        except Exception as exc:
            self.store.log.exception("Installation failed: %s", package["id"])
            record.update(status="실패", message=str(exc))
        finally:
            self.store.history(record)
            self.store.write("active-install", {})
        return record


def notify_token(row):
    return row_key(row).casefold() + "@" + str(row["latest"])


def skipped_version(row, settings):
    return settings.get("skipped", {}).get(row_key(row).casefold()) == row["latest"]


def snooze_until(row, settings):
    try:
        return local_time(settings.get("snoozed", {})[notify_token(row)])
    except (KeyError, ValueError, TypeError):
        return None


def notification_delta(rows, settings, at=None):
    """New offers to announce once, and the remembered tokens.

    A token stays remembered after the offer disappears, so an item that drops
    out of one scan and returns is not announced again. A skipped version and
    an item installed earlier are never announced; a snoozed one is announced
    once when its time passes.
    """
    at = at or datetime.now()
    ignored = {x.casefold() for x in settings["ignored"]}
    notified = list(settings["notified"])
    seen = set(notified)
    fresh = []
    for row in rows:
        if row["id"].casefold() in ignored or skipped_version(row, settings) or row.get("reappeared"):
            continue
        token = notify_token(row)
        until = snooze_until(row, settings)
        if until is not None:
            if until <= at:
                fresh.append(row)
        elif token not in seen:
            fresh.append(row)
        if token not in seen:
            notified.append(token)
            seen.add(token)
    return fresh, notified[-1000:]


def active_snoozes(settings, at=None):
    at = at or datetime.now()
    result = {}
    for token, value in settings.get("snoozed", {}).items():
        try:
            if local_time(value) > at:
                result[token] = value
        except (ValueError, TypeError):
            pass
    return result


def official_links(inv):
    """Explicit official destinations only. No scraped download URL execution."""
    links = []
    for gpu in inv.get("gpus", []):
        name = str(gpu.get("Name") or "")
        lower = name.lower()
        if "nvidia" in lower:
            url, title = "https://www.nvidia.com/en-us/software/nvidia-app/", "NVIDIA App / 드라이버"
        elif "intel" in lower:
            url, title = "https://www.intel.com/content/www/us/en/support/detect.html", "Intel 드라이버 및 지원 도우미"
        elif any(x in lower for x in ("amd", "radeon")):
            url, title = "https://www.amd.com/en/support/download/drivers.html", "AMD 공식 드라이버"
        else:
            continue
        links.append({"device": name, "current": gpu.get("DriverVersion") or "확인 불가", "title": title,
                      "url": url, "note": "호환 최신 버전은 공식 도구에서 확인"})
    cpu_text = " ".join(str(c.get("Manufacturer") or "") + " " + str(c.get("Name") or "") for c in inv.get("cpu", []))
    if "intel" in cpu_text.lower():
        links.append({"device": "Intel 칩셋 / Wi-Fi / Bluetooth", "current": "아래 장치 목록 참고",
                      "title": "Intel 공식 지원", "url": "https://www.intel.com/content/www/us/en/support/detect.html",
                      "note": "PC 제조사 전용 드라이버 우선 확인"})
    elif "amd" in cpu_text.lower():
        links.append({"device": "AMD 칩셋", "current": "설치 프로그램 목록 참고", "title": "AMD 공식 지원",
                      "url": "https://www.amd.com/en/support/download/drivers.html", "note": "정확한 칩셋 모델 확인 필요"})
    vendor_urls = [("lenovo", "https://support.lenovo.com/"), ("dell", "https://www.dell.com/support/home/"),
                   ("hewlett", "https://support.hp.com/"), ("hp", "https://support.hp.com/"),
                   ("samsung", "https://www.samsung.com/sec/support/"), ("lg electronics", "https://www.lge.co.kr/support"),
                   ("asustek", "https://www.asus.com/support/"), ("asus", "https://www.asus.com/support/"),
                   ("micro-star", "https://www.msi.com/support"), ("msi", "https://www.msi.com/support"),
                   ("gigabyte", "https://www.gigabyte.com/Support"), ("asrock", "https://www.asrock.com/support/"),
                   ("acer", "https://www.acer.com/support")]
    comp = inv.get("computer") or {}
    devices = [(comp.get("Manufacturer", ""), comp.get("Model", ""), "PC 제조사 지원")]
    devices += [(b.get("Manufacturer", ""), b.get("Product", ""), "메인보드 / BIOS 지원") for b in inv.get("board", [])]
    for manufacturer, model, title in devices:
        for keyword, url in vendor_urls:
            if keyword in str(manufacturer).lower():
                item = {"device": f"{manufacturer} {model}", "current": "장치 목록 / BIOS 정보 참고", "title": title,
                        "url": url, "note": "모델·보드 리비전 확인 / BIOS 자동 설치 안 함"}
                if not any(x["device"] == item["device"] and x["url"] == url for x in links):
                    links.append(item)
                break
    storage_urls = {"samsung": "https://semiconductor.samsung.com/consumer-storage/magician/",
                    "wdc": "https://support-en.wd.com/", "wd ": "https://support-en.wd.com/",
                    "sandisk": "https://support-en.sandisk.com/", "seagate": "https://www.seagate.com/support/downloads/",
                    "kingston": "https://www.kingston.com/en/support/technical/ssdmanager",
                    "crucial": "https://www.crucial.com/support/storage-executive",
                    "toshiba": "https://storage.toshiba.com/consumer-hdd/support"}
    for disk in inv.get("disks", []):
        model = str(disk.get("Model") or "").strip()
        vendor = next((vendor for vendor in storage_urls if model.casefold().startswith(vendor)), None)
        if vendor:
            links.append({"device": model, "current": disk.get("FirmwareRevision") or "확인 불가",
                          "title": "저장장치 제조사 지원", "url": storage_urls[vendor],
                          "note": "디스크 모델·OEM 여부·펌웨어를 제조사 도구에서 확인"})
    return links


def redact(text):
    replacements = [(str(Path.home()), "%USERPROFILE%"), (str(Path.home()).replace("\\", "/"), "%USERPROFILE%")]
    for key in ("LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
        if os.environ.get(key):
            replacements.append((os.environ[key], "%" + key + "%"))
    for raw, replacement in sorted(replacements, key=lambda x: len(x[0]), reverse=True):
        if raw:
            # Match both JSON-escaped and ordinary Windows paths.
            text = re.sub(re.escape(raw.replace("\\", "\\\\")), lambda m: replacement, text, flags=re.I)
            text = re.sub(re.escape(raw), lambda m: replacement, text, flags=re.I)
    username = os.environ.get("USERNAME", "")
    if username:
        text = re.sub(r"(?i)\b" + re.escape(username) + r"\b", "<사용자>", text)
    text = re.sub(r"(?i)[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "<이메일>", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<주소 또는 버전>", text)
    return text


def diagnostic_files(store):
    # Exclude the full software inventory and hardware identifiers by default.
    scan = store.read("scan", {}) or {}
    summary = {k: scan.get(k) for k in ("time", "software_time", "software_error", "inventory_error")}
    inv = scan.get("inventory") or {}
    summary["system"] = {"os": inv.get("os", []), "cpu": inv.get("cpu", []), "board": inv.get("board", [])}
    files = {"summary.json": json.dumps({"app_version": VERSION, **summary}, ensure_ascii=False, indent=2),
             "history.json": json.dumps(store.read("history", []), ensure_ascii=False, indent=2),
             "settings.json": json.dumps(store.settings(), ensure_ascii=False, indent=2)}
    counts = {}
    for item in store.read("history", []):
        cause = item.get("category")
        if cause:
            counts[cause] = counts.get(cause, 0) + 1
    files["recovery-summary.json"] = json.dumps(counts, ensure_ascii=False, indent=2)
    files["metrics.json"] = json.dumps(insight.metrics(store.read("history", []), scan.get("updates", [])),
                                       ensure_ascii=False, indent=2)
    root = store.root / "logs"
    recent = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in (".txt", ".log")]
    for path in sorted(recent, key=lambda p: p.stat().st_mtime, reverse=True)[:12]:
        files["logs/" + path.relative_to(root).as_posix()] = log_tail(path, 400_000)
    return {name: redact(content) for name, content in files.items()}


def export_diagnostics(store, destination, files=None):
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in (files if files is not None else diagnostic_files(store)).items():
            z.writestr(name, content.encode("utf-8"))


def demo_scan():
    return {"time": now(), "software_time": now(), "software_error": "", "inventory_error": "",
            "updates": [{"name": n, "id": i, "current": c, "latest": v, "source": "winget"} for n, i, c, v in
                        [("반디집", "Bandisoft.Bandizip", "예시 A", "예시 B"),
                         ("7-Zip", "7zip.7zip", "예시 A", "예시 B"),
                         ("Visual Studio Code", "Microsoft.VisualStudioCode", "예시 A", "예시 B")]],
            "inventory": {"computer": {"Manufacturer": "예시 PC", "Model": "미리보기", "MemoryBytes": 34359738368},
                          "os": [{"Caption": "Windows 11 · 예시 데이터", "Version": "미리보기", "OSArchitecture": "64비트"}],
                          "cpu": [{"Name": "Intel CPU · 예시", "Manufacturer": "Intel"}],
                          "board": [{"Manufacturer": "ASUS", "Product": "예시 메인보드"}],
                          "bios": [{"SMBIOSBIOSVersion": "예시"}],
                          "gpus": [{"Name": "NVIDIA GPU · 예시", "DriverVersion": "예시"}],
                          "drivers": [], "programs": [], "disks": [], "warnings": []}}
