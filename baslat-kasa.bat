@echo off
cd /d "%~dp0"
if not exist docker-compose.yml (
  echo docker-compose.yml bulunamadi: %CD%
  pause
  exit /b 1
)

echo Docker bekleniyor...
:wait
docker info >nul 2>&1
if errorlevel 1 (
  timeout /t 5 /nobreak >nul
  goto wait
)

docker compose up -d
exit /b 0
