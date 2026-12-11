# 安装包编译说明（L1）

给测试者用的单文件安装包：`WT_Automation_Setup_5.10.0.exe`。
双击 → UAC → 选目录 → 自动装 sqlcmd → 桌面快捷方式 → 自检。

> 2026-12-11 版说明：新增云图查看/编辑、Surfer/综合4 后台导出、覆盖图行政区图层；
> payload 必含清单与安装后验收项已同步到 `内网打包说明书.md`。详细步骤以那份为准，
> 本文只保留"准备什么 + 怎么编译 + 目录结构"。

---

## 一、你需要准备什么

### 必须（都在内网机器上）

| # | 东西 | 怎么来 | 放哪里 |
|---|---|---|---|
| 1 | **Inno Setup 6** | 官网免费下载 `innosetup-6.x.x.exe`，装到内网机 | 随便，用来编译 |
| 2 | **payload\app** | 在内网仓库根执行 `python installer\准备payload.py` 自动生成 | `installer\payload\app\` |
| 3 | **payload\python311** | 把内网当前使用的便携 Python 目录**整个复制**过来（实测为 `D:\wt_python`；若 `D:\wt_python311` 不存在就用它） | `installer\payload\python311\` |
| 4 | **payload\sqlcmd** | 从 `sqlcmd-v1.10.0.zip` 里取两个 MSI | `installer\payload\sqlcmd\` |
| 5 | **管理员账号** | 编译不需要；安装时需要 | — |

第 4 项具体取这两个文件（**不要取 `portable\sqlcmd.exe`**，原因见文末）：

```
sqlcmd-v1.10.0\msodbcsql18-18.7.1.1-amd64.msi
sqlcmd-v1.10.0\MsSqlCmdLnUtils-17.0.4055.5-amd64.msi
```

### 可选

- **安装包图标**：已内置 `installer\assets\wt.ico`。要替换时保持同名同路径即可，或改 `wt_setup.iss` 里的 `SetupIconFile`
- **中文安装界面**：Inno Setup 官方不内置简体中文。下载 `ChineseSimplified.isl` 放到 Inno 的 `Languages\` 目录，然后在 `[Languages]` 加一行 `Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"`

### 编辑 `.iss` 的硬性要求

`wt_setup.iss` 含中文提示文本，**必须保存为 UTF-8 with BOM**。
Inno Setup 6 对无 BOM 的 UTF-8 会按 ANSI 解析，导致中文乱码甚至编译报错。
仓库里当前版本已带 BOM；用编辑器另存时注意不要丢掉。

### 不需要

- **不要在外网机上安装 sqlcmd**（原包 README 第 4 行明确写了）
- 不需要预装 Python（便携环境自带）
- 不需要 `.NET 10`（`uia_tree_dumper` 缺失会静默降级，不影响启动）

---

## 二、编译步骤

```powershell
# 在内网仓库根执行
cd D:\WT_Automation          # 内网仓库路径按实际改
python installer\准备payload.py
```

输出类似（文件数随仓库跟踪总数变化，**以体积约 231 MB 为准**）：

```
tracked: 1889  selected: 656  excluded: 1233
  (control_maps/recordings excluded; add --with-recordings to include)
  [required] added untracked: tools/mup_host/bin/MupSendHost.exe
payload/app ready: 656 files, 230.9 MB
```

外网仓库 2026-12-11 为 1889 个跟踪文件，内网数字会不同；只要最终体积接近
231 MB、且日志里出现 `[required] added untracked: ...MupSendHost.exe`，就说明打包完整。
**新增模块必须能在 payload\app 里找到**：`mup_cloudmap_render.py`、
`mup_cloudmap_viewer.py`、`mup_surfer_export.py`、`mup_s4_surfer_pipeline.py`、
`wt_msgbox_qt.py`，以及 `data\china_admin\`；缺任何一个，`检查payload.py` 会直接 FAIL。

然后确认 payload 结构：

```
installer\
├── wt_setup.iss
├── post_install_selftest.bat
├── 准备payload.py
├── README-安装包编译说明.md
├── payload\
│   ├── app\             <- 脚本生成
│   ├── python311\       <- 你手动复制
│   └── sqlcmd\          <- 你手动放两个 MSI
```

编译前先跑两道自检（都必须 PASS）：

```powershell
python installer\检查payload.py       # 必含清单 + 敏感项反查
python installer\检查运行依赖.py      # import 闭包：本地模块 + 便携 Python 三方包
```

然后打开 `wt_setup.iss` → **Build → Compile**。

产物：`installer\dist\WT_Automation_Setup_5.10.0.exe`（预计 550~650 MB，编译 20~40 分钟）。

体积构成：

| 部分 | 大小 |
|---|---|
| payload\app（源码 + 资产） | 230.9 MB |
| payload\python311（便携 Python） | 880 MB |
| payload\sqlcmd（两个 MSI） | 12 MB |

---

## 三、脚本自动做的两个取舍

### 1. 排除 `control_maps\recordings\`（省 417 MB）

该目录是 60 份历史录制快照（417.2 MB），测试者从零使用用不到。
安装包只带 `standard\`（71.1 MB 标准控件库）和 `library\`（0.4 MB）。

需要一并分发时：

```powershell
python installer\准备payload.py --with-recordings
```

### 2. 自动补入 `tools\mup_host\bin\MupSendHost.exe`

这个文件**未纳入版本控制**（被 `tools/mup_host/.gitignore` 的 `bin/` 忽略），但提交 MUP 任务是必需的。
脚本会主动把它加进 payload；如果内网仓库里不存在，会打印：

```
[WARN] required file missing: tools/mup_host/bin/MupSendHost.exe
       run tools/mup_host/build_host.bat (needs .NET Framework 4.x)
```

那就先执行 `tools\mup_host\build_host.bat` 编译出 exe，再重跑脚本。

`uia_tree_dumper.exe` 同理但**可选**：缺失时控件全树采集会退回 pywinauto 遍历，不影响启动。

---

## 四、安装后的目录结构

```
D:\WT_Automation\
├── python\                     便携 Python 3.11 + PySide6
│   ├── pythonw.exe             原始解释器
│   └── WTOutput.exe            安装时复制改名，桌面/开始菜单入口
├── assets\
│   └── wt.ico                  程序图标（安装包、快捷方式、卸载项共用）
├── Password\                   三端密码（仅当安装时填写）
│   ├── db_CRRC_SQL_Server.txt
│   ├── ftp_CRRC_SQL_Server.txt
│   └── hpc_CRRC_SQL_Server.txt
├── WT_Launcher.py              项目源码直接在根，与内网仓库结构一致
├── wt_*.py / mup_*.py / *.bat
├── control_maps\
├── image_templates\
├── flow_packages\
├── data\china_admin\           覆盖图行政区位置/边界数据
├── tools\ORC\                  Tesseract
├── logs\                       运行时日志（卸载时清理）
├── WT Console.bat              备用启动（含 UAC 提权逻辑）
├── post_install_selftest.bat   环境自检
└── unins000.exe                卸载
```

### 2026-12-09 新增：exe 入口、图标、三端密码

**1. `WTOutput.exe`（满足内网加密软件白名单）**

安装时由 `CreateRenamedExe()` 把 `python\pythonw.exe` **复制**一份改名而来，不修改原文件：

```pascal
FileCopy('{app}\python\pythonw.exe', '{app}\python\WTOutput.exe', False)
```

实测结论：解释器改名后 `sys.executable` 正确指向新名，`sys.prefix` 按 exe 所在完整目录解析，项目内部所有子进程都用 `sys.executable` 启动，因此改名不影响调用链。

**自动提权（已启用）**

`WTOutput.exe` 自身没有 `requireAdministrator` 清单，但安装器写了一条系统级兼容性标记：

```ini
Root: HKLM; Subkey: "Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers"
ValueType: string; ValueName: "{app}\python\WTOutput.exe"; ValueData: "~ RUNASADMIN"
```

效果：双击 `WTOutput.exe`（或桌面快捷方式）会**弹出 UAC 并自动以管理员运行**，无需改 exe、不破坏 Python 官方签名、也不需要额外工具。

代价：每次启动都会弹一次 UAC（Windows 的固有行为，任何 requireAdministrator 程序都一样）。
如果测试者嫌烦，可以删掉这条注册表值，改用 `WT Console (elevated)` 入口按需提权。

**2. 图标**

`installer\assets\wt.ico`（256/128/64/48/32/16 多尺寸），已接入：

- `[Setup]` 的 `SetupIconFile`（安装包自身）
- `[Icons]` 的 `IconFilename`（桌面与开始菜单快捷方式）
- `UninstallDisplayIcon`（控制面板卸载项）

**3. 三端密码：选一次文件夹自动解析**

安装过程中新增一页，只需**选择一个 `Password` 文件夹**，不做三次手工输入：

- 按前缀自动识别 `db_*.txt`、`ftp_*.txt`、`hpc_*.txt`，复制到 `{app}\Password\`（保留原文件名）
- 生成 `%LOCALAPPDATA%\WT_Automation\mup_profiles.json`，`db.sqlPasswordFile` / `vault.passwordFile` / `hpc.passwordFile` 指向这三个文件
- 安装向导的「安装向导」配置写入 **`customProfiles`**（不是 `profiles`）。`profiles` 只是 MUP 命名连接的覆盖层；写成 `profiles` 时，没有同名 MUP 连接就会静默不显示，凭据和 TLS 选择都会失效
- **已有 `mup_profiles.json` 时不覆盖**（保护现场既存配置）
- 目录留空、或文件夹里没有匹配文件时跳过；只勾了 TLS 选项时仍会生成最小初始配置

**3.1 内网自签证书（可选，默认不勾选）**

凭据页之后新增一页「内网自签证书（可选）」：

- 默认不勾选，保持 Python 默认的 TLS 证书校验；
- 只有用户明确勾选「跳过 TLS 证书校验（仅内网自签证书）」时，安装器才把 `hpc.insecureTls=true` 写进初始连接配置；
- 已有配置时安装器不覆盖，并提示到程序「连接配置」里显式勾选；
- 该选项只影响发送到 HPC 的 TLS 校验，连接仍然加密，但不再验证服务器身份。仅在无法导入受信任根证书的封闭内网使用。

**4. `payload\app\manifest.sha256`**

`准备payload.py` 生成逐文件哈希清单（相对路径 + SHA256），交付时可与源码仓库比对。

**故意不装到 Program Files**：项目把 `logs/`、`launcher_state.json` 写在源码根，装到只读目录会直接报错。`D:\WT_Automation` 可写，规避这个问题。

> 注意：安装目录里还会有一份仓库自带的 `启动WT自动化总控台.bat`，它内部写死 `D:\wt_python`（内网路径）。
> 测试机请用桌面快捷方式或 `WT Console.bat` 启动，不要双击那个文件。
> 这两个文件名不同，不会互相覆盖；`deploy_release` 更新时也不会改动 `WT Console.bat`。

### 后续更新：直接用 deploy_release

源码铺在 `{app}` 根、而不是 `{app}\app` 子目录，就是为了让内网现有的更新流程**原样可用**：

```powershell
python deploy_release.py D:\WT_Automation
# 或解压发布包后
python apply_release.py D:\WT_Automation
```

两个工具都只按相对路径覆盖文件，**不依赖 git**（已核实 `apply_release.py` 全文与 `deploy_release.py` 的 `plan_apply`）。所以测试机没有 `.git` 也能更新。

三点注意：

- 发布包里没有 `python\` 路径，**不会覆盖便携环境**
- `deploy_release` 会先把被覆盖文件备份到 `_deploy_backup\<时间戳>\`，出问题可回滚
- 装到测试机的目录**不是 git 仓库**，不要在里面执行 git 命令

更新后建议重跑一次 `post_install_selftest.bat`，确认依赖与路径没被破坏。

---

## 五、内网 AI 需要校准的 3 项

这三项我这边只能按常见值写，必须内网实测确认后回填。

### 1. MSI 静默许可参数

当前脚本写的是：

| MSI | 参数 |
|---|---|
| `msodbcsql18-*.msi` | `IACCEPTMSODBCSQLLICENSETERMS=YES` |
| `MsSqlCmdLnUtils-*.msi` | `IACCEPTMSSQLCMDLNUTILSLICENSETERMS=YES` |

> 2026-12-08 内网已校准（WindowsInstaller COM 读 Property 表 + 全文扫描确认）：
> - `msodbcsql18` 的许可属性确实是 `IACCEPTMSODBCSQLLICENSETERMS`，原脚本正确；
> - `MsSqlCmdLnUtils` 的正确属性名是 **`IACCEPTMSSQLCMDLNUTILSLICENSETERMS`**，
>   原脚本写的 `IACCEPTSQLNCLILICENSETERMS` **是错的**，已同步修正 `wt_setup.iss` 第 213 行。

**验证方法**：

```powershell
msiexec /i msodbcsql18-18.7.1.1-amd64.msi /qn /norestart IACCEPTMSODBCSQLLICENSETERMS=YES
echo $LASTEXITCODE        # 0 = 成功
```

返回 1603/1625 说明参数名不对。用 Orca 打开 MSI 看 `Property` 表里的许可属性名，改 `wt_setup.iss` 里 `InstallMsiByPrefix` 的两处调用即可。

### 2. sqlcmd 实际安装路径

脚本用 `DetectSqlcmd()` 遍历 `Client SDK\ODBC\<版本>\Tools\Binn\SQLCMD.EXE` 自动发现，正常情况下不用改。

装完确认一次：

```powershell
where sqlcmd
# 内网实测：C:\Program Files\Microsoft SQL Server\Client SDK\ODBC\180\Tools\Binn\SQLCMD.EXE
# 版本目录是 180，不是示例里的 170
```

`DetectSqlcmd()` 遍历 `ODBC\<版本>\Tools\Binn`（`FindFirst('*')`），能自动发现 180，**无需改动**。
如果装在非 C 盘，在该函数的 `Base` 变量里加候选路径。

### 3. LocalDB 连通性与 `-C`

装完先手动测一次：

```bat
"%MUP_SQLCMD%" -S "(localdb)\Meteodyn" -d MUPLocalDb -E -b -h -1 -W -s "|" -Q "SELECT DB_NAME()"
```

- **返回 `MUPLocalDb`** → 不用改代码
- **报证书错误**（ODBC 18 默认强制加密）→ 需要在 `mup_sql.py:347` 的 argv 里加 `-C`，这是 1 行改动

> 2026-12-08 内网实测：
> `"%MUP_SQLCMD%" -S "(localdb)\Meteodyn" -d MUPLocalDb -E -b -h -1 -W -s "|" -Q "SELECT DB_NAME()"`
> 返回 `MUPLocalDb`，退出码 0，**无证书错误** → **不需要在 `mup_sql.py` 加 `-C`**，无需代码改动。

自检脚本第 8 项已经覆盖这个检查（WARN 级，不阻断安装）。

---

## 六、故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 编译报 "payload\app does not exist" | 没跑 `准备payload.py` | 先跑脚本 |
| 编译极慢 / 内存不足 | 便携 Python 2 万+ 文件，LZMA2 压缩重 | 属正常，预留 30 分钟 |
| 安装时 MSI 静默失败 | 许可参数名不对 | 见第五节第 1 项 |
| 安装完成但 `where sqlcmd` 找不到 | MSI 失败但脚本没中断 | 看安装日志 `%TEMP%\Setup Log*.txt` |
| 启动报 "No usable Python" | python311 目录没放对 | 确认 `{app}\python\python.exe` 存在 |
| 自检第 9 项 FAIL | 装到了只读目录 | 重装到 `D:\WT_Automation` |
| 中文界面乱码 | `.iss` 是 UTF-8 无 BOM 且含中文 | 本文件刻意保持全 ASCII；要加中文请用 UTF-8 **with BOM** 保存 |

安装日志位置：`%TEMP%\Setup Log YYYY-MM-DD #NNN.txt`，排查 MSI 问题时先看这个。

---

## 七、为什么不用便携 go-sqlcmd

`sqlcmd-v1.10.0.zip` 里的 `portable\sqlcmd.exe` 是微软 Go 重写版，看起来更省事（解压即用、不需要管理员）。**但不能用**：

原包 README 第 55 行实测结论——go-sqlcmd 1.10.0 **不支持 `-f 65001`**，报 `'f': Unknown Option`。而 `mup_sql.py:347` 每条 SQL 都带 `-f 65001`，换上去会全链路失败。

另外 go-sqlcmd 用 Go 驱动，对 LocalDB 的 `(localdb)\实例名` 语法支持存疑；经典 ODBC sqlcmd 是原生支持的。

所以安装包固定走 `msodbcsql18 + MsSqlCmdLnUtils` 两个 MSI。

---

## 八、安全注意

- `准备payload.py` 已排除 `WT_AUTOMATION_Agent\_gui_config.json`、`model_profiles.json`（含 API Key）和 `history\`
- 安装包里不含 `.git`、`.qoder`、`docs\`、`tests\`、`release_out\`、`graphify-out\`
- 需要 Agent/LLM 功能时，让测试者用 `_gui_config.example.json` 自行填 Key，不要随包分发真实密钥
