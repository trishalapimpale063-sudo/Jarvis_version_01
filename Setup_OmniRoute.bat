@echo off
cd /d "%~dp0"
echo.
echo  JARVIS - connect to OmniRoute
echo  Make sure OmniRoute is running (the window where you typed: omniroute)
echo.
where python >nul 2>nul
if %errorlevel%==0 (
  python -m core.omniroute --set-key
) else (
  py -3 -m core.omniroute --set-key
)
echo.
pause
