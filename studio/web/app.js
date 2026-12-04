/* H3 视界工坊 · 前端控制器
   无框架、无构建：状态 → 渲染函数 → 事件委托。 */

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/* ── 离开视图就闭嘴 ────────────────────────────────────────────────
   切回首页 / 换工程 / 换阶段，都只是把 #work 或 #stage 隐藏掉，<video>
   还留在 DOM 里，浏览器照样解码照样响——「放着成片回主页，声音还在放」
   就是这么来的。凡是离开当前视图，统一把所有媒体暂停。 */
function stopMedia(root) {
  $$('video,audio', root || document).forEach((m) => {
    try { if (!m.paused) m.pause(); } catch (e) { /* 未就绪的元素忽略 */ }
  });
}

const S = {
  state: null,
  lpBlock: 0,
  project: null,
  stage: 'script',
  drawer: false,
  selShot: null,
  fix: { mode: 'window', t1: 0, t2: 2, keepAudio: false, note: '', take: null },
  takePage: 1,   // 修片页版本列表当前页（每页 6 条，最新在前）
  editing: false,
  jobSig: '',
  takesSig: '',
  jobPage: {},        // 产线各分组当前页码（任务多时每页 3 条）
  lastFetch: 0,
  stageHtml: '',      // #stage 当前渲染出的 HTML，内容没变就不重写（保住正在播的视频）
  stageHtmlKey: '',   // 上面那份 HTML 属于哪个阶段
  timer: null,
  counts: {},
  canvas: { pos: null, zoom: 1, panX: 0, panY: 0 },
  voice: { items: [], presets: {}, engine: null, at: 0 },   // 音色库缓存（配音用）
  projQ: '',          // 画布搜索词
  projFilter: '',     // 画布分类筛选（'' = 全部，'__none__' = 未分类）
  projPage: {},       // 每个分类当前显示第几页（每页 6 张画布）
  projSig: '',        // 启动页内容指纹，变了才重绘
  projSelMode: false, // 多选模式（批量移动画布）
  projSel: [],        // 多选模式下选中的画布 id
};

const STAGES = [
  ['script', '剧本', '01'],
  ['cast', '角色', '02'],
  ['board', '分镜', '03'],
  ['line', '产线', '04'],
  ['fix', '修片', '05'],
  ['final', '成片', '06'],
];
const ASPECTS = [['9:16', '竖屏 9:16'], ['16:9', '横屏 16:9'], ['1:1', '方屏 1:1'], ['4:3', '4:3']];

/* ───────────────────────────── 基础 ───────────────────────────── */
async function api(path, opts = {}) {
  const init = { method: opts.method || 'GET', headers: {} };
  if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  const r = await fetch(path, init);
  const data = await r.json().catch(() => ({ ok: false, error: '返回不是 JSON' }));
  if (!r.ok || data.ok === false) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

let toastTimer;
function toast(msg, isErr = false) {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'toast show' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = 'toast'), isErr ? 5200 : 2600);
}

/* ──────────────────── 通用弹窗（JSON 导入 / 规范文档） ──────────────────── */
function openModal(title, bodyHtml) {
  let m = $('#genModal');
  if (!m) {
    m = document.createElement('div');
    m.id = 'genModal';
    m.className = 'gen-modal';
    document.body.appendChild(m);
    m.addEventListener('click', (e) => { if (e.target === m) closeModal(); });
  }
  m.innerHTML = `<div class="gen-box">
    <div class="gen-head"><h3>${esc(title)}</h3>
      <button class="btn sm ghost" data-act="genclose" title="关闭">×</button></div>
    <div class="gen-body">${bodyHtml}</div></div>`;
  m.hidden = false;
}
function closeModal() { const m = $('#genModal'); if (m) m.hidden = true; }
async function copyText(text, okMsg = '已复制到剪贴板') {
  try { await navigator.clipboard.writeText(text); toast(okMsg); }
  catch (e) {
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); toast(okMsg); } catch { toast('复制失败，请手动选中复制', true); }
    ta.remove();
  }
}

/* 规范化 JSON 分镜文档——可一键复制发给别的 AI，让它按此格式产出提示词 */
const JSON_SPEC = `# H3 视界工坊 · 分镜提示词 JSON 规范

把下面这段规范发给任意 AI，请它只输出一个 JSON 对象，字段严格按下表。本工具会自动校验并导入。

## 顶层结构
{
  "shots": [ { ...一镜... }, { ...一镜... } ]
}

## 单镜字段（均为字符串，除特别说明）
| 字段 | 必填 | 说明 |
|------|------|------|
| title | 否 | 镜号标题，留空自动生成“镜头 01” |
| scene | 是* | 画面：主体 / 动作 / 镜头运动 / 光线 / 环境 |
| timeline | 否 | 时间线：用 [0s-2s] 时码切分动作 |
| audio | 否 | 音轨：乐器 / 环境声 / 对白，留空=默片 |
| prompt | 否 | 直接写死整条提示词；填了就覆盖 scene/timeline/audio |
| duration | 否 | 数字，秒，范围 2–15，默认 5 |
| seed | 否 | 整数种子，留空随机 |
| width / height | 否 | 分辨率，默认跟随项目 |
| first_frame | 否 | 首帧图文件名（需已在项目目录，一般不填） |
| refs | 否 | 结构化引用数组，见下方「引用块」 |

*scene 也可用中文键“画面”，timeline→“时间线”，audio→“音轨”，title→“标题”，工具会自动兼容。

## 引用块（角色 / 背景，必须用）
角色和背景再多，也要靠名字点名，模型才知道这一镜是谁、在哪。写法二选一：

A. 直接写在 scene 里（推荐，可复制粘贴）：
    @角色：光崽|姿态：躺卧|   @背景：草地|
B. 结构化字段 refs（导入时自动转成上面的写法）：
    "refs": [
      { "type": "角色", "name": "光崽", "pose": "躺卧" },
      { "type": "背景", "name": "草地" }
    ]

规则：
- 名字必须与项目里「角色」「背景」的名字完全一致。
- 一镜可以有多个 @角色，但主角最多一个；每个角色都要写外貌锚点。
- 纯背景空镜只写 @背景；有人物的镜头，角色图与原图场景会各自作为一张全能参考图送入 H3（最多 9 张）。
- 没写 @姿态 时用角色当前选中的状态图。

## 写法要求
1. 每镜 scene 描述具体画面，不要写剧情梗概。
2. 角色保持一致：同一角色在每镜里用相同的外貌词（衣着、发型、体型）。
3. timeline 用 [0s-2s] 这种时码，H3 按时间切分动作。
4. audio 写“轻柔钢琴 + 雨声环境 + 门铃叮咚”这种元素式描述。
5. 时长 2–15 秒；越短越稳、越长越容易跑偏。

## 示例（发给 AI 时可直接照此输出）
{
  "shots": [
    {
      "title": "便利店雨夜",
      "scene": "雨夜的便利店门口，一只圆滚滚的橘猫撑着透明小伞，镜头缓缓推近，暖光从自动门里洒出 @角色：小橘猫|姿态：站立| @背景：便利店门口|",
      "timeline": "[0s-2s] 橘猫抬头看雨；[2s-4s] 自动门滑开，暖光倾泻；[4s-5s] 切到橘猫笑脸特写",
      "audio": "轻柔钢琴 + 持续雨声环境 + 远处便利店门铃叮咚",
      "duration": 5,
      "refs": [
        { "type": "角色", "name": "小橘猫", "pose": "站立" },
        { "type": "背景", "name": "便利店门口" }
      ]
    },
    {
      "title": "关东煮出锅",
      "scene": "便利店内，店员夹起一串冒着热气的关东煮，橘猫趴在柜台边踮脚张望",
      "timeline": "[0s-3s] 筷子夹起萝卜，热气升腾；[3s-5s] 橘猫眼睛发亮",
      "audio": "咕嘟咕嘟汤沸声 + 木筷碰撞 + 治愈系钢琴",
      "duration": 5
    }
  ]
}`;

const JSON_EXAMPLE = `{
  "shots": [
    { "title": "镜头1", "scene": "在这里写画面…", "timeline": "[0s-2s] …", "audio": "…", "duration": 5 }
  ]
}`;

/* 任务队列分类 */
const JOB_CATS = [
  ['keyframe', '关键帧生成', '用角色参考图生成本镜首帧，保证角色一致'],
  ['video', '生成视频', '整段生成 / 换种子重跑'],
  ['repair', '局部修片', '时间窗口 / 末段接力重绘'],
  ['still', '角色定妆', '生成角色定妆图'],
  ['final', '成片合成', '把各镜拼成完整短片'],
];
function jobCat(j) {
  if (j.kind === 'keyframe') return 'keyframe';
  if (j.kind === 'still') return 'still';
  if (j.kind === 'final') return 'final';
  if (j.kind === 'repair_window' || j.kind === 'repair_tail') return 'repair';
  return 'video';
}

const fmt = (n) => (Number(n) || 0).toFixed(1) + 's';
const px = (s) => `${s.width}×${s.height}`;
/** H3 帧数必须 17k+5，与 server 端的 snap_frames 保持一致 */
const snapFrames = (sec) => {
  const f = Math.max(5, Math.round((Number(sec) || 5) * 24));
  return 17 * Math.ceil((f - 5) / 17) + 5;
};

/** 视频取一张缩略帧（服务端 ffmpeg 抽帧并缓存），列表里不要塞整段 video */
function poster(url, t = 0.25) {
  if (!url) return '';
  if (/\.(png|jpe?g|webp|gif|svg)$/i.test(url)) return url;
  const m = String(url).match(/^\/media\/([^/]+)\/(.+)$/);
  if (!m) return url;
  return `/api/poster?pid=${m[1]}&file=${encodeURIComponent(m[2])}&t=${t}`;
}

/** take 封面：优先用服务端预生成的静态图（takes/xxx_p.jpg）；没有才回落到 /api/poster */
function takePoster(pid, t) {
  if (!t) return '';
  if (t.poster) return t.poster;
  return poster(`/media/${pid}/${t.file}`);
}

function composePrompt(shot) {
  if (shot.prompt && shot.prompt.trim()) return shot.prompt;
  const parts = [];
  if ((shot.scene || '').trim()) parts.push(shot.scene.trim());
  if ((shot.timeline || '').trim()) parts.push('Timeline: ' + shot.timeline.trim());
  if ((shot.audio || '').trim()) parts.push('Audio: ' + shot.audio.trim());
  return parts.join('\n\n');
}

/* ───────────────────────────── 顶栏徽标 ───────────────────────────── */
function renderPills() {
  const c = (S.state && S.state.comfy) || {};
  const lan = ((S.state && S.state.lan) || [])[0] || '';
  const tun = (S.state && S.state.tunnel) || {};
  const me = (S.state && S.state.me) || null;
  const adm = (S.state && S.state.admin) || null;
  const quota = me
    ? `<span class="pill quota" title="本账号剩余生成次数，用完后请找管理员加额度">${me.quota < 0 ? '额度 <b>不限</b>' : `剩余 <b>${me.left}/${me.quota}</b> 次`}</span>`
    : '';
  const q = (S.state && S.state.queue) || null;
  const myq = (S.state && S.state.my_queue) || null;
  let queuePill = '';
  if (q && q.busy) {
    const mine = myq && myq.mine;
    if (mine && mine.status === 'running') {
      queuePill = '<span class="pill run" title="你的任务正在跑">生成中 <b>' + Math.round(mine.progress || 0) + '%</b></span>';
    } else if (mine) {
      const etaTxt = mine.ahead ? `约 ${humanWait(mine.eta_sec)}` : '即将开始';
      queuePill = `<span class="pill warn" title="点开看产线排队">排队 <b>第 ${mine.pos} 位</b> · ${etaTxt}</span>`;
    } else {
      queuePill = `<span class="pill warn" title="队列上有别人的任务，现在提交要等">队列 <b>${q.items.length}</b> 个 · 新任务约 ${humanWait(q.wait_sec)}</span>`;
    }
  }
  const todo = adm && (adm.pending_users + adm.pending_assets)
    ? `<span class="pill warn" id="admPill" title="点开管理面板处理">待办 <b>${adm.pending_users + adm.pending_assets}</b></span>` : '';
  const html = [
    quota,
    queuePill,
    todo,
    c.alive ? '<span class="pill ok">ComfyUI 在线</span>' : '<span class="pill bad">ComfyUI 离线</span>',
    c.vram_total ? `<span class="pill opt" title="${esc(c.device || '')} · 已用 ${c.vram_used ?? '?'}/${c.vram_total}G · 可用 ${c.vram_free ?? '?'}G（来自 ComfyUI system_stats，每 2 秒刷新）">显存 <b>${c.vram_used ?? '?'}/${c.vram_total}G</b></span>` : '',
    (c.running || c.pending) ? `<span class="pill">队列 <b>${c.running || 0}</b>/<b>${(c.running || 0) + (c.pending || 0)}</b></span>` : '',
    (lan || tun.url) ? `<span class="pill link" id="lanPill" title="点一下出二维码，手机扫码即可打开">手机 <b>扫码</b>${tun.url ? ' · 外网' : ''}</span>` : '',
  ].join('');
  ['#bootPills', '#workPills'].forEach((sel) => { const el = $(sel); if (el) el.innerHTML = html; });
  $$('#lanPill').forEach((el) => el.addEventListener('click', openPhoneSheet));
  $$('#admPill').forEach((el) => el.addEventListener('click', () => openAdmin()));
  $$('.pill.quota, .pill.run').forEach((el) => el.addEventListener('click', openQueueSheet));
  $$('.pill.warn').forEach((el) => {
    if (el.id === 'admPill') return;
    el.addEventListener('click', openQueueSheet);
  });
}

function humanWait(sec) {
  const n = Math.max(0, Math.round(Number(sec) || 0));
  if (n < 60) return n + ' 秒';
  if (n < 3600) return Math.round(n / 60) + ' 分';
  return Math.floor(n / 3600) + ' 小时 ' + Math.round((n % 3600) / 60) + ' 分';
}

/* 排队详情：谁在跑、后面排了几个、每个大概还要多久 */
function openQueueSheet() {
  const q = (S.state && S.state.queue) || { items: [] };
  const my = ME ? ME.user : '';
  const rows = (q.items || []).map((it) => {
    const running = it.status === 'running';
    const who = it.owner && it.owner !== my ? `<em class="q-who">${esc(it.owner)}</em>` : '';
    return `<div class="q-row ${running ? 'run' : ''}">
      <span class="q-pos">${running ? '▶' : it.pos}</span>
      <div class="q-main">
        <b>${esc(it.title || '')}</b>
        <small>${running ? '正在生成' : `前方 ${it.ahead} 个任务 · 约 ${humanWait(it.eta_sec)}`}${who}</small>
        ${running ? `<div class="node-bar"><i style="width:${Math.round(it.progress || 0)}%"></i></div>` : ''}
      </div>
      <span class="q-pct">${running ? Math.round(it.progress || 0) + '%' : '单条约 ' + humanWait(it.est)}</span>
    </div>`;
  }).join('');
  openModal('渲染队列', `
    <p class="hint">单卡串行跑，同一时刻只有一条任务在占显存。下面按真实执行顺序排：▶ 是正在跑的，数字是它后面第几位。</p>
    <div class="q-list">${rows || '<div class="lib-empty">队列是空的，现在提交立刻就能跑。</div>'}</div>
    <div class="row" style="margin-top:10px;justify-content:space-between;align-items:center">
      <span class="dim" style="font-size:11.5px">现在提交一个新任务，预计 ${humanWait(q.wait_sec || 0)} 后开始</span>
      <button class="btn ghost" data-act="genclose">关闭</button>
    </div>`);
}

/* ───────────────────────────── 手机扫码 ───────────────────────────── */
function hostOf(u) { return String(u || '').replace(/^https?:\/\//, '').split('/')[0]; }

function openPhoneSheet() {
  const st = S.state || {};
  const t = st.tunnel || {};
  const lans = (st.lan || []).map(hostOf).filter(Boolean);
  const items = [];
  if (t.url) items.push({ label: '外网（4G 可用）', host: t.url.replace(/^https?:\/\//, ''), url: t.url, wan: true });
  // 只取首个局域网地址：后面几个基本是 VMware / Hyper-V 虚拟网卡，手机永远连不到，
  // 列出来只会让人扫错码，索性不显示。
  if (lans.length) items.push({ label: '局域网', host: lans[0], url: 'http://' + lans[0] + '/', wan: false });
  if (!items.length) return toast('没检测到可用地址，先确认电脑连着网');

  const box = $('#phoneSheet');
  const list = $('#qrList');
  const tip = $('#sheetTip');
  const pick = (it) => {
    $('#qrImg').src = `/api/qr?u=${encodeURIComponent(it.url)}&t=${Date.now()}`;
    $('#qrAddr').textContent = it.url;
    $$('#qrList button').forEach((b) => b.classList.toggle('on', b.dataset.url === it.url));
    tip.innerHTML = it.wan
      ? '走公网，手机用 <b>4G</b> 或任意 Wi‑Fi 都能打开；视频会比局域网慢一些。用完记得关隧道。'
      : '局域网要求手机和电脑在同一 Wi‑Fi，且学校没开<b>设备隔离</b>。打不开就点上面的「外网」。';
  };
  list.innerHTML = items.map((it) =>
    `<button data-url="${esc(it.url)}">${esc(it.label)}</button>`).join('');
  list.onclick = (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    const it = items.find((x) => x.url === b.dataset.url);
    if (it) pick(it);
  };
  box.hidden = false;
  pick(items[0]);
}

function closePhoneSheet() { const b = $('#phoneSheet'); if (b) b.hidden = true; }

/* ───────────────────────────── 启动页 ─────────────────────────────
   画布一多就翻不动，所以这一页按「分类分组 + 组内分页」展示：
   - 搜索框实时过滤（名字 / 简介 / 分类名）
   - 分类下拉只留着这一类
   - 每组可折叠，组内每页 6 张，页码 1 2 3 … 6
   折叠状态存 localStorage，刷新回来还是你收起来的样子。 */
const PROJ_PER_PAGE = 6;
const PROJ_FOLD_KEY = 'h3.projFold';
const PROJ_GROUP_KEY = 'h3.projGroups';   // 自己建过、但可能还没画布的分类
const PROJ_NONE = '__none__';        // 未分类的组 key（分类名里不允许出现下划线开头，够用）

function projFoldMap() {
  try { return JSON.parse(localStorage.getItem(PROJ_FOLD_KEY) || '{}') || {}; }
  catch (_) { return {}; }
}
function saveProjFold(m) {
  try { localStorage.setItem(PROJ_FOLD_KEY, JSON.stringify(m)); } catch (_) {}
}
/* 分类名索引：分类只是画布上的标签，本身没有实体。手动建的空分类只能记在
   浏览器里，否则「把最后一张拖走」分类就跟着消失了，下次想拖回来都没地方放。 */
function projMeta() {
  try { return JSON.parse(localStorage.getItem(PROJ_GROUP_KEY) || '{}') || {}; }
  catch (_) { return {}; }
}
function saveProjMeta(m) {
  try { localStorage.setItem(PROJ_GROUP_KEY, JSON.stringify(m)); } catch (_) {}
}
function projAll() { return (S.state && S.state.projects) || []; }

/* 启动页内容指纹：只有真的变了才重绘（轮询每 2 秒一次，不能无脑 renderBoot） */
function projSig() {
  return projAll().map((p) => [p.id, p.name, p.group, p.done, p.takes, p.shots, p.updated].join('~')).join('|');
}

/* 现有分类（按画布数量从多到少），给下拉和归类面板用 */
function projGroupNames() {
  const nums = new Map();
  projAll().forEach((p) => {
    const g = (p.group || '').trim();
    if (g) nums.set(g, (nums.get(g) || 0) + 1);
  });
  // 手动建的空分类也要在下拉里，否则建完就"查无此组"
  Object.keys(projMeta()).forEach((g) => { if (g && !nums.has(g)) nums.set(g, 0); });
  return [...nums.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], 'zh'));
}

function projMatch(p) {
  const q = (S.projQ || '').trim().toLowerCase();
  const f = S.projFilter || '';
  if (f === PROJ_NONE) {
    if ((p.group || '').trim()) return false;
  } else if (f && (p.group || '').trim() !== f) return false;
  if (!q) return true;
  return `${p.name || ''} ${p.logline || ''} ${p.group || ''}`.toLowerCase().includes(q);
}

/* 分好组：组内按更新时间倒序，组间也按最近活动的排，未分类永远垫底 */
function projGrouped(list) {
  const m = new Map();
  list.forEach((p) => {
    const k = (p.group || '').trim();
    if (!m.has(k)) m.set(k, []);
    m.get(k).push(p);
  });
  const gs = [...m.entries()].map(([name, items]) => {
    items.sort((a, b) => String(b.updated || '').localeCompare(String(a.updated || '')));
    return { name, items, at: items[0].updated || '' };
  });
  return gs.sort((a, b) => {
    if (!a.name) return 1;
    if (!b.name) return -1;
    return String(b.at).localeCompare(String(a.at));
  });
}

/* 1 2 3 … 5 6：两头留锚点，中间跟着当前页走 */
function pageNums(cur, total) {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const out = [1];
  const lo = Math.max(2, cur - 1);
  const hi = Math.min(total - 1, cur + 1);
  if (lo > 2) out.push('…');
  for (let i = lo; i <= hi; i += 1) out.push(i);
  if (hi < total - 1) out.push('…');
  out.push(total);
  return out;
}

function projCardHtml(p) {
  const g = (p.group || '').trim();
  const picked = S.projSelMode && S.projSel.includes(p.id);
  return `<div class="proj-item${picked ? ' picked' : ''}">
    <div class="proj-card" data-pid="${p.id}" role="button" tabindex="0" draggable="true"
      title="${S.projSelMode ? '点一下选中 / 取消' : '点开画布；也可以直接拖到别的分类里'}">
      ${S.projSelMode ? `<span class="pchk">${picked ? '✓' : ''}</span>` : ''}
      <div class="proj-cover">
        ${p.cover ? `<img src="${poster(p.cover)}" alt="" loading="lazy">`
          : `<span>${esc(p.aspect || '9:16')} · 待生成</span>`}
      </div>
      <div class="proj-meta">
        <b>${esc(p.name)}</b>
        <small>${p.done}/${p.shots} 镜就绪 · ${p.takes} 条 take · ${esc((p.updated || '').slice(5, 16))}</small>
        <div class="bar-mini"><i style="width:${p.shots ? Math.round(p.done / p.shots * 100) : 0}%"></i></div>
        <div class="proj-tags">
          <button class="ptag${g ? '' : ' none'}" data-gset="${p.id}"
            title="${g ? '点击换分类' : '点击给这张画布分类'}">${esc(g || '分类')}</button>
        </div>
      </div>
    </div>
    <button class="proj-del" data-del="${p.id}" title="删除这张画布">×</button>
  </div>`;
}

function renderProjTools() {
  const sel = $('#projGroupSel');
  if (!sel) return;
  const all = projAll();
  const gs = projGroupNames();
  const noneN = all.filter((p) => !(p.group || '').trim()).length;
  // 当前筛的组没了（改名/删空）就退回全部，否则下拉会显示成空白
  if (S.projFilter && S.projFilter !== PROJ_NONE && !gs.some(([g]) => g === S.projFilter)) S.projFilter = '';
  const opts = [`<option value="">全部分类（${all.length}）</option>`]
    .concat(gs.map(([g, n]) => `<option value="${esc(g)}">${esc(g)}（${n}）</option>`));
  if (noneN) opts.push(`<option value="${PROJ_NONE}">未分类（${noneN}）</option>`);
  sel.innerHTML = opts.join('');
  sel.value = S.projFilter || '';
  const q = $('#projQ');
  if (q && q.value !== (S.projQ || '')) q.value = S.projQ || '';
  const clr = $('#projQClear');
  if (clr) clr.hidden = !(S.projQ || '');
}

function renderProjList() {
  const box = $('#projList');
  if (!box) return;
  const all = projAll();
  const list = all.filter(projMatch);
  // 搜索/筛选变了以后，之前选中的卡片可能已经不在眼前，别再让它被批量挪走
  if (S.projSel.length) {
    const visible = new Set(list.map((p) => p.id));
    if (S.projSel.some((id) => !visible.has(id))) S.projSel = S.projSel.filter((id) => visible.has(id));
  }
  const filtering = !!(S.projQ || S.projFilter);
  const hint = $('#recentHint');
  if (hint) {
    hint.textContent = filtering
      ? `筛出 ${list.length} / ${all.length} 张`
      : (all.length ? `${all.length} 张画布 · ${projGrouped(all).length} 个分组` : '');
  }
  if (!all.length) {
    box.innerHTML = '<div class="empty">还没有画布。点「新建画布」，从一句话开始。</div>';
    const fa0 = $('#projFoldAll'); if (fa0) fa0.hidden = true;
    return;
  }
  if (!list.length && (S.projQ || !S.projFilter || S.projFilter === PROJ_NONE)) {
    box.innerHTML = '<div class="empty">没有匹配的画布。换个关键词，或者把分类切回「全部分类」。</div>';
    renderProjBatch();
    return;
  }

  const fold = projFoldMap();
  const gs = projGrouped(list);
  // 手动建的空分类也要露出来：它是拖拽的落点，藏起来等于让人没法往新建的分类里放东西。
  // 位置排在「未分类」前面——未分类永远垫底，这是这一页的固定约定。
  const used = new Set(gs.map((g) => g.name).filter(Boolean));
  const extras = Object.keys(projMeta())
    .filter((n) => n && !used.has(n) && (!filtering || S.projFilter === n))
    .map((n) => ({ name: n, items: [], at: '' }));
  if (extras.length) {
    const last = gs[gs.length - 1];
    if (last && !last.name) gs.splice(gs.length - 1, 0, ...extras);
    else gs.push(...extras);
  }
  // 画布不多的时候别自作聪明折叠（3 个组各 2 张还全收起来就太烦了），
  // 只有超过两屏（12 张）才默认把「非最近活跃」的组收起来。
  const dense = all.length > 12;
  let anyOpen = false;
  box.innerHTML = gs.map((g, gi) => {
    const key = g.name || PROJ_NONE;
    const pages = Math.max(1, Math.ceil(g.items.length / PROJ_PER_PAGE));
    let pg = parseInt(S.projPage[key] || 1, 10);
    if (!(pg >= 1)) pg = 1;
    if (pg > pages) pg = pages;
    S.projPage[key] = pg;
    // 搜/筛的时候一律展开：把搜出来的结果折叠起来等于搜了个寂寞
    const folded = !filtering && (key in fold ? !!fold[key] : (dense && gi > 0));
    if (!folded) anyOpen = true;
    const slice = g.items.slice((pg - 1) * PROJ_PER_PAGE, pg * PROJ_PER_PAGE);
    return `<section class="pgrp${folded ? ' folded' : ''}" data-g="${esc(key)}">
      <header class="pgrp-head" data-gname="${esc(g.name || '')}"${filtering ? ' data-static="1"' : ` data-gfold="${esc(key)}"`}>
        <span class="pgrp-caret">▾</span>
        <b>${esc(g.name || '未分类')}</b>
        <span class="pgrp-n">${g.items.length}</span>
        ${pages > 1 ? `<span class="pgrp-page">第 ${pg}/${pages} 页</span>` : ''}
        ${g.name ? `<button class="pgrp-edit" data-gedit="${esc(g.name)}" title="重命名 / 合并这个分类">✎</button>
          <button class="pgrp-dis" data-gdis="${esc(g.name)}" title="解散这个分类（画布移到「未分类」）">✕</button>` : ''}
      </header>
      <div class="pgrp-body">
        ${g.items.length ? `<div class="proj-grid">${slice.map(projCardHtml).join('')}</div>`
          : '<div class="pgrp-empty">这个分类还是空的 · 把上面的画布拖进来</div>'}
        ${pages > 1 ? `<div class="pgrp-pager">${pageNums(pg, pages).map((n) => (n === '…'
          ? '<span>…</span>'
          : `<button data-gpage="${esc(key)}" data-p="${n}" class="${n === pg ? 'on' : ''}">${n}</button>`)).join('')}</div>` : ''}
      </div>
    </section>`;
  }).join('');

  const fa = $('#projFoldAll');
  if (fa) { fa.hidden = false; fa.textContent = anyOpen ? '全部折叠' : '全部展开'; }
  renderProjBatch();
}

function renderBoot() {
  renderProjTools();
  renderProjList();
  const foot = $('#lanFoot');
  foot.textContent = ((S.state && S.state.lan) || [])[0] || '—';
  foot.style.cursor = 'pointer';
  foot.onclick = openPhoneSheet;
  S.projSig = projSig();
}

/* 列表用事件委托：#projList 每次重绘只换 innerHTML，容器本身不动，绑一次就够 */
function bindProjList() {
  const box = $('#projList');
  if (!box || box.dataset.bound) return;
  box.dataset.bound = '1';
  box.addEventListener('click', (ev) => {
    const del = ev.target.closest('[data-del]');
    if (del) { ev.stopPropagation(); delProj(del.dataset.del); return; }
    const gset = ev.target.closest('[data-gset]');
    if (gset) { ev.stopPropagation(); openGroupSheet(gset.dataset.gset); return; }
    const edit = ev.target.closest('[data-gedit]');
    if (edit) { ev.stopPropagation(); startGroupRename(edit.closest('.pgrp')); return; }
    const dis = ev.target.closest('[data-gdis]');
    if (dis) { ev.stopPropagation(); dissolveGroup(dis.dataset.gdis); return; }
    const pg = ev.target.closest('[data-gpage]');
    if (pg) { S.projPage[pg.dataset.gpage] = +pg.dataset.p; renderProjList(); return; }
    const head = ev.target.closest('[data-gfold]');
    if (head) {
      const key = head.dataset.gfold;
      const sec = head.closest('.pgrp');
      const fold = projFoldMap();
      fold[key] = sec.classList.contains('folded') ? 0 : 1;
      saveProjFold(fold);
      renderProjList();
      return;
    }
    const card = ev.target.closest('.proj-card');
    if (card) {
      if (S.projSelMode) toggleProjSel(card.dataset.pid);
      else openProject(card.dataset.pid);
    }
  });
  box.addEventListener('keydown', (ev) => {
    const card = ev.target.closest('.proj-card');
    if (card && (ev.key === 'Enter' || ev.key === ' ')) {
      ev.preventDefault();
      if (S.projSelMode) toggleProjSel(card.dataset.pid);
      else openProject(card.dataset.pid);
    }
  });

  /* 拖拽归类：把卡片拖到任意分组（含「未分类」和空分类）就完成移动。
     手机上没有 HTML5 拖拽，走卡片上的分类标签，两条路都能到。 */
  box.addEventListener('dragstart', (ev) => {
    const card = ev.target.closest('.proj-card');
    if (!card) return;
    box.dataset.dragPid = card.dataset.pid;
    try {
      ev.dataTransfer.setData('text/plain', card.dataset.pid);
      ev.dataTransfer.effectAllowed = 'move';
    } catch (_) {}
    card.classList.add('dragging');
  });
  box.addEventListener('dragend', () => {
    box.dataset.dragPid = '';
    $$('.proj-card.dragging', box).forEach((c) => c.classList.remove('dragging'));
    $$('.pgrp.dropon', box).forEach((s) => s.classList.remove('dropon'));
  });
  box.addEventListener('dragover', (ev) => {
    if (!box.dataset.dragPid) return;
    const sec = ev.target.closest('.pgrp');
    if (!sec) return;
    ev.preventDefault();
    if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move';
    if (!sec.classList.contains('dropon')) {
      $$('.pgrp.dropon', box).forEach((s) => s.classList.remove('dropon'));
      sec.classList.add('dropon');
    }
  });
  box.addEventListener('dragleave', (ev) => {
    const sec = ev.target.closest('.pgrp');
    if (sec && !sec.contains(ev.relatedTarget)) sec.classList.remove('dropon');
  });
  box.addEventListener('drop', (ev) => {
    const sec = ev.target.closest('.pgrp');
    const pid = box.dataset.dragPid;
    if (!sec || !pid) return;
    ev.preventDefault();
    box.dataset.dragPid = '';
    sec.classList.remove('dropon');
    const g = sec.dataset.g === PROJ_NONE ? '' : (sec.dataset.g || '');
    moveProjTo(pid, g);
  });
}

/* 工具条绑定：#projQ 等是静态节点，只绑一次；列表内容由 renderProjList 重绘 */
function bindProjTools() {
  const q = $('#projQ');
  if (!q || q.dataset.bound) return;
  q.dataset.bound = '1';
  let timer = 0;
  const emit = () => {
    S.projQ = q.value;
    S.projPage = {};                 // 换了关键词就回第一页，别停在第 5 页看空结果
    const c = $('#projQClear'); if (c) c.hidden = !q.value;
    renderProjList();
  };
  q.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(emit, 140); });
  q.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    q.value = ''; S.projQ = ''; S.projPage = {};
    const c = $('#projQClear'); if (c) c.hidden = true;
    renderProjList();
  });
  $('#projQClear')?.addEventListener('click', () => {
    q.value = ''; S.projQ = ''; S.projPage = {};
    const c = $('#projQClear'); if (c) c.hidden = true;
    renderProjList(); q.focus();
  });
  $('#projGroupSel')?.addEventListener('change', (e) => {
    S.projFilter = e.target.value;
    S.projPage = {};
    renderProjList();
  });
  $('#projFoldAll')?.addEventListener('click', toggleFoldAll);
  $('#projNewGroup')?.addEventListener('click', openNewGroup);
  $('#projSelMode')?.addEventListener('click', () => {
    S.projSelMode = !S.projSelMode;
    if (!S.projSelMode) S.projSel = [];
    renderProjList();
    if (S.projSelMode) toast('多选模式：点画布选中，选完点「移到分类」一次搞定');
  });
  $('#projBatchMove')?.addEventListener('click', () => {
    if (!S.projSel.length) { toast('先点几张画布选中它们', true); return; }
    openGroupSheetFor(S.projSel.slice(), `已选 ${S.projSel.length} 张画布`);
  });
  $('#projBatchAll')?.addEventListener('click', () => {
    const ids = $$('#projList .proj-card').map((c) => c.dataset.pid);
    if (S.projSel.length === ids.length) S.projSel = [];
    else S.projSel = ids.slice();
    renderProjList();
  });
  $('#projBatchEnd')?.addEventListener('click', () => {
    S.projSelMode = false;
    S.projSel = [];
    renderProjList();
  });
  bindProjList();

  const layer = $('#gsetLayer');
  layer?.addEventListener('click', (e) => {
    if (e.target.id === 'gsetLayer') { closeGroupSheet(); return; }
    const bk = e.target.closest('[data-gpick]');
    if (bk && gsetPids.length) setProjGroupMany(gsetPids, bk.dataset.gpick);
  });
  $('#gsetClose')?.addEventListener('click', closeGroupSheet);
  const addNew = () => {
    const v = ($('#gsetNew').value || '').trim().slice(0, 24);
    if (!v) { toast('先写个分类名', true); return; }
    if (gsetPids.length) setProjGroupMany(gsetPids, v);
  };
  $('#gsetAdd')?.addEventListener('click', addNew);
  $('#gsetNew')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); addNew(); }
  });
  // 新建分类浮层
  const nl = $('#gnewLayer');
  nl?.addEventListener('click', (e) => { if (e.target.id === 'gnewLayer') closeNewGroup(); });
  $('#gnewOk')?.addEventListener('click', createGroup);
  $('#gnewClose')?.addEventListener('click', closeNewGroup);
  $('#gnewName')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); createGroup(); }
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const l = $('#gsetLayer');
    if (l && !l.hidden) { closeGroupSheet(); return; }
    const n = $('#gnewLayer');
    if (n && !n.hidden) closeNewGroup();
  });
}

/* 正在删的画布：连点两下别发两次请求，否则第二次必然撞上「已经删掉了」 */
const _delBusy = new Set();

async function delProj(pid) {
  const p = projAll().find((x) => x.id === pid);
  if (!p) {
    // 卡片其实已经在别处删掉了（另一个标签页删过 / 上一次请求成功了只是响应丢了）。
    // 静默 return 会让人以为点击失灵；这里顺手把这张残留卡从界面上抹掉。
    toast('这张画布已经不在了，正在刷新列表');
    renderProjTools();
    renderProjList();
    S.projSig = projSig();
    refreshState().catch(() => {});
    return;
  }
  if (_delBusy.has(pid)) return;
  if (!confirm(`永久删除画布「${p.name}」？\n工程目录、take、成片都会被删掉，无法恢复。`)) return;
  _delBusy.add(pid);
  // 乐观更新：先把卡片从列表里拿掉，再发请求。
  // 原来要等 /api/state 回来才重绘：轮询的响应一抢、或者 ComfyUI 离线让 state 慢几秒，
  // 卡片就一直挂在原地，用户以为没删掉、再点一次就变成「删除失败 / Failed to fetch」。
  const backup = projAll().slice();
  const drop = () => {
    if (!S.state) return;
    S.state.projects = projAll().filter((x) => x.id !== pid);
    renderProjTools();
    renderProjList();
    S.projSig = projSig();
  };
  drop();
  try {
    await api('/api/project/' + pid, { method: 'DELETE' });
    _delGone.set(pid, Date.now());      // 挡住迟到的旧列表，别让卡片诈尸
    toast('画布已删除');
    refreshState().catch(() => {});
  } catch (e) {
    const msg = String(e.message || '');
    // 「项目不存在」= 上一次其实删成功了，只是响应在路上丢了（服务重启、连接被重置）。
    // 这种要当成功处理，不然用户会对着一个幽灵画布反复点。
    if (/项目不存在|画布不存在|^HTTP 404/.test(msg)) {
      _delGone.set(pid, Date.now());
      toast('这张画布已经不在了，列表已刷新');
      refreshState().catch(() => {});
    } else {
      if (S.state) S.state.projects = backup;   // 失败就放回去，界面不能撒谎
      renderProjTools();
      renderProjList();
      S.projSig = projSig();
      toast('删除失败：' + msg, true);
    }
  } finally {
    _delBusy.delete(pid);
  }
}

/* ── 归类浮层：单张 / 批量共用 ── */
let gsetPids = [];

function openGroupSheet(pid) { openGroupSheetFor([pid]); }

function openGroupSheetFor(pids, title) {
  if (!pids || !pids.length) return;
  gsetPids = pids.slice();
  const first = projAll().find((x) => x.id === gsetPids[0]);
  if (!first) return;
  // 批量时不预选任何分类（几张画布本来就可能分属不同分类）
  const cur = gsetPids.length === 1 ? (first.group || '').trim() : '';
  $('#gsetName').textContent = title || first.name || '画布';
  $('#gsetNew').value = '';
  const gs = projGroupNames();
  const rows = gs.map(([g, n]) =>
    `<button data-gpick="${esc(g)}" class="${g === cur ? 'on' : ''}"><i></i>${esc(g)}<em>${n}</em></button>`);
  if (!gs.length) {
    rows.push('<div class="dim" style="font-size:12px;padding:7px 9px">还没有分类，在下面输入一个名字就行。</div>');
  }
  $('#gsetList').innerHTML = rows.join('');
  // 「移出分类」不跟着列表滚：列表长了它会被挤出可视区，用户找不到怎么取消分类
  $('#gsetOff').innerHTML = (cur || gsetPids.length > 1)
    ? '<button data-gpick=""><i></i>移出分类<em>未分类</em></button>' : '';
  $('#gsetLayer').hidden = false;
  setTimeout(() => $('#gsetNew').focus(), 30);
}

function closeGroupSheet() {
  const l = $('#gsetLayer');
  if (l) l.hidden = true;
  gsetPids = [];
}

/* 拖拽 / 批量都走这里：先本地改完立刻重绘，服务端在后台跟上 */
async function moveProjTo(pid, g) {
  const p = projAll().find((x) => x.id === pid);
  if (!p || (p.group || '') === g) { renderProjList(); return; }
  const old = p.group || '';
  p.group = g;
  if (g) rememberGroup(g);
  renderProjTools();
  renderProjList();
  try {
    await api('/api/project/' + pid, { method: 'PATCH', body: { group: g } });
    toast(g ? `已移到「${g}」` : '已移出分类');
  } catch (e) {
    p.group = old;
    renderProjTools();
    renderProjList();
    toast('移动失败：' + e.message, true);
  }
}

async function setProjGroupMany(ids, g) {
  const list = (ids || []).slice();
  if (!list.length) return;
  const before = list.map((id) => (projAll().find((x) => x.id === id) || {}).group || '');
  list.forEach((id) => {
    const p = projAll().find((x) => x.id === id);
    if (p) p.group = g;
  });
  if (g) rememberGroup(g);
  closeGroupSheet();
  clearProjSel(true);
  renderProjTools();
  renderProjList();
  try {
    for (const id of list) {
      await api('/api/project/' + id, { method: 'PATCH', body: { group: g } });
    }
    toast(g ? `${list.length} 张画布已移到「${g}」` : `${list.length} 张画布已移出分类`);
    refreshState().then(() => { renderProjTools(); renderProjList(); }).catch(() => {});
  } catch (e) {
    list.forEach((id, i) => {
      const p = projAll().find((x) => x.id === id);
      if (p) p.group = before[i];
    });
    renderProjTools();
    renderProjList();
    toast('移动失败：' + e.message, true);
  }
}

function setProjGroup(pid, g) { return setProjGroupMany([pid], g); }

/* ── 分类本身的管理：新建 / 记住 / 解散 ── */
function rememberGroup(name) {
  if (!name) return;
  const m = projMeta();
  if (m[name]) return;
  m[name] = { created: new Date().toISOString() };
  saveProjMeta(m);
}
function forgetGroup(name) {
  const m = projMeta();
  if (!(name in m)) return;
  delete m[name];
  saveProjMeta(m);
}

function openNewGroup() {
  const l = $('#gnewLayer');
  if (!l) return;
  $('#gnewName').value = '';
  l.hidden = false;
  setTimeout(() => $('#gnewName').focus(), 30);
}
function closeNewGroup() {
  const l = $('#gnewLayer');
  if (l) l.hidden = true;
}
function createGroup() {
  const name = ($('#gnewName').value || '').trim().slice(0, 24);
  if (!name) { toast('先给分类起个名字', true); return; }
  if (projGroupNames().some(([g]) => g === name)) {
    closeNewGroup();
    toast(`已经有「${name}」这个分类了，直接把画布拖进去就行`);
    return;
  }
  rememberGroup(name);
  // 刚建的分类默认展开：不展开的话用户看不到空位，也不知道往哪拖
  const fold = projFoldMap();
  fold[name] = 0;
  saveProjFold(fold);
  closeNewGroup();
  renderProjTools();
  renderProjList();
  toast(`分类「${name}」建好了：把画布拖进去，或用多选批量移`);
}

async function dissolveGroup(name) {
  if (!name) return;
  const n = projAll().filter((p) => (p.group || '') === name).length;
  const msg = n
    ? `解散分类「${name}」？\n${n} 张画布会移到「未分类」，画布本身不会被删。`
    : `删除空分类「${name}」？`;
  if (!confirm(msg)) return;
  const hit = projAll().filter((p) => (p.group || '') === name);
  hit.forEach((p) => { p.group = ''; });
  forgetGroup(name);
  const fold = projFoldMap();
  delete fold[name];
  saveProjFold(fold);
  if (S.projFilter === name) S.projFilter = '';
  renderProjTools();
  renderProjList();
  try {
    const r = await api('/api/projgroups', { method: 'POST', body: { from: name, to: '' } });
    toast(r.changed ? `分类已解散，${r.changed} 张画布移到未分类` : '分类已删除');
  } catch (e) {
    hit.forEach((p) => { p.group = name; });
    rememberGroup(name);
    renderProjTools();
    renderProjList();
    toast('解散失败：' + e.message, true);
  }
}

/* ── 多选批量移动 ── */
function toggleProjSel(pid) {
  const at = S.projSel.indexOf(pid);
  if (at >= 0) S.projSel.splice(at, 1);
  else S.projSel.push(pid);
  renderProjList();
}
function clearProjSel(keepMode) {
  S.projSel = [];
  if (!keepMode) S.projSelMode = false;
  renderProjBatch();
}
function renderProjBatch() {
  const bar = $('#projBatch');
  const btn = $('#projSelMode');
  if (btn) {
    btn.classList.toggle('on', !!S.projSelMode);
    btn.textContent = S.projSelMode ? '退出多选' : '多选';
  }
  if (!bar) return;
  bar.hidden = !S.projSelMode;
  const n = $('#projBatchN');
  if (n) n.textContent = S.projSel.length ? `已选 ${S.projSel.length} 张` : '点画布选中，可批量移动';
}

/* 改名用组头内联输入框，不要 prompt：系统弹窗在网页里又丑又不能撤销 */
function startGroupRename(sec) {
  if (!sec || sec.querySelector('.pgrp-in')) return;
  const head = sec.querySelector('.pgrp-head');
  // 搜索/筛选时组头是静态的（没有 data-gfold），名字要从 data-gname 取
  const from = head?.dataset.gfold || head?.dataset.gname || '';
  const b = head?.querySelector('b');
  if (!from || !b) return;
  const inp = document.createElement('input');
  inp.className = 'pgrp-in';
  inp.value = from;
  inp.maxLength = 24;
  inp.spellcheck = false;
  b.replaceWith(inp);
  inp.focus();
  inp.select();
  let done = false;
  const finish = (ok) => {
    if (done) return;
    done = true;
    const to = inp.value.trim().slice(0, 24);
    if (!ok || to === from) { renderProjList(); return; }
    renameGroup(from, to);
  };
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); finish(true); }
    else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
  });
  inp.addEventListener('blur', () => finish(true));
}

async function renameGroup(from, dst) {
  if (!dst) { toast('分类名不能为空；想把它们移出分类，点卡片上的标签选「移出分类」', true); renderProjList(); return; }
  // 乐观更新：先本地改完立刻重绘，再后台写服务端。
  // 不走「等 /api/state 回来再画」——ComfyUI 离线时 /api/state 要等几秒超时，
  // 改个名字让用户盯 8 秒空白太难受了。
  const hit = projAll().filter((p) => (p.group || '') === from);
  hit.forEach((p) => { p.group = dst; });
  if (S.projFilter === from) S.projFilter = dst;
  const fold = projFoldMap();
  if (from in fold) {
    fold[dst] = fold[from];
    delete fold[from];
    saveProjFold(fold);
  }
  // 分类名索引跟着改：空分类改名后不能凭空消失
  const meta = projMeta();
  if (meta[from] || !hit.length) {
    const rec = meta[from] || { created: new Date().toISOString() };
    delete meta[from];
    meta[dst] = meta[dst] || rec;
    saveProjMeta(meta);
  }
  rememberGroup(dst);
  renderProjTools();
  renderProjList();
  try {
    const r = await api('/api/projgroups', { method: 'POST', body: { from, to: dst } });
    toast(r.changed ? `已改名，${r.changed} 张画布跟着走` : '分类已更新');
    refreshState().then(() => { renderProjTools(); renderProjList(); }).catch(() => {});
  } catch (e) {
    hit.forEach((p) => { p.group = from; });
    if (S.projFilter === dst) S.projFilter = from;
    renderProjTools();
    renderProjList();
    toast('改名失败：' + e.message, true);
  }
}

function toggleFoldAll() {
  const all = projAll();
  const gs = projGrouped(all.filter(projMatch));
  const dense = all.length > 12;
  const fold = projFoldMap();
  const anyOpen = gs.some((g, i) => {
    const k = g.name || PROJ_NONE;
    return !(k in fold ? !!fold[k] : (dense && i > 0));
  });
  gs.forEach((g, i) => { fold[g.name || PROJ_NONE] = anyOpen ? 1 : 0; });
  saveProjFold(fold);
  renderProjList();
  toast(anyOpen ? '已全部折叠' : '已全部展开');
}

/* ───────────────────────────── 打开项目 ───────────────────────────── */
async function openProject(id, stage) {
  try {
    stopMedia();                       // 换工程前先把上一个工程的播放器停掉
    const r = await api('/api/project/' + id);
    S.project = r.project;
    S.selShot = (r.project.shots[0] || {}).id || null;
    S.fix = { mode: 'window', t1: 0, t2: 2, keepAudio: false, note: '', take: null };
    S.stage = stage || 'script';
    S.drawer = !!stage;
    S.stageHtml = ''; S.stageHtmlKey = '';   // 换工程：允许整块重绘
    S.canvas = { pos: storedLayout(), zoom: 1, panX: 0, panY: 0 };
    resetHistory();
    applyPrefs();
    $('#boot').classList.add('hidden');
    $('#work').classList.remove('hidden');
    closeLibrary();
    closeAssetModal();
    $('#projName').value = S.project.name;
    location.hash = S.drawer ? `p=${id}&s=${S.stage}` : `p=${id}`;
    renderWork();
    applyWorld();
    requestAnimationFrame(() => {
      drawWires();
      if (canvasEmpty()) {
        S.canvas.zoom = 1; S.canvas.panX = 0; S.canvas.panY = 0; applyWorld();
      } else if (!S.drawer) fitView();
    });
  } catch (e) { toast('打开失败：' + e.message, true); }
}

async function createProject(afterStage) {
  // 正在看某个分类时新建，默认就落在这个分类里——多数情况是在给同一个系列加下一集
  const g = (S.projFilter && S.projFilter !== PROJ_NONE) ? S.projFilter : '';
  const name = prompt(g ? `给这张画布起个名字（会归到「${g}」）` : '给这张画布起个名字', '未命名画布');
  if (name === null) return;
  try {
    const r = await api('/api/project', { method: 'POST', body: { name: name || '未命名画布', group: g } });
    await refreshState();
    await openProject(r.project.id, afterStage || 'script');
    toast(g ? `画布已建好，归到「${g}」` : '画布已建好，先写一句主题吧');
  } catch (e) { toast('创建失败：' + e.message, true); }
}

async function deleteProject() {
  const p = S.project;
  if (!p) return;
  if (!confirm(`永久删除画布「${p.name}」？\n工程目录、take、成片都会被删掉，无法恢复。`)) return;
  try {
    await api('/api/project/' + p.id, { method: 'DELETE' });
    // 从本地列表也摘掉，回首页时不会还挂着一张已经删掉的卡
    if (S.state) S.state.projects = projAll().filter((x) => x.id !== p.id);
    S.projSig = projSig();
    S.project = null; S.selShot = null; S.drawer = false;
    closeLibrary(); closeAssetModal();
    $('#work').classList.add('hidden'); $('#boot').classList.remove('hidden');
    location.hash = '';
    await refreshState();
    renderBoot();
    toast('画布已删除');
  } catch (e) { toast('删除失败：' + e.message, true); }
}

/* ───────────────────────────── 画布工作台 ───────────────────────────── */
const stageName = (k) => (STAGES.find((x) => x[0] === k) || [, k])[1];
const stageNo = (k) => (STAGES.find((x) => x[0] === k) || [, '', ''])[2];

function layoutKey() { return 'h3.layout.' + ((S.project && S.project.id) || 'none'); }

function defaultLayout() {
  const pos = {};
  // 手机竖屏放不下三列：两列三行，缩到 45% 也不会左右切掉节点
  const narrow = (window.innerWidth || 1200) < 720;
  STAGES.forEach(([k], i) => {
    const cols = narrow ? 2 : 3;
    const col = i % cols, row = Math.floor(i / cols);
    pos[k] = { x: (narrow ? 215 : 140) + col * (narrow ? 300 : 336), y: 130 + row * (narrow ? 236 : 262) };
  });
  return pos;
}

function storedLayout() {
  try {
    const raw = JSON.parse(localStorage.getItem(layoutKey()) || 'null');
    if (raw) return Object.assign(defaultLayout(), raw);
  } catch (e) { /* ignore */ }
  return defaultLayout();
}

function saveLayout(pos) {
  try { localStorage.setItem(layoutKey(), JSON.stringify(pos)); } catch (e) { /* ignore */ }
}

function computeCounts() {
  const p = S.project;
  const shots = p.shots || [];
  const jobs = (S.state && S.state.jobs) || [];
  const running = jobs.filter((j) => j.status === 'running' || j.status === 'queued').length;
  S.counts = {
    script: shots.length,
    cast: (p.characters || []).length,
    board: shots.filter((s) => s.takes.length).length,
    line: running,
    fix: shots.filter((s) => s.takes.length).length,
    final: p.final ? 1 : 0,
  };
  return S.counts;
}

function renderWork() {
  if (!S.project) return;
  computeCounts();
  $('#projName').value = S.project.name;
  $('#aspectChip').textContent = S.project.aspect || '9:16';
  renderPills();
  if (!S.canvas.pos) S.canvas.pos = storedLayout();
  renderNodes();
  renderCenter();
  renderDrawer();
  hookVideos();
  requestAnimationFrame(drawWires);
}

function nodeCard(k) {
  const p = S.project;
  const shots = p.shots || [];
  const chars = p.characters || [];
  const n = (S.counts || {})[k] || 0;
  let body = '';
  let foot = '';
  if (k === 'script') {
    body = shots.length
      ? `<div class="node-lines">${shots.slice(0, 3).map((s) => `<span>· ${esc(s.title)}</span>`).join('')}${shots.length > 3 ? `<span class="dim">… 共 ${shots.length} 镜</span>` : ''}</div>`
      : '<div class="node-empty">还没有镜头，点进来写第一句</div>';
    foot = `<span class="chip">${shots.length} 镜</span>`;
  } else if (k === 'cast') {
    const stills = chars.filter((c) => c.still);
    body = chars.length
      ? `<div class="node-thumbs">${chars.slice(0, 4).map((c) => (c.still
          ? `<img src="/media/${p.id}/${c.still}" alt="" loading="lazy">`
          : `<div class="ph">${esc((c.name || '?').slice(0, 1))}</div>`)).join('')}</div>
         <div class="node-sub">${chars.length} 个角色 · ${stills.length} 张定妆</div>`
      : '<div class="node-empty">纯风景片可以跳过这一步</div>';
    foot = `<span class="chip">${chars.length}</span>`;
  } else if (k === 'board') {
    body = shots.length
      ? `<div class="node-thumbs">${shots.slice(0, 4).map((s) => {
        const t = s.takes.find((x) => x.id === s.active_take) || s.takes[s.takes.length - 1];
        return t ? `<img src="${takePoster(p.id, t)}" alt="" loading="lazy">` : '<div class="ph">S</div>';
      }).join('')}</div>
         <div class="node-sub">${shots.filter((s) => s.takes.length).length}/${shots.length} 镜有片</div>`
      : '<div class="node-empty">先去剧本写几镜</div>';
    foot = `<span class="chip">${shots.filter((s) => s.takes.length).length}/${shots.length}</span>`;
  } else if (k === 'line') {
    const jobs = (S.state && S.state.jobs) || [];
    const run = jobs.find((j) => j.status === 'running') || jobs.find((j) => j.status === 'queued');
    const qd = (S.state && S.state.queue && S.state.queue.depth) || 0;
    body = run
      ? `<div class="node-sub">${esc(run.title)}</div>
         <div class="node-bar"><i style="width:${Math.round(run.progress || 0)}%"></i></div>
         <div class="node-sub dim">${esc(run.phase || '')}</div>
         ${qd ? `<div class="node-sub dim">后面还排着 ${qd} 个任务</div>` : ''}`
      : '<div class="node-empty">队列空闲，生成任务会排在这里</div>';
    foot = `<span class="chip ${run ? 'warn' : ''}">${run ? (qd ? `排队 ${qd}` : '运行中') : '待命'}</span>`;
  } else if (k === 'fix') {
    const withTakes = shots.filter((s) => s.takes.length);
    body = withTakes.length
      ? `<div class="node-thumbs">${withTakes.slice(0, 4).map((s) => {
        const t = s.takes.find((x) => x.id === s.active_take) || s.takes[s.takes.length - 1];
        return `<img src="${takePoster(p.id, t)}" alt="" loading="lazy">`;
      }).join('')}</div>
         <div class="node-sub">${withTakes.length} 镜可局部重绘</div>`
      : '<div class="node-empty">生成成片后可以只重画某几秒</div>';
    foot = `<span class="chip">${withTakes.length}</span>`;
  } else {
    body = p.final
      ? `<video src="/media/${p.id}/${p.final.file}" muted preload="metadata" playsinline></video>
         <div class="node-sub">${fmt(p.final.dur)} · ${(p.final.shots || []).length} 段</div>`
      : '<div class="node-empty">镜头齐了再合成成片</div>';
    foot = p.final ? '<span class="chip ok">已合成</span>' : '<span class="chip">未合成</span>';
  }
  return `
    <div class="node-head"><i>${stageNo(k)}</i><span>${stageName(k)}</span><em>${n || ''}</em></div>
    <div class="node-body">${body}</div>
    <div class="node-foot">${foot}<b class="node-open">打开 ›</b></div>`;
}

function renderNodes() {
  const box = $('#nodes');
  if (!box || !S.project) return;
  const flow = phoneFlow();     // 手机上是竖排列表，不需要绝对坐标
  box.innerHTML = STAGES.map(([k]) => {
    const pos = (S.canvas.pos && S.canvas.pos[k]) || { x: 140, y: 130 };
    const at = flow ? '' : ` style="left:${pos.x}px;top:${pos.y}px"`;
    return `<div class="node ${S.drawer && S.stage === k ? 'on' : ''}" data-stage="${k}"${at}>${nodeCard(k)}</div>`;
  }).join('');
}

function drawWires() {
  const svg = $('#wires');
  const box = $('#nodes');
  if (!svg || !box) return;
  const nodes = $$('.node', box);
  if (!nodes.length) { svg.innerHTML = ''; return; }
  const paths = [];
  for (let i = 0; i < nodes.length - 1; i++) {
    const a = nodes[i], b = nodes[i + 1];
    const ax = a.offsetLeft + a.offsetWidth, ay = a.offsetTop + a.offsetHeight / 2;
    const bx = b.offsetLeft, by = b.offsetTop + b.offsetHeight / 2;
    const dx = Math.max(46, Math.abs(bx - ax) * 0.5);
    const on = S.drawer && (S.stage === a.dataset.stage || S.stage === b.dataset.stage);
    paths.push(`<path class="${on ? 'on' : ''}" d="M${ax},${ay} C${ax + dx},${ay} ${bx - dx},${by} ${bx},${by}"/>`);
  }
  svg.innerHTML = paths.join('');
}

function canvasEmpty() {
  const p = S.project;
  return !p || (!(p.shots || []).length && !(p.characters || []).length);
}

function renderCenter() {
  const box = $('#canvasCenter');
  if (!box || !S.project) return;
  const empty = canvasEmpty();
  box.hidden = !empty;
  // 空画布也把六个节点铺出来：新项目第一步常常就是「把角色图拖进 ② 角色」，
  // 节点藏起来就没有落点，拖过去只会看到禁止符号。引导文案改到底部，不压节点。
  const nodes = $('#nodes');
  if (nodes) nodes.hidden = false;
  const wires = $('#wires');
  if (wires) wires.hidden = empty;
}

/* ── 重绘时保住视频 ────────────────────────────────────────────────
   后台每 2 秒轮询一次状态，队列在跑时 3.5 秒就会重新拉项目并重写 #stage。
   innerHTML 一重写，<video> 就是新元素，浏览器只能从 0 秒重新加载——
   表现就是「放着放着又从头开始」。这里做两件事：
   1) 阶段内容没变就完全不重写（绝大多数轮询都属于这种）；
   2) 真要重写时，把在播视频的进度 / 播放状态接回去。                */
const vidKey = (v) => v.getAttribute('src') || '';

function snapVideos(root) {
  return $$('video', root).map((v) => ({
    src: vidKey(v), t: v.currentTime || 0, paused: v.paused,
    muted: v.muted, vol: v.volume, rate: v.playbackRate || 1,
  })).filter((x) => x.src);
}

function restoreVideos(snaps, root) {
  if (!snaps.length) return;
  // 视图已经藏起来（回了首页 / 换了阶段）就别把声音接回来——否则每 2 秒
  // 一次的轮询重绘都会让「已经关掉的」播放器重新开声。
  if (root && root.hidden) return;
  $$('video', root).forEach((v) => {
    const s = snaps.find((x) => x.src === vidKey(v));
    if (!s) return;
    const resume = () => {
      v.muted = s.muted;
      v.volume = s.vol;
      v.playbackRate = s.rate;
      if (s.t > 0.05) { try { v.currentTime = s.t; } catch (e) { /* 元数据没到就放弃这次 */ } }
      if (!s.paused) v.play().catch(() => {});
    };
    if (v.readyState >= 1) resume();
    else v.addEventListener('loadedmetadata', resume, { once: true });
  });
}

/* ── 视频加载进度：让人看得见「已经加载到哪」，没下完也能先看已下好的部分 ──
   浏览器只在按下播放后才认真缓冲的话，用户会以为「视频坏了」。
   所以：带控件的播放器一律 preload=auto，并在视频上挂一条实时缓冲进度 + 一句人话状态。 */
const VID_HOOKED = new WeakSet();

function hookVideos(root) {
  const scope = root || document;
  const list = scope.matches && scope.matches('video') ? [scope] : $$('video', scope);
  list.forEach((v) => {
    if (VID_HOOKED.has(v)) return;
    VID_HOOKED.add(v);
    try { mountVideoLoad(v); } catch (e) { /* 挂不上也不该影响播放 */ }
  });
}

function mountVideoLoad(v) {
  const host = v.parentElement;
  if (!host) return;
  if (v.hasAttribute('controls') || !v.muted) v.preload = 'auto';
  if (getComputedStyle(host).position === 'static') host.classList.add('vid-host');
  const box = document.createElement('div');
  box.className = 'vid-load';
  box.innerHTML = `<div class="vid-load-bar"><i></i></div>
    <div class="vid-load-txt"><i class="vid-dot"></i><span>读取中…</span></div>`;
  host.appendChild(box);
  const bar = box.querySelector('.vid-load-bar > i');
  const txt = box.querySelector('span');
  const upd = () => {
    const dur = isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
    let buf = 0;
    try { if (v.buffered.length) buf = v.buffered.end(v.buffered.length - 1); } catch (e) { buf = 0; }
    const pct = dur > 0 ? Math.min(100, (buf / dur) * 100) : 0;
    bar.style.width = pct.toFixed(1) + '%';
    if (v.error) {
      box.className = 'vid-load err';
      txt.textContent = '加载失败，点这里重试';
      return;
    }
    const full = dur > 0 && buf >= dur - 0.3;
    box.classList.toggle('full', full);
    box.classList.toggle('wait', v.readyState < 3 && !full);
    // 画布上的小缩略视频只留一条细进度，别糊一堆字在卡片上
    box.classList.toggle('mini', v.clientHeight > 0 && v.clientHeight < 130);
    if (full) txt.textContent = '已全部加载';
    else if (v.readyState >= 3) {
      // 浏览器不会一口气下完整个文件，缓冲到 89% 就停住很正常；
      // 这时候说「已缓冲，现在就能播」比一直显示「正在加载」更贴合实际。
      txt.textContent = v.paused
        ? `已缓冲 ${Math.round(pct)}% · ${buf.toFixed(1)}/${dur.toFixed(1)}s，现在就能播`
        : `已缓冲 ${Math.round(pct)}% · ${buf.toFixed(1)}/${dur.toFixed(1)}s，可边下边看`;
    } else if (dur > 0) txt.textContent = `正在加载 ${Math.round(pct)}% · ${buf.toFixed(1)}/${dur.toFixed(1)}s`;
    else txt.textContent = '正在读取视频信息…';
  };
  ['loadedmetadata', 'loadeddata', 'progress', 'suspend', 'stalled', 'canplay', 'canplaythrough',
    'playing', 'waiting', 'seeking', 'seeked', 'timeupdate', 'durationchange', 'error', 'emptied']
    .forEach((ev) => v.addEventListener(ev, upd));
  // 失败时点一下重新拉一次，不用刷新整页
  box.addEventListener('click', () => { if (v.error) { v.load(); setTimeout(upd, 400); } });
  upd();
}

/* 返回 true 表示 DOM 真被重写过（调用方需要重新 bind） */
function paintStage() {
  const stage = $('#stage');
  if (!stage) return false;
  const fn = { script: renderScript, cast: renderCast, board: renderBoard, line: renderLine, fix: renderFix, final: renderFinal }[S.stage];
  const html = fn ? fn() : '';
  if (S.stageHtmlKey === S.stage && S.stageHtml === html) return false;
  const snaps = snapVideos(stage);
  stage.innerHTML = html;
  S.stageHtmlKey = S.stage;
  S.stageHtml = html;
  restoreVideos(snaps, stage);
  hookVideos(stage);
  return true;
}

function drawerSub() {
  const p = S.project;
  const c = S.counts || {};
  if (S.stage === 'script') return `${c.script || 0} 镜`;
  if (S.stage === 'cast') return `${c.cast || 0} 个角色`;
  if (S.stage === 'board') return `${c.board || 0}/${c.script || 0} 镜有片`;
  if (S.stage === 'line') return c.line ? `${c.line} 个任务在跑` : '队列空闲';
  if (S.stage === 'fix') return `${c.fix || 0} 镜可修`;
  return p.final ? `已合成 ${fmt(p.final.dur)}` : '未合成';
}

function renderDrawer() {
  const d = $('#drawer');
  if (!d) return;
  d.hidden = !S.drawer;
  $$('.node').forEach((n) => n.classList.toggle('on', S.drawer && n.dataset.stage === S.stage));
  if (!S.drawer) return;
  $('#drawerTitle').textContent = `${stageNo(S.stage)} ${stageName(S.stage)}`;
  $('#drawerSub').textContent = drawerSub();
  if (paintStage()) bindStage();
  renderInspector();
}

function switchStage(stage) {
  if (S.stage !== stage) stopMedia($('#stage') || document);   // 换阶段先停掉上一页在播的片子
  S.stage = stage;
  S.drawer = true;
  if (S.project) location.hash = `p=${S.project.id}&s=${stage}`;
  renderWork();
}

function openStage(stage) { switchStage(stage); }

function closeDrawer() {
  stopMedia($('#stage') || document);
  S.drawer = false;
  if (S.project) location.hash = `p=${S.project.id}`;
  renderWork();
}

/* ── 画布平移 / 缩放 ── */
/* 手机竖屏不用「自由画布」那套：屏幕只有 390px，六张卡缩到 38% 后字全糊，
   手指一划还容易把画布拖走。窄屏改成竖向卡片流，交给浏览器原生滚动。 */
const PHONE_MQ = window.matchMedia('(max-width: 700px)');
function phoneFlow() { return PHONE_MQ.matches; }

function applyWorld() {
  const world = $('#world');
  if (!world) return;
  if (phoneFlow()) {
    world.style.transform = 'none';
    const pct = $('#zoomPct');
    if (pct) pct.textContent = '100%';
    return;
  }
  world.style.transform = `translate(${S.canvas.panX}px, ${S.canvas.panY}px) scale(${S.canvas.zoom})`;
  const pct = $('#zoomPct');
  if (pct) pct.textContent = Math.round(S.canvas.zoom * 100) + '%';
}

function setZoom(z, cx, cy) {
  const canvas = $('#canvas');
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (cx === undefined) cx = rect.width / 2;
  if (cy === undefined) cy = rect.height / 2;
  const old = S.canvas.zoom;
  z = Math.max(0.4, Math.min(1.8, z));
  if (Math.abs(z - old) < 0.001) return;
  S.canvas.panX = cx - (cx - S.canvas.panX) * (z / old);
  S.canvas.panY = cy - (cy - S.canvas.panY) * (z / old);
  S.canvas.zoom = z;
  applyWorld();
}

function fitView() {
  const canvas = $('#canvas');
  const nodes = $$('.node');
  if (!canvas || !nodes.length || canvasEmpty()) return;
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  nodes.forEach((n) => {
    minX = Math.min(minX, n.offsetLeft);
    minY = Math.min(minY, n.offsetTop);
    maxX = Math.max(maxX, n.offsetLeft + n.offsetWidth);
    maxY = Math.max(maxY, n.offsetTop + n.offsetHeight);
  });
  if (!isFinite(minX) || maxX <= minX || maxY <= minY) return;
  const c = canvas.getBoundingClientRect();
  const pad = 90;
  const minZ = c.width < 620 ? 0.28 : 0.45;   // 手机屏幕窄，45% 兜不住六张卡
  const z = Math.max(minZ, Math.min(1.25, Math.min((c.width - pad * 2) / (maxX - minX), (c.height - pad * 2) / (maxY - minY))));
  S.canvas.zoom = z;
  S.canvas.panX = (c.width - (maxX - minX) * z) / 2 - minX * z;
  S.canvas.panY = (c.height - (maxY - minY) * z) / 2 - minY * z;
  applyWorld();
}

let suppressClickUntil = 0;

/* ── 画布偏好 / 布局历史：对齐 updream 的撤销重做、连线、明暗主题 ── */
const PREF_KEY = 'h3.canvas.prefs';
const prefs = Object.assign({ tool: 'select', hideWires: false, light: false },
  (() => { try { return JSON.parse(localStorage.getItem(PREF_KEY) || '{}'); } catch (e) { return {}; } })());
const hist = { stack: [], idx: 0 };
const actionLog = [];

const snapLayout = () => JSON.stringify(S.canvas.pos || {});
function resetHistory() { hist.stack = [snapLayout()]; hist.idx = 0; }
function commitHistory(label) {
  const cur = snapLayout();
  if (hist.stack[hist.idx] === cur) return;
  hist.stack = hist.stack.slice(0, hist.idx + 1);
  hist.stack.push(cur);
  hist.idx = hist.stack.length - 1;
  if (hist.idx > 60) { hist.stack.shift(); hist.idx--; }
  if (label) {
    actionLog.unshift(`${label} · ${new Date().toLocaleTimeString('zh-CN', { hour12: false }).slice(0, 5)}`);
    actionLog.length = Math.min(actionLog.length, 30);
  }
}
function applyHistory() {
  const s = hist.stack[hist.idx];
  if (!s) return;
  S.canvas.pos = JSON.parse(s);
  saveLayout(S.canvas.pos);
  renderNodes();
  requestAnimationFrame(drawWires);
}
function undoLayout() {
  if (hist.idx <= 0) return toast('没有可撤销的操作');
  hist.idx--; applyHistory(); toast('已撤销');
}
function redoLayout() {
  if (hist.idx >= hist.stack.length - 1) return toast('没有可重做的操作');
  hist.idx++; applyHistory(); toast('已重做');
}
function applyPrefs() {
  const canvas = $('#canvas');
  if (canvas) canvas.classList.toggle('panmode', prefs.tool === 'pan');
  $$('#toolbar [data-tool]').forEach((b) => {
    if (b.dataset.tool === 'select' || b.dataset.tool === 'pan') b.classList.toggle('on', b.dataset.tool === prefs.tool);
    else if (b.dataset.tool === 'wires') b.classList.toggle('on', prefs.hideWires);
  });
  document.body.classList.toggle('light', !!prefs.light);
  const wires = $('#wires');
  if (wires) wires.style.display = prefs.hideWires ? 'none' : '';
  const th = document.querySelector('#toolbar [data-tool="theme"]');
  if (th) th.textContent = prefs.light ? '☾' : '☀';
  try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch (e) { /* ignore */ }
}

function startNodeDrag(ev, el) {
  if (ev.button !== 0) return;
  const key = el.dataset.stage;
  const pos = S.canvas.pos[key] || (S.canvas.pos[key] = { x: 140, y: 130 });
  const z = S.canvas.zoom || 1;
  const sx = ev.clientX, sy = ev.clientY, ox = pos.x, oy = pos.y;
  let moved = false;
  el.classList.add('dragging');
  let done = false;
  const move = (e) => {
    const dx = (e.clientX - sx) / z, dy = (e.clientY - sy) / z;
    if (Math.abs(dx) + Math.abs(dy) > 3) moved = true;
    pos.x = Math.max(12, ox + dx);
    pos.y = Math.max(12, oy + dy);
    el.style.left = pos.x + 'px';
    el.style.top = pos.y + 'px';
    drawWires();
  };
  const up = () => {
    if (done) return;
    done = true;
    window.removeEventListener('pointermove', move);
    window.removeEventListener('pointerup', up);
    window.removeEventListener('pointercancel', up);
    el.classList.remove('dragging');
    if (moved) {
      saveLayout(S.canvas.pos);
      commitHistory('拖动节点');
      suppressClickUntil = Date.now() + 240;
    }
  };
  window.addEventListener('pointermove', move);
  window.addEventListener('pointerup', up);
  // 触屏上浏览器会把手势判成滚动并直接发 pointercancel（没有 pointerup），
  // 漏掉这个监听就会留下拖拽状态，之后点节点变成拖节点。
  window.addEventListener('pointercancel', up);
  ev.preventDefault();
}

function startPan(ev) {
  const sx = ev.clientX, sy = ev.clientY;
  const px = S.canvas.panX, py = S.canvas.panY;
  const canvas = $('#canvas');
  canvas.classList.add('panning');
  let done = false;
  const move = (e) => {
    S.canvas.panX = px + (e.clientX - sx);
    S.canvas.panY = py + (e.clientY - sy);
    applyWorld();
  };
  const up = () => {
    if (done) return;
    done = true;
    window.removeEventListener('pointermove', move);
    window.removeEventListener('pointerup', up);
    window.removeEventListener('pointercancel', up);
    canvas.classList.remove('panning');
  };
  window.addEventListener('pointermove', move);
  window.addEventListener('pointerup', up);
  window.addEventListener('pointercancel', up);
  ev.preventDefault();
}

/* ───────────────────────────── ① 剧本 ───────────────────────────── */
function renderScript() {
  const p = S.project;
  const shots = p.shots || [];
  return `
  <div class="stage-head">
    <div><h1>创作剧本</h1>
      <p>按 H3 的三段式写：<b>画面</b>（主体/动作/镜头/光线）+ <b>时间线</b>（0-2s 做什么）+ <b>音轨</b>（乐器/环境声/转场）。留空音轨，成片就是默片。也可以点右上角「导入 JSON」把别的 AI 生成的提示词批量导入；点「提示词规范」复制文档发给 AI。</p></div>
  </div>

  <div class="card">
    <h3>画布设定 <span class="tag">project</span>
      <button class="btn sm danger" style="margin-left:auto" data-act="delproject">删除画布</button></h3>
    <div class="field"><label class="lbl">标题</label>
      <input class="input" data-pf="name" value="${esc(p.name)}"></div>
    <div class="grid2">
      <div class="field"><label class="lbl">一句话主题</label>
        <input class="input" data-pf="logline" value="${esc(p.logline || '')}" placeholder="例：一只小橘猫在雨夜便利店门口等一碗关东煮"></div>
      <div class="field"><label class="lbl">整体风格 <span class="hint">会注入每条提示词</span></label>
        <input class="input" data-pf="style" value="${esc(p.style || '')}" placeholder="电影感写实 / 治愈系 3D 萌宠 / 国风水墨"></div>
    </div>
    <div class="field" style="max-width:220px"><label class="lbl">画幅</label>
      <select data-pf="aspect">${ASPECTS.map(([v, t]) => `<option value="${v}" ${p.aspect === v ? 'selected' : ''}>${t}</option>`).join('')}</select>
    </div>
  </div>

  <div class="card">
    <h3>分镜脚本 <span class="tag">${shots.length} shots</span>
      <button class="btn sm ghost" data-act="jsonspec" title="复制规范化文档，发给别的 AI 生成提示词">提示词规范</button>
      <button class="btn sm" data-act="importscript" title="粘贴别的 AI 生成的 JSON 分镜，一键规范化导入">导入 JSON</button>
      <button class="btn sm" style="margin-left:auto" data-act="addshot">+ 加一镜</button></h3>
    <div class="ref-palette">
      <span class="lbl">引用块</span>${refPalette()}
      <span class="hint" style="margin-left:auto">点标签插入光标处，或直接拖进「画面」</span>
    </div>
    ${shots.length ? `<div class="shot-list">${shots.map(shotEditor).join('')}</div>`
      : '<div class="empty">还没有镜头。点「+ 加一镜」写下第一个画面。</div>'}
  </div>`;
}

/* ── 引用块：@角色：光崽|姿态：躺卧| / @背景：草地| ── */
const RE_CHAR_REF = /@角色[:：]\s*([^|@\n]+)(?:\|\s*姿态[:：]\s*([^|@\n]+))?\|?/g;
const RE_BG_REF = /@背景[:：]\s*([^|@\n]+)\|?/g;

function parseRefs(text) {
  const out = [];
  let m;
  RE_CHAR_REF.lastIndex = 0;
  while ((m = RE_CHAR_REF.exec(text))) out.push({ type: '角色', name: m[1].trim(), pose: (m[2] || '').trim() });
  RE_BG_REF.lastIndex = 0;
  while ((m = RE_BG_REF.exec(text))) out.push({ type: '背景', name: m[1].trim(), pose: '' });
  return out;
}

function refBlocksHtml(text) {
  const refs = parseRefs(text || '');
  if (!refs.length) return '<span class="ref-none">还没有引用块 · 点上方标签插入</span>';
  return refs.map((r) => `<span class="ref-block ${r.type === '角色' ? 'is-char' : 'is-bg'}">
      <b>@${r.type}</b>${esc(r.name)}${r.pose ? `<em>｜姿态：${esc(r.pose)}</em>` : ''}</span>`).join('');
}

function refPalette() {
  const chips = [];
  for (const c of (S.project.characters || [])) {
    const states = c.states || [];
    const st = states.find((x) => x.id === c.state) || states[0];
    const pose = st ? (st.name || '') : '';
    const label = `@角色：${c.name}${pose ? '|姿态：' + pose : ''}|`;
    chips.push(`<button class="ref-chip is-char" draggable="true" data-token="${esc(label)}" title="点击插入光标处，或直接拖进「画面」">${esc(label)}</button>`);
  }
  for (const b of (S.project.backgrounds || [])) {
    const label = `@背景：${b.name}|`;
    chips.push(`<button class="ref-chip is-bg" draggable="true" data-token="${esc(label)}" title="点击插入光标处，或直接拖进「画面」">${esc(label)}</button>`);
  }
  return chips.length ? chips.join('')
    : '<span class="ref-none">还没有角色/背景 · 先去「角色」页添加</span>';
}

function insertRefToken(token, ta) {
  if (!token) return;
  let el = ta || S.lastField;
  if (!el || !el.isConnected) {
    const sid = S.selShot || (S.project.shots || [])[0]?.id;
    el = sid ? document.querySelector(`#stage .shot[data-sid="${sid}"] textarea[data-f="scene"]`) : null;
  }
  if (!el) return toast('先点一下某一镜的「画面」输入框', true);
  const start = el.selectionStart ?? el.value.length;
  const end = el.selectionEnd ?? start;
  el.value = el.value.slice(0, start) + token + el.value.slice(end);
  el.focus();
  el.selectionStart = el.selectionEnd = start + token.length;
  S.lastField = el;
  el.dispatchEvent(new Event('input', { bubbles: true }));
}

function refreshRefBlocks(el) {
  const shotEl = el.closest('[data-sid]');
  if (!shotEl) return;
  const box = shotEl.querySelector('.ref-blocks');
  if (!box) return;
  const txt = ['scene', 'timeline', 'prompt']
    .map((f) => shotEl.querySelector(`textarea[data-f="${f}"]`)?.value || '').join('\n');
  box.innerHTML = refBlocksHtml(txt);
}

/* ────────────── 配音（IndexTTS 克隆音色）：分镜里直接出人声 ──────────────
   一镜可以有多句（两个人对白时各用各的音色）。每句都跟着镜头走：
   - text   台词
   - voice  音色 id（音色 = 一段真人参考音频，换它就是换嗓子）
   - emo    情绪预设（音色与情绪解耦：同一把嗓子能讥讽、能发狠）
   - offset 这句在本镜里从第几秒开始说
   - fit    是否按可用时长自动伸缩语速（duration_factor），让配音刚好填满
   点「配音」调本机 IndexTTS 合成，音频直接落进工程目录，成片阶段混音用。 */
const EMO_LIST = ['平静', '得意', '讥讽', '发狠', '慌张', '委屈', '震惊', '兴奋', '温柔', '疲惫'];

function voiceLines(shot) {
  const v = (shot && shot.voice) || {};
  if (Array.isArray(v.lines)) return v.lines;
  if (v.text || v.file) return [v];     // 老数据单句平铺，读的时候当第一句
  return [];
}

function voiceLabel(v) {
  return v.gender ? `${v.name}（${v.gender}）` : v.name;
}

function voiceFieldHtml(sid, s, bare = false) {
  const V = S.voice || { items: [], presets: {} };
  const pid = S.project ? S.project.id : '';
  const lines = voiceLines(s);
  const eng = V.engine || {};
  const ready = eng.alive && eng.loaded;
  const tip = ready ? `音色 ${V.items.length} 个` : (eng.alive ? '引擎已起，模型待加载' : '引擎未启动');
  const optHtml = (cur) => (V.items.length
    ? V.items.map((it) => `<option value="${esc(it.id)}"${it.id === cur ? ' selected' : ''}>${esc(voiceLabel(it))}</option>`).join('')
    : '<option value="">（音色库还没加载）</option>');
  const rows = lines.map((ln, i) => {
    const emo = ln.emo || '平静';
    const emoOpts = EMO_LIST.map((n) => `<option value="${n}"${n === emo ? ' selected' : ''}>${n}</option>`).join('');
    return `
    <div class="vline" data-vline="${i}">
      <div class="vrow vhead">
        <span class="vno">第${i + 1}句</span>
        <input class="input" data-vf="offset" type="number" step="0.1" min="0"
          value="${Number(ln.offset || 0)}" style="width:70px" title="从本镜第几秒开始说">
        <label class="vchk" title="按可用时长自动伸缩语速，刚好填满这一镜">
          <input type="checkbox" data-vf="fit"${ln.fitted === false ? '' : ' checked'}>贴镜头</label>
        <span style="flex:1"></span>
        <button class="btn sm danger" data-act="voiceline_del" data-sid="${sid}" data-line="${i}">删句</button>
      </div>
      <textarea class="textarea" data-vf="text" rows="2" placeholder="这一句的台词">${esc(ln.text || '')}</textarea>
      <div class="vrow">
        <select class="input" data-vf="voice" title="音色">${optHtml(ln.voice || '')}</select>
        <select class="input" data-vf="emo" title="情绪">${emoOpts}</select>
        <button class="btn sm primary" data-act="voicegen" data-sid="${sid}" data-line="${i}">配音</button>
      </div>
      ${ln.file ? `<div class="vprev"><audio controls preload="metadata"
        src="/media/${pid}/${esc(ln.file)}?t=${encodeURIComponent(ln.at || '')}"></audio>
        <span class="hint">${ln.dur ? ln.dur.toFixed(2) + 's' : ''}${s.duration ? ' / 镜头 ' + fmt(s.duration) : ''}</span></div>` : ''}
    </div>`;
  }).join('');
  return `
  <div class="field voice-field${bare ? ' bare' : ''}" data-vsid="${sid}">
    ${bare ? '' : `<label class="lbl">配音 <span class="hint">${esc(tip)} · 几秒音频就能克隆一把嗓子</span></label>`}
    ${rows || '<div class="hint" style="margin:2px 0 6px">这一镜还没配音</div>'}
    <div class="vrow">
      <button class="btn sm ghost" data-act="voiceline_add" data-sid="${sid}">+ 加一句</button>
      <button class="btn sm ghost" data-act="voicebank" data-sid="${sid}">音色库 / 克隆</button>
    </div>
  </div>`;
}

async function loadVoices(force = false) {
  if (!force && S.voice.at && Date.now() - S.voice.at < 60000) return S.voice;
  try {
    const r = await api('/api/voice');
    S.voice = { items: r.voices || [], presets: r.presets || {}, engine: r.engine || {},
                emoRefs: r.emo_refs || [], order: r.order || [], at: Date.now() };
  } catch (e) {
    S.voice = { items: [], presets: {}, engine: { error: e.message }, at: Date.now() };
  }
  return S.voice;
}

function setVoiceLine(sid, i, key, val) {
  const shot = (S.project?.shots || []).find((x) => x.id === sid);
  if (!shot) return;
  const lines = voiceLines(shot).slice();
  while (lines.length <= i) lines.push({});
  const ln = { ...lines[i] };
  if (key === 'fit') ln.fitted = !!val;
  else if (key === 'offset') ln.offset = Math.max(0, Number(val) || 0);
  else ln[key] = val;
  lines[i] = ln;
  shot.voice = { lines };
  patchShot(sid, { voice: { lines } });
}

function addVoiceLine(sid) {
  const shot = (S.project?.shots || []).find((x) => x.id === sid);
  if (!shot) return;
  const lines = voiceLines(shot).slice();
  const prev = lines[lines.length - 1] || {};
  lines.push({ text: '', voice: prev.voice || (S.voice.items[0] || {}).id || '',
               emo: '平静', offset: 0, emo_alpha: 0.8 });
  shot.voice = { lines };
  patchShot(sid, { voice: { lines } }, true);
  renderWork();
}

async function delVoiceLine(sid, i) {
  try {
    await api('/api/voice/voicerm', { method: 'POST', body: { pid: S.project.id, sid, line: i } });
    await openProject(S.project.id, S.stage, true);
    toast('已删除这一句');
  } catch (e) { toast('删除失败：' + e.message, true); }
}

async function genVoice(sid, i, btn) {
  const shot = (S.project?.shots || []).find((x) => x.id === sid);
  const ln = voiceLines(shot)[i] || {};
  const text = (ln.text || '').trim();
  if (!text) return toast('先写台词', true);
  if (!ln.voice) return toast('先选一个音色（点「音色库」可以克隆新的）', true);
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '合成中…'; }
  // 可用时长 = 镜头时长 - 起始偏移 - 收尾留白
  const avail = Math.max(0.6, Number(shot.duration || 0) - Number(ln.offset || 0) - 0.25);
  toast('配音合成中，第一次要等模型加载…');
  try {
    const r = await api('/api/voice/tts', {
      method: 'POST',
      body: { pid: S.project.id, sid, line: i, text, voice: ln.voice,
              emo: ln.emo || '平静', emo_alpha: ln.emo_alpha ?? 0.8,
              fit: ln.fitted !== false, offset: Number(ln.offset || 0),
              target: Number(ln.fitted === false ? 0 : avail) },
    });
    await openProject(S.project.id, S.stage, true);
    loadVoices(true);
    const over = r.over == null ? '' : `（比可用时长${r.over > 0 ? '长' : '短'} ${Math.abs(r.over).toFixed(2)}s）`;
    toast(`配音完成 ${r.line.dur.toFixed(2)}s ${over}`);
  } catch (e) {
    toast('配音失败：' + e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = old || '配音'; }
  }
}

/* 音色库浮层：试听 / 选为当前句 / 上传几句话克隆新音色 / 启引擎 */
async function voiceBankModal(sid, line = 0) {
  await loadVoices(true);
  const V = S.voice;
  const eng = V.engine || {};
  const shot = (S.project?.shots || []).find((x) => x.id === sid);
  const cur = (voiceLines(shot)[line] || {}).voice || '';
  const rows = (V.items || []).map((it) => `
    <div class="vb-row" data-vid="${esc(it.id)}">
      <div class="vb-name"><b>${esc(it.name)}</b>
        <span class="hint">${esc(it.gender || '')} · ${esc(it.tag || '')} · ${(it.sec || 0).toFixed(1)}s</span>
        <div class="hint" style="margin-top:2px">${esc(it.desc || '')}</div></div>
      <audio controls preload="none" src="${esc(it.url)}"></audio>
      <button class="btn sm ${it.id === cur ? 'primary' : 'ghost'}" data-act="voicepick"
        data-sid="${sid}" data-line="${line}" data-vid="${esc(it.id)}">${it.id === cur ? '当前' : '用这个'}</button>
    </div>`).join('') || '<div class="hint">音色库是空的，先上传几秒音频克隆一个。</div>';
  const engLine = eng.loaded ? '<span class="chip ok">引擎就绪</span>'
    : (eng.alive ? '<span class="chip">引擎已起 · 模型待加载</span>' : '<span class="chip">引擎未启动</span>');
  openModal('配音音色库', `
    <p class="hint">音色 = 一段真人参考音频，换音色就是换嗓子，不用训练。情绪和音色是解耦的：同一把嗓子可以说讥讽、也可以发狠。带「情绪参考」的可以额外叠情绪样本。</p>
    <div class="row" style="gap:8px;align-items:center;margin:8px 0">
      ${engLine}<span class="hint">${esc(eng.error || eng.model_dir || '')}</span>
      <span style="flex:1"></span>
      <button class="btn sm ghost" data-act="voiceboot">启动引擎</button>
      <label class="btn sm primary" style="cursor:pointer">
        克隆新音色<input type="file" id="voiceCloneInput" accept="audio/*" hidden>
      </label>
    </div>
    <div class="vb-list">${rows}</div>
    <p class="hint" style="margin-top:10px">克隆建议：3–10 秒、一个人说话、无背景音乐、无回声；说完就停，别拖长尾音。</p>
    <div class="row" style="margin-top:8px;justify-content:flex-end">
      <button class="btn ghost" data-act="genclose">关闭</button>
    </div>`);
  $('#genModal').querySelector('#voiceCloneInput')?.addEventListener('change', async (e) => {
    const f = e.target.files && e.target.files[0];
    if (f) await cloneVoice(f, sid, line);
  });
}

async function cloneVoice(file, sid, line = 0) {
  if (file.size > 25 * 1024 * 1024) return toast('音频太大了（<25MB）', true);
  const name = prompt('给这把嗓子起个名（比如「达哥·低沉男声」）：',
                      file.name.replace(/\.[^.]+$/, ''));
  if (!name) return;
  toast('注册音色中…');
  try {
    const b64 = await blobToB64(file);
    await api('/api/voice/register', { method: 'POST', body: { name, wav_b64: b64, tag: '自定义' } });
    await loadVoices(true);
    toast(`已加入音色库：${name}`);
    voiceBankModal(sid, line);
  } catch (e) { toast('注册失败：' + e.message, true); }
}

function blobToB64(file) {
  return new Promise((res, rej) => {
    const fr = new FileReader();
    fr.onload = () => res(String(fr.result).split(',')[1] || '');
    fr.onerror = () => rej(new Error('读文件失败'));
    fr.readAsDataURL(file);
  });
}

async function startVoiceEngine(btn) {
  if (btn) { btn.disabled = true; btn.textContent = '启动中…'; }
  toast('正在启动配音引擎并加载模型，首次约 1–2 分钟…');
  try {
    await api('/api/voice/start', { method: 'POST', body: {} });
    await loadVoices(true);
    toast('配音引擎就绪');
  } catch (e) {
    toast('启动失败：' + e.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '启动引擎'; }
    renderWork();
  }
}

function shotEditor(s, i) {
  const refText = [s.scene, s.timeline, s.prompt].filter(Boolean).join('\n');
  return `
  <div class="shot ${S.selShot === s.id ? 'sel' : ''}" data-sid="${s.id}">
    <div class="shot-top">
      <span class="shot-no">S${String(i + 1).padStart(2, '0')}</span>
      <input class="shot-title" data-f="title" value="${esc(s.title)}" spellcheck="false">
      <span class="chip ${s.active_take ? 'ok' : ''}">${s.active_take ? '已成片' : '待生成'} · ${fmt(s.duration)} · ${px(s)}</span>
      ${s.relay ? '<span class="chip warn" title="点生成后会等上一镜出片，再自动接它的末帧">接力 · 等上一镜</span>' : ''}
      <button class="btn sm ghost" data-act="shotdetail" title="展开本镜完整提示词与引用图片">详情</button>
      <button class="btn sm primary" data-act="gen">生成</button>
    </div>
    <div class="shot-body">
      <div class="field"><label class="lbl">画面 <span class="hint">主体 / 动作 / 镜头运动 / 光位</span></label>
        <textarea class="textarea" data-f="scene" rows="4" placeholder="雨夜的便利店门口，一只圆滚滚的橘猫撑着透明小伞，镜头缓缓推近…">${esc(s.scene)}</textarea></div>
      <div class="field"><label class="lbl">时间线 <span class="hint">0-2s…</span></label>
        <textarea class="textarea" data-f="timeline" rows="4" placeholder="0s-2s 鱼抬头看雨；2s-4s 门自动打开，暖光洒出；4s-5s 硬切到特写">${esc(s.timeline)}</textarea></div>
      <div class="field"><label class="lbl">音轨 <span class="hint">乐器 / 环境 / 对白</span></label>
        <textarea class="textarea" data-f="audio" rows="4" placeholder="轻柔钢琴 + 雨声环境 + 远处便利店门铃叮咚">${esc(s.audio)}</textarea></div>
      ${voiceFieldHtml(s.id, s)}
    </div>
    <div class="ref-blocks">${refBlocksHtml(refText)}</div>
    <div class="shot-foot">
      <label class="lbl">时长</label>
      <input class="input" data-f="duration" type="number" min="2" max="15" step="1" value="${s.duration}" style="width:74px">
      <label class="lbl">种子</label>
      <input class="input" data-f="seed" value="${s.seed ?? ''}" placeholder="随机" style="width:104px">
      <span style="flex:1"></span>
      <button class="btn sm ghost" data-act="keyframe" title="用角色参考图生成本镜关键帧（首帧）">关键帧</button>
      <button class="btn sm ghost" data-act="chain" title="用上一条的末帧做本镜首帧">末帧接力</button>
      <button class="btn sm ghost" data-act="up">↑</button>
      <button class="btn sm ghost" data-act="down">↓</button>
      <button class="btn sm ghost" data-act="dup">复制</button>
      <button class="btn sm danger" data-act="del">删除</button>
    </div>
    <div class="shot-detail" data-sid="${s.id}" hidden></div>
  </div>`;
}

/* ── 分镜详情：完整提示词 + 本镜引用的图片 ── */
/* 清空手写完整提示词，恢复自动拼接 */
async function resetFinalPrompt(sid) {
  if (!confirm('清空手写的完整提示词，恢复自动拼接？')) return;
  try {
    await patchShot(sid, { final_prompt: '' }, true);
    const box = document.querySelector(`#stage .shot[data-sid="${sid}"] .shot-detail`);
    if (box) { box.dataset.loaded = ''; box.hidden = true; }
    await toggleShotDetail(sid);
    toast('已恢复自动拼接');
  } catch (e) { toast('恢复失败：' + e.message, true); }
}

async function toggleShotDetail(sid) {
  const box = document.querySelector(`#stage .shot[data-sid="${sid}"] .shot-detail`);
  if (!box) return;
  if (!box.hidden) { box.hidden = true; return; }
  box.hidden = false;
  if (box.dataset.loaded) return;
  box.innerHTML = '<div class="hint" style="padding:12px">加载中…</div>';
  try {
    const r = await api(`/api/project/${S.project.id}/shot/${sid}/prompt-preview`);
    box.innerHTML = shotDetailHtml(r);
    bindFields(box);   // 异步插入的 textarea 必须现在绑定，否则改了不保存
    box.dataset.loaded = '1';
  } catch (e) {
    box.innerHTML = `<div class="hint" style="padding:12px">加载失败：${esc(e.message)}</div>`;
  }
}

function shotDetailHtml(r) {
  const q = (u) => u ? esc(encodeURI(u)) : '';
  const tile = (url, label, sub) => url
    ? `<div class="detail-img"><img src="${q(url)}" alt="" loading="lazy"><div class="detail-img-cap"><b>${esc(label)}</b><span>${esc(sub || '')}</span></div></div>`
    : '';
  const imgs = [
    ...(r.refs.omni || []).map((o) => tile(o.url, `Picture ${o.index} · ${o.role === 'character' ? '角色' : o.role === 'background' ? '场景' : '参考'}`, `${o.label || ''} ${(o.desc || '').slice(0, 36)}`)),
    ...(r.refs.characters || []).filter((c) => !(r.refs.omni || []).some((o) => o.file && c.file && o.file.endsWith(c.file)))
      .map((c) => tile(c.url, c.name, '角色 · ' + (c.anchor || '').slice(0, 40))),
    ...(r.refs.backgrounds || []).filter((b) => !(r.refs.omni || []).some((o) => o.file && b.file && o.file.endsWith(b.file)))
      .map((b) => tile(b.url, b.name, '背景 · ' + (b.desc || '').slice(0, 40))),
  ].filter(Boolean);
  const prompt = r.final_prompt || '';
  const overridden = !!r.overridden;
  return `
  <div class="detail-sec">
    <div class="detail-h"><h4>本镜完整提示词 <span class="hint">→ 可直接改，自动保存</span></h4>
      <button class="btn sm ghost" data-act="copydetail" data-sid="${r.shot.id}">复制</button>
      ${overridden ? `<button class="btn sm ghost" data-act="resetfinal" data-sid="${r.shot.id}" title="清空手写内容，恢复自动拼接">恢复自动</button>` : ''}</div>
    <textarea class="textarea detail-prompt-edit" data-f="final_prompt" rows="14" placeholder="留空 = 自动拼接（风格 + 角色锚点 + 三段式）；填写 = 直接用这段，生成时不再叠加注入">${esc(prompt)}</textarea>
    <div class="detail-notes">
      <span class="chip ${r.omni_mode ? 'ok' : ''}">${r.omni_mode ? `全能参考：${(r.refs.omni || []).length} 图` : 'I2V 首帧模式'}</span>
      <span class="chip ${overridden ? 'warn' : 'ok'}">${overridden ? '手写覆盖生效中' : '自动拼接中'}</span>
      <span class="chip">风格注入：${esc(r.style || '未设')}</span>
      <span class="chip">角色锚点：${r.anchor ? (r.anchor.length + ' 字') : '未注入'}</span>
      <span class="chip ${r.shot.active_take ? 'ok' : ''}">${r.shot.takes} 条 take · ${r.shot.active_take ? '已采用' : '未采用'}</span>
    </div>
    <div class="hint" style="margin-top:8px">三段原文（画面 / 时间线 / 音轨）：<br>${esc(r.composed || '（空）')}</div>
    <details style="margin-top:8px"><summary class="hint" style="cursor:pointer">实际送入模型的完整提示词（含图片绑定）</summary><div class="detail-prompt" style="margin-top:6px">${esc(r.send_prompt || prompt || '（空）')}</div></details>
    ${overridden ? `<details style="margin-top:8px"><summary class="hint" style="cursor:pointer">查看自动拼接版本（未手写时的样子）</summary><div class="detail-prompt" style="margin-top:6px">${esc(r.auto_final || '（空）')}</div></details>` : ''}
  </div>
  <div class="detail-sec">
    <h4>本镜引用的图片 <span class="hint">${imgs.length} 张</span></h4>
    ${imgs.length ? `<div class="detail-imgs">${imgs.join('')}</div>`
      : '<div class="hint">这一镜没有引用图片。在「画面」里写 @角色：名字| 或 @背景：名字|，这里就会显示对应定妆图与场景图。</div>'}
    ${r.refs.auto_bg_url && !(r.refs.backgrounds || []).some((b) => b.url === r.refs.auto_bg_url)
      ? `<div class="hint" style="margin-top:8px">背景兜底（未引用但会作为全能参考图送入）：<img src="${q(r.refs.auto_bg_url)}" style="max-width:120px;max-height:80px;vertical-align:middle"></div>`
      : ''}
  </div>`;
}

/* ───────────────────────────── ② 角色 ───────────────────────────── */
function renderCast() {
  const chs = S.project.characters || [];
  return `
  <div class="stage-head">
    <div><h1>设计角色</h1>
      <p>一个角色可以有多张状态图（正常 / 哭 / 战损…）。把资产库里的图拖到画布「② 角色」节点即可添加，生成时用当前选中的状态。</p></div>
  </div>
  ${chs.length ? `<div class="cast-grid">${chs.map(castCard).join('')}</div>`
    : '<div class="empty">把资产库里的角色图拖到画布「② 角色」节点，会自动建角色并加入第一个状态。</div>'}

  <div class="sub-head">
    <h3>背景 / 场景 <span class="tag">${(S.project.backgrounds || []).length}</span>
      <button class="btn sm" data-act="addbg">+ 添加背景</button></h3>
      <p class="hint">上传场景图后，在剧本里用 <code>@背景：名字</code> 引用。人物镜会把角色原图和场景原图分别作为全能参考图送入 H3，不再裁切合成首帧。</p>
  </div>
  <div class="bg-grid">${(S.project.backgrounds || []).map(bgCard).join('')
    || '<div class="empty">还没有背景图。点「+ 添加背景」上传一张场景图。</div>'}</div>`;
}

function bgCard(b) {
  return `
  <div class="bg-card" data-bid="${b.id}">
    <div class="bg-thumb">${b.file ? `<img src="/media/${S.project.id}/${b.file}" alt="">` : '<span>无图</span>'}</div>
    <input class="input" data-bf="name" value="${esc(b.name || '')}" placeholder="背景名，剧本里用 @背景：这个名字">
    <textarea class="textarea" data-bf="desc" rows="2" placeholder="环境 / 光线 / 色调描述（可选，会注入提示词）">${esc(b.desc || '')}</textarea>
    <div class="row">
      <button class="btn sm ghost" data-act="uploadbg">换图</button>
      <button class="btn sm danger" data-act="delbg">删除</button>
    </div>
  </div>`;
}

/* 动作分类：一个角色几十个状态时，按动作归堆，默认只露当前状态下拉 + 一屏缩略图折叠 */
const STATE_GROUPS = [
  ['站姿', ['站', '立', '待机']],
  ['坐卧', ['坐', '躺', '卧', '趴', '靠']],
  ['走跑跳', ['走', '跑', '跳', '奔', '迈', '跃']],
  ['飞行', ['飞', '悬浮', '飘']],
  ['表情', ['哭', '笑', '怒', '惊', '悲', '怕', '害羞', '生气', '开心', '冷']],
  ['战斗受伤', ['战', '打', '斗', '伤', '血', '倒', '损']],
  ['视角', ['正面', '侧面', '背面', '三视', '多视角', '全身', '半身']],
];

function stateGroup(name) {
  const n = String(name || '');
  for (const [g, kws] of STATE_GROUPS) if (kws.some((k) => n.includes(k))) return g;
  return '其他';
}

function castStatesHtml(c) {
  const states = c.states || [];
  if (!states.length) {
    return '<div class="cast-state-add">拖图到「② 角色」节点<br>添加第一个状态</div>';
  }
  // 老数据里「状态 1」其实就是定妆图本身，显示成「定妆」更好认
  const label = (s) => ((s.file === c.still && /^状态\s*\d+$/.test(s.name || '')) ? '定妆' : (s.name || '状态'));
  const pid = S.project.id;
  const cur = states.find((s) => s.id === c.state) || states[0];
  const groups = {};
  states.forEach((s) => {
    const g = s.group || stateGroup(s.name);
    (groups[g] = groups[g] || []).push(s);
  });
  const open = !!c._openStates;
  return `
  <div class="cast-now">
    <div class="cast-now-img" data-act="castzoom" data-file="${esc(cur.file)}" title="点击放大当前状态">
      <img src="/media/${pid}/${esc(cur.file)}" alt="">
    </div>
    <div class="cast-now-side">
      <select class="input cast-state-pick" data-cid="${c.id}" title="按动作分类选当前状态">
        ${Object.entries(groups).map(([g, list]) => `<optgroup label="${esc(g)}（${list.length}）">
          ${list.map((s) => `<option value="${s.id}" ${s.id === (c.state || cur.id) ? 'selected' : ''}>${esc(label(s))}</option>`).join('')}
        </optgroup>`).join('')}
      </select>
      <div class="hint">${states.length} 个状态 · ${Object.keys(groups).length} 类动作</div>
      <button class="btn sm ghost" data-act="castfold" data-cid="${c.id}">${open ? '收起状态' : '查看全部状态'}</button>
    </div>
  </div>
  <div class="cast-fold" ${open ? '' : 'hidden'}>
    ${Object.entries(groups).map(([g, list]) => `
      <div class="state-group">
        <b>${esc(g)} <em>${list.length}</em></b>
        <div class="state-row">
          ${list.map((s) => `
            <button class="cast-state ${s.id === (c.state || cur.id) ? 'on' : ''}" data-act="caststate" data-st="${s.id}" title="${esc(s.name)} · 切为当前状态">
              <img src="/media/${pid}/${esc(s.file)}" alt="" loading="lazy"><span>${esc(s.name)}</span>
            </button>`).join('')}
        </div>
      </div>`).join('')}
  </div>`;
}

function anchorHintHtml(text) {
  const n = (text || '').trim().length;
  if (n >= 30) return `<span class="ok">外貌锚点 ${n} 字 · 够用${n < 80 ? '（想更稳可以补到 80+）' : ''}</span>`;
  return `<span class="bad">外貌锚点 ${n}/30 字 · 不填关键帧和视频都会被拒（脸型/发型/服装/配饰/体型各写一点）</span>`;
}

function castCard(c) {
  const firstId = (S.project.characters || [])[0]?.id;
  const isActive = S.project.active_character ? S.project.active_character === c.id : firstId === c.id;
  return `
  <div class="cast" data-cid="${c.id}">
    <div class="cast-img" data-act="castview" data-cid="${c.id}" title="点击放大">${c.still ? `<img src="/media/${S.project.id}/${c.still}" alt="">` : '<span>把角色图拖到「② 角色」节点</span>'}</div>
    <div class="cast-body">
      <input class="input" data-cf="name" value="${esc(c.name)}" placeholder="角色名">
      <textarea class="textarea" data-cf="anchor" rows="3" placeholder="外貌锚点：圆胖体型、奶白肚皮、黑豆眼、嘴角下垂、戴橙色小鱼围巾">${esc(c.anchor)}</textarea>
      <div class="anchor-hint" data-anchor-hint>${anchorHintHtml(c.anchor)}</div>
      ${castStatesHtml(c)}
      <div class="row">
        <button class="btn sm ${isActive ? 'primary' : 'ghost'}" data-act="setactive" data-cid="${c.id}" title="主角的外貌锚点会自动注入每条提示词，并用于生成关键帧">${isActive ? '主角中' : '设为主角'}</button>
        <button class="btn sm ghost" data-act="uploadstill">上传状态图</button>
        <button class="btn sm danger" data-act="delcast">删角色</button>
      </div>
      ${isActive ? '<div class="hint" style="margin-top:4px">主角锚点已自动注入所有镜头提示词</div>' : ''}
    </div>
  </div>`;
}

/* ───────────────────────────── ③ 分镜 ───────────────────────────── */
function renderBoard() {
  const shots = S.project.shots || [];
  const none = shots.filter((s) => !s.takes.length).length;
  // 配音下拉要有音色可选：第一次进分镜时拉一次音色库，回来再重绘一遍
  if (!S.voice.at) loadVoices().then((v) => { if (v.items.length) renderWork(); });
  return `
  <div class="stage-head">
    <div><h1>拆分分镜</h1>
      <p>一镜一条任务，串行排队跑。想要连续运动就用「末帧接力」把上一镜最后一帧接成本镜首帧。</p></div>
    <div class="row">
      <button class="btn ghost" data-act="addshot">+ 加一镜</button>
      <button class="btn ghost" data-act="batchkey" title="为所有还没首帧的镜头，用角色参考图生成关键帧">全部关键帧</button>
      <button class="btn primary" data-act="batch" ${none ? '' : 'disabled'}>全部入队${none ? `（${none}）` : ''}</button>
    </div>
  </div>
  ${shots.length ? `<div class="board">${shots.map(boardCard).join('')}</div>`
    : '<div class="empty">先去「剧本」写几镜，再回来生成。</div>'}`;
}

function hasCharacter() {
  const cs = (S.project && S.project.characters) || [];
  return cs.some((c) => c.still || (c.states || []).length);
}

function boardCard(s, i) {
  const take = s.takes.find((t) => t.id === s.active_take) || s.takes[s.takes.length - 1];
  const thumb = take
    ? `<img src="${takePoster(S.project.id, take)}" alt="" loading="lazy" onerror="this.dataset.r=1">`
    : (s.first_frame ? `<img src="/media/${S.project.id}/${s.first_frame}" alt="" loading="lazy">` : `<span>${s.takes.length ? '生成中…' : '未生成'}</span>`);
  const badge = take ? `<span class="chip ok">${take.note || '成片'}</span>`
    : (s.relay ? '<span class="chip warn" title="点生成后会等上一镜出片，再自动接它的末帧">接力 · 等上一镜</span>'
      : (s.first_frame ? '<span class="chip">首帧已锚定</span>'
        : (hasCharacter() ? '<span class="chip">角色图作全能参考</span>' : '')));
  return `
  <div class="bcard ${S.selShot === s.id ? 'sel' : ''}" data-sid="${s.id}">
    <div class="bthumb" data-act="focus" style="aspect-ratio:${S.project.width}/${S.project.height}">
      ${thumb}
      <div class="badge">S${String(i + 1).padStart(2, '0')}</div>
      <div class="dur">${fmt(take ? take.dur : s.duration)}</div>
    </div>
    <div class="bbody">
      <div class="t">${esc(s.title)}</div>
      <div class="p">${esc(composePrompt(s) || '（空提示词）')}</div>
      <div class="row" style="gap:6px">${badge}</div>
      <div class="row" style="gap:6px;margin-top:2px">
        <button class="btn sm primary" data-act="gen">${take ? '重跑' : '生成'}</button>
        <button class="btn sm ghost" data-act="keyframe" title="用当前角色参考图生成关键帧作为首帧，角色才会前后一致">关键帧</button>
        <button class="btn sm ghost" data-act="chain" title="接上一镜末帧">接力</button>
        <button class="btn sm ghost" data-act="takes">${s.takes.length} 条</button>
      </div>
    </div>
  </div>`;
}

/* ───────────────────────────── ④ 产线 ───────────────────────────── */
/* 产线任务分组分页：一栏最多显示 3 条，超出的用页码翻。
   任务多的时候整页会拉得很长，翻页比一直滚更接近大家熟悉的列表交互。 */
const JOB_PER_PAGE = 3;
const JOB_ORDER = { running: 0, queued: 1, error: 2, canceled: 3, done: 4 };

function sortJobs(items) {
  // 在跑的排最前，排队的其次，失败的排第三（要人处理），已完成的垫底
  return items.slice().sort((a, b) => {
    const d = (JOB_ORDER[a.status] ?? 9) - (JOB_ORDER[b.status] ?? 9);
    if (d) return d;
    return String(b.started || b.created || '').localeCompare(String(a.started || a.created || ''));
  });
}

function pageNumbers(cur, total) {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const keep = [...new Set([1, cur - 1, cur, cur + 1, total])]
    .filter((n) => n >= 1 && n <= total).sort((a, b) => a - b);
  const out = [];
  keep.forEach((n, i) => {
    if (i && n - keep[i - 1] > 1) out.push('…');
    out.push(n);
  });
  return out;
}

function jobPager(key, total, cur) {
  const pages = Math.ceil(total / JOB_PER_PAGE);
  if (pages <= 1) return '';
  const btn = (n, label, extra = '', on = false) =>
    `<button class="pg-btn${on ? ' on' : ''}" data-act="jobpage" data-g="${esc(key)}" data-n="${n}" ${extra}>${label}</button>`;
  const nums = pageNumbers(cur, pages).map((n) => (n === '…'
    ? '<span class="pg-gap">…</span>' : btn(n, String(n), '', n === cur))).join('');
  return `<div class="pg">
    ${btn(cur - 1, '‹', cur <= 1 ? 'disabled' : '')}
    ${nums}
    ${btn(cur + 1, '›', cur >= pages ? 'disabled' : '')}
    <span class="pg-total">第 ${cur}/${pages} 页 · 共 ${total} 条</span>
  </div>`;
}

function renderLine() {
  const c = (S.state && S.state.comfy) || {};
  const jobs = (S.state && S.state.jobs) || [];
  const nQueued = jobs.filter((j) => j.status === 'queued').length;
  const nRun = jobs.filter((j) => j.status === 'running').length;
  const nDead = jobs.filter((j) => ['done', 'error', 'canceled'].includes(j.status)).length;
  if (!S.jobPage) S.jobPage = {};
  const groups = JOB_CATS.map(([key, label, hint]) => ({ key, label, hint, items: jobs.filter((j) => jobCat(j) === key) }));
  const groupsHtml = groups.some((g) => g.items.length)
    ? groups.map((g) => {
      const all = sortJobs(g.items);
      const pages = Math.max(1, Math.ceil(all.length / JOB_PER_PAGE));
      const cur = Math.min(Math.max(1, S.jobPage[g.key] || 1), pages);   // 任务被清理后页码自动收回
      S.jobPage[g.key] = cur;
      const slice = all.slice((cur - 1) * JOB_PER_PAGE, cur * JOB_PER_PAGE);
      const more = all.length > JOB_PER_PAGE ? `<span class="dim">先看 ${JOB_PER_PAGE} 条，用页码翻</span>` : '';
      return `
      <div class="job-group ${g.items.length ? '' : 'empty-grp'}">
        <div class="job-group-head"><b>${esc(g.label)}</b><span class="tag">${g.items.length}</span><span class="dim">${esc(g.hint)}</span>${more}</div>
        ${g.items.length ? `<div class="jobs">${slice.map(jobRow).join('')}</div>${jobPager(g.key, all.length, cur)}` : '<div class="job-none">暂无任务</div>'}
      </div>`;
    }).join('')
    : '<div class="empty">队列是空的。去「分镜」点生成，任务会出现在这里。</div>';
  return `
  <div class="stage-head">
    <div><h1>产线</h1><p>单卡串行：同一时刻只跑一个视频，避免抢显存。同一镜重复提交会顶掉还没开跑的旧任务，不用手动一条条清。</p></div>
    <div class="row">
      ${nQueued ? `<button class="btn ghost" data-act="clearqueue">清空排队（${nQueued}）</button>` : ''}
      ${nDead ? `<button class="btn ghost" data-act="prunejobs">清理记录（${nDead}）</button>` : ''}
      <button class="btn ghost" data-act="refresh">刷新</button>
    </div>
  </div>

  <div class="card">
    <h3>渲染服务 <span class="tag">${c.alive ? 'online' : 'offline'}</span></h3>
    <div class="gpu">
      <div class="cell" title="可用 ${c.vram_free ?? '—'}G；数据来自 ComfyUI system_stats"><b>${c.vram_used ?? '—'}<span style="font-size:10px;color:var(--dim)"> / ${c.vram_total ?? '—'}G</span></b><span>已用显存</span></div>
      <div class="cell"><b>${c.running ?? 0}</b><span>执行中</span></div>
      <div class="cell"><b>${c.pending ?? 0}</b><span>排队中</span></div>
    </div>
    <div class="row" style="margin-top:12px">
      <span class="chip ${c.alive ? 'ok' : 'err'}">${c.alive ? esc(c.device || 'GPU 就绪') : 'ComfyUI 未运行（生成时会自动拉起）'}</span>
      <span class="chip ${c.ws ? 'ok' : ''}">${c.ws ? '精确进度已连接' : '进度按耗时估算'}</span>
    </div>
  </div>

  <div class="card">
    <h3>任务队列 <span class="tag">${jobs.length} 条</span>
      <span class="hint" style="font-weight:400">在跑 ${nRun} · 排队 ${nQueued}</span></h3>
    ${groupsHtml}
  </div>`;
}

function jobRow(j) {
  const st = { queued: '排队', running: '运行', done: '完成', error: '失败', canceled: '已取消' }[j.status] || j.status;
  const cls = { running: 'running', done: 'done', error: 'error', canceled: 'canceled' }[j.status] || '';
  const chip = { queued: 'warn', running: 'run', done: 'ok', error: 'err' }[j.status] || '';
  const canCancel = j.status === 'running' || j.status === 'queued';
  const posChip = j.status === 'queued' && j.pos
    ? `<span class="chip warn" title="前面还有几个任务">第 ${j.pos} 位</span>` : '';
  const queueMeta = j.status === 'queued'
    ? `<span class="q-eta">前方 ${j.ahead ?? 0} 个任务${j.eta_sec ? ` · 约 ${humanWait(j.eta_sec)} 后开始` : ' · 下一个就跑'}</span>`
    : '';
  const acts = j.status === 'queued'
    ? `<button class="btn sm ghost" data-act="canceljob" data-jid="${j.id}">移出队列</button>`
    : (j.status === 'running'
      ? `<button class="btn sm ghost" data-act="canceljob" data-jid="${j.id}">中断</button>`
      : (j.status === 'error' ? `<button class="btn sm ghost" data-act="retryjob" data-jid="${j.id}">重试</button>` : ''));
  return `
  <div class="job ${cls}" data-jid="${j.id}">
    <div class="job-head">
      <span class="chip ${chip}">${st}</span>
      ${posChip}
      <span class="job-title">${esc(j.title)}</span>
      <span class="dim" style="font-size:11px">${Math.round(j.progress || 0)}%</span>
      ${canCancel || j.status === 'error' ? acts : ''}
    </div>
    <div class="bar"><i style="width:${j.progress || 0}%"></i></div>
    <div class="job-meta">
      ${j.status === 'queued' ? '' : `<span>${esc(j.phase || '')}</span>`}
      ${queueMeta}
      ${j.superseded ? `<span>顶掉了 ${j.superseded} 个重复请求</span>` : ''}
      ${j.started ? `<span>开始 ${esc(j.started.slice(11))}</span>` : ''}
      ${j.elapsed ? `<span>耗时 ${Math.round(j.elapsed)}s</span>` : ''}
      ${j.status === 'running' && j.est ? `<span>预计 ${Math.round(j.est)}s</span>` : ''}
    </div>
    ${j.error ? `<div class="job-err">${esc(j.error)}</div>` : ''}
  </div>`;
}

/* ───────────────────────────── ⑤ 修片 ───────────────────────────── */
function renderFix() {
  const shots = (S.project.shots || []).filter((s) => s.takes.length);
  if (!shots.length) {
    return `<div class="stage-head"><div><h1>局部修片</h1>
      <p>先有片子才谈修改。这里只重画你圈出来的那几秒，窗口外的画面逐帧保留。</p></div></div>
      <div class="empty">还没有可修的成片。去「分镜」先生成一条。</div>`;
  }
  const sid = S.selShot && shots.some((s) => s.id === S.selShot) ? S.selShot : shots[0].id;
  S.selShot = sid;
  const shot = shots.find((s) => s.id === sid);
  const take = shot.takes.find((t) => t.id === S.fix.take) || shot.takes.find((t) => t.id === shot.active_take) || shot.takes[shot.takes.length - 1];
  S.fix.take = take.id;
  const dur = take.dur || 5;
  if (S.fix.t2 > dur || S.fix.t2 <= S.fix.t1) { S.fix.t2 = Math.min(dur, dur); S.fix.t1 = Math.max(0, dur * 0.35); }
  if (S.fix.t1 >= dur) S.fix.t1 = Math.max(0, dur - 1);
  const modes = [
    ['window', '时间窗口重绘', '圈定 t1→t2，只重画这一小段，前后逐帧保留。最常用。'],
    ['tail', '从 t1 接力到结尾', '用 t1 那一帧当首帧重画到尾，适合后段整段跑偏。'],
    ['fresh', '整段换种子重跑', '同样的提示词，换一颗种子再来一条，旧的留着对比。'],
  ];

  return `
  <div class="stage-head">
    <div><h1>局部修片</h1>
      <p>不满意就圈出来重画。窗口外直接取自原片（只有一次统一编码），不是「重新生成后再拼」。</p></div>
  </div>

  <div class="row" style="margin-bottom:14px;overflow-x:auto;padding-bottom:4px">
    ${shots.map((s, i) => `<button class="btn sm ${s.id === sid ? 'primary' : 'ghost'}" data-act="pickshot" data-sid="${s.id}">
      S${String((S.project.shots.findIndex((x) => x.id === s.id)) + 1).padStart(2, '0')} ${esc(s.title)}</button>`).join('')}
  </div>

  <div class="fix-wrap">
    <div>
      <div class="player-box">
        <video id="fixPlayer" src="/media/${S.project.id}/${take.file}" controls playsinline preload="metadata"></video>
        <div class="fx-badge"><b>${take.w}×${take.h}</b> · ${fmt(dur)}</div>
      </div>
      <div class="timeline">
        <div class="tl-top">
          <span class="tl-now" id="tlNow">0.00s</span>
          <span class="tl-range" id="tlRange">${S.fix.t1.toFixed(2)} – ${S.fix.t2.toFixed(2)}s</span>
        </div>
        <div class="tl-bar" id="tlBar">
          <div class="tl-dim" id="tlDimL"></div>
          <div class="tl-dim" id="tlDimR"></div>
          <div class="tl-sel" id="tlSel">
            <span class="tl-h tl-hl" data-h="l" title="拖动改起点"><i></i></span>
            <span class="tl-h tl-hr" data-h="r" title="拖动改终点"><i></i></span>
          </div>
          <div class="tl-head" id="tlHead" style="left:0"></div>
        </div>
        <div class="tl-scale">
          ${Array.from({ length: 5 }, (_, i) => `<span>${(dur * i / 4).toFixed(1)}s</span>`).join('')}
        </div>
        <div class="tl-hint">拖两端的圆点定区间 · 拖中间色块整段平移 · 点空白处跳到那一帧</div>
        <div class="row tl-acts">
          <button class="btn sm ghost" data-act="previewrange">▶ 循环预览这一段</button>
          <button class="btn sm ghost" data-act="setstart">当前帧为起点</button>
          <button class="btn sm ghost" data-act="setend">当前帧为终点</button>
          <button class="btn sm ghost" data-act="framepick">抽取起点帧</button>
        </div>
      </div>

      <div class="card" style="margin-top:14px">
        <h3>怎么改</h3>
        <div class="mode-list">
          ${modes.map(([k, t, d]) => `<button class="mode ${S.fix.mode === k ? 'on' : ''}" data-act="mode" data-mode="${k}">
            <i></i><div><b>${t}</b><span>${d}</span></div></button>`).join('')}
        </div>
        <div class="field" style="margin-top:12px">
          <label class="lbl">这次的修正要求 <span class="hint">会追加在提示词末尾，例：右手别穿模 / 镜头别抖 / 鱼别眨眼</span></label>
          <textarea class="textarea" id="fixNote" rows="2" placeholder="只描述「这一段要和刚才哪里不一样」">${esc(S.fix.note)}</textarea>
        </div>
        <div class="row">
          <label class="mode ${S.fix.keepAudio ? 'on' : ''}" style="flex:0 0 auto;padding:8px 11px" data-act="togglaudio">
            <i></i><div><b>保留原声</b><span>画面换、音轨不重来</span></div>
          </label>
          <button class="btn primary" data-act="dorepair" style="margin-left:auto">开始局部重绘</button>
        </div>
      </div>
    </div>

    <div>
      <div class="card">
        <h3>这条镜头的版本 <span class="tag">${shot.takes.length}</span>
          <span class="hint" style="font-weight:400">点任意版本先预览，再点「采用」定稿</span></h3>
        ${(() => {
          const PAGE = 6;
          const total = shot.takes.length;
          const pages = Math.max(1, Math.ceil(total / PAGE));
          const page = Math.min(Math.max(1, S.takePage || 1), pages);
          S.takePage = page;
          // 最新在前：倒序编号后切片
          const ordered = shot.takes.map((t, i) => ({ t, no: i + 1 })).reverse();
          const slice = ordered.slice((page - 1) * PAGE, page * PAGE);
          const previewId = S.fix.take || shot.active_take;
          const rows = slice.map(({ t, no }) => {
            const isPrev = t.id === previewId;
            const isAdopt = t.id === shot.active_take;
            const posterUrl = takePoster(S.project.id, t);
            const meta2 = [t.quality && t.quality !== 'native' ? t.quality : '', t.lora ? 'LoRA' : ''].filter(Boolean).join(' · ');
            return `
            <div class="take ${isPrev ? 'on' : ''} ${isAdopt ? 'adopted' : ''}" data-act="picktake" data-take="${t.id}">
              <span class="take-no">v${no}</span>
              <span class="take-poster"><img src="${posterUrl}" alt="" loading="lazy"
                onerror="this.style.display='none';this.nextElementSibling.style.display='grid'"><i>无封面</i></span>
              <div class="info">
                <b>${esc(t.note || t.kind)}${no === total ? ' <em class="take-new">最新</em>' : ''}</b>
                <span>v${no} · ${fmt(t.dur)} · ${t.w}×${t.h} · seed ${t.seed}${meta2 ? ' · ' + esc(meta2) : ''}</span>
              </div>
              ${isPrev ? '<span class="take-playing">▶ 预览中</span>' : ''}
              <button class="btn sm ghost take-ico" data-act="libstash" data-take="${t.id}" title="存入公共资产库">⤓</button>
              ${isAdopt ? '<span class="chip ok">已采用</span>' : `<button class="btn sm ghost" data-act="use" data-take="${t.id}">采用</button>`}
            </div>`;
          }).join('');
          const pager = pages > 1 ? `<div class="take-pager">
            <button class="tp" data-act="takepage" data-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>‹</button>
            ${Array.from({ length: pages }, (_, i) => i + 1).map((n) =>
              `<button class="tp ${n === page ? 'on' : ''}" data-act="takepage" data-page="${n}">${n}</button>`).join('')}
            <button class="tp" data-act="takepage" data-page="${page + 1}" ${page >= pages ? 'disabled' : ''}>›</button>
            <span class="hint">共 ${total} 版 · 第 ${page}/${pages} 页</span>
          </div>` : '';
          return `<div class="takes">${rows}</div>` + pager;
        })()}
      </div>
      <div class="card">
        <h3>本镜提示词 <span class="hint">可直接改，自动保存；下次生成用新的</span></h3>
        <textarea class="textarea" data-f="prompt" rows="9" placeholder="留空 = 用剧本的「画面 / 时间线 / 音轨」自动拼接；填写则整条覆盖（剧本三段仍保留）">${esc(shot.prompt || '')}</textarea>
        <div class="hint" style="margin-top:6px">留空时当前拼接结果：<br>
          <span class="dim" style="font-size:11px;white-space:pre-wrap;display:block;max-height:120px;overflow:auto">${esc(composePrompt(shot) || '（空）')}</span></div>
        <div class="hint" style="margin-top:6px">要看含风格 / 角色锚点的完整提示词与引用图片，去「剧本」页点本镜的「详情」。</div>
      </div>
    </div>
  </div>`;
}

/* ───────────────────────────── ⑥ 成片 ───────────────────────────── */
/* 每一镜这一次用哪一条 take：默认跟随「采用」，下拉改的是本次合成，不动分镜的采用状态。
   如果用户在修片页换了「采用」，而这里还没手动挑过，就跟着换过去。 */
function finalPickState() {
  const p = S.project;
  if (!S.finalPick) S.finalPick = {};
  if (!S.finalPickBase) S.finalPickBase = {};
  (p.shots || []).forEach((s) => {
    const ids = (s.takes || []).map((t) => t.id);
    if (!ids.length) { delete S.finalPick[s.id]; delete S.finalPickBase[s.id]; return; }
    const has = (id) => !!id && ids.indexOf(id) >= 0;
    const prev = S.finalPickBase[s.id];
    if (prev && prev !== s.active_take && S.finalPick[s.id] === prev && has(s.active_take)) {
      S.finalPick[s.id] = s.active_take;
    }
    S.finalPickBase[s.id] = s.active_take;
    if (!has(S.finalPick[s.id])) {
      S.finalPick[s.id] = has(s.active_take) ? s.active_take : ids[ids.length - 1];
    }
  });
  return S.finalPick;
}

function renderFinal() {
  const p = S.project;
  const shots = p.shots || [];
  const fins = p.finals || [];
  const curId = (p.final || {}).id;
  const cur = fins.find((f) => f.id === curId) || p.final || fins[0] || null;
  const view = fins.find((f) => f.id === S.finalView) || cur;
  const picks = finalPickState();
  const picked = shots.filter((s) => picks[s.id]);
  const total = picked.reduce((n, s) => {
    const t = (s.takes || []).find((x) => x.id === picks[s.id]);
    return n + ((t && t.dur) || 0);
  }, 0);
  const dirty = picked.some((s) => picks[s.id] !== s.active_take);

  const pickRows = shots.map((s, i) => {
    const takes = s.takes || [];
    const t = takes.find((x) => x.id === picks[s.id]);
    const no = t ? takes.findIndex((x) => x.id === t.id) + 1 : 0;
    const adopted = t && t.id === s.active_take;
    return `<div class="pick-row">
      <span class="pick-no">S${String(i + 1).padStart(2, '0')}</span>
      ${t ? `<img class="pick-poster" src="${takePoster(p.id, t)}" alt="" loading="lazy">`
        : '<i class="pick-poster ph">缺</i>'}
      <div class="pick-main"><b>${esc(s.title)}</b>
        <span>${t ? `v${no} · ${fmt(t.dur)} · ${t.w}×${t.h}${adopted ? ' · 已采用' : ''}` : '还没生成，合成时会跳过'}</span></div>
      ${takes.length > 1
        ? `<select class="pick-sel" data-fp="${s.id}" title="这一版成片用哪条">${takes.map((x, k) =>
            `<option value="${x.id}" ${x.id === picks[s.id] ? 'selected' : ''}>v${k + 1}${x.id === s.active_take ? '（采用）' : ''} · ${fmt(x.dur)}</option>`).join('')}</select>`
        : `<span class="chip" title="这一镜只生成过一条，没有别的版本可选">仅 v1</span>`}
      <button class="btn sm ghost" data-act="finalregen" data-sid="${s.id}"
        title="${takes.length > 1 ? '再生成一条，多一个版本可选' : '这个镜头只有一条素材，再生成一条就能在这里挑版本'}">${takes.length > 1 ? '再跑一版' : '＋ 跑一版'}</button>
    </div>`;
  }).join('');

  const verRows = fins.map((f) => {
    const isCur = f.id === curId;
    const isView = view && f.id === view.id;
    const src = shots.map((s, i) => {
      const tid = (f.picks || {})[s.id];
      const k = (s.takes || []).findIndex((x) => x.id === tid);
      return k >= 0 ? `S${String(i + 1).padStart(2, '0')}:v${k + 1}` : '';
    }).filter(Boolean).slice(0, 8).join(' ');
    return `<div class="ver ${isView ? 'on' : ''}">
      <span class="ver-no">v${f.no || '—'}</span>
      <div class="ver-main"><b>${esc((f.created || '').slice(5, 16))}</b>
        <span>${fmt(f.dur)} · ${(f.shots || []).length} 段${src ? ' · ' + esc(src) : ''}</span></div>
      ${isCur ? '<span class="chip ok">当前</span>' : ''}
      <button class="btn sm ghost" data-act="finalview" data-fid="${f.id}">${isView ? '■ 播放中' : '▶ 预览'}</button>
      ${isCur ? '' : `<button class="btn sm ghost" data-act="finaluse" data-fid="${f.id}">设为当前</button>`}
      <a class="btn sm ghost" style="text-decoration:none" href="/media/${p.id}/${f.file}" download>下载</a>
      ${fins.length > 1 ? `<button class="btn sm danger" data-act="finaldel" data-fid="${f.id}">删除</button>` : ''}
    </div>`;
  }).join('');

  return `
  <div class="stage-head">
    <div><h1>成片</h1><p>每镜用哪一条自己挑；合出来的每一版都留在历史里，随时回看、换回、下载。</p></div>
    <div class="row"><button class="btn primary" data-act="buildfinal" ${picked.length ? '' : 'disabled'}>合成成片</button></div>
  </div>

  <div class="card">
    <h3>这一版用哪几条 <span class="tag">${picked.length}/${shots.length}</span>
      <span class="hint" style="font-weight:400">共 ${fmt(total)}${dirty ? ' · 已改动' : ''}</span></h3>
    ${shots.length ? `<div class="picks">${pickRows}</div>` : '<div class="empty">还没有镜头。</div>'}
    ${shots.some((s) => (s.takes || []).length < 2) ? '<p class="hint" style="margin:8px 0 0">显示「仅 v1」的镜头只生成过一条素材，行尾点「跑一版」再生成一条，这里就会出现版本下拉框。</p>' : ''}
    ${dirty ? '<p class="hint" style="margin:8px 0 0">下拉只决定这一版成片用哪条，不会改分镜的「采用」。想让产线以后都用它，去修片页点「采用」。</p>' : ''}
  </div>

  ${view ? `
  <div class="final-box" style="margin-top:14px">
    <video src="/media/${p.id}/${view.file}" controls playsinline preload="auto"></video>
    <div class="final-meta">
      <span class="chip ${view.id === curId ? 'ok' : ''}">${view.id === curId ? '当前成片' : '历史版本'} v${view.no || '—'} · ${esc((view.created || '').slice(5, 16))}</span>
      <span>时长 ${fmt(view.dur)}</span>
      <span>${(view.shots || []).length} 段</span>
      <span class="dim">${view.reencoded ? '已统一规格重编码' : '无损直拼'}</span>
      <a class="btn sm" style="margin-left:auto;text-decoration:none" href="/media/${p.id}/${view.file}" download>下载 mp4</a>
    </div>
    <p class="hint" style="margin-top:6px">绿线是<b>已经下载到本地</b>的范围：绿线以内随意拖，绿线以外还在下载，不用等整段下完。</p>
  </div>` : '<div class="empty" style="margin-top:14px">还没合成。挑好上面的版本，点右上「合成成片」。</div>'}

  ${fins.length ? `<div class="card" style="margin-top:14px">
    <h3>历史版本 <span class="tag">${fins.length}</span>
      <span class="hint" style="font-weight:400">保留最近 12 版，更旧的自动清理</span></h3>
    <div class="vers">${verRows}</div>
  </div>` : ''}`;
}

/* ───────────────────────────── 检查器 ───────────────────────────── */
function renderInspector() {
  const box = $('#inspector');
  const p = S.project;
  if (!p) { box.innerHTML = ''; return; }
  const shot = (p.shots || []).find((s) => s.id === S.selShot) || (p.shots || [])[0];
  if (!shot) {
    box.innerHTML = `<div class="insp-sec"><h4>画布</h4>
      <div class="kv"><span>镜头</span><b>0</b></div>
      <div class="kv"><span>画幅</span><b>${esc(p.aspect)}</b></div>
      <div class="kv"><span>创建</span><b>${esc((p.created || '').slice(5))}</b></div></div>
      <div class="drop" data-act="addshot">+ 加第一镜</div>`;
    return;
  }
  const take = shot.takes.find((t) => t.id === shot.active_take) || shot.takes[shot.takes.length - 1];
  box.innerHTML = `
  <div class="insp-sec">
    <h4>当前镜头</h4>
    <div class="thumb-wide">
      ${take ? `<img src="${takePoster(p.id, take)}" alt="">`
        : (shot.first_frame ? `<img src="/media/${p.id}/${shot.first_frame}">` : '<span>未生成</span>')}
    </div>
    <div style="margin-top:9px;font-size:13px;font-weight:600">${esc(shot.title)}</div>
    <div class="row" style="margin-top:4px">
      <span class="chip">${fmt(shot.duration)}</span>
      <span class="chip">${px(shot)}</span>
      <span class="chip ${shot.active_take ? 'ok' : ''}">${shot.takes.length} 条 take</span>
    </div>
  </div>

  <div class="insp-sec">
    <h4>首帧锚定</h4>
    ${shot.first_frame
      ? `<div class="thumb-wide" style="aspect-ratio:16/10"><img src="/media/${p.id}/${shot.first_frame}"></div>
         <div class="row" style="margin-top:8px"><button class="btn sm ghost" data-act="clearframe">清除锚定</button>
         <button class="btn sm ghost" data-act="uploadframe">换一张</button></div>`
      : `<div class="drop" data-act="uploadframe">点此上传首帧图 / 或用上一镜末帧</div>`}
  </div>

  <div class="insp-sec">
    <h4>配音 <span class="hint">IndexTTS · 克隆音色 / 情绪 / 贴镜头</span></h4>
    ${voiceFieldHtml(shot.id, shot, true)}
  </div>

  <div class="insp-sec">
    <h4>快捷动作</h4>
    <div class="row">
      <button class="btn sm primary" data-act="gen">生成此镜</button>
      <button class="btn sm ghost" data-act="gennew">换种子重跑</button>
      <button class="btn sm ghost" data-act="chain">末帧接力</button>
    </div>
    <div class="row" style="margin-top:8px">
      <button class="btn sm ghost" data-act="go" data-to="fix">去修片</button>
      <button class="btn sm ghost" data-act="go" data-to="board">去分镜</button>
    </div>
  </div>

  <div class="insp-sec">
    <h4>生成参数</h4>
    <div class="kv"><span>种子</span><b>${shot.seed ?? '随机'}</b></div>
    <div class="kv"><span>帧数</span><b>${snapFrames(shot.duration)} 帧 / 24fps</b></div>
    <div class="kv"><span>风格注入</span><b>${esc((p.style || '未设').slice(0, 16))}</b></div>
    <div class="kv"><span>画面比例</span><b>${esc(p.aspect)}</b></div>
  </div>

  ${shot.note ? `<div class="insp-sec"><h4>最近一次修改</h4><div class="dim" style="font-size:11.5px">${esc(shot.note)}</div></div>` : ''}
  `;
  bindFields(box);   // 检查器是整块重写的，配音控件每次都要重新绑定
}

/* 给一个容器内的 [data-f] 绑定自动保存（可重复调用，不会重复绑定）。
   详情面板是异步 innerHTML 插入的，必须插入后调用本函数，否则输入不保存。 */
function bindFields(root) {
  $$('[data-f]', root).forEach((el) => {
    if (el.dataset.fBound) return;
    el.dataset.fBound = '1';
    el.addEventListener('input', () => {
      const host = el.closest('[data-sid]');
      if (!host) return;
      const patch = {};
      let v = el.value;
      if (el.dataset.f === 'duration') v = Math.max(2, Math.min(15, Number(v) || 5));
      if (el.dataset.f === 'seed') v = v === '' ? null : Number(v) || null;
      patch[el.dataset.f] = v;
      patchShot(host.dataset.sid, patch, ['duration', 'seed'].includes(el.dataset.f));
      if (['scene', 'timeline', 'prompt'].includes(el.dataset.f)) refreshRefBlocks(el);
    });
    if (el.dataset.f === 'scene') el.addEventListener('focus', () => { S.lastField = el; });
    // 失焦立即落盘：避免改完提示词立刻点「生成」时防抖还没保存
    if (el.dataset.f === 'final_prompt') {
      el.addEventListener('change', () => {
        const host = el.closest('[data-sid]');
        if (host) patchShot(host.dataset.sid, { final_prompt: el.value }, true);
      });
    }
  });
  // 配音区：台词 / 音色 / 情绪 / 贴镜头，改动立刻进 shot.voice
  $$('[data-vf]', root).forEach((el) => {
    if (el.dataset.vfBound) return;
    el.dataset.vfBound = '1';
    const ev = el.tagName === 'SELECT' || el.type === 'checkbox' ? 'change' : 'input';
    el.addEventListener(ev, () => {
      const host = el.closest('[data-vsid]');
      if (!host) return;
      const line = Number(el.closest('[data-vline]')?.dataset.vline || 0);
      const k = el.dataset.vf;
      const val = el.type === 'checkbox' ? el.checked : el.value;
      setVoiceLine(host.dataset.vsid, line, k, val);
    });
  });
}

/* ───────────────────────────── 事件绑定 ───────────────────────────── */
function bindStage() {
  // 剧本里的可编辑字段
  bindFields($('#stage'));
  // 引用块：点标签插入光标处，或直接拖进「画面」
  $$('#stage .ref-chip').forEach((ch) => {
    ch.addEventListener('dragstart', (e) => e.dataTransfer.setData('text/plain', ch.dataset.token));
    ch.addEventListener('click', () => insertRefToken(ch.dataset.token));
  });
  $$('#stage textarea[data-f="scene"]').forEach((ta) => {
    ta.addEventListener('dragover', (e) => e.preventDefault());
    ta.addEventListener('drop', (e) => {
      e.preventDefault();
      insertRefToken(e.dataTransfer.getData('text/plain'), ta);
    });
  });
  $$('#stage [data-pf]').forEach((el) => {
    const ev = el.tagName === 'SELECT' ? 'change' : 'input';
    el.addEventListener(ev, () => patchProject({ [el.dataset.pf]: el.value }));
  });
  $$('#stage [data-bf]').forEach((el) => {
    el.addEventListener('input', () => {
      const bid = el.closest('[data-bid]')?.dataset.bid;
      if (!bid) return;
      const list = (S.project.backgrounds || []).map((b) => (b.id === bid ? { ...b, [el.dataset.bf]: el.value } : b));
      S.project.backgrounds = list;
      patchProject({ backgrounds: list });
    });
  });
  // 成片页：逐镜换版本。只影响这一版成片，不动分镜的采用状态。
  $$('#stage select[data-fp]').forEach((el) => {
    el.addEventListener('change', () => {
      if (!S.finalPick) S.finalPick = {};
      S.finalPick[el.dataset.fp] = el.value;
      S.finalView = null;
      renderWork();
    });
  });
  $$('#stage [data-cf]').forEach((el) => {
    el.addEventListener('input', () => {
      const host = el.closest('[data-cid]');
      if (!host) return;
      // 先同步到本地状态：PATCH 只落盘，S.project 不跟着改的话，
      // 紧接着点「关键帧 / 生成」读到的还是旧值（锚点 0 字会被守卫拦住）
      const cast = (S.project.characters || []).find((x) => x.id === host.dataset.cid);
      if (cast) cast[el.dataset.cf] = el.value;
      if (el.dataset.cf === 'anchor') {
        const box = host.querySelector('[data-anchor-hint]');
        if (box) box.innerHTML = anchorHintHtml(el.value);
      }
      // 锚点一敲就是上百字，逐字 PATCH 会打出一串请求，还可能乱序覆盖；攒 400ms 再存
      const key = el.dataset.cf + ':' + host.dataset.cid;
      clearTimeout(cfTimers[key]);
      cfTimers[key] = setTimeout(() => {
        api(`/api/project/${S.project.id}/character/${host.dataset.cid}`, { method: 'PATCH', body: { [el.dataset.cf]: el.value } })
          .then(() => flashSave())
          .catch(() => {});
      }, 400);
    });
  });
  $$('#stage .cast-state-pick').forEach((sel) => sel.addEventListener('change', () => {
    switchCastState(sel.dataset.cid, sel.value);
  }));
  const note = $('#fixNote');
  if (note) note.addEventListener('input', () => { S.fix.note = note.value; });
  if (S.stage === 'fix') bindTimeline();
}

function onAction(e, el) {
  const act = el.dataset.act;
  const host = el.closest('[data-sid]');
  const sid = el.dataset.sid || (host && host.dataset.sid) || S.selShot;
  const cid = el.closest('[data-cid]')?.dataset.cid;
  if (act === 'delproject') return deleteProject();
  if (act === 'addshot') return addShot();
  if (act === 'batch') return batchAll();
  if (act === 'refresh') return refreshState().then(renderWork);
  if (act === 'canceljob') return cancelJob(el.dataset.jid);
  if (act === 'retryjob') return retryJob(el.dataset.jid);
  if (act === 'clearqueue') return clearQueue();
  if (act === 'prunejobs') return pruneJobs();
  if (act === 'jobpage') {
    const g = el.dataset.g;
    const n = Number(el.dataset.n) || 1;
    if (!g) return;
    if (!S.jobPage) S.jobPage = {};
    S.jobPage[g] = Math.max(1, n);
    return renderWork();
  }
  if (act === 'genclose') return closeModal();
  if (act === 'jsonspec') return showSpecModal();
  if (act === 'importscript') return showImportModal();
  if (act === 'shotdetail') return toggleShotDetail(sid);
  // 配音
  if (act === 'voicegen') return genVoice(sid, Number(el.dataset.line) || 0, el);
  if (act === 'voicebank') return voiceBankModal(sid, Number(el.dataset.line) || 0);
  if (act === 'voiceline_add') return addVoiceLine(sid);
  if (act === 'voiceline_del') return delVoiceLine(sid, Number(el.dataset.line) || 0);
  if (act === 'voicepick') {
    setVoiceLine(sid, Number(el.dataset.line) || 0, 'voice', el.dataset.vid);
    S.voice.at = 0;
    closeModal();
    toast('音色已切换');
    return renderWork();
  }
  if (act === 'voiceboot') return startVoiceEngine(el);
  if (act === 'copydetail') return copyText(document.querySelector(`#stage .shot[data-sid="${sid}"] textarea[data-f="final_prompt"]`)?.value || '', '提示词已复制');
  if (act === 'resetfinal') return resetFinalPrompt(sid);
  if (act === 'doimport') return doImport();
  if (act === 'copyspec') return copyText(JSON_SPEC, '规范已复制，发给别的 AI 吧');
  if (act === 'keyframe') return keyframeShot(sid);
  if (act === 'batchkey') return batchKeyframes();
  if (act === 'setactive') return setActiveCharacter(cid);
  if (act === 'addcast') return addCast();
  if (act === 'caststate') return switchCastState(cid, el.dataset.st);
  if (act === 'castfold') {
    const c = (S.project.characters || []).find((x) => x.id === cid);
    if (c) { c._openStates = !c._openStates; renderWork(); }
    return;
  }
  if (act === 'castview') {
    const c = (S.project.characters || []).find((x) => x.id === cid);
    if (!c) return;
    const st = (c.states || []).find((x) => x.id === c.state);
    const file = (st && st.file) || c.still;
    if (!file) return toast('还没有角色图');
    return previewMedia(`/media/${S.project.id}/${file}`, c.name || '角色', 'image');
  }
  if (act === 'castzoom') return previewMedia(`/media/${S.project.id}/${el.dataset.file}`, '角色状态', 'image');
  if (act === 'closepreview') return closeAssetModal();
  if (act === 'delcast') return delCast(cid);
  if (act === 'uploadstill') return pickFile((file) => patchCharacterStill(cid, file));
  if (act === 'addbg') return pickFile(async (file) => {
    try {
      const up = await upload(file);
      const name = (file.name || '背景').replace(/\.[^.]+$/, '');
      const list = [...(S.project.backgrounds || []),
        { id: 'bg' + Date.now().toString(36), name, file: up.file, desc: '' }];
      S.project.backgrounds = list;
      patchProject({ backgrounds: list });
      renderWork();
      toast('已添加背景：' + name + '，剧本里用 @背景：' + name + ' 引用');
    } catch (e) { toast('添加失败：' + e.message, true); }
  });
  if (act === 'uploadbg') {
    const bid = el.closest('[data-bid]')?.dataset.bid;
    return pickFile(async (file) => {
      try {
        const up = await upload(file);
        const list = (S.project.backgrounds || []).map((b) => (b.id === bid ? { ...b, file: up.file } : b));
        S.project.backgrounds = list;
        patchProject({ backgrounds: list });
        renderWork();
        toast('背景图已更新');
      } catch (e) { toast('上传失败：' + e.message, true); }
    });
  }
  if (act === 'delbg') {
    const bid = el.closest('[data-bid]')?.dataset.bid;
    const list = (S.project.backgrounds || []).filter((b) => b.id !== bid);
    S.project.backgrounds = list;
    patchProject({ backgrounds: list });
    renderWork();
    return toast('已删除背景');
  }
  if (act === 'still') return stillJob(cid);
  if (act === 'focus' || act === 'takes') { S.selShot = sid; S.stage = 'fix'; S.drawer = true; S.takePage = 1; return renderWork(); }
  if (act === 'pickshot') { S.selShot = sid; S.fix.take = null; S.fix.t1 = 0; S.fix.t2 = 0; S.takePage = 1; return renderWork(); }
  if (act === 'picktake') { S.fix.take = el.dataset.take; return renderWork(); }
  if (act === 'takepage') { S.takePage = Number(el.dataset.page) || 1; return renderWork(); }
  if (act === 'use') { return useTake(sid, el.dataset.take); }
  if (act === 'mode') { S.fix.mode = el.dataset.mode; return renderWork(); }
  if (act === 'togglaudio') { S.fix.keepAudio = !S.fix.keepAudio; return renderWork(); }
  if (act === 'previewrange') return toggleRangePreview();
  if (act === 'setstart') return setFromPlayer('start');
  if (act === 'setend') return setFromPlayer('end');
  if (act === 'framepick') return framePick(sid, S.fix.t1);
  if (act === 'dorepair') return doRepair(sid);
  if (act === 'gen') return showGenModal(sid);
  if (act === 'gendo') return doGen();
  if (act === 'gennew') return genShot(sid, { seed: Math.floor(Math.random() * 2e9) });
  if (act === 'seedlast') {
    const inp = $('#genSeed');
    if (inp) { inp.value = el.dataset.seed || ''; inp.focus(); inp.select?.(); }
    return;
  }
  if (act === 'chain') return chainFromPrev(sid);
  if (act === 'up') return moveShot(sid, -1);
  if (act === 'down') return moveShot(sid, 1);
  if (act === 'dup') return dupShot(sid);
  if (act === 'del') return delShot(sid);
  if (act === 'buildfinal') return buildFinal();
  if (act === 'finalregen') return regenTake(el.dataset.sid);
  if (act === 'finalview') return finalVersion('view', el.dataset.fid);
  if (act === 'finaluse') return finalVersion('use', el.dataset.fid);
  if (act === 'finaldel') return finalVersion('del', el.dataset.fid);
  if (act === 'uploadframe') return pickFile((file) => uploadFrame(sid, file));
  if (act === 'clearframe') return patchShot(sid, { first_frame: null }, true);
  if (act === 'go') { S.selShot = sid; return switchStage(el.dataset.to); }
  // 画布 / 资产库
  if (act === 'ctxshot') { closeCtx(); S.stage = 'script'; S.drawer = true; return addShot(); }
  if (act === 'ctxopen') { closeCtx(); return openStage('script'); }
  if (act === 'ctxlib') { closeCtx(); return openLibrary(); }
  if (act === 'ctxlayout') { closeCtx(); return autoLayout(); }
  if (act === 'libscope') {
    LIB.scope = el.dataset.scope === 'public' ? 'public' : 'mine';
    LIB.cat = ''; LIB.q = ''; LIB.type = ''; LIB.sel = null;
    const s1 = $('#libSearch'); if (s1) s1.value = '';
    return loadLibrary();
  }
  if (act === 'libsubmit') return libSubmit();
  if (act === 'admopen') return openAdmin();
  if (act === 'admclose') return closeAdmin();
  if (act === 'admtab') { ADM.tab = el.dataset.admtab === 'queue' ? 'queue' : 'users'; return renderAdmin(); }
  if (act === 'admapprove') return adminUser(el.dataset.user, { action: 'approve' }, '已通过，该账号可以登录了');
  if (act === 'admdisable') {
    if (!confirm(`停用「${el.dataset.user}」？对方会立刻退出登录。`)) return;
    return adminUser(el.dataset.user, { action: 'disable' }, '已停用');
  }
  if (act === 'admenable') return adminUser(el.dataset.user, { action: 'enable' }, '已启用');
  if (act === 'admreset') return adminUser(el.dataset.user, { action: 'reset_used' }, '已用次数已清零');
  if (act === 'admquota') {
    const cur = el.dataset.q;
    const v = prompt(`给「${el.dataset.user}」设置生成次数上限（-1 = 不限）`, cur);
    if (v === null) return;
    const n = Number(v);
    if (!Number.isFinite(n)) return toast('要填整数', true);
    return adminUser(el.dataset.user, { action: 'quota', quota: Math.trunc(n) }, '额度已更新');
  }
  if (act === 'admkey') {
    const key = el.dataset.k || '';
    const v = prompt(`「${el.dataset.user}」的 API Key（改这段文字就换成新的，取消保持不动）`, key);
    if (v === null || v.trim() === key) return;
    return adminUser(el.dataset.user, { action: 'setkey', key: v.trim() }, 'API Key 已更新');
  }
  if (act === 'admpw') {
    const v = prompt(`给「${el.dataset.user}」设置新密码（至少 6 位）`, '');
    if (v === null) return;
    return adminUser(el.dataset.user, { action: 'password', password: v.trim() }, '密码已重置');
  }
  if (act === 'admremove') {
    if (!confirm(`删除账号「${el.dataset.user}」？\n账号会被移除，他的私有资产与画布文件仍留在磁盘上，可找管理员手动处理。`)) return;
    return adminUser(el.dataset.user, { action: 'delete' }, '账号已删除');
  }
  if (act === 'revok') return reviewAsset(el.dataset.id, true);
  if (act === 'revno') return reviewAsset(el.dataset.id, false);
  if (act === 'libcat') { LIB.cat = el.dataset.cat || ''; return loadLibrary(); }
  if (act === 'libreset') { LIB.cat = ''; LIB.q = ''; LIB.type = ''; const s = $('#libSearch'); if (s) s.value = ''; const t = $('#libType'); if (t) t.value = ''; return loadLibrary(); }
  if (act === 'librefresh') return loadLibrary();
  if (act === 'libupload') return libUploadPick();
  if (act === 'uploadgo') return libUploadGo();
  if (act === 'itemedit') {
    const rel = el.dataset.rel || (LIB.sel && LIB.sel.rel);
    const it = (LIB.items || []).find((x) => x.rel === rel) || LIB.sel;
    if (it) openItemEdit(it);
    return;
  }
  if (act === 'itsave') return libSaveItem(el.dataset.rel);
  if (act === 'zoomimg') {
    const src = el.dataset.src || el.getAttribute('src') || '';
    if (src) previewMedia(src, el.dataset.name || '图片', 'image');
    return;
  }
  if (act === 'libmkdir') return libMkdir();
  if (act === 'libingest') return libIngest();
  if (act === 'libapply') {
    const t = el.dataset.target;
    if (t === 'state') {
      const nm = prompt('状态图名字（剧本里用 姿态：名字 引用，可留空）', '');
      if (nm === null) return;
      return libApply('state', null, { state_name: nm.trim() });
    }
    return libApply(t);
  }
  if (act === 'libuse-still') return libApply('still', el.dataset.rel);
  if (act === 'libuse-frame') return libApply('frame', el.dataset.rel);
  if (act === 'libuse-bg') return libApply('bg', el.dataset.rel);
  if (act === 'libuse-state') {
    const nm = prompt('状态图名字（剧本里用 姿态：名字 引用，可留空）', '');
    if (nm === null) return;
    return libApply('state', el.dataset.rel, { state_name: nm.trim() });
  }
  if (act === 'libmove') return libMove();
  if (act === 'libdel') return libDelete();
  if (act === 'libstash') return stashTake(sid, el.dataset.take);
  if (act === 'libitem') {
    if (S.lpBlock && Date.now() < S.lpBlock) return;   // 长按刚弹过面板，别又跳预览
    return previewAsset(el.dataset.rel);
  }
}

/* ───────────────────────────── 数据操作 ───────────────────────────── */
const saveTimers = {};
const cfTimers = {};
function flashSave(text = '已保存') {
  const el = $('#saveHint');
  if (el) {
    el.textContent = text;
    el.classList.toggle('saved', text === '已保存');
    clearTimeout(saveTimers.hint);
    saveTimers.hint = setTimeout(() => { el.textContent = ''; el.classList.remove('saved'); }, 1800);
  }
  // 顶部 savehint 太弱（窄屏还会被隐藏），成功时用 toast 明确提示一次
  if (text === '已保存') toast('✓ 已保存');
}

function patchShot(sid, patch, immediate = false) {
  const shot = (S.project.shots || []).find((s) => s.id === sid);
  if (shot) Object.assign(shot, patch);
  flashSave('保存中…');
  clearTimeout(saveTimers[sid]);
  const run = () => api(`/api/project/${S.project.id}/shot/${sid}`, { method: 'PATCH', body: patch })
    .then(() => flashSave('已保存')).catch((e) => toast('保存失败：' + e.message, true));
  immediate ? run() : (saveTimers[sid] = setTimeout(run, 500));
}

function patchProject(patch) {
  Object.assign(S.project, patch);
  flashSave('保存中…');
  clearTimeout(saveTimers.proj);
  saveTimers.proj = setTimeout(() => {
    api(`/api/project/${S.project.id}`, { method: 'PATCH', body: patch })
      .then(() => { flashSave('已保存'); if ('aspect' in patch) renderWork(); })
      .catch((e) => toast('保存失败：' + e.message, true));
  }, 500);
}

async function addShot() {
  const r = await api(`/api/project/${S.project.id}/shot`, { method: 'POST', body: {} });
  S.project = r.project;
  S.selShot = r.shot.id;
  renderWork();
  const el = $(`#stage [data-sid="${r.shot.id}"] textarea`);
  if (el) el.focus();
}

async function dupShot(sid) {
  const r = await api(`/api/project/${S.project.id}/shot/${sid}/duplicate`, { method: 'POST', body: {} });
  S.project = r.project; renderWork(); toast('已复制一镜');
}

async function delShot(sid) {
  if (!confirm('删掉这一镜？（对应的 take 会留在磁盘上）')) return;
  const r = await api(`/api/project/${S.project.id}/shot/${sid}`, { method: 'DELETE' });
  S.project = r.project; renderWork();
}

async function moveShot(sid, delta) {
  const r = await api(`/api/project/${S.project.id}/shot/${sid}/move`, { method: 'POST', body: { delta } });
  S.project = r.project; renderWork();
}

async function genShot(sid, extra = {}) {
  if (!anchorGuard()) return;
  try {
    const r = await api(`/api/project/${S.project.id}/shot/${sid}/gen`, { method: 'POST', body: extra });
    // 接力要等上一镜时，先说清「会等它出片再自动接末帧」——比排队位次更重要
    toast(r.relay_note || queueToast(r.job));
    S.stage = 'line'; S.drawer = true; renderWork();
    refreshState().catch(() => {});
  } catch (e) { toast('入队失败：' + e.message, true); }
}

function queueToast(job) {
  if (!job) return '已入队，去「产线」看进度';
  const ahead = Number(job.ahead || 0);
  if (!ahead) return '已入队：下一个就跑，去「产线」看进度';
  return `已入队：前方还有 ${ahead} 个任务，约 ${humanWait(job.eta_sec)} 后开始`;
}

async function batchAll() {
  const ids = (S.project.shots || []).filter((s) => !s.takes.length).map((s) => s.id);
  if (!ids.length) return toast('所有镜头都有片子了');
  try {
    const prefs = GEN_PREF || {};
    // 时长不传：分镜里每镜写的 duration 才是准的，统一改成 5 秒会把故事节奏打乱。
    // 全能参考也不传：后端按镜判断，有首帧的镜头走 I2VA，没首帧的才走全能参考。
    const extra = { quality: prefs.quality || 'native', lora: prefs.lora || 'none', steps: prefs.steps || 8 };
    if (prefs.lora && prefs.lora !== 'none' && prefs.loraStrength) extra.lora_strength = prefs.loraStrength;
    const r = await api(`/api/project/${S.project.id}/queue`, { method: 'POST', body: { shots: ids, ...extra } });
    const jobs = r.jobs || [];
    const first = jobs[0];
    const ahead = first ? Number(first.ahead || 0) : 0;
    const span = jobs.length > 1 && jobs[jobs.length - 1]
      ? `，最后一镜约 ${humanWait(jobs[jobs.length - 1].eta_sec)} 后开始` : '';
    toast(`${ids.length} 镜已入队${ahead ? `（前方 ${ahead} 个任务）` : ''}${span}`);
    S.stage = 'line'; S.drawer = true; renderWork();
    refreshState().catch(() => {});
  } catch (e) { toast('入队失败：' + e.message, true); }
}

/* ─────────────── 生成选项弹窗：画质 / LoRA / 时长 / 种子 ─────────────── */
const GEN_KEY = 'h3.genPrefs';
const GEN_PREF = Object.assign(
  { quality: 'native', lora: 'none', loraStrength: 1, steps: 8, duration: null, seed: '', omni: true },
  (() => { try { return JSON.parse(localStorage.getItem(GEN_KEY) || '{}'); } catch (e) { return {}; } })());

function saveGenPref(patch) {
  Object.assign(GEN_PREF, patch);
  try { localStorage.setItem(GEN_KEY, JSON.stringify(GEN_PREF)); } catch (e) { /* ignore */ }
}

async function showGenModal(sid) {
  const p = S.project;
  if (!p) return;
  const shot = (p.shots || []).find((s) => s.id === sid) || (p.shots || [])[0];
  if (!shot) return toast('这镜不存在了，刷新一下', true);
  S.genSid = shot.id;
  let opt = S.genOpts;
  if (!opt) {
    try { opt = await api('/api/options'); S.genOpts = opt; }
    catch (e) {
      opt = { qualities: [{ id: 'native', label: '原生（项目尺寸）', desc: '' }],
        loras: [{ id: 'none', label: '不使用 LoRA', desc: '' }] };
    }
  }
  const qSel = GEN_PREF.quality || 'native';
  const lSel = GEN_PREF.lora || 'none';
  const dur = GEN_PREF.duration || shot.duration || 5;
  // 已经有首帧（关键帧 / 接力帧）时默认走 I2VA，从这张图起手；
  // 之前会把上次勾过的「全能参考」一直记住，勾着就静默丢掉首帧，白等 80 秒
  // 接力待兑现（上一镜还没出片）也按「有首帧」处理：勾了全能参考，等上一镜
  // 出来接上末帧也会被绕过去，接力等于白点。
  const relayPending = !!(shot.relay && shot.relay.from);
  const hasFF = !!shot.first_frame || relayPending;
  const omniOn = hasFF ? false : !!GEN_PREF.omni;
  const idx = (p.shots || []).findIndex((s) => s.id === shot.id) + 1;
  const shotNo = 'S' + String(idx).padStart(2, '0');

  openModal(`生成 ${shotNo} · ${shot.title || '未命名镜头'}`, `
    <div class="gen-sec">
      <div class="gen-lbl">画质 <span class="hint">原生按项目尺寸直出（${p.width || 768}×${p.height || 1344}）；二采是生成后再重采样</span></div>
      <div class="gen-opts">
        ${(opt.qualities || []).map((q) => `
          <label class="gen-opt ${q.id === qSel ? 'on' : ''}" data-gq="${esc(q.id)}">
            <input type="radio" name="gq" value="${esc(q.id)}" ${q.id === qSel ? 'checked' : ''}>
            <div><b>${esc(q.label)}${q.tag ? `<em>${esc(q.tag)}</em>` : ''}</b><span>${esc(q.desc || '')}</span></div>
          </label>`).join('')}
      </div>
    </div>

    <div class="gen-sec">
      <div class="gen-lbl">LoRA <span class="hint">不同 LoRA 擅长的事不一样，看不懂就用第一个</span></div>
      <div class="gen-opts">
        ${(opt.loras || []).map((l) => `
          <label class="gen-opt ${l.id === lSel ? 'on' : ''}" data-gl="${esc(l.id)}">
            <input type="radio" name="gl" value="${esc(l.id)}" ${l.id === lSel ? 'checked' : ''}>
            <div><b>${esc(l.label)}${l.tag ? `<em>${esc(l.tag)}</em>` : ''}</b><span>${esc(l.desc || '')}</span></div>
          </label>`).join('')}
      </div>
      <div class="gen-adv" id="genLoraAdv" ${lSel === 'none' ? 'hidden' : ''}>
        <label class="lbl">LoRA 强度 <b id="genStrVal">${GEN_PREF.loraStrength}</b>
          <input type="range" id="genStr" min="0.3" max="1" step="0.05" value="${GEN_PREF.loraStrength}">
        </label>
      </div>
    </div>

    <div class="gen-sec">
      <div class="gen-row">
        <label class="lbl">时长（秒）
          <input class="input" id="genDur" type="number" min="2" max="15" step="1" value="${dur}">
        </label>
        <label class="lbl">采样步数
          <select class="input" id="genSteps">
            ${[4, 6, 8, 12, 16].map((n) => `<option value="${n}" ${n === (GEN_PREF.steps || 8) ? 'selected' : ''}>${n} 步${n === 8 ? '（推荐）' : ''}</option>`).join('')}
          </select>
        </label>
        <label class="lbl">种子
          <input class="input" id="genSeed" placeholder="留空 = 每次新随机" value="${esc(GEN_PREF.seed ?? '')}">
        </label>
      </div>
      <div class="hint" style="margin-top:6px">留空就是新种子，同一镜连点两次会得到两条不同的画面。
        ${shot.seed ? `要保住上次的构图，<a href="javascript:void 0" data-act="seedlast" data-seed="${shot.seed}" style="color:#f2b968">点这里填入上次的种子 ${shot.seed}</a>。` : ''}</div>
      <label class="gen-chk"><input type="checkbox" id="genOmni" ${omniOn ? 'checked' : ''}>
        用全能参考（角色图 / 场景图分别作为参考图送入 H3）</label>
      <div class="hint" id="genHint" style="margin-top:6px">正在读取本镜会用到哪些参考图…</div>
      ${relayPending ? `<div class="hint" style="color:#f2b968">本镜是「末帧接力」：上一镜出片后自动接它的末帧起手。现在排队也不会跑空，任务会等它出来再开机。</div>`
        : (hasFF ? '<div class="hint" style="color:#f2b968">本镜已有首帧：默认从这张关键帧起手（I2VA），勾上面「全能参考」会忽略首帧。</div>' : '')}
    </div>

    <div class="row" style="margin-top:12px;justify-content:flex-end">
      <button class="btn ghost" data-act="genclose">取消</button>
      <button class="btn primary" data-act="gendo">开始生成</button>
    </div>`);

  // 单选卡片：视觉状态跟着走
  $$('.gen-opt input', $('#genModal')).forEach((inp) => inp.addEventListener('change', () => {
    const group = inp.name === 'gq' ? '[data-gq]' : '[data-gl]';
    $$('.gen-opt' + group, $('#genModal')).forEach((el) => el.classList.toggle('on', el.dataset.gq === inp.value || el.dataset.gl === inp.value));
    if (inp.name === 'gl') {
      const adv = $('#genLoraAdv');
      if (adv) adv.hidden = inp.value === 'none';
    }
  }));
  const str = $('#genStr');
  if (str) str.addEventListener('input', () => { $('#genStrVal').textContent = str.value; });

  // 本镜实际会送哪些图（角色 / 背景 / 首帧），让「开始生成」之前心里有数
  let genPreview = null;
  const renderGenHint = () => {
    const el = $('#genHint');
    if (!el) return;
    const r = genPreview;
    if (!r) return;
    const refs = (r.refs && r.refs.omni) || [];
    const ff = (r.refs && r.refs.first_frame_url) || '';
    const on = !!$('#genOmni')?.checked;
    const names = refs.map((x) => esc(x.label || x.role || '')).join('、');
    // 接力先说话：这时候既没有首帧、也不该走全能参考，说「用角色图起手」会误导
    if (r.relay) {
      const pv = esc(r.relay.prev || '上一镜');
      el.innerHTML = `末帧接力：等 S${String(r.relay.prev_index || 1).padStart(2, '0')}「${pv}」出片后，
        自动抽它的最后一帧当本镜首帧起手${r.relay.ready ? '（它已经出片，马上就能接）'
          : (r.relay.queued ? '（它正在排队/生成）' : '（它还没排任务，点开始时会把上一镜也排上）')}`;
      return;
    }
    if (on) {
      el.innerHTML = refs.length
        ? `全能参考：送 <b>${refs.length}</b> 张图（${names}），首帧不参与`
        : '全能参考：本镜没有可送的参考图';
      return;
    }
    if (ff) {
      el.innerHTML = `从首帧起手（I2VA）：
        <button class="genthumb" data-act="zoomimg" data-src="${esc(ff)}" data-name="本镜首帧" title="点开看大图">
          <img src="${esc(ff)}" alt="">
          <span>点开看大图</span>
        </button>`;
    } else if (refs.length) {
      el.innerHTML = refs.length === 1
        ? `本镜没有首帧，会用「${names}」当起手画面`
        : `本镜没有首帧，会先把角色放进场景合成一张（${names}）`;
    } else {
      el.textContent = '本镜没有参考图，纯文字生成，角色一致性会差一些。';
    }
  };
  $('#genOmni')?.addEventListener('change', renderGenHint);
  api(`/api/project/${p.id}/shot/${shot.id}/prompt-preview`).then((r) => {
    genPreview = r;
    renderGenHint();
  }).catch(() => {
    const el = $('#genHint');
    if (el) el.textContent = '参考图信息读取失败，不影响生成。';
  });
}

async function doGen() {
  const sid = S.genSid;
  if (!sid) return;
  const q = document.querySelector('input[name="gq"]:checked');
  const l = document.querySelector('input[name="gl"]:checked');
  const dur = Math.max(2, Math.min(15, Number($('#genDur')?.value) || 5));
  const steps = Number($('#genSteps')?.value) || 8;
  const seedRaw = ($('#genSeed')?.value || '').trim();
  const omni = !!$('#genOmni')?.checked;
  const strength = Number($('#genStr')?.value) || 1;
  const quality = q ? q.value : 'native';
  const lora = l ? l.value : 'none';
  // 种子【不持久化】：存下来下次就自动填回去，用户点「重跑」会拿到一段
  // 一模一样的视频（seed 相同 = 逐像素相同），看着就像没生效。
  saveGenPref({ quality, lora, steps, duration: dur, seed: '', omni, loraStrength: strength });
  closeModal();
  const extra = { quality, lora, steps, duration: dur, use_omni_ref: omni };
  if (lora !== 'none') extra.lora_strength = strength;
  if (seedRaw !== '') extra.seed = Number(seedRaw) || undefined;
  await genShot(sid, extra);
}

function showSpecModal() {
  openModal('提示词规范化文档（可复制发给别的 AI）', `
    <p class="hint">把下面整段复制给任意 AI，让它只输出符合该格式的 JSON；再回这里点「导入 JSON」粘贴即可。主角的外貌锚点会自动注入，不必在每条里重复。</p>
    <textarea id="specText" class="textarea" rows="18" spellcheck="false" readonly>${esc(JSON_SPEC)}</textarea>
    <div class="row" style="margin-top:8px;justify-content:flex-end">
      <button class="btn ghost" data-act="genclose">关闭</button>
      <button class="btn primary" data-act="copyspec">复制全部</button>
    </div>`);
}

/* 宽松解析：从 AI 对话框/微信里复制出来的 JSON 常带 ``` 围栏、前后说明文字、
   全角引号冒号逗号、尾随逗号、BOM。逐级降级修正，原文合法时行为完全不变。 */
function parseLooseJson(text) {
  const notes = [];
  let s = String(text == null ? '' : text).replace(/^\uFEFF/, '').trim();
  if (!s) throw new Error('内容是空的');
  // 1) markdown 代码围栏
  const fence = s.match(/```[a-zA-Z0-9]*\s*([\s\S]*?)```/);
  if (fence && fence[1]) { s = fence[1].trim(); notes.push('已去掉 ``` 代码围栏'); }
  // 2) 丢掉前后说明文字（从第一个 { 或 [ 到最后 } 或 ]）
  const start = s.search(/[{[]/);
  if (start > 0) { s = s.slice(start); notes.push('已去掉开头的说明文字'); }
  const end = Math.max(s.lastIndexOf('}'), s.lastIndexOf(']'));
  if (end >= 0 && end < s.length - 1) { s = s.slice(0, end + 1); notes.push('已去掉结尾的多余文字'); }
  const noTrail = s.replace(/,(\s*[}\]])/g, '$1');
  const half = noTrail
    .replace(/[\u201c\u201d]/g, '"')
    .replace(/\uff1a/g, ':')
    .replace(/\uff0c/g, ',');
  for (const [i, cand] of [s, noTrail, half].entries()) {
    try {
      const value = JSON.parse(cand);
      if (i === 1) notes.push('已去掉多余的尾随逗号');
      if (i === 2) notes.push('已把全角引号/冒号/逗号换成半角');
      return { value, notes };
    } catch (e) { /* 继续降级 */ }
  }
  let msg = '';
  try { JSON.parse(half); } catch (e) { msg = e.message; }
  throw new Error(msg || 'JSON 结构不完整（括号/引号没配对）');
}

function showImportModal() {
  openModal('导入 JSON 分镜', `
    <p class="hint">粘贴别的 AI 按「提示词规范」生成的 JSON（顶层 { "shots": [...] }，也兼容直接给数组）。工具会自动校验：时长夹紧到 2–15s、缺字段补默认、中文键（画面/时间线/音轨/标题）也兼容。</p>
    <textarea id="impJson" class="textarea" rows="12" spellcheck="false" placeholder="${esc(JSON_EXAMPLE).replace(/"/g, '&quot;')}"></textarea>
    <div class="row" style="margin-top:8px;align-items:center">
      <label class="lbl">导入方式
        <select id="impMode" class="input" style="width:auto">
          <option value="append">追加到现有分镜</option>
          <option value="replace">替换全部分镜</option>
        </select>
      </label>
      <span style="flex:1"></span>
      <button class="btn ghost" data-act="genclose">取消</button>
      <button class="btn primary" data-act="doimport">导入</button>
    </div>`);
}

async function doImport() {
  const ta = $('#impJson');
  const mode = $('#impMode') ? $('#impMode').value : 'append';
  let parsed;
  try { parsed = parseLooseJson(ta.value); } catch (e) { return toast('JSON 格式错：' + e.message, true); }
  const data = parsed.value;
  const shots = Array.isArray(data) ? data : (data.shots || data.data || data.script || []);
  if (!Array.isArray(shots) || !shots.length) {
    return toast('没找到分镜：顶层需要 { "shots": [ ... ] } 这样的数组', true);
  }
  try {
    const r = await api(`/api/project/${S.project.id}/import-script`, { method: 'POST', body: { shots, mode } });
    S.project = r.project;
    renderWork();
    const tips = parsed.notes.slice();
    if (r.errors && r.errors.length) tips.push(r.errors.length + ' 条记录格式不对，已跳过：' + r.errors.slice(0, 3).join('；'));
    if (r.warnings && r.warnings.length) {
      openModal('已导入 ' + r.created + ' 镜 · 有 ' + r.warnings.length + ' 处要处理', `
        <p class="hint">分镜已经进画布了，但下面这些名字在本项目里找不到，生成时不会挂对应的参考图：</p>
        <ul style="margin:6px 0 10px 18px;line-height:1.75">
          ${r.warnings.map((w) => `<li>${esc(w)}</li>`).join('')}
        </ul>
        <p class="hint">处理办法：回「角色」「背景」页用<b>完全一样</b>的名字各建一个，上传参考图后，这些镜头就会自动挂上。</p>
        <div class="row" style="margin-top:8px;justify-content:flex-end">
          <button class="btn ghost" data-act="genclose">知道了</button>
        </div>`);
      return;
    }
    closeModal();
    toast(`已导入 ${r.created} 镜` + (tips.length ? '（' + tips.join('；') + '）' : ''));
  } catch (e) { toast('导入失败：' + e.message, true); }
}

/* 外貌锚点守卫：没锚点就出片，模型只能自由发挥，人物必然变脸。
   以前要等任务跑失败才看到报错，这里提前拦住并把人送到填写处。 */
function activeCast() {
  const cs = (S.project && S.project.characters) || [];
  if (!cs.length) return null;
  return cs.find((c) => c.id === S.project.active_character) || cs.find((c) => c.still) || cs[0];
}

function anchorGuard() {
  const ch = activeCast();
  if (!ch) {
    toast('先到「② 角色」放一张定妆图，再生成', true);
    S.stage = 'cast'; S.drawer = true; renderWork();
    return false;
  }
  const n = (ch.anchor || '').trim().length;
  if (n < 30) {
    toast(`「${ch.name}」的外貌锚点只有 ${n} 字（至少 30，建议 80）：补上才能锁住长相，已打开角色页`, true);
    S.stage = 'cast'; S.drawer = true; renderWork();
    setTimeout(() => {
      const t = document.querySelector('#stage textarea[data-cf="anchor"]');
      if (t) { t.scrollIntoView({ block: 'center', behavior: 'smooth' }); t.focus(); }
    }, 350);
    return false;
  }
  return true;
}

async function keyframeShot(sid, extra = {}) {
  if (!anchorGuard()) return;
  // 剧本里写「深海女仆」这种画面文字，模型只会画成乱码，提前说一声
  const shot = (S.project.shots || []).find((s) => s.id === sid);
  const lit = shot ? ((shot.scene || '').match(/[「“"][^」”"]*[\u4e00-\u9fa5][^」”"]*[」”"]/) || [])[0] : '';
  if (lit && !S.txtWarned) {
    S.txtWarned = true;
    toast(`剧本里的 ${lit.slice(0, 10)} 是画面文字，模型会画成乱码：建议删掉，成片后再贴标题`);
  }
  try {
    await api(`/api/project/${S.project.id}/shot/${sid}/keyframe`, { method: 'POST', body: extra });
    toast('关键帧任务已入队，去「产线」看进度');
    S.stage = 'line'; S.drawer = true; renderWork();
  } catch (e) { toast('入队失败：' + e.message, true); }
}

async function batchKeyframes() {
  if (!anchorGuard()) return;
  const ids = (S.project.shots || []).filter((s) => !s.first_frame).map((s) => s.id);
  if (!ids.length) return toast('所有镜头都已有首帧/关键帧');
  try {
    for (const sid of ids) {
      await api(`/api/project/${S.project.id}/shot/${sid}/keyframe`, { method: 'POST', body: {} });
    }
    toast(`${ids.length} 镜关键帧已入队`);
    S.stage = 'line'; S.drawer = true; renderWork();
  } catch (e) { toast('入队失败：' + e.message, true); }
}

function setActiveCharacter(cid) {
  patchProject({ active_character: cid });
  renderWork();
  toast('已设为主角，锚点将注入全部镜头');
}

async function useTake(sid, takeId) {
  const r = await api(`/api/project/${S.project.id}/shot/${sid}/use`, { method: 'POST', body: { take: takeId } });
  S.project = r.project; renderWork(); toast('已采用这一版');
}

async function chainFromPrev(sid) {
  try {
    const r = await api(`/api/project/${S.project.id}/shot/${sid}/chain`, { method: 'POST', body: {} });
    S.project = r.project; renderWork();
    if (r.waiting) {
      // 上一镜还没出片：不再报错，把接力意图记在镜头上，生成时自动兑现
      toast(r.hint || '上一镜还没出片：已记下，点生成时会等它出片后自动接末帧');
    } else {
      toast('已把上一镜末帧设为本镜首帧');
    }
  } catch (e) { toast(e.message, true); }
}

async function framePick(sid, t) {
  try {
    const r = await api(`/api/project/${S.project.id}/shot/${sid}/frame`, {
      method: 'POST', body: { take: S.fix.take, t, set_first: true },
    });
    toast('已抽取 ' + t.toFixed(2) + 's 帧并设为首帧');
    S.project = (await api(`/api/project/${S.project.id}`)).project;
    renderWork();
  } catch (e) { toast('抽帧失败：' + e.message, true); }
}

async function doRepair(sid) {
  const shot = S.project.shots.find((s) => s.id === sid);
  if (!shot) return;
  const mode = S.fix.mode;
  if (mode !== 'fresh' && S.fix.t2 - S.fix.t1 < 0.3) return toast('重绘区间太短了，拖一段再试', true);
  const body = { mode, take: S.fix.take, t1: S.fix.t1, t2: S.fix.t2, fix_note: S.fix.note, keep_audio: S.fix.keepAudio };
  if (mode === 'fresh') delete body.keep_audio;
  try {
    await api(`/api/project/${S.project.id}/shot/${sid}/repair`, { method: 'POST', body });
    toast('已提交重绘，窗口外的画面会原样保留');
    S.stage = 'line'; S.drawer = true; renderWork();
  } catch (e) { toast('提交失败：' + e.message, true); }
}

async function addCast() {
  const r = await api(`/api/project/${S.project.id}/character`, { method: 'POST', body: { name: '新角色' } });
  S.project = r.project; renderWork();
}

async function delCast(cid) {
  if (!cid || !confirm('删掉这个角色？')) return;
  const r = await api(`/api/project/${S.project.id}/character/${cid}`, { method: 'DELETE' });
  S.project = r.project; renderWork();
}

async function switchCastState(cid, stateId) {
  if (!cid || !stateId) return;
  try {
    const r = await api(`/api/project/${S.project.id}/character/${cid}`, { method: 'PATCH', body: { state: stateId } });
    S.project = r.project; renderWork();
  } catch (e) { toast('切换状态失败：' + e.message, true); }
}

async function stillJob(cid) {
  const ch = (S.project.characters || []).find((c) => c.id === cid);
  if (!ch) return;
  if (!(ch.anchor || '').trim()) return toast('先写点外貌锚点，不然定妆图会放飞', true);
  try {
    await api(`/api/project/${S.project.id}/character/${cid}/still`, { method: 'POST', body: {} });
    toast('定妆图已入队');
    S.stage = 'line'; S.drawer = true; renderWork();
  } catch (e) { toast('失败：' + e.message, true); }
}

async function patchCharacterStill(cid, file) {
  const up = await upload(file);
  const r = await api(`/api/project/${S.project.id}/character/${cid}`, { method: 'PATCH', body: { still: up.file } });
  S.project = r.project; renderWork(); toast('参考图已挂上');
}

async function buildFinal() {
  const picks = {};
  (S.project.shots || []).forEach((s) => { if (S.finalPick && S.finalPick[s.id]) picks[s.id] = S.finalPick[s.id]; });
  try {
    const r = await api(`/api/project/${S.project.id}/final`, { method: 'POST', body: { picks } });
    S.finalView = null;
    toast(r.superseded ? `开始合成（顺手顶掉了 ${r.superseded} 个重复排队的旧任务）` : '开始合成');
    S.stage = 'line'; S.drawer = true; renderWork();
  } catch (e) { toast(e.message, true); }
}

/* 在成片页直接给某一镜再排一条：不用切回修片页，多出来的版本立刻进下拉框。
   新的一条由后端自动「采用」，下拉里仍可切回旧版。 */
async function regenTake(sid) {
  const s = (S.project.shots || []).find((x) => x.id === sid);
  if (!s) return;
  // 这里不调 anchorGuard()：成片页没有「当前角色」上下文，它会把用户误送到角色页；
  // 锚点不够由服务端 require_strong_anchor 拦，报错文案里写清了去哪补。
  try {
    const r = await api(`/api/project/${S.project.id}/shot/${sid}/gen`, { method: 'POST', body: {} });
    toast(`S${String((S.project.shots || []).indexOf(s) + 1).padStart(2, '0')} ${queueToast(r.job)}`);
    refreshState().catch(() => {});
  } catch (e) { toast('入队失败：' + e.message, true); }
}

async function finalVersion(act, fid) {
  const base = `/api/project/${S.project.id}/final/${fid}`;
  if (act === 'view') { S.finalView = fid; return renderWork(); }
  if (act === 'use') {
    try {
      const r = await api(`${base}/activate`, { method: 'POST', body: {} });
      S.project = r.project; S.finalView = null; renderWork(); toast('已切回这一版');
    } catch (e) { toast(e.message, true); }
    return;
  }
  if (act === 'del') {
    const f = (S.project.finals || []).find((x) => x.id === fid);
    if (!f || !confirm(`删掉 v${f.no || ''} 这条成片？文件会一起删，删了找不回来。`)) return;
    try {
      const r = await api(base, { method: 'DELETE', body: {} });
      S.project = r.project; if (S.finalView === fid) S.finalView = null;
      renderWork(); toast('已删除这一版');
    } catch (e) { toast(e.message, true); }
  }
}

async function cancelJob(jid) {
  try {
    const r = await api(`/api/job/${jid}/cancel`, { method: 'POST', body: {} });
    toast(r.canceled === 'queued' ? '已移出队列' : '已请求中断');
    refreshState().then(() => { if (S.drawer && S.stage === 'line') { paintStage(); bindStage(); } }).catch(() => {});
  } catch (e) { toast(e.message, true); }
}

async function retryJob(jid) {
  try {
    const r = await api(`/api/job/${jid}/retry`, { method: 'POST', body: {} });
    toast(r.superseded ? `已重排（顶掉 ${r.superseded} 个旧任务）` : '已重排');
    refreshState().then(() => { if (S.drawer && S.stage === 'line') { paintStage(); bindStage(); } }).catch(() => {});
  } catch (e) { toast(e.message, true); }
}

async function clearQueue() {
  if (!confirm('把还没开始跑的任务全部移出队列？正在跑的那一条会照常跑完。')) return;
  try {
    const r = await api('/api/queue/clear', { method: 'POST', body: {} });
    toast(r.canceled ? `已移出 ${r.canceled} 个排队任务` : '队列里本来就没有排队的任务');
    await refreshState();
    if (S.drawer && S.stage === 'line') { paintStage(); bindStage(); }
  } catch (e) { toast(e.message, true); }
}

async function pruneJobs() {
  try {
    const r = await api('/api/queue/prune', { method: 'POST', body: {} });
    toast(`已清理 ${r.pruned || 0} 条历史记录`);
    await refreshState();
    if (S.drawer && S.stage === 'line') { paintStage(); bindStage(); }
  } catch (e) { toast(e.message, true); }
}

/* ───────────────────────────── 上传 ───────────────────────────── */
function pickFile(cb) {
  const inp = document.createElement('input');
  inp.type = 'file';
  inp.accept = 'image/*';
  inp.onchange = () => { if (inp.files[0]) cb(inp.files[0]); };
  inp.click();
}

async function upload(file) {
  const r = await fetch(`/api/upload/${S.project.id}?name=${encodeURIComponent(file.name)}`, {
    method: 'POST', body: file,
  });
  const data = await r.json();
  if (!data.ok) throw new Error(data.error || '上传失败');
  return data;
}

async function uploadFrame(sid, file) {
  try {
    const up = await upload(file);
    await patchShot(sid, { first_frame: up.file }, true);
    S.project = (await api(`/api/project/${S.project.id}`)).project;
    renderWork(); toast('首帧已锚定');
  } catch (e) { toast(e.message, true); }
}

/* ───────────────────────────── 时间轴交互 ───────────────────────────── */
function currentDur() {
  const shot = (S.project.shots || []).find((s) => s.id === S.selShot);
  const take = shot && (shot.takes.find((t) => t.id === S.fix.take) || shot.takes.find((t) => t.id === shot.active_take));
  return (take && take.dur) || 5;
}

function bindTimeline() {
  const bar = $('#tlBar');
  if (!bar) return;
  const dur = Math.max(0.2, currentDur());
  const player = $('#fixPlayer');
  const MIN = 0.2;          // 区间最小宽度，手指也能拿得稳
  S.previewLoop = false;

  // 初次进来给一个合理默认区间（上次拖过就沿用）
  let a0 = Math.min(S.fix.t1, S.fix.t2), b0 = Math.max(S.fix.t1, S.fix.t2);
  if (!(b0 > a0 + 0.05) || b0 > dur) {
    a0 = 0; b0 = Math.min(dur, Math.max(1, dur * 0.45));
  }
  S.fix.t1 = a0; S.fix.t2 = b0;

  const pct = (t) => Math.max(0, Math.min(100, (t / dur) * 100));
  const paint = () => {
    const a = Math.min(S.fix.t1, S.fix.t2), b = Math.max(S.fix.t1, S.fix.t2);
    const sel = $('#tlSel');
    if (sel) {
      sel.style.left = pct(a) + '%';
      sel.style.width = Math.max(1.2, pct(b) - pct(a)) + '%';
    }
    const dl = $('#tlDimL'), dr = $('#tlDimR');
    if (dl) dl.style.width = pct(a) + '%';
    if (dr) dr.style.width = (100 - pct(b)) + '%';
    const range = $('#tlRange');
    if (range) range.textContent = `${a.toFixed(2)} – ${b.toFixed(2)}s（${(b - a).toFixed(2)}s）`;
    const head = $('#tlHead');
    if (head) head.style.left = pct(player ? player.currentTime : 0) + '%';
    const now = $('#tlNow');
    if (now) now.textContent = (player ? player.currentTime : 0).toFixed(2) + 's';
  };

  const timeAt = (ev) => {
    const r = bar.getBoundingClientRect();
    return Math.max(0, Math.min(1, (ev.clientX - r.left) / Math.max(1, r.width))) * dur;
  };
  const seek = (t) => {
    if (!player) return;
    try { player.currentTime = Math.max(0, Math.min(dur, t)); } catch (e) { /* ignore */ }
  };
  const stopPreview = () => {
    S.previewLoop = false;
    const btn = $('[data-act="previewrange"]');
    if (btn) { btn.classList.remove('primary'); btn.textContent = '▶ 循环预览这一段'; }
    if (player) player.pause();
  };

  paint();

  let drag = null;
  bar.addEventListener('pointerdown', (ev) => {
    ev.preventDefault();
    stopPreview();
    bar.setPointerCapture(ev.pointerId);
    const handle = ev.target.closest('.tl-h');
    const t = timeAt(ev);
    const a = Math.min(S.fix.t1, S.fix.t2), b = Math.max(S.fix.t1, S.fix.t2);
    if (handle) {
      drag = { kind: handle.dataset.h === 'l' ? 'l' : 'r' };
    } else if (ev.target.closest('.tl-sel')) {
      drag = { kind: 'move', start: t, a, b };
    } else {
      drag = null;
      seek(t);
      paint();
      return;
    }
    paint();
  });
  bar.addEventListener('pointermove', (ev) => {
    if (!drag) return;
    const t = timeAt(ev);
    if (drag.kind === 'l') {
      S.fix.t1 = Math.max(0, Math.min(t, Math.max(S.fix.t1, S.fix.t2) - MIN));
      if (S.fix.t2 < S.fix.t1 + MIN) S.fix.t2 = Math.min(dur, S.fix.t1 + MIN);
      seek(S.fix.t1);
    } else if (drag.kind === 'r') {
      S.fix.t2 = Math.min(dur, Math.max(t, Math.min(S.fix.t1, S.fix.t2) + MIN));
      if (S.fix.t1 > S.fix.t2 - MIN) S.fix.t1 = Math.max(0, S.fix.t2 - MIN);
      seek(S.fix.t2);
    } else {
      const w = drag.b - drag.a;
      let a = Math.max(0, Math.min(dur - w, drag.a + (t - drag.start)));
      S.fix.t1 = a; S.fix.t2 = a + w;
    }
    paint();
  });
  bar.addEventListener('pointerup', () => { drag = null; paint(); });
  bar.addEventListener('pointercancel', () => { drag = null; });

  if (player) {
    player.addEventListener('timeupdate', () => {
      const head = $('#tlHead');
      if (head) head.style.left = pct(player.currentTime) + '%';
      const now = $('#tlNow');
      if (now) now.textContent = player.currentTime.toFixed(2) + 's';
      const a = Math.min(S.fix.t1, S.fix.t2), b = Math.max(S.fix.t1, S.fix.t2);
      // 循环预览：播到区间末尾回到起点，方便反复确认这一刀切得对不对
      if (S.previewLoop && (player.currentTime >= b - 0.03 || player.currentTime < a - 0.15)) {
        try { player.currentTime = a; } catch (e) { /* ignore */ }
      }
    });
    player.addEventListener('pause', () => {
      if (S.previewLoop) {
        S.previewLoop = false;
        const btn = $('[data-act="previewrange"]');
        if (btn) { btn.classList.remove('primary'); btn.textContent = '▶ 循环预览这一段'; }
      }
    });
  }
}

function toggleRangePreview() {
  const player = $('#fixPlayer');
  if (!player) return;
  const btn = $('[data-act="previewrange"]');
  if (S.previewLoop) {
    S.previewLoop = false;
    player.pause();
    if (btn) { btn.classList.remove('primary'); btn.textContent = '▶ 循环预览这一段'; }
    return;
  }
  S.previewLoop = true;
  if (btn) { btn.classList.add('primary'); btn.textContent = '⏸ 停止预览'; }
  try { player.currentTime = Math.min(S.fix.t1, S.fix.t2); } catch (e) { /* ignore */ }
  player.play().catch(() => toast('浏览器拦了自动播放，手动点一下播放键', true));
}

function setFromPlayer(which) {
  const player = $('#fixPlayer');
  if (!player) return;
  const dur = currentDur();
  const t = player.currentTime;
  if (which === 'start') S.fix.t1 = Math.max(0, Math.min(t, Math.max(S.fix.t1, S.fix.t2) - 0.2));
  else S.fix.t2 = Math.min(dur, Math.max(t, Math.min(S.fix.t1, S.fix.t2) + 0.2));
  bindTimeline();
  toast(`已设${which === 'start' ? '起点' : '终点'} ${t.toFixed(2)}s`);
}

/* ───────────────────────────── 公共资产库 ───────────────────────────── */
const LIB = { open: false, scope: 'mine', cats: [], items: [], cat: '', q: '', type: '',
              sel: null, root: '', canEdit: true, loading: false, pending: [] };

const sizeLabel = (n) => {
  const v = Number(n) || 0;
  if (v >= 1 << 30) return (v / (1 << 30)).toFixed(1) + 'G';
  if (v >= 1 << 20) return (v / (1 << 20)).toFixed(1) + 'M';
  if (v >= 1024) return Math.round(v / 1024) + 'K';
  return v + 'B';
};
const clock = (sec) => {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
};
const TYPE_LABEL = { video: '视频', image: '图片', audio: '音频', other: '文件' };

function openLibrary(cat, scope) {
  LIB.open = true;
  if (scope) LIB.scope = scope;
  if (cat !== undefined) LIB.cat = cat;
  const box = $('#libDrawer');
  if (box) box.hidden = false;
  loadLibrary().catch((e) => toast('资产库加载失败：' + e.message, true));
}

function closeLibrary() {
  LIB.open = false;
  const box = $('#libDrawer');
  if (box) { stopMedia(box); box.hidden = true; }
}

let libTimer;
async function loadLibrary() {
  const qs = new URLSearchParams();
  qs.set('scope', LIB.scope);
  qs.set('cat', LIB.cat || '');
  if (LIB.q.trim()) qs.set('q', LIB.q.trim());
  if (LIB.type) qs.set('type', LIB.type);
  LIB.loading = true;
  renderLibrary();          // 先画骨架/进度条，别让用户对着空白以为库坏了
  let r;
  try {
    r = await api('/api/library?' + qs.toString());
  } catch (e) {
    LIB.loading = false;
    const grid = $('#libGrid');
    if (grid) grid.innerHTML = `<div class="lib-empty">资产库接口出错：${esc(e.message)}
      <br><br><button class="btn sm ghost" data-act="librefresh">重试</button></div>`;
    const prog = $('#libProg');
    if (prog) prog.hidden = true;
    return;
  }
  LIB.loading = false;
  LIB.cats = r.cats || [];
  LIB.items = r.items || [];
  LIB.root = r.root || '';
  LIB.canEdit = r.can_edit !== false;
  // 分类被改名/删除后自动回到「全部」，否则会一直看空库
  if (LIB.cat && !LIB.cats.includes(LIB.cat)) { LIB.cat = ''; return loadLibrary(); }
  const root = $('#libRoot');
  if (root) root.textContent = r.root || '';
  renderLibrary();
}

function renderLibrary() {
  const pub = LIB.scope === 'public';
  const title = $('#libTitle');
  if (title) title.textContent = pub ? '公共资产库' : '我的资产库';
  $$('#libScope button').forEach((b) => b.classList.toggle('on', b.dataset.scope === LIB.scope));
  const upBtn = $('[data-act="libupload"]');
  if (upBtn) upBtn.textContent = pub ? '从本地导入（管理员）' : '从本地导入';
  if (upBtn) upBtn.hidden = pub && !LIB.canEdit;
  const mkBtn = $('[data-act="libmkdir"]');
  if (mkBtn) mkBtn.hidden = pub && !LIB.canEdit;
  const ingBtn = $('[data-act="libingest"]');
  if (ingBtn) ingBtn.hidden = pub && !LIB.canEdit;
  const cats = $('#libCats');
  if (cats) {
    cats.innerHTML = [`<button class="lib-cat ${LIB.cat ? '' : 'on'}" data-act="libcat" data-cat="">全部</button>`]
      .concat(LIB.cats.map((c) => `<button class="lib-cat ${LIB.cat === c ? 'on' : ''}" data-act="libcat" data-cat="${esc(c)}">${esc(c)}</button>`))
      .join('');
  }
  const grid = $('#libGrid');
  if (!grid) return;
  const prog = $('#libProg');
  if (prog) prog.hidden = !LIB.loading;
  const pend = (LIB.pending || []).map((p) => `<div class="lib-item pending" title="正在上传 ${esc(p.name)}">
      <div class="lib-thumb"><img src="${p.url}" alt="" draggable="false"><span class="lib-type">上传中</span></div>
      <b>${esc(baseName(p.name))}</b>
      <small>${p.scope === 'public' ? '公共库' : '我的库'} · ${esc(p.cat || '未分类')}</small>
    </div>`).join('');
  if (!LIB.items.length && (LIB.loading || pend)) {
    // 首次读取 / 切库 / 刚上传：先给骨架或占位卡，否则空白几秒会被当成「库里没东西」
    grid.innerHTML = `<div class="lib-hintbar"><i></i>${LIB.loading ? '正在读取资产库…' : '正在上传…'}</div>`
      + pend
      + Array.from({ length: 8 }).map(() => '<div class="lib-skel"><i></i><u></u><u></u></div>').join('');
    return;
  }
  if (LIB.loading && LIB.items.length) {
    // 已有内容时刷新，保留旧卡片 + 顶部细进度条，避免列表闪成空白
    grid.innerHTML = `<div class="lib-hintbar"><i></i>正在刷新…</div>` + pend + LIB.items.map(libCard).join('');
    return;
  }
  if (!LIB.items.length) {
    const filtered = LIB.cat || LIB.q.trim() || LIB.type;
    grid.innerHTML = filtered
      ? `<div class="lib-empty">当前筛选下没有素材。
          <br>分类「${esc(LIB.cat || '全部')}」${LIB.q.trim() ? ` · 搜索「${esc(LIB.q)}」` : ''}${LIB.type ? ` · 类型「${esc(TYPE_LABEL[LIB.type] || LIB.type)}」` : ''}
          <br><span class="lib-diag">库内共 ${LIB.cats.length} 类 · ${LIB.items.length} 个素材${LIB.root ? ` · ${esc(LIB.root)}` : ''}</span>
          <br><br><button class="btn sm ghost" data-act="libreset">清除筛选</button></div>`
      : `<div class="lib-empty">${pub ? '公共资产库还没有素材。' : '你的私有资产库还是空的。'}
          <br><span class="lib-diag">${LIB.cats.length} 类 · 0 个素材${LIB.root ? ` · ${esc(LIB.root)}` : ''}</span>
          <br><br>${pub ? '别人的素材经管理员审核通过后会出现在这里。'
            : '点上方「从本地导入」把手机相册 / 电脑里的图传上来，或在项目里点「入库」把成片收进来；想共享给所有人就点素材里的「提交到公共库」。'}
          <br><button class="btn sm primary" data-act="libupload">从本地导入</button>
          <button class="btn sm ghost" data-act="librefresh">重新读取</button></div>`;
    return;
  }
  grid.innerHTML = pend + LIB.items.map(libCard).join('');
}

function libCard(it) {
  const thumb = it.poster
    ? `<img src="${it.poster}" alt="" loading="lazy" draggable="false">`
    : `<span class="lib-ph">${it.type === 'audio' ? '♪' : '▢'}</span>`;
  return `<button class="lib-item" draggable="true" data-act="libitem" data-rel="${esc(it.rel)}" data-type="${it.type}" title="${esc(it.rel)}">
      <div class="lib-thumb">${thumb}
        <span class="lib-type">${TYPE_LABEL[it.type] || it.type}</span>
        ${it.dur ? `<span class="lib-dur">${clock(it.dur)}</span>` : ''}
      </div>
      <b>${esc(libTitle(it))}</b>
      <small>${esc(it.cat || '未分类')} · ${sizeLabel(it.size)}</small>
    </button>`;
}

function previewAsset(rel) {
  const it = LIB.items.find((x) => x.rel === rel);
  if (!it) return;
  LIB.sel = it;
  const modal = $('#assetModal');
  const view = $('#assetView');
  if (!modal || !view) return;
  if (it.type === 'video') view.innerHTML = `<video src="${it.url}" controls autoplay playsinline></video>`;
  else if (it.type === 'image') view.innerHTML = `<img src="${it.url}" alt="" draggable="true" data-asset-rel="${esc(it.rel)}" title="可以直接拖到画布节点上">`;
  else if (it.type === 'audio') view.innerHTML = `<audio src="${it.url}" controls></audio>`;
  else view.innerHTML = '<div class="dim" style="padding:30px">这个格式没法预览，可以直接下载</div>';
  hookVideos(view);
  $('#assetMeta').innerHTML = `<b>${esc(libTitle(it))}</b>
    <span>${esc(it.cat || '未分类')} · ${TYPE_LABEL[it.type] || it.type} · ${sizeLabel(it.size)}${it.dur ? ` · ${clock(it.dur)}` : ''}</span>
    ${it.id ? `<span class="aid" title="素材 id：改名、换分类都不会变，按它引用不会丢图">ID ${esc(it.id)}</span>` : ''}`;
  const hasShot = !!(S.project && (S.project.shots || []).length);
  const hasChar = !!(S.project && (S.project.characters || []).length);
  const mine = LIB.scope !== 'public';
  const isImg = it.type === 'image';
  const acts = [
    `<button class="btn sm primary" data-act="libapply" data-target="frame" ${hasShot ? '' : 'disabled'}>设为首帧</button>`,
    `<button class="btn sm ghost" data-act="libapply" data-target="still" ${isImg ? '' : 'disabled'}>设为定妆图</button>`,
    `<button class="btn sm ghost" data-act="libapply" data-target="state" ${isImg && hasChar ? '' : 'disabled'}>加为状态</button>`,
    `<button class="btn sm ghost" data-act="libapply" data-target="bg" ${isImg ? '' : 'disabled'}>设为背景</button>`,
    `<a class="btn sm ghost" href="${it.url}" download="${esc(it.name)}" style="text-decoration:none">下载</a>`,
  ];
  const canEdit = mine || LIB.canEdit;
  if (canEdit) acts.push('<button class="btn sm ghost" data-act="itemedit" data-rel="' + esc(it.rel) + '">改名 / 换分类</button>');
  if (mine) {
    acts.push('<button class="btn sm ghost" data-act="libsubmit">提交到公共库</button>');
    acts.push('<button class="btn sm ghost" data-act="libmove">移动分类</button>');
    acts.push('<button class="btn sm danger" data-act="libdel">删除</button>');
  } else if (LIB.canEdit) {
    acts.push('<button class="btn sm ghost" data-act="libmove">移动分类</button>');
    acts.push('<button class="btn sm danger" data-act="libdel">删除</button>');
  }
  $('#assetActs').innerHTML = acts.join('');
  modal.hidden = false;
}

function previewMedia(url, name, type) {
  const modal = $('#assetModal');
  const view = $('#assetView');
  if (!modal || !view) return;
  view.innerHTML = type === 'video'
    ? `<video src="${url}" controls autoplay playsinline></video>`
    : `<img src="${url}" alt="">`;
  hookVideos(view);
  $('#assetMeta').innerHTML = `<b>${esc(name)}</b><span>项目素材 · 点击空白处或 ✕ 关闭</span>`;
  $('#assetActs').innerHTML = `
    <a class="btn sm ghost" href="${url}" download="${esc(name)}" style="text-decoration:none">下载</a>
    <button class="btn sm ghost" data-act="closepreview">关闭</button>`;
  modal.hidden = false;
}

function closeAssetModal() {
  const modal = $('#assetModal');
  if (modal) modal.hidden = true;
  const view = $('#assetView');
  // 只 hidden 不换内容的话，预览的 <video autoplay> / <audio> 会一直在后台响
  if (view) { stopMedia(view); view.innerHTML = ''; }
}

function libUploadPick() {
  const inp = document.createElement('input');
  inp.type = 'file';
  inp.multiple = true;
  inp.accept = 'video/*,image/*,audio/*';
  inp.onchange = () => {
    const files = Array.from(inp.files || []);
    if (!files.length) return;
    LIB.upQueue = files;
    // 传之前先问一句：叫什么、放哪个分类。默认给出原文件名，改不改都行。
    const one = files.length === 1;
    const dflt = one ? files[0].name.replace(/\.[^.]+$/, '')
      : String(S.project?.name || '').trim() || '';
    openModal('从本地导入', `
      <div class="it-edit">
        <div class="it-edit-files">${files.map((f) => `<span class="chip">${esc(f.name)}<i>${sizeLabel(f.size)}</i></span>`).join('')}</div>
        <label class="lbl">名称${one ? '' : '（多张会自动加 -1 -2 后缀）'}
          <input class="input" id="upName" value="${esc(dflt)}" maxlength="40"
                 placeholder="${one ? '留空 = 沿用原文件名' : '留空 = 各自沿用原文件名'}">
        </label>
        <label class="lbl">放进哪个分类
          <input class="input" id="upCat" list="upCatList" value="${esc(LIB.cat || '')}"
                 placeholder="留空 = 未分类；写一个新名字会自动建分类">
          <datalist id="upCatList">${(LIB.cats || []).map((c) => `<option value="${esc(c)}"></option>`).join('')}</datalist>
        </label>
        <p class="hint">分类就是资产库左侧那一列，之后随时能改名或换分类，素材 ID 不会变。</p>
        <div class="row" style="justify-content:flex-end;margin-top:10px">
          <button class="btn ghost" data-act="genclose">取消</button>
          <button class="btn primary" data-act="uploadgo">开始上传</button>
        </div>
      </div>`);
  };
  inp.click();
}

async function libUploadGo() {
  const files = LIB.upQueue || [];
  if (!files.length) return closeModal();
  const raw = ($('#upName')?.value || '').trim();
  const cat = ($('#upCat')?.value || '').trim();
  LIB.upQueue = [];
  closeModal();
  // 先挂本地预览占位卡：大视频上传要好几秒，没有占位就像「点了没反应」
  LIB.pending = files.map((f) => ({
    url: URL.createObjectURL(f), name: f.name, scope: LIB.scope, cat,
  }));
  renderLibrary();
  try {
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      const ext = (f.name.match(/\.[^.]+$/) || [''])[0];
      const nm = raw ? (files.length > 1 ? `${raw}-${i + 1}${ext}` : `${raw}${ext}`) : f.name;
      await libUpload(f, LIB.scope, cat, nm);
    }
    if (cat) LIB.cat = cat;   // 传完直接停在目标分类，看得见成果
    toast(`已上传 ${files.length} 个素材`);
  } catch (e) { toast('上传失败：' + e.message, true); }
  LIB.pending.forEach((x) => { try { URL.revokeObjectURL(x.url); } catch (err) { /* ignore */ } });
  LIB.pending = [];
  await loadLibrary();
}

/* 改名 / 换分类：id 跟着文件名的 uid 前缀走，改名不动它 */
function openItemEdit(it, opt) {
  if (!it) return;
  const o = opt || {};
  LIB.sel = it;
  const cats = LIB.cats || [];
  openModal('改名 / 换分类', `
    <div class="it-edit">
      <div class="it-edit-id">素材 ID <b>${esc(it.id || '—')}</b>
        <span class="dim">ID 固定不变：项目里已经用到这张图的地方，改名后照旧生效</span></div>
      <label class="lbl">名字
        <input class="input" id="itName" value="${esc(o.name ?? libTitle(it))}" maxlength="40" placeholder="例如 光崽-坐下">
      </label>
      <label class="lbl">放进哪个分类
        <input class="input" id="itCat" list="itCatList" value="${esc(o.cat ?? it.cat ?? '')}"
               placeholder="留空 = 未分类；写一个新名字会自动建分类">
        <datalist id="itCatList">${cats.map((c) => `<option value="${esc(c)}"></option>`).join('')}</datalist>
      </label>
      <p class="hint">分类就是资产库左侧那一列；改完立即生效，不用重新上传。</p>
      <div class="row" style="justify-content:flex-end;margin-top:10px">
        <button class="btn ghost" data-act="genclose">取消</button>
        <button class="btn primary" data-act="itsave" data-rel="${esc(it.rel)}">保存</button>
      </div>
    </div>`);
  setTimeout(() => { const el = $('#itName'); if (el) { el.focus(); el.select(); } }, 60);
}

async function libSaveItem(rel) {
  const it = (LIB.items || []).find((x) => x.rel === rel) || LIB.sel;
  const name = ($('#itName')?.value || '').trim();
  const cat = ($('#itCat')?.value || '').trim();
  if (!name) return toast('名字不能为空', true);
  try {
    const r = await api('/api/library/rename', {
      method: 'POST', body: { rel: (it && it.rel) || rel, name, cat, scope: LIB.scope },
    });
    closeModal();
    closeAssetModal();
    LIB.cat = '';      // 分类可能变了，回「全部」看结果，免得停在旧分类看空
    await loadLibrary();
    toast(`已保存：${r.title}${r.cat ? ' · ' + r.cat : ' · 未分类'}`);
  } catch (e) { toast(e.message, true); }
}

async function libUpload(file, scope, cat, name) {
  const sc = scope || LIB.scope;
  if (sc === 'public' && !LIB.canEdit) throw new Error('公共资产库由管理员维护，请切到「我的」上传');
  const qs = new URLSearchParams({ scope: sc, cat: cat !== undefined ? cat : (LIB.cat || ''), name: name || file.name });
  const r = await fetch('/api/library/upload?' + qs.toString(), { method: 'POST', body: file });
  const d = await r.json().catch(() => ({ ok: false, error: '返回不是 JSON' }));
  if (!d.ok) throw new Error(d.error || '上传失败');
  d.type = d.type || (file.type.startsWith('video') ? 'video' : file.type.startsWith('audio') ? 'audio' : 'image');
  return d;
}

async function libMkdir() {
  const cat = prompt('新分类名称（会在资产库里建同名文件夹）', '');
  if (cat === null || !cat.trim()) return;
  try {
    await api('/api/library/mkdir', { method: 'POST', body: { cat: cat.trim(), scope: LIB.scope } });
    LIB.cat = cat.trim();
    await loadLibrary();
    toast('分类已建好');
  } catch (e) { toast(e.message, true); }
}

async function libIngest() {
  if (!S.project) return toast('先打开一张画布', true);
  const cat = prompt('把这套项目的 take / 定妆图 / 成片放进哪个分类？', S.project.name || '项目素材');
  if (cat === null) return;
  try {
    const r = await api('/api/library/ingest', {
      method: 'POST', body: { pid: S.project.id, cat: cat.trim() || '项目素材', scope: LIB.scope },
    });
    toast(`已入库 ${r.copied} 个文件`);
    await loadLibrary();
  } catch (e) { toast(e.message, true); }
}

function scriptRefName(kind) {
  // 从当前剧本里读第一个 @角色 / @背景 名字，新建素材时直接用它，免得名字对不上
  const shots = (S.project && S.project.shots) || [];
  const re = kind === 'bg' ? /@背景[：:]\s*([^|@\n]+)/ : /@角色[：:]\s*([^|@\n]+)/;
  for (const s of shots) {
    const m = re.exec(s.scene || '');
    if (m && m[1].trim()) return m[1].trim();
  }
  return '';
}

function libTitle(it) {
  // 素材显示名：优先用服务端去掉哈希前缀后的 title，兜底才用文件名
  if (!it) return '';
  return it.title || baseName(it.name) || it.name || '';
}

function baseName(name) {
  return String(name || '').replace(/\.[^.]+$/, '').slice(0, 24);
}

async function libApply(target, rel, extra) {
  const it = rel ? (LIB.items || []).find((x) => x.rel === rel) : LIB.sel;
  if (!it) return;
  if (!S.project) return toast('先打开一张画布', true);
  const body = { rel: it.rel, pid: S.project.id, target, scope: LIB.scope, ...(extra || {}) };
  if (target === 'frame') {
    const shot = (S.project.shots || []).find((s) => s.id === S.selShot) || (S.project.shots || [])[0];
    if (!shot) return toast('先加一个镜头', true);
    body.sid = shot.id;
  }
  if (target === 'still' || target === 'state') {
    const ch = (S.project.characters || [])[0];
    if (ch) body.cid = ch.id;
    else body.name = scriptRefName('char') || libTitle(it) || '主角';
    if (target === 'still' && !body.state_name) body.state_name = '定妆';
  }
  if (target === 'bg') body.name = scriptRefName('bg') || libTitle(it) || '背景';
  try {
    const r = await api('/api/library/use', { method: 'POST', body });
    S.project = r.project || (await api('/api/project/' + S.project.id)).project;
    renderWork();
    closeAssetModal();
    closeModal();   // 操作面板本身也要收掉，否则点了「设为定妆图」界面没变化，像没生效
    const msg = { frame: '已设为首帧', still: '已设为定妆图', state: '已加为状态图', bg: '已设为背景' }[target] || '已应用';
    let hint = target === 'bg' ? `：${r.background ? r.background.name : body.name}` : '';
    if (r.character) {
      hint = `：${r.character.name}`;
      const n = (r.character.anchor || '').trim().length;
      if (n < 30) hint += `　⚠ 还缺外貌锚点 ${n}/30 字，去「② 角色」补上才能生成`;
    }
    toast(msg + hint);
  } catch (e) { toast(e.message, true); }
}

/* 素材操作面板：手机长按 / 桌面右键 / 预览页都能用，不依赖拖拽 */
function assetSheet(rel) {
  const it = (LIB.items || []).find((x) => x.rel === rel);
  if (!it) return;
  LIB.sel = it;
  S.sheetOpenedAt = Date.now();   // 长按抬手会补一个 click，落点正好在面板上，得挡掉
  const isImg = it.type === 'image';
  const hasShot = !!(S.project && (S.project.shots || []).length);
  const hasChar = !!(S.project && (S.project.characters || []).length);
  const roleName = scriptRefName('char');
  const bgName = scriptRefName('bg');
  const row = (act, label, sub, dis) => `<button class="asheet-row" data-act="${act}" data-rel="${esc(it.rel)}" ${dis ? 'disabled' : ''}>
      <b>${esc(label)}</b><small>${esc(sub)}</small></button>`;
  const canEdit = LIB.scope !== 'public' || LIB.canEdit;
  openModal('这个素材怎么用', `
    <div class="asheet">
      <div class="asheet-top">
        ${isImg ? `<img src="${it.url}" alt="" data-act="zoomimg" data-src="${esc(it.url)}" data-name="${esc(libTitle(it))}" title="点开看大图">` : `<span class="asheet-ph">${it.type === 'audio' ? '♪' : '▣'}</span>`}
        <div><b>${esc(libTitle(it))}</b>
          <small>${esc(it.cat || '未分类')} · ${TYPE_LABEL[it.type] || it.type} · ${sizeLabel(it.size)}</small>
          ${it.id ? `<small class="aid">ID ${esc(it.id)}</small>` : ''}</div>
      </div>
      ${row('libuse-still', '设为角色定妆图', hasChar ? '挂到当前角色做外貌基准' : `会新建角色「${roleName || libTitle(it)}」`, !isImg)}
      ${row('libuse-state', '加为角色状态图', '三视图 / 质感参考，不动定妆图', !isImg || !hasChar)}
      ${row('libuse-bg', '设为背景', `会新建背景「${bgName || libTitle(it)}」`, !isImg)}
      ${row('libuse-frame', '设为当前镜首帧', hasShot ? 'I2VA 从这张图起手' : '先加一个镜头', !isImg || !hasShot)}
      <div class="asheet-acts">
        <button class="btn sm ghost" data-act="libitem" data-rel="${esc(it.rel)}">看大图</button>
        ${canEdit ? `<button class="btn sm ghost" data-act="itemedit" data-rel="${esc(it.rel)}">改名 / 换分类</button>` : ''}
        ${LIB.scope === 'public' ? '' : `<a class="btn sm ghost" href="${it.url}" download="${esc(it.name)}" style="text-decoration:none">下载</a>`}
      </div>
      <p class="asheet-tip">手机上拖不动是正常的（触屏浏览器没有拖放），用这里选就行；电脑上也可以直接拖到画布节点。
        改名只改显示名，ID 不变，所以已经用到项目里的图不会因为改名而失效。</p>
    </div>`);
}

async function libMove() {
  const it = LIB.sel;
  if (!it) return;
  const cat = prompt('移动到哪个分类？（留空 = 未分类）', it.cat || '');
  if (cat === null) return;
  try {
    await api('/api/library/move', { method: 'POST', body: { rel: it.rel, cat: cat.trim(), scope: LIB.scope } });
    closeAssetModal();
    await loadLibrary();
    toast('已移动');
  } catch (e) { toast(e.message, true); }
}

async function libDelete() {
  const it = LIB.sel;
  if (!it) return;
  if (!confirm(`永久删除「${it.name}」？`)) return;
  try {
    await api('/api/library/delete', { method: 'POST', body: { rel: it.rel, scope: LIB.scope } });
    closeAssetModal();
    await loadLibrary();
    toast('已删除');
  } catch (e) { toast(e.message, true); }
}

async function libSubmit() {
  const it = LIB.sel;
  if (!it) return;
  if (LIB.scope !== 'mine') return toast('只能把「我的资产库」里的素材提交审核', true);
  const cat = prompt('提交到公共库的哪个分类？（留空按当前分类）', it.cat || '公共素材');
  if (cat === null) return;
  try {
    const r = await api('/api/library/submit', { method: 'POST', body: { rel: it.rel, cat: cat.trim() } });
    closeAssetModal();
    toast(r.message || '已提交，等管理员审核');
  } catch (e) { toast(e.message, true); }
}

async function stashTake(sid, takeId) {
  const shot = (S.project.shots || []).find((s) => s.id === sid);
  if (!shot) return;
  const t = shot.takes.find((x) => x.id === takeId) || shot.takes.find((x) => x.id === shot.active_take);
  if (!t) return toast('这条 take 还没有文件', true);
  try {
    await api('/api/library/import', {
      method: 'POST', body: { pid: S.project.id, rel: t.file,
                              cat: S.project.name || '项目素材', scope: 'mine' },
    });
    toast('已存入我的资产库，可在素材里「提交到公共库」共享');
  } catch (e) { toast(e.message, true); }
}

/* ───────────────────────────── 管理面板（仅管理员） ───────────────────────────── */
const ADM = { tab: 'users', users: [], queue: [] };
const USTATUS = { pending: '待审核', active: '正常', disabled: '已停用' };

function openAdmin() {
  const box = $('#adminModal');
  if (!box) return;
  box.hidden = false;
  loadAdmin();
}
function closeAdmin() { const b = $('#adminModal'); if (b) b.hidden = true; }

async function loadAdmin() {
  try {
    const [u, q] = await Promise.all([api('/api/admin/users'), api('/api/admin/pending')]);
    ADM.users = u.users || [];
    ADM.queue = q.items || [];
  } catch (e) {
    const body = $('#adminBody');
    if (body) body.innerHTML = `<div class="lib-empty">管理数据加载失败：${esc(e.message)}</div>`;
    return;
  }
  renderAdmin();
}

function renderAdmin() {
  const body = $('#adminBody');
  if (!body) return;
  $$('#adminTabs button').forEach((b) => b.classList.toggle('on', b.dataset.admtab === ADM.tab));
  const qn = $('#admQN');
  if (qn) qn.textContent = String(ADM.queue.length);
  body.innerHTML = ADM.tab === 'queue' ? renderAdminQueue() : renderAdminUsers();
}

function renderAdminUsers() {
  const rows = ADM.users.map((u) => {
    const isAdmin = u.role === 'admin';
    const used = u.quota < 0 ? `${u.used} 次 · 不限` : `${u.used}/${u.quota}`;
    const acts = [];
    if (u.status === 'pending') {
      acts.push(`<button class="btn sm primary" data-act="admapprove" data-user="${esc(u.user)}">通过</button>`);
    }
    if (!isAdmin && u.status === 'active') {
      acts.push(`<button class="btn sm ghost" data-act="admdisable" data-user="${esc(u.user)}">停用</button>`);
    }
    if (!isAdmin && u.status === 'disabled') {
      acts.push(`<button class="btn sm ghost" data-act="admenable" data-user="${esc(u.user)}">启用</button>`);
    }
    if (!isAdmin) {
      acts.push(`<button class="btn sm ghost" data-act="admquota" data-user="${esc(u.user)}" data-q="${u.quota}">额度</button>`);
      acts.push(`<button class="btn sm ghost" data-act="admkey" data-user="${esc(u.user)}" data-k="${esc(u.apikey || '')}">API Key</button>`);
      acts.push(`<button class="btn sm ghost" data-act="admreset" data-user="${esc(u.user)}">重置已用</button>`);
      acts.push(`<button class="btn sm ghost" data-act="admpw" data-user="${esc(u.user)}">改密码</button>`);
      acts.push(`<button class="btn sm danger" data-act="admremove" data-user="${esc(u.user)}">删除</button>`);
    }
    return `<div class="adm-user st-${esc(u.status)}">
      <div class="adm-u-main">
        <b>${esc(u.user)}</b>
        <span class="adm-role">${isAdmin ? '管理员' : '用户'}</span>
        <span class="adm-st st-${esc(u.status)}">${USTATUS[u.status] || esc(u.status)}</span>
      </div>
      <div class="adm-u-meta">已用 <b>${used}</b>${u.note ? ' · ' + esc(u.note) : ''}${u.created ? ' · 注册于 ' + esc(String(u.created).slice(0, 16)) : ''}</div>
      <div class="adm-u-acts">${acts.join('')}</div>
    </div>`;
  });
  return `<div class="adm-list">${rows.join('') || '<div class="lib-empty">还没有用户</div>'}</div>
    <p class="adm-tip">额度 = 该账号总共能生成多少次（视频 / 关键帧 / 定妆 / 重绘各扣 1 次，合成成片不扣），填 -1 表示不限。
    「重置已用」只把已用次数清零，不改上限。停用后对方立刻掉线。</p>`;
}

function renderAdminQueue() {
  if (!ADM.queue.length) return '<div class="lib-empty">没有待审素材，队伍干净。</div>';
  return `<div class="adm-queue">${ADM.queue.map((it) => {
    const thumb = it.type === 'image' ? `<img src="${it.url}" alt="" loading="lazy">`
      : it.type === 'video' ? `<video src="${it.url}" muted playsinline preload="metadata"></video>`
        : '<span>♪</span>';
    return `<div class="adm-q">
      <div class="adm-q-thumb">${thumb}</div>
      <div class="adm-q-main">
        <b title="${esc(it.name)}">${esc(it.name)}</b>
        <small>${esc(it.user)} · 分类「${esc(it.cat || '未分类')}」 · ${sizeLabel(it.size)} · ${esc(String(it.created || '').slice(5, 16))}</small>
      </div>
      <div class="adm-q-acts">
        <button class="btn sm primary" data-act="revok" data-id="${esc(it.id)}">通过</button>
        <button class="btn sm ghost" data-act="revno" data-id="${esc(it.id)}">驳回</button>
      </div>
    </div>`;
  }).join('')}</div>
  <p class="adm-tip">通过后素材进公共资产库（按提交时选的分类），所有登录用户都能引用；驳回只删队列里的副本，提交者私有库里的原件不动。</p>`;
}

async function adminUser(user, patch, okMsg) {
  try {
    const r = await api('/api/admin/user', { method: 'POST', body: { user, ...patch } });
    ADM.users = r.users || ADM.users;
    renderAdmin();
    refreshState().catch(() => {});
    if (okMsg) toast(okMsg);
  } catch (e) { toast(e.message, true); }
}

async function reviewAsset(id, approve) {
  const it = ADM.queue.find((x) => x.id === id);
  if (approve && it && !confirm(`通过后「${it.name}」会进公共资产库，所有人都能引用。确定？`)) return;
  try {
    await api('/api/admin/review', { method: 'POST', body: { id, approve } });
    ADM.queue = ADM.queue.filter((x) => x.id !== id);
    renderAdmin();
    refreshState().catch(() => {});
    toast(approve ? '已通过，素材进入公共库' : '已驳回');
  } catch (e) { toast(e.message, true); }
}

/* ───────────────────────────── 画布交互 ───────────────────────────── */
function autoLayout() {
  S.canvas.pos = defaultLayout();
  saveLayout(S.canvas.pos);
  renderNodes();
  fitView();
  commitHistory('自动排版');
  toast('已自动排版');
}

function closeCtx() {
  const m = $('#ctxMenu');
  if (m) m.hidden = true;
}

function onCanvasMenu(ev) {
  if (ev.target.closest('.drawer,.rail,.toolbar,.agent-pill,#canvasCenter,.ctx-menu')) return;
  ev.preventDefault();
  const menu = $('#ctxMenu');
  const canvas = $('#canvas');
  if (!menu || !canvas) return;
  const c = canvas.getBoundingClientRect();
  menu.hidden = false;
  menu.style.left = Math.min(ev.clientX - c.left, c.width - 190) + 'px';
  menu.style.top = Math.min(ev.clientY - c.top, c.height - 170) + 'px';
}

/* ───────────────────────────── 模板 ───────────────────────────── */
const TEMPLATES = {
  demo: {
    name: '模型演示页', logline: '用一个角色演示三组镜头语言', style: '电影感写实，柔光，浅景深',
    shots: [
      { title: '开场亮相', scene: '纯黑背景，一束柔光从上方打下，主角缓慢抬头看向镜头', timeline: '0-2s 抬头；2-4s 镜头缓慢推近；4-5s 停住', audio: '低频氛围铺底 + 轻微心跳' },
      { title: '细节特写', scene: '眼神与皮肤的极近特写，光线在睫毛上流动', timeline: '0-3s 缓慢横移；3-5s 眼神微微一颤', audio: '钢琴单音 + 布料摩擦' },
      { title: '走进光里', scene: '主角侧身走向光源，轮廓被勾出一圈金边', timeline: '0-2s 起步；2-5s 走进光里淡出', audio: '弦乐渐强后收尾' },
    ],
  },
  script: {
    name: '剧本和角色', logline: '一只小橘猫在雨夜便利店门口等一碗关东煮', style: '治愈系 3D 萌宠，暖色灯光',
    char: { name: '小橘猫', anchor: '圆胖体型、橘白条纹、黑豆眼、嘴角下垂、戴橙色小鱼围巾' },
    shots: [
      { title: '雨夜等位', scene: '雨夜的便利店门口，一只圆滚滚的橘猫撑着透明小伞，镜头缓缓推近', timeline: '0-2s 鱼抬头看雨；2-4s 门自动打开暖光洒出；4-5s 硬切到特写', audio: '轻柔钢琴 + 雨声 + 门铃叮咚' },
      { title: '关东煮特写', scene: '关东煮锅咕嘟冒泡的极近特写，热气在暖光里升腾', timeline: '0-3s 缓慢下摇；3-5s 蒸汽糊住镜头', audio: '沸腾声 + 环境雨声' },
      { title: '满足离场', scene: '橘猫捧着纸碗走进雨里，背影渐渐变小', timeline: '0-2s 转身；2-5s 走远，路灯拉长影子', audio: '雨声渐弱 + 钢琴收尾' },
    ],
  },
  ad: {
    name: '商业广告', logline: '一支 15 秒的质感产品广告', style: '高端商业广告，冷调金属质感，强反差光',
    shots: [
      { title: '悬念开场', scene: '黑色空间里，一束冷光划过产品轮廓，只露出局部', timeline: '0-2s 光线扫过；2-5s 缓慢推近', audio: '低频嗡鸣 + 金属轻响' },
      { title: '产品全貌', scene: '产品在旋转台上缓慢自转，背景是渐变冷光', timeline: '0-4s 匀速旋转；4-5s 定格正面', audio: '节奏电子鼓点进入' },
      { title: '标语落版', scene: '产品置于画面中央，留白处浮出品牌光影', timeline: '0-3s 光影收拢；3-5s 画面定格', audio: '鼓点收束 + 空间混响' },
    ],
  },
  game: {
    name: '游戏二创', logline: '把游戏角色放进一段电影感过场', style: '赛博国风，霓虹与水墨混合',
    shots: [
      { title: '登场', scene: '霓虹雨夜的高楼天台，角色背对镜头，披风被风掀起', timeline: '0-2s 背影；2-4s 回头；4-5s 定格', audio: '电子鼓 + 雨声' },
      { title: '交锋', scene: '两道身影在霓虹光里交错，剑光留下残影', timeline: '0-3s 冲刺；3-5s 交错定格', audio: '金属碰撞 + 低频冲击' },
      { title: '余韵', scene: '角色收剑入鞘，雨水从剑尖滴落', timeline: '0-2s 收剑；2-5s 转身走入光里', audio: '环境雨声 + 古琴单音' },
    ],
  },
  story: {
    name: '互动叙事', logline: '一个三镜式的选择故事，留出分支感', style: '手绘动画质感，柔和色彩',
    shots: [
      { title: '岔路口', scene: '黄昏的岔路口，主角站在路牌前犹豫', timeline: '0-2s 远景；2-4s 推近脸部；4-5s 停在路牌', audio: '风声 + 轻柔木吉他' },
      { title: '向左', scene: '主角走向左边的小径，树林越来越密', timeline: '0-3s 跟拍背影；3-5s 树影遮住画面', audio: '鸟鸣 + 脚步踩叶' },
      { title: '向右', scene: '画面切回岔路口，另一个方向的灯亮起', timeline: '0-2s 灯光亮起；2-5s 镜头缓缓升起', audio: '和弦推进 + 环境留白' },
    ],
  },
};

async function applyTemplate(key) {
  const t = TEMPLATES[key];
  if (!t) return;
  if (!S.project) return toast('先新建一张画布', true);
  const hasContent = (S.project.shots || []).length > 0;
  if (hasContent && !confirm('当前画布已有镜头，仍要追加这套模板吗？')) return;
  try {
    const patch = { logline: t.logline, style: t.style };
    if ((S.project.name || '') === '未命名画布') patch.name = t.name;
    await api(`/api/project/${S.project.id}`, { method: 'PATCH', body: patch });
    if (t.char) await api(`/api/project/${S.project.id}/character`, { method: 'POST', body: t.char });
    for (const s of t.shots) {
      await api(`/api/project/${S.project.id}/shot`, { method: 'POST', body: { ...s, duration: 5 } });
    }
    S.project = (await api('/api/project/' + S.project.id)).project;
    S.selShot = (S.project.shots[0] || {}).id || null;
    renderWork();
    requestAnimationFrame(() => { drawWires(); fitView(); });
    toast(`已套用「${t.name}」`);
  } catch (e) { toast('套用失败：' + e.message, true); }
}

/* ── 资产库拖到画布节点 ── */
function clearDropMarks() {
  $$('.node.drop-ok').forEach((n) => n.classList.remove('drop-ok'));
  $('#canvas')?.classList.remove('drop-any');
  document.body.classList.remove('asset-drag');
}

function shotLabel(sid) {
  const s = (S.project?.shots || []).find((x) => x.id === sid);
  return s ? `「${s.title}」` : '当前镜头';
}

async function ensureShotSel() {
  const shots = S.project.shots || [];
  const hit = shots.find((s) => s.id === S.selShot);
  if (hit) return hit.id;
  if (shots.length) { S.selShot = shots[0].id; return S.selShot; }
  const r = await api(`/api/project/${S.project.id}/shot`, { method: 'POST', body: {} });
  S.project = r.project;
  S.selShot = r.shot.id;
  return r.shot.id;
}

async function dropAssetOnStage(payload, stage, scope) {
  if (!S.project) return toast('先打开一张画布', true);
  const isVideo = payload.type === 'video';
  const sc = scope || LIB.scope;
  try {
    if (stage === 'cast') {
      const r = await api('/api/library/use', {
        method: 'POST',
        body: {
          rel: payload.rel, pid: S.project.id, target: 'still', scope: sc,
          state_name: (payload.name || '').replace(/\.[^.]+$/, '').slice(0, 24),
        },
      });
      S.project = r.project || S.project;
      renderWork();
      const n = (r.character?.states || []).length;
      const cn = r.character?.name || '角色';
      const base = r.created
        ? `已新建角色「${cn}」`
        : (n > 1 ? `已给「${cn}」加了状态「${r.state?.name || '新状态'}」（共 ${n} 种）` : `已加入角色「${cn}」`);
      // 拖进来的是带场景的成品图时，抠图会抠不干净、关键帧里角色变成一块方图
      return toast(r.warning ? `${base}。${r.warning}` : base, !!r.warning);
    }
    let sid;
    if (stage === 'script') {
      const r = await api(`/api/project/${S.project.id}/shot`, { method: 'POST', body: {} });
      S.project = r.project;
      sid = r.shot.id;
      S.selShot = sid;
    } else {
      sid = await ensureShotSel();
    }
    const r = await api('/api/library/use', {
      method: 'POST',
      body: { rel: payload.rel, pid: S.project.id, target: isVideo ? 'take' : 'frame', sid, scope: sc },
    });
    S.project = r.project || (await api('/api/project/' + S.project.id)).project;
    renderWork();
    toast(isVideo ? `已作为片段加入${shotLabel(sid)}` : `已设为${shotLabel(sid)}的首帧`);
  } catch (e) {
    toast('放入失败：' + e.message, true);
  }
}

let DRAGPAY = null;   // 当前正在拖的素材（同页面拖拽的可靠兜底，不依赖 dataTransfer）

function bindAssetDrag(canvas) {
  // 拖拽来源不止资产库卡片：预览大图、资源管理器里的文件都应该能落到画布上。
  // 关键是「能不能放」由有没有载荷决定，而不是由 body.asset-drag 这个临时类决定——
  // 那一步只要没加上，dragover 就不会 preventDefault，浏览器直接画禁止符号。
  const hasPayload = (dt) => {
    if (!dt) return false;
    const t = Array.from(dt.types || []);
    return t.indexOf('application/x-h3-asset') >= 0 || t.indexOf('Files') >= 0;
  };
  const payloadFromDom = (el) => {
    if (!el) return null;
    const rel = (el.dataset && (el.dataset.rel || el.dataset.assetRel)) || '';
    if (!rel) return null;
    const it = (LIB.items || []).find((x) => x.rel === rel);
    return it ? { rel: it.rel, type: it.type, name: it.name }
      : { rel, type: (el.dataset.type || ''), name: rel.split('/').pop() };
  };

  document.addEventListener('dragstart', (e) => {
    const card = e.target.closest && e.target.closest('.lib-item');
    const thumb = e.target.closest && e.target.closest('[data-asset-rel]');
    const payload = payloadFromDom(card || thumb);
    if (!payload) return;
    DRAGPAY = payload;
    try {
      e.dataTransfer.setData('application/x-h3-asset', JSON.stringify(payload));
      e.dataTransfer.setData('text/plain', payload.rel);
    } catch (err) { /* 个别浏览器会拦自定义 MIME，靠 DRAGPAY 兜底 */ }
    e.dataTransfer.effectAllowed = 'copy';
    document.body.classList.add('asset-drag');
  });
  document.addEventListener('dragend', () => { DRAGPAY = null; clearDropMarks(); });
  canvas.addEventListener('dragover', (e) => {
    const files = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length;
    if (!DRAGPAY && !hasPayload(e.dataTransfer) && !files) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
    const node = e.target.closest('.node');
    $$('.node').forEach((n) => n.classList.toggle('drop-ok', n === node));
    canvas.classList.toggle('drop-any', !node && !!S.project && !(S.project.shots || []).length);
  });
  canvas.addEventListener('dragleave', (e) => {
    if (!canvas.contains(e.relatedTarget)) clearDropMarks();
  });
  canvas.addEventListener('drop', async (e) => {
    const dt = e.dataTransfer || {};
    const files = dt.files && dt.files.length ? Array.from(dt.files) : [];
    if (!DRAGPAY && !hasPayload(dt) && !files.length) return;
    e.preventDefault();
    const node = e.target.closest('.node');
    const empty = !(S.project && (S.project.shots || []).length);
    let payload = DRAGPAY;
    if (!payload) {
      try { payload = JSON.parse(dt.getData('application/x-h3-asset') || 'null'); } catch (err) { payload = null; }
    }
    // 没落在具体节点上：空画布按「角色」接（新项目第一步基本是角色图），否则进当前镜头
    const stage = node ? (node.dataset.stage || '')
      : (payload && payload.type === 'video' ? 'script' : (empty ? 'cast' : 'frame'));
    clearDropMarks();
    DRAGPAY = null;
    if (files.length) {
      if (!/^(image|video)\//.test(files[0].type)) return toast('只支持图片和视频，音频请先传到资产库', true);
      try {
        toast(`正在上传 ${files.length} 个文件…`);
        for (const f of files) {
          const up = await libUpload(f, 'mine', '');
          await dropAssetOnStage({ rel: up.rel, type: up.type, name: f.name }, stage, 'mine');
        }
      } catch (err) { toast('拖入失败：' + err.message, true); }
      return;
    }
    if (!payload || !payload.rel) return toast('没读到素材，试试从资产库重新拖一次', true);
    dropAssetOnStage(payload, stage);
  });
}

function focusLibSearch() {
  openLibrary();
  setTimeout(() => $('#libSearch')?.focus(), 120);
}

function bindCanvasUI() {
  $('#railAdd')?.addEventListener('click', () => openStage('script'));
  $('#railLib')?.addEventListener('click', () => openLibrary());
  $('#railTimeline')?.addEventListener('click', () => openStage('final'));
  $('#railClip')?.addEventListener('click', () => openStage('fix'));
  $('#topSearch')?.addEventListener('click', focusLibSearch);
  applyPrefs();
  const canvasEl = $('#canvas');
  if (canvasEl) bindAssetDrag(canvasEl);
  $('#drawerClose')?.addEventListener('click', closeDrawer);
  $('#outputsBtn')?.addEventListener('click', () => openStage('final'));
  $('#libClose')?.addEventListener('click', closeLibrary);
  $('#assetClose')?.addEventListener('click', closeAssetModal);
  $('#assetModal')?.addEventListener('click', (e) => { if (e.target.id === 'assetModal') closeAssetModal(); });
  $('#bootLib')?.addEventListener('click', () => openLibrary());
  $('#libSearch')?.addEventListener('input', (e) => {
    LIB.q = e.target.value;
    clearTimeout(libTimer);
    libTimer = setTimeout(() => loadLibrary().catch(() => {}), 220);
  });
  $('#libType')?.addEventListener('change', (e) => {
    LIB.type = e.target.value;
    loadLibrary().catch(() => {});
  });
  $$('#toolbar [data-tool]').forEach((btn) => btn.addEventListener('click', () => {
    const t = btn.dataset.tool;
    if (t === 'zoomin') setZoom(S.canvas.zoom + 0.1);
    else if (t === 'zoomout') setZoom(S.canvas.zoom - 0.1);
    else if (t === 'fit') fitView();
    else if (t === 'undo') undoLayout();
    else if (t === 'redo') redoLayout();
  }));
  $('#zoomPct')?.addEventListener('click', () => {
    S.canvas.zoom = 1; S.canvas.panX = 0; S.canvas.panY = 0; applyWorld();
  });
  document.addEventListener('keydown', (e) => {
    // Esc 先关最上面那层浮层：手机上顺手，桌面上也是肌肉记忆，什么都不做会让人以为卡死
    if (e.key === 'Escape') {
      const m = $('#genModal');
      if (m && !m.hidden) { closeModal(); return; }
      if (S.drawer) { S.drawer = false; renderWork(); return; }
      closePhoneSheet();
      return;
    }
    if (S.editing) return;
    const meta = e.metaKey || e.ctrlKey;
    const k = e.key.toLowerCase();
    if (meta && k === 'k') { e.preventDefault(); focusLibSearch(); return; }
    if (meta && k === 'z' && !e.shiftKey) { e.preventDefault(); undoLayout(); return; }
    if (meta && (k === 'y' || (k === 'z' && e.shiftKey))) { e.preventDefault(); redoLayout(); return; }
    if (e.code === 'Space' && !e.repeat) { e.preventDefault(); prefs.tool = 'pan'; applyPrefs(); }
  });
  document.addEventListener('keyup', (e) => {
    if (e.code === 'Space') { prefs.tool = 'select'; applyPrefs(); }
  });

  const canvas = $('#canvas');
  if (canvas) {
    canvas.addEventListener('contextmenu', onCanvasMenu);
    canvas.addEventListener('wheel', (e) => {
      if (e.target.closest('.drawer,.rail,.toolbar,#canvasCenter')) return;
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      setZoom(S.canvas.zoom + (e.deltaY > 0 ? -0.08 : 0.08), e.clientX - rect.left, e.clientY - rect.top);
    }, { passive: false });
    canvas.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      // 窄屏是正常滚动列表：手势要留给浏览器滚页面，别抓成画布平移
      if (phoneFlow()) return;
      if (e.target.closest('.drawer,.rail,.toolbar,#canvasCenter,.ctx-menu')) return;
      const node = e.target.closest('.node');
      if (node && prefs.tool !== 'pan') { startNodeDrag(e, node); return; }
      closeCtx();
      startPan(e);
    });
  }
  document.addEventListener('click', (e) => {
    const node = e.target.closest('#nodes .node');
    if (node) {
      if (Date.now() < suppressClickUntil) return;
      openStage(node.dataset.stage);
      return;
    }
    closeCtx();
  });

  // 转屏 / 分屏会跨过 700px 这条线：画布和卡片流是两套交互，切换时要重排一次，
  // 否则从横屏转回竖屏会留着上一套的 transform，卡片挤在屏幕外。
  let lastPhone = phoneFlow();
  const onFlowChange = () => {
    const now = phoneFlow();
    if (now === lastPhone) return;
    lastPhone = now;
    S.canvas.panX = 0;
    S.canvas.panY = 0;
    if (now) S.canvas.zoom = 1;
    if (S.project) renderWork();
  };
  if (PHONE_MQ.addEventListener) PHONE_MQ.addEventListener('change', onFlowChange);
  window.addEventListener('orientationchange', () => setTimeout(onFlowChange, 150));
  window.addEventListener('resize', onFlowChange);
}


let _stateSeq = 0;

// 刚删掉的画布（pid → 时间戳）。删除请求和轮询请求是并发的：
// GET /api/state 可能在 rmtree 还没跑完时就把「这张画布还在」的旧列表带回来，
// 卡片于是刚消失又冒出来（用户会以为没删掉，再点一次就报错）。这里挡 30 秒。
const _delGone = new Map();
function _pruneGone() {
  const now = Date.now();
  for (const [k, t] of _delGone) if (now - t > 30000) _delGone.delete(k);
}

async function refreshState() {
  // 轮询 2 秒一发，服务慢的时候响应会乱序回来：先发的旧数据后到，
  // 就把刚改好的新数据盖回去了（改名后过两秒自己变回去）。只认最新一次请求。
  const seq = ++_stateSeq;
  const st = await api('/api/state');
  if (seq !== _stateSeq) return S.state;
  if (_delBusy.size || _delGone.size) {
    _pruneGone();
    st.projects = (st.projects || []).filter((p) => !_delBusy.has(p.id) && !_delGone.has(p.id));
  }
  S.state = st;
  renderPills();
  return st;
}

async function reloadProject() {
  const r = await api('/api/project/' + S.project.id);
  const prevTakes = S.takesSig;
  S.project = r.project;
  S.takesSig = takesSig(r.project);
  S.lastFetch = Date.now();
  if (!S.drawer) { renderWork(); return; }
  computeCounts();
  renderNodes();
  renderCenter();
  requestAnimationFrame(drawWires);
  if (S.stage === 'script') return;         // 打字区不重绘
  if (S.stage === 'fix' && prevTakes === S.takesSig) { renderInspector(); return; }
  renderDrawer();
}

function takesSig(p) {
  return (p.shots || []).map((s) => s.id + ':' + s.active_take + ':' + s.takes.length).join('|');
}

async function poll() {
  try {
    const st = await refreshState();
    if (!S.project) {
      // 启动页别每 2 秒整页重排：40 多张卡片的封面会闪、滚动会跳，
      // 正在改分类名的输入框也会被重绘冲掉。内容签名变了才重画。
      const sig = projSig();
      if (sig !== S.projSig && !document.querySelector('.pgrp-in')) {
        S.projSig = sig;
        renderBoot();
      }
    } else {
      const jobs = st.jobs || [];
      const sig = jobs.map((j) => j.id + j.status).join('|');
      const active = jobs.some((j) => j.status === 'running' || j.status === 'queued');
      if (S.drawer && S.stage === 'line' && paintStage()) { bindStage(); renderInspector(); }
      const changed = sig !== S.jobSig;
      const stale = Date.now() - S.lastFetch > (active ? 3500 : 9000);
      if (changed) { computeCounts(); renderNodes(); requestAnimationFrame(drawWires); }
      if (!S.editing && (changed || (stale && S.stage !== 'script'))) {
        await reloadProject();
      }
      S.jobSig = sig;
      // 跑完的同时刷新一次项目，确保 take 出现
      if (changed && jobs.some((j) => j.status === 'done')) await reloadProject();
    }
  } catch (e) { /* 服务重启时静默 */ }
  setTimeout(poll, S.project ? 2000 : 5000);
}

/* ───────────────────────────── 启动 ───────────────────────────── */
function bindLibGestures() {
  const grid = $('#libGrid');
  const drawer = $('#libDrawer');
  if (!grid) return;
  // 抽屉里统一挡掉浏览器长按菜单：手机上长按图片会弹「保存图片 / 在新标签打开」，
  // 挡住之后长按改弹我们自己的「这个素材怎么用」面板。
  if (drawer) drawer.addEventListener('contextmenu', (e) => e.preventDefault());
  grid.addEventListener('contextmenu', (e) => {
    const card = e.target.closest('.lib-item[data-rel]');
    if (!card) return;
    e.preventDefault();
    S.lpBlock = Date.now() + 400;
    assetSheet(card.dataset.rel);
  });
  let timer = null; let sx = 0; let sy = 0; let moved = false; let fired = false;
  const stop = () => { clearTimeout(timer); timer = null; };
  grid.addEventListener('touchstart', (e) => {
    const card = e.target.closest('.lib-item[data-rel]');
    if (!card || e.touches.length > 1) return;
    sx = e.touches[0].clientX; sy = e.touches[0].clientY; moved = false; fired = false;
    stop();
    timer = setTimeout(() => {
      if (moved) return;
      fired = true;
      S.lpBlock = Date.now() + 400;
      try { if (navigator.vibrate) navigator.vibrate(15); } catch (err) { /* 桌面端没有 */ }
      assetSheet(card.dataset.rel);
    }, 420);
  }, { passive: true });
  grid.addEventListener('touchmove', (e) => {
    if (!timer) return;
    const t = e.touches[0];
    if (Math.abs(t.clientX - sx) > 12 || Math.abs(t.clientY - sy) > 12) { moved = true; stop(); }
  }, { passive: true });
  // 长按触发后，抬手不要再生成本地 click：否则会点在新弹出的面板第一行上
  grid.addEventListener('touchend', (e) => {
    stop();
    if (fired) { e.preventDefault(); fired = false; }
  }, { passive: false });
  grid.addEventListener('touchcancel', () => { stop(); fired = false; });
}

function bindGlobal() {
  bindLibGestures();
  // 面板刚弹出 420ms 内的 click 一律吞掉（长按抬手 / 右键松手都会补一个）
  document.addEventListener('click', (e) => {
    if (!S.sheetOpenedAt || Date.now() - S.sheetOpenedAt > 420) return;
    if (e.target.closest('#genModal')) { e.preventDefault(); e.stopPropagation(); }
  }, true);
  $('#sheetClose')?.addEventListener('click', closePhoneSheet);
  $('#phoneSheet')?.addEventListener('click', (e) => { if (e.target.id === 'phoneSheet') closePhoneSheet(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closePhoneSheet(); });
  // 统一事件委托：只触发最内层那个 [data-act]，避免父容器重复响应
  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-act]');
    if (!el) return;
    e.preventDefault();
    e.stopPropagation();
    onAction(e, el);
  });
  document.addEventListener('focusin', (e) => {
    if (['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName)) S.editing = true;
  });
  document.addEventListener('focusout', (e) => {
    if (['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName)) {
      setTimeout(() => { S.editing = document.activeElement && ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName); }, 30);
    }
  });
  $('#newCanvas').addEventListener('click', () => createProject());
  bindProjTools();
  $('#bootLibIcon')?.addEventListener('click', () => openLibrary());
  $('#bootAdmin')?.addEventListener('click', openAdmin);
  $('#workAdmin')?.addEventListener('click', openAdmin);
  $('#bannerOpen')?.addEventListener('click', () => openLibrary());
  $('#bannerClose')?.addEventListener('click', () => $('#uBanner')?.remove());
  $('#navProjects')?.addEventListener('click', () => $('#projectSec')?.scrollIntoView({ behavior: 'smooth' }));
  $('#backBtn').addEventListener('click', () => {
    stopMedia();                       // 成片还在播就先掐掉声音，再回首页
    S.project = null; S.selShot = null; S.drawer = false;
    closeLibrary(); closeAssetModal();
    $('#work').classList.add('hidden'); $('#boot').classList.remove('hidden');
    location.hash = ''; renderBoot();
  });
  $('#projName').addEventListener('input', (e) => patchProject({ name: e.target.value }));
  window.addEventListener('hashchange', async () => {
    const m = location.hash.match(/p=([^&]+)(?:&s=(\w+))?/);
    if (!m) return;
    if (!S.project || S.project.id !== m[1]) return openProject(m[1], m[2]);
    if (m[2] && (!S.drawer || S.stage !== m[2])) return openStage(m[2]);
  });
  bindCanvasUI();
}

let bindLoginGate_bound = false;
let globalBound = false;

async function boot() {
  if (!bindLoginGate_bound) bindLoginGate();
  if (!globalBound) { bindGlobal(); globalBound = true; }
  const me = await authMe();
  if (!me) {
    showLoginGate();
    return;
  }
  applyMe(me);
  await refreshState();
  renderBoot();
  const m = location.hash.match(/p=([^&]+)(?:&s=(\w+))?/);
  if (m) await openProject(m[1], m[2]);
  poll();
  // ?phone=1 直接掀开扫码浮层（截图自检 / 快捷入口都用得着）
  if (new URLSearchParams(location.search).get('phone') === '1') setTimeout(openPhoneSheet, 250);
  // 布局自检：?debug=1 时把「谁把页面顶宽了」写进标题，方便无头浏览器取证
  if (location.search.includes('debug')) {
    setTimeout(() => {
      const over = [...document.querySelectorAll('body *')]
        .filter((el) => el.getBoundingClientRect().right > innerWidth + 1)
        .slice(0, 10)
        .map((el) => `${el.tagName}.${el.className || ''}@${Math.round(el.getBoundingClientRect().right)}`);
      document.title = `iw=${innerWidth} sw=${document.documentElement.scrollWidth} dpr=${devicePixelRatio} :: ${over.join(' | ')}`;
    }, 2200);
  }
}

// ---- 登录 / 注册 / 账号 ----
let ME = null;

async function authMe() {
  try {
    const r = await fetch('/api/me', { credentials: 'same-origin' });
    if (!r.ok) return null;
    const d = await r.json();
    if (d.ok === false) return null;
    ME = d;
    return d;
  } catch (e) {
    return null;
  }
}

/* 把账号信息刷到界面上：管理员多两个入口，头像显示账号前两个字 */
function applyMe(me) {
  if (me) ME = me;
  const adm = !!ME && ME.role === 'admin';
  ['#bootAdmin', '#workAdmin'].forEach((sel) => {
    const el = $(sel);
    if (el) el.hidden = !adm;
  });
  const label = (ME && ME.user ? String(ME.user).slice(0, 2) : 'H3').toUpperCase();
  ['#bootAcct', '#workAcct'].forEach((sel) => {
    const el = $(sel);
    if (!el) return;
    el.textContent = label;
    el.title = ME ? `当前账号：${ME.user}（${adm ? '管理员' : '普通用户'}）` : '账号设置';
  });
}

function showLoginGate(tab) {
  const gate = $('#loginGate');
  if (!gate) return;
  gate.hidden = false;
  switchAuthTab(tab || 'login');
  $('#loginUser')?.focus();
}

function switchAuthTab(tab) {
  $$('#authTabs button').forEach((b) => b.classList.toggle('on', b.dataset.authtab === tab));
  $$('#loginForm .auth-pane').forEach((p) => { p.hidden = p.dataset.pane !== tab; });
  const err = $('#loginErr');
  if (err) { err.textContent = ''; err.style.color = ''; }
}

function bindLoginGate() {
  $('#authTabs')?.addEventListener('click', (e) => {
    const b = e.target.closest('[data-authtab]');
    if (b) switchAuthTab(b.dataset.authtab);
  });
  $('#loginForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const err = $('#loginErr');
    err.textContent = '';
    err.style.color = '';
    const regMode = !$('#loginForm .auth-pane[data-pane="reg"]').hidden;
    try {
      if (regMode) {
        const u = $('#regUser').value.trim();
        const p1 = $('#regPass').value, p2 = $('#regPass2').value;
        if (p1 !== p2) { err.textContent = '两次输入的密码不一致'; return; }
        const r = await api('/api/register', {
          method: 'POST', body: { user: u, password: p1, note: $('#regNote').value.trim() },
        });
        err.style.color = 'var(--ok)';
        err.textContent = r.message || '已提交，等管理员审核';
        ['regUser', 'regPass', 'regPass2', 'regNote'].forEach((id) => { $('#' + id).value = ''; });
        setTimeout(() => switchAuthTab('login'), 1600);
        return;
      }
      const r = await api('/api/login', {
        method: 'POST',
        body: { user: $('#loginUser').value.trim(), password: $('#loginPass').value },
      });
      $('#loginPass').value = '';
      $('#loginGate').hidden = true;
      applyMe({ ...(ME || {}), user: r.user, role: r.role, quota: r.quota, left: r.left });
      await boot();
    } catch (ex) {
      err.textContent = ex.message || '登录失败';
    }
  });
  $('#adminClose')?.addEventListener('click', closeAdmin);
  $('#adminModal')?.addEventListener('click', (e) => { if (e.target.id === 'adminModal') closeAdmin(); });
  $('#acctClose')?.addEventListener('click', () => { $('#acctModal').hidden = true; });
  $('#acctSave')?.addEventListener('click', async () => {
    const msg = $('#acctMsg');
    const n1 = $('#acctNew').value, n2 = $('#acctNew2').value;
    msg.style.color = '';
    if (n1 !== n2) { msg.textContent = '两次输入的新密码不一致'; return; }
    try {
      await api('/api/password', { method: 'POST', body: { old: $('#acctOld').value, new: n1 } });
      msg.textContent = '密码已更新';
      ['acctOld', 'acctNew', 'acctNew2'].forEach((id) => { $('#' + id).value = ''; });
    } catch (ex) {
      msg.style.color = 'var(--danger)';
      msg.textContent = ex.message || '修改失败';
    }
  });
  $('#acctKeyCopy')?.addEventListener('click', async () => {
    const key = (ME && ME.apikey) || '';
    if (!key) return toast('还没有 Key，刷新页面再试', true);
    try {
      await navigator.clipboard.writeText(key);
      toast('API Key 已复制');
    } catch (e) {
      const el = $('#acctKey');
      const r = document.createRange(); r.selectNodeContents(el);
      const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r);
      toast('已选中，按 Ctrl+C 复制');
    }
  });
  $('#acctLogout')?.addEventListener('click', async () => {
    try { await api('/api/logout', { method: 'POST', body: {} }); } catch (e) {}
    location.href = '/';
  });
  const openAcct = () => {
    $('#acctModal').hidden = false;
    $('#acctMsg').textContent = '';
    const keyEl = $('#acctKey');
    if (keyEl) keyEl.textContent = (ME && ME.apikey) || '（未生成，重新登录后再看）';
    const who = $('#acctUser');
    if (who) {
      const left = ME && ME.quota >= 0 ? ` · 剩余 ${ME.left}/${ME.quota} 次` : (ME && ME.quota < 0 ? ' · 生成次数不限' : '');
      who.textContent = (ME ? ME.user : '—') + (ME && ME.role === 'admin' ? '（管理员）' : '') + left;
    }
  };
  $('#bootAcct')?.addEventListener('click', openAcct);
  $('#workAcct')?.addEventListener('click', openAcct);
}

boot();
