; Stories in WX — Windows 用户态免 UAC 一键安装脚本（Inno Setup 6）
; 支持覆盖升级、静默自动更新（/VERYSILENT /SUPPRESSMSGBOXES /NORESTART）、
; 自动关闭旧实例、AppUserModelID 通知注册及卸载时保护用户本地数据。

#ifndef AppVersion
  #define AppVersion "5.13.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\StoriesInWX"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef IconFile
  #define IconFile "..\packaging\app.ico"
#endif

#define AppName "微信记忆 · Stories in WX"
#define AppShortName "StoriesInWX"
#define AppPublisher "Stories in WX"
#define AppURL "https://github.com/245678000000/stories-in-wx"
#define AppExeName "StoriesInWX.exe"
#define BackendExeName "siwx-backend.exe"
#define AppUserModelId "com.storiesinwx.app"

[Setup]
; 固定 AppId：确保覆盖升级精准定位既有安装目录与卸载项
AppId={{7D8A4E62-9B3C-4F1E-A2C6-5E4D8B91F30A}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} v{#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}/issues
AppUpdatesURL={#AppURL}/releases
; 纯用户态免 UAC 安装至 %LOCALAPPDATA%\Programs\StoriesInWX
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\StoriesInWX
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableWelcomePage=no
OutputDir={#OutputDir}
OutputBaseFilename=StoriesInWX-v{#AppVersion}-windows-x64-setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
#if VER >= 0x06030000
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#else
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
#endif
CloseApplications=force
CloseApplicationsFilter={#AppExeName},{#BackendExeName}
RestartApplications=no
VersionInfoVersion={#AppVersion}.0
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} 安装程序
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}.0

[Languages]
#if FileExists(AddBackslash(CompilerPath) + "Languages\ChineseSimplified.isl")
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Create a desktop shortcut)"; GroupDescription: "附加选项 (Additional icons):"

[InstallDelete]
; 覆盖升级前清理旧版后端目录，防止残留旧 .pyd / 资源文件引起版本混杂
Type: filesandordirs; Name: "{app}\siwx-backend"

[Files]
Source: "{#SourceDir}\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDir}\siwx-backend\*"; DestDir: "{app}\siwx-backend"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExeName}"; AppUserModelID: "{#AppUserModelId}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon; AppUserModelID: "{#AppUserModelId}"
Name: "{autoprograms}\卸载 {#AppShortName}"; Filename: "{uninstallexe}"

[Registry]
; 注册当前用户级 AppUserModelID，确保 Windows Toast 通知与任务栏归属准确无误
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\{#AppUserModelId}"; ValueType: string; ValueName: "DisplayName"; ValueData: "{#AppName}"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\AppUserModelId\{#AppUserModelId}"; ValueType: string; ValueName: "IconUri"; ValueData: "{app}\{#AppExeName}"; Flags: uninsdeletekey

[Run]
Filename: "{app}\{#AppExeName}"; Description: "立即启动 {#AppName}"; Flags: nowait postinstall skipifsilent
; 应用内静默更新（/VERYSILENT）完成后自动拉起新版客户端；外部脚本如需自行控制启动可传 /NORELAUNCH 抑制
Filename: "{app}\{#AppExeName}"; Flags: nowait skipifnotsilent; Check: ShouldRelaunchSilent

[UninstallDelete]
; 卸载时仅清安装目录内运行期产生的字节码缓存；默认保留 %LOCALAPPDATA%\stories-in-wx 用户数据
Type: filesandordirs; Name: "{app}\siwx-backend"

[Code]
function ShouldRelaunchSilent(): Boolean;
var
  I: Integer;
begin
  Result := True;
  for I := 1 to ParamCount do
  begin
    if CompareText(ParamStr(I), '/NORELAUNCH') = 0 then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

procedure StopRunningStoriesInWX();
var
  ResultCode: Integer;
begin
  // 覆盖升级或卸载前安全关闭正在运行的壳进程与后端进程，避免文件占用锁
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM {#AppExeName} /T', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM {#BackendExeName} /T', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopRunningStoriesInWX();
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    StopRunningStoriesInWX();
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    // 仅在交互卸载时询问是否删除用户数据，静默卸载绝不误删用户微信备份与密钥库
    if not UninstallSilent then
    begin
      DataDir := ExpandConstant('{localappdata}\stories-in-wx');
      if DirExists(DataDir) then
      begin
        if MsgBox('是否同时删除本地缓存、日志与配置目录？' + #13#10 + DataDir + #13#10#13#10 +
                  '（选择「否」将保留您的密钥库与导出数据，重装后可直接沿用）',
                  mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        begin
          DelTree(DataDir, True, True, True);
        end;
      end;
    end;
  end;
end;
