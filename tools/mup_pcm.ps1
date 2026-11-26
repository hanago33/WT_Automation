# encoding: utf-8
param(
  [Parameter(Mandatory = $true)][ValidateSet('read', 'write', 'format', 'maxid')][string]$Action,
  [string]$Server,
  [string]$Database,
  [string]$ElementIds,
  [string]$InputJson,
  [string]$OutDir,
  [string]$InputDir,
  [string]$OutPath,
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
$numericColumns = @('XPoint', 'YPoint', 'ZPoint', 'HPoint')
$readFields = @('elementId', 'idPoint', 'labelPoint', 'XPoint', 'YPoint',
  'ZPoint', 'HPoint', 'key')

function Escape-Cell([object]$value) {
  if ($null -eq $value) { return '' }
  return [System.Uri]::EscapeDataString([string]$value)
}

function Get-Cell([System.Data.DataRow]$row, [string]$name) {
  if ($null -eq $row -or -not $row.Table.Columns.Contains($name)) { throw "PCM 缺列 $name" }
  return [string]$row[$name]
}

function ConvertTo-Cells([object]$point) {
  $cells = @{}
  foreach ($name in $columnNames) {
    $value = $point.$name
    if ($numericColumns -contains $name) {
      # Production stores .NET [double]->[string] (G15), never Python repr.
      $cells[$name] = [string][double]$value
    } else {
      $cells[$name] = if ($null -eq $value) { '' } else { [string]$value }
    }
  }
  return $cells
}

function Write-CellsUtf8([string]$path, [object[]]$rows) {
  # $rows are already fully escaped lines; do not escape delimiters a second time.
  [System.IO.File]::WriteAllText($path, ($rows -join "`n") + "`n", $utf8NoBom)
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

function New-PcmDataSet {
  $culture = New-Object System.Globalization.CultureInfo(30724)
  $ds = New-Object System.Data.DataSet('NewDataSet')
  $ds.CaseSensitive = $false
  $ds.Locale = $culture
  $ds.EnforceConstraints = $true
  $ds.RemotingFormat = [System.Data.SerializationFormat]::Binary
  $table = New-Object System.Data.DataTable('computation_point')
  $table.Locale = $culture
  $table.RemotingFormat = [System.Data.SerializationFormat]::Binary
  foreach ($name in $columnNames) {
    $column = New-Object System.Data.DataColumn($name, [string])
    $column.AllowDBNull = $true
    [void]$table.Columns.Add($column)
  }
  [void]$ds.Tables.Add($table)
  return $ds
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
  if ($Action -eq 'read') {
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
  } elseif ($Action -eq 'maxid') {
    # 全库 PCM 最大 ComputationId，只回一行 MAX：元素写者在写库前要用它分配
    # 下一个编号。这条路径每次都扫全库 Elements 的 PCM blob，所以：
    #   · 只取 Id + blob 两列，不再逐点回吐行（那是 read 的职责）；
    #   · WITH (NOLOCK)：分配只需要「不撞已有编号」。脏读最多让我们多跳过
    #     几个号（对方回滚），不会撞号。它也免去读者申请的共享锁，因而在未
    #     启用 RCSI 的库上不会与并发 DML / 锁升级互等；本机这类库实测
    #     is_read_committed_snapshot_on=1（读者本来就不取共享锁），此时它是
    #     中性的。注意 NOLOCK 挡不住 schema 变更锁（Sch-M），那条路靠
    #     LockTimeoutMs 在 30 秒内失败。
    #   · 扫描进度走 stderr：成功时调用方丢弃；超时时 Python 会把尾部写进
    #     报错，用来区分「被锁住没动」与「库很大但一直在读」。
    if (-not $Server -or -not $Database) { throw 'maxid 必须给 -Server/-Database' }
    $connection = New-PcmConnection $Server $Database
    $connection.Open()
    try {
      $lock = $connection.CreateCommand()
      $lock.CommandText = "SET LOCK_TIMEOUT $LockTimeoutMs;"
      [void]$lock.ExecuteNonQuery()
      $formatter = New-Object System.Runtime.Serialization.Formatters.Binary.BinaryFormatter
      $command = $connection.CreateCommand()
      $command.CommandText = 'SELECT Id, PersistentComputationModel FROM dbo.Elements WITH (NOLOCK);'
      $reader = $command.ExecuteReader()
      try {
        $maxId = 0
        $scanned = 0
        while ($reader.Read()) {
          if ($reader.IsDBNull(1)) { continue }
          $blob = $reader.GetValue(1)
          if ($blob.Length -eq 0) { continue }
          $elementId = [string]$reader.GetValue(0)
          $ms = New-Object System.IO.MemoryStream(, [byte[]]$blob)
          try {
            $ds = $formatter.Deserialize($ms)
            Assert-PcmTable $ds "元素 $elementId"
            foreach ($row in $ds.Tables[0].Rows) {
              $raw = Get-Cell $row 'idPoint'
              $id = 0
              if (-not [int]::TryParse($raw, [ref]$id)) {
                throw "元素 $elementId idPoint 不是整数: '$raw'"
              }
              if ($id -gt $maxId) { $maxId = $id }
            }
          } catch {
            [Console]::Error.WriteLine("PCM 损坏 blob: ${elementId}: $($_.Exception.Message)")
            throw
          } finally {
            $ms.Dispose()
          }
          $scanned++
          if ($scanned % 200 -eq 0) {
            [Console]::Error.WriteLine("maxid: 已扫描 $scanned 个元素，当前最大 ComputationId=$maxId")
          }
        }
      } finally {
        $reader.Dispose()
      }
      [Console]::Out.WriteLine("MAX|$maxId")
    } finally {
      $connection.Dispose()
    }
  } elseif ($Action -eq 'write') {
    if (-not $InputJson -or -not $OutDir) { throw 'write 必须给 -InputJson/-OutDir' }
    $text = [System.IO.File]::ReadAllText($InputJson, [System.Text.Encoding]::UTF8)
    $spec = $text | ConvertFrom-Json
    if (-not $spec.elements) { throw 'write 输入缺 elements' }
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
    $formatter = New-Object System.Runtime.Serialization.Formatters.Binary.BinaryFormatter
    foreach ($element in @($spec.elements)) {
      $elementId = [string]$element.elementId
      if ($elementId -notmatch '^[A-Za-z0-9-]{1,64}$') { throw "元素 Id 不合法: $elementId" }
      $ds = New-PcmDataSet
      $table = $ds.Tables[0]
      $points = @($element.points)
      # Production serializes one [string] object per distinct 'key' value and
      # emits MemberReference for later rows. Pool only this column: pooling
      # other columns makes the blob shorter than production.
      $keyPool = @{}
      foreach ($point in $points) {
        $cells = ConvertTo-Cells $point
        $row = $table.NewRow()
        foreach ($name in $columnNames) {
          if ($name -eq 'key') {
            $keyValue = [string]$cells[$name]
            if (-not $keyPool.ContainsKey($keyValue)) { $keyPool[$keyValue] = $keyValue }
            $cell = $keyPool[$keyValue]
          } else {
            $cell = [string]$cells[$name]
          }
          $row[$name] = $cell
        }
        [void]$table.Rows.Add($row)
      }
      $ms = New-Object System.IO.MemoryStream
      try {
        $formatter.Serialize($ms, $ds)
        $bytes = $ms.ToArray()
      } finally {
        $ms.Dispose()
      }
      $path = Join-Path $OutDir ($elementId + '.bin')
      [System.IO.File]::WriteAllBytes($path, $bytes)
      # Metadata is pure ASCII and includes no blob contents.
      [Console]::Out.WriteLine("$elementId|$($bytes.Length)|$($points.Count)")
    }
  } elseif ($Action -eq 'format') {
    if (-not $InputJson -or -not $OutPath) { throw 'format 必须给 -InputJson/-OutPath' }
    $text = [System.IO.File]::ReadAllText($InputJson, [System.Text.Encoding]::UTF8)
    $spec = $text | ConvertFrom-Json
    $rows = foreach ($point in @($spec.points)) {
      $cells = ConvertTo-Cells $point
      @($columnNames | ForEach-Object { Escape-Cell $cells[$_] }) -join '|'
    }
    Write-CellsUtf8 $OutPath $rows
  }
  exit 0
} catch {
  [Console]::Error.WriteLine("mup_pcm.ps1 ${Action}: $($_.Exception.Message)")
  exit 1
}
