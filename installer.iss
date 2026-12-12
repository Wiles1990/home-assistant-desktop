; HA Desktop installer (Inno Setup 6)
#define AppName "HA Desktop"
#define AppVersion "1.5.1"
#define BuildDir GetEnv("LOCALAPPDATA") + "\HADesktop\build\dist\HA Desktop"

[Setup]
AppId={{6F3C2B1E-8A47-4D2C-9E51-4B7A0C1D9F21}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=HA Desktop contributors
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=Output
OutputBaseFilename=HA-Desktop-Setup-{#AppVersion}
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\HA Desktop.exe
LicenseFile=LICENSE
InfoAfterFile=SETUP.txt
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
AppMutex=HADesktopSingleInstance
CloseApplications=yes
#ifdef SIGN
SignTool=had
SignedUninstaller=yes
#endif

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "startup"; Description: "Start HA Desktop when I sign in to Windows"; GroupDescription: "Startup:"

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "SETUP.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\HA Desktop.exe"
Name: "{group}\{#AppName} setup guide"; Filename: "{app}\SETUP.txt"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\HA Desktop.exe"; Tasks: desktopicon

[Registry]
; same value the in-app "Start with Windows" toggle uses
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\HA Desktop.exe"""; Tasks: startup; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueName: "{#AppName}"; Flags: uninsdeletevalue dontcreatekey

[Run]
Filename: "{app}\HA Desktop.exe"; Description: "Launch HA Desktop now"; Flags: nowait postinstall skipifsilent
