# 一键启动萌翻 MoeFlow 客户端（P0 离线工作区）
#
#   .\run.ps1                      # 开窗（能开就开，否则降级纯 HTTP）
#   .\run.ps1 -ServeOnly           # 只起 HTTP 服务
#   .\run.ps1 -Port 61234          # 固定端口
#   .\run.ps1 -WindowSeconds 6     # 开窗 6 秒自动关闭（自检）
#   .\run.ps1 -Seed                # 先造演示数据（2 页 + 4 框）再开窗
#   .\run.ps1 -DataDir C:\MoeFlow  # 指定工作区目录
#   .\run.ps1 -Debug               # WebView 调试模式
#
# Round24：不传 -DataDir 时优先读源码根 data_location.txt（客户端设置里改过的数据目录），
# 没有指针才退回源码根 .demo；同时设置 MOEFLOW_PACKAGE_ROOT 供客户端定位指针文件。
param(
    [string]$DataDir = "",
    [switch]$ServeOnly,
    [switch]$Seed,
    [switch]$Debug,
    [int]$Port = 0,
    [int]$WindowSeconds = 0
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = Join-Path $root "src"
$env:PYTHONIOENCODING = "utf-8"
$env:MOEFLOW_PACKAGE_ROOT = $root

$candidates = @()
if ($env:MOEFLOW_PYTHON) { $candidates += $env:MOEFLOW_PYTHON }
$candidates += (Join-Path $root ".venv\Scripts\python.exe")
$python = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $python) {
    Write-Error "找不到 Python 解释器。请先执行：python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt（也可设置 MOEFLOW_PYTHON）"
    exit 2
}

if (-not $DataDir) {
    # Round24：客户端设置保存的数据目录（一行绝对路径）；空/不存在则退回 .demo。
    $locationFile = Join-Path $root "data_location.txt"
    if (Test-Path -LiteralPath $locationFile -PathType Leaf) {
        # 只取第一条非空行（与应用侧 read_pointer_file 的规则一致）
        $configuredDataDir = Get-Content -LiteralPath $locationFile -Encoding UTF8 | Where-Object { $_.Trim() } | Select-Object -First 1
        if ($configuredDataDir) { $configuredDataDir = $configuredDataDir.Trim() }
        if ($configuredDataDir) { $DataDir = $configuredDataDir }
    }
    if (-not $DataDir) { $DataDir = Join-Path $root ".demo" }
}

if ($Seed) {
    Write-Host "[seed] 生成演示数据 -> $DataDir"
    & $python (Join-Path $root "scripts\seed_demo.py") --data-dir $DataDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$runArgs = @("-m", "moeflow_client", "--data-dir", $DataDir)
if ($ServeOnly) { $runArgs += "--serve-only" }
if ($Debug) { $runArgs += "--debug" }
if ($Port -gt 0) { $runArgs += @("--port", "$Port") }
if ($WindowSeconds -gt 0) { $runArgs += @("--window-seconds", "$WindowSeconds") }

Write-Host "[run] $python $($runArgs -join ' ')"
& $python @runArgs
exit $LASTEXITCODE
