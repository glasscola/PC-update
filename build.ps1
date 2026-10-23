param([string]$BuildRoot = (Join-Path $PSScriptRoot '.build'))
$ErrorActionPreference = 'Stop'
$buildTools = Join-Path $BuildRoot 'tools'
New-Item -ItemType Directory -Path $buildTools -Force | Out-Null
python -m pip install --target $buildTools 'pyinstaller==6.22.3'
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller 설치 실패' }
$savedPythonPath = $env:PYTHONPATH
$savedCachePath = $env:PYINSTALLER_CONFIG_DIR
try {
    $env:PYTHONPATH = $buildTools
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $BuildRoot 'cache'
    $iconPath = Join-Path $PSScriptRoot 'app.ico'
    $versionPath = Join-Path $PSScriptRoot 'version_info.txt'
    python -m PyInstaller --noconfirm --onefile --windowed --name PCUpdateManager-v1.1 `
        --icon $iconPath --add-data "$iconPath;." --version-file $versionPath `
        --distpath (Join-Path $PSScriptRoot 'dist') --workpath (Join-Path $BuildRoot 'work') `
        --specpath $BuildRoot (Join-Path $PSScriptRoot 'app.py')
    if ($LASTEXITCODE -ne 0) { throw 'EXE 빌드 실패' }
} finally {
    $env:PYTHONPATH = $savedPythonPath
    $env:PYINSTALLER_CONFIG_DIR = $savedCachePath
}
