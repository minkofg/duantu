$ErrorActionPreference='Stop'
$root='D:\ai\deepseek\毕业设计'
$scriptPath=Join-Path $root 'start-local.ps1'
$results=[ordered]@{}
$parseErrors=$null;$tokens=$null
$null=[System.Management.Automation.Language.Parser]::ParseFile($scriptPath,[ref]$tokens,[ref]$parseErrors)
if($parseErrors.Count) { throw 'PowerShell syntax errors' }
$results.syntax='passed'
$before=@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq 8000 | Select-Object -ExpandProperty OwningProcess)
$reuse=& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $scriptPath -NoBrowser
if($LASTEXITCODE -ne 0 -or ($reuse -join '') -notmatch '已复用') { throw 'reuse failed' }
$results.reuse=$reuse
$unknownPort=18765
$listener=New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback,$unknownPort)
try {
 $listener.Start()
 $blocked=& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $scriptPath -Port $unknownPort -NoBrowser
 if($LASTEXITCODE -ne 1 -or ($blocked -join '') -notmatch '占用') { throw 'unknown occupied port was not refused' }
 $results.unknown_occupant_refused=$blocked
} finally { $listener.Stop() }
$temp=Join-Path ([System.IO.Path]::GetTempPath()) ('本机 启动 检查-'+[guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temp | Out-Null
Copy-Item -LiteralPath $scriptPath -Destination (Join-Path $temp 'start-local.ps1')
try {
 $missing=& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $temp 'start-local.ps1') -NoBrowser
 if($LASTEXITCODE -ne 1 -or ($missing -join '') -notmatch '找不到现有运行环境') { throw 'missing environment check failed' }
 New-Item -ItemType Directory -Path (Join-Path $temp '.venv\Scripts') | Out-Null
 New-Item -ItemType File -Path (Join-Path $temp '.venv\Scripts\python.exe') | Out-Null
 $missingDb=& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $temp 'start-local.ps1') -NoBrowser
 if($LASTEXITCODE -ne 1 -or ($missingDb -join '') -notmatch '找不到原有数据库') { throw 'missing database check failed' }
 if(Test-Path (Join-Path $temp 'db.sqlite3')) { throw 'must not create empty database' }
 $results.missing_environment_refused=$missing
 $results.missing_database_refused=$missingDb
} finally {
 $resolved=[System.IO.Path]::GetFullPath($temp)
 if(-not $resolved.StartsWith([System.IO.Path]::GetTempPath(),[System.StringComparison]::OrdinalIgnoreCase)) { throw 'invalid test cleanup path' }
 Remove-Item -LiteralPath $resolved -Recurse -Force
}
$testPort=18764
if(@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq $testPort).Count) { throw 'isolated test port already occupied' }
$env:DEEPSEEK_API_KEY='';$env:DEEPSEEK_CONFIG_PATH=Join-Path $root 'experiments\nonexistent-v14-test-config.json'
$startedOwners=@()
try {
 $launcherOut=Join-Path $root '.local-run\v14-launcher.stdout.log'
 $launcherErr=Join-Path $root '.local-run\v14-launcher.stderr.log'
 $launcherArgs='-NoProfile -ExecutionPolicy Bypass -File "'+$scriptPath+'" -Port '+$testPort+' -NoBrowser'
 $launcher=Start-Process powershell.exe -ArgumentList $launcherArgs -WindowStyle Hidden -PassThru -RedirectStandardOutput $launcherOut -RedirectStandardError $launcherErr
 if(-not $launcher.WaitForExit(30000)) { throw 'isolated launcher did not exit' }
 $startup=Get-Content -LiteralPath $launcherOut -Encoding Default

 if(($startup -join "") -notmatch "系统可用") { throw ($startup -join "`n") }
 $startedOwners=@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq $testPort | Select-Object -ExpandProperty OwningProcess -Unique)
 if($startedOwners.Count -ne 1) { throw 'isolated startup listener count unexpected' }
 $results.isolated_start=$startup -join "`n"
 $results.isolated_listener_pid=$startedOwners[0]
} finally {
 foreach($ownerId in $startedOwners) {
  $owner=Get-CimInstance Win32_Process -Filter "ProcessId=$ownerId"
  $marker='"'+(Join-Path $root 'manage.py')+'" runserver 127.0.0.1:'+$testPort+' --noreload'
  if(-not $owner -or -not $owner.CommandLine.Contains($marker)) { throw 'refuse to stop unconfirmed test process' }
  $parent=Get-CimInstance Win32_Process -Filter "ProcessId=$($owner.ParentProcessId)"
  Stop-Process -Id $ownerId
  if($parent -and $parent.CommandLine.Contains($marker)) {
   $stillRunning=Get-Process -Id $parent.ProcessId -ErrorAction SilentlyContinue
   if($stillRunning) { Stop-Process -Id $parent.ProcessId -ErrorAction SilentlyContinue }
  }
 }
}
$after=@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq 8000 | Select-Object -ExpandProperty OwningProcess)
if(($before -join ',') -ne ($after -join ',')) { throw 'original 8000 listener changed' }
$results.original_8000_pids_before=$before;$results.original_8000_pids_after=$after
$results.pages=[ordered]@{}
foreach($path in @('/','/guide/')) {
 $request=[System.Net.HttpWebRequest]::Create('http://127.0.0.1:8000'+$path)
 $request.Proxy=$null;$request.Timeout=5000
 $response=$request.GetResponse()
 try { $results.pages[$path]=[int]$response.StatusCode; if([int]$response.StatusCode -ne 200) { throw 'page unavailable' } } finally { $response.Close() }
}
$results.no_browser_during_checks=$true
$results | ConvertTo-Json -Depth 5



