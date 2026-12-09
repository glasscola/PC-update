"""What an offer is, who updates it, what changes, and driver changes between scans.

Pure functions over scan rows and stored JSON. No network or system changes.
"""
from datetime import datetime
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


def track_driver_changes(store, inventory, history=None, at=None):
    """Record graphics driver versions per scan and note changes this app did not make."""
    current = gpu_versions(inventory)
    if not current:
        return []
    at = at or datetime.now().astimezone().isoformat(timespec="seconds")
    saved = store.read("driver-versions", {}) or {}
    previous = saved.get("versions", {}) if isinstance(saved, dict) else {}
    changes = list(saved.get("changes", [])) if isinstance(saved, dict) else []
    applied = [r for r in (history or []) if isinstance(r, dict) and r.get("source") == "Windows Update"
               and r.get("status") == "성공" and str(r.get("time", "")) >= str(saved.get("time", ""))]
    for name, version in current.items():
        before = previous.get(name)
        if before and before != version:
            by_app = any(name.casefold() in str(r.get("name", "")).casefold() or
                         str(r.get("name", "")).casefold() in name.casefold() for r in applied)
            changes.append({"device": name, "before": before, "after": version, "time": at,
                            "by": "이 앱에서 적용" if by_app else "Windows Update 또는 다른 도구"})
    store.write("driver-versions", {"versions": current, "time": at, "changes": changes[-50:]})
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
