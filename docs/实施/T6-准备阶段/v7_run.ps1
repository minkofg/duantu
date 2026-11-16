$ErrorActionPreference = 'Stop'
$env:DEEPSEEK_API_KEY = ''
$env:DEEPSEEK_CONFIG_PATH = 'D:\ai\deepseek\毕业设计\__codex_test_config_missing__.yaml'

$codeRoot = 'D:\ai\deepseek\毕业设计'
$docsRoot = 'D:\ai\gpt-code\毕业设计\docs\实施\T6-准备阶段'
$pythonExe = Join-Path $codeRoot '.venv\Scripts\python.exe'
$stageRoot = Join-Path $codeRoot 'experiments\artifacts\codex_v7_staging'
$browserStage = Join-Path $codeRoot 'experiments\artifacts\codex_v7_browser_staging'
$browserDestination = Join-Path $docsRoot '证据\Codex-Luna-v7-browser'
$logPath = Join-Path $docsRoot 'Codex-Luna-v7-test-output-run03.txt'
$env:CODEX_V7_OUTPUT_ROOT = $stageRoot
$env:CODEX_V7_BROWSER_OUTPUT_DIR = $browserStage

if (Test-Path -LiteralPath $env:DEEPSEEK_CONFIG_PATH) {
    throw 'Test config path unexpectedly exists; stop before running.'
}

Push-Location $codeRoot
try {
    & $pythonExe (Join-Path $docsRoot 'v7_apply_code.py')
    if ($LASTEXITCODE -ne 0) {
        throw "Applying the prepared v7 code patch failed with exit code $LASTEXITCODE."
    }

    & $pythonExe (Join-Path $docsRoot 'v7_build_package.py') 2>&1 | Tee-Object -FilePath $logPath
    $packageExitCode = $LASTEXITCODE
    if ($packageExitCode -ne 0) {
        Get-Content -LiteralPath $logPath | Select-Object -Last 100
        throw "Building the v7 candidate package failed with exit code $packageExitCode."
    }

    $packageFiles = @(
        'REAL-DS-CS-2026-10-31.7-review-有向交通矩阵.json',
        'REAL-DS-CS-2026-10-31.7-review-有向交通.csv',
        'REAL-DS-CS-2026-10-31.7-review-编译快照.json',
        'REAL-DS-CS-2026-10-31.7-review-catalog导入预览.json',
        'REAL-DS-CS-2026-10-31.7-review-统一核算输入.json',
        'REAL-DS-CS-2026-10-31.7-review-资料来源表.csv',
        'REAL-DS-CS-2026-10-31.7-review-字段缺项与规划统计.json',
        'REAL-DS-CS-2026-10-31.7-review-日期可用性.json',
        'REAL-DS-CS-2026-10-31.7-review-路网dry-run.md'
    )
    foreach ($name in $packageFiles) {
        $source = Join-Path $stageRoot $name
        $destination = Join-Path $docsRoot $name
        if (-not (Test-Path -LiteralPath $source)) { throw "Missing staged package file: $source" }
        if (Test-Path -LiteralPath $destination) { throw "Refusing to overwrite existing v7 artifact: $destination" }
        Copy-Item -LiteralPath $source -Destination $destination
    }

    $testArgs = @(
        'manage.py', 'test', '--noinput', '--verbosity', '1',
        'experiments.tests_realdata_v4',
        'experiments.tests_realdata',
        'experiments.tests_realdata_round44',
        'catalog.tests_data',
        'tests.test_sample',
        'experiments.tests_realdata_v5',
        'planning.test_realdata_business_v5',
        'planning.test_request_terminal',
        'planning.tests.A02RestTests',
        'planning.tests.A07ReservationTests',
        'planning.tests.ConditionVersionTests',
        'planning.tests.A09RevisionAndIdempotencyTests',
        'experiments.tests_realdata_v6',
        'planning.test_realdata_business_v6',
        'experiments.tests_realdata_v7',
        'planning.test_realdata_business_v7'
    )
    & $pythonExe @testArgs 2>&1 | Tee-Object -FilePath $logPath -Append
    $testExitCode = $LASTEXITCODE
    Get-Content -LiteralPath $logPath | Select-Object -Last 120

    if (Test-Path -LiteralPath $browserStage) {
        New-Item -ItemType Directory -Path $browserDestination -Force | Out-Null
        foreach ($file in (Get-ChildItem -LiteralPath $browserStage -File)) {
            $destination = Join-Path $browserDestination $file.Name
            if (Test-Path -LiteralPath $destination) { throw "Refusing to overwrite browser evidence: $destination" }
            Copy-Item -LiteralPath $file.FullName -Destination $destination
        }
    }

    if ($testExitCode -ne 0) {
        throw "Targeted Django tests failed with exit code $testExitCode."
    }
}
finally {
    Pop-Location
}
