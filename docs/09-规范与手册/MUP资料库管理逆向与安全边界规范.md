# MUP 资料库管理逆向与安全边界规范

> 本文档为阶段 2 产物，基于对 MUP（`%ProgramFiles%\Meteodyn\MeteodynUniverse\`）托管程序集的 **REA（Reverse Engineer Anything）** 静态分析与本地库 `MUPLocalDb` 只读 Schema/外键核查（仅用于理解表结构与删除/引用约束，绝不触碰授权/加密狗逻辑）。

---

## 1. 取证来源（REA + Schema）

### 1.1 已核查的 MUP 程序集（REA `inspect_managed_members`）

| 领域 | 程序集 | 关键类型 / 方法 |
|---|---|---|
| 气象数据 | `MTDClimatologyServices.dll`、`MTDClimatologyDomainModelContext.dll`、`MTDClimatologyWpf.dll` | `IMTDClimatologyServices.IsNameExists`、`MTDClimatologySummaryViewModel` (`CanSetName`, `CanSetType`, `AvailableDataPerHeights`, `IsUsedInSynthesis`)、`MTDClimatologyLightViewModel.IsUsed` |
| 地理信息 | `MTDGeoDataServices.dll`、`MTDGeoDataDomainModelContext.dll`、`MTDGeoDataWpf.dll`、`MTDFileServices.dll` | `MTDGeoDataService.IsUsedGeoData` → `IMTDFileUsageService.IsUsedFile` / `IsUsedStream`；`MTDGeoDataService.Delete`、`NameAlreadyExists`、`UpdateGeoDataProjection` |
| 风机机型 | `MTDWindTurbineTypeServices.dll`、`MTDWindTurbineTypeDomainModelContext.dll`、`MTDWindTurbineTypesWpf.dll` | `IMTDWindTurbineTypeAvailabilityService.IsReadOnly`、`IReadOnlyWindTurbineTypeService.NameAlreadyExists` / `GetAll` / `GetSummary`、`MTDWindTurbineTypeService.Delete` |
| 站点与综合依赖 | `MTDSiteDomainModelContext.dll`、`MTDWRAAnalysisDomainModelContext.dll`、`MTDCFDDomainModelContext.dll`、`MTDManagementCommand.dll` | `EnvironmentData`、`DataSource`、`Case_EnvironmentDatas`、`Elements`、`WRAAnalysis`、`WRAAnalysisClimatologyConfiguration`、`WRAWTType`、`MTDDbStatistics` 孤儿文件统计模式 |

---

## 2. 三大资料库表结构与引用检查（`IsUsed`）

### 2.1 气象数据（`dbo.Climatologies`）

- **主表字段**：`Id`, `Name`, `Summary_Description`, `Summary_Latitude`, `Summary_Longitude`, `Summary_MeasurementPeriodBeginning`, `Summary_MeasurementPeriodEnd`, `GroundElevation`, `Discriminator`, `CreationDate`, `ModificationDate`, `OwnerId`, `AccessLevel`
- **子表层级与 SQLite/SQL Server 外键行为**：
  - `ClimatologyHeights` (`Climatology_Id`, `CASCADE`)
    - `ClimatologyStabilities` (`ClimatologyHeight_Id`, `CASCADE`)
      - `ClimatologyFrequenciesContainers` (`ClimatologyStability_Id`, **`NO_ACTION`**)
    - `ClimatologyTurbulences` (`ClimatologyHeight_Id`, **`NO_ACTION`**)
    - `ClimatologyTurbulenceStandardDeviations` (`ClimatologyHeight_Id`, **`NO_ACTION`**)
    - `ClimatologyTimeSeries` (`ClimatologyHeight_TimeSeries_Id` / `ClimatologyHeight_CorrectedTimeSeries_Id`, **`NO_ACTION`**)
      - `Files` (`ClimatologyTimeSeries_Id`, **`NO_ACTION`**)
    - `Files` (`ClimatoMultiMesoAssociation_File_Id` / `ClimatoMultiMesoData_File_Id`, **`NO_ACTION`**)
  - `ClimatologyLidarCorrectionData` (`Climatology_Id`, **`NO_ACTION`**)
- **引用拦截口径（`check_weather_references`）**：
  - **硬引用（禁止删除）**：
    1. `dbo.WRAAnalysisClimatologyConfiguration.Climatology_Id = id`（经 `WRAAnalysis_ClimatologyConfiguration` / `WRAAnalysis_TemporalClimatology` 关联 `dbo.WRAAnalysis`）
    2. `dbo.WRAAnalysis.ReferenceClimatology_Id = id` 或 `dbo.WRAAnalysis.ExtremeWindReference_Id = id`
  - **软引用提示（同名测风塔）**：
    - `dbo.Elements.Label == Climatologies.Name`（MUP 通过测风塔名称而非外键关联，详查与弹窗需提示，但由操作员决定是否重命名/清理）。
- **只读与可编辑字段**：
  - `AccessLevel = 0`（系统内置公共样本）禁止改名或删除；
  - 自定义条目的安全可编辑字段：`Name`（唯一性校验）、`Summary_Description`、`GroundElevation`、`Summary_Latitude`、`Summary_Longitude`。

### 2.2 地理信息（`dbo.GeoData`，`Nature=1` 地形 / `Nature=2` 粗糙度）

- **主表与关联表**：`dbo.GeoData` (`File_Id` → `dbo.Files`, `OGCStream_Id` → `dbo.OgcStream`, `Epsg`, `FootprintJSON`, `Size`, `Nature`, `OwnerId`, `AccessLevel`)。
- **引用拦截口径（`check_geodata_references`，对应 REA `MTDGeoDataService.IsUsedGeoData`）**：
  - `File_Id` 被以下全部 12 处 `dbo.Files.Id` 外键之一引用（`mup_library_catalog._FILES_REF_TABLES`，11 张外部表 + `GeoData` 自引用）即判定 `is_used = True`（禁止删除）：
    - `dbo.DataSource.File_Id`（经 `EnvironmentData` → `Sites` / `Case_EnvironmentDatas` → `Cases`）
    - `dbo.EnvironmentData.CorrespondenceFile_Id`
    - `dbo.CFDInputFiles.FileId`、`dbo.CFDResultFiles.FileId`、`dbo.WRAnalysisInputFiles.FileId`、`dbo.WRAnalysisResultFiles.FileId`、`dbo.OPTWTLInputFiles.File_Id`、`dbo.OPTWTLResultFiles.File_Id`
    - `dbo.DocumentCollection_Files.FileId`、`dbo.WTType.Image_Id`、`dbo.Files.ParentFile_Id`
    - `dbo.GeoData.Id != target_id` 且共用同一 `File_Id`（同文件多条目）
  - `OGCStream_Id` 被以下任意表引用即判定 `is_used = True`：
    - `dbo.DataSource.TopographyStream_Id`
    - `dbo.GeoData.Id != target_id` 且共用同一 `OGCStream_Id`（同在线流多条目）
- **只读与可编辑字段**：
  - `AccessLevel = 0` 或在线 `OGCStream` 内置只读条目禁止删除；
  - 安全可编辑字段：`Title`（同 `Nature` 下唯一校验）、`Description`。
- **物理文件策略**：Vault 下物理文件可能被多条目或手工目录引用，安全删除**只清理数据库元数据（与独享 `Files` 行）**，不擅自删除磁盘 Vault 文件（在结果报告中提示路径由用户自行处置）。

### 2.3 风机机型与曲线（`dbo.WTType`）

- **主表与子表**：
  - `dbo.WTType` ↔ `WTTypeDesign` (`RotorDiameter`, `RatedPower`, `CutInSpeed`, `CutOutSpeed`, `RatedWindSpeed`, ...)
  - `dbo.WTTypeVersion` (`WTType_Id`, `Name`, `Type`: `0`=性能版本 / `1`=噪声版本)
  - `dbo.WTTypeCurve` (`WTTypeCurveCollection_Id`, `Version`, `AirDensity`, `TurbulenceIntensity`, `Discriminator`, `PersistedValues` varbinary NRBF 数据集，由 `mup_dataset.read_dataset` 解码为 `(wind_speed, power_mw_or_ct)`)
  - `dbo.WTTypeHubCollection` ↔ `dbo.WTTypeHub` (`Height`)
- **引用拦截口径（`check_turbine_references`）**：
  1. `dbo.WRAWTType`：`WindTurbineTypeId = wt_id`（硬引用 `hard=True`）或共享 `PowerCurves_Id` / `ThrustCurves_Id` / `Design_Id` / `Certification_Id`（关联 `dbo.WRAAnalysis`）
  2. `dbo.OPTWTLWTType`：`WindTurbineTypeId = wt_id`（硬引用 `hard=True`）或共享 `PowerCurves_Id` / `ThrustCurves_Id` / `Design_Id` / `WTTypeHubCollection_Id`
- **共享集合是软引用**：`PowerCurves_Id` / `ThrustCurves_Id` / `NoisesFrequencyCurves_Id` / `NoisesWindSpeedCurves_Id` / `Design_Id` / `WTTypeHubCollection_Id` / `Certification_Id` 可能被多个机型或计算快照共用。删除机型时：
  - **引用检查**（`check_turbine_references`）会把这些共享列标为软引用（`hard=False`）一并列出，避免操作员误以为完全无关联，但不会阻断本机型主表的安全删除；
  - **实际删除**（`_build_turbine_delete_sql`）对各集合行均加 `IF NOT EXISTS` 守卫（仍被其它 `WTType` / `WRAWTType` / `OPTWTLWTType` / 厂家或工厂等引用时整条不删），因此共享集合不会因删一个机型而消失。
- **只读与可编辑字段**：
  - `AccessLevel = 0`（对应 REA `IMTDWindTurbineTypeAvailabilityService.IsReadOnly`）禁止改名/删除；
  - 安全可编辑字段：`Name`（唯一性校验）、`TurbineModel`、`Country`、`Description`。

### 2.4 删除顺序（与写者回滚同口径）

机型删除（`_build_turbine_delete_sql`）按 `mup_turbine_import` 写者回滚的顺序进行，否则会撞外键：

1. `WTTypeVersion` → 2. `WTTypeManufacturerProductivity` → 3. `WTTypeFactoryProductivity` → 4. `WTType` → 5. 曲线与曲线集合（`IF NOT EXISTS` 守卫确认 `PowerCurves_Id` / `ThrustCurves_Id` / `NoisesFrequencyCurves_Id` / `NoisesWindSpeedCurves_Id` 均不被其它 `WTType` / `WRAWTType` / `OPTWTLWTType` 引用后，先删 `WTTypeCurve` 再删 `WTTypeCurveCollection`）→ 6. `WTTypeDesign`（`IF NOT EXISTS` 守卫）→ 7. `WTTypeCertification`（`IF NOT EXISTS` 守卫）→ 8. `WTTypeHub` → 9. `WTTypeHubCollection`（`IF NOT EXISTS` 守卫）→ 10. `DocumentCollection_Files` → `WTTypeDocumentCollection`（`IF NOT EXISTS` 守卫确认不被其它 `WTType` / `WTTypeFactories` / `WTTypeManufacturer` 引用）。

`Files` 行只在**全部 12 处外键都不再引用**（`_build_files_delete_sql`：`IF NOT EXISTS ... DELETE`）时才删，`Image_Id` / 地理文件均同此口径。

### 2.5 文本读写口径（中文与特殊字符）

- **写**：一律用 `mup_weather_import._sql_text`。ASCII → `N'...'`；非 ASCII → `CONVERT(nvarchar(max), 0x<UTF-16LE hex>)`。**不要**手写 `_sql_nvarchar` 或直接拼 `N'...'`（CP936 连接下会乱码或断引号）。
- **读回真值**（回滚 / 改名前的旧值 / `plan.json`）：使用 `mup_library_catalog._hex_text_expr` 生成
  `CASE WHEN col IS NULL THEN 'NULL' ELSE CONVERT(varchar(max), CONVERT(varbinary(max), col), 2) END`
  → hex → `bytes.fromhex(...).decode("utf-16-le")`（`mup_library_catalog._decode_text_token`）。
- **不要用** `mup_environment_library.sql_text_expr` 读回：它是**展示净化**（`|`→`¦`、CR/LF→空格），用来回写会破坏原值。

---

## 3. 安全护栏（Fail-Closed）

1. **只读优先**：列表查询、详细矩阵检查、NRBF 曲线解码、统计指标汇总与引用追踪全部只用 `SELECT`。
2. **主库门禁**：涉及任何写操作（`rename_or_update_metadata`、`safe_delete_item`）默认拒绝写入主库（如 `MUPLocalDb`），除非调用方显式传入 `allow_prod=True` 并通过名称二次确认门禁（`DangerConfirmDialogQt`）。
3. **试运行与回滚产物**：写操作均支持 `apply=False` 试运行，无论演练还是真执行均在日志目录生成 `plan.json`、`apply.sql` 与 `rollback.sql`。
4. **有引用绝不删**：`safe_delete_item` 在规划与执行前强制调用对应 `check_*_references`，任一硬引用非空即 `fail-closed` 拒绝删除并列出引用来源。
