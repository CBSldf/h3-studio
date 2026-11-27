# H3 Studio · 本地视频工坊

> 把本地 ComfyUI 当渲染后端，用浏览器或 HTTP API 走完
> **剧本 → 角色 → 分镜 → 产线 → 修片 → 成片** 的六步流水线。
> 零框架、零前端构建、纯标准库 HTTP 服务，手机同 Wi-Fi 也能直接操作。

仓库：<https://gitee.com/CBSldf/h3-studio>（主）· <https://github.com/CBSldf/h3-studio>（GitHub 镜像，由 Gitee 自动推送同步）　作者：**CBSldf** · 许可：**CC BY-NC 4.0**（署名 + 非商业，商用请联系作者）

---

## 它解决什么问题

用 ComfyUI 直接出多镜头视频，最烦的是三件事：换镜头就换脸、改一秒钟要重跑全片、排队和进度全靠盯终端。

H3 Studio 的做法很土但有效：

- **一个镜头 = 一个 take = 一个 mp4**。成片只是把这些片段拼起来，改哪段只重跑哪段。
- **角色锚点 + 定妆图**。锚点文字每次注入提示词，关键帧拿正脸图当首帧，跨镜不换脸。
- **单卡串行队列**。同一时刻只有一条视频在 GPU 上，进度直连 ComfyUI `/ws` 读真实采样步数。
- **外置 API**。一条 recipe 从素材跑到成片，脚本 / AI Agent 不用读源码就能用。

## 界面

**首页** —— 一张画布一行进度；右上角常驻额度、ComfyUI 状态、手机扫码与 API 文档入口。

![首页](docs/images/home.jpg)

**网页工作流** —— 左边六步画布，中间当前阶段（这里是分镜），右边是选中镜头的首帧锚定、快捷动作与生成参数。一镜一卡，卡上直接标着时长、尺寸和 take 数。

![网页工作流](docs/images/workflow.jpg)

**成片** —— 按镜头顺序拼接各自「采用」的版本，改某一段只重跑那一段，其余直接复用缓存。

![成片](docs/images/final.jpg)

**手机端** —— 电脑与手机同一 Wi-Fi，打开终端打印的局域网地址即可；布局自动切单列，修片区间能直接用手指拖。

<p align="center"><img src="docs/images/mobile.jpg" width="320" alt="手机端工作流"></p>

## 特性

| 模块 | 说明 |
| --- | --- |
| 网页工坊 | 画布式六步编辑、资产库、镜头卡、修片区间拖选，手机响应式 |
| 多用户 | 注册 → 管理员审核 → 限额（按次）→ 资产隔离（私有 / 公共 / 待审） |
| 排队进度 | 「第 N 位 · 前方 X 个 · 约 Y 分」，按提交顺序而非时间戳排序 |
| 局部修片 | 时间窗口重绘 / 末段接力 / 整段换种子三条路线 |
| 外置 API | `X-API-Key` 认证，`/api/ext/*` 全套，含 `build` 一条式全流程 |
| 零依赖服务 | 只用 Python 标准库，`pillow / numpy / imageio-ffmpeg` 是图像与抽帧必需 |

## 环境要求

- Python 3.10+
- 一套能跑通 MiniMax H3 工作流的 ComfyUI（含模型与自定义节点）
- `pip install pillow numpy imageio-ffmpeg`
- ffmpeg（`imageio-ffmpeg` 自带一份，或设 `STUDIO_FFMPEG` 指自己的）

## 快速开始

最省事：Windows 双击 `studio/start.cmd`，macOS / Linux 跑 `studio/start.sh`。
启动器会自己挑一个合规的 Python（3.10+ 且装了依赖，优先 ComfyUI 那套 venv），
缺依赖自动装，第一次还会按本机环境生成 `config.json`。

想手动来：

```bash
# 主仓库（Gitee，国内快）
git clone https://gitee.com/CBSldf/h3-studio.git && cd h3-studio
# GitHub 镜像（内容与本仓库完全一致，海外或习惯 GitHub 的用这个）
# git clone https://github.com/CBSldf/h3-studio.git && cd h3-studio
pip install pillow numpy imageio-ffmpeg

python studio/launch.py        # config.json 缺了会自动生成，起来后再核对 comfy_root / python
```

浏览器会自动打开 <http://127.0.0.1:8300>。

- 默认账号 `admin` / `h3studio` —— **第一次登录就去顶栏头像里改密码**。
- 手机和电脑同一 Wi-Fi 时，打开终端打印的局域网地址即可（响应式，能拖修片区间）。
- 校园网 / 公司网设备互不可见时：`python studio/tunnel.py` 走反向隧道拿公网地址。

## 目录结构

```
h3-studio/
├── SKILL.md                  Agent 调用入口（装了就是技能，clone 下来就是项目）
├── API.md                    外置 API 规格（真源）
├── config.example.json       ComfyUI 路径样例（第一次启动会自动生成 config.json）
├── studio/
│   ├── server.py             HTTP 服务 + 队列 + 账号 + 外置 API（全部逻辑）
│   ├── launch.py             启动器（挑 python、补依赖、开浏览器）
│   ├── start.cmd             Windows 双击启动
│   ├── start.sh              macOS / Linux 启动
│   ├── tunnel.py             反向隧道，给手机跨网访问
│   ├── data/                 账号、队列、隧道状态（运行时生成，不进版本库）
│   └── web/                  前端：index.html / app.js / style.css / apidoc.html
├── scripts/comfy.py          ComfyUI 客户端（提交、轮询、下载、抽帧）
├── assets/workflows/         API 格式工作流（h3_t2v / h3_i2v / h3_omni_ref ...）
├── docs/
│   ├── usage.md              网页六步流水线操作手册
│   ├── agent.md              Agent / 脚本出片手册
│   ├── deploy.md             部署、多用户、审核、备份、安全
│   └── images/               README 里的界面截图
└── examples/recipe.json      一条最小 recipe，可直接 POST
```

## 出片 API 三十秒版

```bash
KEY=$(cat studio/data/apikey.txt)
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:8300/api/ext/ping

curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
     --data-binary @examples/recipe.json \
     http://127.0.0.1:8300/api/ext/build
```

返回里的 `final.url` 就是成片。全量接口看 [API.md](API.md)，网页顶栏「API」按钮是同一份文档。

## 作为 Agent 技能使用

本仓库根目录的 `SKILL.md` 就是技能定义。把它放进 Agent 的技能目录即可（例如 WorkBuddy 的 `~/.workbuddy/skills/h3-studio/`），
Agent 会自动按「A 起服务 / B 出片 API」两条路径工作，不必读源码、不必猜参数。

## 仓库与镜像

| 位置 | 地址 | 说明 |
| --- | --- | --- |
| Gitee（主） | <https://gitee.com/CBSldf/h3-studio> | 所有提交先到这里，issue / PR 也请提到这里 |
| GitHub（镜像） | <https://github.com/CBSldf/h3-studio> | 由 Gitee 的推送镜像自动同步，内容与主仓库逐提交一致，**请勿在 GitHub 侧直接改**（会被下次同步覆盖） |

## 更新日志

### 2026-11-27 · 真机跑通全链路，修 9 个问题

拿一份 5 镜剧本、4 个素材（定妆图 + 三视图 + 质感参考 + 背景海报），用真实浏览器点击把「放素材 → 写锚点 → 关键帧 → 视频 → 修片采用 → 合成」完整跑了一遍，1 镜真出片，边跑边修：

**出片链路**
- **关键帧白生成**（最严重）：点过「关键帧」再生成视频，画面仍从空白起手，`frames/` 里的关键帧完全没被用到。首帧选择改成「本镜显式首帧 → 角色＋场景合成 → 背景 → 兜底」，已有首帧时不再自动合成顶掉它。
- **「全能参考」静默吃掉首帧**：勾选状态会被浏览器记住，下次生成就算有首帧也不走 I2VA。现在本镜已有首帧时默认不勾，弹窗里随勾选实时说明「全能参考 → 首帧不参与 / I2VA → 从首帧起手」。
- 外貌锚点不足时的报错改成能照着做的提示：至少 30 字、建议 80、去哪个面板写、写哪六项。

**角色与资产**
- 修「锚点输入了但生成仍报 0 字」：输入只写服务端、没同步前端状态，一切换阶段就被读回旧值。现在先更新本地再防抖落盘。
- 生成前先查锚点长度，不够直接跳到「角色」页并聚焦输入框，输入框下方实时显示字数（够了绿、不够红）。
- 资产库素材新增两个落点：**加为角色状态图**（不动定妆图，适合三视图 / 质感参考）和**设为背景**（同名只换图，不重复建）。
- 资产库新增**「从本地导入」**，手机可直接选相册或文件，不再只能靠拖拽（触屏根本没有拖放）。

**手机端**
- 长按不再弹浏览器原生菜单（保存图片 / 新标签页打开），改成应用自己的四行面板：设为定妆图 / 加为状态图 / 设为背景 / 设为当前镜首帧。
- 修长按抬手时那次「幽灵点击」落到面板第一行、误触发重命名的问题。
- 窄屏改两列三行，六步节点在 390px 宽的屏上完整可见（原来只看到半张，右侧被切掉）。
- 老项目里与定妆图重复的状态图，显示成「定妆」。

**稳定性**
- 浏览器关页或切节点导致的连接中断，不再往终端刷异常堆栈。

### 2026-11-27 · 导入与拖放

- JSON 导入兼容代码围栏、前后说明文字、全角标点、尾逗号；同一镜里角色 / 背景不再重复追加；缺哪些角色或背景会明确告警，而不是等到生成才静默不挂参考图。
- 图片拖进画布不再依赖临时状态类，支持直接拖本地文件（自动上传再放入），空画布也会铺开节点。
- 资产库加加载骨架与上传占位，打开抽屉不再是一片空白。

### 2026-11-26 · 首个开源版本

- 六步流水线（剧本 / 角色 / 分镜 / 产线 / 修片 / 成片）、外置 API、多用户与配额。

## 合规与边界

- 本仓库**不包含任何第三方角色、影视、游戏素材**，`assets/` 里只有 ComfyUI 工作流图（JSON）。
- 仓库内所有模型名称、工作流命名均为中性描述，不含他人 IP、艺名或二创角色名。
- 你用自己的素材、自己下载的模型产出内容，版权与合规责任在你自己。
- MiniMax H3、ComfyUI 等名称归各自权利人所有，本项目与它们没有隶属关系。

详见 [NOTICE.md](NOTICE.md)。

## 许可证

**CC BY-NC 4.0** —— 可以自由使用、修改、分发，但必须保留作者署名 **CBSldf** 与仓库出处，且不得用于商业目的。
商业授权请联系作者。详见 [LICENSE](LICENSE) 与 [LICENSE-COMMERCIAL.md](LICENSE-COMMERCIAL.md)。
