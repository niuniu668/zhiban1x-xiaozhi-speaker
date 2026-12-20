@echo off
setlocal
rem Build sair_agent for ARMv7 Cortex-A5 static musl using Zig 0.13.0.
rem Set ZIG env var to full zig.exe path, or ensure zig is on PATH.
if not defined ZIG (
    for /f "delims=" %%I in ('where zig 2^>nul') do (
        set "ZIG=%%I"
        goto :found
    )
    echo ERROR: zig not found. Install Zig 0.13.0 and add it to PATH, or set ZIG=C:\path\to\zig.exe
    exit /b 1
)
:found
if not exist "%ZIG%" (
    echo ERROR: ZIG executable not found: "%ZIG%"
    exit /b 1
)
set "SRC=%~dp0sair_agent.c"
if not defined OUT set "OUT=%~dp0sair_agent"
"%ZIG%" cc -target arm-linux-musleabi -mcpu=cortex_a5 -Os -static -o "%OUT%" "%SRC%"
if errorlevel 1 exit /b 1
echo Built %OUT%
