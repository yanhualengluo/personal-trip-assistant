@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "UV_BIN=%CD%\.tools\uv.exe"
if exist "%UV_BIN%" goto run
where uv.exe >nul 2>&1
if not errorlevel 1 (
    set "UV_BIN=uv.exe"
    goto run
)
echo Downloading uv for this project...
set "UV_UNMANAGED_INSTALL=%CD%\.tools"
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $file=[IO.Path]::GetTempFileName(); try { Invoke-WebRequest -UseBasicParsing https://astral.sh/uv/0.12.23/install.ps1 -OutFile $file; if ((Get-FileHash -Algorithm SHA256 $file).Hash -ne '536e6ebe00d41efc96b0ab1121bf6f969b0e9cbd88d1e19cfd09e63722e96160') { throw 'uv installer checksum failed' }; & ([scriptblock]::Create([IO.File]::ReadAllText($file))) } finally { Remove-Item -LiteralPath $file -Force }"
if errorlevel 1 goto fail
:run
if "%~1"=="" (
    "%UV_BIN%" run --locked --no-dev --python 3.13 trip-assistant --start
) else (
    "%UV_BIN%" run --locked --no-dev --python 3.13 trip-assistant %*
)
if errorlevel 1 goto fail
popd
exit /b 0
:fail
echo Startup failed. Please see README.md.
popd
pause
exit /b 1
