<#
.SYNOPSIS
    Build the self-contained Trove Windows app with PyInstaller.

.DESCRIPTION
    Produces packaging/dist/Trove/ containing Trove.exe plus everything the
    recorder needs (Python runtime, deps, the vendored live backend, and the
    bundled ffmpeg/aria2c binaries). No Python install is required to RUN the
    result.

    Large binaries (ffmpeg, aria2c) are fetched from their official sources at
    build time into packaging/bin/ and are NOT committed to git. User runtime
    files (config.json, cookies, keys, recordings) are never bundled.

.PARAMETER Python
    Python interpreter to build with. Default: "python". Use the SAME
    environment that already runs Trove, so every dependency is present.

.PARAMETER InstallDeps
    pip-install the app requirements + PyInstaller into the chosen interpreter
    before building. Omit if that environment already has them.

.PARAMETER Clean
    Re-download ffmpeg/aria2c and wipe previous build/dist output first.

.PARAMETER SkipBinaries
    Do not fetch ffmpeg/aria2c (build an app that relies on them being on PATH).
    Not recommended for a distributable build.

.EXAMPLE
    ./packaging/build.ps1 -InstallDeps
.EXAMPLE
    ./packaging/build.ps1 -Python "C:\Path\to\python.exe" -Clean
#>
[CmdletBinding()]
param(
    [string]$Python = "python",
    [switch]$InstallDeps,
    [switch]$Clean,
    [switch]$SkipBinaries
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # faster Invoke-WebRequest

# Pinned sources (official upstream builds).
$FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
$FFMPEG_SHA_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"
$ARIA2_VERSION = "1.37.0"
$ARIA2_URL = "https://github.com/aria2/aria2/releases/download/release-$ARIA2_VERSION/aria2-$ARIA2_VERSION-win-64bit-build1.zip"
# aria2 publishes no .sha256 sidecar, so pin the release zip's hash here to make
# the download tamper-evident. Leave blank to skip (a warning is printed). Get it
# once from a trusted copy: (Get-FileHash aria2-1.37.0-win-64bit-build1.zip -Algorithm SHA256).Hash
$ARIA2_SHA256 = $env:TROVE_ARIA2_SHA256   # or hard-code the pinned value here

$PkgDir  = $PSScriptRoot
$RepoDir = Split-Path -Parent $PkgDir
$BinDir  = Join-Path $PkgDir "bin"
$DistDir = Join-Path $PkgDir "dist"
$WorkDir = Join-Path $PkgDir "build"
$Spec    = Join-Path $PkgDir "trove.spec"

function Write-Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }

# ── 0. Sanity ─────────────────────────────────────────────────────────────────
Write-Step "Using Python: $Python"
& $Python --version
if ($LASTEXITCODE -ne 0) { throw "Python not found: $Python" }

if ($Clean) {
    Write-Step "Clean: removing previous build/dist and cached binaries"
    foreach ($d in @($DistDir, $WorkDir, $BinDir)) {
        if (Test-Path $d) { Remove-Item -Recurse -Force $d }
    }
}

# ── 1. Dependencies ────────────────────────────────────────────────────────────
if ($InstallDeps) {
    Write-Step "Installing app requirements + PyInstaller"
    & $Python -m pip install --upgrade pip
    & $Python -m pip install -r (Join-Path $RepoDir "requirements.txt")
    # Deps imported by the vendored live backend / optional features that are
    # not in the root requirements.txt:
    & $Python -m pip install psutil m3u8 "websocket-client" beautifulsoup4 `
        colorama termcolor terminaltables filelock pynacl pyzmq `
        browser_cookie3 patchright playwright
    & $Python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

Write-Step "Verifying PyInstaller is available"
& $Python -c "import PyInstaller, sys; print('PyInstaller', PyInstaller.__version__)"
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller is not installed in '$Python'. Re-run with -InstallDeps."
}

# ── 2. Fetch ffmpeg + aria2c into packaging/bin ────────────────────────────────
function Get-Zip($url, $outFile) {
    Write-Host "    downloading $url"
    Invoke-WebRequest -Uri $url -OutFile $outFile -UseBasicParsing
}

function Expand-And-Grab($zip, $pattern, $dest) {
    $tmp = Join-Path $env:TEMP ("trove_pkg_" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    try {
        Expand-Archive -Path $zip -DestinationPath $tmp -Force
        $found = Get-ChildItem -Path $tmp -Recurse -Filter $pattern | Select-Object -First 1
        if ($null -eq $found) { throw "Could not find $pattern inside $zip" }
        Copy-Item $found.FullName -Destination $dest -Force
        Write-Host "    -> $dest"
    } finally {
        Remove-Item -Recurse -Force $tmp
    }
}

if (-not $SkipBinaries) {
    New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
    $ffmpegExe = Join-Path $BinDir "ffmpeg.exe"
    $ffprobeExe = Join-Path $BinDir "ffprobe.exe"
    $aria2Exe  = Join-Path $BinDir "aria2c.exe"

    if ((Test-Path $ffmpegExe) -and (Test-Path $ffprobeExe)) {
        Write-Step "ffmpeg already present in packaging/bin (use -Clean to refetch)"
    } else {
        Write-Step "Fetching ffmpeg (gyan.dev release-essentials)"
        $zip = Join-Path $env:TEMP "trove_ffmpeg.zip"
        Get-Zip $FFMPEG_URL $zip
        # Verify against the publisher's .sha256 sidecar (best-effort).
        try {
            $expected = (Invoke-WebRequest -Uri $FFMPEG_SHA_URL -UseBasicParsing).Content.Trim().Split()[0]
            $actual = (Get-FileHash -Path $zip -Algorithm SHA256).Hash.ToLower()
            if ($expected.ToLower() -ne $actual) {
                throw "ffmpeg SHA256 mismatch! expected=$expected actual=$actual"
            }
            Write-Host "    sha256 OK ($actual)"
        } catch {
            Write-Warning "Could not verify ffmpeg checksum: $_"
        }
        Expand-And-Grab $zip "ffmpeg.exe" $ffmpegExe
        Expand-And-Grab $zip "ffprobe.exe" $ffprobeExe
        Remove-Item -Force $zip
    }

    if (Test-Path $aria2Exe) {
        Write-Step "aria2c already present in packaging/bin (use -Clean to refetch)"
    } else {
        Write-Step "Fetching aria2c $ARIA2_VERSION (github.com/aria2/aria2)"
        $zip = Join-Path $env:TEMP "trove_aria2.zip"
        Get-Zip $ARIA2_URL $zip
        # Verify against the pinned hash when one is set (aria2 has no sidecar).
        if ($ARIA2_SHA256) {
            $actual = (Get-FileHash -Path $zip -Algorithm SHA256).Hash.ToLower()
            if ($ARIA2_SHA256.ToLower() -ne $actual) {
                throw "aria2 SHA256 mismatch! expected=$ARIA2_SHA256 actual=$actual"
            }
            Write-Host "    sha256 OK ($actual)"
        } else {
            Write-Warning "No pinned aria2 SHA256 (set `$ARIA2_SHA256 or TROVE_ARIA2_SHA256 to verify). Download NOT checksum-verified."
        }
        Expand-And-Grab $zip "aria2c.exe" $aria2Exe
        Remove-Item -Force $zip
    }

    Write-Step "Bundled binaries:"
    Get-ChildItem $BinDir | ForEach-Object { Write-Host ("    {0,-14} {1,10:N0} bytes" -f $_.Name, $_.Length) }
} else {
    Write-Warning "SkipBinaries: ffmpeg/aria2c will NOT be bundled."
}

# ── 3. Build ────────────────────────────────────────────────────────────────────
Write-Step "Running PyInstaller"
& $Python -m PyInstaller $Spec --noconfirm --distpath $DistDir --workpath $WorkDir
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

# ── 4. Report ────────────────────────────────────────────────────────────────────
$appDir = Join-Path $DistDir "Trove"
$exe = Join-Path $appDir "Trove.exe"
if (-not (Test-Path $exe)) { throw "Build finished but $exe is missing." }

$size = (Get-ChildItem -Recurse $appDir | Measure-Object -Property Length -Sum).Sum
$sizeMB = [math]::Round($size / 1MB, 1)

Write-Step "BUILD COMPLETE"
Write-Host "  App folder : $appDir"
Write-Host "  Executable : $exe"
Write-Host ("  Total size : {0} MB" -f $sizeMB)
Write-Host ""
Write-Host "  Run it:      `"$exe`""
Write-Host "  (opens http://127.0.0.1:7860 and the dashboard in your browser)"
Write-Host ""
Write-Host "  To make an installer, see packaging/trove.iss (Inno Setup)." -ForegroundColor DarkGray
