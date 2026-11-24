# FTP Vault 适配层（只读探针）

适用：内网 MUP 的 vault 是 **FTP 扁平根**（`ftp://newftpuser@10.102.96.50:21`，
2026-11-23 起；原 `.59` 已废弃），SQL Server 的 `Files` 只有元数据。本文对应
`mup_ftp_vault.py` —— 纯 stdlib 的 FTP 只读适配层，当前波次**只做能力与诊断探针**。

> 只读红线：本模块只发 `TYPE I`（登录后切二进制传输类型；只设传输模式，不是写操作）
> 与 `SIZE` / `MDTM` / `NLST` / `RETR`。没有上传、删除、改名、建目录入口，CLI 也不
> 暴露任何写操作。结果文件读取仍由 `mup_result_fetch.py` 走宿主 `Resolve`/`Save`
> 完成，本模块不替代它。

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
- 登录并设被动模式后立即 `TYPE I`（二进制传输）；FileZilla Server 的 ASCII
  模式会拒绝 `SIZE`（550 `SIZE not allowed in ASCII mode`），失败即终止探针。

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

## 3. probe 示例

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

Python API（供后续波次复用）：

| 方法 | 语义 |
|---|---|
| `flat_rel(rel)` | 相对路径 → 扁平名（校验失败抛 `FtpVaultConfigError`） |
| `exists(rel)` | `SIZE` 成功即存在；550 → `False`；其他 → typed error |
| `size(rel)` | `SIZE` 字节数；550 → `FtpVaultNotFound` |
| `mtime(rel)` | `MDTM` 的 UTC `datetime`；550 → `None` |
| `download(rel, dest)` | `RETR` 到同目录临时文件，字节数 = `SIZE` 后原子替换 |
| `list_prefix(prefix, limit=200)` | `NLST <prefix>*`，只保留命中名字，内存不随根规模增长 |

## 4. 边界（实测约束）

1. vault **无目录**；FTP 根由服务端账号 Home 决定，URI 不接受路径段。
2. 约 65.4 万文件：**禁止对根做无界全量列举**；`list_prefix` 必须带显式前缀，
   `limit` 上限 2000，达到上限即停止读取并关闭控制连接。
3. `10.102.96.50` 的 **445/SMB 已关闭**，不能挂 UNC 当本地路径用。
4. `.59` 的 vault 已废弃（HPC 不认），排障时不要参考旧路径。
5. 本机没有真实 `.50` 凭据时只能跑离线测试；`tests/test_mup_ftp_vault.py`
   全程用假 FTP 对象，不联网、不读真实凭据。

## 5. 后续（明确未实现）

- 「主数据写 vault」：上传/覆盖/删除、写后校验、失败回滚 —— **本波未实现**，
  模块内部也没有留下写接口或 CLI 开关。
- 与 `mup_result_fetch` 的宿主链路合并、批量清单对账 —— 未实现。
- 真实 `.50` 联调（需要有效口令与网络）—— 未执行。