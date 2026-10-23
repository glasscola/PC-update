"""Read existing application icons locally. No image downloads or new packages."""
from __future__ import annotations
import binascii
import ctypes as C
from ctypes import wintypes as W
import hashlib
import os
from pathlib import Path
import re
import struct
import unicodedata
import winreg
import zlib


def normalized_name(name):
    text = unicodedata.normalize("NFKC", str(name)).casefold()
    text = re.sub(r"\b(?:v)?\d+(?:\.\d+)+(?:\+\d+)?\b", "", text)
    text = re.sub(r"\((?:x64|x86|64-bit|32-bit|user|사용자)\)|\b(?:x64|x86|64-bit|32-bit|version|버전)\b", "", text)
    return "".join(c for c in text if c.isalnum())


def icon_reference(value):
    text = os.path.expandvars(str(value or "")).strip().lstrip("@")
    match = re.match(r'^"([^"]+)"(?:\s*,\s*(-?\d+))?$', text)
    if match:
        return match.group(1), int(match.group(2) or 0)
    match = re.match(r"^(.*?)(?:,\s*(-?\d+))?$", text)
    return match.group(1).strip(), int(match.group(2) or 0)


def name_score(target, candidate):
    if not target or not candidate:
        return 0
    if target == candidate:
        return 100
    if min(len(target), len(candidate)) < 4:
        return 0
    if target.startswith(candidate) or candidate.startswith(target):
        ratio = min(len(target), len(candidate)) / max(len(target), len(candidate))
        return 65 + ratio * 25 if ratio >= .60 else 0
    return 0


def png_rgba(width, height, pixels):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", binascii.crc32(tag + data) & 0xFFFFFFFF)
    scan = b"".join(b"\0" + pixels[y * width * 4:(y + 1) * width * 4] for y in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(scan)) + chunk(b"IEND", b"")


def windows_icon_png(filename, index=0, size=24):
    """Render resource or shortcut HICON through a top-down 32-bit DIB."""
    from native import bind, u, s
    gdi = C.WinDLL("gdi32", use_last_error=True)

    class INFO(C.Structure):
        _fields_ = [("hIcon", W.HICON), ("iIcon", C.c_int), ("dwAttributes", W.DWORD),
                    ("szDisplayName", W.WCHAR * 260), ("szTypeName", W.WCHAR * 80)]

    class HEADER(C.Structure):
        _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG),
                    ("biPlanes", W.WORD), ("biBitCount", W.WORD), ("biCompression", W.DWORD),
                    ("biSizeImage", W.DWORD), ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG),
                    ("biClrUsed", W.DWORD), ("biClrImportant", W.DWORD)]

    class BITMAPINFO(C.Structure):
        _fields_ = [("bmiHeader", HEADER), ("bmiColors", W.DWORD * 3)]

    bind(s, "SHGetFileInfoW", C.c_size_t, [W.LPCWSTR, W.DWORD, C.POINTER(INFO), W.UINT, W.UINT])
    bind(s, "SHDefExtractIconW", C.c_long, [W.LPCWSTR, C.c_int, W.UINT, C.POINTER(W.HICON), C.POINTER(W.HICON), W.UINT])
    bind(gdi, "CreateCompatibleDC", W.HDC, [W.HDC])
    bind(gdi, "CreateDIBSection", W.HBITMAP, [W.HDC, C.POINTER(BITMAPINFO), W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD])
    bind(gdi, "SelectObject", W.HANDLE, [W.HDC, W.HANDLE])
    bind(gdi, "DeleteObject", W.BOOL, [W.HANDLE])
    bind(gdi, "DeleteDC", W.BOOL, [W.HDC])
    bind(u, "DrawIconEx", W.BOOL, [W.HDC, C.c_int, C.c_int, W.HICON, C.c_int, C.c_int, W.UINT, W.HBRUSH, W.UINT])
    icon, dc, bitmap, old = W.HICON(), None, None, None
    try:
        suffix = Path(filename).suffix.casefold()
        if suffix in (".exe", ".dll", ".ico"):
            s.SHDefExtractIconW(str(filename), index, 0, C.byref(icon), None, size)
        if not icon:
            info = INFO()
            if not s.SHGetFileInfoW(str(filename), 0, C.byref(info), C.sizeof(info), 0x100 | 0x1):
                return None
            icon = W.HICON(info.hIcon)
        if not icon:
            return None
        dc = gdi.CreateCompatibleDC(None)
        header = HEADER(C.sizeof(HEADER), size, -size, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
        info = BITMAPINFO()
        info.bmiHeader = header
        bits = C.c_void_p()
        bitmap = gdi.CreateDIBSection(dc, C.byref(info), 0, C.byref(bits), None, 0)
        if not bitmap or not bits:
            return None
        old = gdi.SelectObject(dc, bitmap)
        C.memset(bits, 255, size * size * 4)
        if not u.DrawIconEx(dc, 0, 0, icon, size, size, 0, None, 3):
            return None
        raw = C.string_at(bits, size * size * 4)
        pixels = bytearray(len(raw))
        for i in range(0, len(raw), 4):
            pixels[i:i + 4] = bytes((raw[i + 2], raw[i + 1], raw[i], 255))
        return png_rgba(size, size, pixels)
    finally:
        if old:
            gdi.SelectObject(dc, old)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if dc:
            gdi.DeleteDC(dc)
        if icon:
            u.DestroyIcon(icon)


class IconCatalog:
    def __init__(self, cache_dir):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.entries = []
        self.memo = {}
        self._load()

    def add_programs(self, programs):
        for item in programs:
            name, location = item.get("Name"), item.get("Location")
            if name and (item.get("Icon") or location):
                entry = (normalized_name(name), item.get("Icon") or "", location or "")
                if entry not in self.entries:
                    self.entries.append(entry)
        self.memo.clear()

    def _store_logo(self, location):
        try:
            import xml.etree.ElementTree as ET
            root = Path(location)
            manifest = root / "AppxManifest.xml"
            if not manifest.is_file():
                return None
            document = ET.parse(manifest)
            for node in document.iter():
                reference = node.attrib.get("Square44x44Logo") or node.attrib.get("Square150x150Logo")
                if reference:
                    path = root / reference.replace("\\", "/")
                    if path.is_file():
                        return path.read_bytes() if path.suffix.casefold() == ".png" else None
                    variants = list(path.parent.glob(path.stem + ".*.png"))
                    variants.sort(key=lambda p: ("targetsize-24" not in p.name, "scale-100" not in p.name))
                    if variants:
                        return variants[0].read_bytes()
        except (OSError, ValueError, ET.ParseError):
            pass
        return None

    def _load(self):
        uninstall = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(hive, uninstall, 0, winreg.KEY_READ | view) as root:
                        for i in range(winreg.QueryInfoKey(root)[0]):
                            try:
                                with winreg.OpenKey(root, winreg.EnumKey(root, i)) as app:
                                    def get(key):
                                        try:
                                            return winreg.QueryValueEx(app, key)[0] or ""
                                        except OSError:
                                            return ""
                                    name = get("DisplayName")
                                    if name:
                                        self.entries.append((normalized_name(name), get("DisplayIcon"), get("InstallLocation")))
                            except OSError:
                                pass
                except OSError:
                    pass
        for base in (Path(os.environ.get("APPDATA", "")), Path(os.environ.get("PROGRAMDATA", ""))):
            folder = base / "Microsoft/Windows/Start Menu/Programs"
            try:
                for shortcut in folder.rglob("*.lnk"):
                    if not any(x in shortcut.stem.casefold() for x in ("uninstall", "제거")):
                        self.entries.append((normalized_name(shortcut.stem), str(shortcut), ""))
            except OSError:
                pass

    def _resource(self, filename, index=0):
        path = Path(filename)
        try:
            if not path.is_file():
                return None
            stat = path.stat()
            key = hashlib.sha256(f"{path}|{index}|{stat.st_mtime_ns}|{stat.st_size}|24".encode()).hexdigest()
            cache = self.cache_dir / (key + ".png")
            if cache.is_file():
                return cache.read_bytes()
            png = windows_icon_png(path, index)
            if png:
                cache.write_bytes(png)
            return png
        except OSError:
            return None

    def resolve(self, name, package_id=""):
        target = normalized_name(name)
        key = (target, package_id)
        if key in self.memo:
            return self.memo[key]
        targets = [target]
        if package_id:
            # Last ID component helps for 'NVIDIA CUDA Toolkit' or similar names.
            leaf = normalized_name(package_id.rsplit(".", 1)[-1])
            if len(leaf) >= 4:
                targets.append(leaf)
        matches = [(max(name_score(t, entry[0]) for t in targets), entry) for entry in self.entries]
        matches.sort(key=lambda row: row[0], reverse=True)
        for score, (_, reference, location) in matches[:12]:
            if score < 65:
                break
            if reference:
                filename, index = icon_reference(reference)
                png = self._resource(filename, index)
                if png:
                    self.memo[key] = png
                    return png
            if location:
                png = self._store_logo(location)
                if png:
                    self.memo[key] = png
                    return png
                try:
                    executables = list(Path(os.path.expandvars(location)).glob("*.exe"))
                    executables.sort(key=lambda p: max(name_score(t, normalized_name(p.stem)) for t in targets), reverse=True)
                    for executable in executables[:4]:
                        if any(word in executable.stem.casefold() for word in ("uninstall", "setup", "update", "crash")):
                            continue
                        png = self._resource(executable)
                        if png:
                            self.memo[key] = png
                            return png
                except OSError:
                    pass
        self.memo[key] = None
        return None
