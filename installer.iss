; Inno Setup script — builds DeepCommit-Setup-<version>.exe from the PyInstaller output in dist\DeepCommit
#define MyAppName "DeepCommit"
#ifndef MyAppVersion
  #define MyAppVersion "2.4"
#endif

[Setup]
AppId={{7C2D8E41-5B0A-4E6F-9A3D-1F4B6C8E2A57}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=NooshinLab
VersionInfoCompany=NooshinLab
VersionInfoProductName={#MyAppName}
VersionInfoDescription={#MyAppName} Setup
VersionInfoVersion={#MyAppVersion}.0.0
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=installer-out
OutputBaseFilename=DeepCommit-Setup-{#MyAppVersion}
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\DeepCommit.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "startup"; Description: "Start DeepCommit in the background with Windows (needed for the commit-inbox watcher and scheduled auto-commits)"; GroupDescription: "Shortcuts:"

[Files]
Source: "dist\DeepCommit\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\DeepCommit.exe"; AppUserModelID: "DeepCommit.App"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\DeepCommit.exe"; Tasks: desktopicon
Name: "{userstartup}\{#MyAppName}"; Filename: "{app}\DeepCommit.exe"; Parameters: "--no-browser"; Tasks: startup

[Run]
Filename: "{app}\DeepCommit.exe"; Description: "Launch DeepCommit"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM DeepCommit.exe"; Flags: runhidden; RunOnceId: "KillDeepCommit"

[Code]
// DeepCommit runs windowless in the background (startup task / watcher), so Setup's
// "close applications" cannot find a window to close. Kill it explicitly before copying files.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM DeepCommit.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(1500);
  Result := '';
end;
