"""Select and verify updates through the machine's configured Windows Update service."""
import re

from core import BackendError, powershell


SESSION = """
$session = New-Object -ComObject Microsoft.Update.Session
$session.ClientApplicationID = 'PC Update Manager'
$search = $session.CreateUpdateSearcher()
"""
CRITERIA = "IsInstalled=0 and IsHidden=0 and Type='Driver'"
IDENTITY = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def scan_driver_updates():
    return powershell(SESSION + '$r=$search.Search("' + CRITERIA + '")\n' + r"""
if ($r.ResultCode -ne 2) { throw "Windows Update search result: $($r.ResultCode)" }
$rows = foreach($u in $r.Updates) {
    $version = ''
    if ($u.Title -match '(\d+(?:\.\d+){1,5})\s*$') { $version=$Matches[1] }
    [pscustomobject]@{id=$u.Identity.UpdateID;revision=$u.Identity.RevisionNumber;
        name=$u.Title;description=$u.Description;latest=$version;hardware=$u.DriverHardwareID;
        provider=$u.DriverProvider;class=$u.DriverClass;model=$u.DriverModel;
        eula=$u.EulaAccepted;optional=$u.BrowseOnly}
}
ConvertTo-Json -InputObject @($rows) -Depth 4 -Compress
""", timeout=120) or []


def install_driver_update(item, progress=lambda _: None):
    update_id = str(item["id"])
    revision = int(item["revision"])
    if not IDENTITY.fullmatch(update_id) or not 0 <= revision <= 2147483647:
        raise BackendError("Windows Update 식별자가 올바르지 않습니다. 다시 검사하세요.")
    identity = f"UpdateID='{update_id}' and RevisionNumber={revision}"
    expected_hardware = str(item.get("hardware") or "")
    if not re.fullmatch(r"[A-Za-z0-9\\_&.{}+ #\-]{0,512}", expected_hardware):
        raise BackendError("장치 하드웨어 ID가 올바르지 않습니다. 다시 검사하세요.")
    progress("Windows Update에서 적용 대상과 권한을 다시 확인합니다.")
    return powershell(SESSION + f"""
$r=$search.Search("({identity} and {CRITERIA})")
if ($r.ResultCode -ne 2) {{ throw "Windows Update search result: $($r.ResultCode)" }}
if ($r.Updates.Count -ne 1) {{
    $old=$search.Search("{identity} and IsInstalled=1")
    if ($old.ResultCode -ne 2) {{ throw "Windows Update verification result: $($old.ResultCode)" }}
    if ($old.Updates.Count -eq 1) {{ @{{state='installed'}} | ConvertTo-Json -Compress }}
    else {{ @{{state='changed'}} | ConvertTo-Json -Compress }}
    return
}}
$u=$r.Updates.Item(0)
$expectedHardware='{expected_hardware}'
if ($expectedHardware -and $u.DriverHardwareID -ne $expectedHardware) {{
    @{{state='changed'}} | ConvertTo-Json -Compress
    return
}}
if ($u.DriverClass -match 'Firmware' -or $u.Title -match 'Firmware|BIOS|UEFI') {{
    @{{state='firmware'}} | ConvertTo-Json -Compress
    return
}}
if (!$u.EulaAccepted -or $u.InstallationBehavior.CanRequestUserInput) {{
    @{{state='interactive'}} | ConvertTo-Json -Compress
    return
}}
$installer=$session.CreateUpdateInstaller()
if ($installer.IsBusy -or $installer.RebootRequiredBeforeInstallation) {{
    @{{state='waiting';reboot=$installer.RebootRequiredBeforeInstallation}} | ConvertTo-Json -Compress
    return
}}
$list=New-Object -ComObject Microsoft.Update.UpdateColl
[void]$list.Add($u)
$downloader=$session.CreateUpdateDownloader()
$downloader.Updates=$list
if (!$u.IsDownloaded) {{
    $download=$downloader.Download()
    if (!$u.IsDownloaded) {{
        $detail=$download.GetUpdateResult(0)
        @{{state='download';code=$detail.HResult;result=$detail.ResultCode}} | ConvertTo-Json -Compress
        return
    }}
}}
$installer.Updates=$list
$result=$installer.Install()
$detail=$result.GetUpdateResult(0)
@{{state='result';reboot=$detail.RebootRequired -or $result.RebootRequired;
    code=$detail.HResult;result=$detail.ResultCode}} | ConvertTo-Json -Compress
""", timeout=None)


def verify_driver_update(item):
    update_id = str(item["id"])
    revision = int(item["revision"])
    if not IDENTITY.fullmatch(update_id) or not 0 <= revision <= 2147483647:
        return False
    return powershell(SESSION + f"""
$r=$search.Search("UpdateID='{update_id}' and RevisionNumber={revision} and IsInstalled=1")
($r.ResultCode -eq 2 -and $r.Updates.Count -eq 1) | ConvertTo-Json -Compress
""", timeout=60) is True
