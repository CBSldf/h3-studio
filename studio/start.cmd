@echo off
chcp 65001 >nul 2>nul
setlocal
cd /d "%~dp0"

rem H3 Studio launcher. Finds any python here; launch.py then picks one that
rem really works (3.10+ with numpy/pillow) and installs deps when missing.
rem Usage: double click, or  start.cmd --port 8400   /   start.cmd --no-open

set "PY="
where python.exe >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
  where python3.exe >nul 2>nul
  if not errorlevel 1 set "PY=python3"
)
if not defined PY (
  where py.exe >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
  echo [错误] 没找到 Python。
  echo.
  echo        安装 3.10 或更高版本：https://www.python.org/downloads/
  echo        安装时务必勾选 "Add python.exe to PATH"，装完重新双击本文件。
  echo.
  pause
  exit /b 1
)

%PY% launch.py %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo [提示] 启动失败，退出码 %RC%。上面那段话就是原因，常见三种：
  echo    1^) 缺依赖    %PY% -m pip install numpy pillow imageio-ffmpeg
  echo    2^) 版本太老  装 3.10+，或在 config.json 里把 "python" 指向新版解释器
  echo    3^) 端口被占  start.cmd --port 8400
  echo.
  pause
)
endlocal
