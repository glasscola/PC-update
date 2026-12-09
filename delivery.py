"""Verify an update artifact without running it. Publisher mirrors are explicit."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
import re
import time
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from version import VERSION


class DeliveryError(RuntimeError):
    pass


class IntegrityError(DeliveryError):
    pass


class HTTPStatusError(DeliveryError):
    """The server answered with an error status. Kept apart so recovery can differ by status."""

    def __init__(self, status, host, retry_after=None):
        self.status, self.host, self.retry_after = status, host, retry_after
        self.waits = []
        reason = {403: "접근 거부", 404: "파일 없음", 410: "파일 삭제됨", 429: "요청 횟수 제한",
                  502: "중계 서버 오류", 503: "일시적 서비스 중단", 504: "중계 서버 응답 시간 초과"}.get(status, "서버 오류")
        super().__init__(f"{host}에서 HTTP {status}({reason})을 반환했습니다.")


class TransientError(HTTPStatusError):
    """429·502·503·504: the same address may work after waiting."""


class NetworkError(DeliveryError):
    """No answer from the server at all: connection, DNS or timeout. Not an address problem."""


TRANSIENT_STATUS = frozenset({429, 502, 503, 504})


def retry_after_seconds(value):
    """Seconds from a Retry-After header (delay-seconds or HTTP-date), or None."""
    value = str(value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))


def with_retry(action, sleep=time.sleep, attempts=3, max_wait=120, on_wait=None):
    """Run action; on 429/5xx wait (server's Retry-After first) and try a limited number of times."""
    waits = []
    for attempt in range(attempts):
        try:
            return action()
        except TransientError as exc:
            if exc.retry_after is not None:
                delay = exc.retry_after
            else:
                delay = 10 if exc.status == 429 else (5, 15, 30)[min(attempt, 2)]
            if attempt == attempts - 1 or delay > max_wait:
                exc.waits = waits
                if delay > max_wait:
                    exc.args = (str(exc) + f" 서버가 {delay}초 뒤 재시도를 요청해 이번에는 기다리지 않았습니다.",)
                raise
            waits.append(delay)
            if on_wait:
                on_wait(delay, exc)
            sleep(delay)


class SecureRedirect(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_address(newurl, self.hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_address(url, hosts=None):
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or (hosts is not None and target.hostname not in hosts)):
        raise DeliveryError("검증 가능한 HTTPS 배포 주소가 필요합니다.")


def open_release(url, hosts=None, headers=None):
    check_address(url, hosts)
    request = Request(url, headers={"User-Agent": "PCUpdateManager/" + VERSION, "Accept-Encoding": "identity", **(headers or {})})
    try:
        return build_opener(SecureRedirect(hosts)).open(request, timeout=25)
    except HTTPError as exc:
        host = urlsplit(exc.geturl() or url).hostname or "배포 서버"
        retry_after = retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
        exc.close()
        error = TransientError if exc.code in TRANSIENT_STATUS else HTTPStatusError
        raise error(exc.code, host, retry_after) from None
    except (URLError, TimeoutError, ConnectionError) as exc:
        host = urlsplit(url).hostname or "배포 서버"
        reason = getattr(exc, "reason", exc)
        raise NetworkError(f"{host}에 연결하지 못했습니다({reason}). 인터넷 연결이나 방화벽을 확인하세요.") from None


def looks_like_page(response, first):
    return (response.headers.get_content_type() == "text/html" or
            first.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")))


def probe_file(url, hosts=None):
    """Check that the address serves a file, without downloading it. Returns its size or None.

    WinGet checks the SHA-256 itself before it runs an installer, so a full
    download here would only fetch the same file twice.
    """
    with open_release(url, hosts, {"Range": "bytes=0-511"}) as response:
        first = response.read(512)
        if not first:
            raise DeliveryError("설치 파일 주소가 빈 응답을 반환했습니다.")
        if looks_like_page(response, first):
            raise DeliveryError("설치 파일 주소가 웹페이지를 반환했습니다.")
        if response.status == 206:
            total = re.search(r"/(\d+)\s*$", response.headers.get("Content-Range", ""))
            return int(total.group(1)) if total else None
        if response.status == 200:
            length = response.headers.get("Content-Length", "")
            return int(length) if length.isdigit() else None
        raise DeliveryError(f"서버가 예상하지 못한 HTTP {response.status}을 반환했습니다.")


def verify_file(url, expected, output=None, hosts=None, limit=16 * 1024**3):
    digest = sha256()
    total = 0
    deadline = monotonic() + 1800
    with open_release(url, hosts) as response:
        if response.status != 200:
            raise DeliveryError(f"전체 파일을 요청했으나 서버가 HTTP {response.status}을 반환했습니다.")
        length = response.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > limit:
            raise DeliveryError("파일이 다운로드 검증 크기 한도를 넘습니다.")
        while chunk := read_chunk(response):
            if not total and looks_like_page(response, chunk):
                raise DeliveryError("설치 파일 주소가 웹페이지를 반환했습니다.")
            total += len(chunk)
            if total > limit or monotonic() > deadline:
                raise DeliveryError("다운로드 검증 한도를 넘었습니다.")
            digest.update(chunk)
            if output is not None:
                output.write(chunk)
    if not total or (length.isdigit() and total != int(length)):
        raise DeliveryError("설치 파일 전송이 완료되지 않았습니다.")
    if digest.hexdigest() != expected.casefold():
        raise IntegrityError("설치 파일 SHA-256이 카탈로그와 일치하지 않습니다.")
    return total


def read_chunk(response):
    try:
        return response.read(1024 * 1024)
    except HTTPException as exc:
        raise DeliveryError("설치 파일 전송이 중간에 끊겼습니다.") from exc
    except (TimeoutError, ConnectionError) as exc:
        raise NetworkError("설치 파일을 받는 중 연결이 끊기거나 응답이 멈췄습니다.") from exc


class WinSCPPage(HTMLParser):
    def __init__(self, filename):
        super().__init__()
        self.filename = filename
        self.links = []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href") if tag == "a" else None
        if href:
            parsed = urlsplit(href)
            if parsed.hostname == "cdn.winscp.net" and parsed.path == "/files/" + self.filename:
                check_address(href, {"cdn.winscp.net"})
                self.links.append(href)


def winscp_mirror(version, recipe):
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){1,3}", version) or recipe.kind != "inno":
        raise DeliveryError("WinSCP 기존 설치판에 맞는 공식 EXE를 확인할 수 없습니다.")
    filename = f"WinSCP-{version}-Setup.exe"
    with open_release(f"https://winscp.net/download/{filename}/download", {"winscp.net"}) as response:
        html = response.read(512_000).decode("utf-8", errors="replace")
    parser = WinSCPPage(filename)
    parser.feed(html)
    sums = set(re.findall(r"SHA-256:\s*(?:<[^>]+>\s*)*([0-9a-f]{64})", html, re.I))
    if not parser.links or {item.lower() for item in sums} != {recipe.sha256}:
        raise IntegrityError("WinSCP 제조사 페이지에서 같은 파일과 SHA-256을 확인하지 못했습니다.")
    return parser.links[0]


def validate_winscp(path: Path, expected, powershell, *, install):
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise IntegrityError("WinSCP SHA-256 형식이 올바르지 않습니다.")
    location = str(path.resolve()).replace("'", "''")
    return powershell(f"$file='{location}'; $expected='{expected}';\n" + r"""
$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules')
$lock=[IO.File]::Open($file,'Open','Read','Read')
try {
    $sha=[Security.Cryptography.SHA256]::Create()
    try { $actual=[BitConverter]::ToString($sha.ComputeHash($lock)).Replace('-','') }
    finally { $sha.Dispose() }
    $sig=Get-AuthenticodeSignature -LiteralPath $file
    if ($actual -ne $expected -or $sig.Status -ne 'Valid') { throw 'WinSCP hash or signature validation failed' }
    $publisher=$sig.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName,$false)
    if ($publisher -ne ('Martin P' + [char]0x0159 + 'ikryl')) { throw "Unexpected WinSCP publisher: $publisher" }
""" + ("    (Start-Process -FilePath $file -ArgumentList '/NORESTART' -Wait -PassThru).ExitCode\n" if install else "    $publisher | ConvertTo-Json -Compress\n") +
                       "} finally { $lock.Dispose() }", timeout=None if install else 45)
