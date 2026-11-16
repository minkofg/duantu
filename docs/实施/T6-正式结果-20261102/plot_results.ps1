param([string]$OutputDir = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms.DataVisualization
Add-Type -AssemblyName System.Drawing
$data = Get-Content -LiteralPath (Join-Path $OutputDir '机器汇总.json') -Raw -Encoding UTF8 | ConvertFrom-Json
function New-ResultChart([string]$title,[string]$footer,[int]$maximum,[int]$interval) {
    $chart = New-Object System.Windows.Forms.DataVisualization.Charting.Chart
    $chart.Width = 1800; $chart.Height = 1100
    $chart.BackColor = [System.Drawing.Color]::White
    $area = New-Object System.Windows.Forms.DataVisualization.Charting.ChartArea 'Main'
    $area.BackColor = [System.Drawing.Color]::White
    $area.AxisX.MajorGrid.Enabled = $false
    $area.AxisX.Interval = 1
    $area.AxisX.LabelStyle.Font = New-Object System.Drawing.Font('Microsoft YaHei',18)
    $area.AxisX.LabelStyle.Angle = 0
    $area.AxisX.IsLabelAutoFit = $false
    $area.AxisY.Minimum = 0; $area.AxisY.Maximum = $maximum; $area.AxisY.Interval = $interval
    $area.AxisY.Title = '数量（次）'; $area.AxisY.TitleFont = New-Object System.Drawing.Font('Microsoft YaHei',18)
    $area.AxisY.LabelStyle.Font = New-Object System.Drawing.Font('Microsoft YaHei',17)
    $area.AxisY.MajorGrid.LineColor = [System.Drawing.Color]::FromArgb(225,230,235)
    $area.AxisX.LineColor = [System.Drawing.Color]::Gray; $area.AxisY.LineColor = [System.Drawing.Color]::Gray
    $chart.ChartAreas.Add($area)
    $heading = New-Object System.Windows.Forms.DataVisualization.Charting.Title
    $heading.Text = $title; $heading.Font = New-Object System.Drawing.Font('Microsoft YaHei',25,[System.Drawing.FontStyle]::Bold)
    $chart.Titles.Add($heading)
    $note = New-Object System.Windows.Forms.DataVisualization.Charting.Title
    $note.Text=$footer; $note.Docking='Bottom'; $note.Font=New-Object System.Drawing.Font('Microsoft YaHei',17)
    $chart.Titles.Add($note)
    return ,$chart
}
function Add-Series($chart,[string]$name,[string[]]$labels,[int[]]$values,[string]$color) {
    $series=New-Object System.Windows.Forms.DataVisualization.Charting.Series $name
    $series.ChartType='Column'; $series.Color=[System.Drawing.ColorTranslator]::FromHtml($color)
    $series.Font=New-Object System.Drawing.Font('Microsoft YaHei',20,[System.Drawing.FontStyle]::Bold)
    $series.IsValueShownAsLabel=$true; $series['PointWidth']='0.55'
    for($i=0;$i -lt $labels.Count;$i++) { $null=$series.Points.AddXY($labels[$i],$values[$i]) }
    $chart.Series.Add($series)
}
$chart=New-ResultChart '分层核算结果：正常160次、人工故障40次' "A：纯GA随机初始化；B：模型候选初始化。总分母200次。`n故障层仅作诊断，不计为真实推荐质量；括号为每柱分母。" 70 10
$chart.ChartAreas[0].AxisY.Title='逻辑运行数（次）'
$labels=@("初始正常`nA（60）","初始正常`nB（60）","剩余正常`nA（20）","剩余正常`nB（20）","人工故障`nA（20）","人工故障`nB（20）")
$passed=@();$failed=@()
foreach($scope in @('initial_normal','remaining_normal','fault')) {
 foreach($arm in @('A','B')) {
  $rows=@($data.task_groups | Where-Object { $_.stratum -eq $scope -and $_.arm -eq $arm })
  $passed+= [int](($rows | Measure-Object -Property passed -Sum).Sum)
  $failed+= [int](($rows | Measure-Object -Property failed -Sum).Sum)
 }
}
Add-Series $chart '核算通过' $labels $passed '#256C89'
Add-Series $chart '未通过（保留）' $labels $failed '#C47746'
$legend=New-Object System.Windows.Forms.DataVisualization.Charting.Legend
$legend.Font=New-Object System.Drawing.Font('Microsoft YaHei',18);$legend.Docking='Top'
$chart.Legends.Add($legend)
$chart.SaveImage((Join-Path $OutputDir '图1-分层核算结果.png'),'Png');$chart.Dispose()
$chart=New-ResultChart '正常任务配对质量：80个可比配对' "A：纯GA随机初始化；B：模型候选初始化。8任务 × 10种子。`n仅双边通过；依次比较兴趣分最大、景点数最大、交通秒数最小。" 90 10
$chart.ChartAreas[0].AxisY.Title='配对数（对）'
Add-Series $chart '配对数' @('A组较优','质量相同','B组较优') @($data.normal_pair_quality.A_better,$data.normal_pair_quality.equal,$data.normal_pair_quality.B_better) '#256C89'
$chart.SaveImage((Join-Path $OutputDir '图2-正常配对质量.png'),'Png');$chart.Dispose()
$chart=New-ResultChart 'AI候选通过：首份与最多两次反馈后的累计结果' "两柱来自同一批10任务，非独立两样本；最终5任务包含首份通过的3任务。`nA：纯GA；B：模型候选初始化。本图评价AI原始候选，不以GA通过倒推。" 11 2
$chart.ChartAreas[0].AxisY.Title='通过任务数（个，分母10）'
Add-Series $chart '通过任务数' @('首份通过 / 10任务','反馈后累计通过 / 10任务') @($data.ai.first_passed,$data.ai.final_passed) '#256C89'
$chart.Series[0].Points[1].Color=[System.Drawing.ColorTranslator]::FromHtml('#58A595')
$chart.SaveImage((Join-Path $OutputDir '图3-AI候选通过.png'),'Png');$chart.Dispose()
Write-Output '3 PNG charts generated (1800 x 1100).'
