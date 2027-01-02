$ErrorActionPreference = 'Continue'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir '..\..')).Path
$BackendVenvPy = Join-Path $RepoRoot 'backend\.venv\Scripts\python.exe'
$SpecFile = Join-Path $ScriptDir 'aof_sidecar.spec'
$BuildDir = Join-Path $ScriptDir 'build'
$DistDir = Join-Path $ScriptDir 'dist'
$TargetSidecarDir = Join-Path $RepoRoot 'desktop\src-tauri\sidecar'

if (-not (Test-Path $BackendVenvPy)) {
    Write-Error "Backend virtualenv Python not found at $BackendVenvPy"
    exit 1
}

Write-Host '[aof-sidecar] Checking PyInstaller in backend\.venv ...'
& $BackendVenvPy -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host '[aof-sidecar] Installing PyInstaller into backend\.venv ...'
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if ($uv) {
        & $uv.Source pip install --python $BackendVenvPy pyinstaller
    } else {
        & $BackendVenvPy -m pip install pyinstaller
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Error 'Failed to install PyInstaller'
        exit 1
    }
}

Write-Host '[aof-sidecar] Building standalone unified sidecar (backend + hostd + mcp + eval + import-failures)...'
& $BackendVenvPy -m PyInstaller --noconfirm --clean --workpath $BuildDir --distpath $DistDir $SpecFile
if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller build failed with exit code $LASTEXITCODE"
    exit 1
}

$BuiltBundle = Join-Path $DistDir 'aof-sidecar'
if (-not (Test-Path (Join-Path $BuiltBundle 'aof-sidecar.exe'))) {
    Write-Error "Expected $BuiltBundle\aof-sidecar.exe not found"
    exit 1
}

Write-Host "[aof-sidecar] Staging sidecar into $TargetSidecarDir ..."
if (Test-Path $TargetSidecarDir) {
    Get-ChildItem -Force $TargetSidecarDir | Where-Object { $_.Name -ne 'README.txt' } | Remove-Item -Recurse -Force
} else {
    New-Item -ItemType Directory -Force -Path $TargetSidecarDir | Out-Null
}
Copy-Item -Path (Join-Path $BuiltBundle '*') -Destination $TargetSidecarDir -Recurse -Force

$SidecarExe = Join-Path $TargetSidecarDir 'aof-sidecar.exe'
Write-Host '[aof-sidecar] Smoke-testing frozen subcommands (backend / hostd / mcp / eval / import-failures)...'
foreach ($role in @('backend', 'hostd', 'mcp', 'eval', 'import-failures')) {
    & $SidecarExe $role --help | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Smoke test failed for: aof-sidecar.exe $role --help"
        exit 1
    }
}

$JenkinsSrc = Join-Path $RepoRoot 'infrastructure\jenkins'
$JenkinsDst = Join-Path $RepoRoot 'desktop\src-tauri\ci-stack\jenkins'
if (Test-Path $JenkinsSrc) {
    Write-Host "[aof-sidecar] Syncing self-contained CI stack templates into $JenkinsDst ..."
    if (Test-Path $JenkinsDst) { Remove-Item -Recurse -Force $JenkinsDst }
    Copy-Item -Path $JenkinsSrc -Destination $JenkinsDst -Recurse -Force
}

Write-Host "[aof-sidecar] Standalone sidecar & CI stack templates ready at $SidecarExe"
exit 0
