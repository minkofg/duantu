$ErrorActionPreference='Stop'
$env:PYTHONIOENCODING='utf-8'
$payload = & 'D:\ai\deepseek\毕业设计\.venv\Scripts\python.exe' (Join-Path $PSScriptRoot 'export_results.py')
if($LASTEXITCODE -ne 0) { throw '后处理数据核对失败，不生成图表。' }
$result = $payload | ConvertFrom-Json
foreach($file in $result.files.PSObject.Properties) {
    $file.Value | Set-Content -LiteralPath (Join-Path $PSScriptRoot $file.Name) -Encoding UTF8
}
& (Join-Path $PSScriptRoot 'plot_results.ps1') -OutputDir $PSScriptRoot
& 'C:\Users\JG\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' (Join-Path $PSScriptRoot 'verify_assets.py') | Set-Content -LiteralPath (Join-Path $PSScriptRoot '图像与表格核验.json') -Encoding UTF8
if($LASTEXITCODE -ne 0) { throw '图像/表格核验失败。' }
