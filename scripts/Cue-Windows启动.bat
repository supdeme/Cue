@echo off
chcp 65001 >nul
title Cue · 私人 4K 观影系统
cd /d "%~dp0.."
echo ==========================================
echo   Cue 正在启动（首次运行将自动准备环境）...
echo ==========================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
if errorlevel 1 (
    echo.
    echo 启动遇到错误，请检查网络连接后重试。
    pause
)
