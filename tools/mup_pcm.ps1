# encoding: utf-8
# PCM 只读宿主：从 SQL Server（或本地 .bin 目录）反解 DataSet blob 并输出单元格。
# 序列化/本地反解已由 mup_dataset（纯 Python）接管，这里只剩**数据库读取**——
# sqlcmd 会把大 varbinary 截断（实测 256/16000 字符上限），必须走 .NET SqlClient。
# 只读：不写库、不启动 MUP、不碰许可。
param(
  [Parameter(Mandatory = $true)][ValidateSet('read')][string]$Action,
  [string]$Server,
  [string]$Database,
  [string]$ElementIds,
  [string]$InputDir,
  # 锁等待上限（毫秒）：owner 是 mup_sql.LOCK_TIMEOUT_MS，Python 调用方显式传入，
  # 不在这里另存一份字面量（两处各自维护必然会漂移）。
  [int]$LockTimeoutMs = 30000,
  [switch]$Full
)

$ErrorActionPreference = 'Stop'
# All stdout is explicitly UTF-8 without BOM. Python decodes it as UTF-8; no CP936 fallback.
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

$columnNames = @('key', 'subKey', 'elementId', 'idPoint', 'labelPoint',
  'XPoint', 'YPoint', 'ZPoint', 'HPoint', 'posres', 'HZCoordType')

function Escape-Cell([object]$value) {
  if ($null -eq $value) { return '' }
  return [System.Uri]::EscapeDataString([string]$value)
}

function Get-Cell([System.Data.DataRow]$row, [string]$name) {
  if ($null -eq $row -or -not $row.Table.Columns.Contains($name)) { throw "PCM 缺列 $name" }
  return [string]$row[$name]
}

function Emit-DataRow([System.Data.DataRow]$row, [string]$elementId) {
  if ($Full) {
    $values = @($columnNames | ForEach-Object { Escape-Cell (Get-Cell $row $_) })
  } else {
    $values = @(
      (Escape-Cell $elementId),
      (Escape-Cell (Get-Cell $row 'idPoint')),
      (Escape-Cell (Get-Cell $row 'labelPoint')),
      (Escape-Cell (Get-Cell $row 'XPoint')),
      (Escape-Cell (Get-Cell $row 'YPoint')),
      (Escape-Cell (Get-Cell $row 'ZPoint')),
      (Escape-Cell (Get-Cell $row 'HPoint')),
      (Escape-Cell (Get-Cell $row 'key'))
    )
  }
  [Console]::Out.WriteLine(($values -join '|'))
}

function Read-PcmFile([string]$path, [string]$defaultElementId, [object]$formatter) {
  $bytes = [System.IO.File]::ReadAllBytes($path)
  if ($bytes.Length -eq 0) { return }
  $ms = New-Object System.IO.MemoryStream(, $bytes)
  try {
    $ds = $formatter.Deserialize($ms)
    if ($ds.Tables.Count -ne 1) { throw "PCM DataSet 表数 $($ds.Tables.Count) 不为 1" }
    $table = $ds.Tables[0]
    if ($table.TableName -ne 'computation_point') {
      throw "PCM 表名 $($table.TableName) 不为 computation_point"
    }
    foreach ($row in $table.Rows) {
      $eid = Get-Cell $row 'elementId'
      if (-not $eid) { $eid = $defaultElementId }
      Emit-DataRow $row $eid
    }
  } finally {
    $ms.Dispose()
  }
}

function Protect-SqlText([string]$value) {
  return $value.Replace("'", "''")
}

function New-PcmConnection([string]$Server, [string]$Database) {
  if (-not $Server -or -not $Database) { throw '必须给 -Server/-Database（或 -InputDir）' }
  if ($Database -notmatch '^[A-Za-z0-9_]{1,64}$') { throw "库名不合法: $Database" }
  # 认证与 mup_sql 同口径：设了 MUP_SQL_USER 时用 SQL 认证（口令只在
  # $env:SQLCMDPASSWORD，绝不进 argv/日志）；未设则保持 Integrated Security。
  # 连接串经 SqlConnectionStringBuilder 拼装，账号/口令里的 ; 等字符不会破坏语法。
  $builder = New-Object System.Data.SqlClient.SqlConnectionStringBuilder
  $builder['Data Source'] = $Server
  $builder['Initial Catalog'] = $Database
  if ($env:MUP_SQL_USER) {
    if (-not $env:SQLCMDPASSWORD) {
      throw 'MUP_SQL_USER 已设置但子进程缺少 SQLCMDPASSWORD（口令文件未生效）'
    }
    $builder['User ID'] = $env:MUP_SQL_USER
    $builder['Password'] = $env:SQLCMDPASSWORD
  } else {
    $builder['Integrated Security'] = $true
  }
  return New-Object System.Data.SqlClient.SqlConnection($builder.ConnectionString)
}

function Assert-PcmTable([object]$ds, [string]$context) {
  # 只校验不返回表：DataTable 经 PowerShell 函数输出会被枚举成行数组，
  # 调用方必须继续用 $ds.Tables[0] 取原表（否则逐列取值为空而报缺列）。
  if ($ds.Tables.Count -ne 1 -or $ds.Tables[0].TableName -ne 'computation_point') {
    throw "$context PCM schema 不合法"
  }
}

try {
  $formatter = New-Object System.Runtime.Serialization.Formatters.Binary.BinaryFormatter
  if ($InputDir) {
    $files = Get-ChildItem -LiteralPath $InputDir -Filter '*.bin' -File | Sort-Object Name
    foreach ($file in $files) {
      Read-PcmFile $file.FullName ([System.IO.Path]::GetFileNameWithoutExtension($file.Name)) $formatter
    }
  } else {
    $connection = New-PcmConnection $Server $Database
    $connection.Open()
    try {
      # 读校验路径保持严格读：被其他会话锁住时最多等 $LockTimeoutMs 就报错，
      # 不再让整个写者卡在 600 秒的子进程超时上（内网 2026-11-26 实测）。
      $lock = $connection.CreateCommand()
      $lock.CommandText = "SET LOCK_TIMEOUT $LockTimeoutMs;"
      [void]$lock.ExecuteNonQuery()
      $command = $connection.CreateCommand()
      $command.CommandText = 'SELECT Id, Label, Discriminator, PersistentComputationModel FROM dbo.Elements'
      if ($ElementIds) {
        $literals = @($ElementIds -split ',' | ForEach-Object {
          $id = $_.Trim()
          if ($id -notmatch '^[A-Za-z0-9-]{1,64}$') { throw "元素 Id 不合法: $id" }
          "N'" + (Protect-SqlText $id) + "'"
        })
        if ($literals.Count -gt 0) {
          $command.CommandText += ' WHERE Id IN (' + ($literals -join ',') + ')'
        }
      }
      $command.CommandText += ';'
      $reader = $command.ExecuteReader()
      try {
        while ($reader.Read()) {
          if ($reader.IsDBNull(3)) { continue }
          $blob = $reader.GetValue(3)
          if ($blob.Length -eq 0) { continue }
          $elementId = [string]$reader.GetValue(0)
          $label = [string]$reader.GetValue(1)
          $ms = New-Object System.IO.MemoryStream(, [byte[]]$blob)
          try {
            $ds = $formatter.Deserialize($ms)
            Assert-PcmTable $ds "元素 $label($elementId)"
            foreach ($row in $ds.Tables[0].Rows) { Emit-DataRow $row $elementId }
          } catch {
            [Console]::Error.WriteLine("PCM 损坏 blob: $label($elementId): $($_.Exception.Message)")
            throw
          } finally {
            $ms.Dispose()
          }
        }
      } finally {
        $reader.Dispose()
      }
    } finally {
      $connection.Dispose()
    }
  }
  exit 0
} catch {
  [Console]::Error.WriteLine("mup_pcm.ps1 ${Action}: $($_.Exception.Message)")
  exit 1
}