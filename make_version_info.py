"""Write version_info.txt for PyInstaller from version.py. Prints the version."""
from pathlib import Path
import re

from version import MAJOR, VERSION

if not isinstance(MAJOR, int) or MAJOR < 1 or VERSION != f"v{MAJOR}":
    raise SystemExit(f"version.py must define MAJOR and VERSION = 'v<MAJOR>': {MAJOR!r} {VERSION!r}")
numbers = f"{MAJOR},0,0,0"
Path(__file__).with_name("version_info.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers=({numbers}), prodvers=({numbers}), mask=0x3f, flags=0x0,
                   OS=0x40004, fileType=0x1, subtype=0x0, date=(0,0)),
  kids=[StringFileInfo([StringTable('041204b0', [
    StringStruct('FileDescription', 'PC Update Manager'),
    StringStruct('FileVersion', '{VERSION}'),
    StringStruct('InternalName', 'PCUpdateManager'),
    StringStruct('OriginalFilename', 'PCUpdateManager.exe'),
    StringStruct('ProductName', 'PC Update Manager'),
    StringStruct('ProductVersion', '{VERSION}')
  ])]), VarFileInfo([VarStruct('Translation', [1042, 1200])])]
)
""", encoding="utf-8")
print(VERSION)
