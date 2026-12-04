#ifndef PackageVersion
  #error PackageVersion is required
#endif
#ifndef PackageDir
  #error PackageDir is required
#endif
#define AppName "AutoDL Fresh"
#define AppId "wanfeng562.AutoDLFresh"
#define InstallKey "Software\AutoDLFresh\Installation"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#PackageVersion}
AppPublisher=wanfeng562-code
AppPublisherURL=https://github.com/wanfeng562-code/autodl-fresh
AppUpdatesURL=https://github.com/wanfeng562-code/autodl-fresh/releases
DefaultDirName={localappdata}\Programs\AutoDL Fresh
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
AppMutex=Local\wanfeng562.AutoDLFresh.Running,Local\wanfeng562.AutoDLFresh.Updating
SetupMutex=Local\wanfeng562.AutoDLFresh.Setup
CloseApplications=no
RestartApplications=no
ChangesEnvironment=yes
UninstallDisplayIcon={app}\app\AutoDLFresh.exe
UninstallDisplayName={#AppName}
UninstallFilesDir={app}
OutputBaseFilename=AutoDLFresh-{#PackageVersion}-windows-x64-setup
VersionInfoVersion={#PackageVersion}
VersionInfoDescription=AutoDL Fresh Windows Setup
SetupIconFile=..\assets\app.ico
WizardStyle=modern
Compression=lzma2/fast
SolidCompression=yes

[Languages]
#ifdef ChineseMessages
Name: "zh"; MessagesFile: "{#ChineseMessages}"
#else
Name: "en"; MessagesFile: "compiler:Default.isl"
#endif

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Flags: unchecked
Name: "addpath"; Description: "添加到当前用户的 PATH，可在新开的终端运行 AutoDLFresh"; Flags: unchecked

[Files]
Source: "{#PackageDir}\*"; DestDir: "{app}\app"; Flags: ignoreversion recursesubdirs createallsubdirs

[Registry]
Root: HKCU; Subkey: "{#InstallKey}"; ValueType: string; ValueName: "Root"; ValueData: "{app}"; Flags: uninsdeletekey
Root: HKCU; Subkey: "{#InstallKey}"; ValueType: string; ValueName: "AppId"; ValueData: "{#AppId}"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\App Paths\AutoDLFresh.exe"; ValueType: string; ValueData: "{app}\app\AutoDLFresh.exe"; Flags: uninsdeletekey

[Icons]
Name: "{autoprograms}\AutoDL Fresh"; Filename: "{app}\app\AutoDLFresh.exe"; WorkingDir: "{app}"; AppUserModelID: "{#AppId}"
Name: "{autoprograms}\卸载 AutoDL Fresh"; Filename: "{uninstallexe}"
Name: "{autodesktop}\AutoDL Fresh"; Filename: "{app}\app\AutoDLFresh.exe"; WorkingDir: "{app}"; AppUserModelID: "{#AppId}"; Tasks: desktopicon

[Run]
Filename: "{app}\app\AutoDLFresh.exe"; WorkingDir: "{app}"; Description: "启动 AutoDL Fresh"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\app\AutoDLFreshUpdater.exe"; Parameters: "--uninstall-installed"; WorkingDir: "{app}"; Flags: runhidden skipifdoesntexist; RunOnceId: "RemoveWindowsIntegration"

[Code]
var
  PreviousManifest: String;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  AppRoot, Payload, Registered: String;
  InstalledVersion, DesiredVersion: Int64;
begin
  Result := '';
  AppRoot := ExpandConstant('{app}');
  Payload := AppRoot + '\app';
  if RegQueryStringValue(HKCU, '{#InstallKey}', 'Root', Registered) then begin
    if CompareText(RemoveBackslashUnlessRoot(Registered), RemoveBackslashUnlessRoot(AppRoot)) <> 0 then begin
      Result := '已有 Windows 安装。请沿用原目录，或先卸载旧安装再更换位置。';
      Exit;
    end;
    if GetPackedVersion(Payload + '\AutoDLFresh.exe', InstalledVersion) and
       StrToVersion('{#PackageVersion}.0', DesiredVersion) and
       (ComparePackedVersion(InstalledVersion, DesiredVersion) > 0) then begin
      Result := '此电脑已安装更高版本。';
      Exit;
    end;
    if FileExists(Payload + '\AutoDLFresh.install.json') then begin
      PreviousManifest := ExpandConstant('{tmp}\previous-payload.json');
      if not CopyFile(Payload + '\AutoDLFresh.install.json', PreviousManifest, False) then
        Result := '无法读取旧程序清单，请确认软件已经退出。';
    end;
  end else if DirExists(Payload) then
    Result := '该位置已有 app 文件夹。请选择一个独立的安装目录。';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
  Arguments: String;
begin
  if CurStep <> ssPostInstall then
    Exit;
  if WizardIsTaskSelected('addpath') then
    Arguments := '--configure-installed 1'
  else
    Arguments := '--configure-installed 0';
  if PreviousManifest <> '' then
    Arguments := Arguments + ' "' + PreviousManifest + '"';
  if not Exec(ExpandConstant('{app}\app\AutoDLFreshUpdater.exe'), Arguments,
              ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
    SuppressibleMsgBox('程序已安装。Windows PATH 或旧程序文件清理未完成。', mbError, MB_OK, IDOK);
end;

function InitializeUninstall(): Boolean;
var
  Code: Integer;
  Helper: String;
begin
  Helper := ExpandConstant('{app}\app\AutoDLFreshUpdater.exe');
  Result := not FileExists(Helper) or
    (Exec(Helper, '--check-installed-uninstall', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code)
     and (Code = 0));
  if not Result then
    SuppressibleMsgBox('无法安全卸载。请先在偏好设置中确认数据目录在程序目录之外。', mbError, MB_OK, IDOK);
end;
