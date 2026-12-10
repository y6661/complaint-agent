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
; V2.4: /DEdition=b builds the B edition: a separate product (own AppId, folders, data dir, default port 8796) that
; installs side by side with the standard edition. build.ps1 -Edition b also ships {app}\edition.json for the launcher.
#ifndef Edition
  #define Edition "standard"
#endif
#if Edition == "b"
  #define ProdName "Complaint Agent B"
  #define ProdDir "ComplaintAgentB"
  #define ProdId "{{9B3E51D7-2C84-4A6F-8E1B-7D05C9A3F462}"
  #define OutName "ComplaintAgent-B-Setup-" + AppVersion + "-x64"
#else
  #define ProdName "Complaint Agent"
  #define ProdDir "ComplaintAgent"
  #define ProdId "{{4F7C2B9E-6A1D-4C3E-9B58-2E0D7A61C0F5}"
  #define OutName "ComplaintAgent-Setup-" + AppVersion + "-x64"
#endif

[Setup]
AppId={#ProdId}
AppName={#ProdName}
AppVersion={#AppVersion}
AppVerName={#ProdName} {#AppVersion}
AppPublisher=Complaint Agent
VersionInfoVersion={#VersionNum}
DefaultDirName={autopf}\{#ProdDir}
DefaultGroupName={#ProdName}
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutDir}
OutputBaseFilename={#OutName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
LicenseFile=..\LICENSE
UninstallDisplayName={#ProdName}
UninstallDisplayIcon={app}\python\python.exe
CloseApplications=yes
RestartApplications=no
SetupLogging=yes

[Languages]
Name: "chinesesimp"; MessagesFile: "lang\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
chinesesimp.LaunchNow=启动 {#ProdName}
english.LaunchNow=Start {#ProdName}
chinesesimp.StopApp=停止 {#ProdName}
english.StopApp=Stop {#ProdName}
chinesesimp.OpenData={#ProdName} 数据目录
english.OpenData={#ProdName} data folder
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
Name: "{group}\{#ProdName}"; Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"""; WorkingDir: "{app}"
Name: "{group}\{cm:StopApp}"; Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"" --stop"; WorkingDir: "{app}"
Name: "{group}\{cm:OpenData}"; Filename: "{win}\explorer.exe"; Parameters: """{localappdata}\{#ProdDir}\data"""
Name: "{group}\{cm:UninstallProgram,{#ProdName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#ProdName}"; Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"""; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"""; WorkingDir: "{app}"; Description: "{cm:LaunchNow}"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "{app}\python\python.exe"; Parameters: """{app}\launcher.py"" --stop"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; RunOnceId: "StopServer"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\server"

[Code]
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
    Exec(Exe, '"' + Launcher + '" --stop', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Rc);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  D: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    D := ExpandConstant('{localappdata}\{#ProdDir}');
    if DirExists(D) and not UninstallSilent then
    begin
      if MsgBox(FmtMessage(CustomMessage('DeleteData'), [D]), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(D, True, True, True)
      else
        MsgBox(FmtMessage(CustomMessage('DataKept'), [D]), mbInformation, MB_OK);
    end;
  end;
end;
