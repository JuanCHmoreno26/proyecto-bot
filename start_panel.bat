
@echo off
setlocal

cd /d "%~dp0"

title SOLANA PAPER BOT - CENTRO DE CONTROL

echo ==========================================
echo       SOLANA PAPER BOT
echo       CENTRO DE CONTROL
echo ==========================================

if not exist ".venv\Scripts\python.exe" (
    echo Creando entorno de Python...
    py -3 -m venv .venv

    if errorlevel 1 (
        echo Error creando el entorno.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    copy ".env.example" ".env"
)

call ".venv\Scripts\activate.bat"

echo Instalando o verificando dependencias...

python -m pip install -r requirements.txt

if errorlevel 1 (
    echo Error instalando dependencias.
    pause
    exit /b 1
)

echo.
echo Iniciando motor de simulacion...

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_bot_background.ps1"

if errorlevel 1 (
    echo Error iniciando el motor.
    pause
    exit /b 1
)

echo.
echo Abriendo dashboard...
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:8501'"
python -m streamlit run dashboard.py --server.address 127.0.0.1 --server.port 8501 --browser.gatherUsageStats false
pause
