#ifndef MyAppVersion
  #define MyAppVersion "1.0.5"
#endif

[Setup]
AppId={{8E5F2C9A-3D4B-4A1E-9C7F-2B6D8E4A1055}
AppName=Arrow AI Studio
AppVersion={#MyAppVersion}
AppPublisher=Arrow's Development Hub
AppPublisherURL=https://github.com/SHAYAK-ARROW/arrow-ai-studio
AppSupportURL=https://github.com/SHAYAK-ARROW/arrow-ai-studio/issues
DefaultDirName={autopf}\ArrowAIStudio
DefaultGroupName=Arrow AI Studio
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=ArrowAIStudio-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\ArrowAIStudio.exe
LicenseFile=..\LICENSE
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\arrow-ai-studio-windows.exe"; DestDir: "{app}"; DestName: "ArrowAIStudio.exe"; Flags: ignoreversion

[Icons]
Name: "{group}\Arrow AI Studio"; Filename: "{app}\ArrowAIStudio.exe"
Name: "{group}\Uninstall Arrow AI Studio"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Arrow AI Studio"; Filename: "{app}\ArrowAIStudio.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ArrowAIStudio.exe"; Description: "{cm:LaunchProgram,Arrow AI Studio}"; Flags: nowait postinstall skipifsilent
