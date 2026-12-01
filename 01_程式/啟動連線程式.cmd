@echo off
chcp 65001 >nul
setlocal
set "PYTHON=pyw"
where %PYTHON% >nul 2>nul
if errorlevel 1 set "PYTHON=pythonw"
start "VIDAS KUBE 連線程式" %PYTHON% "%~dp0vidas_kube_receiver.pyw"

