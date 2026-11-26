# 部署与运维

## 1. 起服务

```bash
pip install pillow numpy imageio-ffmpeg
cp config.example.json config.json
python studio/launch.py            # 默认 8300，自动开浏览器
python studio/server.py --port 8400 # 只起服务，不自动开浏览器
```

Windows 双击 `studio/start.cmd` 等价于 `launch.py`。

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
| `ModuleNotFoundError: comfy` | 目录结构被改了，`scripts/comfy.py` 必须在 `studio/` 的上一级 |
| `ffmpeg 失败` | `STUDIO_FFMPEG` 指向可用 ffmpeg，或 `pip install -U imageio-ffmpeg` |
| 端口被占 | `netstat -ano | findstr 8300`，杀掉旧进程或 `--port` 换端口 |
| 手机连不上 | 防火墙放行端口：`netsh advfirewall firewall add rule name=H3Studio dir=in action=allow protocol=TCP localport=8300` |
| 队列不动 | ComfyUI 掉线；`GET /api/ext/ping` 看 `comfy_alive` |
