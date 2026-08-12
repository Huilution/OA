@echo off
chcp 65001 >nul
title GRC-OA 企业智能办公平台
cd /d "F:\Tassem_v5.2.2"
echo ========================================
echo    GRC-OA 企业智能办公平台 启动中...
echo ========================================
echo.
echo [1/2] 正在启动服务器...
start "GRC-OA Server" python app.py
echo [2/2] 等待服务器启动...
timeout /t 3 /nobreak >nul
echo.
echo 正在打开浏览器访问 http://127.0.0.1:5000 ...
start "" http://127.0.0.1:5000
echo.
echo ========================================
echo    启动完成！
echo    服务器运行中，请勿关闭此窗口
echo    访问地址：http://127.0.0.1:5000
echo ========================================
echo.
pause
