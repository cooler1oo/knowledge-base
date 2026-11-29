"""两个极简页面：登录页、首页。

不引前端框架、不引构建步骤，一个文件里内联样式。首页的提交框是 R4 的
「最小可用入口」——能在手机上粘一条进来就算达标，真正的取用界面在后续轮次。
"""

from __future__ import annotations

import html
import json
from collections.abc import Sequence

from kb.store.items import ItemSummary

from ..media import config

_ALERT_LEVEL_LABEL = {"crit": "严重", "warn": "警告", "info": "信息"}

#: 前端本地预检的字节上限与 `kb/media/config.UPLOAD_MAX_BYTES` 同值。
#:
#: ## 为什么前端也要判一次
#:
#: 后端在超限时会立刻回 413 并关闭连接，部分浏览器在这种情况下把「响应读不到」
#: 表现为**网络错误**而不是 413——文案就丢了，用户看到的是「保存失败」。
#: 本地预检让 99% 的超限在发请求之前就被拦下，后端 413 是兜底。
#:
#: 这个数**从 config 取**而不是在前端再写一遍：两处各写一次必然漂移，
#: 而漂移后的表现是「前端说要 20 MB 后端只收 16 MB」。
UPLOAD_MAX_BYTES = config.UPLOAD_MAX_BYTES

#: 上面那个数**给人看的**形式（MB）。`413` 的文案从这里拼，不写死 16：
#: 文案里出现一个与 `UPLOAD_MAX_BYTES` 无关的数字，是「改了口径忘了改文案」
#: 的唯一入口，而那种漂移**没有任何东西会报错**（用户看到的是「上限 16 MB」，
#: 实际只收 8 MB，他会一直压不到能传为止）。
UPLOAD_MAX_MB = UPLOAD_MAX_BYTES // (1024 * 1024)

#: 文件族的本地预检上限（M1-04）。与图片那一份同样不写死数字：两处各写一次
#: 必然漂移，而漂移后的表现是「提示 64 MB，实际只收 32 MB」——没有任何检查
#: 会报错。前端的预检只是拦住 99% 的超限（后端 413 会立刻关连接，部分浏览器
#: 把那一幕报成「网络错误」，中文文案就丢了），**判据仍在后端**。
UPLOAD_FILE_MAX_BYTES = config.UPLOAD_FILE_MAX_BYTES
UPLOAD_FILE_MAX_MB = UPLOAD_FILE_MAX_BYTES // (1024 * 1024)

#: `accept` 的取值。**图片 mime + 文件扩展名混写**，理由：
#: Windows 与安卓的文件选择器对 OOXML 的 mime 识别不统一（`.docx` 有时报
#: `application/octet-stream`、有时报空），只写 mime 会让用户在选择器里
#: **看不到自己的 docx**，误以为「这个库不支持 Word」。
#: `accept` 只是选择器的过滤提示，**不是判据**——服务端不看它（族由字节判）。
UPLOAD_ACCEPT = (
    "image/png,image/jpeg,image/gif,image/webp,image/avif,"
    ".pdf,.doc,.docx,.xls,.xlsx,.zip"
)

#: 上传失败的文案（M1-03 起）。**按「族 → 状态码」两级**。
#:
#: 三条约束（M1-03 定下的，一条没变）：
#:
#: 1. **不出现状态码**：用户非技术背景（AGENTS.md §2），「HTTP 413」对他不是
#:    一句话。文案只说他该做什么。
#: 2. **放在 Python 里而不是 JS 里**：`tests/test_pages_upload.py` 要逐条断言
#:    「每类失败都有中文文案、都不含状态码」，而 JS 字符串在 Python 用例里
#:    只能靠正则捞。放这里一张 dict 就够，还能被直接 import。
#: 3. **每条对应一个不同的下一步动作**：413 压缩/换文件、415 换格式、
#:    400 重传一次、507 清回收站、401 重新登录。合并文案等于让用户无从下手。
#:
#: ## 为什么是嵌套 dict 而不是 `(族, 状态码)` 元组做键
#:
#: 这张表会被 `json.dumps` 塞进首页的 JS（`KB_UPLOAD_ERRORS`），而
#: `json.dumps` 的键只能是 str/int/float/bool/None——元组做键在 `json.dumps`
#: 那一刻抛 `TypeError`，而抛点在页面渲染里，表现是「首页 500」。
#: 两级之后外层键是 `"image"` / `"file"` / `"any"`（str），内层是状态码（int），
#: 两者 json 都接受。前端取值：先按族取，取不到再按 `any` 取。
#:
#: 族由客户端的 `file.type` 选（**只用来选文案**，选错最坏结果是一句措辞
#: 不对的提示——服务端按字节判族）。
UPLOAD_ERRORS: dict[str, dict[int, str]] = {
    "image": {
        413: f"这张图太大了（上限 {UPLOAD_MAX_MB} MB）",
        415: "这个格式存不了，只支持 PNG / JPEG / GIF / WebP / AVIF",
        400: "这张图打不开，可能已经损坏",
    },
    "file": {
        413: f"这个文件太大了（上限 {UPLOAD_FILE_MAX_MB} MB），压缩一下或拆开再传",
        415: (
            "这个文件存不了：只收 PDF、Word（.doc/.docx）、"
            "Excel（.xls/.xlsx）和 zip 压缩包"
        ),
        400: "这个文件打不开，可能没传完，重新传一次",
    },
    "any": {
        507: "平板空间不够了，先清一下回收站",
        401: "登录过期了，正在跳回登录页",
        500: "保存失败，请再试一次",
    },
}

#: 兜底文案。网络错误与未列出的状态码都落到它。
UPLOAD_ERROR_FALLBACK = "保存失败，请再试一次"

#: 一次粘贴/一次拖拽最多处理几张。超出部分忽略并提示。
#:
#: 设计 §10 第 4 条：PRD 未规定这个数，`MAX_IMAGES_PER_ITEM=20` 是「一条内容的
#: 图片数」上限、与「一次粘几张」不是同一个数，本轮借用 20。**只在前端生效**：
#: 一个请求一张图，后端不知道「这一批」有几张。
UPLOAD_MAX_FILES = 20


#: 首页红色横幅（E-23 T04）。**无渠道降级方案的唯一可见入口**。
#:
#: 为什么必须有它：用户可能不配 SMTP（不想申请授权码、或不记得密码）。
#: 若代码里「没有渠道 = 不告警」，那么这个功能在没配渠道时等于不存在，
#: 而用户以为它装好了——最坏的一种「看起来有其实没有」（与 E-24 §3.1 那个
#: 0 字节 dump 同类）。所以告警必须在**打开的网页上**看得见：
#: 非技术用户不会去 `curl` 一个接口。
#:
#: 样式约束三条：
#: 1. `kb-alert-banner` 这个类名被 T04 判据 9 的 `grep -c` 依赖，**不要改**。
#: 2. 用 `role="alert"`：屏幕阅读器会立刻朗读，而这正是「严重故障」该有的
#:    打断级别。
#: 3. 放在 `<h1>` **之上**：横幅是这一页最重要的信息，用户不必滚动就看到。
_ALERT_BANNER_STYLE = """
  .kb-alert-banner {
    display: block; margin: 0 0 18px; padding: 12px 14px; border-radius: 10px;
    background: #fdeaea; border: 1px solid #f5c2be; color: #a32217;
    font-size: 14px; line-height: 1.5;
  }
  .kb-alert-banner b { font-size: 15px; }
  .kb-alert-banner a { color: #a32217; }
  @media (prefers-color-scheme: dark) {
    .kb-alert-banner { background: #3a1c1a; border-color: #6b2b26;
                       color: #f2887d; }
    .kb-alert-banner a { color: #f2887d; }
  }
"""

_BASE_STYLE = (
    """
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center;
    justify-content: center; padding: 24px;
    font: 16px/1.6 -apple-system, "Segoe UI", "Noto Sans SC", sans-serif;
    background: #f6f6f7; color: #1c1c1e;
  }
  @media (prefers-color-scheme: dark) {
    body { background: #131315; color: #ececee; }
    .card { background: #1d1d20 !important; border-color: #2c2c31 !important; }
    input { background: #131315 !important; color: #ececee !important;
            border-color: #3a3a40 !important; }
    .muted { color: #9a9aa2 !important; }
    .row { border-color: #2c2c31 !important; }
  }
  .card {
    width: 100%; max-width: 420px; background: #fff; padding: 28px;
    border: 1px solid #e4e4e7; border-radius: 14px;
  }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .muted { color: #6b6b73; font-size: 13px; margin: 0 0 20px; }
  label { display: block; font-size: 13px; margin: 14px 0 6px; }
  input {
    width: 100%; padding: 11px 12px; font-size: 16px; border-radius: 9px;
    border: 1px solid #d7d7dc; background: #fff;
  }
  button {
    width: 100%; margin-top: 20px; padding: 12px; font-size: 16px;
    border: 0; border-radius: 9px; background: #2f6fed; color: #fff;
    font-weight: 600;
  }
  button:disabled { opacity: .6; }
  .err { color: #d93025; font-size: 13px; margin-top: 12px; min-height: 18px; }
  .row { display: flex; justify-content: space-between; gap: 12px;
         padding: 9px 0; border-bottom: 1px solid #eee; font-size: 14px; }
  .row:last-child { border-bottom: 0; }
  code { font-size: 13px; }
  textarea {
    width: 100%; padding: 11px 12px; font-size: 16px; border-radius: 9px;
    border: 1px solid #d7d7dc; background: #fff; resize: vertical;
    font-family: inherit; line-height: 1.5;
  }
  .composer { margin: 0 0 22px; }
  .composer button { margin-top: 10px; }
  /* 拖拽高亮：不给反馈的话用户不知道「松手会不会生效」 */
  .composer.dragging {
    outline: 2px dashed #2f6fed; outline-offset: 6px; border-radius: 10px;
  }
  .kb-pick {
    width: auto; margin-top: 10px; padding: 9px 16px; font-size: 14px;
    background: #eef1f6; color: #41506b;
  }
  /* 本地预览：本轮列表里没有缩略图（M7-01 的卡片网格才有），
     没有它用户粘完只看到一条「未命名」，无法确认图真进去了 */
  .kb-preview { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .kb-preview img {
    height: 64px; width: auto; border-radius: 6px; border: 1px solid #e4e4e7;
  }
  .item { align-items: center; }
  .item-main { min-width: 0; }
  .item-title {
    font-size: 15px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .item-meta { font-size: 12px; margin-top: 2px; }
  .badge {
    flex: 0 0 auto; font-size: 12px; padding: 3px 9px; border-radius: 999px;
    background: #eef1f6; color: #41506b; white-space: nowrap;
  }
  .badge.done { background: #e6f4ea; color: #1e6b36; }
  .badge.fail { background: #fdeaea; color: #a32217; }
  .badge.idle { background: transparent; color: #8a8a92; }
  @media (prefers-color-scheme: dark) {
    textarea { background: #131315 !important; color: #ececee !important;
               border-color: #3a3a40 !important; }
    .badge { background: #26262c; color: #b9c2d4; }
    .badge.done { background: #16351f; color: #7fd39a; }
    .badge.fail { background: #3a1c1a; color: #f2887d; }
    .badge.idle { background: transparent; color: #8a8a92; }
  }
"""
    + _ALERT_BANNER_STYLE
)

_LOGIN_BODY = """  <div class="card">
    <h1>个人知识库</h1>
    <p class="muted">单人自用 · 登录后即可存取</p>
    <form id="f">
      <label for="u">账号</label>
      <input id="u" name="username" autocomplete="username" autocapitalize="off" required>
      <label for="p">密码</label>
      <input id="p" name="password" type="password" autocomplete="current-password" required>
      <button id="b" type="submit">登录</button>
      <div class="err" id="e"></div>
    </form>
  </div>
  <script>
    const f = document.getElementById('f');
    const e = document.getElementById('e');
    const b = document.getElementById('b');
    f.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      e.textContent = ''; b.disabled = true; b.textContent = '登录中…';
      try {
        const r = await fetch('/api/auth/login', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            username: document.getElementById('u').value,
            password: document.getElementById('p').value,
          }),
        });
        if (r.ok) { location.replace('/'); return; }
        const data = await r.json().catch(() => ({}));
        e.textContent = data.error || ('登录失败（HTTP ' + r.status + '）');
      } catch (err) {
        e.textContent = '网络错误：' + err;
      }
      b.disabled = false; b.textContent = '登录';
    });
  </script>
"""


def login_page(bootstrap: bool = False, error: str = "") -> str:
    """`bootstrap=True` 表示库里还没有账号，这一页同时承担「创建账号」。

    不在这里替用户预置密码：首账号只允许建一次（之后永久 410），
    密码由使用者在手机上自己设，忘了他自己知道该改哪。
    """
    body = _LOGIN_BODY
    if bootstrap:
        body = (
            body.replace("<h1>个人知识库</h1>", "<h1>首次使用 · 创建账号</h1>")
            .replace(
                "单人自用 · 登录后即可存取",
                "这个库只有你自己用，账号只建一次。密码请记牢——忘了只能改数据库",
            )
            .replace("/api/auth/login", "/api/auth/bootstrap")
            .replace(">登录</button>", ">创建账号</button>")
            .replace("b.textContent = '登录中…'", "b.textContent = '创建中…'")
            .replace("b.textContent = '登录'", "b.textContent = '创建账号'")
        )
    if error:
        body = body.replace(
            '<div class="err" id="e"></div>',
            f'<div class="err" id="e">{html.escape(error)}</div>',
        )
    return f"<!doctype html><html lang=zh-CN><head><meta charset=utf-8>\
<meta name=viewport content='width=device-width,initial-scale=1'>\
<title>登录 · 个人知识库</title><style>{_BASE_STYLE}</style></head>\
<body>{body}</body></html>"


def home_page(
    username: str, health: dict[str, object], recent: Sequence[ItemSummary] = ()
) -> str:
    rows = "".join(
        f'<div class="row"><span>{html.escape(label)}</span>'
        f"<code>{html.escape(_fmt(health.get(key)))}</code></div>"
        for key, label in (
            ("ok", "整体"),
            ("dbOk", "数据库"),
            ("meiliOk", "搜索 (Meilisearch)"),
            ("workerOk", "后台 worker"),
            ("diskFreeGb", "剩余空间 (GB)"),
            ("workerHeartbeatAt", "worker 心跳"),
            # E-23：告警摘要。与 `/api/health` 的字段同名，方便对照。
            ("alertsOpen", "未恢复告警"),
            ("alertsWorst", "最严重级别"),
        )
    )
    items_html = (
        "".join(_item_row(item) for item in recent)
        if recent
        else '<p class="muted">还没有内容，上面粘一条试试。</p>'
    )
    payload = html.escape(json.dumps(health, ensure_ascii=False, indent=2))
    banner = alert_banner(health)
    return f"""<!doctype html><html lang=zh-CN><head><meta charset=utf-8>
<meta name=viewport content='width=device-width,initial-scale=1'>
<title>个人知识库</title><style>{_BASE_STYLE}</style></head>
<body><div class="card">
  {banner}
  <h1>你好，{html.escape(username)}</h1>
  <p class="muted">粘一条链接、一段文字、一张截图或一个文件进来，先存下，后台慢慢处理。</p>
  <form class="composer" id="composer">
    <textarea id="q" rows="2" placeholder="粘贴链接、一段文字，或直接把截图粘进来；也可以拖一张图或一个文件到这里"></textarea>
    <button id="save" type="submit">存起来</button>
    <button id="kb-pick" type="button">选文件</button>
    <input id="kb-file" type="file" accept="{UPLOAD_ACCEPT}" multiple hidden>
    <div class="muted" style="margin:8px 0 0">支持图片（PNG / JPEG / GIF / WebP / AVIF）、PDF、Word、Excel、zip 压缩包；也可以点「选文件」挑一个</div>
    <div class="kb-preview" id="kb-preview"></div>
    <div class="err" id="ce"></div>
  </form>
  <p class="muted">最近存进来的（{len(recent)} 条）</p>
  {items_html}
  <details style="margin-top:18px"><summary class="muted">健康检查</summary>
    {rows}
    <pre style="overflow:auto;font-size:12px">{payload}</pre></details>
  <button id="out" type="button">退出登录</button>
</div>
<script>
  const form = document.getElementById('composer');
  const box = document.getElementById('q');
  const btn = document.getElementById('save');
  const err = document.getElementById('ce');
  form.addEventListener('submit', async (ev) => {{
    ev.preventDefault();
    const text = box.value.trim();
    err.textContent = '';
    if (!text) {{ err.textContent = '先粘点东西进来'; return; }}
    // 含链接就按「存链接」发，链接之外的原文一并带上当分享文案；
    // 不含链接就按「存一段文字」发。
    const found = text.match(/https?:\\/\\/\\S+/);
    const body = found ? {{url: found[0], raw_text: text}} : {{text: text}};
    btn.disabled = true; btn.textContent = '存中…';
    try {{
      const r = await fetch('/api/items', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(body),
      }});
      const data = await r.json().catch(() => ({{}}));
      if (r.ok) {{ location.reload(); return; }}
      err.textContent = data.error || ('保存失败（HTTP ' + r.status + '）');
    }} catch (e) {{
      err.textContent = '网络错误：' + e;
    }}
    btn.disabled = false; btn.textContent = '存起来';
  }});
  document.getElementById('out').addEventListener('click', async () => {{
    await fetch('/api/auth/logout', {{method: 'POST'}});
    location.replace('/login');
  }});

  // ── 上传（M1-03 图片 + M1-04 文件）：粘贴 / 拖拽 / 点选共用一个 uploadOne ──
  //
  // 三个入口的差别只有一个：「怎么拿到 File」。
  //   粘贴  e.clipboardData.items 里 kind==='file' 且 type 以 image/ 开头的项
  //   拖拽  e.dataTransfer.files（图片与文件都能拖进来）
  //   点选  input.files（accept 是混写，见下方常量）
  const picker = document.getElementById('kb-file');
  const preview = document.getElementById('kb-preview');
  const KB_UPLOAD_ERRORS = {json.dumps(UPLOAD_ERRORS, ensure_ascii=False)};
  const KB_UPLOAD_FALLBACK = {json.dumps(UPLOAD_ERROR_FALLBACK, ensure_ascii=False)};
  const KB_UPLOAD_MAX_BYTES = {UPLOAD_MAX_BYTES};
  const KB_UPLOAD_MAX_FILE_BYTES = {UPLOAD_FILE_MAX_BYTES};
  const KB_UPLOAD_MAX_FILES = {UPLOAD_MAX_FILES};

  // 族**只用来选文案与本地预检的上限**，不用来选分支——服务端按内容判族
  // （前端 `file.type` 由浏览器按扩展名映射给出，`.doc` 常常是空串）。
  // 猜错的后果是「用文件的上限预检一个图片」，即放宽而不是收紧，
  // 最坏是多传一个会被后端 413 的请求。
  function familyOf(file) {{
    return (file.type && file.type.indexOf('image/') === 0) ? 'image' : 'file';
  }}

  function limitOf(family) {{
    return family === 'image' ? KB_UPLOAD_MAX_BYTES : KB_UPLOAD_MAX_FILE_BYTES;
  }}

  // 两级取值：先按族，取不到再按 any（507 / 401 / 500 两族共用）。
  function errTextFor(family, status) {{
    const byFamily = KB_UPLOAD_ERRORS[family] || {{}};
    const byAny = KB_UPLOAD_ERRORS.any || {{}};
    return byFamily[status] || byAny[status] || '';
  }}

  function previewOf(file) {{
    // 只给图片做预览：`URL.createObjectURL` 一个 PDF 之后 <img> 是空的，
    // 用户会以为文件没进去。
    if (familyOf(file) !== 'image') return;
    const img = document.createElement('img');
    img.src = URL.createObjectURL(file);
    img.alt = '待上传的图片';
    preview.appendChild(img);
  }}

  async function uploadOne(file, sendName, label) {{
    // 本地预检先拦一道：后端回 413 会立刻关连接，部分浏览器把那一幕报成
    // 「网络错误」，于是中文文案丢了、用户看到的是「保存失败」。
    const family = familyOf(file);
    if (file.size > limitOf(family)) {{
      err.textContent = errTextFor(family, 413); return false;
    }}
    // 只有拖拽与点选传 filename：剪贴板里的 File.name 是 image.png 这类
    // 占位名，写进标题等于每条都叫同一个名字。
    const query = (sendName && file.name)
      ? '?filename=' + encodeURIComponent(file.name) : '';
    btn.textContent = label;
    let r;
    try {{
      r = await fetch('/api/items/upload' + query, {{
        method: 'POST',
        // 头只作提示：落库的 mime 由服务端判定（图片走解码，文件走魔数）
        headers: {{'Content-Type': file.type || 'application/octet-stream'}},
        body: file,
      }});
    }} catch (e) {{
      err.textContent = KB_UPLOAD_FALLBACK; return false;
    }}
    if (r.ok) return true;
    if (r.status === 401) {{
      err.textContent = errTextFor(family, 401);
      location.replace('/login');
      return false;
    }}
    const data = await r.json().catch(() => ({{}}));
    err.textContent = errTextFor(family, r.status)
      || (data && data.error) || KB_UPLOAD_FALLBACK;
    return false;
  }}

  async function uploadAll(files, sendName) {{
    const all = Array.prototype.slice.call(files || []);
    if (!all.length) return;
    const picked = all.slice(0, KB_UPLOAD_MAX_FILES);
    err.textContent = all.length > KB_UPLOAD_MAX_FILES
      ? '一次最多 ' + KB_UPLOAD_MAX_FILES + ' 个，已忽略后面的' : '';
    picked.forEach(previewOf);
    btn.disabled = true; btn.textContent = '存…';
    // 串行逐个发：一个请求只能装一个 blob，而串行 3 个、每个不到 1 秒，
    // 用户等得住；失败只影响那一个。
    //
    // **进度里要带计数**：文件比图大得多，串行三个 64 MB 在局域网外要几十秒，
    // 只有一个「存…」的话用户会以为卡死。
    for (let i = 0; i < picked.length; i += 1) {{
      const label = '存第 ' + (i + 1) + ' 个（共 ' + picked.length + ' 个）…';
      const ok = await uploadOne(picked[i], sendName, label);
      if (!ok) {{ btn.disabled = false; btn.textContent = '存起来'; return; }}
    }}
    location.reload();
  }}

  function imageFilesFrom(ev) {{
    const data = ev.clipboardData;
    const items = (data && data.items) || [];
    const files = [];
    for (let i = 0; i < items.length; i += 1) {{
      const item = items[i];
      if (item.kind === 'file' && item.type && item.type.indexOf('image/') === 0) {{
        const file = item.getAsFile();
        if (file) files.push(file);
      }}
    }}
    return files;
  }}

  box.addEventListener('paste', (ev) => {{
    const files = imageFilesFrom(ev);
    // **只在真的拿到图片文件时才 preventDefault。**
    // 粘纯文字或链接时一个字都不碰剪贴板的内容（不 getData、不 setData、
    // 不 clearData），也不 preventDefault——M1-01 的「粘链接/一段文字」行为
    // 必须原样保留。判断「有没有图」只能读 .items，这是唯一的途径。
    if (files.length) {{
      ev.preventDefault();
      uploadAll(files, false);
    }}
  }});

  form.addEventListener('dragover', (ev) => {{
    ev.preventDefault();
    form.classList.add('dragging');
  }});
  form.addEventListener('dragleave', () => form.classList.remove('dragging'));
  form.addEventListener('drop', (ev) => {{
    ev.preventDefault();
    form.classList.remove('dragging');
    uploadAll(ev.dataTransfer ? ev.dataTransfer.files : [], true);
  }});

  document.getElementById('kb-pick').addEventListener('click', () => picker.click());
  picker.addEventListener('change', () => uploadAll(picker.files, true));
</script>
</body></html>"""


def alert_banner(health: dict[str, object]) -> str:
    """首页红色横幅：未恢复告警数 + 最严重级别。没有未恢复告警时返回空串。

    **这是无渠道降级方案唯一对人可见的入口**（无渠道时邮件不会来，
    用户能看到的只有这个红条与 `GET /api/alerts`）。所以它在 `home_page` 里
    紧跟 `<h1>` 之前，不在 `<details>` 折叠区里。

    ## 用 `alertsOpen` / `alertsWorst` 而不是重新查库

    `health.check()` 已经把这两个值算好了（同一次请求里一次查询）。
    `pages.py` 不 import `kb.store`（它只做字符串拼装），
    从 `health` dict 里取是唯一的路径——这也保证了「网页上的数字」与
    「`/api/health` 的数字」永远是同一个。

    ## 措辞

    `alertsWorst` 是级别字符串（`crit` / `warn`），映射成中文
    ——用户非技术背景（AGENTS.md §2），`crit` 对他不是一个词。
    未知级别原样显示而不隐藏：宁可让人看到一个没见过的词，也不要静默吞掉
    一条告警。
    """
    raw_open = health.get("alertsOpen")
    if not isinstance(raw_open, int) or raw_open <= 0:
        return ""
    raw_worst = health.get("alertsWorst")
    level = str(raw_worst) if raw_worst is not None else "warn"
    label = _ALERT_LEVEL_LABEL.get(level, level)
    return (
        '<div class="kb-alert-banner" role="alert">'
        f"<b>有 {raw_open} 条未恢复的告警（最严重：{html.escape(label)}）</b><br>"
        f"故障还没修好之前，同一条不会再重复打扰。"
        f'查看历史：<a href="/api/alerts">/api/alerts</a>'
        "</div>"
    )


_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "pending": ("待处理", "wait"),
    "running": ("处理中", "busy"),
    "done": ("已完成", "done"),
    "failed": ("失败", "fail"),
    "none": ("—", "idle"),
}

#: 列表副标题的回落文案（按 `items.kind`）。
#:
#: `_item_row` 原来写的是 `item.source_domain or "纯文字"`，而图片与文件条目的
#: `source_domain` 是空串——于是**一张图在列表里显示成「纯文字」**，那是错的
#: （M1-03 交付时就存在，本轮顺带修掉）。文件条目更是必须显示「文件」：
#: 它是用户在列表里唯一能看到的类型线索之一（另一个是标题里的扩展名）。
#:
#: 不登记 `link` / `note` 等：它们的副标题是域名或「纯文字」，仍然落在兜底里。
_KIND_FALLBACK = {"file": "文件", "image": "图片"}


def _item_row(item: ItemSummary) -> str:
    label, css = _STATUS_LABELS.get(item.status, ("—", "idle"))
    title = item.title or "未命名"
    # 副标题：有域名就显示域名；否则按 kind 回落（图片/文件），再否则「纯文字」。
    meta = item.source_domain or _KIND_FALLBACK.get(item.kind, "纯文字")
    return (
        '<div class="row item">'
        f'<div class="item-main"><div class="item-title">{html.escape(title)}</div>'
        f'<div class="item-meta muted">{html.escape(meta)}</div></div>'
        f'<span class="badge {css}">{label}</span></div>'
    )


def _fmt(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "正常" if value else "异常"
    return str(value)
