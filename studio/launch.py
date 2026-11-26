#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""启动器：挑一个「真能跑起来」的 Python，起服务并打开浏览器。

为什么需要挑：Windows 上 `python` 经常指向系统里最老的那个解释器（或者 Microsoft
Store 的占位程序），双击 start.cmd 很容易撞上 `ModuleNotFoundError: numpy`，
窗口一闪就没了。这里按下面的顺序收集候选解释器，逐个探针（版本 + numpy/pillow），
用第一个合格的跑 server.py；都缺依赖就自动装一次。

候选顺序：
    config.json 的 python
      → ComfyUI 安装目录里的 venv（那里通常已有 numpy / pillow / imageio-ffmpeg）
      → py 启动器登记的版本
      → 常见安装目录下的 python.exe
      → PATH 上的 python3 / python
      → 当前解释器

用法：
    python studio/launch.py                 # 默认 8300，自动开浏览器
    python studio/launch.py --port 8400     # 指定端口
    python studio/launch.py --no-open       # 不开浏览器（当服务跑）
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CFG_PATH = ROOT / "config.json"
CFG_EXAMPLE = ROOT / "config.example.json"

MIN_VER = (3, 10)
NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 探针：只输出机器可读的两行，省得猜
PROBE = (
    "import sys\n"
    "print('VER=%d.%d' % sys.version_info[:2])\n"
    "try:\n"
    "    import numpy, PIL\n"
    "    print('DEPS=1')\n"
    "except Exception:\n"
    "    print('DEPS=0')\n"
)

# 和 scripts/comfy.py 的 DEFAULT_ROOTS 保持一致：这儿用来找「自带依赖的 venv」
COMFY_ROOTS = [
    r"D:/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI",
    r"C:/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI",
    os.path.expanduser("~/ComfyUI"),
    r"D:/ComfyUI",
    r"C:/ComfyUI",
    r"D:/ComfyUI_windows_portable/ComfyUI",
    r"C:/ComfyUI_windows_portable/ComfyUI",
]
VENV_RELS = (
    ".venv/Scripts/python.exe",
    ".venv/bin/python",
    "venv/Scripts/python.exe",
    "python_embeded/python.exe",
    "../standalone-env/python.exe",
)

FAIL_BLOCK = """
──────────────────────────────────────────────────────────────
  起不来：这台机器上没有找到可用的 Python 3.10+
──────────────────────────────────────────────────────────────
  服务需要 Python 3.10 或更高版本，并且装了 numpy、pillow。
  请任选一条路走：

  1) 装一个 Python 3.10+（最省事）
     https://www.python.org/downloads/   安装时勾选 "Add python.exe to PATH"
     装完再双击 start.cmd，启动器会自己找到它。

  2) 已经有 3.10+，只是没在 PATH 里
     在 config.json 里指定（其它键照旧留着）：
         "python": "C:/Users/你/AppData/Local/Programs/Python/Python312/python.exe"

  3) 依赖装不上（公司网 / 代理 / 无外网）
     手动装一次：
         <你的python.exe> -m pip install numpy pillow imageio-ffmpeg
     没外网就走镜像：
         <你的python.exe> -m pip install -i https://mirrors.aliyun.com/pypi/simple/ numpy pillow imageio-ffmpeg

  4) 只想先看看界面
     ComfyUI 那套 venv 里的 python 一般直接能用，把它填进 config.json 的 "python"。
──────────────────────────────────────────────────────────────
"""


def say(msg):
    """打印并立刻刷出去——被重定向到管道时也不会憋到进程退出才显示。"""
    print(msg, flush=True)


def _run(cmd, timeout=40, capture=True):
    """跑子进程；任何异常都吞成 None，不让启动器自己崩。"""
    try:
        return subprocess.run(
            cmd,
            capture_output=capture,
            text=True,
            timeout=timeout,
            creationflags=NO_WIN,
        )
    except Exception:
        return None


def probe(exe):
    """探测一个解释器：版本够不够、依赖全不全。不合格返回 None。"""
    base = [exe] if isinstance(exe, str) else list(exe)
    r = _run(base + ["-c", PROBE])
    if r is None:
        return None
    out = (r.stdout or "") + (r.stderr or "")
    ver = None
    for line in out.splitlines():
        if line.startswith("VER="):
            bits = line[4:].strip().split(".")
            try:
                ver = (int(bits[0]), int(bits[1]))
            except Exception:
                ver = None
    if ver is None:
        return None
    return {"cmd": base, "ver": ver, "deps": "DEPS=1" in out}


def comfy_roots(cfg):
    """可能装了 ComfyUI 的目录，去重后返回。"""
    roots = []
    for r in [cfg.get("comfy_root"), os.environ.get("COMFYUI_HOME")] + COMFY_ROOTS:
        if not r:
            continue
        p = str(Path(os.path.expanduser(str(r))))
        if p not in roots:
            roots.append(p)
    return roots


def from_py_launcher():
    """问 py 启动器要它登记的解释器（-0p 会列出路径）。"""
    r = _run(["py", "-0p"], timeout=20)
    if r is None or not (r.stdout or "").strip():
        return []
    found = []
    for line in (r.stdout or "").splitlines():
        m = re.search(r"[A-Za-z]:\\.*?\.exe", line.strip())
        if m:
            found.append(m.group(0))
    return found


def from_common_dirs():
    pats = [
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python3*\python.exe"),
        os.path.expandvars(r"%ProgramFiles%\Python3*\python.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Python3*\python.exe"),
        r"C:\Python3*\python.exe",
        os.path.expanduser("~/.local/bin/python3.*"),
        "/usr/local/bin/python3.*",
        "/opt/homebrew/bin/python3.*",
    ]
    found = []
    for pat in pats:
        found.extend(sorted(glob.glob(pat), reverse=True))  # 版本号大的排前面
    return found


def candidates(cfg):
    """按偏好顺序收集候选，去重。"""
    seen, out = set(), []

    def add(x):
        if not x:
            return
        cmd = [x] if isinstance(x, str) else list(x)
        key = " ".join(cmd).replace("\\", "/").lower()
        if key in seen:
            return
        if isinstance(x, str) and (os.sep in x or "/" in x):
            if not Path(x).is_file():
                return
        seen.add(key)
        out.append(cmd)

    add(cfg.get("python"))
    for root in comfy_roots(cfg):
        for rel in VENV_RELS:
            p = (Path(root) / rel).resolve()
            if p.is_file():
                add(str(p))
    for p in from_py_launcher():
        add(p)
    for p in from_common_dirs():
        add(p)
    for name in ("python3", "python"):
        w = shutil.which(name)
        if w:
            add(w)
    add(sys.executable)
    return out


def pip_install(py, cfg):
    """给指定解释器装依赖；先走默认源，失败再试配置里的镜像。"""
    mirrors = [None]
    for m in ((cfg.get("net") or {}).get("pip_index") or []):
        if m:
            mirrors.append(m)
    for mirror in mirrors:
        args = list(py["cmd"]) + ["-m", "pip", "install",
                                  "--disable-pip-version-check", "numpy", "pillow"]
        if mirror:
            args += ["-i", mirror]
        say(f"[launch] 安装依赖：{' '.join(args)}")
        r = _run(args, timeout=900, capture=False)
        if r is not None and r.returncode == 0:
            return True
    return False


def pick_python(cfg):
    """返回 {'cmd': [...], 'ver': (3, 13), 'deps': True}；全军覆没返回 None。"""
    cands = candidates(cfg)
    if not cands:
        say("[launch] 一个候选解释器都没有")
        return None

    probed, too_old, no_deps = [], [], []
    for c in cands:
        info = probe(c)
        if info is None:
            continue
        probed.append(info)
        if info["ver"] < MIN_VER:
            too_old.append(info)
        elif not info["deps"]:
            no_deps.append(info)

    for info in probed:
        if info["ver"] >= MIN_VER and info["deps"]:
            return info

    # 版本够、只是缺包：装一次再试
    for info in no_deps:
        say(f"[launch] {' '.join(info['cmd'])} 是 "
            f"{info['ver'][0]}.{info['ver'][1]}，但缺 numpy / pillow，先补上")
        if pip_install(info, cfg):
            again = probe(info["cmd"])
            if again and again["deps"]:
                return again
        say("[launch] 自动安装没成功，换下一个候选")

    if too_old:
        say("[launch] 找到的解释器版本太老（需要 3.10+）：")
        for info in too_old:
            say(f"         {info['ver'][0]}.{info['ver'][1]:<3} "
                f"{' '.join(info['cmd'])}")
    return None


def ensure_config():
    """没有 config.json 就按本机环境生成一份，免得用户第一步就卡住。"""
    if CFG_PATH.is_file():
        try:
            cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
            return cfg if isinstance(cfg, dict) else {}
        except Exception as e:
            print(f"[launch] config.json 读不动（{e}），按默认值继续")
            return {}
    if not CFG_EXAMPLE.is_file():
        return {}
    try:
        cfg = json.loads(CFG_EXAMPLE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(cfg, dict):
        return {}

    root = None
    for r in comfy_roots({}):
        if (Path(r) / "main.py").is_file():
            root = Path(r)
            break
    if root:
        cfg["comfy_root"] = str(root).replace("\\", "/")
        py = ""
        for rel in VENV_RELS:
            p = (root / rel)
            if p.is_file():
                py = str(p).replace("\\", "/")
                break
        cfg["python"] = py or ""

        def first_dir(paths, fallback=None):
            for p in paths:
                if p.is_dir():
                    return p
            return fallback

        out_dir = first_dir([root / "output", root.parent / "output"], root / "output")
        in_dir = root / "input"
        models = first_dir([root / "models", root.parent / "models"])
        cfg["output_dir"] = str(out_dir).replace("\\", "/")
        cfg["input_dir"] = str(in_dir).replace("\\", "/")
        if models:
            cfg["models_root"] = str(models).replace("\\", "/")

    try:
        CFG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
    except Exception as e:
        say(f"[launch] 写 config.json 失败（{e}），不影响启动")
        return cfg

    say(f"[launch] 第一次运行，已生成配置：{CFG_PATH}")
    if root:
        say(f"[launch] 自动认到 ComfyUI：{cfg['comfy_root']}")
    else:
        say("[launch] 没自动找到 ComfyUI，装好后把 config.json 的 comfy_root 指过去")
    say("[launch] 顺手核对一下 config.json 里的 models_root / output_dir 对不对")
    return cfg


def main() -> int:
    args = [a for a in sys.argv[1:]]
    no_open = "--no-open" in args
    args = [a for a in args if a not in ("--open", "--no-open")]
    port = 8300
    for i, a in enumerate(args):
        if a in ("--port", "-p") and i + 1 < len(args):
            try:
                port = int(args[i + 1])
            except ValueError:
                pass

    cfg = ensure_config()
    py = pick_python(cfg)
    if py is None:
        say(FAIL_BLOCK)
        return 2

    exe = py["cmd"][0]
    say(f"[launch] python = {exe}  ({py['ver'][0]}.{py['ver'][1]}，依赖齐全)")

    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    proc = subprocess.Popen(list(py["cmd"]) + ["-u", str(HERE / "server.py"), *args],
                            cwd=str(HERE), env=env)

    if not no_open:
        def open_later():
            time.sleep(2.5)
            try:
                webbrowser.open(f"http://127.0.0.1:{port}")
            except Exception:
                pass

        threading.Thread(target=open_later, daemon=True).start()

    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        return 0


if __name__ == "__main__":
    sys.exit(main())
