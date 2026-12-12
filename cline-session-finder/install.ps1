$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir = Join-Path $env:LOCALAPPDATA "cline-session-finder"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null

Copy-Item -Force (Join-Path $ScriptDir "csf.py") (Join-Path $InstallDir "csf.py")

$ShimContent = @"
@echo off
python "%~dp0csf.py" %*
"@
Set-Content -Path (Join-Path $InstallDir "csf.cmd") -Value $ShimContent -Encoding ASCII

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $UserPath) { $UserPath = "" }
if ($UserPath.Split(";") -notcontains $InstallDir) {
    $NewPath = if ($UserPath) { "$UserPath;$InstallDir" } else { $InstallDir }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    Write-Host "[OK] 已安装 csf 到 $InstallDir 并添加到用户 PATH（请重新打开终端窗口生效）" -ForegroundColor Green
} else {
    Write-Host "[OK] 已更新 csf 到 $InstallDir，可直接运行: csf --help" -ForegroundColor Green
}
