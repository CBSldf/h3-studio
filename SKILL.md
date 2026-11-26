---
name: h3-studio
description: "H3 Studio（H3 视界工坊）：把本地 ComfyUI 当渲染后端，用浏览器或 HTTP API 走完「剧本 → 角色 → 分镜 → 产线 → 修片 → 成片」六步流水线，产出多镜头视频。当用户要「用本地显卡出一段多镜头视频」「一句话剧本变成片」「批量出镜头再拼接」「改某几秒重跑」「用脚本/API 直接出片」「手机连局域网操作渲染队列」「多用户排队限额」时使用。触发词：视界工坊、H3 Studio、出片、分镜、产线、排队、局部修片、末段接力、成片导出、recipe、外置 API、ComfyUI 工作台。"
agent_created: true
version: 1.0.0
license: CC-BY-NC-4.0
author: CBSldf
---

# H3 Studio · 本地视频工坊

一块浏览器就能操作的本地出片台，后端是 ComfyUI。两条腿走路，别混着用：

| 这次要干什么 | 走哪 |
|---|---|
| 起服务、点界面、改界面、修 bug、迁数据 | **A · 工坊本体** → `docs/usage.md`、`studio/server.py` |
| 一堆素材 + 要求，要一条命令出成片 | **B · 出片 API** → `docs/agent.md`、`API.md` |

两条路共用同一套账号、配额、队列与工程目录，网页上看到的就是 API 正在跑的东西。

## A · 起服务

```bash
pip install pillow numpy imageio-ffmpeg   # 缺依赖时 launch.py 也会自动补
python studio/launch.py                   # 默认 8300，自动开浏览器
# config.json 缺了会自动生成；起来后核对 comfy_root / python / models_root
```

Windows 直接双击 `studio/start.cmd`，macOS / Linux 用 `studio/start.sh`。

- 默认账号 `admin` / `h3studio`，**首次登录立刻改密码**（顶栏头像 → 账号）。
- 手机同 Wi-Fi 直连 `http://<本机内网IP>:8300`；手机与电脑互相看不见时用 `python studio/tunnel.py`。
- 数据全在 `studio/data`（可 `STUDIO_DATA` 覆盖）与素材目录（`STUDIO_ASSETS` 覆盖），备份直接拷这两个目录。

## B · 出片 API

```bash
KEY=$(cat studio/data/apikey.txt)         # 或网页「账号」弹窗复制
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8300/api/ext/ping
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
     --data-binary @examples/recipe.json http://127.0.0.1:8300/api/ext/build
```

`build` 一条 recipe 跑完：上传素材 → 建角色 → 建分镜 → 入队 → 等完 → 拼成片，回 `final.url`。
接口全表见 `API.md`，网页端顶栏「API」按钮是同源文档（`/apidoc`）。

## 六步流水线（唯一正确的使用姿势）

1. **剧本**：画布写一句话主题 + 整体风格（会自动注入每条提示词）。
2. **角色**：外貌锚点（80 字以内的可见特征）+ 定妆图，跨镜不换脸。
3. **分镜**：一镜一卡，写「画面 / 时间线 / 音轨」，时长 2–15 秒。
4. **产线**：单卡串行队列，进度读 ComfyUI `/ws` 真实采样步数；排队第 N 位、预计等待可见。
5. **修片**：时间窗口重绘 / 末段接力 / 整段换种子，改哪段只重跑哪段。
6. **成片**：`concat -c copy` 无损拼接，成片只是「拼」，不重新编码。

## 改动须知（给未来的自己）

- 一个镜头 = 一个 take = 一个 mp4，这是整个架构的地基，别为了省磁盘去合流。
- 所有生成必须走 `scripts/comfy.py`，别在 `server.py` 里另起一条 HTTP 调用。
- 任务只能进 `JORDER` 队列串行跑，并发会抢爆显存。
- 前端 `prompt` 字段非空会覆盖 scene/timeline/audio，脚本里要保持留空。
- 加新接口就同时更新 `API.md` 与 `studio/web/apidoc.html`，否则两边会说法不一致。
