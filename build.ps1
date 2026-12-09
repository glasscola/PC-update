param([string]$BuildRoot = (Join-Path $PSScriptRoot '.build'))
# Python tools write progress to stderr; failures are judged by exit codes below.
$ErrorActionPreference = 'Continue'
# The version lives only in version.py. This writes version_info.txt and names the EXE from it.
$version = (python (Join-Path $PSScriptRoot 'make_version_info.py')).Trim()
if ($LASTEXITCODE -ne 0 -or -not $version) { throw 'Could not read version.py' }
python -m unittest discover -s $PSScriptRoot -p 'test_*.py' -q
if ($LASTEXITCODE -ne 0) { throw 'Tests failed. Build stopped.' }
$buildTools = Join-Path $BuildRoot 'tools'
New-Item -ItemType Directory -Path $buildTools -Force | Out-Null
python -m pip install --target $buildTools 'pyinstaller==6.22.3'
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller install failed' }
$savedPythonPath = $env:PYTHONPATH
$savedCachePath = $env:PYINSTALLER_CONFIG_DIR
$name = "PCUpdateManager-$version"
$dist = Join-Path $PSScriptRoot 'dist'
try {
    $env:PYTHONPATH = $buildTools
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $BuildRoot 'cache'
    $iconPath = Join-Path $PSScriptRoot 'app.ico'
    $versionPath = Join-Path $PSScriptRoot 'version_info.txt'
    python -m PyInstaller --noconfirm --onefile --windowed --name $name `
        --icon $iconPath --add-data "$iconPath;." --version-file $versionPath `
        --distpath $dist --workpath (Join-Path $BuildRoot 'work') `
        --specpath $BuildRoot (Join-Path $PSScriptRoot 'app.py')
    if ($LASTEXITCODE -ne 0) { throw 'EXE build failed' }
} finally {
    $env:PYTHONPATH = $savedPythonPath
    $env:PYINSTALLER_CONFIG_DIR = $savedCachePath
}
$exe = Join-Path $dist "$name.exe"
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $exe).Hash.ToLower()
"$hash  $name.exe" | Out-File -Encoding ascii (Join-Path $dist "SHA256SUMS-$version.txt")
Write-Output "$exe"
Write-Output "SHA-256 $hash"
