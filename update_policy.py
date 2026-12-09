"""Shared decisions for catalog resolution and safe installer retries."""
from dataclasses import dataclass
import re
from urllib.parse import urlsplit


SOURCE_STALE = frozenset({0x8A15000F, 0x8A150014, 0x8A150017, 0x8A15002B, 0x8A150045, 0x8A15004B})
ENDPOINT = frozenset({0x80190191, 0x80190193, 0x80190194, 0x8019019A})
TRANSIENT = frozenset({0x80072EE2, 0x80072EFD, 0x80072EFE, 0x801901F4, 0x801901F6, 0x801901F7, 0x801901F8, 0x8A15002E})
INCOMPATIBLE = frozenset({0x8A150010, 0x8A15008E, 0x8A150113, 0x8A150114})
INTEGRITY = frozenset({0x8A150011, 0x8A15002D})
PERMISSION = frozenset({0x80070005, 0x8A150019, 0x8A15010F})
CONFLICT = frozenset({0x80070020, 0x80070021, 1618, 0x80070652, 0x8A150101, 0x8A150102, 0x8A150103})
CANCELLED = frozenset({1602, 0x800704C7, 0x80070642, 0x8A150005, 0x8A15010C})


def category(code):
    for name, codes in (
        ("카탈로그", SOURCE_STALE), ("배포 주소", ENDPOINT), ("전송", TRANSIENT | {0x8A150008, 0x801901AD}),
        ("호환성", INCOMPATIBLE), ("무결성", INTEGRITY), ("권한", PERMISSION),
        ("사용 중", CONFLICT), ("취소", CANCELLED), ("공간 부족", {0x80070070, 0x8A150105}),
    ):
        if code in codes:
            return name
    return "설치기"


@dataclass(frozen=True)
class Recipe:
    url: str
    sha256: str
    kind: str


RECIPE_FIELDS = {
    "installer url": "url", "설치 관리자 url": "url",
    "installer sha256": "sha256", "설치 관리자 sha256": "sha256",
    "installer type": "kind", "설치 관리자 유형": "kind",
}


INSTALLER_KINDS = frozenset({"inno", "nullsoft", "msi", "wix", "exe", "burn", "msix", "appx", "zip", "portable", "font"})
HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def labeled_values(text):
    """(value) of every 'label: value' line, whatever language the labels are in."""
    for line in text.splitlines():
        _, sep, value = line.strip().partition(":")
        if sep:
            yield value.strip()


def structural_fields(text):
    """Find the installer by layout when labels are in an unknown language.

    `winget show` prints the installer type, URL and SHA-256 on consecutive
    lines. Only an https URL directly followed by a 64-digit hash is taken, and
    only when there is exactly one such pair.
    """
    values = [v for v in labeled_values(text) if v]
    pairs = set()
    for index in range(1, len(values)):
        if HEX64.fullmatch(values[index]) and values[index - 1].lower().startswith("https://"):
            kind = values[index - 2].casefold() if index >= 2 and values[index - 2].casefold() in INSTALLER_KINDS else ""
            pairs.add((values[index - 1], values[index].lower(), kind))
    if len(pairs) != 1:
        return {}
    url, digest, kind = pairs.pop()
    return {"url": url, "sha256": digest, "kind": kind}


def parse_recipe(text):
    """Accept a single installer selected by WinGet for this machine."""
    fields = parse_labeled(text)
    if fields is None:
        return None
    if not fields.get("url") and not fields.get("sha256"):
        fields = structural_fields(text)
    return build_recipe(fields)


def parse_labeled(text):
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition(":")
        field = RECIPE_FIELDS.get(key.casefold())
        if not field or not sep:
            continue
        value = value.strip()
        if field in fields and fields[field] != value:
            return None
        fields[field] = value
    return fields


def build_recipe(fields):
    url = fields.get("url", "")
    digest = fields.get("sha256", "").lower()
    try:
        address = urlsplit(url)
        valid_address = address.scheme in ("https", "http") and address.hostname and not address.username
    except ValueError:
        return None
    if not valid_address or re.search(r"[\s\x00-\x1f]", url) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return Recipe(url, digest, fields.get("kind", "").casefold())


def can_retry(code, original, refreshed):
    """Only retry failures known to have happened before launching an installer."""
    if refreshed is None:
        return False
    if original is not None and original.kind != refreshed.kind:
        return False
    if original is None or code in SOURCE_STALE or code in TRANSIENT:
        return True
    return code in ENDPOINT | {0x8A150008} and original != refreshed
