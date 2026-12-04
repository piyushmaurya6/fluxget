@echo off
setlocal
set "HOST_SCRIPT=%~dp0fluxget_native_host.py"

if defined FLUXGET_PYTHON (
    "%FLUXGET_PYTHON%" "%HOST_SCRIPT%" %*
    exit /b %ERRORLEVEL%
)

where python >nul 2>nul
if %ERRORLEVEL%==0 (
    python "%HOST_SCRIPT%" %*
    exit /b %ERRORLEVEL%
)

where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 "%HOST_SCRIPT%" %*
    exit /b %ERRORLEVEL%
)

for %%V in (314 313 312 311 310) do (
    if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" (
        "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" "%HOST_SCRIPT%" %*
        exit /b %ERRORLEVEL%
    )
)

python "%HOST_SCRIPT%" %*
