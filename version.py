"""Single source of the app version. Each release raises MAJOR by one: v2, v3, v4.

build.ps1 reads this file.
"""
MAJOR = 5
VERSION = f"v{MAJOR}"
