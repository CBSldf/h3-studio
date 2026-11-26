# 部署与运维

## 1. 起服务

最省事的一条：Windows 双击 `studio/start.cmd`，macOS / Linux 跑 `studio/start.sh`。
它会自己挑一个「版本 ≥ 3.10 且装了 numpy / pillow」的解释器（优先 ComfyUI 那套 venv），
缺依赖就自动装一次，然后起服务并打开浏览器。

手动起也行：

```bash
pip install pillow numpy imageio-ffmpeg
python studio/launch.py             # 默认 8300，自动开浏览器；--no-open 不开
python studio/server.py --port 8400 # 只起服务，要求当前解释器已装好依赖
```

`config.json` 第一次运行时会由 `config.example.json` 自动生成，并尽量把本机
ComfyUI 安装目录、venv 解释器、输出目录填好，生成后自己再核对一眼即可。

## 2. 配置项

`config.json`（放仓库根目录，已被 `.gitignore` 忽略）：

| 键 | 说明 |
| --- | --- |
| `base_url` / `port` | ComfyUI 地址，默认 `http://127.0.0.1:8188` |
| `comfy_root` | ComfyUI 安装目录（找节点、找模型用） |
| `python` | ComfyUI 那套 venv 的 python（`imageio-ffmpeg` 在里头） |
| `models_root` | 模型根目录（LoRA 列表从这里扫） |
| `output_dir` / `input_dir` | ComfyUI 的输出 / 输入目录 |
| `studio.port` | 工坊端口，默认 8300 |

环境变量覆盖：`STUDIO_DATA`（账号与队列）、`STUDIO_ASSETS`（工程与素材）、
`STUDIO_FFMPEG`（ffmpeg 路径）、`H3_LORA_DIR`（额外 LoRA 目录）、`COMFYUI_HOME`（ComfyUI 安装目录）。

## 3. 数据与备份

| 目录 | 内容 | 备份优先级 |
| --- | --- | --- |
| `studio/data/` | `users.json`（账号、配额）、`apikey.txt`（admin Key）、`tunnel.json` | 高 |
| `<素材目录>/projects/` | 每个工程的 `project.json` + takes / frames / stills | 最高 |
| `<素材目录>/library/` | 公共资产库 | 高 |
| `<素材目录>/cache/` | 缩略帧缓存 | 不用备，删了会重建 |

```bash
# 冷备：停服务后直接拷
tar -czf h3studio-$(date +%F).tar.gz studio/data <素材目录>/projects <素材目录>/library
```

## 4. 多用户

1. 管理员 `admin` 登录 → 顶栏「管理」。
2. 「待审」标签里通过 / 拒绝注册申请。
3. 「用户」标签里设额度（`-1` = 不限）、停用、重置已用次数、重发 API Key。
4. 每个用户独立私有资产库，互相不可见；管理员**也看不到**别人的私有库（越权返回 403）。

配额规则：出片类任务（take / keyframe / still / 修片）各扣 1 次，拼接成片与导出不扣。
批量提交会先预检额度，不够直接拒绝，不会跑一半卡住。

## 5. 局域网 / 外网访问

- 同 Wi-Fi：直接用终端打印的局域网地址。
- 手机和电脑互不可见（校园网 / 公司网的 AP 隔离）：`python studio/tunnel.py`，走 SSH 反向隧道拿公网地址，`--stop` 关掉。
- 隧道是临时的，域名会变；对外长期暴露请自己在前面挂 Nginx + HTTPS + Basic Auth，别裸奔。

## 6. 安全清单

- [ ] 首次登录改掉 `admin / h3studio`
- [ ] `studio/data/` 不进版本库（`.gitignore` 已排除）
- [ ] `apikey.txt` 不截图、不发群
- [ ] 公网暴露前加反向代理鉴权
- [ ] 定期清 `studio/data/jobs.json`、`<素材目录>/cache/`
- [ ] 账号停用比删除安全（删了它的私有库会变成孤儿目录）

## 7. 性能

- 单卡串行是刻意的：两条视频同时上 GPU 会互相抢显存，反而都变慢。
- 显存吃紧时优先降 `quality` 到 `native`、缩 `duration`，最后才减 `steps`（<6 会明显崩坏）。
- 长片建议按镜头分段出，最后统一拼；别一条 15 秒硬扛。

## 8. 排错

| 日志/现象 | 处理 |
| --- | --- |
| 双击 `start.cmd` 窗口一闪就没 / 报 `ModuleNotFoundError: numpy` | PATH 上的 `python` 是老版本或没装依赖。新版 `launch.py` 会自动换一个解释器；仍失败就按窗口里那段提示，把 `config.json` 的 `python` 指向一个 3.10+ 且装了 `numpy pillow` 的 exe |
| `需要 Python 3.10 或更高版本` | 装新版 Python，或用 `studio/launch.py` 启动（它会挑） |
| `ModuleNotFoundError: comfy` | 目录结构被改了，`scripts/comfy.py` 必须在 `studio/` 的上一级 |
| `ffmpeg 失败` | `STUDIO_FFMPEG` 指向可用 ffmpeg，或 `pip install -U imageio-ffmpeg` |
| 端口被占 | `netstat -ano | findstr 8300`，杀掉旧进程或 `--port` 换端口 |
| 手机连不上 | 防火墙放行端口：`netsh advfirewall firewall add rule name=H3Studio dir=in action=allow protocol=TCP localport=8300` |
| 队列不动 | ComfyUI 掉线；`GET /api/ext/ping` 看 `comfy_alive` |
