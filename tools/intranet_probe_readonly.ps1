#requires -Version 5.1
<#
只读探针：内网 MUP 适配调查用，不依赖 sqlcmd。

用途
----
在装不了 sqlcmd 的内网机器上，用 .NET Framework 自带的 System.Data.SqlClient
完成只读核验：实例、库、权限、表数、副本库、Vault 路径。
脚本只执行内置的 SELECT，不接受任意 SQL；不写库、不建/删文件、不改配置。

认证
----
默认 Windows 集成认证：
  powershell -NoProfile -ExecutionPolicy Bypass -File intranet_probe_readonly.ps1 `
      -Server "WIN-D1CV4QF2COF\MUP,57000" -Database "MUPDB"

SQL 登录（仅备选；密码只从受保护文件首行读取，不进 argv）：
  ... -User "<MUP_AUTO_RO>" -PasswordFile "D:\secure\mup_ro.txt"

输出：JSON 到 stdout；连接/查询失败写 stderr 并返回 2/3。
#>
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [Parameter(Mandatory = $true)][string]$Database,
    [string]$User,
    [string]$PasswordFile,
    [string]$VaultPath,
    [string]$CopyDatabase = 'MUPDB_intranet_verify',
    [int]$TimeoutSeconds = 15
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Data

function New-MupConnection {
    if ($User) {
        if (-not $PasswordFile) { throw 'User 需要同时提供 PasswordFile' }
        if (-not (Test-Path -LiteralPath $PasswordFile -PathType Leaf)) {
            throw "PasswordFile 不存在或不是文件: $PasswordFile"
        }
        $secret = Get-Content -LiteralPath $PasswordFile -Encoding UTF8 -TotalCount 1
        if ([string]::IsNullOrEmpty($secret)) { throw "PasswordFile 首行为空: $PasswordFile" }
        # SqlConnectionStringBuilder 实现 IDictionary，PowerShell 会把 `.DataSource`
        # 当作字典键 "DataSource" 而不是 "Data Source"，必须用带空格的规范键。
        $builder = [System.Data.SqlClient.SqlConnectionStringBuilder]::new()
        $builder['Data Source'] = $Server
        $builder['Initial Catalog'] = $Database
        $builder['Connect Timeout'] = $TimeoutSeconds
        $builder['Integrated Security'] = $false
        $builder['User ID'] = $User
        $builder['Password'] = $secret
    }
    else {
        $builder = [System.Data.SqlClient.SqlConnectionStringBuilder]::new()
        $builder['Data Source'] = $Server
        $builder['Initial Catalog'] = $Database
        $builder['Connect Timeout'] = $TimeoutSeconds
        $builder['Integrated Security'] = $true
    }
    # 不把 ConnectionString 打印/记录：SQL 登录时其中含密码。
    # SqlConnectionStringBuilder 实现 IDictionary，PowerShell 的 `.ConnectionString`
    # 适配器会去查字典键而不是属性；用 .NET 方法显式取值。
    $connectionString = [string]$builder.get_ConnectionString()
    return [System.Data.SqlClient.SqlConnection]::new($connectionString)
}

function Invoke-Scalar([System.Data.SqlClient.SqlConnection]$Connection, [string]$Sql, [hashtable]$Parameters = @{}) {
    $command = $Connection.CreateCommand()
    $command.CommandText = $Sql
    $command.CommandTimeout = $TimeoutSeconds
    foreach ($name in $Parameters.Keys) {
        $parameter = $command.Parameters.Add("@$name", [System.Data.SqlDbType]::NVarChar, 256)
        $parameter.Value = [string]$Parameters[$name]
    }
    return $command.ExecuteScalar()
}

$authMode = 'windows-integrated'
if ($User) { $authMode = 'sql-login' }

$report = [ordered]@{
    server   = $Server
    database = $Database
    auth     = $authMode
    checks   = [ordered]@{}
    errors   = @()
}

$connection = $null
try {
    $connection = New-MupConnection
    $connection.Open()
}
catch {
    [Console]::Error.WriteLine("连接失败: $($_.Exception.Message)")
    [Console]::Error.WriteLine([string]$_.ScriptStackTrace)
    exit 2
}

try {
    $report.checks['version'] = [string](Invoke-Scalar $connection 'SELECT @@VERSION')
    $report.checks['database'] = [string](Invoke-Scalar $connection 'SELECT DB_NAME()')
    $report.checks['collation'] = [string](Invoke-Scalar $connection "SELECT CONVERT(nvarchar(128), SERVERPROPERTY('Collation'))")
    $report.checks['login_name'] = [string](Invoke-Scalar $connection 'SELECT SUSER_SNAME()')
    $report.checks['is_sysadmin'] = [int](Invoke-Scalar $connection "SELECT IS_SRVROLEMEMBER('sysadmin')")
    $report.checks['table_count'] = [int](Invoke-Scalar $connection 'SELECT COUNT(*) FROM sys.tables')
    $report.checks['has_select'] = [int](Invoke-Scalar $connection 'SELECT HAS_PERMS_BY_NAME(DB_NAME(), ''DATABASE'', ''SELECT'')')
    $report.checks['has_insert'] = [int](Invoke-Scalar $connection 'SELECT HAS_PERMS_BY_NAME(DB_NAME(), ''DATABASE'', ''INSERT'')')

    $report.checks['copy_database_exists'] = [int](Invoke-Scalar $connection 'SELECT COUNT(*) FROM sys.databases WHERE name = @name' @{ name = $CopyDatabase })
    if ($report.checks['copy_database_exists'] -eq 1) {
        $report.checks['copy_database_has_insert'] = [int](Invoke-Scalar $connection 'SELECT HAS_PERMS_BY_NAME(@name, ''DATABASE'', ''INSERT'')' @{ name = $CopyDatabase })
        $report.checks['copy_database_has_select'] = [int](Invoke-Scalar $connection 'SELECT HAS_PERMS_BY_NAME(@name, ''DATABASE'', ''SELECT'')' @{ name = $CopyDatabase })
    }

    if ($VaultPath) {
        $exists = Test-Path -LiteralPath $VaultPath
        $report.checks['vault_path'] = $VaultPath
        $report.checks['vault_exists'] = [bool]$exists
        if ($exists) {
            try {
                $report.checks['vault_top_level_entries'] = @(Get-ChildItem -LiteralPath $VaultPath -Force -ErrorAction Stop).Count
            }
            catch {
                $report.errors += "Vault 可读性检查失败: $($_.Exception.Message)"
            }
        }
    }
}
catch {
    [Console]::Error.WriteLine("查询失败: $($_.Exception.Message)")
    exit 3
}
finally {
    if ($connection -and $connection.State -ne [System.Data.ConnectionState]::Closed) { $connection.Close() }
}

# Windows PowerShell 5.1 的 ConvertTo-Json 对纯 ASCII 输出稳定；
# 中文路径/错误已在上面单独处理，不在这里做二次编码转换。
$report | ConvertTo-Json -Depth 6
exit 0
