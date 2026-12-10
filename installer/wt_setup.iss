; ============================================================================
; WT Automation - Inno Setup 安装脚本 (L1)
;
; 编译前：把以下内容放到本文件同级 payload\ 目录（见 README-安装包编译说明.md）
;   payload\app\            项目源码快照（由 准备payload.py 生成）
;   payload\python311\      便携 Python（内网 D:\wt_python311 整目录复制）
;   payload\sqlcmd\         sqlcmd 安装包（msodbcsql*.msi + MsSqlCmdLnUtils*.msi）
;
; 编译：Inno Setup 6 Compiler -> 打开本文件 -> Build -> Compile
; 输出：dist\WT_Automation_Setup_<版本>.exe
;
; 本文件全部使用 ASCII，避免无 BOM 的 UTF-8 在 Inno 编译器中乱码。
; 中文说明统一放在 README-安装包编译说明.md。
; ============================================================================

; ---------------------------- 内网校准区 ----------------------------
; 只改这一段；其余逻辑不要动，便于内网 AI 校准后回流（diff 最小）。
#ifndef MyAppVersion
  #define MyAppVersion "5.10.0"
#endif
#define MyAppName "WT Automation"
#define DefaultInstallDir "D:\WT_Automation"
#define PayloadRoot "payload"
#define MupUniverseSubdir "Meteodyn\MeteodynUniverse"
; --------------------------------------------------------------------

[Setup]
AppId={{A7E4C9B2-5D31-4F86-9C02-6B8E1D4A73F5}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppName}
DefaultDirName={#DefaultInstallDir}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename=WT_Automation_Setup_{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
UninstallDisplayName={#MyAppName} {#MyAppVersion}
SetupLogging=yes
SetupIconFile=assets\wt.ico
UninstallDisplayIcon={app}\assets\wt.ico

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
; 项目源码：直接铺到 {app} 根，与内网仓库结构一致，
; 这样后续 deploy_release / apply_release 指向 {app} 即可原地更新。
Source: "{#PayloadRoot}\app\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 便携 Python：目标 {app}\python（sys.prefix 随 exe 位置自适应）
Source: "{#PayloadRoot}\python311\*"; DestDir: "{app}\python"; Flags: ignoreversion recursesubdirs createallsubdirs
; sqlcmd 安装包：先释放到 tmp，安装后删除
Source: "{#PayloadRoot}\sqlcmd\*.msi"; DestDir: "{tmp}"; Flags: deleteafterinstall
; 自检脚本
Source: "post_install_selftest.bat"; DestDir: "{app}"; Flags: ignoreversion
; 程序图标（安装包、快捷方式、卸载项共用）
Source: "assets\wt.ico"; DestDir: "{app}\assets"; Flags: ignoreversion

[Icons]
; 主入口：WTOutput.exe（由 CurStepChanged 从 pythonw.exe 复制改名）
; 图标取自独立 .ico，避免改名后的 python 解释器没有自身图标资源
Name: "{group}\WT Automation"; Filename: "{app}\python\WTOutput.exe"; Parameters: "{app}\WT_Launcher.py"; WorkingDir: "{app}"; IconFilename: "{app}\assets\wt.ico"
Name: "{group}\Environment Self-Check"; Filename: "{app}\post_install_selftest.bat"; WorkingDir: "{app}"; IconFilename: "{app}\assets\wt.ico"
Name: "{commondesktop}\WT Automation"; Filename: "{app}\python\WTOutput.exe"; Parameters: "{app}\WT_Launcher.py"; WorkingDir: "{app}"; IconFilename: "{app}\assets\wt.ico"
; 备用入口：保留 bat（含 UAC 提权逻辑），供需要管理员权限时使用
Name: "{group}\WT Console (elevated)"; Filename: "{app}\WT Console.bat"; WorkingDir: "{app}"; IconFilename: "{app}\assets\wt.ico"

[Run]
Filename: "{app}\post_install_selftest.bat"; Description: "Run environment self-check now"; Flags: postinstall shellexec waituntilterminated

[Registry]
; 系统级环境变量：sqlcmd 路径（值由代码段动态解析，见 GetSqlcmdPath）
Root: HKLM; Subkey: "SYSTEM\CurrentControlSet\Control\Session Manager\Environment"; ValueType: string; ValueName: "MUP_SQLCMD"; ValueData: "{code:GetSqlcmdPath}"; Flags: uninsdeletevalue
; 让 WTOutput.exe 双击时自动请求管理员权限（UAC）。
; 走 Windows 应用兼容性层，不需要改 exe 内的 manifest，也不会破坏 Python 官方签名。
; 用 HKLM 而非 HKCU：安装器以管理员身份运行，HKCU 可能落到提升账户而不是实际使用账户。
Root: HKLM; Subkey: "Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"; ValueType: string; ValueName: "{app}\python\WTOutput.exe"; ValueData: "~ RUNASADMIN"; Flags: uninsdeletevalue

[UninstallDelete]
; 运行时产物（日志/状态）随卸载清理；用户业务数据不在安装目录，不受影响
Type: filesandordirs; Name: "{app}\logs"
Type: files; Name: "{app}\launcher_state.json"
Type: files; Name: "{app}\flow_editor_startup.signal"
; 安装时生成、不在 [Files] 清单里的两项，必须显式清理
Type: files; Name: "{app}\python\WTOutput.exe"
Type: filesandordirs; Name: "{app}\Password"

[Code]
var
  MupDir: String;
  SqlcmdFound: String;
  CredPage: TInputDirWizardPage;
  TlsPage: TInputOptionWizardPage;

{ --- MUP 安装探测：与 mup_profiles.py 的候选盘符保持一致 --- }
function DetectMupDir(): String;
var
  Drives: array of String;
  I: Integer;
  Candidate: String;
begin
  Result := '';
  Drives := ['C', 'D', 'E', 'H'];
  for I := 0 to GetArrayLength(Drives) - 1 do
  begin
    Candidate := Drives[I] + ':\Program Files\{#MupUniverseSubdir}';
    if DirExists(Candidate) then
    begin
      Result := Candidate;
      Exit;
    end;
  end;
end;

{ --- sqlcmd 探测：遍历 Client SDK\ODBC\<版本>\Tools\Binn\SQLCMD.EXE --- }
function DetectSqlcmd(): String;
var
  FindRec: TFindRec;
  Base, Sub: String;
begin
  Result := '';
  Base := ExpandConstant('{commonpf}\Microsoft SQL Server\Client SDK\ODBC');
  if not DirExists(Base) then
    Exit;
  if FindFirst(Base + '\*', FindRec) then
  try
    repeat
      Sub := Base + '\' + FindRec.Name;
      if DirExists(Sub) then
      begin
        if FileExists(Sub + '\Tools\Binn\SQLCMD.EXE') then
        begin
          Result := Sub + '\Tools\Binn\SQLCMD.EXE';
          Exit;
        end;
      end;
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
end;

// 按文件名前缀安装 sqlcmd 相关 MSI（先 ODBC 驱动，再命令行工具）
// 返回值：0=成功，非0=MSI 退出码，-1=未找到该 MSI，-2=Exec 本身失败
// 日志固定写到 安装目录\logs\install\msi_<前缀>.log，失败可事后排查
function InstallMsiByPrefix(const Prefix, ExtraParams: String): Integer;
var
  FindRec: TFindRec;
  TmpDir, Msi, LogDir, LogPath: String;
  Code: Integer;
begin
  Result := -1;
  TmpDir := ExpandConstant('{tmp}');
  LogDir := ExpandConstant('{app}\logs\install');
  if not DirExists(LogDir) then
    ForceDirectories(LogDir);
  if not FindFirst(TmpDir + '\*.msi', FindRec) then
    Exit;
  try
    repeat
      if Pos(Prefix, Lowercase(FindRec.Name)) = 1 then
      begin
        Msi := TmpDir + '\' + FindRec.Name;
        LogPath := LogDir + '\msi_' + Prefix + '.log';
        if Exec('msiexec.exe',
                '/i "' + Msi + '" /qn /norestart /l*v "' + LogPath + '" ' + ExtraParams,
                '', SW_HIDE, ewWaitUntilTerminated, Code) then
          Result := Code
        else
          Result := -2;
      end;
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
end;

{ --- 生成安装目录内的启动脚本（全 ASCII 内容，避免 cmd 编码问题） --- }
procedure CreateLauncher();
var
  Bat: String;
begin
  Bat := '@echo off' + #13#10 +
         'setlocal' + #13#10 +
         'cd /d "%~dp0"' + #13#10 +
         'set "PYW=%~dp0python\pythonw.exe"' + #13#10 +
         'set "PY=%~dp0python\python.exe"' + #13#10 +
         'set "SCRIPT=%~dp0WT_Launcher.py"' + #13#10 +
         'if not exist "%PYW%" set "PYW=%PY%"' + #13#10 +
         'if not exist "%PYW%" goto nopython' + #13#10 +
         'rem anti-loop: elevated relaunch carries --elevated, so never re-elevate' + #13#10 +
         'if "%~1"=="--elevated" goto run' + #13#10 +
         'net session >nul 2>&1' + #13#10 +
         'if errorlevel 1 (' + #13#10 +
         '    powershell -NoProfile -Command "Start-Process -FilePath ''%~f0'' -ArgumentList ''--elevated'' -Verb RunAs" >nul 2>&1' + #13#10 +
         '    exit /b 0' + #13#10 +
         ')' + #13#10 +
         ':run' + #13#10 +
         'start "" "%PYW%" "%SCRIPT%"' + #13#10 +
         'exit /b 0' + #13#10 +
         ':nopython' + #13#10 +
         'echo [ERROR] Portable Python not found under %~dp0python' + #13#10 +
         'pause' + #13#10 +
         'exit /b 1' + #13#10;
  SaveStringToFile(ExpandConstant('{app}\WT Console.bat'), Bat, False);
end;

{ --- 生成 WTOutput.exe：复制 pythonw.exe 后改名，满足内网加密软件白名单 --- }
procedure CreateRenamedExe();
var
  Src, Dst: String;
begin
  Src := ExpandConstant('{app}\python\pythonw.exe');
  Dst := ExpandConstant('{app}\python\WTOutput.exe');
  if FileExists(Src) and (not FileExists(Dst)) then
    CopyFile(Src, Dst, False);
end;

{ --- 从所选 Password 文件夹复制三端密码，并生成 MUP 配置（已有配置不覆盖） --- }
procedure CopyByPrefix(const SrcDir, DstDir, Prefix: String; var FoundName: String);
var
  FindRec: TFindRec;
begin
  FoundName := '';
  if not FindFirst(SrcDir + '\' + Prefix + '_*.txt', FindRec) then
    Exit;
  try
    repeat
      if not DirExists(SrcDir + '\' + FindRec.Name) then
      begin
        FoundName := FindRec.Name;
        CopyFile(SrcDir + '\' + FoundName, DstDir + '\' + FoundName, False);
      end;
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
end;

procedure WriteSecrets();
var
  SrcDir, PwDir, ProfileDir, ProfilePath: String;
  SaName, FtpName, HpcName: String;
  DbPathJ, FtpPathJ, HpcPathJ: String;
  DbFields, VaultJson, HpcFields, HpcJson, Json: String;
  HasTls: Boolean;
begin
  SrcDir := Trim(CredPage.Values[0]);
  HasTls := TlsPage.Values[0];
  SaName := ''; FtpName := ''; HpcName := '';

  PwDir := ExpandConstant('{app}\Password');
  if not DirExists(PwDir) then
    ForceDirectories(PwDir);

  if SrcDir <> '' then
  begin
    if not DirExists(SrcDir) then
      Exit;
    CopyByPrefix(SrcDir, PwDir, 'db', SaName);
    CopyByPrefix(SrcDir, PwDir, 'ftp', FtpName);
    CopyByPrefix(SrcDir, PwDir, 'hpc', HpcName);
  end;

  if (SaName = '') and (FtpName = '') and (HpcName = '') and (not HasTls) then
  begin
    if SrcDir <> '' then
      MsgBox('所选文件夹里没有找到 db_*.txt / ftp_*.txt / hpc_*.txt，凭据未导入。' + #13#10 +
             '可以稍后在程序内配置，或重新运行安装并选择正确目录。',
             mbInformation, MB_OK);
    Exit;
  end;

  { 已有配置优先：安装器不覆盖用户既存的 profile。此时即使勾了 TLS，
    也请用户在程序的「连接配置」里显式勾选，避免静默改用户配置。 }
  ProfileDir := ExpandConstant('{localappdata}\WT_Automation');
  ProfilePath := ProfileDir + '\mup_profiles.json';
  if FileExists(ProfilePath) then
  begin
    if HasTls then
      MsgBox('检测到已有连接配置，安装器不会覆盖。' + #13#10 +
             '请打开程序「连接配置」，勾选「跳过 TLS 校验（仅内网自签证书）」并保存。',
             mbInformation, MB_OK);
    Exit;
  end;

  DbPathJ := ''; FtpPathJ := ''; HpcPathJ := '';
  if SaName <> '' then
  begin
    DbPathJ := PwDir + '\' + SaName;
    StringChangeEx(DbPathJ, '\', '\\', True);
  end;
  if FtpName <> '' then
  begin
    FtpPathJ := PwDir + '\' + FtpName;
    StringChangeEx(FtpPathJ, '\', '\\', True);
  end;
  if HpcName <> '' then
  begin
    HpcPathJ := PwDir + '\' + HpcName;
    StringChangeEx(HpcPathJ, '\', '\\', True);
  end;

  DbFields := '"supported": true, "backend": "dotnet"';
  if DbPathJ <> '' then
    DbFields := DbFields + ', "connectionMode": "userpassword", "login": "sa", ' +
                '"sqlPasswordFile": "' + DbPathJ + '"';

  VaultJson := '{}';
  if FtpPathJ <> '' then
    VaultJson := '{"kind": "ftp", "passwordFile": "' + FtpPathJ + '"}';

  HpcFields := '';
  if HpcPathJ <> '' then
    HpcFields := '"passwordFile": "' + HpcPathJ + '"';
  if HasTls then
  begin
    if HpcFields <> '' then
      HpcFields := HpcFields + ', ';
    HpcFields := HpcFields + '"insecureTls": true';
  end;
  HpcJson := '{' + HpcFields + '}';

  { 注意：必须写到 customProfiles。mup_profiles.effective_profiles 只把
    store.profiles 当作 MUP 命名连接的覆盖层；若这里继续写 profiles 下的
    「安装向导」，没有同名 MUP 连接时该 profile 根本不会出现在连接配置里，
    凭据和 TLS 选择都会静默失效。 }
  Json := '{' + #13#10 +
          '  "version": 1,' + #13#10 +
          '  "active": "安装向导",' + #13#10 +
          '  "profiles": {},' + #13#10 +
          '  "customProfiles": [' + #13#10 +
          '    {' + #13#10 +
          '      "name": "安装向导",' + #13#10 +
          '      "db": {' + DbFields + '},' + #13#10 +
          '      "vault": ' + VaultJson + ',' + #13#10 +
          '      "hpc": ' + HpcJson + ',' + #13#10 +
          '      "mup": {}' + #13#10 +
          '    }' + #13#10 +
          '  ],' + #13#10 +
          '  "mupLogins": []' + #13#10 +
          '}';

  if not DirExists(ProfileDir) then
    ForceDirectories(ProfileDir);
  SaveStringToFile(ProfilePath, Json, False);
end;

function GetSqlcmdPath(Param: String): String;
begin
  Result := SqlcmdFound;
end;

{ --- 自定义向导页：选一次 Password 文件夹，自动识别三端密码文件 --- }
procedure InitializeWizard();
begin
  // 签名：CreateInputDirPage(PreviousPage, Caption, Description, SubCaption,
  //                        AppendDefaultDirName, NewFolderName)
  CredPage := CreateInputDirPage(wpSelectDir,
    '服务器凭据（可选）',
    '选择包含三端密码文件的 Password 文件夹',
    '文件夹内需包含 db_*.txt / ftp_*.txt / hpc_*.txt（首行即密码），' +
    '安装器按前缀自动识别并复制到安装目录的 Password 子目录；留空则跳过。',
    False,
    'Password');
  // TInputDirWizardPage.Add 只接受一个提示参数
  CredPage.Add('Password 文件夹：');

  // 内网自签证书：默认不勾选。只有用户明确勾选时，才把 insecureTls=true
  // 写进安装器生成的初始连接配置；不在代码里做无条件默认降级。
  TlsPage := CreateInputOptionPage(CredPage.ID,
    '内网自签证书（可选）',
    'TLS 证书校验',
    '仅当 HPC/发送端使用自签证书、且无法导入受信任根证书时勾选。' +
    '勾选后安装器会把 insecureTls=true 写入初始连接配置；取消勾选则保持默认校验。',
    False,
    False);
  TlsPage.Add('跳过 TLS 证书校验（仅内网自签证书）');
end;

{ --- 安装前：探测 MUP；缺失只警告不中止（允许先装工具后装 MUP） --- }
function InitializeSetup(): Boolean;
begin
  Result := True;
  MupDir := DetectMupDir();
  if MupDir = '' then
  begin
    if MsgBox('MUP (Meteodyn Universe) was not detected on this machine.' + #13#10 +
              'The tool can be installed, but business operations will fail until MUP is installed.' + #13#10#13#10 +
              'Continue?', mbConfirmation, MB_YESNO) = IDNO then
      Result := False;
  end;
end;

{ --- 文件释放完成后：装 sqlcmd -> 探测路径 -> 生成启动脚本与配置 --- }
procedure CurStepChanged(CurStep: TSetupStep);
var
  Code, OdbcCode, SqlcmdCode: Integer;
begin
  if CurStep <> ssPostInstall then
    Exit;

  { 1) ODBC Driver 18 必须先于命令行工具安装 }
  OdbcCode := InstallMsiByPrefix('msodbcsql', 'IACCEPTMSODBCSQLLICENSETERMS=YES');
  { 2) 经典 ODBC sqlcmd + bcp }
  SqlcmdCode := InstallMsiByPrefix('mssqlcmdlnutils', 'IACCEPTMSSQLCMDLNUTILSLICENSETERMS=YES');

  { 2.5) fail-closed：任一 MSI 未成功即弹错，并给出日志目录 }
  if (OdbcCode <> 0) or (SqlcmdCode <> 0) then
    MsgBox('sqlcmd 组件安装未成功（ODBC=' + IntToStr(OdbcCode) +
           ', CmdLnUtils=' + IntToStr(SqlcmdCode) + '）。' + #13#10 +
           '软件可以启动，但所有数据库相关功能将不可用。' + #13#10#13#10 +
           'MSI 安装日志目录：' + ExpandConstant('{app}\logs\install') + #13#10 +
           '请把日志内容回传给构建方排查。', mbError, MB_OK);

  { 3) Detect sqlcmd install path; HKLM value written by GetSqlcmdPath from [Registry] }
  SqlcmdFound := DetectSqlcmd();
  if SqlcmdFound = '' then
  begin
    MsgBox('sqlcmd was not detected after installing the MSI packages.' + #13#10 +
           'Set MUP_SQLCMD manually, or install MsSqlCmdLnUtils and ODBC Driver 18 by hand.',
           mbInformation, MB_OK);
  end;

  { 4) 生成启动脚本、改名 exe、写入三端凭据 }
  CreateLauncher();
  CreateRenamedExe();
  WriteSecrets();

  { 5) 用 setx 补一份当前用户变量（setx 只影响新进程） }
  if SqlcmdFound <> '' then
    Exec('setx.exe', 'MUP_SQLCMD "' + SqlcmdFound + '"', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;
