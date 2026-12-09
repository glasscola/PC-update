"""What an offer is, who updates it, what changes, and driver changes between scans.

Pure functions over scan rows and stored JSON. No network or system changes.
"""
from datetime import datetime
import os
from pathlib import Path
import re

import hwinfo

# Apps that normally update themselves. WinGet can still apply the same version.
SELF_UPDATING = (
    "google.chrome", "mozilla.firefox", "discord.discord", "valve.steam", "zoom.zoom", "notion.notion",
    "microsoft.teams", "naver.whale", "ollama.ollama", "github.githubdesktop", "elgato.streamdeck",
    "microsoft.visualstudiocode", "microsoft.visualstudio.", "spotify.spotify", "slacktechnologies.slack",
    "brave.brave", "opera.opera", "obsproject.obsstudio", "nvidia.nvidiaapp", "nvidia.geforceexperience",
    "logitech.optionsplus", "corsair.icue", "pikcloud.pikpak", "canva.affinity", "kwaroran.risuai",
)

KINDS = (
    ("nvidia.cuda", "CUDA 개발 도구", "GPU 프로그램 개발·실행용 도구 모음입니다. 그래픽 드라이버와 따로 갱신됩니다."),
    ("nvidia.nsight", "Nsight 개발 도구", "GPU 성능 분석 도구입니다. 그래픽 드라이버와 따로 갱신됩니다."),
    ("nvidia.nvidiaapp", "NVIDIA App", "드라이버 다운로드와 게임 설정을 관리하는 앱입니다. 이 앱을 올려도 그래픽 드라이버는 바뀌지 않습니다."),
    ("nvidia.geforceexperience", "NVIDIA App", "드라이버 다운로드와 게임 설정을 관리하는 앱입니다. 이 앱을 올려도 그래픽 드라이버는 바뀌지 않습니다."),
    ("nvidia.physx", "PhysX 런타임", "게임 물리 연산 런타임입니다."),
    ("microsoft.dotnet.", ".NET 런타임·SDK", "다른 프로그램이 실행에 쓰는 구성요소입니다. 여러 버전이 함께 설치될 수 있습니다."),
    ("microsoft.vcredist", "Visual C++ 런타임", "다른 프로그램이 실행에 쓰는 구성요소입니다."),
    ("anaconda.", "Python 환경", "Python 환경을 관리합니다. 기존 환경에 영향이 있는지 먼저 확인하세요."),
    ("python.python", "Python", "여러 버전이 함께 설치될 수 있습니다. 기존 가상환경이 쓰는 버전을 확인하세요."),
)

RELEASE_LABELS = ("release notes", "릴리스 정보", "릴리스 노트", "릴리즈 노트")
RELEASE_URL_LABELS = ("release notes url", "릴리스 정보 url", "릴리스 노트 url")


def product_kind(row):
    """(category, explanation) so 'NVIDIA' never shows as one undifferentiated line."""
    package_id = str(row.get("id", "")).casefold()
    for prefix, kind, note in KINDS:
        if package_id.startswith(prefix):
            return kind, note
    if row.get("source") == "Windows Update":
        name = str(row.get("name", "")).casefold()
        if any(word in name for word in ("display", "graphics", "nvidia", "radeon", "intel(r) arc", "uhd", "iris")):
            return "그래픽 드라이버", "Windows Update가 제공하는 장치 드라이버입니다. 적용 전 버전을 기록합니다."
        return "장치 드라이버", "Windows Update가 제공하는 장치 드라이버입니다."
    return "프로그램", ""


def update_provider(row):
    """Who normally delivers updates for this item, and what that means for the user."""
    package_id = str(row.get("id", "")).casefold()
    if row.get("source") == hwinfo.SOURCE:
        return "제조사 공식 배포", "제조사가 지정한 미러에서 서명과 버전을 확인한 뒤 설치합니다."
    if row.get("source") == "Windows Update":
        return "Windows Update", "Windows Update에서 장치 ID와 리비전을 확인해 적용합니다."
    if package_id == "anaconda.miniconda3":
        return "Conda 자체 업데이트", "WinGet으로는 기존 설치를 갱신하지 않습니다. conda 명령으로 미리보기 후 적용하세요."
    if any(package_id.startswith(prefix) for prefix in SELF_UPDATING):
        return "앱 자체 업데이터 · WinGet", ("앱이 스스로 업데이트하기도 합니다. 앱이 먼저 업데이트하면 다음 검사에서 목록에서 사라지며, "
                                       "그래도 남으면 '설치 후 다시 표시됨'으로 원인을 보여줍니다.")
    return "WinGet", "WinGet 카탈로그의 설치 파일과 SHA-256으로 설치합니다."


def release_notes(show_output, limit=600):
    """Release notes text and URL from `winget show` output (Korean or English labels)."""
    lines = str(show_output or "").splitlines()
    notes, url, collecting = [], "", False
    for line in lines:
        key, sep, value = line.strip().partition(":")
        label = key.strip().casefold()
        if sep and label in RELEASE_URL_LABELS:
            url = value.strip()
            collecting = False
            continue
        if sep and label in RELEASE_LABELS:
            collecting = True
            if value.strip():
                notes.append(value.strip())
            continue
        if collecting:
            # The notes block is indented; the next top-level label ends it.
            if line.startswith((" ", "\t")) and line.strip():
                notes.append(line.strip())
            elif line.strip():
                collecting = False
    text = "\n".join(notes)
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return text, url


def change_summary(notes):
    """Rough reason to update from release notes words. Labels only what the notes say."""
    lower = notes.casefold()
    tags = []
    if re.search(r"security|cve-\d|vulnerab|보안|취약", lower):
        tags.append("보안 수정")
    if re.search(r"\bfix|bug|crash|issue|수정|오류|충돌", lower):
        tags.append("오류 수정")
    if re.search(r"\bnew\b|\badd|feature|support for|추가|새 기능|지원", lower):
        tags.append("새 기능")
    return tags


def gpu_versions(inventory):
    return {str(g.get("Name") or "").strip(): str(g.get("DriverVersion") or "").strip()
            for g in (inventory or {}).get("gpus", []) if g.get("Name") and g.get("DriverVersion")}


def tracked_versions(inventory):
    """{(kind, device): version} for parts whose updates change a version Windows reports."""
    inventory = inventory or {}
    result = {("그래픽 드라이버", name): version for name, version in gpu_versions(inventory).items()}
    for bios in inventory.get("bios", []):
        version = str(bios.get("SMBIOSBIOSVersion") or "").strip()
        if version:
            result[("BIOS", str(bios.get("Manufacturer") or "BIOS").strip())] = version
    for disk in inventory.get("disks", []):
        model, firmware = str(disk.get("Model") or "").strip(), str(disk.get("FirmwareRevision") or "").strip()
        if model and firmware:
            result[("저장장치 펌웨어", f"{model} #{disk.get('Index', '')}".rstrip(" #"))] = firmware
    return result


def track_driver_changes(store, inventory, history=None, at=None):
    """Record driver/firmware versions per scan and note changes, with who made them."""
    current = tracked_versions(inventory)
    if not current:
        return []
    at = at or datetime.now().astimezone().isoformat(timespec="seconds")
    saved = store.read("driver-versions", {}) or {}
    if not isinstance(saved, dict):
        saved = {}
    previous = saved.get("versions", {})
    changes = list(saved.get("changes", []))
    since = saved.get("time", "")
    applied = [str(r.get("name") or "").casefold() for r in (history or [])
               if isinstance(r, dict) and r.get("source") == "Windows Update" and r.get("status") == "성공"
               and str(r.get("time", "")) >= since and str(r.get("name") or "").strip()]
    stored = {}
    for (kind, device), version in current.items():
        key = kind + " · " + device
        stored[key] = version
        before = previous.get(key, previous.get(device))  # v6 stored GPU names without a kind
        if before and before != version:
            lower = device.casefold()
            by_app = any(lower in name or name in lower for name in applied)
            changes.append({"kind": kind, "device": device, "before": before, "after": version, "time": at,
                            "by": "이 앱에서 적용" if by_app else "Windows Update 또는 다른 도구"})
    store.write("driver-versions", {"versions": stored, "time": at, "changes": changes[-50:]})
    return changes[-50:]


def recent_driver_changes(store, days=30, at=None):
    saved = store.read("driver-versions", {}) or {}
    at = at or datetime.now().astimezone()
    result = []
    for change in saved.get("changes", []) if isinstance(saved, dict) else []:
        try:
            when = datetime.fromisoformat(change["time"])
        except (KeyError, ValueError, TypeError):
            continue
        if when.tzinfo is None:
            when = when.astimezone()
        if (at - when).days <= days:
            result.append(change)
    return result


def environment_impact(package_id, environ=None, home=None):
    """What a side-by-side developer package touches on this PC, in plain lines."""
    environ = os.environ if environ is None else environ
    home = Path.home() if home is None else Path(home)
    lower = str(package_id).casefold()
    lines = []
    if lower.startswith("nvidia.cuda"):
        current = environ.get("CUDA_PATH", "")
        versions = sorted(key[len("CUDA_PATH_V"):].replace("_", ".") for key in environ
                          if key.upper().startswith("CUDA_PATH_V"))
        if current:
            lines.append(f"CUDA_PATH(기본으로 쓰는 CUDA): {current}")
        if versions:
            lines.append("설치되어 등록된 CUDA: " + ", ".join(versions))
        lines.append("새 버전은 기존 버전 옆에 따로 설치되며, CUDA_PATH가 새 버전으로 바뀔 수 있습니다. "
                     "기존 프로젝트가 특정 버전을 쓰면 설치 후 CUDA_PATH를 확인하세요.")
    if lower.startswith(("nvidia.cuda", "anaconda.", "python.python")):
        environments = home / ".conda" / "environments.txt"
        try:
            names = [line.strip() for line in environments.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        except OSError:
            names = []
        if names:
            shown = ", ".join(Path(n).name or n for n in names[:6]) + (" 외" if len(names) > 6 else "")
            lines.append(f"Conda 환경 {len(names)}개: {shown}. 각 환경의 패키지는 이 업데이트로 바뀌지 않습니다.")
    return lines


LEVELS = ("정보 조회", "후보 확인", "공식 도구 연결", "적용 후 검증")


def support_matrix(inventory, driver_updates=(), links=(), storage_links=()):
    """Per device, which of the four support levels this app provides, and why not."""
    inventory = inventory or {}
    offered = " ".join(str(d.get("name", "")) for d in driver_updates).casefold()
    linked = {str(l.get("device", "")).casefold() for l in list(links) + list(storage_links)}
    rows = []

    def row(category, device, version, candidate, tool, verify, note=""):
        rows.append({"category": category, "device": device, "version": version or "확인 불가",
                     "levels": {"정보 조회": True, "후보 확인": candidate, "공식 도구 연결": tool, "적용 후 검증": verify},
                     "note": note})

    for gpu in inventory.get("gpus", []):
        name = str(gpu.get("Name") or "GPU")
        vendor = (name.casefold().split() or [""])[0]
        # A Windows Update driver offer that names the GPU or its vendor is a candidate for it.
        candidate = bool(vendor) and (name.casefold() in offered or vendor in offered)
        row("그래픽", name, gpu.get("DriverVersion"), candidate, name.casefold() in linked, True,
            "검사마다 드라이버 버전을 비교해 변경을 알립니다.")
    for bios in inventory.get("bios", []):
        # PC/board makers' support pages are among the official links when the maker is known.
        row("BIOS", str(bios.get("Manufacturer") or "BIOS"), bios.get("SMBIOSBIOSVersion"), False, bool(links), True,
            "BIOS는 제조사 도구에서 적용합니다. 재부팅 후 다음 검사에서 버전을 다시 읽어 확인합니다.")
    for board in inventory.get("board", []):
        row("메인보드·칩셋", " ".join(str(board.get(k) or "") for k in ("Manufacturer", "Product")).strip() or "메인보드",
            board.get("Version"), "chipset" in offered or "칩셋" in offered, bool(links), False,
            "칩셋 드라이버는 Windows Update 후보가 있을 때만 확인합니다.")
    # Storage Spaces' BusType is exact; Win32 InterfaceType reports UAS USB drives as 'SCSI'.
    bus = {str(d.get("DeviceId")): str(d.get("BusType") or "").casefold() for d in inventory.get("physicalDisks", [])}
    for disk in inventory.get("disks", []):
        model = str(disk.get("Model") or "저장장치")
        usb = "usb" in str(disk.get("InterfaceType") or "").casefold() or bus.get(str(disk.get("Index"))) == "usb"
        row("저장장치", model, disk.get("FirmwareRevision"), False, model.casefold() in linked and not usb, not usb,
            "USB 연결로 펌웨어 확인 제한" if usb else "펌웨어는 제조사 도구에서 적용하고, 다음 검사에서 버전을 비교합니다.")
    others = [d for d in driver_updates if not any(g.get("Name") and str(g["Name"]).casefold() in str(d.get("name", "")).casefold()
                                                     for g in inventory.get("gpus", []))]
    if others:
        row("기타 장치", f"Windows Update 장치 후보 {len(others)}개", "", True, False, True,
            "장치 ID와 리비전으로 대조하고 적용 후 다시 확인합니다.")
    return rows


def metrics(history, updates=()):
    """The four outcome measures, from local install history only."""
    records = [r for r in (history or []) if isinstance(r, dict)]
    installs = [r for r in records if r.get("status") not in ("파일 검증 완료", "이미 설치됨", "다른 설치 대기", None)]
    wrong = sum(1 for r in records if r.get("category") == "설치본 구분" and r.get("status") == "설치 후 확인 필요")
    verified = sum(1 for r in installs if r.get("status") == "성공")
    manual = sum(1 for r in installs if r.get("status") in ("제조사 방식 필요", "설치 보류", "실패", "설치 후 확인 필요"))
    attempts = {}
    for r in installs:
        token = f"{r.get('key') or r.get('id')}@{r.get('latest')}"
        attempts[token] = attempts.get(token, 0) + 1
    retries = sum(count - 1 for count in attempts.values() if count > 1)
    returned = sum(1 for u in updates if u.get("reappeared"))
    return {
        "wrong_installation": wrong,
        "verified_ratio": round(verified / len(installs), 3) if installs else None,
        "verified": verified, "attempted": len(installs),
        "manual_steps": manual + retries, "retries": retries,
        "returned_offers": returned,
    }
