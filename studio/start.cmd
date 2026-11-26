@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY ( where py >nul 2>nul && set "PY=py -3" )
if not defined PY (
  echo 没找到 python，请手动执行：
  echo    请安装 Python 3.10+ 后执行：python launch.py
  pause
  exit /b 1
)
%PY% launch.py %*
pause
