#ifndef MyAppVersion
  #define MyAppVersion "1.0.13"
#endif

[Setup]
AppId={{8E5F2C9A-3D4B-4A1E-9C7F-2B6D8E4A1055}
AppName=Arrow AI Studio
AppVersion={#MyAppVersion}
AppPublisher=Arrow's Development Hub
AppPublisherURL=https://github.com/Arrows-Development-Hub/arrow-ai-studio
AppSupportURL=https://github.com/Arrows-Development-Hub/arrow-ai-studio/issues
DefaultDirName={autopf}\ArrowAIStudio
DefaultGroupName=Arrow AI Studio
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=ArrowAIStudio-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=arrow_ai_studio.ico
UninstallDisplayIcon={app}\ArrowAIStudio.exe
LicenseFile=..\LICENSE
CloseApplications=yes
ChangesEnvironment=yes

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "addtopath"; Description: "Add Arrow AI Studio to PATH (run from terminal as 'ArrowAIStudio')"; GroupDescription: "Terminal & System:"

[Files]
Source: "..\dist\arrow-ai-studio-windows.exe"; DestDir: "{app}"; DestName: "ArrowAIStudio.exe"; Flags: ignoreversion

[Icons]
Name: "{group}\Arrow AI Studio"; Filename: "{app}\ArrowAIStudio.exe"
Name: "{group}\Uninstall Arrow AI Studio"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Arrow AI Studio"; Filename: "{app}\ArrowAIStudio.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ArrowAIStudio.exe"; Description: "{cm:LaunchProgram,Arrow AI Studio}"; Flags: nowait postinstall skipifsilent

[Code]
const
  EnvKey = 'Environment';

function NeedsAddPath(Param: string): Boolean;
var
  OrigPath: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath) then
  begin
    Result := True;
    Exit;
  end;
  Result := Pos(';' + Uppercase(Param) + ';', ';' + Uppercase(OrigPath) + ';') = 0;
end;

procedure AddDirToUserPath(Dir: string);
var
  OrigPath: string;
begin
  if not NeedsAddPath(Dir) then
    Exit;
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath) then
    OrigPath := '';
  if (OrigPath <> '') and (OrigPath[Length(OrigPath)] <> ';') then
    OrigPath := OrigPath + ';';
  RegWriteExpandStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath + Dir);
end;

procedure RemoveDirFromUserPath(Dir: string);
var
  OrigPath, WrappedOrig, WrappedUpper, UpperDir: string;
  P: Integer;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', OrigPath) then
    Exit;
  WrappedOrig := ';' + OrigPath + ';';
  WrappedUpper := Uppercase(WrappedOrig);
  UpperDir := ';' + Uppercase(Dir) + ';';
  P := Pos(UpperDir, WrappedUpper);
  if P > 0 then
  begin
    Delete(WrappedOrig, P, Length(UpperDir) - 1);
    if (Length(WrappedOrig) > 0) and (WrappedOrig[1] = ';') then
      Delete(WrappedOrig, 1, 1);
    if (Length(WrappedOrig) > 0) and (WrappedOrig[Length(WrappedOrig)] = ';') then
      Delete(WrappedOrig, Length(WrappedOrig), 1);
    RegWriteExpandStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', WrappedOrig);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('addtopath') then
    AddDirToUserPath(ExpandConstant('{app}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    RemoveDirFromUserPath(ExpandConstant('{app}'));
end;
