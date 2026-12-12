; DesktopAgent (Jarvis-Lite) - Windows Setup Installer (Inno Setup 6)
; Compile: ISCC.exe installer.iss   ->  dist\DesktopAgent_Setup.exe

#define MyAppName "DesktopAgent"
#define MyAppVersion "2.0.0"
#define MyAppPublisher "DesktopAgent"
#define MyAppExeName "DesktopAgent.exe"

[Setup]
AppId={{8F3A5C2E-7B41-4D9A-9E26-3C5B7A1D4F80}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\DesktopAgent
DefaultGroupName=DesktopAgent
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
OutputDir=dist
OutputBaseFilename=DesktopAgent_Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=app_icon.ico
UninstallDisplayIcon={app}\DesktopAgent.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "dist\DesktopAgent.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\DesktopAgent"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\DesktopAgent"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent
