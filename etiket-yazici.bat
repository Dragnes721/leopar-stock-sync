@echo off
REM Etiket sayfasi: Yazdir = varsayilan yaziciya gider (pencere cikmaz).
REM Once Windows'ta Argox / etiket yazicisini VARSAYILAN yap, kagit 40x28 mm.
REM Port, docker-compose.yml / baslat-kasa.bat ile ayni: 8000

set URL=http://127.0.0.1:8000/etiket
set CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe
set CHROME86=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe
set EDGE64=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe
set EDGE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe

if exist "%CHROME%" (
  start "" "%CHROME%" --kiosk-printing --app=%URL%
  exit /b 0
)
if exist "%CHROME86%" (
  start "" "%CHROME86%" --kiosk-printing --app=%URL%
  exit /b 0
)
if exist "%EDGE64%" (
  start "" "%EDGE64%" --kiosk-printing --app=%URL%
  exit /b 0
)
if exist "%EDGE%" (
  start "" "%EDGE%" --kiosk-printing --app=%URL%
  exit /b 0
)

echo Chrome veya Edge bulunamadi.
pause
