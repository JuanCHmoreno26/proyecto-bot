
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $MyInvocation.MyCommand.Path

$python = Join-Path $root '.venv\Scripts\python.exe'
$bot = Join-Path $root 'bot.py'

$pidFile = Join-Path $root 'bot.pid'
$outLog = Join-Path $root 'bot.log'
$errLog = Join-Path $root 'bot_error.log'

if (-not (Test-Path $python)) {
    throw "No se encontro Python: $python"
}

# Buscar si el bot ya esta ejecutandose.
$existing = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
    Where-Object {
        $_.CommandLine -and
        $_.CommandLine.Contains($bot)
    } |
    Select-Object -First 1

if ($existing) {

    Set-Content -Path $pidFile -Value $existing.ProcessId

    Write-Host "El bot ya esta funcionando."
    Write-Host "PID: $($existing.ProcessId)"

}
else {

    $process = Start-Process `
        -FilePath $python `
        -ArgumentList ('"' + $bot + '"') `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -PassThru `
        -RedirectStandardOutput $outLog `
        -RedirectStandardError $errLog

    Set-Content -Path $pidFile -Value $process.Id

    Write-Host "Bot iniciado correctamente."
    Write-Host "PID: $($process.Id)"
}
