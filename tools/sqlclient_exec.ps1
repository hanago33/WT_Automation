# encoding note: 本文件必须保存为 UTF-8 with BOM（PowerShell 5.1 无 BOM 会按 GBK 解析中文注释/字符串）。
# dotnet 后端执行器：System.Data.SqlClient 直连，输出契约与 sqlcmd -h -1 -W -s | 对齐。
# 输入：SQL 从 stdin 以 UTF-8 字节读入；凭据：用户名 MUP_SQL_USER、密码只读 SQLCMDPASSWORD，绝不进 argv。
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [Parameter(Mandatory = $true)][string]$Database,
    [Parameter(Mandatory = $true)][int]$TimeoutSeconds
)

$ErrorActionPreference = 'Stop'

# 输出侧统一 UTF-8：stdout/stderr 写入方都使用 Console.OutputEncoding。
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Fail([string]$message) {
    [Console]::Error.WriteLine($message)
    exit 1
}

try {
    # stdin 是重定向管道，Console.In 会按控制台输入码页解码；这里直接读原始字节再按 UTF-8 解码。
    $stdinStream = [Console]::OpenStandardInput()
    $memoryStream = New-Object System.IO.MemoryStream
    $stdinStream.CopyTo($memoryStream)
    $sql = [System.Text.Encoding]::UTF8.GetString($memoryStream.ToArray())
    if ([string]::IsNullOrWhiteSpace($sql)) {
        Fail "no SQL received on stdin"
    }

    $builder = New-Object System.Data.SqlClient.SqlConnectionStringBuilder
    # 只用规范键名赋值；连接串本身绝不打印（Fail 输出也只含异常文本，SqlException 不含密码）。
    $builder['Data Source'] = $Server
    $builder['Initial Catalog'] = $Database
    $builder['Connect Timeout'] = $TimeoutSeconds

    $user = $env:MUP_SQL_USER
    if ($user) {
        $password = $env:SQLCMDPASSWORD
        if (-not $password) {
            Fail "MUP_SQL_USER is set but SQLCMDPASSWORD is not set"
        }
        $builder['User ID'] = $user
        $builder['Password'] = $password
    } else {
        $builder['Integrated Security'] = $true
    }

    $connection = New-Object System.Data.SqlClient.SqlConnection($builder.ConnectionString)
    $connection.Open()
    try {
        $command = $connection.CreateCommand()
        $command.CommandText = $sql
        $command.CommandTimeout = $TimeoutSeconds
        $reader = $command.ExecuteReader()
        try {
            while ($reader.Read()) {
                $cells = New-Object System.Collections.Generic.List[string]
                for ($i = 0; $i -lt $reader.FieldCount; $i++) {
                    if ($reader.IsDBNull($i)) {
                        # NULL → 字面 NULL（sqlcmd 在同一参数下对 NULL 就是这么渲染的，
                        # 逐字节对齐以沿用既有调用方解析；空字符串字段才输出为空）。
                        $cells.Add('NULL')
                        continue
                    }
                    $value = $reader.GetValue($i)
                    if ($value -is [byte[]]) {
                        $cells.Add(([System.BitConverter]::ToString($value)).Replace('-', ''))
                        continue
                    }
                    if ($value -is [bool]) {
                        # bit 列：sqlcmd 渲染 0/1，而 Boolean.ToString() 是 True/False。
                        # 写后校验按 "0"/"1" 比较（如粗糙度 UseRasterization），
                        # True/False 会把正确写入误判成不一致并触发整步回滚。
                        $cells.Add($(if ($value) { '1' } else { '0' }))
                        continue
                    }
                    $text = [System.Convert]::ToString($value, [System.Globalization.CultureInfo]::InvariantCulture)
                    $cells.Add($text.TrimEnd())
                }
                [Console]::Out.WriteLine(($cells -join '|'))
            }
        } finally {
            $reader.Dispose()
        }
    } finally {
        $connection.Dispose()
    }
} catch {
    # SQL Server 原始错误写 stderr、退出码非 0；不含连接串。
    # PS 方法调用异常会包一层 MethodInvocationException：优先取 InnerException 的原始消息。
    $message = $_.Exception.Message
    if ($_.Exception.InnerException) {
        $message = $_.Exception.InnerException.Message
    }
    [Console]::Error.WriteLine($message)
    exit 1
}
