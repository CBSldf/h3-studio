#!/usr/bin/env python3
"""把工坊挂到公网 —— SSH 反向隧道，零依赖、免注册。

校园网普遍开了客户端隔离（AP isolation）或每台设备独立 VLAN，
同一个 SSID 下的手机和电脑也互相看不见：本机能开、手机一直转圈超时，
而这一层在电脑上改不了。反向隧道让流量先绕到公网服务器再回来，
于是手机用 4G、热点、别的 Wi-Fi 都能打开。

用法
    python tunnel.py                # 起隧道，打印 https 地址（会写 data/tunnel.json）
    python tunnel.py --provider serveo
    python tunnel.py --stop         # 停掉
    python tunnel.py --status

原理
    ssh -R 80:localhost:8300 <provider>
    服务端把分配到的域名打到 stdout，这里实时抓出来落盘，
    工坊前端再通过 /api/tunnel 读它，就能直接显示外网二维码。

注意
    隧道是临时的：程序退出、网络抖动就会断，域名也会换。用完记得 --stop，
    别把本地工作台一直挂在公网上（没有登录鉴权）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATE = DATA / "tunnel.json"
PORT = int(os.environ.get("STUDIO_PORT") or 8300)

# 按顺序尝试：localhost.run 不插警告页；serveo 做兜底。
PROVIDERS = {
    "localhost.run": {
        "host": "nokey@localhost.run",
        "pattern": r"https://[a-z0-9]+\.(?:app\.)?lhr\.life",
        "hint": "无需注册，一般没有中间页",
    },
    "serveo": {
        "host": "serveo.net",
        "pattern": r"https://[a-z0-9\-]+\.serveousercontent\.com",
        "hint": "免费版首次访问会有一个「继续」提示页，点一次即可",
    },
}


def find_ssh() -> str | None:
    """优先用 Git 自带的 ssh（参数更贴近 Linux 习惯），退回系统 OpenSSH。"""
    for c in (shutil.which("ssh"), r"C:\Windows\System32\OpenSSH\ssh.exe",
              r"C:\Program Files\Git\usr\bin\ssh.exe"):
        if c and Path(c).is_file():
            return c
    return None


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state(d: dict) -> None:
    """原子写状态。Windows 上目标文件正被 server 读取时 os.replace 会 PermissionError，
    这里重试几次就够了——写失败不该影响隧道本身。"""
    DATA.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(d, ensure_ascii=False, indent=2)
    tmp = STATE.with_name(f"tunnel.{os.getpid()}.tmp")
    last: Exception | None = None
    for _ in range(6):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, STATE)
            return
        except Exception as e:
            last = e
            time.sleep(0.12)
    if last:
        print(f"（状态写入失败，不影响隧道本身：{last}）")


def kill_pid(pid: int) -> bool:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


def stop() -> int:
    st = read_state()
    pid = st.get("pid")
    if pid:
        kill_pid(int(pid))
        print(f"已停隧道 (pid {pid}): {st.get('url', '')}")
    else:
        print("当前没有在跑的隧道")
    write_state({"url": None, "pid": None, "state": "stopped"})
    return 0


def build_cmd(ssh: str, prov: dict) -> list[str]:
    """-n 是关键：ssh 继承到父进程的 stdin，父进程一旦关掉管道，
    ssh 读到 EOF 就当成会话结束、干净退出（exit 0），隧道无声消失。
    把 stdin 接到 /dev/null，它就再也不理会那个管道了。"""
    return [
        ssh,
        "-n",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ServerAliveInterval=20",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=15",
        "-T",
        "-R", f"80:localhost:{PORT}",
        prov["host"],
    ]


def stop_requested() -> bool:
    """--stop 会把 state 写成 stopped；超进程读到这个标记就不许重连。"""
    return (read_state() or {}).get("state") in ("stopped", "closed")


def start(provider_name: str, wait: float = 25.0, retries: int = 0) -> int:
    ssh = find_ssh()
    if not ssh:
        print("找不到 ssh.exe。Windows 10+ 自带：设置 → 应用 → 可选功能 → OpenSSH 客户端")
        return 2
    prov = PROVIDERS[provider_name]
    cmd = build_cmd(ssh, prov)
    pat = re.compile(prov["pattern"])

    print(f"· 提供商 {provider_name}（{prov['hint']}）")
    print(f"· 转发   本机 {PORT} → 公网 80")

    attempt = 0
    while True:
        attempt += 1
        url_holder: dict[str, str | None] = {"url": None}
        lines: list[str] = []
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, encoding="utf-8", errors="ignore")

        def pump(p=proc, holder=url_holder, buf=lines):
            assert p.stdout is not None
            for line in p.stdout:
                buf.append(line.rstrip())
                m = pat.search(line)
                if m and not holder["url"]:
                    holder["url"] = m.group(0)
                    write_state({
                        "url": m.group(0), "pid": p.pid, "provider": provider_name,
                        "port": PORT, "state": "up",
                        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    print()
                    print("  公网地址  " + m.group(0))
                    print("  手机扫码  " + m.group(0) + "/?phone=1")
                    print("           （浏览器里打开上面这个带 ?phone=1 的地址，会直接出二维码）")
                    print()

        threading.Thread(target=pump, daemon=True).start()

        deadline = time.time() + wait
        while time.time() < deadline and url_holder["url"] is None and proc.poll() is None:
            time.sleep(0.3)

        if url_holder["url"] is None:
            # 没拿到域名：把服务端原话回显，方便判断是被限流还是网络挡了
            proc.terminate()
            print("× 没拿到公网域名，服务端输出：")
            for ln in lines[-8:]:
                print("    " + ln)
            if provider_name == "localhost.run":
                print("  → localhost.run 常见是短时间内重复连接触发限流，换 serveo 再试：")
                print(f"    python {Path(__file__).name} --provider serveo")
            write_state({"url": None, "pid": None, "provider": provider_name, "state": "failed"})
            return 1

        print("· 隧道已建立，按 Ctrl+C 或 python tunnel.py --stop 结束")
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            print("\n停止中…")
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            write_state({"url": None, "pid": None, "provider": provider_name, "state": "closed"})
            return 0

        if stop_requested():
            break
        if retries and attempt > retries:
            print(f"× 已重连 {retries} 次仍断，放弃")
            break
        backoff = min(5 + attempt * 2, 20)
        print(f"! 隧道断开（exit {code}），{backoff}s 后自动重连（第 {attempt + 1} 次）")
        time.sleep(backoff)

    write_state({"url": None, "pid": None, "provider": provider_name, "state": "closed"})
    return 0


def proc_alive(pid: int) -> bool:
    """探测进程存活。Windows 上绝不能用 os.kill(pid, 0)——那会直接 TerminateProcess。"""
    if not pid:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                               capture_output=True, text=True, timeout=6,
                               encoding="utf-8", errors="ignore",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return str(pid) in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def status() -> int:
    st = read_state()
    if not st.get("pid"):
        print("没有在跑的隧道")
        return 0
    pid = int(st["pid"])
    alive = proc_alive(pid)
    print(f"状态   {'在跑' if alive else '已退出'}")
    print(f"地址   {st.get('url')}")
    print(f"pid    {pid}   提供商 {st.get('provider')}   起于 {st.get('started')}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="工坊公网隧道（SSH 反向，免注册）")
    ap.add_argument("--provider", default="localhost.run", choices=list(PROVIDERS),
                    help="隧道提供商，默认 localhost.run")
    ap.add_argument("--stop", action="store_true", help="停掉当前隧道")
    ap.add_argument("--status", action="store_true", help="查看隧道状态")
    ap.add_argument("--wait", type=float, default=25.0, help="等域名的秒数")
    ap.add_argument("--retries", type=int, default=0,
                    help="断开后自动重连次数，0=一直重连（默认）")
    a = ap.parse_args(argv)
    if a.stop:
        return stop()
    if a.status:
        return status()
    return start(a.provider, a.wait, a.retries)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
