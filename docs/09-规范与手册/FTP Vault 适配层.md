# FTP Vault 适配层（读 + 写）

适用：内网 MUP 的 vault 是 **FTP 扁平根**（`ftp://newftpuser@10.102.96.50:21`，
2026-11-23 起；原 `.59` 已废弃），SQL Server 的 `Files` 只有元数据。本文对应：

- `mup_ftp_vault.py` —— 纯 stdlib 的 FTP 适配层：**读**（probe/SIZE/MDTM/NLST/RETR）
  与**写原语**（STOR/DELE + 写后对账）；
- `mup_vault_write.py` —— 写者的「字节往哪写」唯一 owner：本地目录 / FTP 后端二选一；
- `mup_file_journal.py`（schema v3）—— 本地文件与 FTP 对象的统一撤销面。

CLI `mup_ftp_vault.py probe` 仍然**只读**；写入口只供写者（weather / terrain /
roughness）与 journal 回滚调用，不暴露成通用 CLI。

---

## 1. 连接配置

URI 优先级（前者优先）：

| 来源 | 说明 |
|---|---|
| `--vault-uri` | 命令行显式指定，形如 `ftp://user@host:21`（可无 user） |
| `MUP_FTP_URI` | 本适配层专用 |
| `MUP_SEND_VAULT_URI` | 与 `mup_send_host.resolve_vault_uri` 同口径复用 |
| `MUP_VAULT_URI` | 同上，最低优先级 |

- **拒绝带口令的 URI**（`ftp://user:pw@host`）；错误文本不回显原串。
- 口令来源（绝不进 argv / 日志 / 异常 / receipt）：
  - `MUP_FTP_PW`（内联，优先）
  - `MUP_FTP_PW_FILE`（首行，去掉行尾换行）
  - 都未设 → 匿名/空口令；配置了口令却无用户名 → 直接拒绝。
- 固定被动模式 + UTF-8；服务器编码不兼容时关闭后按 `latin-1` 安全回退，
  实际使用的 encoding 写进 receipt（不猜、不静默）。
- 登录并设被动模式后立即 `TYPE I`（二进制传输）。FileZilla Server 的 ASCII
  模式会拒绝 `SIZE`（550 `SIZE not allowed in ASCII mode`）并会破坏上传字节；
  `_open()` 每次连接都先设 `TYPE I`，失败即终止。

## 2. 拍平规则

vault 根 **0 个目录**，约 **65.4 万个文件**。DB `Files.Path` 相对路径到 FTP 名字：

| DB 相对路径 | FTP 扁平名 |
|---|---|
| `SYNTHESIS_FILES\c3b8bc02-…_synthesis_3.wrp` | `SYNTHESIS_FILES_c3b8bc02-…_synthesis_3.wrp` |
| `DATAFILES\OROGRAPHY\x.tif` | `DATAFILES_OROGRAPHY_x.tif` |
| `DATAFILES\ROUGHNESS\x.tif` | `DATAFILES_ROUGHNESS_x.tif` |

规则：目录分隔符 `\` 或 `/` → `_`，级联保留。拒绝空串、绝对路径、盘符、
`.`/`..` 段、空段、控制字符、首尾空白。

**不做反向反解**：`_` 本身有歧义（`DATAFILES_OROGRAPHY_x.tif` 可能由
`DATAFILES\OROGRAPHY\x.tif` 或 `DATAFILES_OROGRAPHY\x.tif` 拍平而来），
反向拆名不唯一。枚举只接受调用方给出的**显式前缀**。

## 3. 读 API 与 probe 示例

```bash
# 单文件 + 期望字节数（内联等号语法）
py -3.11 mup_ftp_vault.py probe \
    --file "SYNTHESIS_FILES\\c3b8bc02-…_synthesis_3.wrp=1080108" --json

# 单文件 + --expect-size
py -3.11 mup_ftp_vault.py probe \
    --file "SYNTHESIS_FILES\\c3b8bc02-…_synthesis_3.wrp" \
    --expect-size 1080108 --json

# 显式前缀枚举（limit 默认 200，上限 2000）
py -3.11 mup_ftp_vault.py probe --list-prefix SYNTHESIS_FILES_ --limit 20 --json
```

退出码：`0` 全部通过；`2` 配置/输入错误（URI、口令来源、拍平路径、limit 等）；
`1` 运行错误、文件不存在或大小不符。`--json` 输出 receipt（`schema` / `ok` /
`uri`（不含 userinfo）/ `user` / `encoding` / `checks[]` / `error`），`--receipt`
可另存一份。所有输出统一脱敏。

读 API：

| 方法 | 语义 |
|---|---|
| `flat_rel(rel)` | 相对路径 → 扁平名（校验失败抛 `FtpVaultConfigError`） |
| `exists(rel)` | `SIZE` 成功即存在；550 → `False`；其他 → typed error |
| `size(rel)` | `SIZE` 字节数；550 → `FtpVaultNotFound` |
| `mtime(rel)` | `MDTM` 的 UTC `datetime`；550 → `None` |
| `download(rel, dest)` | `RETR` 到同目录临时文件，字节数 = `SIZE` 后原子替换 |
| `download_bytes(rel)` | `RETR` 到内存并核对 `SIZE`；不符抛 `FtpVaultMismatch` |
| `list_prefix(prefix, limit=200)` | `NLST <prefix>*`，只保留命中名字，内存不随根规模增长 |

## 4. 写 API（线路 C）

写原语只做「传输 + 对账」，撤销面归 journal：

| 方法 | 语义 |
|---|---|
| `upload(rel, payload)` | `STOR` 内存字节；上传前按拍平规则定位，上传后 `SIZE` 必须等于字节数，否则抛 `FtpVaultMismatch` |
| `upload_file(rel, source_path)` | `STOR` 本地文件（大 tif 不进内存）；同样做 `SIZE` 对账 |
| `verify_remote(rel, expect_size=None, expect_md5_hex=None, deep=False)` | `SIZE` 恒做；给了 `expect_md5_hex` 但 `deep=False` 时记 `md5: skipped`（不伪装成已校验）；`deep=True` 再 `RETR` **流式**算 MD5（64KB 块直接喂 hashlib，不把整份文件读进内存），并把 RETR 实际字节数与 `SIZE` 对账 |
| `delete(rel)` | `DELE` 后 `SIZE` 必须 550 才算删掉；本来就 550 → 返回 `False`；删除前由 journal 负责 digest 对账，绝不盲删 |

写后校验开关：`MUP_FTP_VERIFY=bytes`（或 `1/true/yes/on/md5`）→ 写者把
`mup_vault_write.verify_bytes_enabled()` 传给 `verify_remote(deep=True)`，默认**只做
SIZE**（65 万文件的大 tif 全部 RETR 太贵）。

## 5. 写后端（`mup_vault_write`）

各写者的 `--vault-root` 现在接受两类值，由 `build()` 统一解释：

| 输入 | 后端 | 语义 |
|---|---|---|
| `ftp://…` | `FtpVaultBackend` | 字节直接上传；`uri_for(rel)` 返回 `ftp://host:port/<flat>` |
| 本地/共享目录 | `LocalVault` | 与旧写者逐字一致（`Path(root)/rel`，自动建父目录） |

**P0-4 空壳防线**：连接配置声明 `MUP_VAULT_KIND=ftp`（`mup_profiles.apply_profile`
写入）时，本地目录一律拒绝——内网登录时新建的 `local_*` 只是空壳，字节写进去 MUP
永远读不到。收养/采用模式（文件必须已在本地）用 `require_local=True` 显式拒绝 FTP。

写路径协作：

- `journaled_write(backend, rel, payload, journal=…, owner=…)`；
- `journaled_write_file(backend, rel, source_path, journal=…, owner=…)`（大文件不进内存）。

journal 记录**先落盘、再上传**。FTP 覆盖写会在上传前 `RETR` 旧字节，备份到
journal 同目录（`<flat>.<prior_digest[:12]>.bak`）并记 replace；没有可用备份目录时
拒绝覆盖（fail-closed）。本地覆盖写的备份仍落在 vault 根内（journal 的越界校验）。

## 6. journal v3 与回滚

`mup_file_journal/v3` 在 v2 的本地文件条目外新增 FTP 对象条目：

```json
{
  "scheme": "ftp",
  "path": "ftp://host:21/DATAFILES_ROUGHNESS_x.tif",
  "root": "ftp://host:21/",
  "owner": "roughness-register",
  "action": "create | replace",
  "digest": "<本次上传字节的 sha256>",
  "prior_digest": "<replace 时的旧字节 sha256>",
  "backup": "<本地备份绝对路径>",
  "backup_digest": "<同上>",
  "backup_root": "<备份目录绝对路径>",
  "size": 12345,
  "ftp": {"host": "…", "port": 21, "username": "…",
          "rel": "DATAFILES\\ROUGHNESS\\x.tif", "flat": "DATAFILES_ROUGHNESS_x.tif"}
}
```

回滚（`FileJournal.rollback()`）对 FTP 条目：

- `create`：远端不存在 → `already_absent`；digest 不符 → `conflict`（保留不删）；
  相符 → `DELE` → `removed`；
- `replace`：备份必须存在且在 `backup_root` 内、digest 自洽；远端已是旧字节 →
  `already_restored`；远端被外部改过 → `conflict`；否则重新上传旧字节并核对 SIZE →
  `restored`；
- 连接信息只从条目里的 host/port/username 重建，口令仍只读环境变量；任何失败都落成
  `failed` 明细，不猜、不静默。

v2 journal 仍可载入（向后兼容）；新写的 journal 一律 v3。

## 7. 接入面

- **写者**：`mup_weather_import` / `mup_terrain_import` / `mup_roughness_import`
  的 `apply_plan` / `apply_register_plan` 接受本地目录或 `ftp://`，写后校验按后端
  `SIZE`（+ 可选 MD5）；地形/粗糙度的「收养/采用」模式只支持本地 vault。
- **Launcher**：目标 vault 下拉框展示 FTP 候选（配置里的 `vault.uri`），选中后
  主库/副本库都可执行；主库仍需「允许写入主库」+ 逐次输入库名。FTP URI 原样传给链，
  不再做 `isdir/mkdir`。
- **主库配对守卫**：`mup_excel_build._prod_vault_guard` 对 FTP 只比较
  host/port/username 与连接配置（`MUP_SEND_VAULT_URI` / `MUP_VAULT_URI`），不一致即拒。
- **连接配置**：`mup_profiles.apply_profile` 设置 `MUP_VAULT_KIND`，并把
  `vault.passwordFile` 桥接成 `MUP_FTP_PW_FILE`。
- **large-park**：多边形文件落点必须是本地 `local_<用户>_<GUID>` 工作区；连接配置
  声明 FTP 时 `build_plan` fail-closed（不把字节写进 MUP 读不到的地方）。

## 8. 边界（实测约束）

1. vault **无目录**；FTP 根由服务端账号 Home 决定，URI 不接受路径段。
2. 约 65.4 万文件：**禁止对根做无界全量列举**；`list_prefix` 必须带显式前缀，
   `limit` 上限 2000，达到上限即停止读取并关闭控制连接。
3. `10.102.96.50` 的 **445/SMB 已关闭**，不能挂 UNC 当本地路径用。
4. `.59` 的 vault 已废弃（HPC 不认），排障时不要参考旧路径。
5. `Path("ftp://…")` 在 Windows 上会变成 `WindowsPath('ftp:/…')`；所有 CLI 必须把
   URI 当**原始字符串**传到后端，不能在 argparse 里 `type=Path`。
6. 本机没有真实 `.50` 凭据时只能跑离线测试；`tests/test_mup_ftp_vault.py` 与
   `tests/test_mup_vault_write.py` 全程用假 FTP 对象，不联网、不读真实凭据。

## 9. 后续（明确未实现）

- large-park 多边形文件的 FTP 落点 —— 当前 fail-closed，需要先确认真实读侧
  （MUP 是否按同一拍平规则解析 `DATAFILES\LARGEPARK\…`）。
- 与 `mup_result_fetch` 的宿主管链合并、批量清单对账 —— 未实现。
- 真实 `.50` 联调（需要有效口令与网络），以及「主库 + 生产 FTP」端到端验收 —— 待内网执行。
