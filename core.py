"""PC Update Manager backend. No installation or scan occurs on import."""
from __future__ import annotations

import json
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
from datetime import datetime
from dataclasses import asdict, dataclass

VERSION = "1.1.0"
APP_NAME = "PC Update Manager"
DEFAULTS = {"background": True, "notifications": True, "interval_minutes": 360,
            "close_to_tray": True, "check_on_launch": True, "ignored": [], "notified": []}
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


class Store:
    def __init__(self, root=None):
        self.root = Path(root or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PCUpdateManager")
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
        for key in ("background", "notifications", "close_to_tray", "check_on_launch"):
            if not isinstance(result[key], bool):
                result[key] = DEFAULTS[key]
        try:
            result["interval_minutes"] = max(30, min(10080, int(result["interval_minutes"])))
        except (ValueError, TypeError):
            result["interval_minutes"] = 360
        for key in ("ignored", "notified"):
            result[key] = [x for x in result[key] if isinstance(x, str)] if isinstance(result[key], list) else []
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
$disks = @(Read-Cim 'Win32_DiskDrive') | Select-Object Model,Size,InterfaceType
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
    programs=@($programs | Sort-Object Name,Version -Unique);warnings=@($warnings)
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


def parse_table(text, require_available=True):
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
            spans = list(HEADER_LABEL.finditer(header))
            if len(spans) < (4 if require_available else 3):
                spans = list(re.finditer(r"\S(?:.*?\S)?(?=\s{2,}|$)", header))
            if len(spans) >= (4 if require_available else 3):
                starts = [display_width(header[:s.start()]) for s in spans]
                tables.append((index + 1, starts))
    if not tables:
        raise BackendError("WinGet 목록 형식을 인식하지 못했습니다. 검사 실패로 기록했습니다.")
    rows, seen = [], set()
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
                    raise BackendError("WinGet 항목을 정확히 읽지 못했습니다: " + line[:200])
                continue
            if any(x in values[1] for x in ("…", "...")):
                raise BackendError("WinGet 패키지 ID가 잘렸습니다.")
            if require_available and (len(values) < 4 or not values[3]):
                raise BackendError("업데이트할 버전을 읽지 못했습니다: " + values[1])
            key = values[1].casefold()
            if key in seen:
                continue
            seen.add(key)
            rows.append({"name": values[0], "id": values[1], "current": values[2],
                         "latest": values[3] if require_available else "", "source": "winget"})
    return rows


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
    reason = error_hint(number)
    action = "작업을 저장하고 관련 프로그램을 닫은 뒤 다시 검사·시도하세요. 계속 실패하면 아래 설치 응답을 지원 담당자에게 전달하세요."
    if number in (0x80070020, 0x80070021, 0x8A150101, 0x8A150103):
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
    elif number == 1603 or number == 0x80070643:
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
            output = path.read_text(encoding="utf-8-sig", errors="replace")[-24000:]
        except OSError:
            pass
    details = failure_details(record.get("code"), output, record)
    if not record.get("code") and record.get("message"):
        details["reason"] = record["message"]
    return details


def failure_text(details):
    return (f"실패 이유: {details['reason']}\n\n실패 단계: {details['stage']}\n"
            f"해결 방법: {details['action']}\n\n오류 코드: {details['code']}\n\n"
            f"설치 프로그램 응답:\n{details['evidence']}")


class Winget:
    def __init__(self, store, runner=run_command, executable=None):
        self.store, self.runner = store, runner
        self.executable = executable or shutil.which("winget")

    def execute(self, args, timeout=180, log_file=None):
        if not self.executable:
            raise BackendError("WinGet을 찾지 못했습니다. Microsoft Store에서 '앱 설치 관리자'를 설치하거나 업데이트하세요.")
        try:
            return self.runner([self.executable] + args, timeout=timeout, log_file=log_file)
        except OSError as exc:
            raise BackendError("WinGet을 실행할 수 없습니다. 앱 설치 관리자와 Windows 앱 실행 별칭을 확인하세요. " + str(exc)) from exc

    def scan(self):
        path = self.store.root / "logs" / "last-scan.txt"
        result = self.execute(["upgrade", "--source", "winget", "--accept-source-agreements", "--disable-interactivity"], log_file=path)
        if result.unsigned == NO_UPDATE:
            return []
        if result.code:
            raise BackendError(error_hint(result.code) + "\n" + result.output[-1000:])
        return parse_table(result.output)

    @staticmethod
    def validate(package):
        if not PACKAGE_ID.fullmatch(str(package.get("id", ""))) or package.get("source") != "winget":
            raise BackendError("정확한 패키지 ID와 지원 원본을 확인하지 못했습니다.")
        version = package.get("latest", "")
        if not version or len(version) > 150 or any(ch in version for ch in "\r\n\x00") or "…" in version:
            raise BackendError("설치 대상 버전이 올바르지 않습니다.")

    def details(self, package):
        self.validate(package)
        result = self.execute(["show", "--id", package["id"], "--exact", "--version", package["latest"],
                               "--source", "winget", "--accept-source-agreements", "--disable-interactivity"])
        if result.code:
            raise BackendError(error_hint(result.code) + "\n" + result.output[-1500:])
        return result.output

    def installed_version(self, package_id):
        result = self.execute(["list", "--id", package_id, "--exact", "--source", "winget",
                               "--accept-source-agreements", "--disable-interactivity"])
        if result.code:
            return ""
        matches = [p["current"] for p in parse_table(result.output, require_available=False)
                   if p["id"].casefold() == package_id.casefold()]
        return matches[0] if len(matches) == 1 else ""

    def install(self, package):
        self.validate(package)
        token = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        stem = re.sub(r"[^A-Za-z0-9_.-]", "_", package["id"])
        output_path = self.store.root / "logs" / f"{token}-{stem}-command.txt"
        installer_path = self.store.root / "logs" / f"{token}-{stem}-installer.log"
        record = {**package, "time": now(), "status": "설치 중", "after": "", "code": None,
                  "message": "", "log": output_path.name}
        args = ["upgrade", "--id", package["id"], "--exact", "--version", package["latest"],
                "--source", "winget", "--accept-source-agreements", "--accept-package-agreements",
                "--disable-interactivity", "--log", str(installer_path)]
        try:
            self.store.write("active-install", record)
            # Never kill an installer on an arbitrary timeout. The user can stop
            # the remaining queue without terminating the active installation.
            result = self.execute(args, timeout=None, log_file=output_path)
            record["code"] = f"0x{result.unsigned:08X}"
            if result.unsigned in REBOOT_FINISH:
                record.update(status="재부팅 필요", message="설치를 완료하려면 Windows를 다시 시작해야 합니다.")
            elif result.unsigned in REBOOT_BLOCKED:
                record.update(status="재부팅 후 확인 필요", message="재부팅이 필요합니다. 남은 설치를 중단했습니다.")
            elif result.code:
                response = result.output
                try:
                    raw = installer_path.read_bytes()
                    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                    extended = raw.decode(encoding, errors="replace")
                    errors = [line for line in extended.splitlines() if re.search(r"(?i)error|failed|failure|exception|오류|실패", line)]
                    if errors:
                        response += "\n\n설치 상세 응답:\n" + "\n".join(errors[-12:])[-3500:]
                except OSError:
                    pass
                details = failure_details(result.code, response, package)
                record.update(status="실패", message=details["reason"], failure=details)
            else:
                try:
                    record["after"] = self.installed_version(package["id"])
                except Exception:
                    self.store.log.exception("Post-install version check failed")
                if record["after"] == package["latest"]:
                    record.update(status="성공", message="선택한 버전의 설치를 확인했습니다.")
                else:
                    record.update(status="설치 후 확인 필요", message="설치 명령은 완료됐지만 대상 버전을 확인하지 못했습니다. 재부팅 후 다시 검사하세요.")
        except Exception as exc:
            self.store.log.exception("Installation failed: %s", package["id"])
            record.update(status="실패", message=str(exc))
        self.store.history(record)
        self.store.write("active-install", {})
        return record


def notification_delta(rows, settings):
    active = [p for p in rows if p["id"].casefold() not in {x.casefold() for x in settings["ignored"]}]
    tokens = [p["id"].casefold() + "@" + p["latest"] for p in active]
    fresh = [p for p, token in zip(active, tokens) if token not in settings["notified"]]
    return fresh, tokens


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
    for path in sorted((store.root / "logs").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:12]:
        if path.is_file() and path.suffix in (".txt", ".log"):
            files["logs/" + path.name] = path.read_text(encoding="utf-8", errors="replace")[-400_000:]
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
