@echo off
rem Spusti Norman Mail primo ze zdrojovych kodu (bez sestaveni .exe) - pro vyzkouseni zmen.
rem Bezi vzdy jen jedna instance pro jedna data: pokud uz bezi NormanMail.exe, nabidne jeho zavreni,
rem jinak by se jen prepnulo do okna stare verze.
setlocal
cd /d "%~dp0"

if not exist .venv\Scripts\python.exe (
  echo Vytvarim virtualni prostredi...
  python -m venv .venv || goto :error
)
rem zavislosti doinstalovat pri prvnim spusteni a vzdy, kdyz se zmeni requirements.txt
fc /b requirements.txt .venv\requirements.installed >nul 2>&1
if errorlevel 1 (
  echo Instaluji zavislosti...
  .venv\Scripts\python -m pip install -q --require-hashes -r requirements.txt || goto :error
  copy /y requirements.txt .venv\requirements.installed >nul
)

.venv\Scripts\python wasmtime_native.py || goto :error
tasklist /fi "imagename eq NormanMail.exe" 2>nul | find /i "NormanMail.exe" >nul
if not errorlevel 1 (
  echo Bezi nainstalovana aplikace NormanMail.exe. Verze ze zdrojaku se spusti az po jejim zavreni.
  choice /m "Zavrit NormanMail.exe a spustit verzi ze zdrojaku"
  if errorlevel 2 goto :eof
  taskkill /im NormanMail.exe >nul 2>&1
  rem pockat, az skonci (nejdele asi 15 s), pak pripadne ukoncit natvrdo
  for /l %%i in (1,1,15) do (
    tasklist /fi "imagename eq NormanMail.exe" 2>nul | find /i "NormanMail.exe" >nul || goto :run
    timeout /t 1 /nobreak >nul
  )
  taskkill /f /im NormanMail.exe >nul 2>&1
)

:run
rem Okno konzole zustane minimalizovane; kdyby aplikace spadla, zustane otevrene s chybou.
start "Norman Mail (ze zdrojaku)" /min cmd /c ".venv\Scripts\python.exe main.py || pause"
goto :eof

:error
echo Instalace selhala. Je nainstalovany Python 3.10+?
pause
exit /b 1
