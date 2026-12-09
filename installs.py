"""Tell apart several installations that WinGet reports under one package ID.

WinGet's table output has no product code, scope or architecture. Windows'
uninstall registry does, so rows are matched to registry entries by name and
version. Nothing here changes the system.
"""
import platform
import re


UNINSTALL = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"


def native_arch():
    return "arm64" if platform.machine().casefold() in ("arm64", "aarch64") else "x64"


def registry_entries():
    """Yield uninstall entries with scope and architecture taken from where they are registered."""
    try:
        import winreg
    except ImportError:
        return []
    views = (
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY, "machine", native_arch()),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY, "machine", "x86"),
        (winreg.HKEY_CURRENT_USER, 0, "user", ""),
    )
    entries, seen = [], set()
    for hive, view, scope, arch in views:
        try:
            root = winreg.OpenKey(hive, UNINSTALL, 0, winreg.KEY_READ | view)
        except OSError:
            continue
        with root:
            index = 0
            while True:
                try:
                    code = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                try:
                    with winreg.OpenKey(root, code) as key:
                        values = {}
                        for field in ("DisplayName", "DisplayVersion", "InstallLocation", "SystemComponent"):
                            try:
                                values[field] = winreg.QueryValueEx(key, field)[0]
                            except OSError:
                                pass
                except OSError:
                    continue
                name = str(values.get("DisplayName") or "").strip()
                if not name or values.get("SystemComponent") == 1:
                    continue
                identity = (scope, arch, code.casefold())
                if identity in seen:
                    continue
                seen.add(identity)
                entries.append({"name": name, "version": str(values.get("DisplayVersion") or "").strip(),
                                "scope": scope, "arch": arch, "product_code": code,
                                "location": str(values.get("InstallLocation") or "").strip()})
    return entries


def _name_key(name):
    return re.sub(r"\s+", " ", str(name).replace("…", "").replace("...", "")).strip().casefold()


def same_name(winget_name, registry_name):
    """WinGet shows the registry DisplayName, possibly cut off with an ellipsis."""
    shown, registered = _name_key(winget_name), _name_key(registry_name)
    if not shown or not registered:
        return False
    truncated = "…" in str(winget_name) or "..." in str(winget_name)
    return shown == registered or (truncated and registered.startswith(shown))


def match(row, entries, same_version):
    """Registry entries that are this WinGet row: same displayed name and version."""
    return [entry for entry in entries
            if same_name(row.get("name"), entry["name"]) and same_version(entry["version"], row.get("current"))]


def narrowing_flags(target, others):
    """Return WinGet options that select only the target installation, or None.

    Only scope and architecture can be passed to WinGet. When the others share
    both with the target, the command cannot tell them apart.
    """
    if not target:
        return None
    if target["arch"] and all(o["arch"] and o["arch"] != target["arch"] for o in others):
        return ["--architecture", target["arch"]]
    if all(o["scope"] != target["scope"] for o in others):
        return ["--scope", target["scope"]]
    return None


def describe(entry):
    if not entry:
        return "설치 정보 미확인"
    scope = {"machine": "PC 전체", "user": "현재 사용자"}.get(entry["scope"], entry["scope"])
    return " · ".join(x for x in (entry["version"], entry["arch"], scope) if x)
