# Packaging Trove as a self-contained Windows app

This directory builds the **downloadable Trove app**: one folder a user can run
on a Windows machine with **no Python install and no manual setup**. Running it
starts the local dashboard on `127.0.0.1:7860` and opens the browser — the same
thing `start-harvestr.bat` does in a source checkout.

This implements §8 ("Distribution & download to their machine") of
[`docs/COMMERCIALIZATION_SPEC.md`](../docs/COMMERCIALIZATION_SPEC.md).

---

## What's here

| File | Purpose |
|------|---------|
| `trove_app.py` | Thin packaged entrypoint. Wires bundled binaries + a writable data dir, then launches `webui.py` and opens the browser. |
| `trove.spec` | PyInstaller spec (one-folder build). |
| `build.ps1` | Build driver: fetches ffmpeg/aria2c, runs PyInstaller, reports output. |
| `trove.iss` | *Optional* Inno Setup script to wrap the build in an installer. |
| `bin/` | ffmpeg/aria2c, **fetched at build time** — git-ignored, never committed. |
| `dist/`, `build/` | PyInstaller output — git-ignored. |

---

## Approach & trade-offs

**Chosen: PyInstaller one-folder (`onedir`) build, with an optional Inno Setup
installer on top.**

- **Why PyInstaller onedir over onefile:** a one-file exe unpacks the whole app
  to a temp dir on every launch (slow start, more AV false-positives, and it
  fights the recorder's existing battle with Windows Application Control /
  ffmpeg spawn-blocking noted in the spec). One-folder starts fast and keeps
  the bundled ffmpeg/aria2c as ordinary on-disk binaries.
- **Why PyInstaller over an embedded-Python zip:** the app has heavy native
  deps (`curl_cffi`, `cryptography`, `pyzmq`, `pynacl`) and lazy-loaded plugin
  trees (`yt_dlp` extractors, the vendored site modules). PyInstaller's
  dependency analysis + hooks handle these; a hand-rolled embedded Python would
  reinvent that.
- **Why Inno Setup is optional, not required:** the one-folder output is already
  runnable (zip it and ship). Inno adds Start-Menu/desktop shortcuts, a proper
  uninstaller, and a single-file download — nice for real distribution, not
  needed to validate the build.

**Known limitations of the frozen build (documented, not blocking):**

- **On-demand URL downloader, Tor helper, and dedupe** are triggered from the
  dashboard by re-launching a Python interpreter on a sibling `.py` script
  (`universal_downloader.py`, `tor_helper.py`, `dedupe.py`). In a frozen build
  there is no python.exe to re-launch, so those *secondary* buttons are inert.
  The **core live recorder + dashboard** (the product) works. Making those
  features relaunch the frozen exe is a follow-up.
- **Cloudflare-browser fleet (patchright/playwright):** the Python packages are
  bundled, but the Chromium binary is not (it's ~150 MB and versioned). On first
  use the browser is downloaded into `%APPDATA%\Trove\browsers` (persisted
  across upgrades). To pre-seed it offline, run once with network access or ship
  a separate browser pack. Sites that don't need the CF browser are unaffected.

---

## How to build

**Prerequisite:** Windows + a Python 3.11–3.13 environment that already has the
Trove dependencies installed (the same one that runs the recorder today is
ideal — then every native wheel is already resolved).

```powershell
# From the repo root. -InstallDeps also installs app deps + PyInstaller.
./packaging/build.ps1 -InstallDeps
```

Subsequent builds (deps already present, binaries cached):

```powershell
./packaging/build.ps1
```

Useful flags:

```powershell
./packaging/build.ps1 -Python "C:\path\to\python.exe"   # pick the interpreter
./packaging/build.ps1 -Clean                            # refetch ffmpeg/aria2c, wipe output
./packaging/build.ps1 -SkipBinaries                     # don't bundle ffmpeg/aria2c
```

The script:

1. Verifies the interpreter and PyInstaller.
2. Fetches **ffmpeg** (gyan.dev release-essentials, checksum-verified against
   the publisher's `.sha256` sidecar) and **aria2c 1.37.0** (official GitHub
   release) into `packaging/bin/`. aria2 ships no checksum sidecar, so pin its
   hash to make the download tamper-evident: set `$ARIA2_SHA256` in `build.ps1`
   or the `TROVE_ARIA2_SHA256` env var (get it once with
   `(Get-FileHash <zip> -Algorithm SHA256).Hash`); unset, the build warns and
   proceeds. These binaries are **not committed** — they're fetched fresh each
   clean build.
3. Runs PyInstaller against `trove.spec`.
4. Prints the output folder, exe path, and total size.

### Build it manually (without the script)

```powershell
# 1. Put ffmpeg.exe, ffprobe.exe, aria2c.exe into packaging/bin/ yourself, then:
pip install pyinstaller
pyinstaller packaging/trove.spec --noconfirm --distpath packaging/dist --workpath packaging/build
```

---

## What it outputs

```
packaging/dist/Trove/
├─ Trove.exe              ← double-click this
└─ _internal/
   ├─ (Python runtime + all deps)
   ├─ bin/
   │   ├─ ffmpeg.exe
   │   ├─ ffprobe.exe
   │   └─ aria2c.exe
   ├─ live_backend/       ← vendored StreaMonitor recorder (on-disk, by design)
   ├─ trove_license/data/ ← BIP39 wordlist + license PUBLIC key (verify-only)
   └─ sites.json, config.example.json, ...
```

Ship it by zipping `packaging/dist/Trove/`, or build the installer:

```powershell
# Needs Inno Setup 6+ (iscc on PATH). Produces packaging/dist/TroveSetup-<ver>.exe
iscc packaging/trove.iss
```

---

## How to run the result

Double-click **`Trove.exe`** (or install via `TroveSetup-*.exe` and use the
Start-Menu shortcut). It:

- starts the dashboard on `http://127.0.0.1:7860` and opens your browser;
- refuses to start a second copy if one is already serving that port;
- stores **all user data under `%APPDATA%\Trove`** — `config.json`, the
  tracked-model list, logs, the account keypair, and (by default) recordings
  under `%APPDATA%\Trove\Recordings`. Nothing user-specific is written into the
  app folder, so the install stays clean and upgradeable.

Command-line options:

```powershell
Trove.exe --port 8080        # use a different port
Trove.exe --no-browser       # start the server without opening a browser
Trove.exe --host 0.0.0.0     # bind all interfaces (see the security note below)
```

> **Security:** the dashboard has no authentication yet. Bind only to
> `127.0.0.1` (the default) unless you've put an auth/reverse-proxy layer in
> front — see spec §9. The "add from browser" bookmarklet posts to this local
> origin, so keep it local.

### Where runtime files live (and why they're not in the bundle)

| Data | Location | Set by |
|------|----------|--------|
| Dashboard config | `%APPDATA%\Trove\config.json` | `TROVE_HOME` (webui.py) |
| Tracked-model list | `%APPDATA%\Trove\live_models.json` | `STRMNTR_CONFIG_PATH` |
| Recordings | `%APPDATA%\Trove\Recordings` | `HARVESTR_LIVE_DEFAULT` |
| Logs | `%APPDATA%\Trove\logs` | `HARVESTR_LOG_DIR` |
| Account keypair | `%APPDATA%\Trove` | `trove_license` (already used this path) |
| CF browser | `%APPDATA%\Trove\browsers` | `PLAYWRIGHT_BROWSERS_PATH` |

`trove_app.py` sets these env vars (which the recorder already honours) before
importing `webui`, so **no recorder runtime behavior changed** — the only code
edit was making `webui.py` resolve its data dir from `TROVE_HOME` when frozen
(dev checkouts behave exactly as before).

To relocate everything (e.g. a bigger drive for recordings):

```powershell
$env:TROVE_HOME = "D:\TroveData"; Trove.exe
```

---

## Code-signing (TODO)

This build is **unsigned**. Consequences:

- Windows **SmartScreen** shows "Windows protected your PC" on first run of the
  exe/installer until enough reputation accrues.
- Some **AV engines** flag unsigned PyInstaller bundles (generic heuristics).
  This compounds the recorder's existing Application-Control / ffmpeg
  spawn-blocking friction (spec §8/§9).

When a code-signing certificate is available (an **OV/EV Authenticode** cert;
EV gives instant SmartScreen reputation), sign both the exe and the installer:

```powershell
# Sign the app exe (and ideally the bundled binaries) with SignTool:
signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
    /f cert.pfx /p <password> packaging\dist\Trove\Trove.exe
```

For the installer, add a `SignTool` directive to `[Setup]` in `trove.iss` so
Inno signs the output automatically. **Do not commit the certificate** (`.pfx`/
`.p12`) — it's git-ignored here; keep it in a secret store / CI signing step.

Auto-update (spec §8) — "check the license service for the latest signed build"
— is a later phase and not implemented here.
