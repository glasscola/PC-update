"""HWiNFO's signed Windows installer, delivered by its published SAC mirror."""
import hashlib
import re
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from version import VERSION


PACKAGE = "REALiX.HWiNFO"
SOURCE = "HWiNFO 공식 배포"
CATALOG = "https://www.sac.sk/files.php?d=13&l=H"
VERIFIED = {
    "8.54": "16281ec83a69a720beac8e2a1dad606fb2eaf4757bb02c7752b72ee2c26ee243",
    "8.60": "a91126cf6bdba645da00b95be7ca54157666391798042bb2037bc23bffe791f9",
}
MAX_BYTES = 80 * 1024 * 1024


def version_key(value):
    if not re.fullmatch(r"[1-9]\d?\.\d{2}", str(value)):
        return ()
    return tuple(map(int, value.split(".")))


def installed_version():
    import winreg
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\HWiNFO® 64_is1"
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | view) as entry:
                return str(winreg.QueryValueEx(entry, "DisplayVersion")[0]).strip()
        except OSError:
            continue
    return ""


class MirrorRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in {"www.sac.sk", "www.hwinfo.com"}:
            raise OSError("공식 배포 도메인 밖으로 연결되어 다운로드를 중단했습니다.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, timeout):
    request = urllib.request.Request(url, headers={"User-Agent": "PCUpdateManager/" + VERSION})
    return urllib.request.build_opener(MirrorRedirect()).open(request, timeout=timeout)


def offered_version():
    # Keep the last release that was verified during packaging available offline.
    choices = list(VERIFIED)
    try:
        with fetch(CATALOG, 8) as response:
            page = response.read(512_000).decode("ascii", errors="ignore")
        choices.extend(f"{major}.{minor}" for major, minor in
                       re.findall(r"\bhwi_([1-9]\d?)(\d{2})x\.exe\b", page, re.I))
    except OSError:
        pass
    return max(choices, key=version_key)


def merge_offers(rows):
    current = installed_version()
    if not version_key(current):
        return rows
    latest = offered_version()
    old = next((p for p in rows if p["id"].casefold() == PACKAGE.casefold()), None)
    if old and (not version_key(old["latest"]) or version_key(old["latest"]) >= version_key(latest)):
        return rows
    merged = [p for p in rows if p is not old]
    if version_key(latest) > version_key(current):
        merged.append(dict(id=PACKAGE, source=SOURCE, current=current, latest=latest,
                           name=(old or {}).get("name", "HWiNFO® 64")))
    return merged


def urls(version):
    if not version_key(version):
        raise ValueError("HWiNFO 대상 버전을 읽을 수 없습니다.")
    digits = version.replace(".", "")
    return (f"https://www.sac.sk/download/utildiag/hwi_{digits}x.exe",
            f"https://www.hwinfo.com/files/hwi64_{digits}.exe")


def fetch_installer(url, dest, version):
    digest = hashlib.sha256()
    total = 0
    with fetch(url, 30) as response, dest.open("wb") as stream:
        while chunk := response.read(256 * 1024):
            total += len(chunk)
            if total > MAX_BYTES:
                raise ValueError("설치 파일 크기가 허용 범위를 넘었습니다.")
            digest.update(chunk)
            stream.write(chunk)
    if version in VERIFIED and digest.hexdigest() != VERIFIED[version]:
        raise ValueError("공식 설치 파일의 SHA-256이 확인된 값과 다릅니다.")
    return digest.hexdigest()


def validate_and_run(path, version, digest, powershell, *, install):
    if not version_key(version) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("설치 파일 검증 인자가 잘못되었습니다.")
    quoted = str(path.resolve()).replace("'", "''")
    # Keep the file read-locked through validation and the installer's exit.
    validation = r"""
$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules')
$lock=[IO.File]::Open($file,'Open','Read','Read')
try {
    $algorithm=[Security.Cryptography.SHA256]::Create()
    try { $sum=[BitConverter]::ToString($algorithm.ComputeHash($lock)).Replace('-','') }
    finally { $algorithm.Dispose() }
    $sig=Get-AuthenticodeSignature -LiteralPath $file
    $info=(Get-Item -LiteralPath $file).VersionInfo
    if ($sum -ne $expectedHash -or $sig.Status -ne 'Valid') { throw 'SHA-256 / Authenticode verification failed' }
    $signer=$sig.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName,$false)
    if ($signer -ne 'REALiX, s.r.o.' -or $info.ProductName.Trim() -ne 'HWiNFO' -or
        $info.ProductVersion.Trim() -ne $expectedVersion -or $info.FileDescription.Trim() -notmatch '^HWiNFO.?\s+64 Installer$') {
        throw 'Unexpected HWiNFO publisher, product, installer type or version'
    }
"""
    action = r"""
    $process=Start-Process -FilePath $file -Verb RunAs -ArgumentList '/SILENT','/NORESTART','/NOCLOSEAPPLICATIONS' -Wait -PassThru
    $process.ExitCode | ConvertTo-Json -Compress
""" if install else "    $info.ProductVersion.Trim() | ConvertTo-Json -Compress\n"
    script = f"$file='{quoted}'; $expectedHash='{digest}'; $expectedVersion='{version}';\n"
    return powershell(script + validation + action + "} finally { $lock.Dispose() }", timeout=None if install else 45)


def apply_update(version, powershell, log, *, install=True):
    errors = []
    with tempfile.TemporaryDirectory(prefix="PCUpdateManager-HWiNFO-") as directory:
        dest = Path(directory) / "hwinfo-setup.exe"
        for url in urls(version):
            try:
                digest = fetch_installer(url, dest, version)
                validate_and_run(dest, version, digest, powershell, install=False)
            except (OSError, ValueError, RuntimeError) as exc:
                errors.append(f"{url} · {exc}")
                log(errors[-1])
                continue
            log(f"HWiNFO {version} · {url} · 서명 확인 · SHA-256 {digest}")
            if not install:
                return 0
            # An installer that has already started must never be launched a second time on error.
            return validate_and_run(dest, version, digest, powershell, install=True)
    raise RuntimeError("요청한 버전의 공식 설치 파일을 확인하지 못했습니다.\n" + "\n".join(errors) +
                       "\n전체 검사에서 현재 배포 버전을 확인하세요.")
