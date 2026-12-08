; Complaint Agent Windows installer (V2.1 P8). Built by installer\build.ps1; do not compile by hand.
;
; - Bundles the official Python embeddable package: users do not need to install Python.
; - Per-user install by default (no admin, no UAC). Program files only; data lives in
;   %LOCALAPPDATA%\ComplaintAgent\data and is never written by the installer.
; - Upgrade: stops the running server of this install, replaces program files, keeps data.
;   The server backs up the database before migrating (DATA_DIR\backups\pre-upgrade-*.db).
; - Uninstall: keeps data unless the user explicitly answers Yes (default No; silent uninstall keeps it).
; - Not code-signed: Windows SmartScreen may warn ("unknown publisher").

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef VersionNum
  #define VersionNum AppVersion
#endif
#ifndef BuildDir
  #define BuildDir "..\build\win\app"
#endif
#ifndef OutDir
  #define OutDir "..\dist"
#endif

[Setup]
AppId={{4F7C2B9E-6A1D-4C3E-9B58-2E0D7A61C0F5}
AppName=Complaint Agent
AppVersion={#AppVersion}
AppVerName=Complaint Agent {#AppVersion}
AppPublisher=Complaint Agent
VersionInfoVersion={#VersionNum}
DefaultDirName={autopf}\ComplaintAgent
DefaultGroupName=Complaint Agent
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutDir}
OutputBaseFilename=ComplaintAgent-Setup-{#AppVersion}-x64
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
LicenseFile=..\LICENSE
UninstallDisplayName=Complaint Agent
UninstallDisplayIcon={app}\python\python.exe
; Upgrade shutdown is handled explicitly below. Do not ask Restart Manager
; to close unrelated applications or processes sharing a console.
CloseApplications=no
RestartApplications=no
SetupLogging=yes

[Languages]
Name: "chinesesimp"; MessagesFile: "lang\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
chinesesimp.LaunchNow=启动 Complaint Agent
english.LaunchNow=Start Complaint Agent
chinesesimp.StopApp=停止 Complaint Agent
english.StopApp=Stop Complaint Agent
chinesesimp.OpenData=Complaint Agent 数据目录
english.OpenData=Complaint Agent data folder
chinesesimp.DeleteData=是否同时删除数据目录？%n%n%1%n%n其中包含数据库、配置和升级备份，删除后无法恢复。%n建议选择“否”保留数据。
english.DeleteData=Also delete the data folder?%n%n%1%n%nIt holds the database, settings and upgrade backups and cannot be recovered.%nChoose No to keep it.
chinesesimp.DataKept=数据已保留在：%n%1%n%n重新安装后会继续使用这些数据。
english.DataKept=Your data was kept in:%n%1%n%nReinstalling will use it again.

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[InstallDelete]
; Upgrade: remove the previous version's program files first so deleted modules do not linger.
; Data is not under {app}, so it is never touched here.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\server"

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Complaint Agent"; Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"""; WorkingDir: "{app}"
Name: "{group}\{cm:StopApp}"; Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"" --stop"; WorkingDir: "{app}"
Name: "{group}\{cm:OpenData}"; Filename: "{win}\explorer.exe"; Parameters: """{localappdata}\ComplaintAgent\data"""
Name: "{group}\{cm:UninstallProgram,Complaint Agent}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Complaint Agent"; Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"""; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"""; WorkingDir: "{app}"; Description: "{cm:LaunchNow}"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"" --stop --data-dir ""{code:StopDataDir}"""; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "StopServer"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\server"

[Code]
function StopDataDir(Param: String): String;
begin
  Result := ExpandConstant('{param:CADataDir|}');
  if Result = '' then
    Result := GetEnv('DATA_DIR');
  if Result = '' then
  begin
    Result := GetEnv('LOCALAPPDATA');
    if Result = '' then
      Result := ExpandConstant('{localappdata}');
    Result := AddBackslash(Result) + 'ComplaintAgent\data';
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Rc: Integer;
  Exe, Launcher: String;
begin
  Result := '';
  { Upgrade: stop the server started from this install (launcher checks pid AND exe path; nothing else is killed). }
  Exe := ExpandConstant('{app}\python\python.exe');
  Launcher := ExpandConstant('{app}\launcher.py');
  if FileExists(Exe) and FileExists(Launcher) then
  begin
    Log('Stopping Complaint Agent in data directory ' + StopDataDir(''));
    if not Exec(Exe, '"' + Launcher + '" --stop --data-dir "' + StopDataDir('') + '"',
        ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Rc) then
      Result := 'Could not start the Complaint Agent shutdown command.'
    else if Rc <> 0 then
      Result := 'Complaint Agent is still running. Stop it before upgrading.';
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  D: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    D := ExpandConstant('{localappdata}\ComplaintAgent');
    if DirExists(D) and not UninstallSilent then
    begin
      if MsgBox(FmtMessage(CustomMessage('DeleteData'), [D]), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(D, True, True, True)
      else
        MsgBox(FmtMessage(CustomMessage('DataKept'), [D]), mbInformation, MB_OK);
    end;
  end;
end;
