param(
    [ValidateRange(1024,65535)][int]$Port = 8000,
    [switch]$NoBrowser,
    [switch]$Restart
)
$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$database = Join-Path $projectRoot 'db.sqlite3'
$url = "http://127.0.0.1:$Port/"
$mutex = $null
$locked = $false
function Get-LocalListener {
    @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object { $_.LocalPort -eq $Port })
}
function Test-ProjectListener($listeners) {
    foreach($listener in $listeners) {
        if($listener.LocalAddress -ne '127.0.0.1') { return $false }
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        $command = [string]$owner.CommandLine
        $pythonPattern = '(?:^|\s|")' + [regex]::Escape($python) + '(?:"|\s)'
        $addressPattern = '\brunserver\s+127\.0\.0\.1:' + $Port + '(?=\s|$|")'
        if(-not ($command -match $pythonPattern -and $command -match $addressPattern -and $command -match '\bmanage\.py\b')) {
            return $false
        }
    }
    return @($listeners).Count -gt 0
}
function Get-ProjectServers {
    $pythonPattern = '(?:^|\s|\")' + [regex]::Escape($python) + '(?:\"|\s)'
    $addressPattern = '\brunserver\s+127\.0\.0\.1:' + $Port + '(?=\s|$|\")'
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'python.exe' -and $_.CommandLine -match $pythonPattern -and
        $_.CommandLine -match $addressPattern -and $_.CommandLine -match '\bmanage\.py\b'
    })
}
function Test-HomePage {
    $response = $null
    try {
        $request = [System.Net.HttpWebRequest]::Create($url)
        $request.Proxy = $null
        $request.Timeout = 2000
        $response = $request.GetResponse()
        return [int]$response.StatusCode -eq 200
    } catch { return $false } finally { if($response) { $response.Close() } }
}
function Open-HomePage {
    Write-Host "系统可用：$url"
    Write-Host "使用指南：${url}guide/"
    if(-not $NoBrowser) { Start-Process $url | Out-Null }
}
function Get-LatestSourceTime {
    $paths = @('manage.py', 'start-local.ps1', 'config', 'accounts', 'catalog', 'planning', 'execution', 'sharing', 'maps', 'management', 'tripcalc', 'routesearch', 'aiadapter', 'templates', 'static')
    $latest = [DateTime]::MinValue
    foreach($relative in $paths) {
        $path = Join-Path $projectRoot $relative
        if(-not (Test-Path -LiteralPath $path)) { continue }
        foreach($file in Get-ChildItem -LiteralPath $path -Recurse -File) {
            if($file.Extension -in @('.py','.html','.css','.js','.ps1') -and $file.LastWriteTimeUtc -gt $latest) { $latest = $file.LastWriteTimeUtc }
        }
    }
    return $latest
}
function Restart-ProjectListeners($listeners) {
    # Every owner has passed the project identity check before any are stopped.
    $servers = @(Get-ProjectServers)
    $processIds = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique) + @($servers | Select-Object -ExpandProperty ProcessId)
    foreach($processId in @($processIds | Select-Object -Unique)) {
        try { Stop-Process -Id $processId -ErrorAction Stop } catch {
            if(Get-Process -Id $processId -ErrorAction SilentlyContinue) { throw }
        }
    }
    $stopDeadline = (Get-Date).AddSeconds(10)
    do {
        if(@(Get-LocalListener).Count -eq 0 -and @(Get-ProjectServers).Count -eq 0) { return }
        Start-Sleep -Milliseconds 150
    } while((Get-Date) -lt $stopDeadline)
    throw '旧服务尚未退出，未启动新实例。请查看原服务终端。'
}
try {
    if(-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw "找不到现有运行环境：$python。请恢复项目原有.venv；本入口不会自动安装。"
    }
    if(-not (Test-Path -LiteralPath $database -PathType Leaf)) {
        throw "找不到原有数据库：$database。请恢复原数据库；本入口不会创建空库。"
    }
    $mutex = New-Object System.Threading.Mutex($false, "Local\ShortTripPlanner-Start-$Port")
    try { $locked = $mutex.WaitOne(5000) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if(-not $locked) { throw '另一个启动窗口正在处理，请稍后再试。' }
    $listeners = @(Get-LocalListener)
    if($listeners.Count -gt 0) {
        if(-not (Test-ProjectListener $listeners)) {
            throw "端口${Port}已被其他或无法确认的程序占用。未启动新进程，也不会结束该程序。"
        }
        $latestSource = Get-LatestSourceTime
        $stale = $false
        foreach($listener in $listeners) {
            $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
            if($owner.CreationDate.ToUniversalTime() -lt $latestSource) { $stale = $true }
        }
        $servers = @(Get-ProjectServers)
        $parents = @($servers | Select-Object -ExpandProperty ParentProcessId)
        $instances = @($servers | Where-Object { $_.ProcessId -notin $parents }).Count
        if($Restart -or $stale -or $instances -gt 1) {
            Write-Host '检测到源码更新、重复服务或明确重启请求，正在重载本项目。'
            Restart-ProjectListeners $listeners
        } else {
            if(-not (Test-HomePage)) { throw "本项目已监听端口${Port}，但首页尚不可用。请检查现有服务日志；未启动重复进程。" }
            Write-Host '已复用正在运行的最新项目服务。'
            Open-HomePage
            exit 0
        }
    }
    $logDir = Join-Path $projectRoot '.local-run'
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $stdout = Join-Path $logDir "start-$Port-$stamp.stdout.log"
    $stderr = Join-Path $logDir "start-$Port-$stamp.stderr.log"
    $manage = Join-Path $projectRoot 'manage.py'
    if(-not (Test-Path -LiteralPath $manage -PathType Leaf)) { throw "项目入口不存在：$manage" }
    # -noreload避免后台生成自动重载子服务；不运行迁移、导入或任何实验命令。
    $arguments = '-B -X utf8 "' + $manage + '" runserver 127.0.0.1:' + $Port + ' --noreload'
    $launchTime = [DateTime]::UtcNow
    $started = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    Write-Host "启动日志：$stdout"
    Write-Host "错误日志：$stderr"
    $deadline = (Get-Date).AddSeconds(25)
    do {
        $listeners = @(Get-LocalListener)
        if($listeners.Count -gt 0) {
            if(-not (Test-ProjectListener $listeners)) { throw "端口${Port}在启动期间被其他程序占用，未终止任何进程。请查看：$stderr" }
            foreach($listener in $listeners) {
                $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
                if($owner.CreationDate.ToUniversalTime() -lt $launchTime) { throw '端口仍由旧服务响应，未宣称新版本启动成功。' }
            }
            if(Test-HomePage) {
                Open-HomePage
                exit 0
            }
        }
        $started.Refresh()
        if($started.HasExited) { throw "系统启动进程已退出，请查看：$stderr" }
        Start-Sleep -Milliseconds 300
    } while((Get-Date) -lt $deadline)
    throw "等待首页超时，未继续启动其他进程。请查看：$stderr"
} catch {
    Write-Host "启动未完成：$($_.Exception.Message)" -ForegroundColor Red
    exit 1
} finally {
    if($locked) { $mutex.ReleaseMutex() }
    if($mutex) { $mutex.Dispose() }
}



