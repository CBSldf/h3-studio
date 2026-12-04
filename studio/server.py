#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""H3 视界工坊 · 本地视频工作台（局域网可用手机打开）

把 ComfyUI 当渲染后端，用浏览器走完一条标准流水线：
    剧本 → 角色 → 分镜 → 入队生成 → 局部修片 → 成片导出

设计要点
- 零第三方依赖：HTTP / JSON / 文件服务全用标准库，复用 ../scripts/comfy.py 的接口。
- 单卡串行：所有任务进一个队列，同一个时刻只有一个视频在 GPU 上，避免抢显存。
- 分段缓存：每个镜头独立成片（take），成片只是「拼」，改哪段只重跑哪段。
- 局部修片三条路线：时间窗口重绘 / 末段接力重绘 / 整段换种子；ffmpeg 负责抽帧与无损拼接。
- 进度可视化：直连 ComfyUI 的 /ws 事件流读真实采样步数，断了就退回时间估算。

启动
    python studio/server.py               # 默认 8300，监听 0.0.0.0
    python studio/server.py --port 8400
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import queue
import random
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from collections import deque

if sys.version_info < (3, 10):  # 语法和标准库都按 3.10+ 写的
    raise SystemExit(
        f"需要 Python 3.10 或更高版本，当前是 "
        f"{sys.version_info[0]}.{sys.version_info[1]}（{sys.executable}）\n"
        f"双击 studio/start.cmd 或跑 python studio/launch.py 会自动挑解释器。"
    )

try:
    import numpy as np  # 角色抠白底用
    from PIL import Image, ImageFilter, ImageDraw  # 多视图裁正面 + 场景合成用
except ModuleNotFoundError as _e:  # 依赖缺失时给一句人话，别甩一大段 traceback
    raise SystemExit(
        f"缺少依赖：{_e.name}（解释器 {sys.executable}）\n"
        f"装一下：\"{sys.executable}\" -m pip install numpy pillow imageio-ffmpeg\n"
        f"或者直接双击 studio/start.cmd，启动器会自己找一个装好依赖的解释器。"
    )

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
sys.path.insert(0, str(SKILL / "scripts"))

import comfy  # noqa: E402  （复用已有的配置/提交/下载能力）

CFG = comfy.load_config()

# ------------------------------------------------------------------ 存储位置
# 素材默认放 studio/data（可用 STUDIO_ASSETS 指向外部目录）：
#   projects/  项目工程（project.json + takes/frames/stills/uploads）
#   library/   公共资产库，一级目录即分类
#   cache/     缩略帧缓存
# 隧道状态仍留在 studio/data —— tunnel.py 硬编码写那里，挪走就失联。
DATA = Path(os.environ.get("STUDIO_DATA") or (HERE / "data"))   # STUDIO_DATA 可给测试实例单独一套账号
TUNNEL_STATE = DATA / "tunnel.json"

# ---- 账号：多用户，注册后要管理员审核；users.json 删掉即恢复默认 admin
# 角色 role: admin / user；状态 status: pending（待审核）/ active / disabled（停用）
# 配额 quota：可生成次数上限，-1 = 不限；used 已用次数
AUTH_FILE = DATA / "auth.json"           # 旧版单账号文件，只在首次迁移时读取
AUTH_USER = "admin"
AUTH_DEFAULT_PASS = "h3studio"
USERS_FILE = DATA / "users.json"
DEFAULT_QUOTA = 20
SESSIONS: dict = {}
ULOCK = threading.RLock()
_UCACHE = {"sig": None, "data": None}


def _pw_hash(pw: str, salt: str) -> str:
    return hashlib.sha256((salt + pw).encode("utf-8")).hexdigest()


def load_auth() -> dict:
    try:
        if AUTH_FILE.is_file():
            d = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
            if d.get("hash") and d.get("salt"):
                return d
    except Exception:
        pass
    salt = secrets.token_hex(8)
    d = {"user": AUTH_USER, "salt": salt, "hash": _pw_hash(AUTH_DEFAULT_PASS, salt)}
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTH_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return d


def save_auth(d: dict) -> None:
    AUTH_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def new_user_rec(name: str, pw: str, role: str = "user", status: str = "pending",
                 quota: int = DEFAULT_QUOTA, note: str = "") -> dict:
    salt = secrets.token_hex(8)
    return {"user": name, "salt": salt, "hash": _pw_hash(pw, salt), "role": role,
            "status": status, "quota": int(quota), "used": 0,
            "created": now_s(), "note": note, "apikey": new_api_key()}


def load_users() -> dict:
    """读账号库；首次运行时把旧的 auth.json 迁移成 admin 管理员账号。"""
    with ULOCK:
        try:
            sig = USERS_FILE.stat().st_mtime_ns
        except OSError:
            sig = None
        if sig is not None and _UCACHE["sig"] == sig and _UCACHE["data"]:
            return _UCACHE["data"]
        d = jload(USERS_FILE) or {}
        if not (d.get("users") or {}):
            a = load_auth()
            name = a.get("user") or AUTH_USER
            d = {"users": {name: {
                "user": name, "salt": a["salt"], "hash": a["hash"],
                "role": "admin", "status": "active", "quota": -1, "used": 0,
                "created": now_s(), "note": "内置管理员",
            }}}
            jsave(USERS_FILE, d)
        _UCACHE.update({"sig": USERS_FILE.stat().st_mtime_ns, "data": d})
        return d


def save_users(d: dict) -> None:
    with ULOCK:
        jsave(USERS_FILE, d)
        try:
            _UCACHE.update({"sig": USERS_FILE.stat().st_mtime_ns, "data": d})
        except OSError:
            _UCACHE.update({"sig": None, "data": d})


def new_api_key() -> str:
    return "h3k_" + secrets.token_urlsafe(24)


def ensure_api_keys() -> None:
    """老账号补一把外置 API 的钥匙；顺带把 admin 的钥匙写到 data/apikey.txt 方便本机脚本读取。"""
    d = load_users()
    users = d.get("users") or {}
    changed = False
    for u in users.values():
        if not u.get("apikey"):
            u["apikey"] = new_api_key()
            changed = True
    if changed:
        save_users(d)
    admin_key = (users.get(AUTH_USER) or users.get("admin") or {}).get("apikey")
    if admin_key:
        try:
            (DATA / "apikey.txt").write_text(admin_key + "\n", encoding="utf-8")
        except OSError:
            pass


def user_by_key(key: str) -> dict | None:
    key = (key or "").strip()
    if not key:
        return None
    for u in (load_users().get("users") or {}).values():
        if u.get("apikey") and secrets.compare_digest(str(u["apikey"]), key):
            return u
    return None


def get_user(name: str) -> dict | None:
    return (load_users().get("users") or {}).get((name or "").strip())


def user_public(u: dict) -> dict:
    return {"user": u.get("user"), "role": u.get("role") or "user",
            "status": u.get("status") or "active",
            "quota": int(u.get("quota", 0) if u.get("quota") is not None else 0),
            "used": int(u.get("used", 0) or 0),
            "note": u.get("note") or "", "created": u.get("created") or "",
            "apikey": u.get("apikey") or ""}


def quota_left(u: dict) -> int:
    q = int(u.get("quota", 0) or 0)
    if q < 0:
        return -1
    return max(0, q - int(u.get("used", 0) or 0))


def consume_quota(name: str, n: int = 1) -> None:
    """生成前扣次；admin 不限。额度用完抛 PermissionError（接口会转成 403）。"""
    d = load_users()
    u = (d.get("users") or {}).get(name)
    if not u or (u.get("role") or "user") == "admin":
        return
    q = int(u.get("quota", 0) or 0)
    used = int(u.get("used", 0) or 0)
    if q >= 0 and used + n > q:
        raise PermissionError(f"生成次数已用完（{used}/{q} 次），请联系管理员提高额度")
    u["used"] = used + n
    save_users(d)


def refund_quota(name: str, n: int = 1) -> None:
    """把还没开始跑就被顶替/取消的排队任务的次数退回去，别让重复点生成白扣额度。"""
    if not name or n <= 0:
        return
    d = load_users()
    u = (d.get("users") or {}).get(name)
    if not u or (u.get("role") or "user") == "admin":
        return
    u["used"] = max(0, int(u.get("used", 0) or 0) - n)
    save_users(d)


def new_session(name: str) -> str:
    tok = secrets.token_urlsafe(24)
    SESSIONS[tok] = {"exp": time.time() + 7 * 86400, "user": name}
    return tok


def session_user(tok: str) -> dict | None:
    """令牌 → 账号。账号被停用/删除后，旧会话立即失效。"""
    s = SESSIONS.get(tok or "")
    if not s:
        return None
    if float(s.get("exp") or 0) < time.time():
        SESSIONS.pop(tok, None)
        return None
    u = get_user(s.get("user") or "")
    if not u or u.get("status") != "active":
        return None
    return u


def _pick_assets_root() -> Path:
    raw = (os.environ.get("STUDIO_ASSETS")
           or ((CFG.get("studio") or {}).get("assets_dir") or "")).strip()
    if raw:
        try:
            p = Path(os.path.expandvars(raw)).expanduser()
            p.mkdir(parents=True, exist_ok=True)
            probe_file = p / ".studio_write"
            probe_file.write_text("ok", encoding="utf-8")
            probe_file.unlink()
            return p
        except Exception as e:
            print(f"[assets] 无法使用 {raw}（{e}），退回 studio/data")
    return DATA


ASSETS = _pick_assets_root()
PROJ_ROOT = ASSETS / "projects"
LIBRARY = ASSETS / "library"          # 公共资产库：只放管理员审核通过的素材
USERS_DIR = ASSETS / "users"          # users/<账号>/library = 该用户的私有资产库
PENDING = ASSETS / "pending"          # 提交到公共库、等管理员审核的素材
CACHE = ASSETS / "cache"
WEB = HERE / "web"
for _d in (DATA, PROJ_ROOT, LIBRARY, USERS_DIR, PENDING, CACHE, WEB):
    _d.mkdir(parents=True, exist_ok=True)

# ------------------------------------------------------------------ 配音引擎
# IndexTTS-2.5 是另一套独立环境（Python 3.11 + torch 2.8），所以当常驻服务跑：
# studio/ttsd.py，默认 8301。工坊只发 JSON，模型在它自己的进程里加载一次。
# 没装也没关系——前端会显示「配音引擎未安装」，其他功能照常用。
TTS_CFG = CFG.get("tts") or {}
TTS_PORT = int(os.environ.get("H3_TTS_PORT") or TTS_CFG.get("port") or 8301)
TTS_PY = (os.environ.get("H3_TTS_PYTHON") or TTS_CFG.get("python") or "").strip()
VOICES_DIR = Path(os.environ.get("H3_TTS_VOICES") or TTS_CFG.get("voices_dir")
                  or (ASSETS / "voices"))
VOICES_DIR.mkdir(parents=True, exist_ok=True)
_TTS = {"proc": None, "err": ""}
_TTS_LOCK = threading.Lock()
TTS_CFG_LOCAL = {"base_url": f"http://127.0.0.1:{TTS_PORT}"}


def tts_alive() -> bool:
    try:
        comfy.get(TTS_CFG_LOCAL, "/health", timeout=2)
        return True
    except Exception:
        return False


def tts_status() -> dict:
    """引擎状态：没起来就报「未安装/未启动」，别让前端一直转圈。"""
    st = {"port": TTS_PORT, "alive": False, "loaded": False, "installed": bool(TTS_PY),
          "python": TTS_PY, "voices_dir": str(VOICES_DIR), "error": _TTS["err"]}
    try:
        r = comfy.get(TTS_CFG_LOCAL, "/health", timeout=2)
        st.update({k: r.get(k) for k in ("loaded", "loading", "model_dir", "error", "load_seconds")})
        st["alive"] = True
        st["error"] = r.get("error") or ""
    except Exception as e:
        st["error"] = _TTS["err"] or "配音引擎没在跑"
    return st


def tts_ensure(wait: float = 3.0) -> bool:
    """按需拉起 ttsd.py（只在第一次点「配音」时起，之后常驻）。"""
    if tts_alive():
        return True
    if not TTS_PY or not Path(TTS_PY).exists():
        _TTS["err"] = "没有配置配音引擎的解释器（config.json 的 tts.python）"
        return False
    with _TTS_LOCK:
        if tts_alive():
            return True
        script = HERE / "ttsd.py"
        if not script.exists():
            _TTS["err"] = f"缺少 {script}"
            return False
        try:
            _TTS["proc"] = subprocess.Popen(
                [TTS_PY, str(script), "--port", str(TTS_PORT)],
                cwd=str(HERE), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            _TTS["err"] = f"起不来：{e}"
            return False
        for _ in range(int(wait * 4)):
            time.sleep(0.25)
            if tts_alive():
                _TTS["err"] = ""
                return True
    _TTS["err"] = "配音引擎启动超时（首次启动要初始化服务，稍等再点一次）"
    return False


def tts_post(path: str, body: dict, timeout: float = 300) -> dict:
    if not tts_ensure():
        raise RuntimeError(_TTS["err"] or "配音引擎不可用")
    return comfy.post(TTS_CFG_LOCAL, path, body, timeout=timeout)


def tts_voices() -> dict:
    """音色库直读磁盘（引擎没起也能列，方便先挑音色再启动）。"""
    idx = VOICES_DIR / "index.json"
    data = jload(idx, {}) or {}
    items = []
    for v in data.get("voices") or []:
        f = VOICES_DIR / (v.get("file") or "")
        if f.exists():
            items.append({**v, "url": f"/asset/voice/{v.get('file')}",
                          "sec": v.get("sec") or 0})
    emos = []
    for v in data.get("emo_refs") or []:
        f = VOICES_DIR / (v.get("file") or "")
        if f.exists():
            emos.append({**v, "url": f"/asset/voice/{v.get('file')}"})
    return {"voices": items, "emo_refs": emos}


# 情绪预设（跟 ttsd.py 的 EMO_PRESETS 保持一致；前端下拉直接用这个表）
EMO_PRESETS = {
    "平静": [0, 0, 0, 0, 0, 0, 0, 0.9],
    "得意": [0.65, 0, 0, 0, 0, 0, 0.1, 0.25],
    "讥讽": [0.15, 0.2, 0, 0, 0.45, 0, 0, 0.2],
    "发狠": [0, 0.85, 0, 0, 0.1, 0, 0, 0.1],
    "慌张": [0, 0, 0.3, 0.7, 0, 0, 0.35, 0],
    "委屈": [0, 0, 0.75, 0, 0, 0.3, 0, 0],
    "震惊": [0, 0, 0, 0.25, 0, 0, 0.8, 0.1],
    "兴奋": [0.85, 0, 0, 0, 0, 0, 0.3, 0],
    "温柔": [0.2, 0, 0, 0, 0, 0, 0, 0.7],
    "疲惫": [0, 0, 0.2, 0, 0, 0.6, 0, 0.3],
}


def voice_lines(shot: dict, migrate: bool = True) -> list:
    """一镜多句：对白里两个人来回说话时，每句是独立音频。

    老数据是单句平铺在 shot.voice 上（text/voice/emo/file…），这里顺手迁移成
    lines[0]，读的时候不区分新旧，写回去就统一成 lines 结构。
    """
    v = shot.get("voice")
    if not isinstance(v, dict):
        return []
    lines = v.get("lines")
    if isinstance(lines, list):
        return [dict(x) for x in lines if isinstance(x, dict)]
    if migrate and (v.get("text") or v.get("file")):
        keep = {k: v.get(k) for k in ("text", "voice", "emo", "emo_alpha", "emo_audio",
                                      "factor", "file", "dur", "fitted", "offset", "at")
                if v.get(k) is not None}
        return [keep]
    return []


def zh_speech_seconds(text: str) -> float:
    """粗估一句话的时长：中文约 4.3 字/秒（含标点停顿）。

    只用来给 duration_factor 一个初值，真实时长合成完再量。
    """
    s = re.sub(r"\s+", "", text or "")
    if not s:
        return 0.0
    pause = 0.18 * len(re.findall(r"[，、；：]", s)) + 0.34 * len(re.findall(r"[。！？…]", s))
    return len(s) / 4.3 + pause


def safe_user_name(name: str) -> str:
    return re.sub(r"[^\w\-.]+", "_", (name or "").strip()) or "user"


def user_lib_dir(name: str) -> Path:
    return USERS_DIR / safe_user_name(name) / "library"


def lib_root_for(scope: str, user: dict | None) -> Path:
    """scope=public → 公共库（只读，管理员可写）；否则当前用户的私有库。"""
    if scope == "public":
        return LIBRARY
    if not user:
        raise PermissionError("未登录")
    return user_lib_dir(user["user"])


def can_access_project(p: dict, u: dict | None) -> bool:
    if not u:
        return False
    if (u.get("role") or "user") == "admin":
        return True
    return (p.get("owner") or AUTH_USER) == u.get("user")


def migrate_users_data() -> None:
    """旧的单账号数据 → 多用户：
    · library/ 整个搬到 users/admin/library（admin 原本的资产库改为私有）
    · 没有 owner 的旧工程归 admin
    只跑一次，打标记文件；之后重启不会重复搬。
    """
    admin_lib = user_lib_dir("admin")
    admin_lib.mkdir(parents=True, exist_ok=True)
    flag = USERS_DIR / ".lib_migrated"
    if not flag.is_file():
        moved = 0
        for f in list(LIBRARY.iterdir()):
            dest = admin_lib / f.name
            if dest.exists():
                continue
            try:
                shutil.move(str(f), str(dest))
                moved += 1
            except Exception as _e:
                print(f"[users] 迁移 {f.name} 失败：{_e}")
        flag.write_text(now_s(), encoding="utf-8")
        if moved:
            print(f"[users] 旧公共库已迁移为 admin 私有库（{moved} 项）")
    for d in PROJ_ROOT.iterdir():
        if not (d.is_dir() and (d / "project.json").is_file()):
            continue
        p = jload(d / "project.json")
        if p and not p.get("owner"):
            p["owner"] = AUTH_USER
            jsave(d / "project.json", p)

# 旧工程从 studio/data/projects 搬到新位置，只搬一次，目标已存在就跳过
_LEGACY_PROJ = DATA / "projects"
if _LEGACY_PROJ.resolve() != PROJ_ROOT.resolve() and _LEGACY_PROJ.is_dir():
    for _old in list(_LEGACY_PROJ.iterdir()):
        if not (_old.is_dir() and (_old / "project.json").is_file()):
            continue
        _dest = PROJ_ROOT / _old.name
        if _dest.exists():
            continue
        try:
            shutil.move(str(_old), str(_dest))
            print(f"[assets] 已迁移旧工程 {_old.name} → {_dest}")
        except Exception as _e:
            print(f"[assets] 迁移 {_old.name} 失败：{_e}")

PORT = int(os.environ.get("STUDIO_PORT") or (CFG.get("studio") or {}).get("port") or 8300)
FPS = 24
# ComfyUI 0.46 起事件是按 sid 定向推送的：提交和 /ws 监听必须用同一个 client_id，
# 否则永远收不到 progress，进度只能退回按耗时估算。
CLIENT_ID = "studio-" + uuid.uuid4().hex[:8]
ASPECTS = {"9:16": (768, 1344), "16:9": (1344, 768), "1:1": (1024, 1024), "4:3": (1152, 864)}


# --------------------------------------------------------------------- utils
def now_s() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def uid(prefix: str, n: int = 6) -> str:
    return prefix + uuid.uuid4().hex[:n]


def jload(p: Path, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def jsave(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def lan_ips() -> list[str]:
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass

    def rank(ip: str):
        # 虚拟网卡（VMware / Hyper-V / WSL）常见 172.17-31.x.1、192.168.x.1，排后面，
        # 否则手机上打开的是宿主虚拟网段，永远连不上。
        if ip.startswith(("169.254", "172.17", "172.18", "172.19", "172.2", "172.3")):
            return 3
        if ip.endswith(".1") and not ip.startswith("10."):
            return 2
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        return 2

    ips = [ip for ip in ips if not ip.startswith("169.254")]
    return sorted(dict.fromkeys(ips), key=rank) or ["127.0.0.1"]


# ------------------------------------------------------------------- ffmpeg
def _find_ffmpeg() -> str:
    env = os.environ.get("FFMPEG")
    if env and Path(env).is_file():
        return env
    try:
        import imageio_ffmpeg  # 本机 ComfyUI venv 自带，含 9.x 静态版

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass
    py = CFG.get("python")
    if py:
        base = Path(py).resolve().parent.parent / "Lib" / "site-packages" / "imageio_ffmpeg" / "binaries"
        if base.is_dir():
            hits = sorted(base.glob("ffmpeg*.exe"))
            if hits:
                return str(hits[-1])
    env = os.environ.get("STUDIO_FFMPEG")
    if env and Path(env).is_file():
        return env
    return shutil.which("ffmpeg") or "ffmpeg"


FFMPEG = _find_ffmpeg()


def ff(args: list[str], timeout: int = 3600, check: bool = True) -> subprocess.CompletedProcess:
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"] + [str(a) for a in args]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if check and p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("ffmpeg 失败：" + (" | ".join(err[-4:]) or f"退出码 {p.returncode}"))
    return p


def probe(path: Path | str) -> dict:
    p = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, timeout=180)
    txt = p.stderr.decode("utf-8", "replace")
    dur, w, h = 0.0, 0, 0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m2 = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", txt)
    if m2:
        w, h = int(m2.group(1)), int(m2.group(2))
    return {"dur": round(dur, 3), "w": w, "h": h, "audio": "Audio:" in txt}


def ff_frame(src: Path | str, t: float, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    ff(["-ss", f"{max(0.0, t):.3f}", "-i", src, "-frames:v", "1", "-q:v", "2", out])
    return out


def ff_splice_window(src: Path, new: Path, out: Path, t1: float, t2: float,
                     keep_audio: bool = False) -> dict:
    """把 src 的 [t1,t2] 换成 new 的画面，窗口外逐帧保留原片。

    视频按 A(0→t1) + B(new 前 win 秒) + C(t2→end) 拼接；音频同理，
    keep_audio=True 时整条音轨沿用原片（画面变了、声音不重来）。
    """
    si, ni = probe(src), probe(new)
    od, nd = si["dur"], ni["dur"]
    if od <= 0.2:
        raise RuntimeError("原片读不出时长，无法定位窗口")
    t1 = max(0.0, min(float(t1), od - 0.12))
    t2 = max(t1 + 0.12, min(float(t2), od))
    win = t2 - t1
    use = min(nd, win) if nd > 0 else win
    if use <= 0.05:
        raise RuntimeError("重绘片段为空，检查时长设置")

    W = si["w"] or ni["w"] or 768
    H = si["h"] or ni["h"] or 1344
    vparts: list[tuple[str, str, str]] = []
    aparts: list[tuple[str, float, float]] = []
    if t1 > 0.04:
        vparts.append(("0", "0", f"{t1:.3f}"))
        aparts.append(("0", 0.0, t1))
    vparts.append(("1", "0", f"{use:.3f}"))
    aparts.append(("1", 0.0, use))
    if od - t2 > 0.04:
        vparts.append(("0", f"{t2:.3f}", f"{od:.3f}"))
        aparts.append(("0", t2, od))

    f = []
    for i, (sid_, s, e) in enumerate(vparts):
        f.append(f"[{sid_}:v]trim=start={s}:end={e},setpts=PTS-STARTPTS,"
                 f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                 f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},format=yuv420p[pv{i}]")
    f.append("".join(f"[pv{i}]" for i in range(len(vparts))) + f"concat=n={len(vparts)}:v=1:a=0[v]")

    audio_ok = si["audio"] and (keep_audio or True)
    if keep_audio and si["audio"]:
        f.append("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[aud]")
        audio_ok = True
    elif si["audio"] and ni["audio"]:
        for i, (sid_, s, e) in enumerate(aparts):
            f.append(f"[{sid_}:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS,"
                     f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[pa{i}]")
        f.append("".join(f"[pa{i}]" for i in range(len(aparts)))
                 + f"concat=n={len(aparts)}:v=0:a=1[aud]")
    elif si["audio"]:
        f.append("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[aud]")
    elif ni["audio"]:
        f.append("[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[aud]")
    else:
        audio_ok = False

    args = ["-i", src, "-i", new, "-filter_complex", ";".join(f), "-map", "[v]"]
    if audio_ok:
        args += ["-map", "[aud]", "-c:a", "aac", "-b:a", "192k"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-r", str(FPS), "-movflags", "+faststart", out]
    ff(args)
    info = probe(out)
    info.update({"t1": round(t1, 3), "t2": round(t2, 3), "window": round(win, 3)})
    return info


def ff_concat(paths: list[Path], out: Path) -> dict:
    if not paths:
        raise RuntimeError("没有可拼接的片段")
    infos = [probe(p) for p in paths]
    total = sum(i["dur"] for i in infos)
    same = len({(i["w"], i["h"]) for i in infos}) == 1
    if same:
        lst = out.with_suffix(".txt")
        with open(lst, "w", encoding="utf-8") as f:
            for p in paths:
                f.write("file '" + str(p).replace("\\", "/").replace("'", "'\\''") + "'\n")
        p = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "concat", "-safe", "0", "-i", str(lst),
                            "-c", "copy", "-movflags", "+faststart", str(out)],
                           capture_output=True, timeout=3600)
        if p.returncode == 0 and out.exists() and probe(out)["dur"] >= total * 0.9:
            lst.unlink(missing_ok=True)
            return {"dur": probe(out)["dur"], "reencoded": False}
        lst.unlink(missing_ok=True)

    # 目标画幅取「面积最大的那条」：只要有一镜是二采 1080p，成片就该是 1080p，
    # 不能拿第一条（可能是 768 的原生片）当基准把好素材压掉。
    W, H = max(((i["w"] or 768, i["h"] or 1344) for i in infos),
               key=lambda wh: wh[0] * wh[1])
    # 只要有一条带声音就保留音轨，缺声音的那几段用等长静音补上。
    # 早期写法是 all()，一镜没声音整条片子就哑了，还一声不响。
    any_audio = any(i["audio"] for i in infos)
    args: list[str] = []
    for p in paths:
        args += ["-i", p]
    f = []
    pads = []
    for i, inf in enumerate(infos):
        f.append(f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,"
                 f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},format=yuv420p[cv{i}]")
        pads.append(f"[cv{i}]")
        if any_audio:
            if inf["audio"]:
                f.append(f"[{i}:a]aresample=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[ca{i}]")
            else:
                sil = max(0.05, float(inf["dur"] or 0))
                f.append(f"aevalsrc=0:d={sil:.3f}:s=48000,"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[ca{i}]")
            pads.append(f"[ca{i}]")
    # concat 的输入 pad 必须【逐段交错】[v0][a0][v1][a1]…，
    # 先堆完所有视频再堆音频会被判成「video 接在 audio pad 上」直接失败：
    #   Media type mismatch between ... output pad 0 (video) and ... input pad 1 (audio)
    f.append("".join(pads)
             + f"concat=n={len(paths)}:v=1:a={1 if any_audio else 0}"
             + ("[v][a]" if any_audio else "[v]"))
    args += ["-filter_complex", ";".join(f), "-map", "[v]"]
    if any_audio:
        args += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-r", str(FPS), "-movflags", "+faststart", out]
    ff(args)
    got = probe(out)
    if got["dur"] < total * 0.9:
        raise RuntimeError(f"拼接结果偏短：应该是 {total:.1f}s，实际 {got['dur']:.1f}s")
    return {"dur": got["dur"], "reencoded": True, "w": W, "h": H}


# ------------------------------------------------------- ComfyUI 事件监听器
class WsMonitor(threading.Thread):
    """直连 ComfyUI /ws 读真实进度（采样步数 / 当前节点）。

    连不上、被防火墙挡、版本差异都只是「没有精确进度」，
    绝不因此让任务失败 —— 上层会退回按耗时估算。
    """

    daemon = True

    def __init__(self, base_url: str, client_id: str):
        super().__init__(name="comfy-ws")
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.events: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.connected = False
        self.last_error = ""

    # --- 对外
    def snapshot(self, pid: str) -> dict | None:
        with self.lock:
            return dict(self.events.get(pid) or {}) or None

    # --- 内部
    def run(self) -> None:
        while True:
            try:
                self._session()
            except Exception as e:  # 静默重连
                self.last_error = str(e)[:200]
            self.connected = False
            time.sleep(3)

    def _session(self) -> None:
        u = comfy.urllib.parse.urlparse(self.base_url)
        host, port = u.hostname or "127.0.0.1", u.port or 80
        s = socket.create_connection((host, port), timeout=8)
        s.settimeout(None)
        key = base64.b64encode(os.urandom(16)).decode()
        path = f"/ws?clientId={self.client_id}"
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                raise IOError("握手失败")
            buf += chunk
            if len(buf) > 65536:
                raise IOError("握手响应过长")
        if b" 101 " not in buf.split(b"\r\n")[0]:
            raise IOError("服务端拒绝 WebSocket 升级")
        self.connected = True
        self.last_error = ""
        cur_pid = ""
        while True:
            op, payload = self._read_frame(s)
            if op is None:
                raise IOError("连接关闭")
            if op == 9:  # ping -> pong（客户端帧必须带掩码）
                self._write_frame(s, 0xA, payload)
                continue
            if op not in (1, 2):
                continue
            try:
                msg = json.loads(payload.decode("utf-8"))
            except Exception:
                continue
            t = msg.get("type")
            d = msg.get("data") or {}
            pid = d.get("prompt_id") or cur_pid
            if t == "execution_start":
                cur_pid = pid = d.get("prompt_id") or ""
                with self.lock:
                    self.events[pid] = {"phase": "启动", "value": 0, "max": 0, "t": time.time()}
            elif t == "executing":
                cur_pid = pid = d.get("prompt_id") or cur_pid
                with self.lock:
                    ev = self.events.setdefault(pid, {})
                    ev["node"] = d.get("node")
                    ev["phase"] = "采样" if d.get("node") else "收尾"
                    ev["t"] = time.time()
            elif t == "progress":
                with self.lock:
                    ev = self.events.setdefault(pid, {})
                    ev["value"] = int(d.get("value") or 0)
                    ev["max"] = int(d.get("max") or 0)
                    ev["phase"] = "采样"
                    ev["t"] = time.time()
            elif t in ("execution_success", "execution_error", "execution_interrupted"):
                with self.lock:
                    ev = self.events.setdefault(pid, {})
                    ev["phase"] = {"execution_success": "已完成",
                                   "execution_error": "报错",
                                   "execution_interrupted": "已中断"}[t]
                    if t == "execution_success":
                        ev["value"] = ev.get("max") or 1
                    ev["t"] = time.time()
            elif t == "execution_cached":
                with self.lock:
                    ev = self.events.setdefault(pid, {})
                    ev.setdefault("phase", "复用缓存")

    @staticmethod
    def _recv(s, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = s.recv(n - len(out))
            if not chunk:
                raise IOError("连接中断")
            out += chunk
        return out

    def _read_frame(self, s):
        h = self._recv(s, 2)
        op = h[0] & 0x0F
        masked = bool(h[1] & 0x80)
        ln = h[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._recv(s, 2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._recv(s, 8))[0]
        mask = self._recv(s, 4) if masked else b""
        data = self._recv(s, ln) if ln else b""
        if masked and data:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if op == 8:
            return None, b""
        return op, data

    @staticmethod
    def _write_frame(s, op: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytes([0x80 | op])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        s.sendall(header + mask + masked)


MONITOR: WsMonitor | None = None


# ------------------------------------------------------------------- 项目库
PLOCK = threading.RLock()


def pdir(pid: str) -> Path:
    return PROJ_ROOT / pid


def pload(pid: str) -> dict:
    with PLOCK:
        p = jload(pdir(pid) / "project.json")
    if not p:
        raise KeyError("项目不存在")
    return p


def psave(p: dict) -> dict:
    p["updated"] = now_s()
    with PLOCK:
        jsave(pdir(p["id"]) / "project.json", p)
    return p


_CI = {"at": 0.0, "ttl": 0.0, "data": {"alive": False}}


def comfy_info_cached() -> dict:
    """ComfyUI 状态带缓存。

    原来 /api/state 每次都现探：server_alive 超时 3s + system_stats 4s + queue 4s，
    ComfyUI 没开的时候最坏要等 11 秒，前端每 2 秒轮询一次就会堆积一堆慢请求，
    先发的旧响应后到、把新数据盖回去——「改个分类名过两秒自己变回去」就是这么来的。
    """
    now = time.time()
    if now - _CI["at"] < _CI["ttl"]:
        return _CI["data"]
    data = {"alive": False}
    try:
        # 一次探测定生死：本地 ComfyUI 要么秒回，要么就是没开。
        # 分两步（server_alive 再 system_stats）离线时要白等两个超时。
        st = comfy.get(CFG, "/system_stats", timeout=1.6)
        dev = (st.get("devices") or [{}])[0]
        q = comfy.get(CFG, "/queue", timeout=1.6)
        data = {
            "alive": True,
            "device": dev.get("name", ""),
            "vram_total": round((dev.get("vram_total") or 0) / 2 ** 30, 1),
            "vram_free": round((dev.get("vram_free") or 0) / 2 ** 30, 1),
            "vram_used": round(((dev.get("vram_total") or 0) - (dev.get("vram_free") or 0)) / 2 ** 30, 1),
            "running": len(q.get("queue_running") or []),
            "pending": len(q.get("queue_pending") or []),
            "version": (st.get("system") or {}).get("comfyui_version", ""),
            "ws": bool(MONITOR and MONITOR.connected),
        }
    except Exception:
        pass
    # 在线时 2.5 秒刷新一次足够看进度；离线时 15 秒才重试，别让每次轮询都白等一遍超时
    _CI.update({"at": now, "data": data, "ttl": 2.5 if data["alive"] else 15.0})
    return data


def project_brief(p: dict) -> dict:
    shots = p.get("shots") or []
    takes = sum(len(s.get("takes") or []) for s in shots)
    cover = None
    for s in shots:
        t = next((x for x in s.get("takes") or [] if x["id"] == s.get("active_take")), None)
        if t:
            cover = f"/media/{p['id']}/{t['file']}"
            break
    if not cover:
        for s in shots:
            for c in s.get("takes") or []:
                cover = f"/media/{p['id']}/{c['file']}"
                break
            if cover:
                break
    done = sum(1 for s in shots if s.get("active_take"))
    return {"id": p["id"], "name": p.get("name"), "logline": p.get("logline", ""),
            "style": p.get("style", ""), "aspect": p.get("aspect", "9:16"),
            "group": p.get("group") or "",
            "shots": len(shots), "takes": takes, "done": done,
            "owner": p.get("owner") or AUTH_USER,
            "cover": cover, "created": p.get("created"), "updated": p.get("updated"),
            "final": p.get("final")}


def new_project(name: str, logline: str = "", style: str = "", aspect: str = "9:16",
                owner: str = AUTH_USER, group: str = "") -> dict:
    w, h = ASPECTS.get(aspect, ASPECTS["9:16"])
    p = {
        "id": uid("p"), "name": name or "未命名画布", "logline": logline, "style": style,
        "aspect": aspect, "width": w, "height": h, "owner": owner or AUTH_USER,
        "group": (group or "").strip()[:24],
        "created": now_s(), "updated": now_s(),
        "characters": [], "backgrounds": [], "shots": [], "notes": "", "final": None,
    }
    pdir(p["id"]).mkdir(parents=True, exist_ok=True)
    for sub in ("takes", "frames", "stills", "uploads"):
        (pdir(p["id"]) / sub).mkdir(exist_ok=True)
    psave(p)
    return p


def new_shot(p: dict, data: dict | None = None) -> dict:
    data = data or {}
    idx = len(p["shots"]) + 1
    s = {
        "id": uid("s"), "title": data.get("title") or f"镜头 {idx:02d}",
        "scene": data.get("scene", ""), "timeline": data.get("timeline", ""),
        "audio": data.get("audio", ""), "prompt": data.get("prompt", ""),
        "final_prompt": data.get("final_prompt", ""),
        "duration": float(data.get("duration") or 5),
        "width": int(data.get("width") or p.get("width") or 768),
        "height": int(data.get("height") or p.get("height") or 1344),
        "seed": data.get("seed"), "first_frame": data.get("first_frame"),
        # place: 角色在画面里的落点（x 中心 / y 脚底 / h 身高），壁纸这类要卡道具位置的镜头用；
        # 不写就按姿态推断（坐卧类小一点、贴中间偏下）
        "place": data.get("place") or None,
        "takes": [], "active_take": None, "status": "draft", "note": "",
    }
    p["shots"].append(s)
    return s


def find_shot(p: dict, sid: str) -> dict:
    for s in p["shots"]:
        if s["id"] == sid:
            return s
    raise KeyError("镜头不存在")


def compose_prompt(shot: dict, override: str | None = None, p: dict | None = None) -> str:
    """按 skill 规范把「画面 / 时间线 / 音轨」拼成 H3 三段式提示词。"""
    if override:
        return resolve_tokens(override, p) if p else override
    if shot.get("prompt"):
        return resolve_tokens(shot["prompt"], p) if p else shot["prompt"]
    scene = (shot.get("scene") or "").strip()
    tl = (shot.get("timeline") or "").strip()
    au = (shot.get("audio") or "").strip()
    parts = [scene] if scene else []
    if tl:
        parts.append("Timeline: " + tl)
    if au:
        parts.append("Audio: " + au)
    out = "\n\n".join(parts)
    return resolve_tokens(out, p) if p else out


# 剧本里的引用块：@角色：光崽|姿态：躺卧|  @背景：草地|
RE_CHAR_REF = re.compile(r"@角色[:：]\s*([^|@\n]+)(?:\|\s*姿态[:：]\s*([^|@\n]+))?\|?")
# 空镜标记：写了这些词的镜头不该被塞进任何一个角色
RE_EMPTY_SCENE = re.compile(r"没有任何人物|没有人影|没有人|无人物|空镜|不见人影")
RE_BG_REF = re.compile(r"@背景[:：]\s*([^|@\n]+)\|?")


def resolve_tokens(text: str, p: dict | None) -> str:
    """把引用块展开成模型能读懂的自然语言；角色/背景再多也能按名字区分。"""
    if not text or "@" not in text or not p:
        return text
    chars = {(c.get("name") or "").strip(): c for c in (p.get("characters") or [])}
    bgs = {(b.get("name") or "").strip(): b for b in (p.get("backgrounds") or [])}

    def crepl(m):
        name = m.group(1).strip()
        pose = (m.group(2) or "").strip()
        c = chars.get(name)
        bits = [f"角色「{name}」"]
        anchor = ((c or {}).get("anchor") or "").strip()
        if anchor:
            bits.append("外貌：" + anchor)
        if pose:
            bits.append("当前姿态：" + pose)
        bits.append("严格保持同一张脸、同一发型、同一套服装，不要换人、不要换装")
        return "（" + "，".join(bits) + "）"

    def brepl(m):
        name = m.group(1).strip()
        desc = ((bgs.get(name) or {}).get("desc") or "").strip()
        if desc:
            return f"（背景「{name}」：{desc}；环境、光线、色调必须与该背景一致，不要自行发挥场景）"
        return f"（背景「{name}」；画面环境、光线、色调必须与该背景一致，不要自行发挥场景）"

    text = RE_CHAR_REF.sub(crepl, text)
    text = RE_BG_REF.sub(brepl, text)
    return text


def shot_refs(shot: dict) -> dict:
    """读出这一镜引用了哪些角色 / 背景（原始 token）。"""
    raw = "\n".join([shot.get("scene") or "", shot.get("timeline") or "", shot.get("prompt") or ""])
    chars = [m.group(1).strip() for m in RE_CHAR_REF.finditer(raw)]
    bgs = [m.group(1).strip() for m in RE_BG_REF.finditer(raw)]
    return {"characters": chars, "backgrounds": bgs}


def find_background(p: dict, name: str) -> dict | None:
    for b in p.get("backgrounds") or []:
        if (b.get("name") or "").strip() == name.strip():
            return b
    return None


def active_character(p: dict) -> dict | None:
    chars = p.get("characters") or []
    if not chars:
        return None
    cid = p.get("active_character")
    c = next((x for x in chars if x["id"] == cid), None)
    if c is None:
        c = next((x for x in chars if x.get("still")), chars[0])
    return c


def character_anchor_text(p: dict) -> str:
    """把激活角色的名字 + 外貌锚点拼成一段提示词，注入每个镜头保持一致性。"""
    c = active_character(p)
    if not c:
        return ""
    name = (c.get("name") or "").strip()
    anchor = (c.get("anchor") or "").strip()
    if not name and not anchor:
        return ""
    parts = []
    if name:
        parts.append(f"主要角色「{name}」")
    if anchor:
        parts.append(f"外貌锚点：{anchor}")
    return "全程严格保持角色一致性：" + "，".join(parts) + "。"


def require_strong_anchor(p: dict, ch: dict) -> str:
    """身份锚点太短=模型没有可用身份信息，宁可拒绝出片也不要放飞。"""
    a = (ch.get("anchor") or "").strip()
    if len(a) < 30:
        raise RuntimeError(
            f"角色「{ch.get('name')}」的外貌锚点只有 {len(a)} 字（至少要 30 字）。"
            "去「② 角色」把脸型/五官/发型发色/服装配色/标志配饰/体型各写一句，"
            "写满 80 字最稳；背影图也要把正面特征写全。"
        )
    return a


def find_background_image(p: dict, shot: dict) -> tuple[str | None, dict | None]:
    """按三优先级找这一镜的背景图：shot 显式指定 > @背景引用 > 项目背景库第一张。"""
    # 1) 镜头里直接指定的背景图
    for key in ("background_image", "bg_file", "backdrop"):
        rel = (shot.get(key) or "").strip()
        if rel and (pdir(p["id"]) / rel).is_file():
            return rel, None
    # 2) 剧情里 @背景：名字 引用
    refs = shot_refs(shot)
    for name in refs["backgrounds"]:
        b = find_background(p, name)
        if b and b.get("file") and (pdir(p["id"]) / b["file"]).is_file():
            return b["file"], b
    # 3) 项目背景库兜底
    for b in p.get("backgrounds") or []:
        if b.get("file") and (pdir(p["id"]) / b["file"]).is_file():
            return b["file"], b
    return None, None


# --------------------------------------------------------------- 通用：提示词清洗 + 多视图裁正面
# 用户常在提示词末尾写「负向：...」。MiniMax H3 没有独立负向通道，
# 这段会整段进正向，等于反向许愿（写「不要人脸」反而催出人脸）。统一剥离。
RE_NEG_MARK = re.compile(r"(?:负向|负面|negative\s*prompt)\s*[:：]", re.IGNORECASE)
RE_NEG_TAIL = re.compile(r"(?:\n\s*\n|<Picture\s*\d+\s*>|ref_images)", re.IGNORECASE)


def strip_negative_block(text: str) -> tuple[str, str]:
    """剥离「负向：...」段（不要求独立成行），返回（正向, 负向原文）。
    负向段截止到空行或图片绑定段之前，后面的内容原样保留。"""
    if not text:
        return text, ""
    m = RE_NEG_MARK.search(text)
    if not m:
        return text, ""
    rest = text[m.end():]
    t = RE_NEG_TAIL.search(rest)
    cut = t.start() if t else len(rest)
    neg = rest[:cut].strip(" \u3000:：;；,，。\n\r\t")
    keep = (text[:m.start()].rstrip() + "\n\n" + rest[cut:].lstrip()).strip()
    return keep, neg


def _is_multi_view(img: Image.Image) -> bool:
    """横拼多视图（三视图≈1.78，两视图≈2.0）。阈值 1.6 避免误伤 3:2=1.5 的普通横构背景图。"""
    return img.size[0] / max(img.size[1], 1) > 1.6


def _fg_col_runs(im: Image.Image) -> list[tuple[int, int]]:
    """把人物从背景里分出来，返回列投影上的连续前景段。

    多视图定妆图里的几个形象并不均分画面（常是一大两小、左右留白不等），
    按 w/3 硬切必然切到邻居的手、脚或披风，于是合成出来的人物「多一条腿」。
    这里改成看真实前景：取列方向上互不相连的段，即每个形象一段。
    """
    arr = np.asarray(im.convert("RGB")).astype(int)
    h, w, _ = arr.shape
    # 判据不用「与四角背景色的色差」：浅灰渐变底、地面反光会把整列都判成前景，
    # 几个形象就粘成一段切不开。改用「够暗 或 够彩」——人物一定有暗部（黑脸 /
    # 深色头发 / 描边）或高饱和（斗篷 / 配饰），浅色背景和云几乎没有。
    mx = arr.max(axis=2)
    lum = arr.mean(axis=2)
    sat = mx - arr.min(axis=2)
    fg = (lum < 150) | (sat > 80)
    col = fg.sum(axis=0)
    thr = max(2, int(h * 0.02))
    runs: list[tuple[int, int]] = []
    start = None
    for x in range(w):
        if col[x] > thr and start is None:
            start = x
        elif col[x] <= thr and start is not None:
            runs.append((start, x - 1)); start = None
    if start is not None:
        runs.append((start, w - 1))
    gap = max(2, int(w * 0.008))               # 同一角色被拆开的窄缝要合回去
    merged: list[tuple[int, int]] = []
    for a, b in runs:
        if merged and a - merged[-1][1] <= gap:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [(a, b) for a, b in merged if (b - a) >= w * 0.05]


def extract_single_character(src: Path, out: Path) -> tuple[Path, bool]:
    """
    定妆图若是横向多视图拼图，自动裁出最左一份（约定为正面）。竖图/单人原样返回。
    返回 (用于首帧的图, 是否发生裁剪)。
    """
    with Image.open(src) as im0:
        im = im0.convert("RGB")
        if not _is_multi_view(im):
            return src, False
        w, h = im.size
        try:
            runs = _fg_col_runs(im)
        except Exception:
            runs = []
        if len(runs) >= 2:
            # 画面里确实是好几个互不相连的形象：取最左一段，按真实边界裁
            a, b = runs[0]
            pad = max(2, int(w * 0.012))
            x0, x1 = max(0, a - pad), min(w, b + pad)
        elif len(runs) == 1 and (runs[0][1] - runs[0][0]) <= w * 0.62:
            # 只有一个人，只是画布偏宽（横版海报/场景图）——不要切
            return src, False
        else:
            # 几个人粘在一起分不开：退回按份数均分
            parts = 3 if w / h >= 1.7 else 2
            cw = w // parts
            x0, x1 = int(cw * 0.03), int(cw * 0.97)
        out.parent.mkdir(parents=True, exist_ok=True)
        im.crop((x0, 0, x1, h)).save(out)
        return out, True


def _cutout_white_bg(im: Image.Image) -> Image.Image:
    """连通域抠背景：只抠与画面边缘相连的「接近背景色」区域，避免误抠白毛/白靴。

    背景色用四角小块的中位色估计，不再硬编码纯白——定妆图常见浅灰渐变、
    淡云、轻微 JPEG 噪声，按 210 阈值一刀切会整张抠不动，合成出来就是一个
    硬邦邦的矩形贴图。抠图面积过小时退化为羽化椭圆遮罩，保证不会出现直角边。
    """
    arr = np.asarray(im.convert("RGB")).astype(int)
    h, w, _ = arr.shape
    k = max(4, min(h, w) // 20)
    corners = np.concatenate([
        arr[:k, :k].reshape(-1, 3), arr[:k, -k:].reshape(-1, 3),
        arr[-k:, :k].reshape(-1, 3), arr[-k:, -k:].reshape(-1, 3)])
    bg = np.median(corners, axis=0)
    dist = np.sqrt(((arr - bg) ** 2).sum(axis=2))
    bright = arr.max(axis=2) > 170          # 背景必须够亮，别把暗部角色一起吃了
    near_bg = (dist < 46) & bright
    vis = np.zeros((h, w), bool)
    dq = deque()
    for x in range(w):
        for y in (0, h - 1):
            if near_bg[y, x]:
                vis[y, x] = True; dq.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if near_bg[y, x]:
                vis[y, x] = True; dq.append((x, y))
    while dq:
        x, y = dq.popleft()
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < w and 0 <= ny < h and not vis[ny, nx] and near_bg[ny, nx]:
                vis[ny, nx] = True; dq.append((nx, ny))
    # 再扩张两轮，吃掉角色边缘的背景过渡带
    for _ in range(2):
        ext = vis.copy()
        ext[1:-1, 1:-1] |= (near_bg[1:-1, 1:-1] &
                            (vis[:-2, 1:-1] | vis[2:, 1:-1] | vis[1:-1, :-2] | vis[1:-1, 2:]))
        vis = ext
    cut = float(vis.mean())
    if cut < 0.03:
        # 背景没能抠开（复杂背景/整图渐变）：用羽化椭圆兜底，宁可边缘柔一点也不要直角
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).ellipse((w * 0.10, h * 0.02, w * 0.90, h * 0.98), fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(max(3, min(w, h) * 0.012)))
        out = im.convert("RGBA")
        out.putalpha(mask)
        return out
    alpha = Image.fromarray(np.where(vis, 0, 255).astype(np.uint8))
    alpha = alpha.filter(ImageFilter.GaussianBlur(1.2)).filter(ImageFilter.MinFilter(3))
    out = im.convert("RGBA")
    out.putalpha(alpha)
    return out


_POSE_TAIL = re.compile(
    r"[\s\-_·|]*(?:坐姿|坐下|站姿|站起|站立|躺卧|躺|卧|趴|蹲|跪|奔跑|跑|走|跳|飞|悬浮|"
    r"打伞|撑伞|正面|侧面|背面|三视图|三视|全身|半身|定妆|状态|透明)\s*\d*$")


def _char_name_from(text: str) -> str:
    """从「光崽-坐下」「aa7d60_光崽坐姿定妆」这类素材名里推出角色名。

    拖图建角色时旧逻辑一律叫「主角」，而分镜里写的是 @角色：光崽，两边对不上
    就静默不挂参考图，用户得自己发现再改名。这里按姿态/视角后缀反向剥离。
    """
    s = re.sub(r"^[0-9a-f]{6,}_", "", str(text or "").strip())
    if not s:
        return ""
    prev = None
    while prev != s:
        prev = s
        s = _POSE_TAIL.sub("", s).strip(" -_·|")
    return s or ""


def _match_character(chars: list[dict], name: str) -> dict | None:
    """按名字在现有角色里找主人。

    目的是让「主角_坐下」落到「主角」身上，而「克劳德_正面」不会被并进主角。
    三级放宽：全等 → 互相包含 → 公共字够长（过半）才认，宁可不认也不乱并。
    """
    n = (name or "").strip().lower()
    if not n:
        return None
    for c in chars:
        if (c.get("name") or "").strip().lower() == n:
            return c
    for c in chars:
        cn = (c.get("name") or "").strip().lower()
        if cn and (cn in n or n in cn):
            return c
    best, score = None, 0
    for c in chars:
        cn = (c.get("name") or "").strip().lower()
        if not cn:
            continue
        k = _lcs_len(cn, n)
        if k > score:
            best, score = c, k
    if best is not None and score >= max(2, int(len(n) * 0.6)):
        return best
    return None


def _looks_like_scene_photo(path: Path) -> bool:
    """判断一张图更像「带场景的成品图」还是「定妆图」。

    定妆图四角通常是同一种浅色（白底/浅灰/透明），成品图四角则是天空、地面、
    石台各不相同的颜色。四角差异大或整体偏暗，基本可以断定抠图抠不干净。
    这里只用来给用户一句提醒，判断错了也不影响功能。
    """
    try:
        with Image.open(path) as im0:
            im = im0.convert("RGB")
        w, h = im.size
        k = max(4, min(w, h) // 20)
        boxes = [(0, 0, k, k), (w - k, 0, w, k), (0, h - k, k, h), (w - k, h - k, w, h)]
        meds = []
        for bb in boxes:
            px = list(im.crop(bb).resize((8, 8)).getdata())
            meds.append(tuple(sorted(pp[i] for pp in px)[len(px) // 2] for i in range(3)))
        diff = 0
        for i in range(len(meds)):
            for j in range(i + 1, len(meds)):
                diff = max(diff, max(abs(meds[i][c] - meds[j][c]) for c in range(3)))
        bright = sum(sum(m) / 3 for m in meds) / len(meds)
        return diff > 45 or bright < 165
    except Exception:
        return False


def pose_place(pose_name: str, shot: dict | None = None) -> dict:
    """角色在画面里的落点（x=中心横向占比, y=脚底纵向占比, h=身高占比）。
    站立占满画面是旧默认；坐/躺/蹲这类姿态如果也按 88% 高度贴底，
    会变成「坐在画面最底下、比背景还大」，像秋千这种需要坐在道具上的镜头必然对不上。
    镜头里显式写了 place 就以它为准（壁纸、精修这类需要卡点的场景用）。
    """
    if shot and isinstance(shot.get("place"), dict) and shot["place"]:
        pl = shot["place"]
        try:
            return {"x": float(pl.get("x", 0.5)), "y": float(pl.get("y", 0.9)),
                    "h": min(1.0, max(0.05, float(pl.get("h", 0.6))))}
        except (TypeError, ValueError):
            pass
    n = str(pose_name or "")
    if any(k in n for k in ("坐", "躺", "卧", "趴", "蹲", "跪")):
        # 坐姿的包围盒底边是脚（盘腿时脚在身前），不是承重点。按脚底对齐座面
        # 会让臀部浮在座面上方一截，看起来像悬空。y=0.70 让臀部落到座面上。
        return {"x": 0.50, "y": 0.70, "h": 0.38}
    return {"x": 0.60, "y": 0.97, "h": 0.88}


def compose_scene_frame(char_src: Path, bg_src: Path, out: Path,
                        w: int, h: int, place: dict | None = None) -> Path:
    """
    把角色定妆图（自动裁正面+抠白底）合成到背景图上，生成一张
    「角色站在目标场景里」的完整首帧——解决 H3 只有一个图片输入口、
    角色图与背景图无法同时进入模型的根本限制。
    输出尺寸严格为 w×h（项目比例），不会像 crop 那样裁掉角色头部。
    place 控制落点：x 中心、y 脚底、h 身高（都按画面比例），缺省为站立满屏。
    """
    pl = place if isinstance(place, dict) and place else {"x": 0.60, "y": 0.97, "h": 0.88}
    try:
        px = float(pl.get("x", 0.60)); py = float(pl.get("y", 0.97)); ph = float(pl.get("h", 0.88))
    except (TypeError, ValueError):
        px, py, ph = 0.60, 0.97, 0.88
    # 1) 多视图裁正面
    front = out.parent / f"_front_{out.stem}.png"
    use, _ = extract_single_character(char_src, front)
    # 2) 抠白底
    char = _cutout_white_bg(Image.open(use).convert("RGBA"))
    cw, ch = char.size
    # 3) 按落点高度等比缩放
    th = max(1, int(h * max(0.05, min(1.0, ph))))
    tw = max(1, int(cw * th / ch))
    if tw > w * 0.92:  # 太宽就按宽度回缩
        tw = int(w * 0.92); th = max(1, int(ch * tw / cw))
    char = char.resize((tw, th), Image.LANCZOS)
    # 4) 背景 cover 铺满目标画布
    bg = Image.open(bg_src).convert("RGB")
    bw, bh = bg.size
    sc = max(w / bw, h / bh)
    bg = bg.resize((max(1, int(bw * sc)), max(1, int(bh * sc))), Image.LANCZOS)
    bx = (bg.width - w) // 2; by = (bg.height - h) // 2
    canvas = bg.crop((bx, by, bx + w, by + h)).convert("RGBA")
    # 5) 按落点摆位置（x 为中心、y 为脚底）
    cx = int(w * px - tw / 2)
    cy = int(h * py - th)
    cx = max(0, min(cx, w - tw)); cy = max(0, min(cy, h - th))
    # 接地阴影
    sh = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse((tw * 0.15, th * 0.93, tw * 0.85, th * 0.99), fill=(0, 0, 0, 90))
    sh = sh.filter(ImageFilter.GaussianBlur(max(6, int(th * 0.02))))
    canvas.alpha_composite(sh, (cx, min(cy + int(th * 0.02), h - 1)))
    canvas.alpha_composite(char, (cx, cy))
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out)
    # 清理中间正面图
    if front.exists() and front != char_src:
        try: front.unlink()
        except OSError: pass
    return out


def multi_pose(i: int, n: int) -> dict:
    """多角色同框时的站位：横向排开、脚底略出画面下沿。

    Q 版角色宽高比约 0.65，竖屏里每人占的画面宽度 = h × 1.14，
    三个人按机身高度 0.58 排，左右两位会被画框切掉半张脸。这里按
    「合影」的思路压到 0.50–0.54，两侧略小、脚底出画，只裁到裙角不裁脸。
    多人没有道具可依，宁可挤一点也别让模型自己乱排前后关系。
    """
    if n <= 1:
        return {"x": 0.50, "y": 0.96, "h": 0.86}
    if n == 2:
        return {"x": [0.36, 0.64][i], "y": 1.015, "h": 0.56}
    if n == 3:
        # 中间那位后退半层（z=0 先画、会被两侧挡住身体），两侧在前；
        # 只压住身体不压脸——三张脸的中心间距 0.26 > 脸宽 0.22，谁的脸都不挡
        return {"x": [0.24, 0.50, 0.76][i], "y": [1.00, 0.985, 1.00][i],
                "h": [0.44, 0.46, 0.44][i], "z": 0 if i == 1 else 1}
    return {"x": round(0.20 + 0.60 * i / (n - 1), 3), "y": 1.02, "h": 0.42}


def compose_multi_cast(specs: list[dict], bg_src: Path, out: Path, w: int, h: int) -> Path:
    """多角色同框底图：每个角色单独抠白底，按各自 place 摆到同一张背景上。

    单角色走 compose_scene_frame；三个角色同框时逐个叠上去，左右顺序由调用方
    按人数算好。让模型自己在自由画布上排三个人，十次有八次会把中间那位压扁、
    把左右两位裁掉半个身子。
    """
    bg = Image.open(bg_src).convert("RGB")
    bw, bh = bg.size
    sc = max(w / bw, h / bh)
    bg = bg.resize((max(1, int(bw * sc)), max(1, int(bh * sc))), Image.LANCZOS)
    bx = (bg.width - w) // 2
    by = (bg.height - h) // 2
    canvas = bg.crop((bx, by, bx + w, by + h)).convert("RGBA")

    # 按 z 从后往前贴：中间那位先画，两侧后画压在前面，脸才不会被头发吃掉
    for i, sp in enumerate(sorted(specs, key=lambda x: x.get("z", 0))):
        src = Path(sp["src"])
        pl = sp.get("place") or {}
        try:
            px = float(pl.get("x", 0.5)); py = float(pl.get("y", 0.97)); ph = float(pl.get("h", 0.6))
        except (TypeError, ValueError):
            px, py, ph = 0.5, 0.97, 0.6
        front = out.parent / f"_front_{out.stem}_{i}.png"
        try:
            use, _ = extract_single_character(src, front)
            im = _cutout_white_bg(Image.open(use).convert("RGBA"))
        except Exception:
            continue
        cw, chh = im.size
        th = max(1, int(h * max(0.05, min(1.2, ph))))
        tw = max(1, int(cw * th / chh))
        im = im.resize((tw, th), Image.LANCZOS)
        cx = int(w * px - tw / 2)
        cy = int(h * py - th)
        sh = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        ImageDraw.Draw(sh).ellipse((tw * 0.15, th * 0.93, tw * 0.85, th * 0.99), fill=(0, 0, 0, 80))
        sh = sh.filter(ImageFilter.GaussianBlur(max(5, int(th * 0.02))))
        canvas.paste(sh, (cx, cy + int(th * 0.02)), sh)
        canvas.paste(im, (cx, cy), im)
        if front.exists() and front != src:
            try:
                front.unlink()
            except OSError:
                pass

    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out)
    return out


def build_keyframe_prompt(p: dict, shot: dict, ch: dict, anchor: str,
                          w: int, h: int, has_bg: bool,
                          cast: list[dict] | None = None) -> str:
    """把角色身份锚 + 背景 + 剧情绑成一条关键帧提示词。

    cast 传入两个以上角色时走「多角色同框」文案：逐个列身份锚，明确左右顺序，
    并强调每个角色只有一副身体——否则模型会把两位小姐的裙子缝在一个人身上。
    """
    base = compose_prompt(shot, None, p)
    team = [c for c in (cast or []) if (c.get("name") or "").strip()]
    if len(team) >= 2:
        order = "、".join((c.get("name") or "").strip() for c in team)
        head = (f"单张静态关键帧，画中一共 {len(team)} 位角色，从左到右依次是：{order}。\n")
        for c in team:
            nm = (c.get("name") or "").strip()
            an = (c.get("anchor") or "").strip()
            head += f"【{nm} 身份硬约束】{an}\n"
        head += (
            "每位角色各自只有一双手、一双腿、一副身体，站位互不重叠成一个人；"
            "同一张脸、同一发型发色、同一套服装配色，不得互换服装、不得融合成一个角色。\n"
        )
    else:
        name = (ch.get("name") or "角色").strip()
        head = (
            f"单张静态关键帧，画中只有一位角色：{name}。\n"
            f"【身份硬约束】严格按以下外貌绘制，逐项不得更改：{anchor}\n"
            f"正脸朝向镜头，头部完整无遮挡；"
            f"同一张脸、同一发型发色、同一套服装配色、同一体型，不要换人、不要换装。\n"
            f"【肢体硬约束】只有一双手、一双腿，每个肢体只出现一次；关节朝向自然，"
            f"不要多手多脚、不要重复肢体、不要出现第二个身影；坐姿时臀部实实在在压在"
            f"座面或地面上，与座面接触，不得悬空。\n"
        )
    if has_bg:
        head += (
            "【背景融合】把该角色放进本镜指定的环境：环境、光线方向、色调、地标严格按画面描述，"
            "角色与背景的光照和透视要一致，不要出现首帧里没有的建筑或道具。\n"
        )
    else:
        head += (
            "【背景】按画面描述生成环境（当前未登记背景图，场景细节靠文字，"
            "如需精确请到项目里登记背景图）。\n"
        )
    head += f"【本镜剧情】{base}\n" if base else ""
    head += f"画面比例 {w}x{h}，电影感构图，角色完整入镜，无文字无水印。"
    return head


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度：判断「坐姿 / 坐下」这种近义姿态用。"""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def pose_state(states: list[dict], pose: str) -> dict | None:
    """按镜头里的姿态文字挑状态图。

    用户写 @角色：光崽|姿态：坐姿|，上传的状态图却叫「坐下」，这是常态。
    以前只做字符串相等比较，一个字对不上就静默退回定妆图，于是明明传了坐姿图，
    关键帧和视频还是站着的。这里放宽到「完全相同 → 互相包含 → 有公共字」，取最像的那张。
    """
    pl = (pose or "").strip()
    if not pl:
        return None
    named = [(s, (s.get("name") or "").strip()) for s in states]
    for s, n in named:
        if n and n.lower() == pl.lower():
            return s
    for s, n in named:
        if n and (n.lower() in pl.lower() or pl.lower() in n.lower()):
            return s
    best, score = None, 0
    for s, n in named:
        if not n:
            continue
        k = _lcs_len(n, pl)
        if k > score:
            best, score = s, k
    return best if score >= 1 else None


def character_image_for_shot(p: dict, shot: dict, ch: dict) -> Path | None:
    """取本镜姿态对应的状态图；没有就用角色当前状态图，再没有用定妆图。
    原图直接送全能参考，不做裁剪/合成。"""
    pose = ""
    m = RE_CHAR_REF.search("\n".join([shot.get("scene") or "", shot.get("prompt") or ""]))
    if m and m.group(2):
        pose = m.group(2).strip()
    st = pose_state(ch.get("states") or [], pose) if pose else None
    if not st:
        st = next((s for s in (ch.get("states") or []) if s["id"] == ch.get("state")), None)
    rel = (st and st.get("file")) or ch.get("still")
    if rel and (pdir(p["id"]) / rel).is_file():
        return pdir(p["id"]) / rel
    return None


def omni_character_ref(p: dict, src: Path) -> Path:
    """多视图定妆拼图（三视图）直接当参考图会让模型随机挑一个朝向（常见挑到背面）。
    这里只把最左的正面视图裁出来当身份参考，不做任何背景合成；单图原样返回。"""
    try:
        with Image.open(src) as im0:
            if not _is_multi_view(im0):
                return src
    except Exception:
        return src
    out = pdir(p["id"]) / "frames" / f"omni_front_{src.stem}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_file() and out.stat().st_mtime_ns > src.stat().st_mtime_ns:
        return out
    use, cropped = extract_single_character(src, out)
    return use if cropped else src


def omni_reference_specs(p: dict, shot: dict, prm: dict | None = None) -> list[dict]:
    """原生全能参考图：角色（含多视图原图）+ 场景 + 显式参考图，最多 9 张。
    顺序就是 <Picture 1...N>，不再把角色和背景裁切拼成一张首帧。"""
    specs: list[dict] = []
    refs = shot_refs(shot)
    cands = [c for c in (p.get("characters") or [])
             if (c.get("name") or "").strip() in refs["characters"]]
    for ch in cands[:9]:
        src = character_image_for_shot(p, shot, ch)
        if not src:
            continue
        # 多视图拼图只取正面一版作身份参考，避免模型挑到背面/侧面
        src = omni_character_ref(p, src)
        # 全能参考以图片身份为主；锚点只做文字补充，空/短锚点不再阻断出片
        anchor = (ch.get("anchor") or "").strip()
        specs.append({"path": src, "role": "character",
                      "label": (ch.get("name") or "角色").strip(), "desc": anchor})

    bg_rel, bg_obj = find_background_image(p, shot)
    if bg_rel and (pdir(p["id"]) / bg_rel).is_file():
        desc = ((bg_obj or {}).get("desc") or "").strip() if bg_obj else ""
        specs.append({"path": pdir(p["id"]) / bg_rel, "role": "background",
                      "label": ((bg_obj or {}).get("name") or "场景").strip() if bg_obj else "场景",
                      "desc": desc})

    for key in ("reference_images", "ref_images"):
        for rel in shot.get(key) or []:
            rel = (rel or "").strip()
            if rel and (pdir(p["id"]) / rel).is_file():
                specs.append({"path": pdir(p["id"]) / rel, "role": "reference",
                              "label": Path(rel).stem, "desc": "额外视觉参考"})
    return specs[:9]


def omni_binding_text(specs: list[dict]) -> str:
    """把参考图顺序写成 MiniMax H3 原生 <Picture N> 绑定说明。"""
    lines = []
    for i, s in enumerate(specs, 1):
        label = s.get("label") or "参考"
        desc = (s.get("desc") or "").strip()
        if s.get("role") == "character":
            lines.append(f"<Picture {i}> is the identity reference for {label}. "
                         f"{desc} Preserve the exact face/head, hair, outfit colors, signature accessories and body proportions from this picture in every frame.")
        elif s.get("role") == "background":
            lines.append(f"<Picture {i}> is the location reference for {label}. "
                         f"{desc} Preserve the place, layout, light direction and color palette from this picture.")
        else:
            lines.append(f"<Picture {i}> is an additional visual reference: {label}. "
                         f"{desc} Use it only where it helps the shot.")
    return "\n\n".join(lines)


def attach_omni_refs(wf: dict, uploaded: list[str]) -> None:
    """把上传后的图挂到 MiniMaxH3ReferenceToVideo 的自动增长图片口。"""
    node = wf["6"]
    for i, ref in enumerate(uploaded[:9]):
        nid = str(100 + i)
        wf[nid] = {"class_type": "LoadImage", "_meta": {"title": f"全能参考图 {i + 1}"},
                   "inputs": {"image": ref}}
        node["inputs"][f"ref_images.ref_image_{i}"] = [nid, 0]


def omni_ref_records(pid: str, specs: list[dict]) -> list[dict]:
    out = []
    for i, s in enumerate(specs, 1):
        try:
            rel = str(s["path"].relative_to(pdir(pid))).replace("\\", "/")
        except ValueError:
            rel = s["path"].name
        out.append({"index": i, "role": s.get("role"), "label": s.get("label"), "file": rel})
    return out


# --------------------------------------------------------------- 工作流拼装
def wf_load(name: str) -> dict:
    return copy.deepcopy(comfy.load_workflow(CFG, name))


def wf_nodes(wf: dict, cls: str) -> list[str]:
    return [k for k, v in wf.items() if isinstance(v, dict) and v.get("class_type") == cls]


def wf_set(wf: dict, cls: str, field: str, value) -> bool:
    for k in wf_nodes(wf, cls):
        if field in wf[k].get("inputs", {}):
            wf[k]["inputs"][field] = value
            return True
    # 兜底：任何拥有该字段且未被连线的节点（例如 t2i 用 CLIPTextEncode.text）
    for v in wf.values():
        ins = v.get("inputs") or {}
        if field in ins and not isinstance(ins[field], list):
            ins[field] = value
            return True
    return False


def wf_first(wf: dict, cls: str) -> str | None:
    return next((k for k, v in wf.items() if v.get("class_type") == cls), None)


def _rewire_model(wf: dict, from_node: str, to_node: str) -> None:
    for k, v in wf.items():
        if k == to_node:
            continue
        for fld, val in list((v.get("inputs") or {}).items()):
            if fld == "model" and isinstance(val, list) and len(val) == 2 and str(val[0]) == str(from_node):
                v["inputs"][fld] = [to_node, 0]


def wf_apply_lora(wf: dict, name: str, strength: float = 1.0, low_vram: bool = False) -> bool:
    """选用 LoRA：没有 LoRA 节点就现场插一个，并把 model 链接改道。
    这样同一套工作流既能跑纯主模型，也能挂任意本地 LoRA，不用改 JSON 文件。"""
    unet = wf_first(wf, "UNETLoader")
    if not unet or not name:
        return False
    ln = wf_first(wf, "MiniMaxH3TurboLoRA")
    if ln:
        wf[ln]["inputs"].update({"lora_name": name, "strength": float(strength)})
        if "low_vram" in wf[ln]["inputs"]:
            wf[ln]["inputs"]["low_vram"] = bool(low_vram)
        return True
    nid = str(max([int(k) for k in wf if str(k).isdigit()] or [0]) + 1)
    wf[nid] = {"class_type": "MiniMaxH3TurboLoRA",
               "inputs": {"model": [unet, 0], "lora_name": name,
                          "strength": float(strength), "low_vram": bool(low_vram)}}
    _rewire_model(wf, unet, nid)
    return True


def wf_strip_lora(wf: dict) -> bool:
    """不挂 LoRA：把 LoRA 节点从链路上摘掉，model 直连主模型。"""
    ln = wf_first(wf, "MiniMaxH3TurboLoRA")
    if not ln:
        return False
    src = (wf[ln].get("inputs") or {}).get("model") or [wf_first(wf, "UNETLoader"), 0]
    _rewire_model(wf, ln, str(src[0]))
    wf.pop(ln, None)
    return True


LORA_HINTS = [
    ("fl2v_turbo", "8 步 Turbo 加速（首尾帧/接力专用）",
     "把采样压到 8 步的蒸馏 LoRA，接力、首尾帧锚定这类「起止画面都给定」的镜头最稳。"
     "纯 I2V 时动作幅度会略收，适合要一致不要花活的镜头。"),
    ("remix", "Remix 加速",
     "Remix 系列配套加速 LoRA，速度优先。角色细节弱于主模型原生，只在赶时间时用。"),
    ("h3", "H3 系列 LoRA（未登记说明）",
     "本地扫到的 H3 相关 LoRA，未内置调参经验。建议强度 0.6–0.8 先小样验证。"),
]


def lora_dirs() -> list[Path]:
    dirs = [ASSETS / "models" / "loras"]
    env = os.environ.get("H3_LORA_DIR")
    if env:
        dirs.insert(0, Path(env))
    root = CFG.get("models_root") or CFG.get("comfy_root")
    if root:
        dirs.append(Path(root) / "loras")
        dirs.append(Path(root) / "models" / "loras")
    return dirs


def lora_catalog() -> list[dict]:
    """LoRA 选项：内置「不用 LoRA」+ 本地扫到的 H3 相关文件（带用途说明）。"""
    out = [{"id": "none", "name": "", "label": "默认（不额外加载 LoRA）",
            "desc": "沿用工作流自带设置：全能参考走 Remix 主模型，I2V 接力自动带 8 步 Turbo LoRA。"
                    "身份一致性最好，拿不准就选这个。",
            "tag": "推荐"}]
    seen = set()
    for d in lora_dirs():
        try:
            files = sorted(d.glob("*.safetensors"))
        except OSError:
            continue
        for f in files:
            low = f.name.lower()
            if not (("minimax" in low) or low.startswith("h3") or "_h3_" in low):
                continue
            if f.name in seen:
                continue
            seen.add(f.name)
            label, desc = f.name, "本地 LoRA，未内置说明。"
            for kw, lab, de in LORA_HINTS:
                if kw in low:
                    label, desc = lab, de
                    break
            out.append({"id": f.name, "name": f.name, "label": label,
                        "desc": desc, "tag": "本地"})
    return out


QUALITY_OPTIONS = [
    {"id": "native", "label": "原生（项目尺寸）", "desc": "按项目画幅直接出片，速度最快，写到卡上的就是原生像素。",
     "upscale": None, "tag": "默认"},
    {"id": "1080", "label": "二采 1080p", "desc": "先按原生生成，再用 Lanczos 重采样到 1080 短边并轻度锐化。"
     "画面更清楚、上传平台更吃香，代价是多一次编码，慢十几秒。", "upscale": 1080, "tag": "更清晰"},
    {"id": "1440", "label": "二采 1440p", "desc": "同上但目标 1440 短边，适合要投大屏/裁切的片子，编码更久。",
     "upscale": 1440, "tag": "大屏"},
]

# --------------------------------------------------------------- 视频缩略帧
POSTER_LOCK = threading.Lock()
POSTER_DONE: set[str] = set()


def take_poster(pid: str, take: dict, force: bool = False) -> Path | None:
    """取 take 的封面图：存在 take 旁边（<name>_p.jpg），静态文件直接给浏览器，
    不再每次请求都拉一遍 ffmpeg——之前 20 多条 take 同时抽帧，浏览器抢不到就全显示「无封面」。"""
    rel = take.get("file") or ""
    if not rel:
        return None
    src = pdir(pid) / rel
    if not src.is_file():
        return None
    out = src.with_name(src.stem + "_p.jpg")
    if out.is_file() and not force and out.stat().st_mtime >= src.stat().st_mtime and out.stat().st_size > 0:
        return out
    args = ["-ss", "0.2", "-i", src, "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", out]
    with POSTER_LOCK:
        try:
            ff(args, timeout=90)
        except Exception:
            try:
                ff(["-i", src, "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", out], timeout=90)
            except Exception:
                return None
    return out if out.is_file() and out.stat().st_size > 0 else None


def decorate_posters(p: dict) -> None:
    """给每条 take 补 poster 字段（只标已存在的，不在这里抽帧，避免拖慢接口）。"""
    pid = p["id"]
    for s in p.get("shots") or []:
        for t in s.get("takes") or []:
            rel = t.get("file") or ""
            if not rel:
                continue
            jp = pdir(pid) / rel
            cand = jp.with_name(jp.stem + "_p.jpg")
            if cand.is_file() and cand.stat().st_size > 0:
                t["poster"] = f"/media/{pid}/takes/{cand.name}"


def prefill_posters_async(pid: str) -> None:
    """后台补齐缺失封面（每个项目一次，串行，绝不并发抢 CPU）。"""
    if pid in POSTER_DONE:
        return
    POSTER_DONE.add(pid)

    def run():
        try:
            p = pload(pid)
            for s in p.get("shots") or []:
                for t in s.get("takes") or []:
                    take_poster(pid, t)
        except Exception:
            if os.environ.get("STUDIO_DEBUG"):
                traceback.print_exc()

    threading.Thread(target=run, daemon=True).start()


def resample_take(src: Path, short_side: int) -> Path:
    """二采：把成片重采样到指定短边（Lanczos + 轻锐化），原地替换。"""
    info = probe(src)
    w, h = info["w"], info["h"]
    vf = (f"scale=-2:{short_side}:flags=lanczos,unsharp=5:5:0.45:5:5:0"
          if w >= h else f"scale:{short_side}:-2:flags=lanczos,unsharp=5:5:0.45:5:5:0")
    tmp = src.with_name(src.stem + f"_q{short_side}.mp4")
    ff(["-i", src, "-vf", vf, "-c:v", "libx264", "-crf", "16", "-preset", "medium",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", tmp], timeout=3600)
    src.unlink(missing_ok=True)
    tmp.replace(src)
    return src


def comfy_upload(path: Path) -> str:
    boundary = "----studio" + uuid.uuid4().hex
    content = Path(path).read_bytes()
    body = b""
    for key, val in (("type", "input"), ("overwrite", "true")):
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
             f"filename=\"{Path(path).name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body += content + b"\r\n" + f"--{boundary}--\r\n".encode()
    req = comfy.urllib.request.Request(
        CFG["base_url"].rstrip("/") + "/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with comfy._open(req, timeout=300) as r:
        res = json.loads(r.read().decode())
    return f"{res['subfolder']}/{res['name']}" if res.get("subfolder") else res["name"]


def comfy_submit(wf: dict) -> str:
    payload = {"prompt": wf, "client_id": CLIENT_ID}
    import urllib.error

    try:
        r = comfy.post(CFG, "/prompt", payload)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except Exception:
            raise RuntimeError(f"提交失败 HTTP {e.code}: {raw[:500]}")
        msgs = []
        for node_id, err in (data.get("node_errors") or {}).items():
            cls = err.get("class_type")
            for m in err.get("errors") or []:
                msgs.append(f"#{node_id} {cls}: {m.get('message')} {m.get('details') or ''}".strip())
        if not msgs and data.get("error"):
            msgs.append(json.dumps(data["error"], ensure_ascii=False)[:400])
        raise RuntimeError("工作流被拒绝：\n" + "\n".join(msgs or [raw[:400]]))
    return r["prompt_id"]


def comfy_fetch(files: list[dict], dest_dir: Path, stem: str) -> list[Path]:
    saved = []
    for f in files:
        q = comfy.urllib.parse.urlencode({"filename": f["filename"],
                                          "subfolder": f.get("subfolder", ""),
                                          "type": f.get("type", "output")})
        url = CFG["base_url"].rstrip("/") + "/view?" + q
        ext = Path(f["filename"]).suffix or ".mp4"
        dest = dest_dir / f"{stem}{ext}"
        with comfy._open(url, timeout=900) as r, open(dest, "wb") as fh:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
        saved.append(dest)
    return saved


# ------------------------------------------------------------------ 任务队列
JOBS: dict[str, dict] = {}
JORDER: list[str] = []
JQ: "queue.Queue[str]" = queue.Queue()
JLOCK = threading.RLock()


GEN_KINDS = {"take", "keyframe", "still", "repair_window", "repair_tail", "repair_fresh"}
# 重复提交同一镜头时，新任务顶掉还没开跑的旧任务：
# 连点「生成」不该排出好几条一样的活，也不该让新片排在旧活后面干等。
DEDUP_KINDS = GEN_KINDS | {"final"}


def cancel_project_jobs(pid: str) -> int:
    """删画布前先把它名下的任务停掉。

    不这么做的话，worker 手里那条还在跑，出片后会往已经删掉的目录写 take，
    报一串 ENOENT；更糟的是重试逻辑可能把「目录没了」当成渲染失败反复重排。
    排队中的直接摘掉并退配额，正在跑的打个 cancel 标记让渲染循环自己收尾。
    """
    n = 0
    with JLOCK:
        for j in JOBS.values():
            if (j.get("project") or "") != pid:
                continue
            if j.get("status") not in ("queued", "running"):
                continue
            j["cancel"] = True
            n += 1
            if j.get("status") == "queued":
                j["status"] = "canceled"
                j["phase"] = "画布已删除"
                j["ended"] = now_s()
                refund_quota(j.get("owner") or "", 1)
        if n:
            _QSTAT["v"] = None
    return n



def job_slot(kind: str, pid: str, params: dict) -> tuple:
    """同一个槽位 = 同一件事。只有槽位相同的排队任务才会被顶替。"""
    if kind == "final":
        return (kind, pid, "", "")
    who = (params.get("shot") or params.get("character") or params.get("char") or "")
    return (kind, pid, str(who), str(params.get("take") or ""))


def job_new(kind: str, title: str, pid: str, params: dict, est: float = 300,
            user: str = "") -> dict:
    # 真正吃显存的生成任务扣一次配额（合成成片 / 导出只跑 ffmpeg，不扣）
    if kind in GEN_KINDS and user:
        consume_quota(user)
    j = {"id": uid("j", 8), "kind": kind, "title": title, "project": pid, "params": params,
         "owner": user, "status": "queued", "progress": 0, "phase": "排队中",
         "error": "", "result": None,
         "created": now_s(), "started": None, "ended": None, "elapsed": 0,
         "est": est, "prompt_id": None, "superseded": 0}
    superseded: list[dict] = []
    with JLOCK:
        if kind in DEDUP_KINDS:
            slot = job_slot(kind, pid, params)
            for oid in JORDER:
                o = JOBS.get(oid)
                if not o or o.get("status") != "queued":
                    continue
                if job_slot(o.get("kind") or "", o.get("project") or "",
                            o.get("params") or {}) != slot:
                    continue
                o["cancel"] = True
                o["status"] = "canceled"
                o["phase"] = "已被同一镜的新任务顶替"
                o["ended"] = now_s()
                o["superseded_by"] = j["id"]
                superseded.append(o)
        j["superseded"] = len(superseded)
        JOBS[j["id"]] = j
        JORDER.append(j["id"])
        del JORDER[:-200]
        _QSTAT["v"] = None
    # 被顶掉的任务一次都没跑，扣掉的次数退回去
    for o in superseded:
        refund_quota(o.get("owner") or "", 1)
    JQ.put(j["id"])
    return j


_QSTAT = {"t": 0.0, "v": None}


def _job_remaining(j: dict) -> float:
    """单个任务还要跑多久：有真实进度就按速度外推，没有就退回估算。"""
    est = float(j.get("est") or 300)
    el = float(j.get("elapsed") or 0)
    pr = float(j.get("progress") or 0)
    if pr > 3:
        return max(5.0, el * (100.0 - pr) / pr)
    return max(10.0, est - el)


def queue_stats(fresh: bool = False) -> dict:
    """全局排队快照：谁是正在跑的，后面每个人前面还压着几个任务、大概等多久。"""
    now = time.time()
    if not fresh and _QSTAT["v"] is not None and now - _QSTAT["t"] < 0.4:
        return _QSTAT["v"]
    with JLOCK:
        ordered = [dict(JOBS[i]) for i in JORDER
                   if i in JOBS and JOBS[i].get("status") in ("running", "queued")]
    # JORDER 就是提交顺序，天然 FIFO；正在跑的那条必定在最前面
    live = [j for j in ordered if j.get("status") == "running"] + \
           [j for j in ordered if j.get("status") == "queued"]
    items: list[dict] = []
    acc = 0.0
    for i, j in enumerate(live):
        running = j.get("status") == "running"
        items.append({
            "id": j["id"], "title": j.get("title") or "", "kind": j.get("kind"),
            "owner": j.get("owner") or "", "project": j.get("project") or "",
            "status": j.get("status"),
            "progress": round(float(j.get("progress") or 0), 1),
            "phase": j.get("phase") or "",
            "pos": 0 if running else i + 1,    # 0 = 正在跑，1 = 下一个
            "ahead": 0 if running else i,      # 前面还有几个任务
            "eta_sec": int(round(0 if running else acc)),
            "est": int(round(float(j.get("est") or 300))),
        })
        acc += _job_remaining(j) if running else float(j.get("est") or 300)
    out = {
        "items": items,
        "running": [x for x in items if x["status"] == "running"],
        "queued": [x for x in items if x["status"] == "queued"],
        "depth": sum(1 for x in items if x["status"] == "queued"),
        "wait_sec": int(round(acc)),   # 现在再提交一个任务，大概多久能开始
        "busy": bool(items),
        "ts": int(now),
    }
    _QSTAT.update(t=now, v=out)
    return out


def me_queue_view(user: str) -> dict:
    """当前用户的排队视图：我在第几位、前面几个、还要等多久。"""
    q = queue_stats(fresh=True)
    mine = [x for x in q["items"] if x["owner"] == user]
    if not mine:
        return {"ahead": 0, "pos": 0, "eta_sec": q["wait_sec"], "mine": None,
                "depth": q["depth"], "wait_sec": q["wait_sec"]}
    first = mine[0]
    return {"ahead": first["ahead"], "pos": first["pos"], "eta_sec": first["eta_sec"],
            "mine": first, "depth": q["depth"], "wait_sec": q["wait_sec"]}


def job_view(j: dict, qmap: dict | None = None) -> dict:
    v = {k: j.get(k) for k in ("id", "kind", "title", "project", "status", "progress",
                               "phase", "error", "result", "created", "started", "ended",
                               "elapsed", "est", "prompt_id", "owner", "superseded")}
    if j.get("status") in ("queued", "running"):
        if qmap is None:
            qmap = {x["id"]: x for x in queue_stats()["items"]}
        q = qmap.get(j.get("id"))
        if q:
            v["pos"] = q["pos"]
            v["ahead"] = q["ahead"]
            v["eta_sec"] = q["eta_sec"]
            if j.get("status") == "queued":
                v["phase"] = queue_phrase(q)
    return v


def queue_phrase(q: dict) -> str:
    """给用户看的排队文案：前面还有几个任务、大约等多久。"""
    ahead = int(q.get("ahead") or 0)
    eta = int(q.get("eta_sec") or 0)
    if ahead <= 0:
        return "下一个就跑"
    return f"排队第 {int(q.get('pos') or ahead)} 位 · 前方 {ahead} 个任务 · 约 {human_wait(eta)}"


def human_wait(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分"
    return f"{sec // 3600} 小时 {sec % 3600 // 60} 分"


def job_patch(jid: str, **kw) -> None:
    with JLOCK:
        JOBS.get(jid, {}).update(kw)
        # 状态/进度变化会让别人前面的位次也变，直接让缓存过期
        if {"status", "progress", "elapsed", "est"} & set(kw):
            _QSTAT["v"] = None


def job_wait(job: dict, pid: str) -> dict:
    """等 ComfyUI 出结果，期间持续刷新真实进度。"""
    t0 = time.time()
    est = max(60.0, float(job.get("est") or 300))
    miss = 0
    while True:
        if job.get("cancel"):
            try:
                comfy.post(CFG, "/interrupt", {})
            except Exception:
                pass
            raise RuntimeError("已取消")
        try:
            hist = comfy.get(CFG, f"/history/{pid}", timeout=20)
            miss = 0
        except Exception:
            hist = {}
            miss += 1
            if miss >= 15:
                raise RuntimeError("渲染服务断开，任务状态未知（重启服务后可重跑）")
        if pid in hist:
            st = (hist[pid].get("status") or {}).get("status_str")
            if st == "error":
                msgs = []
                for m in (hist[pid].get("status") or {}).get("messages") or []:
                    if m and m[0] == "execution_error":
                        msgs.append(str(m[1].get("exception_message"))[:400])
                raise RuntimeError("渲染报错：" + (" / ".join(msgs) or "见 ComfyUI 日志"))
            return hist[pid]

        snap = MONITOR.snapshot(pid) if MONITOR else None
        el = time.time() - t0
        if snap and snap.get("max"):
            p = 100.0 * float(snap.get("value") or 0) / float(snap["max"])
            job_patch(job["id"], progress=min(96, 4 + p * 0.9), phase=f"采样 {snap.get('value')}/{snap['max']}")
        elif snap and snap.get("phase"):
            job_patch(job["id"], progress=max(job["progress"], min(96, el / est * 92)),
                      phase=snap["phase"])
        else:
            job_patch(job["id"], progress=min(95, el / est * 90),
                      phase=f"渲染中 {int(el)}s（估算 {int(est)}s）")
        job_patch(job["id"], elapsed=round(el, 1))
        if el > 3600:
            raise RuntimeError("等待超时（1 小时），任务可能仍占着 GPU，可在产线面板中断")
        time.sleep(1.5)


class RelayYield(Exception):
    """本镜要等上一镜出片：任务让回队尾，别把它当失败。"""


RELAY_WAIT_MAX = 2700.0     # 一条任务最多为接力等 45 分钟（够跑 6~8 条镜头）
RELAY_MAX_YIELD = 200       # 纯兜底：正常靠上面的时间上限收尾，这个只防极端死循环


def prev_shot_of(p: dict, sid: str) -> dict | None:
    """接力永远接「分镜列表里的前一镜」，不是按时间或名字猜。"""
    ids = [s.get("id") for s in (p.get("shots") or [])]
    if sid not in ids:
        return None
    i = ids.index(sid)
    return p["shots"][i - 1] if i > 0 else None


def shot_best_take(shot: dict) -> dict | None:
    """这一镜「现在能拿出来用」的那条 take：优先采用中的，否则最后一条。"""
    ts = shot.get("takes") or []
    if not ts:
        return None
    return next((t for t in ts if t.get("id") == shot.get("active_take")), None) or ts[-1]


def grab_last_frame(pid: str, shot: dict, prefix: str) -> str:
    """抽某镜成片的最后一帧，返回相对工程目录的路径。"""
    name = shot.get("title") or "上一镜"
    tk = shot_best_take(shot)
    if not tk:
        raise RuntimeError(f"「{name}」还没有成片")
    src = pdir(pid) / (tk.get("file") or "")
    if not src.is_file():
        raise RuntimeError(f"「{name}」的成片文件找不到了，先重新生成它")
    info = probe(src)
    out = pdir(pid) / "frames" / f"{prefix}_{tk['id']}.png"
    ff_frame(src, max(0.0, float(info["dur"]) - 1.0 / FPS), out)
    return str(out.relative_to(pdir(pid))).replace("\\", "/")


def live_video_job(pid: str, sid: str) -> dict | None:
    """这一镜还有没有在排队/在跑的视频任务（用来判断「它到底会不会出片」）。"""
    with JLOCK:
        for jid in list(JORDER):
            j = JOBS.get(jid)
            if not j or j.get("status") not in ("queued", "running"):
                continue
            prm = j.get("params") or {}
            if (j.get("project") or "") != pid or prm.get("shot") != sid:
                continue
            if str(j.get("kind") or "").startswith(("take", "repair_")):
                return j
    return None


def clear_relay(shot: dict) -> None:
    """用户自己给了首帧（关键帧/上传/资产库投放）时，接力意图作废。"""
    shot.pop("relay", None)


def relay_prepare(p: dict, pid: str, shot: dict, job: dict) -> None:
    """把「接上一镜末帧」落实成本镜的 first_frame。

    剧本阶段点接力时，上一镜大概率还在排队或者压根还没开始。这条意图先记在
    shot["relay"] 上，等任务真正轮到再兑现：
      · 上一镜已有成片     → 抽末帧当首帧，照常往下跑；
      · 上一镜还在排队     → 抛 RelayYield 让回队尾，等它先跑（队列是串行的，
                             死等只会两个任务互相等死）；
      · 上一镜根本没任务   → 说清楚该先做什么，而不是让用户干等 45 分钟。
    """
    relay = shot.get("relay") or {}
    if not relay:
        return
    ff = (shot.get("first_frame") or "").strip()
    if ff and (pdir(pid) / ff).is_file():
        clear_relay(shot)
        psave(p)
        return
    prev = prev_shot_of(p, shot.get("id"))
    if not prev:
        clear_relay(shot)
        psave(p)
        raise RuntimeError("这是第一镜，前面没有可接力的画面：直接生成，或先给它一个首帧")
    prev_name = prev.get("title") or "上一镜"

    if shot_best_take(prev):
        rel = grab_last_frame(pid, prev, f"relay_{shot['id']}")
        shot["first_frame"] = rel
        clear_relay(shot)
        psave(p)
        # 记在参数上：本次就是「接上一镜末帧」，全能参考要让位给这张首帧
        job.setdefault("params", {})["relay_frame"] = rel
        job_patch(job["id"], phase=f"已接「{prev_name}」末帧", progress=2)
        return

    live = live_video_job(pid, prev.get("id"))
    if not live:
        # 上一镜可能刚跑完（而且失败了），也可能压根没排过。把最近一次的结果带出来：
        # 只说「没有成片」用户根本不知道该修什么。
        why = ""
        with JLOCK:
            cand = [j for j in JOBS.values()
                    if (j.get("project") or "") == pid
                    and (j.get("params") or {}).get("shot") == prev.get("id")
                    and j.get("status") in ("error", "canceled")]
        if cand:
            last = max(cand, key=lambda j: j.get("created") or "")
            if last.get("status") == "error" and last.get("error"):
                why = f"（它上一次生成失败：{str(last['error']).splitlines()[0][:120]}）"
            elif last.get("status") == "canceled":
                why = "（它上一次生成被取消了）"
        raise RuntimeError(
            f"「{prev_name}」还没有成片，也没有在排队{why}：先给上一镜点一次生成，"
            "或者本镜改用关键帧 / 上传首帧。")

    # 按「等了多久」兜底，不按让位次数：一条镜头要跑两三分钟，
    # 用次数兜底会在上一镜刚开跑时就报「等太久」。
    tries = int(job.get("relay_tries") or 0) + 1
    job["relay_tries"] = tries
    since = float(job.get("relay_since") or time.time())
    job["relay_since"] = since
    waited = time.time() - since
    if waited > RELAY_WAIT_MAX or tries > RELAY_MAX_YIELD:
        raise RuntimeError(
            f"等「{prev_name}」出片等了 {int(waited // 60)} 分钟还没等到："
            "先确认上一镜能正常生成，再回来点本镜。")
    raise RelayYield(
        f"等「{prev_name}」出片，先让出任务位（第 {tries} 次，已等 {int(waited)} 秒）")


def relay_gen_note(p: dict, pid: str, shot: dict, user: str = "") -> str:
    """点「生成」时先处理末帧接力，返回一句要告诉用户的话（不需要说明时为空）。

    上一镜还没出片、也没排队时，顺手把它排上：否则本镜等的是一个永远不会来的东西。
    """
    prev = prev_shot_of(p, shot.get("id"))
    if not prev or not (shot.get("relay") or {}).get("from") or shot_best_take(prev):
        return ""
    pname = prev.get("title") or "上一镜"
    if live_video_job(pid, prev["id"]):
        return f"上一镜「{pname}」出片后，本镜自动接它的末帧生成"
    job_new("take", f"{p['name']} · {pname}", pid, {"shot": prev["id"]},
            est=300, user=user)
    return f"上一镜「{pname}」还没出片，已先把它排上；它出来后本镜自动接末帧生成"


def run_shot_job(job: dict, kind: str) -> None:
    """kind: take / repair_window / repair_tail / repair_fresh"""
    prm = job["params"]
    pid, sid = job["project"], prm["shot"]
    p = pload(pid)
    shot = find_shot(p, sid)

    # 末帧接力：剧本阶段就点了「接力」时上一镜常常还没出片。以前这里直接报
    # 「上一镜还没有成片」，用户只能盯着屏幕等它跑完再点一次。现在接力意图
    # 记在 shot["relay"] 上，轮到这条任务时再兑现（详见 relay_prepare）。
    if kind in ("take", "repair_window", "repair_tail", "repair_fresh"):
        relay_prepare(p, pid, shot, job)

    if not comfy.server_alive(CFG):
        job_patch(job["id"], phase="启动渲染服务…", progress=2)
        if not comfy.start_server(CFG, wait=420, quiet=True):
            raise RuntimeError("ComfyUI 起不来，检查 config.json 的 comfy_root")

    t0 = time.time()
    dur = float(prm.get("duration") or shot.get("duration") or 5)

    # 原生全能参考优先：角色图、背景图各自作为独立参考图，不再裁剪合成首帧。
    # 只有修窗口/接力需要精确起点时，才沿用原来的抽帧 + I2V。
    omni_specs: list[dict] = []
    omni_uploaded: list[str] = []
    omni_mode = kind not in ("repair_window", "repair_tail") and \
        prm.get("use_omni_ref", not (shot.get("first_frame") or "").strip())
    if prm.get("relay_frame"):
        # 接力帧就是这一镜的构图依据，不能被「全能参考」顶掉（顶掉就等于没接上）
        omni_mode = False
    if omni_mode:
        omni_specs = omni_reference_specs(p, shot, prm)

    # 手写的「完整提示词」优先级最高：它含用户改过的风格/锚点文本，
    # 此时不能再叠加自动注入，否则用户改了等于没改。
    override = (shot.get("final_prompt") or "").strip()
    if override and prm.get("use_final_prompt", True):
        prompt = override
        if prm.get("fix_note"):
            prompt = prompt.rstrip() + "\n\n修正要求：" + str(prm["fix_note"]).strip()
    else:
        prompt = compose_prompt(shot, prm.get("prompt"), p)
        if not prompt.strip():
            raise RuntimeError("提示词为空：先在分镜里写画面/音轨，或直接填提示词")
        if prm.get("fix_note"):
            prompt = prompt.rstrip() + "\n\n修正要求：" + str(prm["fix_note"]).strip()
        if p.get("style") and prm.get("inject_style", True):
            prompt = f"整体风格：{p['style'].strip()}。\n\n{prompt}"
        ac = active_character(p)
        # 全能参考模式身份由参考图锁定，锚点只是文字补充；只有退回 I2V/首帧模式才强制锚点。
        if not omni_specs and ac and (ac.get("anchor") or "").strip() \
                and len((ac.get("anchor") or "").strip()) < 30:
            raise RuntimeError(
                f"主角「{ac.get('name')}」的外貌锚点不足 30 字，视频会身份放飞。"
                "先到「角色」页把 anchor 写满 80 字以上再生成。"
            )
        # 镜头自己点了 @角色：时，身份信息已经由 resolve_tokens 内联在画面描述里，
        # 这里不再追加「主要角色」锚点。旧逻辑无条件注入列表第一位（永远是主角），
        # 于是拍克劳德的单人镜会被写成主角：开头几帧还是克劳德，后半段整个人被换掉。
        cast = shot_refs(shot)["characters"]
        # 空镜（分镜里写了「没有任何人物」）不要注入主角锚点：
        # 一注入，模型就老老实实画一个人进来，桌面空镜变成角色特写。
        empty_scene = bool(RE_EMPTY_SCENE.search(shot.get("scene") or ""))
        ca = "" if (cast or empty_scene) else character_anchor_text(p)
        if ca and prm.get("inject_character", True):
            prompt = f"{ca}\n\n{prompt}"

    # H3 无独立负向通道：把「负向：...」整段剥离，避免反向许愿（写「不要人脸」反而催出人脸）
    prompt, stripped_neg = strip_negative_block(prompt)

    src_take = None
    frame_path = None
    t1 = t2 = 0.0
    if kind in ("repair_window", "repair_tail"):
        src_take = next((t for t in shot["takes"] if t["id"] == prm.get("take")), None) \
            or next((t for t in shot["takes"] if t["id"] == shot.get("active_take")), None)
        if not src_take:
            raise RuntimeError("这段镜头还没有可用成片，先整段生成一版")
        src_file = pdir(pid) / src_take["file"]
        info = probe(src_file)
        total = info["dur"]
        t1 = max(0.0, min(float(prm.get("t1") or 0), total - 0.2))
        t2 = total if kind == "repair_tail" else max(t1 + 0.3, min(float(prm.get("t2") or total), total))
        dur = max(0.5, t2 - t1)
        job_patch(job["id"], phase=f"抽取 {t1:.2f}s 帧作为起点")
        frame_path = ff_frame(src_file, t1, pdir(pid) / "frames" / f"{sid}_{uid('f', 4)}.png")

    # 种子的语义（跟 API.md 一致）：请求带了就用请求的，没带就新随机。
    # 以前这里会退回 shot["seed"]，于是「重跑」不传种子时永远得到逐像素相同的同一段视频，
    # 用户点了半天以为按钮坏了。只有「局部重绘」例外：那是在原片上补一段，
    # 沿用原种子接缝才接得上。想保住构图就显式传上次的种子（前端弹窗有「填入上次种子」）。
    seed = prm.get("seed")
    if seed is None and kind in ("repair_window", "repair_tail"):
        seed = shot.get("seed")
    if seed is None:
        seed = random.randint(1, 2 ** 31 - 1)

    w = int(prm.get("width") or shot.get("width") or p.get("width") or 768)
    h = int(prm.get("height") or shot.get("height") or p.get("height") or 1344)
    frames = comfy.snap_frames(dur)

    # 原生全能参考优先（omni_specs 已在提示词组装前算好）：角色图/背景图各自独立送进模型。
    omni_uploaded: list[str] = []

    if omni_specs:
        job_patch(job["id"], phase=f"原生全能参考：{len(omni_specs)} 张图", progress=3)
        bind = omni_binding_text(omni_specs)
        if override:
            # 手写完整提示词：原文一字不改，只在其后追加图片绑定段，
            # 否则模型不知道该把哪张图当身份、哪张当场景。
            prompt = prompt.rstrip() + "\n\n" + bind
        else:
            prompt = bind + "\n\n" + prompt
        frame_path = None
        frame_kind = "omni_ref"
    else:
        # I2VA：这一镜已经有首帧图，图就是唯一构图依据。下面文字里的场景描述只作补充，
        # 不能再让模型按文字重排——否则它会把人从坐姿改回站姿、放大或挪位（悬空/多腿的来源）。
        _ff = (shot.get("first_frame") or "").strip()
        if _ff and prm.get("use_first_frame", True) and (pdir(pid) / _ff).is_file():
            prompt = ("以参考首帧为唯一构图依据：人物、姿势、大小、在画面中的位置、服装、"
                      "场景布局全部与首帧保持一致，镜头固定不动、不推近不拉远、不变焦。"
                      "只在首帧基础上做以下描述的小幅动作，不要重排构图、不要换姿势。\n\n" + prompt)
        # 首帧智能决策：有人物镜优先角色正面图，纯背景镜用场景图。
        refs = shot_refs(shot)
        if frame_path is None:
            import hashlib as _hl
            frames_dir = pdir(pid) / "frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            frame_kind = None

            def prep(src: Path, tag: str) -> Path:
                key = _hl.md5(f"{src}_{src.stat().st_mtime_ns}_{w}x{h}".encode()).hexdigest()[:10]
                dst = frames_dir / f"{sid}_{tag}_{key}.png"
                ff(["-i", str(src), "-vf",
                    f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}",
                    "-frames:v", "1", "-y", str(dst)])
                return dst

            def _prep_contain(src: Path, tw: int, th: int, dst: Path) -> Path:
                """等比缩放整图塞进画布（不裁切），两侧补深色模糊底——避免竖版角色被 crop 掉头。"""
                with Image.open(src) as im0:
                    im = im0.convert("RGB")
                iw, ih = im.size
                sc = min(tw / iw, th / ih)
                nw, nh = max(1, int(iw * sc)), max(1, int(ih * sc))
                im = im.resize((nw, nh), Image.LANCZOS)
                canvas = Image.new("RGB", (tw, th), (24, 26, 30))
                bg = im.resize((tw, th), Image.LANCZOS).filter(ImageFilter.GaussianBlur(18))
                canvas.paste(bg, (0, 0))
                canvas.paste(im, ((tw - nw) // 2, (th - nh) // 2))
                dst.parent.mkdir(parents=True, exist_ok=True)
                canvas.save(dst)
                return dst

            # ⓪ 本镜显式首帧（关键帧 / 手动上传 / 末帧接力）：用户点过「关键帧」就得从它起手，
            #    不能被下面的「角色+场景自动合成」顶掉，否则关键帧白生成。
            if frame_path is None and prm.get("use_first_frame", True):
                ff_ref = (shot.get("first_frame") or "").strip()
                if ff_ref and (pdir(pid) / ff_ref).is_file():
                    job_patch(job["id"], phase="用本镜首帧起手", progress=3)
                    frame_path = prep(pdir(pid) / ff_ref, "manual")
                    frame_kind = "manual"

            # ① 人物镜：token 点名的角色优先（仅全能参考不可用时才做裁剪合成兜底）
            ch = None
            cands = [] if frame_path is not None else [
                c for c in (p.get("characters") or []) if (c.get("name") or "").strip() in refs["characters"]]
            if cands:
                ch = cands[0]
                img = character_image_for_shot(p, shot, ch)
                if img:
                    src = img
                    bg_rel, _ = find_background_image(p, shot)
                    bg_path = pdir(pid) / bg_rel if bg_rel and (pdir(pid) / bg_rel).is_file() else None
                    composed = False
                    if bg_path and prm.get("compose_scene", True):
                        try:
                            job_patch(job["id"], phase="合成角色+场景首帧…", progress=3)
                            key = _hl.md5(f"{src}_{bg_path}_{src.stat().st_mtime_ns}_{bg_path.stat().st_mtime_ns}_{w}x{h}".encode()).hexdigest()[:10]
                            dst = frames_dir / f"{sid}_scene_{key}.png"
                            compose_scene_frame(src, bg_path, dst, w, h)
                            frame_path = dst
                            frame_kind = "composed"
                            composed = True
                            job_patch(job["id"], phase="首帧=角色+场景合成图", progress=3)
                        except Exception as e:
                            job_patch(job["id"], phase=f"合成失败，退回角色图：{str(e)[:40]}", progress=3)
                    if not composed:
                        key = _hl.md5(f"{src}_{src.stat().st_mtime_ns}".encode()).hexdigest()[:8]
                        front = frames_dir / f"{sid}_front_{key}.png"
                        use, cropped = extract_single_character(src, front)
                        job_patch(job["id"], phase="用角色图作首帧" + ("（多视图已自动裁正面）" if cropped else ""), progress=3)
                        frame_path = _prep_contain(use, w, h, frames_dir / f"{sid}_char_{key}.png")
                        frame_kind = "char"

            # ② 纯背景镜
            if frame_path is None:
                bg_rel, bg_obj = find_background_image(p, shot)
                if bg_rel and (pdir(pid) / bg_rel).is_file() and prm.get("use_background_frame", True):
                    job_patch(job["id"], phase="用背景图作首帧", progress=3)
                    frame_path = prep(pdir(pid) / bg_rel, "bg")
                    frame_kind = "bg"

            # ③ 兜底：显式首帧
            if frame_path is None and prm.get("use_first_frame", True):
                ff_ref = (shot.get("first_frame") or "").strip()
                if ff_ref and (pdir(pid) / ff_ref).is_file():
                    job_patch(job["id"], phase="用手动指定的首帧", progress=3)
                    frame_path = prep(pdir(pid) / ff_ref, "manual")
                    frame_kind = "manual"

            if frame_path is not None:
                job_patch(job["id"], phase=f"首帧就绪（{frame_kind}）", progress=4)
        else:
            frame_kind = None  # repair 抽帧 / 接力，调用方已决定

        if frame_kind == "composed":
            prompt = ("首帧是把指定角色放进指定场景的合成图，两者都要严格延续："
                      "角色的脸、发型发色、耳机面饰、斗篷配色、体型与首帧完全一致，不要换人换装；"
                      "场景的地点、光线方向、色调与首帧一致。\n\n" + prompt)
        elif frame_kind == "char":
            prompt = ("画面中的角色必须与首帧完全一致：同一张脸、同一发型、同一套服装、同一体型，"
                      "不要换人、不要换装、不要改变配色。\n\n" + prompt)
        elif frame_kind == "bg":
            prompt = ("画面环境必须与首帧完全一致：同一地点、同一布局、同一光线方向、同一色调，"
                      "不要替换场景、不要添加首帧里没有的建筑或道具。\n\n" + prompt)

    if omni_specs:
        wf = wf_load("h3_omni_ref.json")
        cond_cls = "MiniMaxH3ReferenceToVideo"
        wf_set(wf, cond_cls, "ref_image_size", prm.get("ref_image_size") or "match")
    else:
        wf = wf_load("h3_i2v.json" if frame_path else "h3_t2v.json")
        cond_cls = "MiniMaxH3ImageToVideo"
    wf_set(wf, cond_cls, "prompt", prompt)
    wf_set(wf, cond_cls, "width", w)
    wf_set(wf, cond_cls, "height", h)
    wf_set(wf, cond_cls, "length", frames)
    wf_set(wf, "RandomNoise", "noise_seed", int(seed))
    wf_set(wf, "BasicScheduler", "steps", int(prm.get("steps") or 8))
    # LoRA：none/空 = 摘掉 LoRA 直连主模型；指定名字 = 现场插节点并改道
    lora_pick = (prm.get("lora") or "").strip()
    if lora_pick and lora_pick not in ("none", "off", "no"):
        wf_apply_lora(wf, lora_pick, float(prm.get("lora_strength") or 1.0),
                      bool(prm.get("low_vram")))
    elif lora_pick in ("none", "off", "no"):
        # 「默认」= 不动工作流自带设置：全能参考走 Remix 主模型，
        # I2V/接力自带 8 步 Turbo LoRA（那步是主模型跑得动的必要条件，摘了反而崩）
        pass
    elif prm.get("lora_strength"):
        wf_set(wf, "MiniMaxH3TurboLoRA", "strength", float(prm["lora_strength"]))
    if prm.get("low_vram"):
        wf_set(wf, "MiniMaxH3TurboLoRA", "low_vram", True)
    take_id = uid("t", 6)
    wf_set(wf, "SaveVideo", "filename_prefix", f"studio/{pid}/{sid}_{take_id}")

    if omni_specs:
        job_patch(job["id"], phase="上传全能参考图", progress=4)
        for spec in omni_specs:
            omni_uploaded.append(comfy_upload(spec["path"]))
        attach_omni_refs(wf, omni_uploaded)
    elif frame_path:
        job_patch(job["id"], phase="上传首帧", progress=4)
        ref = comfy_upload(Path(frame_path))
        wf_set(wf, "LoadImage", "image", ref)

    # 耗时估算：24GB 卡 768x1344 5s ≈ 4min；全能参考多图编码更慢，加一点余量
    px = (w * h) / float(768 * 1344)
    base = 95 if omni_specs else 60
    scale = 230 if omni_specs else 190
    est = base + scale * px * max(0.4, dur / 5.0)
    job_patch(job["id"], est=est, phase="提交工作流", progress=6)

    prompt_id = comfy_submit(wf)
    job_patch(job["id"], prompt_id=prompt_id, phase="渲染中")
    hist = job_wait(job, prompt_id)

    files = [f for f in comfy.collect_outputs(hist) if str(f.get("filename", "")).lower().endswith((".mp4", ".webm", ".mov"))]
    if not files:
        raise RuntimeError("工作流没有输出视频（检查 SaveVideo 节点）")
    job_patch(job["id"], phase="回传成片", progress=97)
    got = comfy_fetch(files[:1], pdir(pid) / "takes", f"{sid}_{take_id}")

    take_file = got[0]
    note = prm.get("note") or {"take": "整段生成", "repair_fresh": "换种子重跑",
                               "repair_window": f"窗口 {t1:.2f}-{t2:.2f}s 重绘",
                               "repair_tail": f"从 {t1:.2f}s 接力重绘"}.get(kind, kind)

    if kind in ("repair_window", "repair_tail"):
        job_patch(job["id"], phase="拼接：窗口外保留原片", progress=98)
        merged = pdir(pid) / "takes" / f"{sid}_{take_id}_merged.mp4"
        info = ff_splice_window(pdir(pid) / src_take["file"], take_file, merged,
                                t1, t2, keep_audio=bool(prm.get("keep_audio")))
        take_file.unlink(missing_ok=True)
        take_file = merged.replace(pdir(pid) / "takes" / f"{sid}_{take_id}.mp4")
        note += "（原声保留）" if prm.get("keep_audio") else "（音画同换）"

    pinfo = probe(take_file)
    # 二采：重采样到 1080 / 1440 短边。失败就保留原生，不耽误出片。
    up_target = None
    q_pick = (prm.get("quality") or "native").strip()
    for q in QUALITY_OPTIONS:
        if q["id"] == q_pick and q["upscale"]:
            up_target = int(q["upscale"])
    if up_target and min(pinfo["w"], pinfo["h"]) < up_target:
        # 判据用「短边」：1080p 指的是短边 1080。以前用长边比，横屏 1344×768
        # 的长边 1344 已经超过 1080×1.15，于是勾了「二采 1080p」也一声不响地跳过，
        # 用户拿到的还是 768 高的原生片，白以为更清楚了。
        try:
            job_patch(job["id"], phase=f"二采 {up_target}p 重采样…", progress=99)
            take_file = resample_take(take_file, up_target)
            pinfo = probe(take_file)
        except Exception as e:
            job_patch(job["id"], phase=f"二采失败，保留原生：{str(e)[:40]}", progress=99)
            up_target = None

    rec = {"id": take_id, "file": f"takes/{take_file.name}", "created": now_s(),
           "seed": int(seed), "prompt": prompt, "dur": pinfo["dur"],
           "w": pinfo["w"], "h": pinfo["h"], "kind": kind, "note": note,
           "prompt_id": prompt_id, "elapsed": round(time.time() - t0, 1),
           "quality": f"{up_target}p" if up_target else "native",
           "lora": lora_pick or None,
           "first_frame": str(Path(frame_path).relative_to(pdir(pid))).replace("\\", "/") if frame_path else None,
           "frame_kind": frame_kind, "neg_stripped": stripped_neg or None,
           "omni_refs": omni_ref_records(pid, omni_specs) if omni_specs else None}
    # 顺手把封面抽好，前端列表直接吃静态图
    post = take_poster(pid, rec)
    if post:
        rec["poster"] = f"/media/{pid}/takes/{post.name}"

    p = pload(pid)
    shot = find_shot(p, sid)
    shot["takes"].append(rec)
    # 新生成出来的这一条直接采用：用户点「生成/重跑」的目的就是把它换上去，
    # 停在候选列表里会让「合成了却还是旧画面」——改了参数重跑却看不到变化。
    # 旧版本仍留在 takes 里，修片页随时能切回去。
    shot["active_take"] = rec["id"]
    shot["status"] = "ready"
    shot["seed"] = int(seed)
    if kind in ("repair_window", "repair_tail") and src_take:
        shot["note"] = f"在 {src_take['id']} 上做了{note}"
    psave(p)
    job_patch(job["id"], result={"take": rec, "shot": sid}, progress=100, phase="完成")


def run_still_job(job: dict) -> None:
    prm = job["params"]
    pid, cid = job["project"], prm["character"]
    p = pload(pid)
    ch = next((c for c in p.get("characters") or [] if c["id"] == cid), None)
    if not ch:
        raise RuntimeError("角色不存在")

    if not comfy.server_alive(CFG):
        job_patch(job["id"], phase="启动渲染服务…", progress=2)
        comfy.start_server(CFG, wait=420, quiet=True)

    desc = prm.get("prompt") or ch.get("anchor") or ch.get("name")
    prompt = f"{desc}\n\n统一风格：{(p.get('style') or '电影感写实').strip()}。正面全身定妆照，纯色背景，均匀柔光，无字幕无文字。"
    seed = int(prm.get("seed") or random.randint(1, 2 ** 31 - 1))
    w, h = ASPECTS.get(p.get("aspect", "9:16"), (768, 1344))
    # H3 文生图内容恒为 3:2，出图后按项目比例裁切更稳
    wf = wf_load("h3_t2i.json")
    wf_set(wf, "CLIPTextEncode", "text", prompt)
    wf_set(wf, "EmptyLatentImage", "width", 1344)
    wf_set(wf, "EmptyLatentImage", "height", 896)
    wf_set(wf, "RandomNoise", "noise_seed", seed)
    wf_set(wf, "SaveImage", "filename_prefix", f"studio/{pid}/still_{cid}")
    job_patch(job["id"], phase="提交工作流", progress=8, est=200)
    prompt_id = comfy_submit(wf)
    job_patch(job["id"], prompt_id=prompt_id)
    hist = job_wait(job, prompt_id)
    files = [f for f in comfy.collect_outputs(hist) if str(f.get("filename", "")).lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
    if not files:
        raise RuntimeError("没有输出图片")
    job_patch(job["id"], phase="回传定妆图", progress=96)
    got = comfy_fetch(files[:1], pdir(pid) / "stills", f"{cid}_{uid('st', 4)}")
    rel = str(got[0].relative_to(pdir(pid))).replace("\\", "/")
    p = pload(pid)
    for c in p["characters"]:
        if c["id"] == cid:
            c["still"] = rel
            c["still_prompt"] = prompt
            c["seed"] = seed
            st = ensure_char_state(c, rel, "AI 定妆")
            c["state"] = st["id"]
    psave(p)
    job_patch(job["id"], result={"still": rel, "character": cid}, progress=100, phase="完成")


KEYFRAME_NEG = ("text, watermark, caption, subtitle, ugly, deformed, extra limbs, "
                "changed character, different outfit, different face, blurry, low quality")


def run_keyframe_job(job: dict) -> None:
    """用角色参考图 + 镜头提示词生成一张关键帧（qwen_img2img 保留角色身份），
    写回 shot.first_frame，后续 i2v 就用这张图当首帧，保证角色一致。"""
    prm = job["params"]
    pid, sid = job["project"], prm["shot"]
    p = pload(pid)
    shot = find_shot(p, sid)
    cid = prm.get("character")
    ch = next((c for c in p.get("characters") or [] if c["id"] == cid), None) or active_character(p)
    if not ch:
        raise RuntimeError("项目还没有角色：先到「角色」面板添加并上传一张定妆图")
    anchor = require_strong_anchor(p, ch)
    # 姿态优先：镜头写「坐姿」就去拿「坐下」那张状态图，否则关键帧永远是定妆图的姿势
    state_id = prm.get("state") or ch.get("state")
    ref_pick = character_image_for_shot(p, shot, ch)
    img_rel = ""
    if ref_pick is not None:
        img_rel = str(ref_pick.relative_to(pdir(pid))).replace("\\", "/")
        hit = next((s for s in (ch.get("states") or []) if s.get("file") == img_rel), None)
        if hit:
            state_id = hit["id"]
    if not img_rel:
        st = next((s for s in (ch.get("states") or []) if s["id"] == state_id), None)
        img_rel = (st and st.get("file")) or ch.get("still")
    if not img_rel:
        raise RuntimeError(f"角色「{ch.get('name')}」还没有参考图，先上传定妆图或生成一张")

    # 本镜点名了哪些角色：一人走单人合成，两人以上走多角色合成。
    # 旧逻辑只认一个主角，三娘同框的镜头永远只能合成出一个人，另外两位靠模型现编。
    team: list[dict] = []
    for nm in shot_refs(shot)["characters"]:
        c = _match_character(p.get("characters") or [], nm)
        if c and all(c["id"] != x["id"] for x in team):
            team.append(c)
    if not team:
        team = [ch]

    # 背景图：与角色一起参与关键帧合成，消除"角色/背景脱节"
    bg_rel, bg_obj = find_background_image(p, shot)
    if prm.get("use_background", True) and bg_rel:
        job_patch(job["id"], phase="找到背景参考图", progress=3)

    if not comfy.server_alive(CFG):
        job_patch(job["id"], phase="启动渲染服务…", progress=2)
        comfy.start_server(CFG, wait=420, quiet=True)

    t0 = time.time()
    w, h = ASPECTS.get(p.get("aspect", "9:16"), (768, 1344))
    ref_src = pdir(pid) / img_rel
    if not ref_src.is_file():
        raise RuntimeError("角色参考图文件缺失：" + str(ref_src))
    resized = pdir(pid) / "frames" / f"kf_{sid}_{uid('f', 4)}.png"
    job_patch(job["id"], phase="准备角色参考图", progress=4)
    ff(["-i", ref_src, "-vf",
        f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}",
        "-frames:v", "1", "-q:v", "2", resized])

    # 有背景图时先把「角色 + 背景」合成成底图再送去重绘：
    # 只喂角色图 + 背景文字描述的话，denoise 0.38 足以让模型把整张背景重画一遍，
    # 用户上传的秋千/风铃/场景会全丢，只剩下提示词里的泛化想象。
    input_src = resized
    bg_comp = False
    if bg_rel and prm.get("use_background", True):
        job_patch(job["id"], phase="合成角色与背景", progress=5)
        try:
            pose_name = ""
            hit_state = next((s for s in (ch.get("states") or []) if s.get("file") == img_rel), None)
            if hit_state:
                pose_name = hit_state.get("name") or ""
            comp = pdir(pid) / "frames" / f"kfbase_{sid}_{uid('f', 4)}.png"
            if len(team) >= 2:
                specs = []
                n = len(team)
                for i, c in enumerate(team):
                    src_i = character_image_for_shot(p, shot, c)
                    if not src_i or not Path(src_i).is_file():
                        st_i = next((s for s in (c.get("states") or []) if s["id"] == c.get("state")), None)
                        rel_i = (st_i and st_i.get("file")) or c.get("still")
                        src_i = (pdir(pid) / rel_i) if rel_i else None
                    if src_i and Path(src_i).is_file():
                        specs.append({"src": Path(src_i), "place": multi_pose(i, n)})
                if len(specs) >= 2:
                    job_patch(job["id"], phase=f"合成 {len(specs)} 位角色与背景", progress=5)
                    compose_multi_cast(specs, pdir(pid) / bg_rel, comp, w, h)
                    input_src = comp
                    bg_comp = True
                else:
                    compose_scene_frame(ref_src, pdir(pid) / bg_rel, comp, w, h,
                                        place=pose_place(pose_name, shot))
                    input_src = comp
                    bg_comp = True
            else:
                compose_scene_frame(ref_src, pdir(pid) / bg_rel, comp, w, h,
                                    place=pose_place(pose_name, shot))
                input_src = comp
                bg_comp = True
        except Exception as e:          # 抠图/合成失败就退回角色图，别把整条任务打死
            job_patch(job["id"], phase=f"背景合成失败，退回角色图：{e}", progress=5)
            input_src = resized

    job_patch(job["id"], phase="上传参考图", progress=6)
    ref = comfy_upload(input_src)
    wf = wf_load("qwen_img2img.json")
    wf_set(wf, "LoadImage", "image", ref)

    base = compose_prompt(shot, prm.get("prompt"), p)
    prompt = build_keyframe_prompt(p, shot, ch, anchor, w, h,
                                   bool(bg_rel and prm.get("use_background", True)),
                                   cast=team)
    if bg_obj and (bg_obj.get("desc") or "").strip():
        prompt += f"\n【背景档案】{bg_obj['desc'].strip()}"
    # 只改 KSampler 的正向文本，保留负向（含“别换脸/别换装”）
    pos_id = neg_id = None
    for v in wf.values():
        if isinstance(v, dict) and v.get("class_type") == "KSampler":
            pos_id = v["inputs"]["positive"][0]
            neg_id = v["inputs"]["negative"][0]
            break
    if pos_id:
        wf[pos_id]["inputs"]["text"] = prompt
    if neg_id and not (wf[neg_id].get("inputs") or {}).get("text"):
        wf[neg_id]["inputs"]["text"] = KEYFRAME_NEG

    seed = int(prm.get("seed") or shot.get("seed") or random.randint(1, 2 ** 31 - 1))
    wf_set(wf, "KSampler", "seed", seed)
    # denoise：只有角色图时 0.38（低于 0.35 出不了新姿态，高于 0.5 会重绘掉身份）；
    # 已经是「角色+背景」合成底图时压到 0.32——角色要融进光影，但场景结构必须留住
    # 有背景合成图时，角色已站在正确位置上，重绘只需要把角色和背景的光影揉到一起。
    # 0.32 仍会重排身体结构（坐姿被画成多出一条腿、臀部被抬离座面），降到 0.20：
    # 结构基本原样保留，只改色温和边缘过渡。
    base_denoise = 0.20 if bg_comp else 0.38
    wf_set(wf, "KSampler", "denoise", float(prm.get("denoise") or base_denoise))
    wf_set(wf, "KSampler", "steps", int(prm.get("steps") or 20))
    wf_set(wf, "SaveImage", "filename_prefix", f"studio/{pid}/keyframe_{sid}")
    job_patch(job["id"], phase="提交工作流", progress=8, est=180)

    prompt_id = comfy_submit(wf)
    job_patch(job["id"], prompt_id=prompt_id)
    hist = job_wait(job, prompt_id)
    files = [f for f in comfy.collect_outputs(hist)
             if str(f.get("filename", "")).lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
    if not files:
        raise RuntimeError("工作流没有输出图片（检查 qwen_img2img 模型是否已下载）")
    job_patch(job["id"], phase="回传关键帧", progress=96)
    got = comfy_fetch(files[:1], pdir(pid) / "frames", f"{sid}_keyframe_{uid('k', 4)}")
    rel = str(got[0].relative_to(pdir(pid))).replace("\\", "/")

    p = pload(pid)
    shot = find_shot(p, sid)
    shot["first_frame"] = rel
    clear_relay(shot)          # 关键帧就是新的锚点，接力意图作废
    shot.setdefault("keyframe", {})
    shot["keyframe"].update({"file": rel, "character": ch["id"], "state": state_id,
                             "prompt": prompt, "seed": seed, "background": bg_rel,
                             "anchor": anchor, "created": now_s()})
    psave(p)
    job_patch(job["id"], result={"first_frame": rel, "shot": sid}, progress=100, phase="完成")


FINALS_KEEP = 12       # 成片历史保留条数；超出的连文件一起清掉


def finals_list(p: dict) -> list[dict]:
    """成片历史（含当前这一版）。老项目只有 p["final"]，这里补成统一结构。

    历史条目和当前条目用同一套字段，前端只认 p["finals"] 就够了；
    p["final"] 继续作为「当前版」指针，别的地方（外置 API / 画布缩略图）不用改。
    """
    fins = p.get("finals")
    if not isinstance(fins, list):
        fins = []
    cur = p.get("final")
    if cur and cur.get("file") and not any(x.get("file") == cur.get("file") for x in fins):
        legacy = dict(cur)
        legacy.setdefault("id", "f_legacy")
        legacy.setdefault("no", 1)
        fins = [legacy] + fins
        # 当前指针要指向同一条，否则前端拿 p.final.id 去历史里找会对不上
        p["final"] = legacy
    p["finals"] = fins
    return fins


def final_picks(p: dict, override: dict | None = None) -> tuple[list, list]:
    """这一版成片每镜用哪条 take：调用方指定 > 「采用」的那条 > 最新一条。"""
    picks: list = []
    missing: list = []
    ov = override if isinstance(override, dict) else {}
    for s in p.get("shots") or []:
        want = str(ov.get(s["id"]) or "").strip()
        t = next((x for x in (s.get("takes") or []) if x["id"] == want), None) if want else None
        if not t:
            t = next((x for x in (s.get("takes") or []) if x["id"] == s.get("active_take")), None)
        if not t and s.get("takes"):
            t = s["takes"][-1]
        if t:
            picks.append((s, t))
        else:
            missing.append(s.get("title") or s["id"])
    return picks, missing


def run_final_job(job: dict) -> None:
    pid = job["project"]
    p = pload(pid)
    picks, missing = final_picks(p, (job.get("params") or {}).get("picks") or {})
    if not picks:
        raise RuntimeError("还没有任何成片，先跑几个镜头")
    job_patch(job["id"], phase=f"拼接 {len(picks)} 段", progress=10, est=60)
    fins = finals_list(p)
    no = len(fins) + 1
    fdir = pdir(pid) / "final"
    fdir.mkdir(exist_ok=True)
    # 文件名带版本号和时间戳：URL 每次都不同，浏览器不会拿旧成片糊弄人
    fname = f"final/final_v{no:02d}_{time.strftime('%Y%m%d_%H%M%S')}.mp4"
    out = pdir(pid) / fname
    res = ff_concat([pdir(pid) / t["file"] for _, t in picks], out)
    p = pload(pid)
    rec = {"id": uid("f", 6), "file": fname, "no": no,
           "dur": res["dur"], "created": now_s(),
           "shots": [s["id"] for s, _ in picks],
           "picks": {s["id"]: t["id"] for s, t in picks},
           "titles": [s.get("title") or "" for s, _ in picks],
           "missing": missing, "reencoded": res["reencoded"]}
    fins = finals_list(p)
    fins.insert(0, rec)
    dropped = fins[FINALS_KEEP:]
    p["finals"] = fins[:FINALS_KEEP]
    p["final"] = rec
    psave(p)
    for d in dropped:
        rel = d.get("file") or ""
        if rel.startswith("final/"):
            (pdir(pid) / rel).unlink(missing_ok=True)
    job_patch(job["id"], result={"final": p["final"], "finals": len(p["finals"])},
              progress=100, phase="完成")


def worker_loop() -> None:
    while True:
        jid = JQ.get()
        j = JOBS.get(jid)
        if not j or j.get("status") != "queued":
            continue
        job_patch(jid, status="running", started=now_s(), progress=1, phase="准备中")
        t0 = time.time()
        try:
            if j["kind"] == "still":
                run_still_job(j)
            elif j["kind"] == "keyframe":
                run_keyframe_job(j)
            elif j["kind"] == "final":
                run_final_job(j)
            else:
                run_shot_job(j, j["kind"])
            job_patch(jid, status="done", elapsed=round(time.time() - t0, 1))
            job_patch(jid, phase=j.get("phase") if j.get("phase") == "完成" else "完成")
        except RelayYield as e:
            # 末帧接力时上一镜还没出片：把自己挪到队尾，等它先跑完再回来接帧。
            # 不能算失败——任务一条都没丢，只是换个次序。
            with JLOCK:
                if jid in JORDER:
                    JORDER.remove(jid)
                    JORDER.append(jid)
            job_patch(jid, status="queued", progress=0, started=None, phase=str(e))
            # 关键：不能立刻塞回队里。队列空的时候 worker 下一轮马上又取到自己，
            # 几毫秒就把让位次数烧完，用户看到的是「等了 20 轮还没等到」——
            # 其实上一镜才刚开始跑。隔几秒再回队，让上一镜真正有机会跑起来；
            # 总等待上限由 relay_prepare 按时间兜底（RELAY_WAIT_MAX）。
            tries = int(j.get("relay_tries") or 1)
            delay = min(4.0 + tries * 2.0, 20.0)
            t = threading.Timer(delay, JQ.put, args=(jid,))
            t.daemon = True
            t.start()
            continue
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            # 业务错误都是我们自己写的整句中文；出现纯英文/异常类名说明是内部 bug。
            # 至少让用户知道「不是参数写错了」，也知道下一步该做什么。
            if not re.search(r"[\u4e00-\u9fa5]", msg):
                msg = (f"内部错误：{msg}\n可以直接重试；反复失败请把这行和复现步骤发出来。")
            job_patch(jid, status="error", error=msg[:1500], phase="失败",
                      elapsed=round(time.time() - t0, 1))
            if os.environ.get("STUDIO_DEBUG"):
                traceback.print_exc()
        finally:
            # 让位的任务还是 queued，不能给它盖「结束时间」
            if (JOBS.get(jid) or {}).get("status") != "queued":
                job_patch(jid, ended=now_s())


# --------------------------------------------------------------- 安全路径
def safe_child(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    root_r = root.resolve()
    if not str(target).startswith(str(root_r)):
        raise PermissionError("越界路径")
    return target


# ------------------------------------------------------------- 公共资产库
VIDEO_EXT = {".mp4", ".webm", ".mov", ".mkv", ".m4v", ".avi"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
LIB_META: dict[str, dict] = {}
LIB_LOCK = threading.RLock()


def clean_name(name: str, fallback: str = "") -> str:
    name = re.sub(r"[^\w\-.]+", "_", (name or "").strip()).strip("._")
    return name or fallback


def file_sha1(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def reuse_or_copy(src: Path, dest_dir: Path, prefix: str = "u") -> Path:
    """目标目录已有同内容文件时直接复用，避免重复拖拽堆出副本。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    size = src.stat().st_size
    digest = None
    for f in dest_dir.iterdir():
        if not f.is_file() or f.stat().st_size != size:
            continue
        if digest is None:
            digest = file_sha1(src)
        if file_sha1(f) == digest:
            return f
    dest = dest_dir / f"{uid(prefix, 5)}_{clean_name(src.name, 'asset')}"
    shutil.copy2(src, dest)
    return dest


def ensure_char_state(ch, file: str, name: str = "") -> dict:
    """角色状态图：同一角色可挂多张，按文件去重，返回对应状态记录。"""
    states = ch.setdefault("states", [])
    st = next((s for s in states if s.get("file") == file), None)
    if not st:
        st = {"id": uid("s", 5), "name": name or f"状态 {len(states) + 1}",
              "file": file, "created": now_s()}
        states.append(st)
    return st


def lib_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    if ext in AUDIO_EXT:
        return "audio"
    return "other"


def lib_categories(root: Path | None = None) -> list[str]:
    root = root or LIBRARY
    if not root.is_dir():
        return []
    return [d.name for d in sorted(root.iterdir())
            if d.is_dir() and not d.name.startswith(".")]


def lib_rel(path: Path, root: Path | None = None) -> str:
    return str(path.relative_to(root or LIBRARY)).replace("\\", "/")


def lib_url(rel: str, scope: str = "public") -> str:
    base = "/asset/" if scope == "public" else "/uasset/"
    return base + comfy.urllib.parse.quote(rel)


def lib_title(fname: str) -> str:
    """素材显示名：去掉落盘时加的 uid 前缀和扩展名。
    a2984c_光崽-站起.jpg → 光崽-站起。用户看到的不该是一串哈希。

    uid 前缀不一定全是十六进制：`uid("u", 5)` 生成的是 u1ae4b 这种「字母+hex」，
    旧正则只认纯 hex，于是 u1ae4b_梁文锋_近景 原样留着前缀，后面 state_label
    也就推不出「近景」，状态名退化成「状态 2」。
    """
    stem = Path(fname or "").stem
    stem = re.sub(r"^[a-z]?[0-9a-f]{5,8}_", "", stem, flags=re.I)
    return (stem or Path(fname or "").name or "素材")[:40]


def clean_disp(name: str, fallback: str = "") -> str:
    """素材显示名专用的清洗：比 clean_name 宽松，保留中文、·、括号这些正常的取名符号，
    只挡掉文件名里真会出问题的字符（/ \\ : * ? " < > |）。空格换成短横，看着更像名字。
    """
    s = (name or "").strip()
    s = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "", s)
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"-{2,}", "-", s)
    # 「A · B」这种用间隔号分段的写法保留下来，别变成 A-·-B
    s = s.replace("-·-", "·").replace("·-", "·").replace("-·", "·")
    s = s.strip(".-· ")
    return s[:48] or fallback


def lib_aid(fname: str) -> str:
    """素材稳定 id：就是落盘时给文件名加的那段 uid 前缀（a2984c_光崽-坐下.jpg → a2984c）。

    改名只换前缀后面的部分，id 不变 —— 所以「改名」不会让任何按 id 记下的引用失效，
    同一个 id 也可能带着不同分类的路径，检索靠 id 就不会因为挪目录而找不到。
    """
    m = re.match(r"^([0-9a-f]{5,8})_", fname or "", re.I)
    return m.group(1) if m else ""


def state_label(src: Path, char_name: str = "") -> str:
    """状态图默认名字：从文件名推，光崽-坐下.jpg → 坐下。
    先去掉角色名前缀，再去掉结尾的序号，实在推不出来才退回「状态」。
    """
    t = lib_title(src.name)
    for sep in ("-", "_", "—", " "):
        if char_name and t.startswith(char_name + sep):
            t = t[len(char_name) + 1:]
            break
    t = re.sub(r"[_\-\s]*\d+$", "", t).strip(" -_·.")
    return (t or "状态")[:12]


def lib_meta(path: Path) -> dict:
    """按 (大小, mtime) 缓存 ffprobe 结果，避免每次刷列表都解码整段视频。"""
    st = path.stat()
    key = str(path)
    sig = (st.st_size, st.st_mtime_ns)
    with LIB_LOCK:
        cached = LIB_META.get(key)
    if cached and cached.get("sig") == sig:
        return cached["meta"]
    kind = lib_kind(path)
    meta = {"kind": kind, "dur": 0, "w": 0, "h": 0}
    if kind in ("video", "audio"):
        try:
            info = probe(path)
            meta.update({"dur": info["dur"], "w": info["w"], "h": info["h"]})
        except Exception:
            pass
    with LIB_LOCK:
        LIB_META[key] = {"sig": sig, "meta": meta}
    return meta


def lib_scan(cat: str = "", q: str = "", typ: str = "",
             root: Path | None = None, scope: str = "public") -> list[dict]:
    root = root or LIBRARY
    cat = (cat or "").strip()
    base = safe_child(root, cat) if cat else root
    if not base.is_dir():
        return []
    ql = (q or "").strip().lower()
    out = []
    for f in sorted(base.rglob("*")):
        if not f.is_file() or f.name.startswith("."):
            continue
        kind = lib_kind(f)
        if typ and kind != typ:
            continue
        if ql and ql not in f.name.lower():
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        rel = lib_rel(f, root)
        first = rel.split("/")[0] if "/" in rel else ""
        meta = lib_meta(f)
        url = lib_url(rel, scope)
        if kind == "image":
            poster = url
        elif kind == "video":
            poster = (f"/api/assetposter?scope={scope}&rel="
                      f"{comfy.urllib.parse.quote(rel)}&v={int(st.st_mtime)}")
        else:
            poster = ""
        out.append({
            "rel": rel, "name": f.name, "title": lib_title(f.name), "cat": first, "type": kind,
            # id 与 rel 分开：rel 是「现在这个文件在哪」，id 是「这张素材是谁」。
            # 改名 / 换分类只会改 rel，id 永远不变，按 id 记录引用就不会丢图。
            "id": lib_aid(f.name) or hashlib.sha1(rel.encode("utf-8")).hexdigest()[:8],
            "size": st.st_size, "mtime": int(st.st_mtime),
            "url": url, "poster": poster, "scope": scope,
            "dur": meta.get("dur", 0), "w": meta.get("w", 0), "h": meta.get("h", 0),
        })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def lib_copy(src: Path, cat: str, name: str = "",
             root: Path | None = None) -> Path:
    root = root or LIBRARY
    dest_dir = safe_child(root, cat) if cat else root
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / clean_name(name or src.name, src.name)
    if dest.exists():
        dest = dest_dir / f"{dest.stem}_{uid('', 4)}{dest.suffix}"
    shutil.copy2(src, dest)
    return dest


# ------------------------------------------------- 公共库提交审核队列
def pending_new(src: Path, user: str, cat: str, name: str = "") -> dict:
    qid = uid("q", 6)
    d = PENDING / qid
    d.mkdir(parents=True, exist_ok=True)
    dest = d / clean_name(name or src.name, src.name)
    shutil.copy2(src, dest)
    meta = {"id": qid, "user": user, "cat": (cat or "").strip(), "name": dest.name,
            "type": lib_kind(dest), "size": dest.stat().st_size, "created": now_s()}
    jsave(d / "meta.json", meta)
    return meta


def pending_scan() -> list[dict]:
    out = []
    if not PENDING.is_dir():
        return out
    for d in sorted(PENDING.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        m = jload(d / "meta.json")
        if not m:
            continue
        f = d / (m.get("name") or "")
        if not f.is_file():
            continue
        m["url"] = f"/pending/{d.name}/{comfy.urllib.parse.quote(f.name)}"
        out.append(m)
    out.sort(key=lambda x: x.get("created") or "", reverse=True)
    return out


def pending_drop(qid: str) -> None:
    d = safe_child(PENDING, qid)
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)


# 内置示例工程从开源版移除：示例原素材属于第三方作品，本仓库不再分发。
# 需要的同学自己建一个项目，按 docs/usage.md 走一遍六步流水线即可。


# ------------------------------------------------------------------ HTTP 层
# ------------------------------------------------------------- 外置 API 工具
# 给脚本 / AI 直接调用的薄接口：一个 recipe 就能从「素材 + 提示词」跑到成片。
# 认证：请求头 X-API-Key（或 ?key=），与网页登录共用同一套账号与配额。

EXT_MAX_UPLOAD = 300 * 1024 * 1024


def b64_bytes(raw) -> bytes:
    """接受裸 base64 或 data:image/png;base64,... 两种写法。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("空素材")
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    s = "".join(s.split())
    return base64.b64decode(s + "=" * (-len(s) % 4))


def ext_save_bytes(pid: str, name: str, data: bytes) -> str:
    if len(data) > EXT_MAX_UPLOAD:
        raise ValueError("单个素材不能超过 300MB")
    d = pdir(pid) / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    fn = clean_name(name or "asset.png", "asset.png")
    if "." not in fn:
        fn += ".png"
    dest = d / f"{uid('x', 5)}_{fn}"
    dest.write_bytes(data)
    return str(dest.relative_to(pdir(pid))).replace("\\", "/")


def ext_asset_rel(pid: str, ref: str, asset_map: dict) -> str:
    """素材引用：可以写上传时的别名，也可以直接写项目内相对路径。"""
    ref = (ref or "").strip()
    if not ref:
        return ""
    if ref in asset_map:
        return asset_map[ref]
    if ref.startswith("/media/"):
        ref = ref[len("/media/"):].split("/", 1)[-1]
    return ref.lstrip("/")


def ext_add_character(p: dict, item: dict, asset_map: dict) -> dict:
    c = {"id": uid("c", 5), "name": (item.get("name") or "角色").strip(),
         "anchor": (item.get("anchor") or "").strip(), "still": None,
         "states": [], "state": None}
    files = [ext_asset_rel(p["id"], x, asset_map) for x in (item.get("images") or [])]
    files = [f for f in files if f]
    for i, rel in enumerate(files):
        st = ensure_char_state(c, rel, (item.get("state_name") or "") if i == 0 else "")
        if i == 0:
            c["still"] = st["file"]
            c["state"] = st["id"]
    p.setdefault("characters", []).append(c)
    if not p.get("active_character"):
        p["active_character"] = c["id"]
    return c


def ext_add_shot(p: dict, item: dict, asset_map: dict) -> dict:
    data = {}
    for k in ("title", "scene", "timeline", "audio", "prompt", "duration", "seed", "place"):
        if item.get(k) is not None:
            data[k] = item[k]
    # 兼容中文键
    if not data.get("scene") and isinstance(item.get("画面"), str):
        data["scene"] = item["画面"]
    if not data.get("timeline") and isinstance(item.get("时间线"), str):
        data["timeline"] = item["时间线"]
    if not data.get("audio") and isinstance(item.get("音轨"), str):
        data["audio"] = item["音轨"]
    toks = []
    for nm in (item.get("characters") or []):
        nm = str(nm).strip()
        if nm:
            toks.append(f"@角色：{nm}|")
    for nm in (item.get("backgrounds") or []):
        nm = str(nm).strip()
        if nm:
            toks.append(f"@背景：{nm}|")
    scene = data.get("scene") or ""
    toks = [t for t in toks if t not in scene]
    if toks:
        data["scene"] = (scene.rstrip() + "\n" + " ".join(toks)).strip()
    ff = ext_asset_rel(p["id"], item.get("first_frame") or "", asset_map)
    if ff:
        data["first_frame"] = ff
    s = new_shot(p, data)
    if item.get("note"):
        s["note"] = str(item["note"])[:300]
    return s


def wait_jobs(ids: list[str], timeout: float = 3600, poll: float = 1.5) -> tuple[list[dict], bool]:
    """等一批任务跑完；返回 (任务快照, 是否超时)。"""
    t0 = time.time()
    ids = list(ids)
    while True:
        qmap = {x["id"]: x for x in queue_stats(fresh=True)["items"]}
        with JLOCK:
            views = [job_view(JOBS[i], qmap) for i in ids if i in JOBS]
        if len(views) == len(ids) and all(v["status"] in ("done", "error") for v in views):
            return views, False
        if time.time() - t0 > timeout:
            return views, True
        time.sleep(poll)


def project_ext_view(p: dict) -> dict:
    pid = p["id"]
    shots = []
    for s in p.get("shots") or []:
        t = next((x for x in s.get("takes") or [] if x["id"] == s.get("active_take")), None)
        if not t and s.get("takes"):
            t = s["takes"][-1]
        shots.append({
            "id": s["id"], "title": s.get("title"), "duration": s.get("duration"),
            "scene": s.get("scene") or "", "prompt": s.get("prompt") or "",
            "first_frame": s.get("first_frame"),
            "active_take": (t or {}).get("id"),
            "dur": (t or {}).get("dur"),
            "video": f"/media/{pid}/{(t or {}).get('file')}" if t else None,
            "takes": len(s.get("takes") or []),
        })
    return {
        "id": pid, "name": p.get("name"), "owner": p.get("owner") or "",
        "aspect": p.get("aspect"), "width": p.get("width"), "height": p.get("height"),
        "style": p.get("style") or "", "logline": p.get("logline") or "",
        "created": p.get("created"), "shots": shots,
        "characters": [{
            "id": c["id"], "name": c.get("name"), "anchor": c.get("anchor") or "",
            "still": c.get("still"),
            "url": f"/media/{pid}/{c['still']}" if c.get("still") else None,
            "states": len(c.get("states") or []),
        } for c in (p.get("characters") or [])],
        "final": ({"url": f"/media/{pid}/{p['final'].get('file')}",
                   "dur": p["final"].get("dur"), "created": p["final"].get("created")}
                  if p.get("final") else None),
    }


def ext_gen_params(body: dict) -> dict:
    out = {}
    for k in ("quality", "lora", "lora_strength", "steps", "seed", "duration",
              "use_omni_ref", "prompt", "fix_note"):
        if body.get(k) is not None:
            out[k] = body[k]
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "H3Studio/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音访问日志，避免刷屏
        if os.environ.get("STUDIO_DEBUG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---- 基础输出
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PATCH,DELETE,OPTIONS")

    def json_out(self, obj, code=200, cookies=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for c in cookies or []:
                self.send_header("Set-Cookie", c)
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # 浏览器刷新 / 关页 / 切节点时会硬断连接，不是服务端故障，别刷 Traceback
            self.close_connection = True

    def err(self, msg, code=400):
        self.json_out({"ok": False, "error": str(msg)}, code)

    def body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def send_bytes(self, data: bytes, ctype: str, code=200, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path: Path, cache="no-cache"):
        if not path.is_file():
            return self.err("文件不存在", 404)
        size = path.stat().st_size
        ctype = {
            ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
            ".mkv": "video/x-matroska", ".m4v": "video/mp4",
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
            ".avif": "image/avif",
            ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
            ".aac": "audio/aac", ".flac": "audio/flac", ".ogg": "audio/ogg",
            ".html": "text/html; charset=utf-8",
            ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml", ".ico": "image/x-icon",
        }.get(path.suffix.lower(), "application/octet-stream")

        rng = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                if not m.group(1) and m.group(2):
                    start = max(0, size - int(m.group(2)))
                partial = True
        if start > end:
            start = 0
        length = end - start + 1

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", cache)
        self._cors()
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            try:
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                # 手机端拖进度条、切后台都会直接断流，属正常现象，不必刷栈
                self.close_connection = True

    # ---- 状态汇总
    def api_state(self):
        me = self.cur_user() or {}
        is_admin = (me.get("role") or "user") == "admin"
        projs = []
        for d in sorted(PROJ_ROOT.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if d.is_dir():
                p = jload(d / "project.json")
                if p and (is_admin or can_access_project(p, me)):
                    projs.append(project_brief(p))
        comfy_info = comfy_info_cached()
        with JLOCK:
            jobs = [job_view(JOBS[i]) for i in reversed(JORDER)
                    if i in JOBS and (is_admin or (JOBS[i].get("owner") or AUTH_USER) == me.get("user"))][:40]
        ips = lan_ips()
        adm = None
        if is_admin:
            users = list((load_users().get("users") or {}).values())
            adm = {"pending_users": sum(1 for u in users if u.get("status") == "pending"),
                   "pending_assets": len(pending_scan())}
        q = queue_stats(fresh=True)
        myq = me_queue_view(me["user"]) if me else None
        return {"ok": True, "comfy": comfy_info, "projects": projs, "jobs": jobs,
                "queue": q, "my_queue": myq,
                "me": user_public(me) | {"left": quota_left(me)} if me else None,
                "admin": adm,
                "lan": [f"http://{ip}:{PORT}" for ip in ips], "port": PORT,
                "tunnel": tunnel_info(), "ffmpeg": FFMPEG,
                "assets": str(ASSETS), "library": str(LIBRARY),
                "mylib": str(user_lib_dir(me["user"])) if me else "",
                "library_cats": lib_categories(),
                "my_cats": lib_categories(user_lib_dir(me["user"])) if me else []}

    # ---- GET
    def do_GET(self):
        u = comfy.urllib.parse.urlparse(self.path)
        parts = [x for x in u.path.split("/") if x]
        qs = comfy.urllib.parse.parse_qs(u.query)
        try:
            if not parts or parts[0] == "index.html":
                return self.send_file(WEB / "index.html", cache="no-store")
            if parts[0] in ("app.js", "style.css", "favicon.ico"):
                return self.send_file(WEB / parts[0], cache="no-store")
            if parts[0] in ("apidoc", "apidoc.html"):
                return self.send_file(WEB / "apidoc.html", cache="no-store")
            if parts[0] == "api":
                return self.route_api_get(parts[1:], qs)
            if parts[0] == "media" and len(parts) >= 3:
                # 工程素材只给本工程的主人看；管理员可看全部
                me = self.cur_user()
                if not me:
                    return self.err("未登录", 401)
                pid = parts[1]
                proj = jload(pdir(pid) / "project.json") or {}
                if not can_access_project(proj, me):
                    return self.err("无权访问这个画布", 403)
                rel = comfy.urllib.parse.unquote("/".join(parts[2:]))
                return self.send_file(safe_child(pdir(pid), rel))
            if parts[0] == "asset" and parts[1:2] == ["voice"] and len(parts) >= 3:
                # 音色库里的参考音频（试听用），不挑库结构，直接指到 VOICES_DIR
                if not self.cur_user():
                    return self.err("未登录", 401)
                rel = comfy.urllib.parse.unquote("/".join(parts[2:]))
                return self.send_file(safe_child(VOICES_DIR, rel))
            if parts[0] == "asset" and len(parts) >= 2:
                # 公共资产库里的原始文件（支持 Range，视频可直接拖动进度）
                if not self.cur_user():
                    return self.err("未登录", 401)
                rel = comfy.urllib.parse.unquote("/".join(parts[1:]))
                return self.send_file(safe_child(LIBRARY, rel))
            if parts[0] == "uasset" and len(parts) >= 2:
                # 当前用户私有资产库的文件，只有本人能取
                me = self.cur_user()
                if not me:
                    return self.err("未登录", 401)
                rel = comfy.urllib.parse.unquote("/".join(parts[1:]))
                return self.send_file(safe_child(user_lib_dir(me["user"]), rel))
            if parts[0] == "pending" and len(parts) >= 3:
                me = self.cur_user()
                if not me or (me.get("role") or "user") != "admin":
                    return self.err("无权访问", 403)
                rel = comfy.urllib.parse.unquote("/".join(parts[1:]))
                return self.send_file(safe_child(PENDING, rel))
            return self.err("not found", 404)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True
        except PermissionError as e:
            return self.err(e, 403)
        except Exception as e:
            if os.environ.get("STUDIO_DEBUG"):
                traceback.print_exc()
            return self.err(e, 500)

    def _cookies(self) -> dict:
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                out[k] = v
        return out

    def cur_user(self) -> dict | None:
        # 外置 API：请求头带 X-API-Key 即可，不用走登录 cookie
        key = self.headers.get("X-API-Key") or self._qs_key()
        if key:
            u = user_by_key(key)
            if u and u.get("status") == "active":
                return u
            return None
        return session_user(self._cookies().get("sid") or "")

    def _qs_key(self) -> str:
        try:
            qs = comfy.urllib.parse.parse_qs(comfy.urllib.parse.urlparse(self.path).query)
            return (qs.get("key") or [""])[0]
        except Exception:
            return ""

    def authed(self) -> bool:
        return self.cur_user() is not None

    # ---- 外置 API：GET 部分
    def ext_get(self, parts: list[str], qs: dict):
        me = self.cur_user()
        if not me:
            return self.err("缺少或无效的 X-API-Key（在网页右上角头像里复制）", 401)
        uname = me["user"]
        what = parts[0] if parts else "ping"
        if what in ("ping", "", "doc"):
            alive = False
            try:
                alive = bool(comfy.server_alive(CFG))
            except Exception:
                pass
            return self.json_out({"ok": True, "server": "H3Studio", "api_version": 1,
                                  "user": uname, "role": me.get("role") or "user",
                                  "quota": int(me.get("quota") or 0), "left": quota_left(me),
                                  "comfy_alive": alive, "queue": me_queue_view(uname),
                                  "docs": "/apidoc"})
        if what == "queue":
            return self.json_out({"ok": True, **queue_stats(fresh=True),
                                  "my": me_queue_view(uname)})
        if what == "projects":
            out = []
            for d in sorted(PROJ_ROOT.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                if d.is_dir():
                    pr = jload(d / "project.json")
                    if pr and can_access_project(pr, me):
                        out.append(project_brief(pr))
            return self.json_out({"ok": True, "projects": out})
        if what == "project" and len(parts) >= 2:
            pr = pload(parts[1])
            if not can_access_project(pr, me):
                return self.err("无权访问这个画布", 403)
            return self.json_out({"ok": True, "project": project_ext_view(pr)})
        if what == "job" and len(parts) >= 2:
            j = JOBS.get(parts[1])
            if not j:
                return self.err("任务不存在", 404)
            if (me.get("role") or "user") != "admin" and (j.get("owner") or "") != uname:
                return self.err("无权查看这个任务", 403)
            return self.json_out({"ok": True, "job": job_view(j),
                                  "queue": me_queue_view(uname)})
        if what == "wait":
            ids = [x for x in (qs.get("ids", [""])[0] or "").split(",") if x.strip()]
            if not ids:
                return self.err("要带 ?ids=任务id,任务id")
            tmo = float(qs.get("timeout", ["900"])[0] or 900)
            views, timed_out = wait_jobs(ids, timeout=min(tmo, 3600))
            return self.json_out({"ok": True, "timed_out": timed_out, "jobs": views,
                                  "queue": me_queue_view(uname)})
        if what == "apikey":
            return self.json_out({"ok": True, "user": uname, "apikey": me.get("apikey") or ""})
        return self.err("未知的 ext 接口", 404)

    # ---- 外置 API：写操作
    def ext_post(self, parts: list[str], qs: dict, body: dict):
        me = self.cur_user()
        if not me:
            return self.err("缺少或无效的 X-API-Key（在网页右上角头像里复制）", 401)
        uname = me["user"]
        what = parts[0] if parts else ""

        def pid_of() -> str:
            return str(body.get("pid") or body.get("project") or (qs.get("pid") or [""])[0] or "")

        def load_owned(pid: str) -> dict:
            pr = pload(pid)
            if not can_access_project(pr, me):
                raise PermissionError("无权访问这个画布")
            return pr

        if what == "project":
            pr = new_project(body.get("name") or "未命名画布", body.get("logline", ""),
                             body.get("style", ""), body.get("aspect", "9:16"), owner=uname,
                             group=str(body.get("group") or ""))
            return self.json_out({"ok": True, "project": project_ext_view(pr)})

        if what == "delete":
            pr = load_owned(pid_of())
            shutil.rmtree(pdir(pr["id"]), ignore_errors=True)
            return self.json_out({"ok": True, "deleted": pr["id"]})

        if what == "asset":
            pr = load_owned(pid_of())
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self.err("请求体是空的：把文件二进制直接 POST 上来")
            if n > EXT_MAX_UPLOAD:
                return self.err("单个素材不能超过 300MB", 413)
            buf = bytearray()
            while len(buf) < n:
                chunk = self.rfile.read(min(1 << 20, n - len(buf)))
                if not chunk:
                    break
                buf += chunk
            name = (qs.get("name") or [""])[0] or body.get("name") or "asset.png"
            rel = ext_save_bytes(pr["id"], name, bytes(buf))
            return self.json_out({"ok": True, "rel": rel, "url": f"/media/{pr['id']}/{rel}",
                                  "size": len(buf)})

        if what == "character":
            pr = load_owned(pid_of())
            c = ext_add_character(pr, body, {})
            psave(pr)
            return self.json_out({"ok": True, "character": c["id"], "name": c["name"],
                                  "still": c.get("still"), "project": project_ext_view(pr)})

        if what == "shot":
            pr = load_owned(pid_of())
            items = body.get("shots") if isinstance(body.get("shots"), list) else [body]
            made = [ext_add_shot(pr, it, {}) for it in items]
            psave(pr)
            return self.json_out({"ok": True,
                                  "shots": [{"id": x["id"], "title": x["title"]} for x in made],
                                  "project": project_ext_view(pr)})

        if what == "generate":
            pr = load_owned(pid_of())
            ids = body.get("shots")
            if not ids or ids == "all":
                ids = [s["id"] for s in pr["shots"]]
            if not isinstance(ids, list):
                ids = [ids]
            if not ids:
                return self.err("这个画布还没有镜头")
            left = quota_left(me)
            if left >= 0 and len(ids) > left:
                return self.err(f"剩余生成次数不够：这次要 {len(ids)} 次，只剩 {left} 次")
            prm_common = ext_gen_params(body)
            jobs = []
            for sid in ids:
                shot = find_shot(pr, sid)
                j = job_new("take", f"{pr['name']} · {shot['title']}", pr["id"],
                            {"shot": sid, **prm_common}, est=300, user=uname)
                jobs.append(job_view(j))
            return self.json_out({"ok": True, "jobs": jobs,
                                  "queue": me_queue_view(uname),
                                  "hint": "GET /api/ext/wait?ids=... 或不断 GET /api/ext/job/{id} 看进度"})

        if what == "final":
            pr = load_owned(pid_of())
            if not any(s.get("takes") for s in pr["shots"]):
                return self.err("还没有任何成片，先跑几个镜头")
            j = job_new("final", f"{pr['name']} · 合成成片", pr["id"], {}, est=90, user=uname)
            views, timed_out = wait_jobs([j["id"]], timeout=float(body.get("timeout") or 600))
            v = views[0] if views else {}
            if v.get("status") == "error":
                return self.err(v.get("error") or "合成失败", 500)
            pr = pload(pr["id"])
            return self.json_out({"ok": True, "timed_out": timed_out,
                                  "final": project_ext_view(pr).get("final")})

        if what == "build":
            return self.ext_build(me, body)

        return self.err("未知的 ext 接口", 404)

    def ext_build(self, me: dict, body: dict):
        """一个 recipe 从素材跑到成片：建画布 → 落素材 → 角色 → 分镜 → 排队 → 等 → 合成。"""
        uname = me["user"]
        t_start = time.time()
        pid = str(body.get("pid") or "")
        if pid:
            pr = pload(pid)
            if not can_access_project(pr, me):
                raise PermissionError("无权访问这个画布")
            created = False
        else:
            pr = new_project(body.get("name") or "未命名画布", body.get("logline", ""),
                             body.get("style", ""), body.get("aspect", "9:16"), owner=uname)
            created = True

        asset_map: dict[str, str] = {}
        for fn, raw in (body.get("assets") or {}).items():
            asset_map[fn] = ext_save_bytes(pr["id"], fn, b64_bytes(raw))

        chars = []
        for it in (body.get("characters") or []):
            if not isinstance(it, dict):
                continue
            chars.append(ext_add_character(pr, it, asset_map))

        shots = []
        for it in (body.get("shots") or []):
            if not isinstance(it, dict):
                continue
            shots.append(ext_add_shot(pr, it, asset_map))
        if not shots and not (pr.get("shots") or []):
            return self.err("recipe 里没有 shots，也没有可复用的镜头")
        psave(pr)

        ids = [s["id"] for s in (shots or pr["shots"])]
        left = quota_left(me)
        if body.get("wait", True) and left >= 0 and len(ids) > left:
            return self.err(f"剩余生成次数不够：这次要 {len(ids)} 次，只剩 {left} 次")

        prm_common = ext_gen_params(body)
        jobs = []
        for sid in ids:
            shot = find_shot(pr, sid)
            j = job_new("take", f"{pr['name']} · {shot['title']}", pr["id"],
                        {"shot": sid, **prm_common}, est=300, user=uname)
            jobs.append(job_view(j))

        out = {"ok": True, "project": project_ext_view(pr), "jobs": jobs,
               "queue": me_queue_view(uname), "created": created}
        if not body.get("wait", True):
            out["hint"] = "未阻塞：用 GET /api/ext/wait?ids=" + ",".join(j["id"] for j in jobs)
            return self.json_out(out)

        views, timed_out = wait_jobs([j["id"] for j in jobs],
                                     timeout=float(body.get("timeout") or 3600))
        failed = [v for v in views if v.get("status") == "error"]
        out["jobs"] = views
        out["timed_out"] = timed_out
        out["failed"] = len(failed)
        pr = pload(pr["id"])
        if body.get("concat", True) and not failed and not timed_out:
            jf = job_new("final", f"{pr['name']} · 合成成片", pr["id"], {}, est=90, user=uname)
            vf, _ = wait_jobs([jf["id"]], timeout=600)
            pr = pload(pr["id"])
            out["final"] = project_ext_view(pr).get("final")
        else:
            out["final"] = project_ext_view(pr).get("final")
        out["project"] = project_ext_view(pr)
        out["elapsed"] = round(time.time() - t_start, 1)
        if failed:
            out["errors"] = [{"id": v["id"], "title": v.get("title"), "error": v.get("error")} for v in failed]
        return self.json_out(out)

    def route_api_get(self, parts: list[str], qs: dict):
        if not parts:
            return self.err("no endpoint", 404)
        if parts[0] == "ext":
            try:
                return self.ext_get(parts[1:], qs)
            except PermissionError as e:
                return self.err(e, 403)
            except Exception as e:
                if os.environ.get("STUDIO_DEBUG"):
                    traceback.print_exc()
                return self.err(e, 500)
        if parts[0] == "me":
            me = self.cur_user()
            if not me:
                return self.err("未登录", 401)
            return self.json_out({"ok": True, **user_public(me), "left": quota_left(me),
                                  "queue": me_queue_view(me["user"])})
        me = self.cur_user()
        if not me:
            return self.err("未登录", 401)
        if parts[0] == "state":
            return self.json_out(self.api_state())
        # 配音：音色库 + 引擎状态（引擎没起也能列音色，先挑再启动）
        if parts[0] == "voice" and (len(parts) == 1 or parts[1] in ("list", "")):
            return self.json_out({"ok": True, "engine": tts_status(),
                                  "presets": EMO_PRESETS,
                                  "order": ["高兴", "愤怒", "悲伤", "恐惧",
                                            "反感", "低落", "惊讶", "自然"],
                                  **tts_voices()})
        # 分镜详情预览：返回「真实送入模型的提示词」+ 本镜引用的图片（剧本页点分镜展开用）
        if parts[0] == "project" and len(parts) >= 5 and parts[2] == "shot" and parts[4] == "prompt-preview":
            pid, sid = parts[1], parts[3]
            p = pload(pid)
            if not can_access_project(p, me):
                return self.err("无权访问这个画布", 403)
            shot = find_shot(p, sid)
            composed = compose_prompt(shot, None, p)
            style = (p.get("style") or "").strip()
            ca = character_anchor_text(p)
            override = (shot.get("final_prompt") or "").strip()
            auto_final = composed
            if style:
                auto_final = f"整体风格：{style}。\n\n{auto_final}"
            if ca:
                auto_final = f"{ca}\n\n{auto_final}"
            # 用户手写了完整提示词时，展示的就是它（生成时也直接用它），不再叠加自动注入
            final = override or auto_final
            refs = shot_refs(shot)
            chars = []
            for name in refs["characters"]:
                c = next((x for x in (p.get("characters") or []) if (x.get("name") or "").strip() == name), None)
                if c:
                    st = next((s for s in (c.get("states") or []) if s["id"] == c.get("state")), None)
                    img = (st and st.get("file")) or c.get("still")
                    chars.append({"name": name, "file": img,
                                  "url": f"/media/{pid}/{img}" if img else None,
                                  "anchor": (c.get("anchor") or "")[:200]})
            bgs = []
            for name in refs["backgrounds"]:
                b = find_background(p, name)
                if b:
                    bgs.append({"name": name, "file": b.get("file"),
                                "url": f"/media/{pid}/{b['file']}" if b.get("file") else None,
                                "desc": (b.get("desc") or "")[:200]})
            bg_rel, _ = find_background_image(p, shot)
            ff = (shot.get("first_frame") or "").strip()
            omni_specs = omni_reference_specs(p, shot)
            omni = omni_ref_records(pid, omni_specs)
            for r, s in zip(omni, omni_specs):
                r["url"] = f"/media/{pid}/{r['file']}"
                r["desc"] = (s.get("desc") or "")[:160]
            # 与生成时保持一致：全能参考模式下会追加 <Picture N> 绑定段
            send_prompt = final
            if omni_specs:
                bind = omni_binding_text(omni_specs)
                send_prompt = (final.rstrip() + "\n\n" + bind) if override else (bind + "\n\n" + final)
            # 接力意图：生成弹窗要说清「这一镜在等上一镜的末帧」，而不是
            # 显示成「没有首帧，会用角色图起手」
            relay_info = None
            if (shot.get("relay") or {}).get("from"):
                pv = prev_shot_of(p, shot["id"])
                if pv:
                    relay_info = {"prev": pv.get("title") or "上一镜",
                                  "prev_index": [x.get("id") for x in p["shots"]].index(pv["id"]) + 1,
                                  "ready": bool(shot_best_take(pv)),
                                  "queued": bool(live_video_job(pid, pv["id"]))}
            return self.json_out({
                "ok": True, "final_prompt": final, "composed": composed,
                "auto_final": auto_final, "overridden": bool(override),
                "style": style, "anchor": ca,
                "send_prompt": send_prompt, "omni_mode": bool(omni_specs),
                "relay": relay_info,
                "shot": {"id": shot["id"], "title": shot.get("title") or "",
                         "prompt": shot.get("prompt") or "", "final_prompt": shot.get("final_prompt") or "",
                         "active_take": shot.get("active_take"), "takes": len(shot.get("takes") or [])},
                "refs": {"characters": chars, "backgrounds": bgs,
                         "first_frame": ff, "first_frame_url": f"/media/{pid}/{ff}" if ff else None,
                         "auto_bg": bg_rel, "auto_bg_url": f"/media/{pid}/{bg_rel}" if bg_rel else None,
                         "omni": omni},
            })
        if parts[0] == "project" and len(parts) >= 2:
            p = pload(parts[1])
            if not can_access_project(p, me):
                return self.err("无权访问这个画布", 403)
            finals_list(p)
            decorate_posters(p)
            prefill_posters_async(p["id"])
            return self.json_out({"ok": True, "project": p})
        if parts[0] == "options":
            return self.json_out({"ok": True, "loras": lora_catalog(),
                                  "qualities": QUALITY_OPTIONS,
                                  "defaults": {"steps": 8, "lora": "none", "quality": "native"}})
        if parts[0] == "admin":
            if (me.get("role") or "user") != "admin":
                return self.err("仅管理员可用", 403)
            what = parts[1] if len(parts) > 1 else ""
            if what == "users":
                users = list((load_users().get("users") or {}).values())
                users.sort(key=lambda u: (u.get("status") != "pending", u.get("created") or ""))
                return self.json_out({"ok": True, "users": [user_public(u) for u in users],
                                      "default_quota": DEFAULT_QUOTA})
            if what == "pending":
                return self.json_out({"ok": True, "items": pending_scan()})
        if parts[0] == "queue":
            return self.json_out({"ok": True, **queue_stats(fresh=True),
                                  "my": me_queue_view(me["user"])})
        if parts[0] == "jobs":
            with JLOCK:
                qmap = {x["id"]: x for x in queue_stats()["items"]}
                return self.json_out({"ok": True,
                                      "jobs": [job_view(JOBS[i], qmap) for i in reversed(JORDER)
                                               if i in JOBS][:40]})
        if parts[0] == "job" and len(parts) >= 2:
            j = JOBS.get(parts[1])
            return self.json_out({"ok": bool(j), "job": job_view(j) if j else None})
        if parts[0] == "framepreview":
            pid, take, t = qs.get("pid", [""])[0], qs.get("take", [""])[0], float(qs.get("t", ["0"])[0] or 0)
            p = pload(pid)
            shot_id = qs.get("shot", [""])[0]
            shot = find_shot(p, shot_id)
            tk = next((x for x in shot["takes"] if x["id"] == take), None)
            if not tk:
                return self.err("take 不存在", 404)
            src = pdir(pid) / tk["file"]
            key = hashlib.md5(f"{src.stat().st_mtime_ns}_{t:.2f}".encode()).hexdigest()[:12]
            out = CACHE / f"fp_{key}.jpg"
            if not out.is_file():
                ff(["-ss", f"{max(0.0, t):.3f}", "-i", src, "-frames:v", "1",
                    "-vf", "scale=480:-2", "-q:v", "4", out])
            return self.send_file(out)
        if parts[0] == "qr":
            # 手机扫码入口：把当前局域网地址编成二维码，省得手输 IP
            try:
                import segno
            except ImportError:
                return self.err("缺少 segno，执行：python -m pip install segno", 500)
            ip = (qs.get("ip", [""])[0] or "").strip()
            full = (qs.get("u", [""])[0] or "").strip()
            port = (qs.get("port", [str(PORT)])[0] or "").strip()
            if not port.isdigit():
                port = str(PORT)
            if re.fullmatch(r"https?://[A-Za-z0-9.\-:/_?=&%]{4,200}", full):
                # 外网隧道地址整条编进去（https + 域名），手机扫码后直接走公网
                url = full
            else:
                if not re.fullmatch(r"[0-9a-fA-F.:]{3,45}", ip):
                    ips = lan_ips()
                    ip = ips[0] if ips else "127.0.0.1"
                url = f"http://{ip}:{port}/"
            buf = io.BytesIO()
            segno.make(url, error="m").save(buf, kind="svg", scale=7, border=2,
                                            dark="#0a0d12", light="#ffffff")
            data = buf.getvalue()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if parts[0] == "poster":
            # 缩略帧：给列表/卡片用，避免每张卡片都去解码整段视频
            pid = qs.get("pid", [""])[0]
            rel = qs.get("file", [""])[0]
            try:
                t = float(qs.get("t", ["0.2"])[0] or 0.2)
            except ValueError:
                t = 0.2
            proj = jload(pdir(pid) / "project.json") or {}
            if not can_access_project(proj, me):
                return self.err("无权访问这个画布", 403)
            src = safe_child(pdir(pid), rel)
            if not src.is_file():
                return self.err("没有这个文件", 404)
            if src.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                return self.send_file(src)
            # 优先用 take 旁边的静态封面（<name>_p.jpg），一次生成长期有效
            post = take_poster(pid, {"file": rel})
            if post:
                return self.send_file(post)
            key = hashlib.md5(f"{src.stat().st_mtime_ns}_{t:.2f}".encode()).hexdigest()[:14]
            out = CACHE / f"po_{key}.jpg"
            if not out.is_file():
                try:
                    ff(["-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
                        "-vf", "scale=520:-2", "-q:v", "5", out])
                except Exception:
                    ff(["-i", src, "-frames:v", "1", "-vf", "scale=520:-2", "-q:v", "5", out])
            return self.send_file(out)
        if parts[0] == "library":
            cat = qs.get("cat", [""])[0]
            q = qs.get("q", [""])[0]
            typ = qs.get("type", [""])[0]
            scope = "public" if qs.get("scope", ["mine"])[0] == "public" else "mine"
            root = lib_root_for(scope, me)
            return self.json_out({"ok": True, "scope": scope,
                                  "cats": lib_categories(root),
                                  "items": lib_scan(cat, q, typ, root, scope),
                                  "root": str(root), "assets": str(ASSETS),
                                  "can_edit": scope == "mine" or (me.get("role") or "user") == "admin"})
        if parts[0] == "assetposter":
            # 资产库视频缩略帧，抽帧缓存在 cache/，列表滚动不会反复解码
            rel = qs.get("rel", [""])[0]
            try:
                t = float(qs.get("t", ["0.3"])[0] or 0.3)
            except ValueError:
                t = 0.3
            scope = "public" if qs.get("scope", ["public"])[0] == "public" else "mine"
            src = safe_child(lib_root_for(scope, me), rel)
            if not src.is_file():
                return self.err("没有这个文件", 404)
            if lib_kind(src) == "image":
                return self.send_file(src)
            key = hashlib.md5(f"{src.stat().st_mtime_ns}_{t:.2f}".encode()).hexdigest()[:14]
            out = CACHE / f"la_{key}.jpg"
            if not out.is_file():
                try:
                    ff(["-ss", f"{max(0.0, t):.2f}", "-i", src, "-frames:v", "1",
                        "-vf", "scale=520:-2", "-q:v", "5", out])
                except Exception:
                    ff(["-i", src, "-frames:v", "1", "-vf", "scale=520:-2", "-q:v", "5", out])
            return self.send_file(out)
        if parts[0] == "comfy":
            if not comfy.server_alive(CFG):
                return self.json_out({"ok": True, "alive": False})
            st = comfy.get(CFG, "/system_stats")
            dev = (st.get("devices") or [{}])[0]
            q = comfy.get(CFG, "/queue")
            return self.json_out({"ok": True, "alive": True, "device": dev.get("name"),
                                  "vram_total": round((dev.get("vram_total") or 0) / 2 ** 30, 1),
                                  "vram_free": round((dev.get("vram_free") or 0) / 2 ** 30, 1),
                                  "vram_used": round(((dev.get("vram_total") or 0) - (dev.get("vram_free") or 0)) / 2 ** 30, 1),
                                  "running": len(q.get("queue_running") or []),
                                  "pending": len(q.get("queue_pending") or [])})
        return self.err("unknown api", 404)

    # ---- POST / PATCH / DELETE
    def do_PATCH(self):
        self._mutate("PATCH")

    def do_DELETE(self):
        self._mutate("DELETE")

    def do_POST(self):
        self._mutate("POST")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _mutate(self, method: str):
        u = comfy.urllib.parse.urlparse(self.path)
        parts = [x for x in u.path.split("/") if x]
        qs = comfy.urllib.parse.parse_qs(u.query)
        try:
            return self.route_mutate(method, parts, qs)
        except KeyError as e:
            return self.err(str(e), 404)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            self.close_connection = True
        except PermissionError as e:
            return self.err(e, 403)
        except Exception as e:
            if os.environ.get("STUDIO_DEBUG"):
                traceback.print_exc()
            return self.err(e, 500)

    def route_mutate(self, method: str, parts: list[str], qs: dict):
        if len(parts) < 2 or parts[0] != "api":
            return self.err("not found", 404)
        head = parts[1]
        # 只有 JSON 请求才预读 body；上传接口是裸二进制，提前读会把流吃掉导致卡死
        ct = (self.headers.get("Content-Type") or "").lower()
        body = (self.body_json()
                if method in ("POST", "PATCH") and "application/json" in ct
                and int(self.headers.get("Content-Length") or 0) else {})

        cookie_hdr = f"sid={{}}; Path=/; Max-Age={7 * 86400}; HttpOnly; SameSite=Lax"

        # ---- 配音（IndexTTS-2.5）：启引擎 / 合成到某镜 / 注册音色
        if head == "voice":
            me = self.cur_user()
            if not me:
                return self.err("未登录", 401)
            sub = parts[2] if len(parts) > 2 else ""

            if sub == "start" and method == "POST":
                ok = tts_ensure()
                if not ok:
                    return self.err(_TTS["err"] or "配音引擎起不来")
                try:  # 顺手把模型读进显存，省得第一句等两分钟
                    comfy.post(TTS_CFG_LOCAL, "/load", {}, timeout=600)
                except Exception as e:
                    return self.err(f"模型加载失败：{e}")
                return self.json_out({"ok": True, "engine": tts_status()})

            if sub == "tts" and method == "POST":
                pid = (body.get("pid") or "").strip()
                sid = (body.get("sid") or "").strip()
                p = pload(pid)
                if not can_access_project(p, me):
                    return self.err("无权访问这个画布", 403)
                shot = find_shot(p, sid) if sid else None
                if not shot:
                    return self.err("找不到这一镜", 404)
                text = (body.get("text") or "").strip()
                if not text:
                    return self.err("先写台词")
                vid = (body.get("voice") or "").strip()
                if not vid:
                    return self.err("先选音色")
                emo = (body.get("emo") or "平静").strip()
                alpha = float(body.get("emo_alpha") or 0.8)
                emo_audio = (body.get("emo_audio") or "").strip()
                idx = int(body.get("line") or 0)
                # 对齐目标：优先用前端传的 target（一镜多句时每句有自己的落点），
                # 否则用整镜时长。fit=False 就按原速。
                fit = bool(body.get("fit", True))
                shot_dur = float(shot.get("duration") or 0) or 0.0
                target = float(body.get("target") or shot_dur) or 0.0
                est = zh_speech_seconds(text)
                factor = float(body.get("factor") or 1.0)
                if fit and target > 0 and est > 0:
                    # 只压不拉：台词比时长长才加速，比时长短就让它自然说完，
                    # 留白比拖音好听（早期版本会拉满 2.0，一句话拖成录音机卡带）。
                    factor = max(0.60, min(1.10, target / est))
                factor = max(0.5, min(2.0, factor))
                out_dir = pdir(pid) / "voice"
                out_dir.mkdir(parents=True, exist_ok=True)
                outp = out_dir / (f"{sid}.wav" if idx == 0 else f"{sid}_{idx + 1}.wav")
                r = {}
                for attempt in range(2):           # 最多两遍：一遍估、一遍校
                    r = tts_post("/tts", {
                        "text": text, "voice": vid, "lang": "ZH", "emo": emo,
                        "emo_alpha": alpha, "emo_audio": emo_audio,
                        "duration_factor": factor, "out": str(outp),
                    })
                    got = float(r.get("dur") or 0)
                    if not (fit and target > 0 and got > 0):
                        break
                    if got <= target + 0.05:       # 塞得进去就收手，不为了填满拉长
                        break
                    if attempt == 1:
                        break
                    factor = max(0.5, min(2.0, factor * (target / got)))
                got = float(r.get("dur") or 0)
                lines = voice_lines(shot)
                while len(lines) <= idx:
                    lines.append({})
                lines[idx] = {
                    "text": text, "voice": vid, "emo": emo, "emo_alpha": alpha,
                    "emo_audio": emo_audio, "factor": round(factor, 3),
                    "offset": float(body.get("offset") or lines[idx].get("offset") or 0.0),
                    "file": f"voice/{outp.name}", "dur": round(got, 2),
                    "fitted": bool(fit and target > 0),
                    "gen_seconds": r.get("gen_seconds"), "at": now_s(),
                }
                shot["voice"] = {**{k: v for k, v in (shot.get("voice") or {}).items()
                                    if k != "lines"}, "lines": lines}
                p["updated"] = now_s()
                psave(p)
                return self.json_out({"ok": True, "line": lines[idx], "lines": lines,
                                      "url": f"/media/{pid}/{lines[idx]['file']}",
                                      "over": round(got - target, 2) if target else None,
                                      "target": target})

            if sub == "voicerm" and method == "POST":
                pid = (body.get("pid") or "").strip()
                sid = (body.get("sid") or "").strip()
                p = pload(pid)
                if not can_access_project(p, me):
                    return self.err("无权访问这个画布", 403)
                shot = find_shot(p, sid)
                if not shot:
                    return self.err("找不到这一镜", 404)
                lines = voice_lines(shot, migrate=False)
                idx = int(body.get("line") if body.get("line") is not None else -1)
                if idx >= 0:
                    if idx < len(lines):
                        f = pdir(pid) / (lines[idx].get("file") or "")
                        if f.is_file():
                            f.unlink(missing_ok=True)
                        lines.pop(idx)
                else:
                    for ln in lines:
                        f = pdir(pid) / (ln.get("file") or "")
                        if f.is_file():
                            f.unlink(missing_ok=True)
                    lines = []
                if lines:
                    shot["voice"] = {"lines": lines}
                else:
                    shot.pop("voice", None)
                p["updated"] = now_s()
                psave(p)
                return self.json_out({"ok": True, "lines": lines})

            if sub == "register" and method == "POST":
                name = (body.get("name") or "").strip()
                if not name:
                    return self.err("先给音色起个名")
                payload = {"name": name, "gender": body.get("gender") or "",
                           "tag": body.get("tag") or "自定义", "desc": body.get("desc") or ""}
                if body.get("wav_b64"):
                    payload["wav_b64"] = body["wav_b64"]
                elif body.get("wav_path"):
                    # 允许直接用资产库里的文件当参考音频
                    src = (body["wav_path"] or "").strip()
                    cand = [Path(src), LIBRARY / src, user_lib_dir(me["user"]) / src]
                    hit = next((c for c in cand if c.exists()), None)
                    if not hit:
                        return self.err("找不到这个音频文件")
                    payload["wav_path"] = str(hit)
                else:
                    return self.err("没有参考音频")
                r = tts_post("/register", payload, timeout=120)
                return self.json_out({"ok": True, **r, **tts_voices()})

            if sub in ("del", "unregister") and method == "POST":
                return self.json_out({"ok": True, **tts_post("/unregister",
                                                             {"id": body.get("id") or ""}, timeout=60),
                                      **tts_voices()})
            return self.err("not found", 404)

        # ---- 注册 / 登录 / 登出 / 改密
        if head == "register" and method == "POST":
            name = (body.get("user") or "").strip()
            pw = body.get("password") or ""
            if not re.fullmatch(r"[\w\-.\u4e00-\u9fa5]{2,20}", name):
                return self.err("账号 2–20 位，只能用字母、数字、下划线、中文")
            if len(pw) < 6:
                return self.err("密码至少 6 位")
            d = load_users()
            users = d.setdefault("users", {})
            if name in users:
                return self.err("这个账号已经有人用了", 409)
            users[name] = new_user_rec(name, pw, status="pending",
                                      quota=int(body.get("quota") or DEFAULT_QUOTA),
                                      note=(body.get("note") or "").strip()[:60])
            save_users(d)
            user_lib_dir(name).mkdir(parents=True, exist_ok=True)
            return self.json_out({"ok": True, "pending": True,
                                  "message": "注册申请已提交，等管理员审核通过后就能登录"})
        if head == "login" and method == "POST":
            name = (body.get("user") or "").strip()
            u = get_user(name)
            if not u or _pw_hash(body.get("password") or "", u.get("salt") or "") != u.get("hash"):
                return self.err("账号或密码不正确", 401)
            st = u.get("status") or "active"
            if st == "pending":
                return self.err("账号还在审核中，请等管理员通过后再登录", 403)
            if st != "active":
                return self.err("账号已停用，请联系管理员", 403)
            tok = new_session(name)
            return self.json_out({"ok": True, "user": name, "role": u.get("role") or "user",
                                  "left": quota_left(u), "quota": int(u.get("quota") or 0)},
                                 cookies=[cookie_hdr.format(tok)])
        me = self.cur_user()
        if not me:
            return self.err("未登录", 401)
        if head == "logout" and method == "POST":
            SESSIONS.pop(self._cookies().get("sid"), None)
            return self.json_out({"ok": True}, cookies=["sid=; Path=/; Max-Age=0; SameSite=Lax"])
        if head == "password" and method == "POST":
            if _pw_hash(body.get("old") or "", me.get("salt") or "") != me.get("hash"):
                return self.err("原密码不正确", 400)
            new = (body.get("new") or "").strip()
            if len(new) < 6:
                return self.err("新密码至少 6 位", 400)
            d = load_users()
            u = d["users"][me["user"]]
            u["salt"] = secrets.token_hex(8)
            u["hash"] = _pw_hash(new, u["salt"])
            save_users(d)
            SESSIONS.clear()
            tok = new_session(me["user"])
            return self.json_out({"ok": True}, cookies=[cookie_hdr.format(tok)])

        # ---- 外置 API（X-API-Key）
        if head == "ext":
            try:
                return self.ext_post(parts[2:], qs, body)
            except PermissionError as e:
                return self.err(e, 403)
            except KeyError as e:
                return self.err(f"找不到对象：{e}", 404)
            except Exception as e:
                if os.environ.get("STUDIO_DEBUG"):
                    traceback.print_exc()
                return self.err(e, 500)

        # ---- 管理员：用户审核 / 额度 / 公共库审核
        if head == "admin":
            if (me.get("role") or "user") != "admin":
                return self.err("仅管理员可用", 403)
            action = parts[2] if len(parts) > 2 else ""
            if action == "user" and method == "POST":
                target = (body.get("user") or "").strip()
                d = load_users()
                users = d.get("users") or {}
                if target not in users:
                    return self.err("账号不存在", 404)
                u = users[target]
                act = body.get("action") or ""
                if act == "approve":
                    u["status"] = "active"
                    if body.get("quota") is not None:
                        try:
                            u["quota"] = int(body.get("quota"))
                        except (TypeError, ValueError):
                            pass
                elif act == "disable":
                    if target == me["user"]:
                        return self.err("不能停用自己的账号")
                    u["status"] = "disabled"
                    for t, sess in list(SESSIONS.items()):
                        if sess.get("user") == target:
                            SESSIONS.pop(t, None)
                elif act == "enable":
                    u["status"] = "active"
                elif act == "quota":
                    try:
                        u["quota"] = int(body.get("quota"))
                    except (TypeError, ValueError):
                        return self.err("额度要填整数（-1 = 不限）")
                elif act == "reset_used":
                    u["used"] = 0
                elif act == "password":
                    pw = (body.get("password") or "").strip()
                    if len(pw) < 6:
                        return self.err("密码至少 6 位")
                    u["salt"] = secrets.token_hex(8)
                    u["hash"] = _pw_hash(pw, u["salt"])
                    for t, sess in list(SESSIONS.items()):
                        if sess.get("user") == target:
                            SESSIONS.pop(t, None)
                elif act in ("newkey", "setkey"):
                    if act == "setkey":
                        key = (body.get("key") or "").strip()
                        if len(key) < 16:
                            return self.err("Key 至少 16 位")
                        if any(x.get("apikey") == key for x in users.values() if x is not u):
                            return self.err("这个 Key 已经被别的账号用了")
                        u["apikey"] = key
                    else:
                        u["apikey"] = new_api_key()
                    if target == AUTH_USER:
                        try:
                            (DATA / "apikey.txt").write_text(u["apikey"] + "\n", encoding="utf-8")
                        except OSError:
                            pass
                elif act == "note":
                    u["note"] = (body.get("note") or "").strip()[:60]
                elif act == "delete":
                    if target == me["user"]:
                        return self.err("不能删除自己的账号")
                    users.pop(target, None)
                    for t, sess in list(SESSIONS.items()):
                        if sess.get("user") == target:
                            SESSIONS.pop(t, None)
                else:
                    return self.err("未知操作", 400)
                save_users(d)
                return self.json_out({"ok": True,
                                      "users": [user_public(x) for x in d["users"].values()]})
            if action == "review" and method == "POST":
                qid = (body.get("id") or "").strip()
                d = safe_child(PENDING, qid)
                meta = jload(d / "meta.json")
                if not meta:
                    return self.err("审核项不存在", 404)
                if body.get("approve"):
                    cat = clean_name(body.get("cat") or meta.get("cat") or "公共素材",
                                     "公共素材")
                    src = d / meta["name"]
                    dest_dir = safe_child(LIBRARY, cat)
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / clean_name(meta["name"], meta["name"])
                    if dest.exists():
                        dest = dest_dir / f"{dest.stem}_{uid('', 4)}{dest.suffix}"
                    shutil.move(str(src), str(dest))
                    pending_drop(qid)
                    return self.json_out({"ok": True, "rel": lib_rel(dest), "cat": cat})
                pending_drop(qid)
                return self.json_out({"ok": True, "rejected": True})
            return self.err("未知管理操作", 404)

        # 上传（原始二进制，名字走 query）
        if head == "upload" and method == "POST":
            pid = parts[2] if len(parts) > 2 else ""
            name = (qs.get("name", ["upload.bin"])[0] or "upload.bin")
            name = re.sub(r"[^\w\-.]+", "_", name)
            n = int(self.headers.get("Content-Length") or 0)
            dest = pdir(pid) / "uploads" / f"{uid('u', 5)}_{name}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            rel = str(dest.relative_to(pdir(pid))).replace("\\", "/")
            return self.json_out({"ok": True, "file": rel, "url": f"/media/{pid}/{rel}"})

        # ---- 公共资产库：分类 = library 下的一级目录
        if head == "library":
            action = parts[2] if len(parts) > 2 else ""
            scope = "public" if (qs.get("scope", [""])[0] == "public"
                                 or body.get("scope") == "public") else "mine"
            is_admin = (me.get("role") or "user") == "admin"
            # 公共库对所有登录用户可读可引用；写操作（上传/改名/删除）只有管理员能做，
            # 普通用户走「我的资产库 → 提交审核」，通过后才会出现在公共库。
            if scope == "public" and not is_admin and action not in ("use", ""):
                return self.err("公共资产库由管理员维护：请先上传到「我的资产库」，再提交审核", 403)
            root = lib_root_for(scope, me)

            if action == "upload" and method == "POST":
                cat = clean_disp(qs.get("cat", [""])[0], "")
                name = clean_disp(qs.get("name", ["asset.bin"])[0], "asset.bin")
                dest_dir = safe_child(root, cat) if cat else root
                dest_dir.mkdir(parents=True, exist_ok=True)
                n = int(self.headers.get("Content-Length") or 0)
                # 同名同大小就是同一个素材：重复上传直接复用，别把库堆成一堆副本
                # （手机相册和电脑经常传同一张图，用户不该为此手动清理）
                for old in dest_dir.glob(f"*_{name}"):
                    try:
                        if old.is_file() and old.stat().st_size == n:
                            rel = lib_rel(old, root)
                            return self.json_out({"ok": True, "rel": rel, "url": lib_url(rel, scope),
                                                  "scope": scope, "cats": lib_categories(root),
                                                  "reused": True})
                    except OSError:
                        continue
                dest = dest_dir / f"{uid('a', 5)}_{name}"
                with open(dest, "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                rel = lib_rel(dest, root)
                return self.json_out({"ok": True, "rel": rel, "url": lib_url(rel, scope),
                                      "scope": scope, "cats": lib_categories(root)})
            if action == "mkdir" and method == "POST":
                cat = clean_name(body.get("cat") or "", "")
                if not cat:
                    return self.err("分类名不能为空")
                (root / cat).mkdir(parents=True, exist_ok=True)
                return self.json_out({"ok": True, "cats": lib_categories(root)})
            if action == "import" and method == "POST":
                # 把项目里已有的 take / 定妆图 / 成片收进资产库
                pid = body.get("pid") or ""
                proj = pload(pid)
                if not can_access_project(proj, me):
                    return self.err("无权访问这个画布", 403)
                src = safe_child(pdir(pid), body.get("rel") or "")
                if not src.is_file():
                    return self.err("源文件不存在", 404)
                dest = lib_copy(src, clean_name(body.get("cat") or "", ""),
                                body.get("name") or src.name, root)
                rel = lib_rel(dest, root)
                return self.json_out({"ok": True, "rel": rel, "url": lib_url(rel, scope),
                                      "scope": scope, "cats": lib_categories(root)})
            if action == "ingest" and method == "POST":
                pid = body.get("pid") or ""
                pd = pdir(pid)
                if not (pd / "project.json").is_file():
                    return self.err("项目不存在", 404)
                if not can_access_project(pload(pid), me):
                    return self.err("无权访问这个画布", 403)
                cat = clean_name(body.get("cat") or "", "")
                dest_dir = safe_child(root, cat) if cat else root
                dest_dir.mkdir(parents=True, exist_ok=True)
                copied = 0
                for sub in ("takes", "stills"):
                    d = pd / sub
                    if not d.is_dir():
                        continue
                    for f in d.iterdir():
                        if not f.is_file():
                            continue
                        dest = dest_dir / f.name
                        if dest.exists():
                            if dest.stat().st_size == f.stat().st_size:
                                continue
                            dest = dest_dir / f"{dest.stem}_{uid('', 4)}{dest.suffix}"
                        shutil.copy2(f, dest)
                        copied += 1
                fin = pd / "final.mp4"
                if fin.is_file():
                    dest = dest_dir / f"{pid}_final.mp4"
                    if not dest.exists():
                        shutil.copy2(fin, dest)
                        copied += 1
                return self.json_out({"ok": True, "copied": copied, "cat": cat,
                                      "scope": scope, "cats": lib_categories(root)})
            if action == "move" and method == "POST":
                src = safe_child(root, body.get("rel") or "")
                if not src.is_file():
                    return self.err("文件不存在", 404)
                cat = clean_name(body.get("cat") or "", "")
                dest_dir = safe_child(root, cat) if cat else root
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / src.name
                if dest.resolve() != src.resolve() and dest.exists():
                    return self.err("目标分类已有同名文件")
                shutil.move(str(src), str(dest))
                return self.json_out({"ok": True, "rel": lib_rel(dest, root),
                                      "cats": lib_categories(root)})
            if action == "rename" and method == "POST":
                # 改名 / 换分类：只动 uid 前缀后面的部分，前缀（= 素材 id）原样保留，
                # 所以改名后工程里所有按这张图记下的引用都还在，不会「改个名就找不到图」。
                src = safe_child(root, body.get("rel") or "")
                if not src.is_file():
                    return self.err("文件不存在", 404)
                raw = (body.get("name") or "").strip()
                if not raw:
                    return self.err("名字不能为空")
                ext = src.suffix
                stem = raw[:-len(ext)] if ext and raw.lower().endswith(ext.lower()) else raw
                stem = clean_disp(stem, "")
                if not stem:
                    return self.err("名字不能为空")
                cat = clean_disp(body.get("cat") if body.get("cat") is not None else "", "")
                dest_dir = safe_child(root, cat) if cat else root
                dest_dir.mkdir(parents=True, exist_ok=True)
                # 老素材（文件名没有 uid 前缀）改名时顺手补一个 id，从这次起它也有稳定 id
                aid = lib_aid(src.name) or uid("a", 5)
                dest = dest_dir / f"{aid}_{stem}{ext}"
                if dest.resolve() != src.resolve():
                    if dest.exists():
                        return self.err("目标分类里已经有同名素材，换个名字再试")
                    shutil.move(str(src), str(dest))
                rel2 = lib_rel(dest, root)
                LIB_META.pop(str(src), None)
                return self.json_out({"ok": True, "rel": rel2, "id": aid,
                                      "title": lib_title(dest.name),
                                      "cat": rel2.split("/")[0] if "/" in rel2 else "",
                                      "url": lib_url(rel2, scope),
                                      "cats": lib_categories(root)})
            if action == "delete" and method == "POST":
                src = safe_child(root, body.get("rel") or "")
                if not src.is_file():
                    return self.err("文件不存在", 404)
                src.unlink()
                return self.json_out({"ok": True})
            if action == "submit" and method == "POST":
                # 我的资产库 → 公共库审核队列
                src = safe_child(user_lib_dir(me["user"]), body.get("rel") or "")
                if not src.is_file():
                    return self.err("文件不存在", 404)
                cat = clean_name(body.get("cat") or "", "") or clean_name(src.parent.name, "公共素材")
                meta = pending_new(src, me["user"], cat, body.get("name") or src.name)
                return self.json_out({"ok": True, "pending": meta,
                                      "message": "已提交，等管理员审核通过后会进公共资产库"})
            if action == "use" and method == "POST":
                # 把库里的素材应用到当前项目：首帧 / 定妆图 / 单纯上传
                src = safe_child(root, body.get("rel") or "")
                pid = body.get("pid") or ""
                if not src.is_file():
                    return self.err("文件不存在", 404)
                p = pload(pid)
                if not can_access_project(p, me):
                    return self.err("无权访问这个画布", 403)
                target = body.get("target") or "upload"
                if target in ("frame", "still", "bg", "state") and lib_kind(src) == "video":
                    # 首帧 / 定妆图只吃图片：视频资产先抽一帧再挂上去
                    info = probe(src)
                    frame_dir = pdir(pid) / "frames"
                    frame_dir.mkdir(parents=True, exist_ok=True)
                    out = frame_dir / f"lib_{uid('', 5)}.png"
                    ff_frame(src, min(0.4, max(0.0, info["dur"] / 2)), out)
                    rel = str(out.relative_to(pdir(pid))).replace("\\", "/")
                else:
                    dest = reuse_or_copy(src, pdir(pid) / "uploads", "u")
                    rel = str(dest.relative_to(pdir(pid))).replace("\\", "/")
                if target == "frame":
                    shots = p.get("shots") or []
                    if not shots:
                        return self.err("先加一个镜头再设首帧", 400)
                    sid = body.get("sid") or shots[0]["id"]
                    shot = find_shot(p, sid)
                    shot["first_frame"] = rel
                    clear_relay(shot)
                    return self.json_out({"ok": True, "file": rel, "shot": shot,
                                          "project": psave(p)})
                if target == "still":
                    chars = p.get("characters") or []
                    p["characters"] = chars
                    want = (body.get("name") or "").strip() \
                        or _char_name_from(body.get("state_name")) or ""
                    cid = (body.get("cid") or "").strip()
                    ch = None
                    created = False
                    if cid:
                        ch = next((c for c in chars if c["id"] == cid), None)
                        if not ch:
                            return self.err("角色不存在", 404)
                    elif want:
                        ch = _match_character(chars, want)
                    if ch is None and want:
                        # 多角色项目：拖第二、第三张角色图时按素材名新建角色，
                        # 而不是覆盖第一位的定妆图（旧逻辑一律塞进 chars[0]，三角色只剩一个）。
                        ch = {"id": uid("c", 5), "name": want, "anchor": "",
                              "still": None, "states": [], "state": None}
                        chars.append(ch)
                        created = True
                    if ch is None:
                        if not chars:
                            ch = {"id": uid("c", 5), "name": want or "主角", "anchor": "",
                                  "still": None, "states": [], "state": None}
                            chars.append(ch)
                            created = True
                        else:
                            ch = chars[0]
                    st = ensure_char_state(ch, rel, body.get("state_name"))
                    ch["still"] = st["file"]
                    ch["state"] = st["id"]
                    out = {"ok": True, "file": rel, "state": st, "created": created,
                           "character": ch, "project": psave(p)}
                    if _looks_like_scene_photo(pdir(pid) / rel):
                        out["warning"] = ("这张图看着是带场景的成品图，不是纯色/透明底的定妆图。"
                                          "生成关键帧时背景抠不干净，角色会被贴成一块方图，"
                                          "建议换一张白底三视图或抠好的立绘。")
                    return self.json_out(out)
                if target == "state":
                    # 只往角色身上加一张状态图，不动定妆图（三视图 / 黏土质感这类参考）
                    chars = p.get("characters") or []
                    if not chars:
                        nm = (body.get("name") or "").strip() \
                            or _char_name_from(body.get("state_name")) or "主角"
                        ch = {"id": uid("c", 5), "name": nm,
                              "anchor": "", "still": None, "states": [], "state": None}
                        chars.append(ch)
                        p["characters"] = chars
                    cid = body.get("cid") or chars[0]["id"]
                    ch = next((c for c in chars if c["id"] == cid), None)
                    if not ch:
                        return self.err("角色不存在", 404)
                    st = ensure_char_state(ch, rel, body.get("state_name") or state_label(src, ch.get("name") or ""))
                    return self.json_out({"ok": True, "file": rel, "state": st,
                                          "character": ch, "project": psave(p)})
                if target == "bg":
                    # 库里挑一张图当背景：同名就换图，不重复建
                    name = (body.get("name") or "").strip() or src.stem
                    bgs = p.setdefault("backgrounds", [])
                    b = next((x for x in bgs if (x.get("name") or "").strip() == name), None)
                    if b is None:
                        b = {"id": uid("bg", 5), "name": name, "desc": "", "file": rel}
                        bgs.append(b)
                    else:
                        b["file"] = rel
                    return self.json_out({"ok": True, "file": rel, "background": b,
                                          "project": psave(p)})
                if target == "take":
                    shots = p.get("shots") or []
                    if not shots:
                        return self.err("先加一个镜头再放片段", 400)
                    sid = body.get("sid") or shots[0]["id"]
                    shot = find_shot(p, sid)
                    takes_dir = pdir(pid) / "takes"
                    takes_dir.mkdir(parents=True, exist_ok=True)
                    dest = reuse_or_copy(src, takes_dir, "t")
                    trel = str(dest.relative_to(pdir(pid))).replace("\\", "/")
                    info = probe(dest)
                    rec = {"id": uid("k", 5), "file": trel, "created": now_s(),
                           "seed": 0, "prompt": "", "dur": info["dur"],
                           "w": info["w"], "h": info["h"], "kind": "library",
                           "note": "资产库拖入", "prompt_id": None, "elapsed": 0,
                           "first_frame": None}
                    shot["takes"].append(rec)
                    # 资产库拖入的片段同样是候选，不自动采用（已有采用版本时保留用户定稿）
                    if not shot.get("active_take"):
                        shot["active_take"] = rec["id"]
                    shot["status"] = "ready"
                    return self.json_out({"ok": True, "file": trel, "take": rec,
                                          "shot": shot, "project": psave(p)})
                return self.json_out({"ok": True, "file": rel, "url": f"/media/{pid}/{rel}"})
            return self.err("unknown library action", 404)

        if head == "project":
            if method == "POST" and len(parts) == 2:
                p = new_project(body.get("name") or "未命名画布", body.get("logline", ""),
                                body.get("style", ""), body.get("aspect", "9:16"),
                                owner=me["user"], group=str(body.get("group") or ""))
                return self.json_out({"ok": True, "project": p})
            if len(parts) >= 3:
                pid = parts[2]
                sub = parts[3] if len(parts) > 3 else ""
                proj = pload(pid)
                if not can_access_project(proj, me):
                    return self.err("无权访问这个画布", 403)
                if method == "DELETE" and not sub:
                    d = pdir(pid)
                    cancel_project_jobs(pid)
                    # 先删 project.json：列表靠它认画布，删掉之后这张画布立刻消失。
                    # 剩下的目录（成片、帧）慢慢删，删不干净也不会让画布「诈尸」。
                    try:
                        (d / "project.json").unlink()
                    except FileNotFoundError:
                        return self.json_out({"ok": True, "deleted": pid, "gone": True})
                    except OSError as e:
                        return self.err(f"删不掉这个画布：{e}。多半是目录被别的程序占着，关掉再试。", 409)
                    shutil.rmtree(d, ignore_errors=True)
                    # ignore_errors 会把「文件被占用」也吞掉，目录可能剩一半。
                    # 画布已经不在列表里了，但占的空间还在，得让用户知道。
                    left = 0
                    if d.exists():
                        left = sum(1 for f in d.rglob("*") if f.is_file())
                        return self.json_out({"ok": True, "deleted": pid, "left_files": left,
                                              "warn": f"画布已删除，但目录里还有 {left} 个文件被占用没删掉"
                                                      "（通常是正在播放的成片或预览图）。关掉播放器再删一次即可。"})
                    return self.json_out({"ok": True, "deleted": pid})
                return self.project_mutate(method, pid, parts[4:], sub, body)
        if head == "job" and len(parts) >= 4 and parts[3] == "cancel":
            j = JOBS.get(parts[2])
            if not j:
                return self.err("任务不存在", 404)
            if (me.get("role") or "user") != "admin" and (j.get("owner") or "") != me["user"]:
                return self.err("不能中断别人的任务", 403)
            j["cancel"] = True
            if j.get("status") == "queued":
                # 还没开跑：直接从队列里摘掉，别让 worker 拿到再空转一圈
                with JLOCK:
                    j["status"] = "canceled"
                    j["phase"] = "已取消排队"
                    j["ended"] = now_s()
                    _QSTAT["v"] = None
                refund_quota(j.get("owner") or "", 1)
                return self.json_out({"ok": True, "canceled": "queued"})
            try:
                comfy.post(CFG, "/interrupt", {})
            except Exception:
                pass
            return self.json_out({"ok": True, "canceled": "running"})
        if head == "job" and len(parts) >= 4 and parts[3] == "retry":
            j = JOBS.get(parts[2])
            if not j:
                return self.err("任务不存在", 404)
            if (me.get("role") or "user") != "admin" and (j.get("owner") or "") != me["user"]:
                return self.err("不能重试别人的任务", 403)
            # 原样重排：同样的类型、参数、标题，失败原因清掉重新开一单
            nj = job_new(j.get("kind") or "take", j.get("title") or "重试任务",
                         j.get("project") or "", dict(j.get("params") or {}),
                         est=float(j.get("est") or 300), user=me["user"])
            return self.json_out({"ok": True, "job": job_view(nj),
                                  "superseded": nj.get("superseded") or 0})
        if head == "projgroups" and method == "POST":
            # 分类改名 / 合并 / 取消：把 from 组下所有画布改成 to（to 空 = 未分类）。
            # 分类只是画布上的一个自由标签，没有独立的表，所以改名就是批量改标签。
            src = str(body.get("from") or "").strip()
            dst = str(body.get("to") or "").strip()[:24]
            if not src:
                return self.err("缺少要改的旧分类名", 400)
            n = 0
            for d in PROJ_ROOT.iterdir():
                if not d.is_dir():
                    continue
                pr = jload(d / "project.json")
                if not pr or not can_access_project(pr, me):
                    continue
                if (pr.get("group") or "") == src:
                    pr["group"] = dst
                    psave(pr)
                    n += 1
            return self.json_out({"ok": True, "changed": n, "to": dst})
        if head == "queue":
            what = parts[2] if len(parts) > 2 else ""
            role = me.get("role") or "user"
            if what == "clear" and method == "POST":
                # 清空排队：只摘还没开跑的，正在跑的那条等它跑完
                # （硬切会留下半张图或者把显存弄脏，反而更慢）
                n = 0
                back: dict[str, int] = {}
                with JLOCK:
                    for jid in JORDER:
                        j = JOBS.get(jid)
                        if not j or j.get("status") != "queued":
                            continue
                        if role != "admin" and (j.get("owner") or "") != me["user"]:
                            continue
                        j["cancel"] = True
                        j["status"] = "canceled"
                        j["phase"] = "已取消排队"
                        j["ended"] = now_s()
                        if j.get("owner"):
                            back[j["owner"]] = back.get(j["owner"], 0) + 1
                        n += 1
                    _QSTAT["v"] = None
                for owner, cnt in back.items():
                    refund_quota(owner, cnt)
                return self.json_out({"ok": True, "canceled": n})
            if what == "prune" and method == "POST":
                # 清理历史任务记录：完成 / 失败 / 取消的都从列表面板里消失
                with JLOCK:
                    dead = [jid for jid in JORDER
                            if (JOBS.get(jid) or {}).get("status") in ("done", "error", "canceled")]
                    for jid in dead:
                        JOBS.pop(jid, None)
                    JORDER[:] = [x for x in JORDER if x in JOBS]
                    _QSTAT["v"] = None
                return self.json_out({"ok": True, "pruned": len(dead)})
            return self.err("unknown queue action", 404)
        return self.err("unknown api", 404)

    def project_mutate(self, method: str, pid: str, rest: list[str], sub: str, body: dict):
        p = pload(pid)
        finals_list(p)
        me = self.cur_user()
        if not can_access_project(p, me):
            return self.err("无权访问这个画布", 403)
        uname = (me or {}).get("user") or ""

        if sub == "" and method == "PATCH":
            for k in ("name", "logline", "style", "aspect", "notes", "active_character",
                      "backgrounds", "group"):
                if k in body:
                    # 分类名是用户自由写的标签，统一去空白、限长，避免前端传进来一堆空格
                    if k == "group":
                        p[k] = str(body[k] or "").strip()[:24]
                    else:
                        p[k] = body[k]
            if "aspect" in body:
                w, h = ASPECTS.get(body["aspect"], (768, 1344))
                p["width"], p["height"] = w, h
                for s in p["shots"]:
                    s["width"], s["height"] = w, h
            return self.json_out({"ok": True, "project": psave(p)})

        if sub == "shot":
            if method == "POST" and not rest:
                s = new_shot(p, body)
                psave(p)
                return self.json_out({"ok": True, "shot": s, "project": p})
            sid = rest[0] if rest else ""
            action = rest[1] if len(rest) > 1 else ""
            shot = find_shot(p, sid)

            if method == "PATCH" and not action:
                for k in ("title", "scene", "timeline", "audio", "prompt", "final_prompt", "duration",
                          "width", "height", "seed", "first_frame", "note", "status", "place"):
                    if k in body:
                        shot[k] = body[k]
                # 自己给了首帧，就别再惦记接力了
                if (body.get("first_frame") or "").strip():
                    clear_relay(shot)
                return self.json_out({"ok": True, "shot": shot, "project": psave(p)})
            if method == "DELETE" and not action:
                p["shots"] = [s for s in p["shots"] if s["id"] != sid]
                return self.json_out({"ok": True, "project": psave(p)})

            if action == "move":
                idx = next(i for i, s in enumerate(p["shots"]) if s["id"] == sid)
                delta = int(body.get("delta") or 0)
                j = max(0, min(len(p["shots"]) - 1, idx + delta))
                p["shots"].insert(j, p["shots"].pop(idx))
                return self.json_out({"ok": True, "project": psave(p)})
            if action == "duplicate":
                cp = copy.deepcopy(shot)
                cp["id"] = uid("s")
                cp["takes"] = []
                cp["active_take"] = None
                cp["title"] = shot["title"] + " 副本"
                idx = next(i for i, s in enumerate(p["shots"]) if s["id"] == sid)
                p["shots"].insert(idx + 1, cp)
                return self.json_out({"ok": True, "project": psave(p)})
            if action == "use":
                tid = body.get("take")
                if not any(t["id"] == tid for t in shot["takes"]):
                    return self.err("take 不存在", 404)
                shot["active_take"] = tid
                return self.json_out({"ok": True, "project": psave(p)})
            if action == "gen":
                # 末帧接力：上一镜还没出片时不要当场拦下来，把「等它」的活交给任务自己
                # （run_shot_job → relay_prepare），这里只负责把没排队的上一镜补上。
                note = relay_gen_note(p, pid, shot, uname)
                j = job_new("take", f"{p['name']} · {shot['title']}",
                            pid, {"shot": sid, **body}, est=300, user=uname)
                out = {"ok": True, "job": job_view(j)}
                if note:
                    out["relay_note"] = note
                return self.json_out(out)
            if action == "keyframe":
                j = job_new("keyframe", f"{p['name']} · {shot['title']} · 角色关键帧",
                            pid, {"shot": sid, **body}, est=180, user=uname)
                return self.json_out({"ok": True, "job": job_view(j)})
            if action == "repair":
                mode = body.get("mode") or "window"
                kinds = {"window": "repair_window", "tail": "repair_tail",
                         "fresh": "repair_fresh"}
                kind = kinds.get(mode, "repair_window")
                label = {"window": "窗口重绘", "tail": "接力重绘", "fresh": "换种子重跑"}[mode]
                j = job_new(kind, f"{p['name']} · {shot['title']} · {label}",
                            pid, {"shot": sid, **body}, est=280, user=uname)
                return self.json_out({"ok": True, "job": job_view(j)})
            if action == "frame":
                # 从某个 take 抽帧，用作首帧 / 下载
                tid = body.get("take") or shot.get("active_take")
                tk = next((t for t in shot["takes"] if t["id"] == tid), None)
                if not tk:
                    return self.err("没有可用成片", 404)
                src = pdir(pid) / tk["file"]
                info = probe(src)
                at = body.get("at") or "first"
                t = 0.0 if at == "first" else (max(0.0, info["dur"] - 1.0 / FPS) if at == "last" else float(body.get("t") or 0))
                out = pdir(pid) / "frames" / f"{sid}_{at}_{tk['id']}.png"
                ff_frame(src, t, out)
                rel = str(out.relative_to(pdir(pid))).replace("\\", "/")
                if body.get("set_first", True):
                    shot["first_frame"] = rel
                    psave(p)
                return self.json_out({"ok": True, "file": rel, "url": f"/media/{pid}/{rel}",
                                      "shot": shot if body.get("set_first", True) else None})
            if action == "chain":
                # 用上一镜末帧接力，保证跨镜连续
                prev = prev_shot_of(p, sid)
                if not prev:
                    return self.err("这是第一镜，前面没有可接力的画面")
                prev_name = prev.get("title") or "上一镜"
                if shot_best_take(prev):
                    shot["first_frame"] = grab_last_frame(pid, prev, f"{sid}_chain")
                    clear_relay(shot)
                    return self.json_out({"ok": True, "shot": shot, "project": psave(p)})
                # 上一镜还没出片：先把接力意图记下来，生成时再兑现。
                # 以前这里直接报「上一镜还没有成片」，用户在剧本阶段点一下就卡住了。
                shot["relay"] = {"from": prev["id"], "at": "last"}
                shot["first_frame"] = ""      # 旧首帧会让接力失效，清掉
                psave(p)
                live = live_video_job(pid, prev["id"])
                return self.json_out({
                    "ok": True, "waiting": True, "shot": shot, "project": p,
                    "prev": prev_name, "queued": bool(live),
                    "hint": (f"「{prev_name}」正在排队/生成，出片后本镜自动接它的末帧"
                             if live else
                             f"「{prev_name}」还没生成：本镜生成时会顺手把它排上，出片后自动接末帧"),
                })

        if sub == "character":
            if method == "POST" and not rest:
                c = {"id": uid("c", 5), "name": body.get("name") or "角色",
                     "anchor": body.get("anchor", ""), "still": None,
                     "states": [], "state": None}
                p.setdefault("characters", []).append(c)
                return self.json_out({"ok": True, "character": c, "project": psave(p)})
            cid = rest[0] if rest else ""
            ch = next((c for c in p.get("characters") or [] if c["id"] == cid), None)
            if not ch:
                return self.err("角色不存在", 404)
            if method == "DELETE":
                p["characters"] = [c for c in p["characters"] if c["id"] != cid]
                return self.json_out({"ok": True, "project": psave(p)})
            if method == "PATCH":
                for k in ("name", "anchor"):
                    if k in body:
                        ch[k] = body[k]
                if body.get("still"):
                    # 坑：前端「上传状态图」只发 still，不带 state_name，于是状态一律被命名成
                    # 「状态 2」「状态 3」，而分镜里写的是 @角色：X|姿态：近景|，永远匹配不上——
                    # 用户传的姿态图等于白传，出片永远用定妆图。
                    # 兜底：没给名字就从文件名推（达哥_近景.png → 近景）。
                    sn = body.get("state_name") or state_label(Path(body["still"]), ch.get("name") or "")
                    st = ensure_char_state(ch, body["still"], sn)
                    ch["still"] = st["file"]
                    ch["state"] = st["id"]
                if body.get("state"):
                    st = next((s for s in ch.get("states") or [] if s["id"] == body["state"]), None)
                    if not st:
                        return self.err("状态不存在", 404)
                    ch["state"] = st["id"]
                    ch["still"] = st["file"]
                return self.json_out({"ok": True, "project": psave(p)})
            if len(rest) > 1 and rest[1] == "still":
                j = job_new("still", f"{p['name']} · {ch['name']} 定妆", pid,
                            {"character": cid, **body}, est=200, user=uname)
                return self.json_out({"ok": True, "job": job_view(j)})

        if sub == "import-script" and method == "POST":
            # 规范化导入别的 AI 生成的提示词：shots 数组，容错字段名/类型
            raw = body.get("shots")
            if raw is None:
                raw = body.get("data") or body.get("script") or []
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except Exception as e:
                    return self.err("JSON 解析失败：" + str(e), 400)
            if not isinstance(raw, list):
                return self.err("需要一个 shots 数组", 400)
            if body.get("mode") == "replace":
                p["shots"] = []
            created, errors = [], []
            seen_c, seen_b = [], []
            for i, item in enumerate(raw):
                if not isinstance(item, dict):
                    errors.append(f"第 {i + 1} 项不是对象，已跳过")
                    continue
                data = {}
                for k in ("title", "scene", "timeline", "audio", "prompt",
                          "duration", "seed", "first_frame", "width", "height", "place"):
                    if k in item and item[k] is not None:
                        data[k] = item[k]
                # 兼容中文常用字段名（别的 AI 可能输出「画面/时间线/音轨」）
                if not data.get("scene") and isinstance(item.get("画面"), str):
                    data["scene"] = item["画面"]
                if not data.get("timeline") and isinstance(item.get("时间线"), str):
                    data["timeline"] = item["时间线"]
                if not data.get("audio") and isinstance(item.get("音轨"), str):
                    data["audio"] = item["音轨"]
                if not data.get("title") and isinstance(item.get("标题"), str):
                    data["title"] = item["标题"]
                # 结构化引用 → 转成剧本里的引用块（@角色… / @背景…）
                # scene 里已经点过名的（很多 AI 两处都写）不再追加，否则同一角色被描述两遍、
                # 参考图也可能挂两张，白白占掉 9 张全能参考的额度。
                scene_now = data.get("scene") or ""
                have_c = [m.group(1).strip() for m in RE_CHAR_REF.finditer(scene_now)]
                have_b = [m.group(1).strip() for m in RE_BG_REF.finditer(scene_now)]
                toks = []
                for ref in (item.get("refs") or item.get("引用") or []):
                    if not isinstance(ref, dict):
                        continue
                    typ = str(ref.get("type") or ref.get("类型") or "").strip().lower()
                    nm = str(ref.get("name") or ref.get("名称") or "").strip()
                    if not nm:
                        continue
                    if typ in ("角色", "character", "char"):
                        pose = str(ref.get("pose") or ref.get("姿态") or "").strip()
                        if nm in have_c:
                            continue
                        have_c.append(nm)
                        toks.append(f"@角色：{nm}|姿态：{pose}|" if pose else f"@角色：{nm}|")
                    else:
                        if nm in have_b:
                            continue
                        have_b.append(nm)
                        toks.append(f"@背景：{nm}|")
                if toks:
                    data["scene"] = ((data.get("scene") or "").rstrip() + "\n" + " ".join(toks)).strip()
                for nm in have_c:
                    if nm not in seen_c:
                        seen_c.append(nm)
                for nm in have_b:
                    if nm not in seen_b:
                        seen_b.append(nm)
                try:
                    data["duration"] = max(2.0, min(15.0, float(data.get("duration") or 5)))
                except (TypeError, ValueError):
                    data["duration"] = 5.0
                created.append(new_shot(p, data))
            psave(p)
            # 名字对不上是最常见的「导进来之后没反应」：库里没有这个名字，
            # 生成时就不会挂参考图，画面完全不受控。这里直接把缺的名字点出来。
            have_names_c = {(c.get("name") or "").strip() for c in (p.get("characters") or [])}
            have_names_b = {(b.get("name") or "").strip() for b in (p.get("backgrounds") or [])}
            warnings = []
            miss_c = [n for n in seen_c if n not in have_names_c]
            miss_b = [n for n in seen_b if n not in have_names_b]
            if miss_c:
                n_shot = sum(1 for s in created
                             if any(n in shot_refs(s)["characters"] for n in miss_c))
                warnings.append("角色库里没有「" + "」「".join(miss_c) + "」："
                                + f"这 {n_shot} 镜不会挂角色参考图，人物形象不被锁定")
            if miss_b:
                n_shot = sum(1 for s in created
                             if any(n in shot_refs(s)["backgrounds"] for n in miss_b))
                warnings.append("背景库里没有「" + "」「".join(miss_b) + "」："
                                + f"这 {n_shot} 镜会退回项目默认背景")
            return self.json_out({"ok": True, "created": len(created),
                                  "errors": errors, "warnings": warnings, "project": p})

        if sub == "queue" and method == "POST":
            ids = body.get("shots") or []
            left = quota_left(me or {})
            if left >= 0 and len(ids) > left:
                return self.err(f"剩余生成次数不够：这次要 {len(ids)} 次，只剩 {left} 次")
            prm = ext_gen_params(body)
            explicit_omni = "use_omni_ref" in prm
            created = []
            qmap = {}
            for sid in ids:
                shot = find_shot(p, sid)
                sp = dict(prm)
                # 调用方没明确指定时逐镜判断：这一镜已经有首帧（关键帧 / 手动上传 / 末帧接力），
                # 就不要再开全能参考——否则辛苦做的关键帧会被绕开，角色和场景又对不上。
                if not explicit_omni:
                    sp["use_omni_ref"] = not bool((shot.get("first_frame") or "").strip())
                created.append(job_new("take", f"{p['name']} · {shot['title']}",
                                       pid, {"shot": sid, **sp}, est=300, user=uname))
            qmap = {x["id"]: x for x in queue_stats(fresh=True)["items"]}
            created = [job_view(j, qmap) for j in created]
            return self.json_out({"ok": True, "jobs": created})

        if sub == "final":
            fins = finals_list(p)
            if method == "POST" and not rest:
                if not any(s.get("takes") for s in (p.get("shots") or [])):
                    return self.err("还没有任何成片，先跑几个镜头")
                # 前端可以把「每镜用哪一版」一起发上来：在修片里挑好的那条
                # 不必先点「采用」再合成，成片页也能逐镜更换。
                raw = body.get("picks")
                picks = raw if isinstance(raw, dict) else {}
                j = job_new("final", f"{p['name']} · 合成成片", pid,
                            {"picks": picks}, est=90, user=uname)
                return self.json_out({"ok": True, "job": job_view(j),
                                      "superseded": j.get("superseded") or 0})
            fid = rest[0] if rest else ""
            rec = next((x for x in fins if x.get("id") == fid), None)
            if not rec:
                return self.err("没有这个成片版本", 404)
            if method == "DELETE":
                p["finals"] = [x for x in fins if x.get("id") != fid]
                if (p.get("final") or {}).get("id") == fid:
                    p["final"] = p["finals"][0] if p["finals"] else None
                rel = rec.get("file") or ""
                if rel.startswith("final/"):
                    (pdir(pid) / rel).unlink(missing_ok=True)
                return self.json_out({"ok": True, "project": psave(p)})
            if method == "POST" and rest[1:2] == ["activate"]:
                p["final"] = rec
                return self.json_out({"ok": True, "project": psave(p)})
            return self.err("unknown final action", 404)

        if sub == "export" and method == "POST":
            p = pload(pid)
            if not (p.get("final") or {}).get("file"):
                return self.err("还没有合成成片", 400)
            return self.json_out({"ok": True, "url": f"/media/{pid}/{p['final']['file']}"})

        return self.err("unknown action", 404)


# --------------------------------------------------------------------- main
def ensure_monitor() -> None:
    global MONITOR
    if MONITOR is None and comfy.server_alive(CFG):
        MONITOR = WsMonitor(CFG["base_url"], CLIENT_ID)
        MONITOR.start()


def proc_alive(pid: int) -> bool:
    """判断进程是否还活着。

    别用 os.kill(pid, 0)：Windows 上它不走「探测」语义，会直接 TerminateProcess
    把隧道自己杀掉。这里用 tasklist 查，只读不伤。
    """
    if not pid:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=6, encoding="utf-8", errors="ignore",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return str(pid) in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def tunnel_info() -> dict:
    """读 tunnel.py 落盘的状态，供界面显示外网入口。

    校园网开了设备隔离时，局域网地址对手机是死的，只有这条公网隧道能用。
    """
    try:
        d = json.loads(TUNNEL_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"url": None, "state": "off"}
    url = d.get("url")
    alive = proc_alive(int(d.get("pid") or 0)) if url else False
    return {
        "url": url if alive else None,
        "state": "up" if alive else ("dead" if url else "off"),
        "provider": d.get("provider"),
        "started": d.get("started"),
    }


def firewall_ok(port: int) -> str:
    """查 Windows 防火墙有没有为这个端口放行入站。

    返回 ok / missing / na。手机连不上十次有九次卡在这一层，
    宁可启动时多喊一句，也好过让人对着超时页发呆。
    """
    if os.name != "nt":
        return "na"
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name=ComfyStudio{port}"],
            capture_output=True, text=True, timeout=8, encoding="utf-8", errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (r.stdout or "") + (r.returncode and (r.stderr or "") or "")
        if "No rules match" in out or "没有与指定标准" in out or not out.strip():
            return "missing"
        if str(port) in out:
            return "ok"
        return "missing"
    except Exception:
        return "unknown"


def port_serving(port: int) -> bool:
    """端口上有没有东西已经在应答。

    Windows 下 SO_REUSEADDR 允许重复绑定同一端口，两个实例会互相抢请求、
    现象是「打开是同一份数据但明明点的是另一份副本」。这里主动探一次。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.35)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


_LOCK_FH = None


def acquire_instance_lock() -> bool:
    """同一端口只允许一个工坊进程（进程活多久就锁多久）。

    `port_serving()` 挡不住「两个实例同一秒启动」：它们互相探测时对方还没 bind，
    于是两个都通过检查、都绑上同一个端口。Windows 的 SO_REUSEADDR 允许重复绑定，
    之后新连接被随机分给两边 —— 表现就是「一会儿正常、一会儿 401 / Failed to fetch」，
    而且两边的内存任务队列互不可见，删除和任务状态全乱。
    这里用独占文件锁，同一秒启动也只有一个能拿到。
    """
    global _LOCK_FH
    try:
        fh = open(DATA / f".instance-{PORT}.lock", "a+")
    except OSError:
        return True                       # 连锁文件都建不了就别拦着启动了
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    _LOCK_FH = fh                         # 全局持有，进程退出才释放
    return True


def main(argv: list[str]) -> int:
    global PORT
    for i, a in enumerate(argv):
        if a in ("--port", "-p") and i + 1 < len(argv):
            PORT = int(argv[i + 1])
        if a == "--help":
            print(__doc__)
            return 0

    if not acquire_instance_lock():
        print("─" * 58)
        print(f"  端口 {PORT} 上已经有一个工坊在跑了（同一份数据只该有一个）。")
        print(f"  直接用浏览器打开 http://127.0.0.1:{PORT}")
        print(f"  想再起一个： python studio/server.py --port 8400")
        print("─" * 58)
        return 2

    if port_serving(PORT):
        print("─" * 58)
        print(f"  端口 {PORT} 上已经有一个工坊在应答了（可能是另一份副本）。")
        print(f"  直接用浏览器打开 http://127.0.0.1:{PORT}")
        print(f"  想再起一个： python studio/server.py --port 8400")
        print("─" * 58)
        return 2

    migrate_users_data()
    ensure_api_keys()
    # STUDIO_NO_WORKER=1 只给自检用：任务照进队列但不真跑，方便验证排队位次
    if os.environ.get("STUDIO_NO_WORKER") != "1":
        threading.Thread(target=worker_loop, name="jobs", daemon=True).start()
    ensure_monitor()

    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    ips = lan_ips()
    print("─" * 58)
    print("  H3 视界工坊  ·  本地视频工作台")
    print("─" * 58)
    print(f"  本机    http://127.0.0.1:{PORT}")
    if ips:
        print(f"  局域网  http://{ips[0]}:{PORT}   ← 手机同一 Wi-Fi 打开")
        if len(ips) > 1:
            print(f"          （另有 {len(ips) - 1} 个虚拟网卡地址：{', '.join(ips[1:4])}）")
    print(f"  ComfyUI {CFG['base_url']}  ({'在线' if comfy.server_alive(CFG) else '离线，生成时自动拉起'})")
    print(f"  ffmpeg  {FFMPEG}")
    print(f"  素材    {ASSETS}  (projects / library / cache)")
    if firewall_ok(PORT) == "missing":
        print("─" * 58)
        print(f"  ! 防火墙没给 {PORT} 放行，手机可能连不上。以管理员身份跑一次：")
        print(f'    netsh advfirewall firewall add rule name=ComfyStudio{PORT} '
              f'dir=in action=allow protocol=TCP localport={PORT}')
    print("─" * 58)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
