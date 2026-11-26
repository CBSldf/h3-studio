#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""comfy.py — 通过 HTTP API 控制本地 ComfyUI（不依赖界面、不需要鼠标自动化）。

常用：
    python comfy.py status                      # 服务与显卡状态
    python comfy.py start                       # 没在跑就拉起 headless 服务
    python comfy.py models diffusion_models     # 列出某目录下的模型
    python comfy.py nodes --grep h3             # 搜索节点
    python comfy.py run assets/workflows/h3_t2v.json --prompt "..." --duration 5
    python comfy.py convert my_ui.json -o api.json

只依赖 Python 标准库。配置见同目录上一级的 config.json，可用环境变量
COMFYUI_URL / COMFYUI_HOME / COMFYUI_PYTHON / COMFYUI_OUTPUT / COMFYUI_INPUT 覆盖。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# 本机地址永远不该走代理：很多环境（公司网、沙箱、Clash 等）会注入
# http_proxy/https_proxy，一次疏忽就会把 127.0.0.1:8188 送到代理，拿到 502。
for _v in ("NO_PROXY", "no_proxy"):
    _cur = os.environ.get(_v, "")
    if "127.0.0.1" not in _cur:
        os.environ[_v] = ",".join(x for x in ("127.0.0.1", "localhost", "::1", _cur) if x)

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(SKILL_DIR, "config.json")
STATE_DIR = os.path.join(SKILL_DIR, ".state")
SERVER_LOG = os.path.join(STATE_DIR, "server.log")

DEFAULT_ROOTS = [
    os.environ.get("COMFYUI_HOME") or "",      # 自己指定的安装目录优先
    r"C:/Comfy-Desktop/ComfyUI-Installs/ComfyUI/ComfyUI",
    os.path.expanduser("~/ComfyUI"),
    r"D:/ComfyUI", r"C:/ComfyUI",
    r"D:/ComfyUI_windows_portable/ComfyUI",
    r"C:/ComfyUI_windows_portable/ComfyUI",
]

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

INSTANCES_PATH = os.path.join(STATE_DIR, "instances.json")


def _inst_key(root):
    return os.path.normcase(os.path.abspath(root)).replace(os.sep, "/")


def instances() -> dict:
    """{comfy_root: {"port": N}}——记住每套安装上次用的端口。

    只设 COMFYUI_HOME 指到副实例时，请求必须发到副实例的端口，
    否则会静默打到主实例上（跑的是别人的模型目录）。
    """
    try:
        with open(INSTANCES_PATH, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def remember_port(root, port):
    if not root:
        return
    reg = instances()
    reg[_inst_key(root)] = {"port": int(port),
                            "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(INSTANCES_PATH, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def port_free(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", int(port))) != 0


# ------------------------------------------------------------------- config
def load_config() -> dict:
    cfg = {}
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            print(f"[warn] 读取 config.json 失败：{e}", file=sys.stderr)
    cfg.setdefault("base_url", "http://127.0.0.1:8188")

    for env, key in (("COMFYUI_URL", "base_url"), ("COMFYUI_HOME", "comfy_root"),
                     ("COMFYUI_PYTHON", "python"), ("COMFYUI_OUTPUT", "output_dir"),
                     ("COMFYUI_INPUT", "input_dir")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    home_env = os.environ.get("COMFYUI_HOME")

    if not cfg.get("comfy_root"):
        for root in DEFAULT_ROOTS:
            if os.path.isfile(os.path.join(root, "main.py")):
                cfg["comfy_root"] = root
                break
    root = cfg.get("comfy_root")
    if root:
        if not cfg.get("python"):
            for cand in (os.path.join(root, ".venv", "Scripts", "python.exe"),
                         os.path.join(root, ".venv", "bin", "python"),
                         os.path.join(os.path.dirname(root), "standalone-env", "python.exe")):
                if os.path.isfile(cand):
                    cfg["python"] = cand
                    break
        if not cfg.get("python"):
            cfg["python"] = sys.executable
        cfg.setdefault("output_dir", os.path.join(os.path.dirname(root), "output"))
        cfg.setdefault("input_dir", os.path.join(root, "input"))
        cfg.setdefault("extra_model_paths",
                       os.path.join(SKILL_DIR, "assets", "extra_model_paths.yaml"))
        if home_env:
            # 用 COMFYUI_HOME 指向另一套安装时，不要沿用主实例的模型清单，
            # 优先用 installer 为这套安装单独生成的那份
            tag = re.sub(r"[^A-Za-z0-9]+", "_", os.path.basename(root.rstrip("\\/"))).strip("_")
            for cand in (os.path.join(SKILL_DIR, "assets", f"extra_model_paths_{tag}.yaml"),
                         os.path.join(root, "extra_model_paths.yaml")):
                if os.path.isfile(cand):
                    cfg["extra_model_paths"] = cand
                    break
            # 端口也跟着切到这套安装上次用的那个，别静默打到主实例
            if not os.environ.get("COMFYUI_URL"):
                rec = instances().get(_inst_key(root)) or {}
                if rec.get("port"):
                    cfg["port"] = int(rec["port"])
                    cfg["base_url"] = f"http://127.0.0.1:{int(rec['port'])}"
        shared = os.path.join(os.path.dirname(root), "..", "ComfyUI-Shared")
        if os.path.isdir(shared):
            cfg.setdefault("output_dir", os.path.join(shared, "output"))
            cfg.setdefault("input_dir", os.path.join(shared, "input"))
    cfg.setdefault("port", 8188)
    cfg.setdefault("client_id", "workbuddy-comfyui-api")
    return cfg


# --------------------------------------------------------------------- http
# 本机请求不能走系统代理：很多环境（公司网络、沙箱、Clash 之类）会注入
# http_proxy/https_proxy，urllib 默认会把 127.0.0.1:8188 也送到代理，
# 结果拿下 502 Bad Gateway，看起来像"ComfyUI 挂了"。
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open(url_or_req, **kw):
    url = url_or_req.full_url if isinstance(url_or_req, urllib.request.Request) else url_or_req
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in _LOCAL_HOSTS:
        return _NO_PROXY_OPENER.open(url_or_req, **kw)
    return urllib.request.urlopen(url_or_req, **kw)


def _req(cfg, path, data=None, timeout=60, method=None):
    url = cfg["base_url"].rstrip("/") + path
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with _open(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw.decode("utf-8")) if raw else None


def get(cfg, path, timeout=60):
    return _req(cfg, path, timeout=timeout)


def post(cfg, path, data, timeout=120):
    return _req(cfg, path, data, timeout=timeout)


def server_alive(cfg) -> bool:
    # 只吞网络类异常：如果这里吞掉编程错误（比如 URL 解析写错），
    # 会表现为"服务端明明起来了却一直探活失败"，极难排查。
    try:
        get(cfg, "/system_stats", timeout=3)
        return True
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return False


# ---------------------------------------------------------------- server ops
def start_server(cfg, wait=360, quiet=False, port=None, output_dir=None,
                 input_dir=None, log_path=None):
    port = int(port or cfg["port"])
    if port != int(cfg["port"]):
        cfg = dict(cfg, port=port, base_url=f"http://127.0.0.1:{port}")
    if server_alive(cfg):
        remember_port(cfg.get("comfy_root"), cfg["port"])
        if not quiet:
            print(f"服务已在运行：{cfg['base_url']}")
        return True
    root = cfg.get("comfy_root")
    if not root or not os.path.isfile(os.path.join(root, "main.py")):
        print("找不到 ComfyUI 安装目录，请在 config.json 里填写 comfy_root。", file=sys.stderr)
        return False
    # 端口被占但不是 ComfyUI（典型：上一次的实例被 IDE/沙箱回收后留下的监听），
    # 直接换下一个空闲端口，否则会一直等到超时。
    if not port_free(port):
        for alt in range(port + 1, port + 11):
            if port_free(alt):
                if not quiet:
                    print(f"端口 {port} 被别的进程占着，改用 {alt}", file=sys.stderr)
                port = alt
                cfg = dict(cfg, port=port, base_url=f"http://127.0.0.1:{port}")
                break
        else:
            print(f"端口 {port} 被占用，且附近没有空闲端口", file=sys.stderr)
            return False
    os.makedirs(STATE_DIR, exist_ok=True)
    log_file = log_path or SERVER_LOG
    os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
    cmd = [cfg["python"], "main.py",
           "--port", str(port),
           "--output-directory", output_dir or cfg["output_dir"],
           "--input-directory", input_dir or cfg["input_dir"],
           "--disable-auto-launch"]
    yml = cfg.get("extra_model_paths")
    if yml and os.path.isfile(yml):
        cmd += ["--extra-model-paths-config", yml]
    if not quiet:
        print("启动：" + " ".join(cmd))
        print(f"日志：{log_file}")
    log = open(log_file, "ab", buffering=0)
    kwargs = {}
    if os.name == "nt":
        DETACHED = 0x00000008
        kwargs["creationflags"] = DETACHED
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, cwd=root, stdout=log, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, **kwargs)
    t0 = time.time()
    last = 0
    while time.time() - t0 < wait:
        if server_alive(cfg):
            remember_port(cfg.get("comfy_root"), port)
            if not quiet:
                print(f"服务就绪（{time.time() - t0:.0f}s）：{cfg['base_url']}")
            return True
        if not quiet and time.time() - last >= 20:
            last = time.time()
            print(f"  … 等服务就绪 {time.time() - t0:.0f}s（冷启动首次要加载自定义节点，1~3 分钟正常）",
                  file=sys.stderr, flush=True)
        time.sleep(2)
    # 超时不一定真失败：有的机器启到一半，进程还在
    if server_alive(cfg):
        remember_port(cfg.get("comfy_root"), port)
        if not quiet:
            print(f"服务就绪（{time.time() - t0:.0f}s）：{cfg['base_url']}")
        return True
    print(f"服务启动超时（{wait}s），查看日志：{log_file}", file=sys.stderr)
    return False


def ensure_server(cfg, quiet=True, wait=360):
    if server_alive(cfg):
        return True
    if not quiet:
        print("服务未运行，正在启动…", file=sys.stderr)
    return start_server(cfg, wait=wait, quiet=quiet)


# ------------------------------------------------------------- workflow ops
def looks_like_ui(wf: dict) -> bool:
    return "nodes" in wf and "links" in wf and not all(
        isinstance(v, dict) and "class_type" in v for v in wf.values())


def wf_path(p):
    """把工作流参数解析成真实路径。

    允许三种写法，省得记 cwd：绝对路径 / `assets/workflows/x.json` / 只写 `x.json`。
    """
    base = os.path.basename(p)
    cwfs = os.path.join(SKILL_DIR, "assets", "workflows")
    for c in (p, os.path.join(os.getcwd(), p), os.path.join(SKILL_DIR, p),
              os.path.join(cwfs, base), base):
        if os.path.isfile(c):
            return os.path.abspath(c)
    try:
        avail = ", ".join(sorted(f for f in os.listdir(cwfs) if f.endswith(".json")))
    except Exception:
        avail = "(读不到)"
    raise SystemExit(f"找不到工作流：{p}\n可用：{avail}")


def load_workflow(cfg, path):
    path = wf_path(path)
    with open(path, encoding="utf-8") as f:
        wf = json.load(f)
    if looks_like_ui(wf):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from ui_to_api import convert_workflow, load_object_info
        info = load_object_info(cfg["base_url"], os.path.join(STATE_DIR, "object_info.json"))
        wf, warns = convert_workflow(wf, info)
        for w in warns:
            print(f"[convert] {w}", file=sys.stderr)
        print(f"[convert] 已把 UI 工作流转换为 API 格式（{len(wf)} 个节点）", file=sys.stderr)
    return wf


def _select(keys, selector: str):
    if selector.startswith("#"):
        want = selector[1:]
        return [k for k in keys if k == want]
    if selector.startswith("^"):
        return []  # 由上层按 title 处理
    cls = selector.lstrip("~")
    return [k for k in keys if k.split(":")[-1] == cls or False]


def apply_patch(wf: dict, selector: str, field: str, value):
    hits = []
    if selector.startswith("#") or selector.isdigit():
        key = selector.lstrip("#")
        if key in wf:
            hits = [key]
    elif selector.startswith("^"):
        needle = selector[1:]
        hits = [k for k, v in wf.items()
                if needle.lower() in str(v.get("_meta", {}).get("title", "")).lower()]
    else:
        cls = selector.lstrip("~")
        hits = [k for k, v in wf.items() if v.get("class_type") == cls]
    if not hits:
        return 0
    for k in hits:
        wf[k]["inputs"][field] = value
    return len(hits)


def apply_field_everywhere(wf: dict, field, value, max_hits=None, follow=True):
    """把 field 改成 value。

    遇到同名输入是**连线**（`["源节点", 槽位]`）时不能直接写数字——那等于毁掉连线。
    此时若源头是可写常量的 Primitive 类节点，就改源头；否则跳过（保持连线语义）。
    典型场景：官方 YuE2 蓝图把 `EmptyYuE2LatentAudio.seconds` 连到文本编码器的
    实际秒数输出，写死数字会让 latent 与条件帧数错位，采样直接报错。
    """
    n = 0
    for node in wf.values():
        if field not in node["inputs"]:
            continue
        cur = node["inputs"][field]
        if isinstance(cur, list):
            src = wf.get(str(cur[0])) if len(cur) == 2 else None
            if (follow and src and str(src.get("class_type", "")).startswith("Primitive")):
                for k2, v2 in src.get("inputs", {}).items():
                    if not isinstance(v2, list):
                        src["inputs"][k2] = value
                        n += 1
                        break
            continue
        node["inputs"][field] = value
        n += 1
        if max_hits and n >= max_hits:
            break
    return n


def parse_value(raw: str):
    if raw.startswith("@file:"):
        with open(raw[6:], encoding="utf-8") as f:
            return f.read()
    if raw == "@stdin":
        return sys.stdin.read()
    try:
        return json.loads(raw)
    except Exception:
        return raw


def snap_frames(seconds: float) -> int:
    f = max(5, int(round(seconds * 24)))
    k = -(-(f - 5) // 17)  # ceil
    return 17 * k + 5


def patch_workflow(wf, args) -> list[str]:
    notes = []
    for item in args.set or []:
        if "=" not in item:
            raise SystemExit(f"--set 需要 SEL.FIELD=VALUE 形式：{item}")
        left, raw = item.split("=", 1)
        if "." not in left:
            raise SystemExit(f"--set 缺少字段名：{left}")
        sel, field = left.rsplit(".", 1)
        n = apply_patch(wf, sel, field, parse_value(raw))
        notes.append(f"{left} -> {n} 处" if n else f"{left} 未命中（检查选择器/字段名）")

    def first_field(cands):
        for c in cands:
            keys = [k for k, v in wf.items() if c in v["inputs"]]
            if keys:
                return c, keys
        return None, []

    if args.prompt:
        c, keys = first_field(["prompt", "text", "positive"])
        if c:
            # 只改一个节点，避免把 negative/其他文本一起覆盖
            wf[keys[0]]["inputs"][c] = args.prompt
            notes.append(f"prompt -> {keys[0]}.{c}")
    if args.negative:
        n = apply_field_everywhere(wf, "negative", args.negative, max_hits=1)
        notes.append(f"negative -> {n} 处")
    if args.style:
        n = apply_field_everywhere(wf, "style", args.style)
        notes.append(f"style -> {n} 处")
    if args.lyrics:
        n = apply_field_everywhere(wf, "lyrics", args.lyrics)
        notes.append(f"lyrics -> {n} 处")
    if args.seed is not None:
        n = 0
        for f in ("seed", "noise_seed"):
            n += apply_field_everywhere(wf, f, args.seed)
        notes.append(f"seed={args.seed} -> {n} 处")
    if args.steps:
        n = apply_field_everywhere(wf, "steps", args.steps)
        notes.append(f"steps={args.steps} -> {n} 处")
    if args.width:
        n = apply_field_everywhere(wf, "width", args.width)
        notes.append(f"width={args.width} -> {n} 处")
    if args.height:
        n = apply_field_everywhere(wf, "height", args.height)
        notes.append(f"height={args.height} -> {n} 处")
    if args.fps:
        n = apply_field_everywhere(wf, "fps", args.fps)
        notes.append(f"fps={args.fps} -> {n} 处")
    if args.duration:
        seconds = float(args.duration)
        frames = snap_frames(seconds)
        n = apply_field_everywhere(wf, "length", frames)
        if n:
            notes.append(f"duration={seconds:g}s -> {frames} 帧")
        else:
            # 音频工作流：max_duration 是上限，实际长度由文本编码按歌词算出来。
            # 因此只改上限，不去动（已连线的）seconds。
            n_max = apply_field_everywhere(wf, "max_duration", seconds)
            n_sec = apply_field_everywhere(wf, "seconds", seconds)
            if n_max or n_sec:
                notes.append(f"duration={seconds:g}s -> 音频上限 {n_max or n_sec} 处")
            else:
                notes.append(f"duration={seconds:g}s 未命中（该工作流没有 length/max_duration/seconds 输入）")
    if args.prefix:
        n = apply_field_everywhere(wf, "filename_prefix", args.prefix)
        notes.append(f"filename_prefix={args.prefix} -> {n} 处")
    return notes


# ------------------------------------------------------------------- submit
def submit(cfg, wf):
    payload = {"prompt": wf, "client_id": cfg["client_id"] + "-" + uuid.uuid4().hex[:8]}
    try:
        return post(cfg, "/prompt", payload)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            data = json.loads(body)
        except Exception:
            raise SystemExit(f"提交失败 HTTP {e.code}: {body[:2000]}")
        print("提交被拒绝，节点错误：", file=sys.stderr)
        for node_id, err in (data.get("node_errors") or {}).items():
            cls = err.get("class_type")
            for m in err.get("errors", []):
                print(f"  #{node_id} {cls}: {m.get('message')} | {m.get('details')}", file=sys.stderr)
        if data.get("error"):
            print(f"  error: {json.dumps(data['error'], ensure_ascii=False)[:800]}", file=sys.stderr)
        raise SystemExit(1)


def wait_job(cfg, prompt_id, timeout=3600, quiet=False):
    t0 = time.time()
    last = 0
    dead = 0
    while True:
        try:
            hist = get(cfg, f"/history/{prompt_id}", timeout=30)
            dead = 0
        except Exception:
            hist = {}
            dead += 1
            # 服务没了就别傻等到超时：连续 15 次（约 30s）连不上就报错退出
            if dead >= 15:
                raise SystemExit(
                    f"服务已断开（{cfg['base_url']}），任务 {prompt_id} 状态未知。"
                    "\n  重跑 `python comfy.py start`，或用 `python comfy.py queue` 看是否还在。")
        if prompt_id in hist:
            return hist[prompt_id], time.time() - t0
        if time.time() - t0 > timeout:
            raise SystemExit(f"等待超时（{timeout}s），任务 {prompt_id} 仍在队列，可用 cancel 取消")
        if not quiet and time.time() - last >= 10:
            last = time.time()
            try:
                q = get(cfg, "/queue", timeout=10)
                running = len(q.get("queue_running", []))
                pending = len(q.get("queue_pending", []))
            except Exception:
                running = pending = -1
            print(f"  … 运行中 {time.time() - t0:.0f}s（执行中 {running} / 排队 {pending}）", flush=True)
        time.sleep(2)


def collect_outputs(hist) -> list[dict]:
    files = []
    for node_id, out in (hist.get("outputs") or {}).items():
        if not isinstance(out, dict):
            continue
        for key, val in out.items():
            if not isinstance(val, list):
                continue
            for item in val:
                if isinstance(item, dict) and item.get("filename"):
                    files.append({**item, "node": node_id, "kind": key})
    return files


def download(cfg, files, out_dir, prefix=""):
    os.makedirs(out_dir, exist_ok=True)
    saved = []
    for f in files:
        q = urllib.parse.urlencode({
            "filename": f["filename"],
            "subfolder": f.get("subfolder", ""),
            "type": f.get("type", "output"),
        })
        url = cfg["base_url"].rstrip("/") + "/view?" + q
        name = f["filename"]
        if prefix and not name.startswith(prefix):
            name = f"{prefix}_{name}"
        dest = os.path.join(out_dir, os.path.basename(name))
        with _open(url, timeout=600) as r, open(dest, "wb") as fh:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
        saved.append({"path": os.path.abspath(dest), "bytes": os.path.getsize(dest),
                      "kind": f.get("kind"), "node": f.get("node")})
    return saved


# ------------------------------------------------------------------- cmds
def cmd_status(cfg, args):
    alive = server_alive(cfg)
    info = {"base_url": cfg["base_url"], "alive": alive}
    if alive:
        stats = get(cfg, "/system_stats")
        sysinfo = stats.get("system", {})
        dev = (stats.get("devices") or [{}])[0]
        q = get(cfg, "/queue")
        info.update({
            "comfyui_version": sysinfo.get("comfyui_version"),
            "device": dev.get("name"),
            "vram_total_gb": round((dev.get("vram_total") or 0) / 1024**3, 1),
            "vram_free_gb": round((dev.get("vram_free") or 0) / 1024**3, 1),
            "queue_running": len(q.get("queue_running", [])),
            "queue_pending": len(q.get("queue_pending", [])),
        })
    info["comfy_root"] = cfg.get("comfy_root")
    info["output_dir"] = cfg.get("output_dir")
    print(json.dumps(info, ensure_ascii=False, indent=2))


def cmd_start(cfg, args):
    port = int(args.port or cfg["port"])
    root = cfg.get("comfy_root")
    # 副实例场景：目标端口可能正被主实例占着，换一个空闲端口，别把请求打到别人身上
    if os.environ.get("COMFYUI_HOME") and not os.environ.get("COMFYUI_URL"):
        rec = instances().get(_inst_key(root)) or {}
        if not rec.get("port") and not port_free(port):
            p = port + 1
            while p < port + 40 and not port_free(p):
                p += 1
            print(f"[port] {port} 已被别的实例占用，改用 {p}", file=sys.stderr)
            port = p
    ok = start_server(cfg, wait=args.wait, quiet=False, port=port)
    sys.exit(0 if ok else 1)


def cmd_models(cfg, args):
    folders = get(cfg, "/models")
    if args.folder:
        folders = [f for f in folders if f == args.folder]
        if not folders:
            raise SystemExit(f"没有这个模型目录；可用：{get(cfg, '/models')}")
    result = {}
    for folder in folders:
        try:
            result[folder] = get(cfg, f"/models/{urllib.parse.quote(folder)}")
        except Exception as e:
            result[folder] = f"<读取失败: {e}>"
    if args.folder:
        print(json.dumps(result[folders[0]], ensure_ascii=False, indent=2))
    else:
        print(json.dumps({k: v for k, v in result.items() if v}, ensure_ascii=False, indent=2))


def cmd_nodes(cfg, args):
    info = get(cfg, "/object_info", timeout=120)
    if args.schema:
        node = info.get(args.schema)
        if not node:
            raise SystemExit(f"没有节点 {args.schema}")
        print(json.dumps({
            "class_type": args.schema,
            "display_name": node.get("display_name"),
            "category": node.get("category"),
            "output": node.get("output"),
            "output_name": node.get("output_name"),
            "input": node.get("input"),
        }, ensure_ascii=False, indent=2))
        return
    pat = re.compile(args.grep or "", re.I)
    rows = []
    for name, node in sorted(info.items()):
        if pat.search(name) or pat.search(str(node.get("display_name", ""))):
            ins = [k for k in (node.get("input", {}).get("required") or {})]
            rows.append({"class_type": name, "display": node.get("display_name"),
                         "output": node.get("output"), "required": ins})
    print(json.dumps(rows, ensure_ascii=False, indent=2))


def cmd_convert(cfg, args):
    wf = load_workflow(cfg, args.workflow)
    text = json.dumps(wf, ensure_ascii=False, indent=2)
    if args.output:
        parent = os.path.dirname(os.path.abspath(args.output))
        os.makedirs(parent, exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"已写入 {args.output}（{len(wf)} 个节点）")
    else:
        print(text)


def cmd_run(cfg, args):
    if getattr(args, "scene", None):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import evolve
        evolve.apply_scene(cfg, args)
    elif not args.workflow:
        raise SystemExit("请指定工作流文件，或用 --scene <场景名>")
    if not ensure_server(cfg, quiet=args.quiet):
        sys.exit(1)
    wf = load_workflow(cfg, args.workflow)
    notes = patch_workflow(wf, args)
    if notes and not args.quiet:
        for n in notes:
            print(f"  [patch] {n}", file=sys.stderr)
    if args.dry:
        print(json.dumps(wf, ensure_ascii=False, indent=2))
        return
    res = submit(cfg, wf)
    pid = res.get("prompt_id")
    if not args.quiet:
        print(f"已提交 prompt_id={pid}", file=sys.stderr, flush=True)
    hist, elapsed = wait_job(cfg, pid, timeout=args.timeout, quiet=args.quiet)
    status = (hist.get("status") or {}).get("status_str", "success")
    files = collect_outputs(hist)
    out_dir = args.out
    if not out_dir:
        active = cfg.get("active_workspace")
        if active:
            try:
                out_dir = ws_load(cfg, active)["output_dir"]
            except SystemExit:
                out_dir = None
        out_dir = out_dir or os.path.join(os.getcwd(), "outputs")
    saved = download(cfg, files, out_dir, args.prefix or "") if files else []
    summary = {
        "prompt_id": pid,
        "status": status,
        "elapsed_sec": round(elapsed, 1),
        "saved": saved,
        "outputs_raw": files,
    }
    if status != "success":
        msgs = (hist.get("status") or {}).get("messages") or []
        summary["messages"] = msgs[-6:]
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"状态：{status}｜耗时 {summary['elapsed_sec']}s")
        for s in saved:
            print(f"  {s['path']}  ({s['bytes'] / 1024 / 1024:.1f} MB)")
        if not saved:
            print("  没有产物；检查工作流里是否有 Save 类节点")
        if status != "success":
            for m in (summary.get("messages") or []):
                if isinstance(m, (list, tuple)) and m and m[0] == "execution_error":
                    d = m[1] if len(m) > 1 and isinstance(m[1], dict) else {}
                    print(f"  节点 #{d.get('node_id')} {d.get('node_type')}: "
                          f"{d.get('exception_type', '')} {d.get('exception_message', '')}".rstrip())
                elif isinstance(m, (list, tuple)) and m:
                    print(f"  {m[0]}: {json.dumps(m[1:], ensure_ascii=False)[:300]}")
    if status != "success":
        sys.exit(2)


def cmd_evolve(cfg, args):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import evolve
    rest = args.rest or []
    if not rest or rest[0] in ("-h", "--help"):
        rest = ["--help"]
    evolve.main(cfg, rest)


def cmd_upload(cfg, args):
    ensure_server(cfg)
    path = os.path.abspath(args.file)
    boundary = "----comfy" + uuid.uuid4().hex
    with open(path, "rb") as f:
        content = f.read()
    body = b""
    for key, val in (("type", "input"), ("overwrite", "true")):
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    fname = os.path.basename(path)
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{fname}\"\r\n"
             f"Content-Type: application/octet-stream\r\n\r\n").encode() + content + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(cfg["base_url"].rstrip("/") + "/upload/image", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with _open(req, timeout=300) as r:
        res = json.loads(r.read().decode())
    if res.get("subfolder"):
        res["ref"] = f"{res['subfolder']}/{res['name']}"
    else:
        res["ref"] = res["name"]
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_queue(cfg, args):
    q = get(cfg, "/queue")
    summary = {
        "running": [r[1] for r in q.get("queue_running", [])],
        "pending": [r[1] for r in q.get("queue_pending", [])],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_cancel(cfg, args):
    if args.all:
        post(cfg, "/queue", {"clear": True})
        post(cfg, "/interrupt", {})
        print("已清空队列并中断当前任务")
    elif args.prompt_id:
        post(cfg, "/queue", {"delete": [args.prompt_id]})
        print(f"已从队列删除 {args.prompt_id}")
    else:
        post(cfg, "/interrupt", {})
        print("已中断当前任务")


def cmd_history(cfg, args):
    h = get(cfg, "/history?max_items=" + str(args.n))
    rows = []
    for pid, item in h.items():
        files = collect_outputs(item)
        rows.append({
            "prompt_id": pid,
            "status": (item.get("status") or {}).get("status_str"),
            "outputs": [f.get("filename") for f in files],
        })
    print(json.dumps(rows, ensure_ascii=False, indent=2))


def cmd_log(cfg, args):
    if not os.path.isfile(SERVER_LOG):
        raise SystemExit("还没有本 skill 启动的日志（服务可能是桌面版启动的）")
    with open(SERVER_LOG, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - args.bytes))
        sys.stdout.write(f.read().decode("utf-8", "replace"))


# ------------------------------------------------------------- workspaces
WS_META = "workspace.json"


def raw_post(cfg, path, body: bytes, timeout=60, content_type="application/json"):
    """给 /userdata 用：直接把原始字节写上去，不做 JSON 包装。"""
    url = cfg["base_url"].rstrip("/") + path
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": content_type}, method="POST")
    with _open(req, timeout=timeout) as r:
        raw = r.read()
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except Exception:
        return text.strip()


def raw_get(cfg, path, timeout=60):
    url = cfg["base_url"].rstrip("/") + path
    req = urllib.request.Request(url, headers={})
    with _open(req, timeout=timeout) as r:
        return r.read()


def workspaces_dir(cfg):
    d = cfg.get("workspaces_dir") or os.path.join(SKILL_DIR, "workspaces")
    os.makedirs(d, exist_ok=True)
    return d


def ws_dir(cfg, name):
    if not re.fullmatch(r"[\w\u4e00-\u9fa5.\- ]{1,64}", name or ""):
        raise SystemExit(f"工作区名不合法：{name!r}（字母数字下划线中文，勿带 / \\）")
    return os.path.join(workspaces_dir(cfg), name)


def ws_load(cfg, name):
    meta = os.path.join(ws_dir(cfg, name), WS_META)
    if not os.path.isfile(meta):
        raise SystemExit(f"没有这个工作区：{name}（先 workspace new {name}）")
    with open(meta, encoding="utf-8") as f:
        return json.load(f)


def ws_list_local(cfg):
    root = workspaces_dir(cfg)
    out = []
    for n in sorted(os.listdir(root)):
        d = os.path.join(root, n)
        meta = os.path.join(d, WS_META)
        if os.path.isdir(d) and os.path.isfile(meta):
            try:
                with open(meta, encoding="utf-8") as f:
                    m = json.load(f)
            except Exception:
                m = {}
            wf = os.path.join(d, "workflows")
            m.update({"name": n, "path": d,
                      "workflows": sorted(os.listdir(wf)) if os.path.isdir(wf) else []})
            out.append(m)
    return out


def ws_push(cfg, name):
    """把工作区里的工作流推到 ComfyUI 的 user 目录，界面左侧就能看到。"""
    d = ws_dir(cfg, name)
    wfdir = os.path.join(d, "workflows")
    if not os.path.isdir(wfdir):
        return {"pushed": [], "note": "工作区没有 workflows 目录"}
    pushed, failed = [], []
    for fn in sorted(os.listdir(wfdir)):
        if not fn.lower().endswith(".json"):
            continue
        with open(os.path.join(wfdir, fn), "rb") as f:
            body = f.read()
        rel = f"workflows/{name}/{fn}"
        try:
            raw_post(cfg, "/userdata/" + urllib.parse.quote(rel, safe=""), body)
            pushed.append(rel)
        except Exception as e:
            failed.append({"file": fn, "error": str(e)[:160]})
    return {"pushed": pushed, "failed": failed}


def ws_pull(cfg, name):
    d = ws_dir(cfg, name)
    wfdir = os.path.join(d, "workflows")
    os.makedirs(wfdir, exist_ok=True)
    listing = get(cfg, "/userdata?dir=" + urllib.parse.quote(f"workflows/{name}") + "&recurse=true")
    saved = []
    for rel in listing or []:
        path = f"workflows/{name}/{rel}"
        try:
            raw = raw_get(cfg, "/userdata/" + urllib.parse.quote(path, safe=""))
        except Exception:
            continue
        with open(os.path.join(wfdir, os.path.basename(rel)), "wb") as f:
            f.write(raw)
        saved.append(os.path.basename(rel))
    return {"pulled": saved}


def cmd_workspace(cfg, args):
    action = args.action
    if action == "list":
        local = ws_list_local(cfg)
        server_ws = []
        try:
            listing = get(cfg, "/userdata?dir=workflows&recurse=true", timeout=10) or []
            server_ws = sorted({x.split("/")[0] for x in listing if "/" in x})
        except Exception:
            pass
        info = {"workspaces_dir": workspaces_dir(cfg), "local": local,
                "server_grouped": server_ws,
                "active": cfg.get("active_workspace")}
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(f"工作区根目录：{workspaces_dir(cfg)}")
            if not local:
                print("  （还没有工作区；用 workspace new <名字> 建一个）")
            for w in local:
                mark = "*" if w["name"] == cfg.get("active_workspace") else " "
                print(f" {mark} {w['name']:<18s} 工作流 {len(w.get('workflows') or [])} 个  "
                      f"产出 {w.get('output_dir','')}")
            if server_ws:
                print(f"ComfyUI 里已注册的分组：{', '.join(server_ws)}")
        return

    name = args.name
    if not name:
        raise SystemExit("需要工作区名字")

    if action == "new":
        d = ws_dir(cfg, name)
        for sub in ("input", "output", "workflows"):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        meta = {"name": name, "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "input_dir": os.path.join(d, "input").replace(os.sep, "/"),
                "output_dir": os.path.join(d, "output").replace(os.sep, "/"),
                "note": args.note or ""}
        with open(os.path.join(d, WS_META), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        copied = []
        for src in (args.workflow or []):
            if os.path.isdir(src):
                for fn in os.listdir(src):
                    if fn.lower().endswith(".json"):
                        shutil.copy2(os.path.join(src, fn), os.path.join(d, "workflows", fn))
                        copied.append(fn)
            elif os.path.isfile(src):
                shutil.copy2(src, os.path.join(d, "workflows", os.path.basename(src)))
                copied.append(os.path.basename(src))
        pushed = {}
        if ensure_server(cfg):
            pushed = ws_push(cfg, name)
        print(json.dumps({"created": d, "copied": copied, "push": pushed},
                         ensure_ascii=False, indent=2))
        return

    if action == "use":
        ws_load(cfg, name)
        with open(CONFIG_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        raw["active_workspace"] = name
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        print(f"当前工作区切换为 {name}；run 的默认产出目录变为 "
              f"{ws_load(cfg, name)['output_dir']}")
        return

    if action == "sync":
        ws_load(cfg, name)
        ensure_server(cfg)
        res = ws_pull(cfg, name) if args.pull else ws_push(cfg, name)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if action == "serve":
        meta = ws_load(cfg, name)
        port = args.port or int(cfg["port"]) + 1
        ok = start_server(cfg, wait=args.wait, port=port,
                          output_dir=meta["output_dir"], input_dir=meta["input_dir"],
                          log_path=os.path.join(ws_dir(cfg, name), "server.log"))
        print(json.dumps({"ok": ok, "url": f"http://127.0.0.1:{port}",
                          "output_dir": meta["output_dir"],
                          "log": os.path.join(ws_dir(cfg, name), "server.log")},
                         ensure_ascii=False, indent=2))
        sys.exit(0 if ok else 1)

    if action == "rm":
        d = ws_dir(cfg, name)
        if not os.path.isdir(d):
            raise SystemExit(f"没有这个工作区：{name}")
        if not args.yes:
            print(f"将删除 {d}（含 {sum(len(f) for _,_,f in os.walk(d))} 个文件）。"
                  f"确认请加 --yes")
            sys.exit(2)
        shutil.rmtree(d)
        print(f"已删除 {d}")
        return

    raise SystemExit(f"未知动作：{action}")


# --------------------------------------------------------------- 新子命令
def cmd_catalog(cfg, args):
    import catalog
    argv = ["list"]
    if args.task:
        argv += ["--task", args.task]
    if args.vram:
        argv += ["--vram", str(args.vram)]
    if args.json:
        argv.append("--json")
    catalog.main(argv)


def cmd_need(cfg, args):
    import catalog
    r = catalog.need(cfg, wf_path(args.workflow))
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if r["missing"]:
        sys.exit(3)


def cmd_get(cfg, args):
    """按 catalog 条目下载模型；默认只出计划，加 --yes 才真下。"""
    import catalog
    import hub
    p = catalog.plan(cfg, args.model)
    todo = [f for f in p["files"] if not f["installed"]
            and (args.with_optional or not f.get("optional"))]
    skipped_optional = [f for f in p["files"] if not f["installed"] and f.get("optional")]
    if not todo:
        print(f"{p['label']} 必需文件已经装齐，可以直接用。")
        if skipped_optional:
            print("跳过可选文件：" + ", ".join(f["name"] for f in skipped_optional)
                  + "（要一起下加 --with-optional）")
        return
    total = sum(f["size"] for f in todo)
    plan = {"model": p["key"], "label": p["label"], "files": [
        {"target": f["target"], "name": f["name"], "size": f["size"],
         "repo": f["repo"], "path": f["path"], "optional": f.get("optional")}
        for f in todo], "total_bytes": total, "total_human": hub.human(total)}
    if skipped_optional:
        plan["skipped_optional"] = [{"name": f["name"], "size": f["size"]}
                                    for f in skipped_optional]
    if not args.yes:
        print(json.dumps({**plan, "confirm": "尚未下载。确认后加 --yes 执行。"},
                         ensure_ascii=False, indent=2))
        sys.exit(2)
    root = hub.models_root(cfg)
    files = [{"repo": f["repo"], "path": f["path"], "target": f["target"],
              "name": f["name"], "size": f["size"]} for f in todo]
    r = hub.pull_files(cfg, files, root, jobs=args.jobs, quiet=args.quiet,
                       dry=args.dry, verify_sha=not args.no_sha)
    print(json.dumps({**plan, "result": r}, ensure_ascii=False, indent=2))


def cmd_learn(cfg, args):
    import learner
    ensure_server(cfg, quiet=args.quiet)
    r = learner.learn(cfg, args.keyword, out=args.out, prefer=args.template,
                      task=args.task)
    if args.smoke and r["ready"]:
        s = learner.smoke(cfg, r["workflow"], out_dir=args.out_dir)
        print(json.dumps({"smoke": s}, ensure_ascii=False, indent=2))
    sys.exit(0 if r["ready"] else 3)


def cmd_inspect(cfg, args):
    import learner
    ensure_server(cfg, quiet=getattr(args, 'quiet', True))
    learner.cmd_inspect(cfg, args)


def cmd_discover(cfg, args):
    import learner
    ensure_server(cfg, quiet=getattr(args, 'quiet', True))
    learner.cmd_discover(cfg, args)


def cmd_install(cfg, args):
    import installer
    argv = [args.action or "check"]
    for k in ("dir", "cuda", "models_dir"):
        v = getattr(args, k, None)
        if v:
            argv += [f"--{k.replace('_', '-')}", v]
    for flag in ("dry", "yes", "skip_torch", "no_config", "json", "fast"):
        if getattr(args, flag, False):
            argv.append("--" + flag.replace("_", "-"))
    installer.main(argv)


# -------------------------------------------------------------------- main
def build_parser(cfg):
    ap = argparse.ArgumentParser(description="控制本地 ComfyUI 的 API 客户端")
    ap.add_argument("--url", default=None, help="覆盖 ComfyUI 地址")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="服务/显卡/队列状态").set_defaults(func=cmd_status)

    p = sub.add_parser("start", help="启动 headless 服务（已在跑则跳过）")
    p.add_argument("--wait", type=int, default=360)
    p.add_argument("--port", type=int, help="指定端口；副实例建议另开一个")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("models", help="列出模型")
    p.add_argument("folder", nargs="?", help="checkpoints / loras / diffusion_models …")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("nodes", help="搜索节点或查看节点 schema")
    p.add_argument("--grep", default="", help="按名称模糊搜索")
    p.add_argument("--schema", help="查看某个节点的完整输入定义")
    p.set_defaults(func=cmd_nodes)

    p = sub.add_parser("convert", help="UI 工作流转 API 格式")
    p.add_argument("workflow")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_convert)

    p = sub.add_parser("run", help="提交工作流并等待产物")
    p.add_argument("workflow", nargs="?", help="工作流文件；与 --scene 二选一")
    p.add_argument("--scene", help="使用已验收场景的正式工作流（自动注入场景默认参数）")
    p.add_argument("--set", action="append", metavar="SEL.FIELD=VALUE",
                   help="改参数，选择器：#节点id / ~节点类名 / ^标题关键字")
    p.add_argument("--prompt")
    p.add_argument("--negative")
    p.add_argument("--style")
    p.add_argument("--lyrics")
    p.add_argument("--seed", type=int)
    p.add_argument("--steps", type=int)
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--fps", type=float)
    p.add_argument("--duration", type=float, help="秒；视频自动换算 17k+5 帧")
    p.add_argument("--prefix", help="产物文件名前缀")
    p.add_argument("--out", help="产物保存目录（默认 ./outputs）")
    p.add_argument("--timeout", type=int, default=3600)
    p.add_argument("--dry", action="store_true", help="只打印改好的工作流，不提交")
    p.add_argument("--json", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true")
    p.set_defaults(func=cmd_run)

    # ---- 场景化自我升级 ----
    p = sub.add_parser("evolve", help="场景化工作流自我升级（list/match/start/trial/accept/...）")
    p.add_argument("rest", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_evolve)

    p = sub.add_parser("upload", help="上传图片到 ComfyUI input（供 LoadImage 用）")
    p.add_argument("file")
    p.set_defaults(func=cmd_upload)

    sub.add_parser("queue", help="查看队列").set_defaults(func=cmd_queue)

    p = sub.add_parser("cancel", help="中断当前任务 / 清空队列")
    p.add_argument("prompt_id", nargs="?")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("history", help="最近任务")
    p.add_argument("-n", type=int, default=5)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("log", help="查看服务日志尾部")
    p.add_argument("--bytes", type=int, default=4000)
    p.set_defaults(func=cmd_log)

    # ---- 模型选型与下载 ----
    p = sub.add_parser("catalog", help="看模型目录（按任务/显存推荐）")
    p.add_argument("--task", help="t2v/i2v/t2i/music/sfx 或中文（视频/图片/音乐）")
    p.add_argument("--vram", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_catalog)

    p = sub.add_parser("get", help="下载某模型的全部文件（默认只出计划）")
    p.add_argument("model")
    p.add_argument("--yes", action="store_true", help="确认下载")
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--with-optional", action="store_true",
                   help="连 optional 文件一起下（默认只下必需文件）")
    p.add_argument("--dry", action="store_true")
    p.add_argument("--no-sha", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("need", help="检查工作流缺哪些模型")
    p.add_argument("workflow")
    p.set_defaults(func=cmd_need)

    # ---- 自学与探查 ----
    p = sub.add_parser("learn", help="从官方模板自动生成可跑工作流")
    p.add_argument("keyword", help="模型 key 或家族关键词，如 wan-2.2-t2v / qwen-image")
    p.add_argument("--task")
    p.add_argument("--template")
    p.add_argument("--out")
    p.add_argument("--out-dir", help="--smoke 的产物目录")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true", help="不打印启动进度")
    p.set_defaults(func=cmd_learn)

    p = sub.add_parser("inspect", help="解析权重文件，判断类型与加载方式")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("discover", help="侦查某家族节点的参数与约束")
    p.add_argument("--grep", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_discover)

    # ---- 安装 ----
    p = sub.add_parser("install", help="从零安装 ComfyUI（check/plan/install）")
    p.add_argument("action", nargs="?", default="check",
                   choices=["check", "plan", "install"])
    p.add_argument("--dir")
    p.add_argument("--cuda", default="auto")
    p.add_argument("--models-dir")
    p.add_argument("--dry", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--skip-torch", action="store_true")
    p.add_argument("--no-config", action="store_true")
    p.add_argument("--fast", action="store_true", help="check 时跳过联网检测")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_install)

    # ---- 工作区 ----
    p = sub.add_parser("workspace", help="工作区：new/list/use/sync/serve/rm")
    p.add_argument("action", choices=["new", "list", "use", "sync", "serve", "rm"])
    p.add_argument("name", nargs="?")
    p.add_argument("--workflow", action="append", help="建工作区时带入的工作流文件/目录")
    p.add_argument("--note")
    p.add_argument("--pull", action="store_true", help="sync 时从 ComfyUI 拉回本地")
    p.add_argument("--port", type=int, help="serve 的端口（默认 8189）")
    p.add_argument("--wait", type=int, default=360)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_workspace)
    return ap


def main(argv=None):
    cfg = load_config()
    ap = build_parser(cfg)
    args = ap.parse_args(argv)
    if getattr(args, "url", None):
        cfg["base_url"] = args.url
    try:
        args.func(cfg, args)
    except urllib.error.URLError as e:
        print(f"连不上 ComfyUI（{cfg['base_url']}）：{e}\n先运行 python comfy.py start", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
