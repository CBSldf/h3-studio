# Agent / 脚本出片手册

> 目标：**不读源码**，按本页调 API 就能从「素材 + 要求」拿到成片。
> 服务地址默认 `http://127.0.0.1:8300`，认证 `X-API-Key: h3k_...`。
> 完整字段表见仓库根目录 [API.md](../API.md)。

## 0. 判断走哪条

| 情况 | 做法 |
| --- | --- |
| 一条 recipe 能描述完（素材 + 分镜 + 质量） | `POST /api/ext/build`，一步到底 |
| 需要边看边改（先出几镜看看再补） | 拆成 `project → asset → character → shot → generate → wait → final` |
| 只是查状态 | `ping` / `queue` / `job` |

## 1. 三步跑通

```bash
KEY=$(cat studio/data/apikey.txt)
BASE=http://127.0.0.1:8300

# ① 探活，顺便看额度与队列
curl -s -H "X-API-Key: $KEY" $BASE/api/ext/ping

# ② 一条 recipe 出片（素材以 base64 内联）
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
     --data-binary @examples/recipe.json $BASE/api/ext/build

# ③ 下载成片
curl -s -H "X-API-Key: $KEY" -o final.mp4 "$BASE/media/<pid>/final.mp4"
```

`build` 返回结构：

```jsonc
{
  "ok": true,
  "project": {"id": "p3f9a1c07", "shots": [{"video": "/media/p3f9a1c07/takes/t01.mp4", "dur": 5.0}]},
  "final":   {"url": "/media/p3f9a1c07/final.mp4", "dur": 5.0},
  "jobs":    [{"status": "succeeded", "pos": 0, "ahead": 0, "eta_sec": 0}],
  "failed":  [],
  "elapsed": 118.4
}
```

## 2. 拆分流程（需要中途干预时）

```bash
PID=$(curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"测试","aspect":"9:16","style":"电影感写实"}' $BASE/api/ext/project | jq -r .project.id)

# 裸二进制传素材，回 {rel}
REL=$(curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: image/png" \
  --data-binary @front.png "$BASE/api/ext/asset?pid=$PID&name=front.png" | jq -r .rel)

curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d "{\"pid\":\"$PID\",\"name\":\"主角\",\"anchor\":\"黑色短发、深灰风衣、右手戴皮手套\",\"images\":[\"$REL\"],\"state_name\":\"正面\"}" \
  $BASE/api/ext/character

curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d "{\"pid\":\"$PID\",\"shots\":[{\"title\":\"S01\",\"scene\":\"雨夜街头，@角色：主角|姿态：站立|\",\"timeline\":\"0-2s 抬头；2-5s 推近\",\"audio\":\"雨声\",\"duration\":5,\"first_frame\":\"$REL\"}]}" \
  $BASE/api/ext/shot

# 入队（异步），拿 jid 数组
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d "{\"pid\":\"$PID\",\"shots\":\"all\",\"quality\":\"native\"}" $BASE/api/ext/generate

# 阻塞等完（最多 3600s），返回时立刻可拼
curl -s -H "X-API-Key: $KEY" "$BASE/api/ext/wait?ids=<jid1>,<jid2>&timeout=1800"

# 拼成片
curl -s -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d "{\"pid\":\"$PID\"}" $BASE/api/ext/final
```

## 3. 排队怎么读

单卡串行，所有生成进一个队列。任务字段：

| 字段 | 含义 |
| --- | --- |
| `pos` | 0 = 正在跑；1 = 下一个；N = 排第 N 位 |
| `ahead` | 前面还有几个任务 |
| `eta_sec` | 预计还要等多少秒才开始（有进度按速度外推，没有按单镜中位耗时） |

`GET /api/ext/queue` 顶层 `depth` = 队列深度，`wait_sec` = 现在提交要等多久。
给用户报进度时用这三件套，别自己算。

## 4. 生成参数与铁律

| 参数 | 取值 | 备注 |
| --- | --- | --- |
| `quality` | `native` / `1080` / `1440` | 后两者是重采样，不是细节再生；要细节就在 `style` 里写 |
| `lora` | `none` / 文件名 | 拿不准就 `none`，身份一致性最好 |
| `steps` | 4–30 | 默认 8 |
| `duration` | 2–15 秒 | 24fps 对齐，超过 10 秒动作容易崩 |
| `use_omni_ref` | bool | `true` 用多图原生全能参考；`false` 走首帧 I2V |

五条铁律（违反必翻车）：

1. **不写负向词**：H3 没有负向通道，「不要文字」会被当成正向许愿。
2. **正脸靠图**：身份由参考图锁定，三视图只送正脸那张。
3. **一镜一动作**，5 秒塞三个动作必糊。
4. **跨镜连续用末帧接力**：上一镜末帧 → 下一镜 `first_frame`。
5. **别指望模型写字**：招牌、字幕、台词后期加。

## 5. 错误处理

| 码 | 含义 | 该怎么做 |
| --- | --- | --- |
| 401 | Key 无效 | 换 Key，或让管理员在「管理」面板重发 |
| 403 | 停用 / 越权 / 额度用完 | 让管理员加额度；不要重试 |
| 404 | 对象不存在 | 检查 pid / sid / rel |
| 413 | 素材超过 300MB | 先压到 2K 以内再传 |
| 500 | 渲染失败 | 读 `error`，多半是显存不足或工作流缺模型 |

失败统一 `{"ok": false, "error": "原因"}`。**不要对 500 无脑重试**：同一镜连挂两次，先降 `duration` 或换 `quality: native`。

## 6. 给 Agent 的省 token 约定

- 只读 `ping` / `queue` / `job` 三个端点就能报进度，不要拉 `project` 全量。
- `build` 的 recipe 写一次就够，后续微调用 `PATCH`/单镜重跑，别重建画布。
- 需要「改某几秒」时用修片窗口（`POST /api/project/{pid}/shot/{sid}/repair`，`mode=window|tail|fresh`），不要整镜重跑。
- 素材传一次拿 `rel`，之后所有镜头复用这个 `rel`，别再 base64 重复上传。
