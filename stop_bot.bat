@echo off

cd /d "%~dp0"

title DETENER SOLANA PAPER BOT

echo =====================================
echo       DETENIENDO SOLANA PAPER BOT
echo =====================================

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_bot.ps1"

echo.
pause