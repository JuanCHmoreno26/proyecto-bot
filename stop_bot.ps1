
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSCommandPath
$bot = Join-Path $root 'bot.py'
$pidFile = Join-Path $root 'bot.pid'

if (-not (Test-Path -LiteralPath $pidFile)) {
    Write-Output "No hay un PID guardado. El bot puede estar detenido."
    exit 0
}

$pidText = (Get-Content -LiteralPath $pidFile -Raw).Trim()
$targetPid = 0

if (-not [int]::TryParse($pidText, [ref]$targetPid)) {
    Write-Output "El PID no es válido."
    Remove-Item -LiteralPath $pidFile -Force
    exit 1
}

$process = Get-CimInstance Win32_Process `
    -Filter "ProcessId = $targetPid" `
    -ErrorAction SilentlyContinue

if ($process -and $process.CommandLine -and $process.CommandLine.Contains($bot)) {
    Stop-Process -Id $targetPid -Force
    Write-Output "Bot detenido correctamente."
}
else {
    Write-Output "El proceso ya no está activo."
}

Remove-Item -LiteralPath $pidFile -Force
