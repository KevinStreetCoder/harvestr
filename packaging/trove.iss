; ============================================================================
;  Trove — Inno Setup installer script (optional wrapper around the PyInstaller
;  one-folder build in packaging/dist/Trove).
;
;  Build steps:
;    1. ./packaging/build.ps1 -InstallDeps      (produces packaging/dist/Trove/)
;    2. Compile this script with Inno Setup 6+   (iscc packaging/trove.iss)
;       -> produces packaging/dist/TroveSetup-<version>.exe
;
;  The installer copies the app into Program Files, adds Start-Menu / optional
;  desktop shortcuts, and registers an uninstaller. The user's runtime data
;  (%APPDATA%\Trove: config, keys, recordings) is created at first run and is
;  deliberately LEFT IN PLACE on uninstall.
;
;  CODE-SIGNING: this produces an UNSIGNED installer. Unsigned installers trip
;  Windows SmartScreen ("Windows protected your PC") and some AV engines. See
;  packaging/README.md -> "Code-signing (TODO)" for the signing step to add
;  once a certificate is available (SignTool.exe + [Setup] SignTool directive).
; ============================================================================

#define MyAppName "Trove"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "Trove"
#define MyAppExeName "Trove.exe"

[Setup]
AppId={{B8E2C4A1-7D3F-4E9A-9C21-TROVE0000001}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; Install per-machine (Program Files). Change to "lowest" + {localappdata} for
; a non-admin, per-user install.
PrivilegesRequired=admin
OutputDir=dist
OutputBaseFilename=TroveSetup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; The entire PyInstaller one-folder output. Build it first with build.ps1.
Source: "dist\Trove\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

; NOTE: no [UninstallDelete] for {userappdata}\Trove — we never delete the
; user's recordings, config or account keys on uninstall.
