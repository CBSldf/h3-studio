#!/usr/bin/env sh
# H3 Studio 启动入口（macOS / Linux）：挑一个有 python3 的解释器交给 launch.py。
# 用法：./start.sh   或   ./start.sh --port 8400
cd "$(dirname "$0")" || exit 1

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "[错误] 没找到 python3，请先安装 Python 3.10+：https://www.python.org/downloads/"
  exit 1
fi

exec "$PY" launch.py "$@"
