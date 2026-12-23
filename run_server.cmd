@echo off
rem Server Manager runs each server's start.bat through this (terminals.py): run_server.cmd "<full path>\start.bat"
rem It keeps the window when the start.bat ends with an error, so the message can still be read.
setlocal EnableDelayedExpansion
if defined SM_NAME title !SM_NAME!
endlocal
rem "call" expands the name itself this way, so nothing in the path is special to it (a percent sign, say)
call "%%SM_SCRIPT%%"
set "SM_CODE=%errorlevel%"
if "%SM_CODE%"=="0" exit /b 0
rem Ctrl+C: someone stopped it here
if "%SM_CODE%"=="-1073741510" exit /b 0
rem Server Manager reads the code in the title
setlocal EnableDelayedExpansion
title !SM_NAME! (error %SM_CODE%)
endlocal
echo.
echo [Server Manager] This stopped with an error (code %SM_CODE%). The messages above say why.
echo Press a key to close this window.
pause >nul
exit /b 0
