@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==================================================
echo   KHOI DONG HE THONG DIGITAL TWIN AO NUOI - 15.2
echo ==================================================

REM 1. Kiem tra va khoi dong Mosquitto MQTT Broker
tasklist /FI "IMAGENAME eq mosquitto.exe" 2>nul | find /I "mosquitto.exe" >nul
if errorlevel 1 goto start_mqtt
echo [1/3] MQTT Broker Mosquitto dang chay san.
goto start_server

:start_mqtt
if exist "C:\Program Files\mosquitto\mosquitto.exe" (
    echo [1/3] Dang khoi dong MQTT Broker Mosquitto...
    start "MQTT Broker" "C:\Program Files\mosquitto\mosquitto.exe" -c mosquitto\mosquitto.conf -v
    timeout /t 2 /nobreak >nul
) else (
    echo [CANH BAO] Khong tim thay C:\Program Files\mosquitto\mosquitto.exe
)

:start_server
REM 2. Khoi dong Server Python (.venv)
if not exist ".venv\Scripts\python.exe" (
    echo [LOI] Khong tim thay .venv\Scripts\python.exe. Hay cai dat .venv truoc!
    pause
    exit /b 1
)
echo [2/3] Dang khoi dong Server Python...
start "Pond Server" cmd /k ".venv\Scripts\python.exe -m server.main"
timeout /t 3 /nobreak >nul

REM 3. Mo giao dien Web
echo [3/3] Dang mo giao dien Web tai http://localhost:8000 ...
start "" "http://localhost:8000"

echo.
set /p RUN_SIM="Ban co muon mo them simulator? [y/N]: "
if /I "%RUN_SIM%"=="y" (
    start "ESP32 Simulator" cmd /k ".venv\Scripts\python.exe simulator/simulator.py"
)

echo.
echo Hoan tat! Ban co the dong cua so nay.
pause
