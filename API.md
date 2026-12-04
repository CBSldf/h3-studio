# H3 视界工坊 · 外置 API 规格（v1）

> 网页版同一份文档：`http://<host>:8300/apidoc`
> 这份文件给脚本和 AI 读：按它调一次 `POST /api/ext/build` 就能从「素材 + 提示词」拿到成片，
> 不需要读 `server.py`。

## 认证

每个账号一把 Key，请求头 `X-API-Key: h3k_...`（或 `?key=` 调试用）。
Admin 的 Key 落盘在 `studio/data/apikey.txt`；普通用户在网页右上角头像里复制，管理员可在「管理」面板查看/更换。

Key 携带身份：配额、工程归属、私有资产都按 Key 对应的账号算。

```bash
KEY=$(cat studio/data/apikey.txt)
BASE=http://127.0.0.1:8300
curl -s -H "X-API-Key: $KEY" $BASE/api/ext/ping
```

## 端点

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/ext/ping` | 账号、额度、ComfyUI 是否在线、我的队列 |
| GET | `/api/ext/queue` | 全局队列 + 每条位次/等待 |
| GET | `/api/ext/projects` | 我的画布 |
| GET | `/api/ext/project/{pid}` | 画布详情（角色、分镜、成片地址、final） |
| GET | `/api/ext/job/{jid}` | 单任务状态 + `pos/ahead/eta_sec` |
| GET | `/api/ext/wait?ids=a,b&timeout=900` | 阻塞等一批任务（≤3600s） |
| POST | `/api/ext/project` | 建空画布 `{name,aspect,style,logline,group}` |
| POST | `/api/ext/asset?pid=&name=` | 裸二进制上传，回 `rel` |
| POST | `/api/ext/character` | `{pid,name,anchor,images[],state_name}` |
| POST | `/api/ext/shot` | `{pid, shots:[…]}` 或单镜 |
| POST | `/api/ext/generate` | `{pid, shots:"all"|[sid], quality, lora, …}` |
| POST | `/api/ext/final` | `{pid}` 同步拼接（默认用各镜「采用」版） |
| POST | `/api/ext/build` | **一条 recipe 全流程**（建→素材→角色→分镜→排队→等→拼） |
| POST | `/api/ext/delete` | `{pid}` |

产物读取：`/media/{pid}/{rel}`（工程）、`/asset/{rel}`（公共库）、`/uasset/{rel}`（私有库），都认 `X-API-Key`，支持 Range。

### 画布分类

分类只是贴在每个 `project.json` 上的一个自由标签（`group`，≤24 字），没有独立的表，
所以「新建 / 改名 / 合并 / 取消」都是围绕这个字段做的：

| 方法 | 路径 | 作用 |
|---|---|---|
| PATCH | `/api/project/{pid}` | `{"group":"前传系列"}` 设置分类，空串 = 未分类 |
| POST | `/api/projgroups` | `{"from":"旧名","to":"新名"}` 批量改名/合并；`to` 留空 = 全部移出分类 |

`GET /api/state` 的 `projects[]` 和 `GET /api/ext/projects` 都会带 `group` 字段，
前端按它分组显示、组内分页（每页 6 张）、可折叠。

**空分类**（建好了但还没有画布）只存在浏览器 localStorage（`h3.projGroups`），
服务端不存空组——分类名一旦没有任何画布引用，就没有地方可挂。所以网页上新建的空分类
换台机器看不到，把画布移进去之后它才真正落到 `project.json` 里。

```bash
# 把「前传系列」整组改名成「梁圣宇宙」
curl -X POST "$BASE/api/projgroups" -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
     -d '{"from":"前传系列","to":"梁圣宇宙"}'
```

### 末帧接力（上一镜还没出片时）

`POST /api/project/{pid}/shot/{sid}/chain`：把上一镜的最后一帧设成本镜首帧。

上一镜还没成片时**不会报错**，而是把接力意图记在 `shot.relay` 上：

```json
{ "ok": true, "waiting": true, "prev": "上一镜标题", "queued": true,
  "hint": "「上一镜标题」正在排队/生成，出片后本镜自动接它的末帧" }
```

之后点生成（`POST .../shot/{sid}/gen`）时：

- 上一镜已有成片 → 任务一开始就抽末帧、写进 `first_frame`，走 I2VA；
- 上一镜还在排队 → 本镜任务**让回队尾**（状态回到 `queued`，phase 写「等 X 出片，先让出任务位」），
  等它跑完再自动接帧，不算失败、不丢任务；
- 上一镜根本没任务 → `gen` 会顺手把它排上，并在返回里带 `relay_note` 说明；
- 已经有首帧（关键帧 / 手动上传）→ 接力意图自动作废，不会被末帧覆盖。

等太久的兜底：按**时间**算（默认 45 分钟），超时才停下报中文错误，提示先确认上一镜能不能正常生成。
让位不是立刻回队，而是隔 4–20 秒（逐次退避）再回 —— 否则队列空的时候 worker 会马上又取到自己，
几毫秒就把让位次数烧完，用户看到的是「等了 20 轮还没等到」，其实上一镜才刚开始跑。

> 上一镜如果刚才失败过，报错里会带上它的失败原因（`（它上一次生成失败：…）`），
> 不用再去产线翻历史。

### 删除画布

`DELETE /api/project/{pid}`

- 先停掉这张画布名下排队/在跑的任务（排队中的直接摘掉并退配额），避免 worker 往已删目录写文件；
- 再删 `project.json` —— 列表靠它认画布，删掉之后这张立刻从 `/api/state` 消失；
- 最后删工程目录（成片、帧）。目录里如果有文件正被别的程序占着（比如正在播放的成片），
  会返回 `{ok:true, left_files:N, warn:"…"}`：画布已经没了，但磁盘上还剩 N 个文件，关掉播放器再删一次即可。
- 画布本来就不存在 → 返回 `{ok:true, gone:true}`，调用方当成功处理即可（别拿它当失败重试）。

> 同一个端口只允许一个工坊进程（`data/.instance-<port>.lock` 独占锁）。
> 端口探测挡不住「两个实例同一秒启动」：Windows 的 SO_REUSEADDR 允许重复绑定，
> 两个进程会互相抢连接，表现是「一会儿正常、一会儿 401 / Failed to fetch」，删除和任务状态全乱。


## 配音（IndexTTS-2.5 克隆音色）

细节见 `studio/VOICE.md`。要点：音色 = 一段真人参考音频；几句话就能克隆；情绪与音色
解耦；`target` 给出「这句可用几秒」，服务端自动算 `duration_factor` 把它塞进镜头。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/voice` | 音色库 + 引擎状态 + 情绪预设（引擎没起也能列） |
| POST | `/api/voice/start` | 拉起配音服务并把模型读进显存（首次 1–2 分钟） |
| POST | `/api/voice/tts` | `{pid, sid, line, text, voice, emo, emo_alpha, offset, target, fit}` |
| POST | `/api/voice/register` | `{name, wav_b64 \| wav_path, gender, tag}` 注册新音色 |
| POST | `/api/voice/voicerm` | `{pid, sid, line}` 删一句；不给 `line` 删整镜配音 |

```bash
# 克隆一把嗓子（3–10 秒 wav）
B64=$(base64 -w0 my_voice.wav)
curl -s -X POST $BASE/api/voice/register -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' -d "{\"name\":\"我的嗓子\",\"wav_b64\":\"$B64\"}"

# 给某镜第 0 句配音，可用 3.2 秒
curl -s -X POST $BASE/api/voice/tts -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' -d '{"pid":"pb08eaf","sid":"s92f1af","line":0,
  "text":"克劳德，第一版做了什么？","voice":"dario06","emo":"平静","target":3.2}'
```

配音结果落在 `shot.voice.lines[]`，音频在工程目录 `voice/<sid>.wav`，
读法：`/media/{pid}/voice/{sid}.wav`。

## 成片与队列（网页同一个服务，Cookie / X-API-Key 都认）

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/project/{pid}/final` | 合成新一版。`{picks:{sid:takeId}}` 逐镜指定，不传就用各镜「采用」版 |
| GET | `/api/project/{pid}` | `final` 是当前版（含 `file/dur/picks`），`finals` 是历史，最近 12 版 |
| POST | `/api/project/{pid}/final/{fid}/activate` | 把某条历史设为当前 |
| DELETE | `/api/project/{pid}/final/{fid}` | 删掉一条历史（文件一起删） |
| POST | `/api/job/{jid}/cancel` | 排队中 → 移出队列并退还次数；运行中 → 中断 |
| POST | `/api/job/{jid}/retry` | 按原参数重新排一单 |
| POST | `/api/queue/clear` | 清空排队（不硬切正在跑的那条），退还次数 |
| POST | `/api/queue/prune` | 清掉已完成 / 失败 / 取消的记录 |

同一镜重复提交（同项目 + 同镜头 + 同类型）时，新任务会顶掉还没开跑的旧任务，返回里的 `superseded` 是顶掉的条数；被顶掉的次数自动退回，不会白扣配额。

## build recipe

```jsonc
{
  "name": "云海·回头",
  "aspect": "9:16",              // 9:16 | 16:9 | 1:1 | 4:3
  "style": "次世代写实 CG，电影级柔光，低饱和清冷黄昏",
  "assets": {"front.png": "<base64 或 data:image/png;base64,...>"},
  "characters": [{"name": "主角", "anchor": "80 字以上的可见特征", "images": ["front.png"], "state_name": "正面"}],
  "shots": [{
    "title": "S01 云海睁眼",
    "scene": "云海翻涌，光柱斜射。",          // 引用角色用 @角色：主角|
    "timeline": "0-2s 抬头；2-5s 缓慢推近",
    "audio": "风声、衣料摩擦",
    "duration": 5,
    "characters": ["主角"],                       // 自动补 @角色：主角|
    "first_frame": "front.png",                 // 素材别名或 uploads/xxx.png
    "seed": 12345
  }],
  "quality": "native",           // native | 1080 | 1440
  "lora": "none",                // none = 用工作流自带设置（最稳）
  "use_omni_ref": true,
  "wait": true,                  // false = 只排队
  "concat": true,
  "timeout": 3600,
  "pid": "p3f9a1c07"             // 可选：追加到已有画布
}
```

返回：`{ok, project{id, shots[{video, dur}], final{url, dur}}, jobs[{status, pos, ahead, eta_sec}], failed, elapsed}`。

## 多角色

`characters` 是一个数组，一部片子可以放几个角色就放几个。每个角色的 `images` 第一张是定妆图（正脸），后面的按 `state_name` 记为不同状态。

```jsonc
"characters": [
  {"name": "主角A", "anchor": "银灰短发、黑色立领外套…", "images": ["a.png"], "state_name": "正面"},
  {"name": "主角B", "anchor": "栗色长卷发、米色针织开衫…", "images": ["b.png"], "state_name": "正面"},
  {"name": "主角C", "anchor": "浅金双马尾、藏青水手服…", "images": ["c.png"], "state_name": "正面"}
],
"shots": [
  {"title": "S03 A 单人", "characters": ["主角A"], "scene": "书房，午后斜光。"},
  {"title": "S07 三人对峙", "characters": ["主角A", "主角B", "主角C"],
   "scene": "共享办公桌，三个人并排坐在桌前。"},
  {"title": "S01 空镜", "scene": "桌面上没有任何人物，只有一台亮着的笔记本。"}
]
```

规则：
- **谁出场写谁**：`characters` 里没点到的角色不会被注入提示词。以前会把 `characters[0]` 当唯一主角无条件注入，拍第二个人会串成第一个人的脸。
- **写了「没有任何人物」就是空镜**：`scene` 命中「没有任何人物 / 没有人影 / 空镜 / 不见人影」等词时不注入任何锚点，不会凭空画一个人进来。
- **2–3 人同框会自动排位**：关键帧按合影思路横向排开、逐个抠白底叠进背景，按 z 序从后往前贴（中间那位先画，脸不会被两侧头发吃掉）。再多的人按均分排，画质会明显下降，不建议超过 3 个。
- **多角色镜别传 `first_frame`**：多人合成底图当首帧，I2VA 会把整组人当成一张巨大人像重画一遍，出来是「背景 + 人形贴图」双影。多角色镜走 `use_omni_ref` 更稳，并在 `scene` 里补一句「从第一帧起三个人就都在画面里，各占画面宽度约三分之一」。

## 排队语义

单卡串行。任务记录带 `pos`（0=正在跑，1=下一个）、`ahead`（前面还有几个）、`eta_sec`（还要等多久开始）。
`GET /api/ext/queue` 顶层还有 `depth`、`wait_sec`（现在提交要等多久）。

## 生成参数

| 参数 | 取值 | 说明 |
|---|---|---|
| `quality` | native / 1080 / 1440 | 后两者是 ffmpeg 重采样，不是细节再生 |
| `lora` | none / 文件名 | 可用列表：`GET /api/options` |
| `lora_strength` | 0–2 | 默认 1 |
| `steps` | 4–30 | 默认 8 |
| `duration` | 2–15 | 秒，24fps 对齐 |
| `seed` | int | 复现用 |
| `use_omni_ref` | bool | true=多图原生全能参考，false=首帧 I2V |

## 铁律

1. **不写负向词**：H3 没有负向通道，「不要文字」会被当正向许愿。
2. **正脸靠图**：身份由参考图锁定，三视图只送正脸那张。
3. **一条镜头一个动作**，5 秒塞三个动作必糊。
4. **跨镜连续用末帧接力**：上一镜末帧 → 下一镜 `first_frame`。
5. **不要指望模型写字**：招牌/字幕后期加。

## 错误码

`401` Key 无效 · `403` 停用/越权/额度用完 · `404` 对象不存在 · `413` 素材 >300MB · `500` 渲染失败（看 `error`）。
失败响应统一 `{"ok":false,"error":"原因"}`。
