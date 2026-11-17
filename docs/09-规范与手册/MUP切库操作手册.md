# MUP 切库操作手册

适用：GUI 抽查、内网测试、给员工开独立库后让 MUP 指向该库，以及切回生产库。
工具：`mup_switch_db.py`（本仓库根目录）。

## 一句话流程

```text
读当前库 -> 校验目标名 -> 只读检查目标库是否存在（可 --no-db-check 跳过）
-> 关闭 MUP -> 备份 user.config -> 原子替换 <Database> -> 回读校验
-> 启动 MUP -> 用 MUP_PASSWORD 登录
```

先关 MUP 再备份：备份必须是「MUP 退出后不会再被回写覆盖」的那一版配置。

## 常用命令

```bash
cd E:\My_RF_Project\WT_Automation

# 1. 只看当前库与配置路径（不改任何东西）
python mup_switch_db.py --show

# 2. 演练：打印「当前 -> 目标」以及 MUP 是否在跑，不关进程、不写盘
python mup_switch_db.py MUPLocalDb --dry-run

# 3. 正式切换（备份 -> 关 MUP -> 写配置 -> 重启 -> 登录）
set MUP_PASSWORD=...
python mup_switch_db.py MUPLocalDb

# 4. 只切库，不启动 MUP
python mup_switch_db.py MUPLocalDb_test_verify --no-restart

# 5. 从最近一次备份还原（还原前也会给当前值留备份）
python mup_switch_db.py --restore-latest

# 6. 指定备份还原，只重启不登录
python mup_switch_db.py --restore user.config.bak_20261111_133000 --no-login
```

配置路径默认由 `mup_paths.data_root() / user.config` 解析（环境变量 `MUP_DATA_DIR` /
官方 `PROD_MUPSmartClient.ini` / 盘符探测，优先级见 `mup_paths.py`）。需要指向别处时用
`--config <path>`。

## 安全约定

1. **默认备份**：每次改写前生成 `user.config.bak_<YYYYmmdd_HHMMSS>`，并校验备份与源文件
   SHA-256 一致。`--no-backup` 只有在明确知道自己在做什么时才用。
   还原（`--restore*`）前留下的安全备份用 `user.config.pre_restore_*` 前缀，刻意不被
   `--restore-latest` 选中——否则连跑两次会来回翻。
2. **先关 MUP 再写**：运行中的客户端退出时会回写 `user.config`，会覆盖切库结果。
   工具会等进程真正退出；关不掉就中止，不写配置。
3. **原子替换**：同目录临时文件 + `fsync` + `os.replace`，保留原权限；写后回读比对。
4. **fail-closed**：`<Database>` 标签不是恰好 1 个、目标名含 `< > &`、名称为空/带首尾空白，
   一律拒绝。
5. **密码**：只从环境变量 `MUP_PASSWORD` 读，不写盘、不打印、不进命令行历史。
6. **切库 ≠ 授权写库**：`mup_excel_build --apply` 仍只接受 `*_verify/_test/_sandbox`
   副本库；切到生产库后写工具会硬拒，这是故意的。
7. **切库 ≠ 换 Vault 根**：本工具只改 `<Database>`，`<SharedFolder>`（Vault 根）一个
   字节都不动。切到副本库后如果 Vault 根仍指着生产 Vault，写者会把文件写进生产 Vault。
   换根要 GUI 操作，见 [`内网MUP沙箱库Vault换根说明_20261117.md`](./内网MUP沙箱库Vault换根说明_20261117.md)。

## 内网给员工开独立库

推荐命名：`MUPLocalDb_emp_<英文名>` 或 `MUPLocalDb_test_<用途>`。

1. 从生产库或用例基线做**副本**（`COPY_ONLY` 备份 + RESTORE 成新库名），不要在员工库上
   直接做实验性写入；
2. 员工登录自己的 Windows 账号后，运行：
   ```bash
   set MUP_PASSWORD=...
   python mup_switch_db.py MUPLocalDb_emp_zhangsan
   ```
3. 切回生产库：`python mup_switch_db.py MUPLocalDb`；
4. 回退本次切换：`python mup_switch_db.py --restore-latest`。

> 不同 Windows 用户的数据根可能不同（`mup_paths` 会按官方 ini / 盘符解析）。若员工机器
> 数据根不是默认值，用 `--config` 显式指到各自的 `user.config`。

## 失败与处理

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功（切库或还原完成） |
| 2 | 参数/配置形状错误，或目标库不存在（`--no-db-check` 可跳过存在性检查） |
| 3 | 无法关闭 MUP，未改配置 |
| 4 | 写配置失败或写后回读不一致（配置可能已改，备份保留） |
| 5 | 配置已切换，但 MUP 启动或登录失败 |
| 6 | MUP 已启动，但登录未成功 |

| 现象 | 处理 |
| --- | --- |
| `无法关闭 MUP，未改配置` | 手工退出 MUP 后重试；工具不会在进程存活时写配置 |
| `目标库 ... 不存在` | 库名打错或副本未建好；先建库，或确认后用 `--no-db-check` |
| `写配置失败` / 回读不一致 | 用 `--restore-latest` 还原；检查磁盘权限 |
| `启动/登录失败` | 配置已切换且留有备份；确认 `MUP_PASSWORD` 已设置，然后手工启动或重跑 `--no-restart` 前的步骤。原因带异常类型名（如 `RuntimeError`）：这些 UIA 异常 `str()` 为空，类型名是兜底 |
| `[INFO] 登录页控件尚未可操作，等待重试` | **不是失败**：冷启动时登录页控件还没翻成可见/可操作，工具在 deadline 内重试。后面出现 `[OK]` 或退出码 0 即为成功 |
| 登录后进的不是目标库 | 本工具只改 `<Database>`，不改 `<Server>` / `<ConnectionMode>`。内网连服务器实例见 [`内网MUP沙箱库操作与风险.md`](./内网MUP沙箱库操作与风险.md) 的 R4 |
| 库切对了，但打开对象报文件找不到 | Vault 根没跟着换。Vault 根在 `<SharedFolder>`（**本工具不碰**），见 [`内网MUP沙箱库Vault换根说明_20261117.md`](./内网MUP沙箱库Vault换根说明_20261117.md) |
| 切到副本库后写工具把文件写进了生产 Vault | `MUP_VAULT_ROOT` / `--vault-root` 没指向沙盒 Vault；按 Vault 换根说明 §6 设 `MUP_VAULT_ROOT` + `MUP_PROD_VAULT_ROOT` |
| 找不到可执行文件 | 确认 MUP 安装在 `mup_paths.INSTALL_INI_CANDIDATES` 覆盖的目录；或手工启动 MUP 后用 `--no-restart` 只改配置 |

## 可复现性

- 单元测试：`python -m pytest tests/test_mup_switch_db.py -q`
  （只操作临时配置，不启 MUP、不碰真实 `user.config`）。
- 切换后核对：`python mup_switch_db.py --show`。
