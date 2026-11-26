#Requires -Version 5.1
<#
.SYNOPSIS
    GaoClaw 一键演示：不联网、不需要任何 API key。

.DESCRIPTION
    依次执行：
      STEP 1  全量测试（181 个）
      STEP 2  准备离线环境（临时目录 + 演示用 models.yaml）
      STEP 3  一次真实 agent loop，主模型 401 -> 备用模型接管
      STEP 4  trace 树
      STEP 5  成本报表
      STEP 6  用 CLI 入口复现同一批产物

    演示用的 provider 是本地脚本化的假实现，只替换最底层的网络调用；
    路由、退避、成本核算、用量账本、trace 全部走仓库里的真实代码。

.EXAMPLE
    powershell -File scripts\demo.ps1

.EXAMPLE
    powershell -File scripts\demo.ps1 -SkipTests
#>
[CmdletBinding()]
param(
    [switch]$SkipTests
)

$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python)) {
    Write-Host "[warn] 没找到 .venv\Scripts\python.exe，回退到 PATH 上的 python" -ForegroundColor Yellow
    $Python = 'python'
}

function Show-Banner {
    param([string]$Title)
    Write-Host ''
    Write-Host ('=' * 72) -ForegroundColor Cyan
    Write-Host $Title -ForegroundColor Cyan
    Write-Host ('=' * 72) -ForegroundColor Cyan
}

$failures = @()
Push-Location -LiteralPath $Root
try {
    if (-not $SkipTests) {
        Show-Banner 'STEP 1  全量测试 (pytest tests -q)'
        & $Python -m pytest tests -q
        if ($LASTEXITCODE -ne 0) {
            $failures += "pytest 退出码 $LASTEXITCODE"
        }
    }
    else {
        Show-Banner 'STEP 1  全量测试 (已跳过)'
    }

    & $Python (Join-Path $Root 'scripts\demo.py')
    if ($LASTEXITCODE -ne 0) {
        $failures += "demo.py 退出码 $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

Write-Host ''
if ($failures.Count -eq 0) {
    Write-Host '演示完成：全部步骤通过。' -ForegroundColor Green
    exit 0
}

Write-Host ('演示失败：' + ($failures -join '; ')) -ForegroundColor Red
exit 1
