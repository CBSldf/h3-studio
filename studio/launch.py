#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动器：自动切到 ComfyUI 那套 venv 的 python（那里才有 imageio-ffmpeg），
起服务并打开浏览器。直接 `python server.py` 也能跑，只是可能找不到 ffmpeg。
"""
import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = HERE.parent / "config.json"


def pick_python() -> str:
    cfg = {}
    try:
        cfg = json.loads(CFG.read_text(encoding="utf-8"))
    except Exception:
        pass
    cand = cfg.get("python")
    if cand and Path(cand).is_file():
        return cand
    # 退路：comfy_root 旁边找 venv
    root = cfg.get("comfy_root")
    if root:
        for rel in (".venv/Scripts/python.exe", ".venv/bin/python", "../standalone-env/python.exe"):
            p = (Path(root) / rel).resolve()
            if p.is_file():
                return str(p)
    return sys.executable


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--open"]
    port = 8300
    for i, a in enumerate(args):
        if a in ("--port", "-p") and i + 1 < len(args):
            port = int(args[i + 1])
    py = pick_python()
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    print(f"[launch] python = {py}")
    proc = subprocess.Popen([py, "-u", str(HERE / "server.py"), *args], cwd=str(HERE), env=env)

    def open_later():
        time.sleep(2.5)
        try:
            webbrowser.open(f"http://127.0.0.1:{port}")
        except Exception:
            pass

    import threading

    threading.Thread(target=open_later, daemon=True).start()
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 0


if __name__ == "__main__":
    sys.exit(main())
