; ==========================================================================
; LSC 直播切片系统 — Inno Setup 6 安装脚本（自包含离线安装包）
;
; 打包链路（2026-12）：
;   npm run prep-bundle            → .bundle/（嵌入式 Python + 依赖 + FFmpeg）
;   electron-builder --win dir     → release/win-unpacked/（含全部 extraResources）
;   node scripts/verify-artifact   → 在剥离 PATH 的隔离环境里真 import 一次
;   scripts/build-inno.ps1         → ISCC.exe 编译本脚本 → release/*.exe
;
; 设计原则：
;   1. 安装阶段**不联网**：Python / 依赖 / FFmpeg / VC++ 运行库全部已在
;      win-unpacked 里，本脚本只做「拷文件 + 建快捷方式」。
;   2. 不用管理员权限：PrivilegesRequired=lowest + {autopf}，默认装到用户
;      Program Files（{localappdata}\Programs），避免 UAC 与 AllUsers 写入。
;   3. 升级安装不弹「目录已存在」警告（DirExistsWarning=no），因为同一 AppId
;      重装到同目录是常态；CloseApplications 让运行中的旧实例先退出，避免
;      「文件被占用，装不上」。
;
; Windows 长路径（RISK-020）：安装器保持 PrivilegesRequired=lowest（不要求管理员），
; 但会在 [Code] 里只读检查 HKLM LongPathsEnabled，未启用时给出提示；录制/导出
; 目录超过 260 个字符时建议用户在系统策略中启用长路径支持。
;
; 手动编译：
;   "D:\Inno Setup 6\ISCC.exe" "/DMyAppVersion=1.5.2" installer.iss
; 或直接用封装脚本（推荐，自带产物验收与体积检查）：
;   cd lsc-electron; .\scripts\build-inno.ps1
; ==========================================================================

#ifndef MyAppVersion
  #define MyAppVersion "1.7.0"
#endif

; 安装包/快捷方式统一引用的可执行文件名（electron-builder productName 派生）。
#define MyAppExeName "LSC 直播切片系统.exe"

[Setup]
; AppId 一经发布**永不修改**：它是升级安装与卸载项的识别键，改一次就等于
; 变成一个全新的应用（旧版本再也升不上来）。
AppId={{B2250643-15B9-4016-82B3-C97EAFA5DABD}
AppName=LSC 直播切片系统
AppVersion={#MyAppVersion}
AppVerName=LSC 直播切片系统 {#MyAppVersion}
AppPublisher=Lawrence7y
AppPublisherURL=https://github.com/Lawrence7y/LSC
AppSupportURL=https://github.com/Lawrence7y/LSC/issues
DefaultDirName={autopf}\LSC 直播切片系统
DefaultGroupName=LSC 直播切片系统
AllowNoIcons=yes
DisableProgramGroupPage=auto
DirExistsWarning=no
; 默认按用户安装（无需管理员）：自包含包不含任何系统级组件，
; 只有「为所有用户安装」时才需要提权，由用户在向导或命令行参数中选择。
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\LSC 直播切片系统.exe
UninstallDisplayName=LSC 直播切片系统
OutputDir=..\release
OutputBaseFilename=LSC 直播切片系统 Setup {#MyAppVersion}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
; 旧实例占用 exe/dll 时「装不上」是最常见的一类用户报错：
; 让安装器先请求关闭正在运行的程序，而不是最后报「文件被占用」。
CloseApplications=yes
CloseApplicationsFilter=*.exe
; 安装完不要自动把应用重新拉起来（用户可能只是想升级）。
RestartApplications=no

[Languages]
; 简体中文语言包不是 Inno Setup 的默认组件，某些精简安装里没有；
; 用 ISPP 的 FileExists 判定，缺了也不至于编译失败。
#if FileExists(CompilerPath + "Languages\ChineseSimplified.isl")
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; 唯一的载荷来源：electron-builder --win dir 的产物目录。
; 它已经包含了 extraResources 的全部运行时（python/、uv/、python-packages/、
; ffmpeg/、lsc/、python-backend/、scripts/douyin_record.py 等），
; 缺件的拦截发生在构建期（verify-bundle.mjs + verify-artifact.mjs），不在这里。
Source: "..\release\win-unpacked\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\LSC 直播切片系统"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 LSC 直播切片系统"; Filename: "{uninstallexe}"
Name: "{autodesktop}\LSC 直播切片系统"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,LSC 直播切片系统}"; Flags: nowait postinstall skipifsilent
; 应用内静默更新：仅当安装器带 /LAUNCHAFTERUPDATE 以 /SILENT 运行时，装完静默拉起新版
Filename: "{app}\{#MyAppExeName}"; Flags: nowait skipifnotsilent; Check: ShouldLaunchAfterSilentUpdate

[Code]
function IsLongPathsEnabled(): Boolean;
var
  LongPathsValue: Cardinal;
begin
  Result := RegQueryDWordValue(
    HKEY_LOCAL_MACHINE,
    'SYSTEM\CurrentControlSet\Control\FileSystem',
    'LongPathsEnabled',
    LongPathsValue
  ) and (LongPathsValue = 1);
end;

function ShouldLaunchAfterSilentUpdate(): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
  begin
    if Pos('/LAUNCHAFTERUPDATE', Uppercase(ParamStr(I))) > 0 then
    begin
      Result := True;
      Exit;
    end;
  end;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if (not WizardSilent) and (not IsLongPathsEnabled()) then
    MsgBox(
      'Windows 未启用长路径支持（LongPathsEnabled=0）。' +
      '当录制/导出目录路径超过 260 个字符时可能失败；建议在系统策略中启用长路径支持。' +
      '本安装为当前用户级安装，不需要管理员权限。',
      mbInformation,
      MB_OK
    );
end;
