# encoding: utf-8
param(
  [Parameter(Mandatory = $true)][string]$InputJson,
  [Parameter(Mandatory = $true)][string]$OutDir,
  [int]$LocaleLcid = 30724
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

try {
  if (-not (Test-Path -LiteralPath $InputJson)) {
    throw "输入 JSON 文件不存在: $InputJson"
  }
  New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

  $jsonText = [System.IO.File]::ReadAllText($InputJson, [System.Text.Encoding]::UTF8)
  $spec = $jsonText | ConvertFrom-Json

  $culture = New-Object System.Globalization.CultureInfo($LocaleLcid)
  $invCulture = [System.Globalization.CultureInfo]::InvariantCulture

  # 1. 构造 DataSet (NewDataSet) 与 DataTable (matrix)
  $ds = New-Object System.Data.DataSet('NewDataSet')
  $ds.CaseSensitive = $false
  $ds.Locale = $culture
  $ds.EnforceConstraints = $true
  $ds.RemotingFormat = [System.Data.SerializationFormat]::Binary

  $table = New-Object System.Data.DataTable('matrix')
  $table.Locale = $culture
  $table.RemotingFormat = [System.Data.SerializationFormat]::Binary

  $colSpeed = New-Object System.Data.DataColumn('speed', [string])
  $colSpeed.AllowDBNull = $true
  [void]$table.Columns.Add($colSpeed)

  $colDir = New-Object System.Data.DataColumn('direction', [string])
  $colDir.AllowDBNull = $true
  [void]$table.Columns.Add($colDir)

  $colVal = New-Object System.Data.DataColumn('value', [string])
  $colVal.AllowDBNull = $true
  [void]$table.Columns.Add($colVal)

  [void]$ds.Tables.Add($table)

  # 2. 逐行填充 matrix 数据
  # 行序：按 speed 外层，direction 内层
  foreach ($item in @($spec.matrix)) {
    $row = $table.NewRow()
    $sVal = [single]$item.speed
    $dVal = [single]$item.direction
    $vVal = [System.BitConverter]::ToSingle([System.BitConverter]::GetBytes([uint32]$item.val_bits), 0)

    $row['speed'] = $sVal.ToString($invCulture)
    $row['direction'] = $dVal.ToString($invCulture)
    $row['value'] = $vVal.ToString('R', $invCulture)
    [void]$table.Rows.Add($row)
  }

  # 3. 序列化为 freq.bin (BinaryFormatter DataSet)
  $freqPath = Join-Path $OutDir 'freq.bin'
  $ms = New-Object System.IO.MemoryStream
  $bf = New-Object System.Runtime.Serialization.Formatters.Binary.BinaryFormatter
  try {
    $bf.Serialize($ms, $ds)
    $freqBytes = $ms.ToArray()
  } finally {
    $ms.Dispose()
  }
  [System.IO.File]::WriteAllBytes($freqPath, $freqBytes)

  # 4. 生成 pct.bin (ASCII "dir|pct;...")
  $pctPath = Join-Path $OutDir 'pct.bin'
  $sb = New-Object System.Text.StringBuilder
  foreach ($item in @($spec.percentages)) {
    $dVal = [single]$item.direction
    $pVal = [System.BitConverter]::ToSingle([System.BitConverter]::GetBytes([uint32]$item.pct_bits), 0)
    $dStr = $dVal.ToString($invCulture)
    $pStr = $pVal.ToString($invCulture)
    [void]$sb.Append($dStr + '|' + $pStr + ';')
  }
  $pctBytes = [System.Text.Encoding]::ASCII.GetBytes($sb.ToString())
  [System.IO.File]::WriteAllBytes($pctPath, $pctBytes)

  # 5. 计算校验哈希
  $sha256 = [System.Security.Cryptography.SHA256]::Create()
  $freqHash = [BitConverter]::ToString($sha256.ComputeHash($freqBytes)).Replace('-', '').ToLowerInvariant()
  $pctHash = [BitConverter]::ToString($sha256.ComputeHash($pctBytes)).Replace('-', '').ToLowerInvariant()

  [Console]::Out.WriteLine("FREQ_LEN=$($freqBytes.Length)")
  [Console]::Out.WriteLine("FREQ_SHA256=$freqHash")
  [Console]::Out.WriteLine("PCT_LEN=$($pctBytes.Length)")
  [Console]::Out.WriteLine("PCT_SHA256=$pctHash")
  exit 0
} catch {
  [Console]::Error.WriteLine("mup_freq.ps1 error: $($_.Exception.Message)")
  exit 1
}
