$ErrorActionPreference = 'Stop'
$implementationRoot = 'D:\ai\deepseek\毕业设计'
$canonicalRoot = 'D:\ai\gpt-code\毕业设计'
$runtimePath = Join-Path $canonicalRoot 'docs\实施\证据\T5-本机运行状态.json'
$runtimeState = Get-Content -LiteralPath $runtimePath -Raw | ConvertFrom-Json
$listeners = @(Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)
if ($listeners.Count -ne 1 -or $listeners[0].OwningProcess -ne $runtimeState.PID) { throw 'Listener identity differs from recorded project service; stop.' }
$oldProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$($runtimeState.PID)"
if (-not $oldProcess -or $oldProcess.ParentProcessId -ne $runtimeState.LaunchPID) { throw 'Parent identity mismatch; stop.' }
$recordedUTC = ([datetime]$runtimeState.TimeUTC).ToUniversalTime()
if ([math]::Abs((([datetime]$oldProcess.CreationDate).ToUniversalTime() - $recordedUTC).TotalSeconds) -gt 1) { throw 'Creation identity mismatch; stop.' }
if ($oldProcess.CommandLine -notmatch 'manage\.py.*runserver.*127\.0\.0\.1:8000.*--noreload') { throw 'Command identity mismatch; stop.' }

# Read the local DB without creating or changing any business rows.
$pythonExe = Join-Path $implementationRoot '.venv\Scripts\python.exe'
$busyCheck = @'
import sqlite3
from pathlib import Path
p=Path(r'D:\ai\deepseek\毕业设计\db.sqlite3')
c=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
active=sum(c.execute('select count(*) from '+t+" where status='processing'").fetchone()[0] for t in ('planning_aibatch','planning_generationrequest'))
c.close()
print(active)
'@
$busyCount = (& $pythonExe -B -X utf8 -c $busyCheck | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $busyCount -ne '0') { throw 'Active request or unreadable request state; stop.' }

$stamp = [datetime]::UtcNow.ToString('yyyyMMdd-HHmmss')
$stdoutPath = Join-Path $implementationRoot "docs\实施\证据\T5-frontend-server-$stamp.out.log"
$stderrPath = Join-Path $implementationRoot "docs\实施\证据\T5-frontend-server-$stamp.err.log"
Stop-Process -Id $runtimeState.PID
$launch = Start-Process -FilePath $pythonExe -ArgumentList @('-B','-X','utf8','manage.py','runserver','127.0.0.1:8000','--noreload') -WorkingDirectory $implementationRoot -WindowStyle Hidden -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath -PassThru
$newListener = $null
for ($attempt = 0; $attempt -lt 40; $attempt++) {
  Start-Sleep -Milliseconds 250
  $newListener = Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($newListener) { break }
}
if (-not $newListener) { throw 'New local service has not started; inspect redacted errors before retry.' }
$newProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$($newListener.OwningProcess)"
if ($newProcess.ProcessId -ne $launch.Id -and $newProcess.ParentProcessId -ne $launch.Id) { throw 'New listener not owned by launcher; stop.' }
$homeResponse = Invoke-WebRequest 'http://127.0.0.1:8000/' -UseBasicParsing -TimeoutSec 15
$guideResponse = Invoke-WebRequest 'http://127.0.0.1:8000/guide/' -UseBasicParsing -TimeoutSec 15
if ($homeResponse.StatusCode -ne 200 -or $guideResponse.StatusCode -ne 200) { throw 'Homepage or guide failed readiness check.' }
$runtimeState.PID = $newProcess.ProcessId
$runtimeState.LaunchPID = $newProcess.ParentProcessId
$runtimeState.TimeUTC = ([datetime]$newProcess.CreationDate).ToUniversalTime().ToString('o')
$runtimeState.StdoutLog = $stdoutPath
$runtimeState.StderrLog = $stderrPath
$runtimeState.HomeStatus = $homeResponse.StatusCode
$runtimeState.VerifiedUTC = [datetime]::UtcNow.ToString('o')
$runtimeState.Stage = 'T5本地功能及前端试用补修通过；真实资料与交通保存许可待办；未进入T6'
$runtimeState | Add-Member -NotePropertyName GuideStatus -NotePropertyValue $guideResponse.StatusCode -Force
$runtimeState | Add-Member -NotePropertyName FrontendVerified -NotePropertyValue $true -Force
$runtimeJson = $runtimeState | ConvertTo-Json -Depth 6
foreach ($projectRoot in @($canonicalRoot,$implementationRoot)) {
  [System.IO.File]::WriteAllText((Join-Path $projectRoot 'docs\实施\证据\T5-本机运行状态.json'),$runtimeJson,[System.Text.UTF8Encoding]::new($false))
}
[pscustomobject]@{PID=$runtimeState.PID;TimeUTC=$runtimeState.TimeUTC;HomeStatus=$homeResponse.StatusCode;GuideStatus=$guideResponse.StatusCode;URL=$runtimeState.URL} | ConvertTo-Json
