"""两个极简页面：登录页、首页。

不引前端框架、不引构建步骤，一个文件里内联样式。首页的提交框是 R4 的
「最小可用入口」——能在手机上粘一条进来就算达标，真正的取用界面在后续轮次。
"""

from __future__ import annotations

import html
import json
from collections.abc import Sequence

from kb import failure
from kb.store import jobs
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


#: 抓取失败的文案表（M2-10 T05）。**与 `UPLOAD_ERRORS` 同文件、同构**：一张
#: dict、按代号取值、每条对应一个不同的下一步动作（M1-03 定下的口径）。
#:
#: 三条约束与上传那张表完全一致：
#:
#: 1. **不出现状态码、英文异常类名、URL、`Cookie`**。用户非技术背景
#:    （AGENTS.md §2），「HTTP 404」对他不是一句话；而原始串里带完整 URL
#:    与英文类名（`router.py` 的 `f"{type(exc).__name__}: {exc}"`）。
#: 2. **放 Python 不放 JS**：`tests/test_pages_failure.py` 要逐条断言「九句互不
#:    相同、都是中文、都不含状态码」，而 JS 字符串在 Python 用例里只能靠正则捞。
#: 3. **每句对应一个不同的动作**：`gone` 放弃、`busy` 等一会儿、`denied` 换时间
#:    再试、`net` 查网络——合并文案等于让用户无从下手。
#:
#: 文案原文照 PRD §3.1 **逐字抄，一个字不改**。
FETCH_FAILURES: dict[str, str] = {
    "net": "没能连上对方网站（网络不通或太慢）",
    "gone": "对方网站上这条已经没有了",
    "denied": "对方网站不让抓，可能要登录或过验证",
    "busy": "对方网站现在忙不过来",
    "no_text": "这条里没有能读的文字（视频没字幕，或页面是空壳）",
    "parse": "这条的内容认不出来（页面结构不认识，或这种内容还支持不了）",
    "toolarge": "这个页面太大，抓不下来",
    "disk": "平板空间不够了，先清一下回收站",
    "other": "这条没抓成功",
}

#: 不可重试那一类的固定说明。四类（`gone` / `no_text` / `parse` / `toolarge`）
#: 共用一句：原因句已经把「为什么」说清了，这句只说「所以别点了」。
FETCH_NO_RETRY_HINT = "这条不用再试了"

#: 「删掉」按钮的 `confirm` 文案。**必须说清「能找回来」**：不说的话用户会以为
#: 这一步不可逆，于是不敢点——而他真正想做的就是让这条消失。
FETCH_DELETE_CONFIRM = "删掉这一条？删了可以在回收站找回来"

#: 行内错误位的两句文案。与服务端 409 的文案分开：409 那句是「这条没有抓取失败，
#: 不用重试」（服务端说的），这两句是「我们自己没连上」（前端说的）。
FETCH_RETRY_FAILED = "重试没成功，过一会儿再点一次"
FETCH_DELETE_FAILED = "删不掉，过一会儿再试一次"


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
  /* ── 抓取失败的原因句与动作（M2-10）─────────────────────────
     三个类名都带 `kb-fail-` 前缀，**刻意与首页红条那一套完全分开**：
     红条的类名与它的无障碍角色名是 E-23 判据 9 的 grep 依赖，本轮一个字符
     都不碰。一条链接 404 让首页亮红条，用户会以为系统坏了。
     （因此这里连注释里都不写那两个名字——CSS 会原样进 HTML。） */
  .kb-fail {
    font-size: 12px; line-height: 1.5; margin-top: 4px;
    color: #a32217; word-break: break-word;
  }
  .kb-fail-actions {
    display: flex; align-items: center; justify-content: flex-end;
    gap: 10px; margin-top: 6px;
  }
  /* 「已经自动试过 N 次」/「这条不用再试了」——灰小字。
     与按钮同一行，`margin-right: auto` 把它推到左边、按钮独占右侧。 */
  .kb-fail-actions .kb-fail-hint {
    margin-right: auto; font-size: 12px; color: #8a8a92;
  }
  /* 32px 高：US-5「手机上好点」。宽自动（不铺满整行），
     与 `.kb-pick` 同一手法——它是一行里的次级动作，不是主提交键。 */
  .kb-fail-btn {
    width: auto; min-height: 32px; margin-top: 0; padding: 6px 14px;
    font-size: 13px; font-weight: 500; border-radius: 8px;
    background: #eef1f6; color: #41506b;
  }
  /* 行内错误位：每一条内容有自己的位置。
     不用 `#ce`——那是上传的提示位，一页只有一处，两个来源会串味。 */
  .kb-item-err { font-size: 12px; color: #d93025; margin-top: 4px; min-height: 0; }
  .kb-item-err[hidden] { display: none; }
  /* ── 整页快照的入口（M2-08）────────────────────────────────
     `min-height: 44px` 与 `.kb-fail-btn` 的 32px 不同，理由是 PRD §6.2 写的是
     「点击区高度不小于 44 px 级」，而 44px 是安卓与 WCAG 建议的最小触摸目标。
     两者冲突时按用户手指的需求取大的那个；视觉上由 12px 字号 + 上下 padding
     压住，不会让这一行明显变高。
     `word-break: break-word` 是给长标题的：这一行只有「保存时的原样」五个字，
     留着是为了将来加字数时不会撑破布局。 */
  .kb-snap {
    display: inline-flex; align-items: center; min-height: 44px;
    font-size: 12px; color: #2f6fed; text-decoration: underline;
    padding: 4px 0; word-break: break-word;
  }
  @media (prefers-color-scheme: dark) {
    .kb-fail { color: #f2887d; }
    .kb-fail-btn { background: #26262c; color: #b9c2d4; }
    .kb-snap { color: #7aa2f7; }
  }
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

  // ── 单条失败的重试 / 删掉（M2-10 T05）───────────────────────
  //
  // ## 为什么是事件委托而不是给每个按钮绑一次
  //
  // 一页可能同时有 20 个按钮。委托的收益不是性能，是**不用在 HTML 里拼 id**：
  // 内联 onclick 要把 id 拼进字符串，而 `json.dumps` + `html.escape` 两层
  // 转义容易出错；委托一次绑定，id 从 `dataset` 读，没有拼接。
  //
  // 本页每次都是整页重载（`location.reload()`），所以不存在重复绑定。
  const KB_FAIL_MESSAGES = {
        json.dumps(
            {
                "retry": FETCH_RETRY_FAILED,
                "delete": FETCH_DELETE_FAILED,
            },
            ensure_ascii=False,
        )
    };
  const KB_DELETE_CONFIRM = {json.dumps(FETCH_DELETE_CONFIRM, ensure_ascii=False)};

  function errSlotOf(id) {{
    // 每一条内容有自己的错误位（`data-kb-err`）。用 `#ce` 会让两种来源串味。
    return document.querySelector('[data-kb-err="' + id + '"]');
  }}

  function showRowError(id, message) {{
    const slot = errSlotOf(id);
    if (!slot) return;
    slot.textContent = message;
    slot.hidden = !message;
  }}

  // 共用骨架：置 disabled + 改文案 → 按状态码分支 → 失败时写**行内**红字。
  //
  // **不能照抄 `out`（退出登录）的「发完就跳转」**：登出的失败无需告知，
  // 而重试/删除的失败正是用户要知道的。
  //
  // `fetch` 不放在这里：每个动作自己发请求（两个动作的 URL 与 method 不同，
  // 而「请求该怎么发」与「响应该怎么解释」是两件事）。放在共用的地方就要多一个
  // url+options 参数，读代码的人反而要多跳一次才能看到「到底请求了什么」。
  //
  // 返回值是本函数对调用方的**唯一**交代：`true` = 该整页重载，
  // `false` = 什么都不做（已经提示过、或已经跳登录页）。
  async function handleRowResponse(btn, r, texts, isDone) {{
    if (isDone(r)) return true;
    if (r.status === 401) {{
      // 与 `uploadOne` 同一口径：会话过期 → 跳登录页，不在这里提示。
      // **必须判在 `isDone` 之前还是之后**：401 不是完成，也不是「这条出错」，
      // 所以它既不 reload 也不写行内红字。
      location.replace('/login');
      return false;
    }}
    btn.disabled = false; btn.textContent = texts.idle;
    const data = await r.json().catch(() => ({{}}));
    // 服务端文案优先（409 的「这条没有抓取失败，不用重试」比我们写的具体）。
    showRowError(btn.dataset.kbId, (data && data.error) || texts.failed);
    return false;
  }}

  // 「请求发出前后的那套状态」也共用：两个动作都是「置 disabled + 改文案 → 发 →
  // 交回上面那个函数解释 → 该 reload 就 reload」。
  async function runRowAction(btn, texts, send, isDone) {{
    showRowError(btn.dataset.kbId, '');
    btn.disabled = true;
    btn.textContent = texts.busy;
    let r;
    try {{
      r = await send();
    }} catch (e) {{
      // 网络层就失败了：没有状态码可判，给一句「过一会儿再试」。
      btn.disabled = false; btn.textContent = texts.idle;
      showRowError(btn.dataset.kbId, texts.failed);
      return;
    }}
    if (await handleRowResponse(btn, r, texts, isDone)) location.reload();
  }}

  async function retryOne(btn) {{
    const id = btn.dataset.kbId;
    await runRowAction(
      btn,
      // 200 有两种（`retried:true` 与 `alreadyQueued:true`），对用户是同一件事
      // 「已经在处理了」，所以只有 reload 一条路径（PRD §4.3）。
      {{busy: '重试中…', idle: '重试', failed: KB_FAIL_MESSAGES.retry}},
      () => fetch('/api/items/' + encodeURIComponent(id) + '/retry', {{method: 'POST'}}),
      (r) => r.ok,
    );
  }}

  async function deleteOne(btn) {{
    // `confirm` 必须在发请求**之前**：先发后问等于已经把东西删了才问用户。
    if (!window.confirm(KB_DELETE_CONFIRM)) return;
    const id = btn.dataset.kbId;
    await runRowAction(
      btn,
      {{busy: '删除中…', idle: '删掉', failed: KB_FAIL_MESSAGES.delete}},
      // 删除走既有的 `DELETE /api/items/{id}`（软删进回收站），后端零改动。
      () => fetch('/api/items/' + encodeURIComponent(id), {{method: 'DELETE'}}),
      // 404 也当完成：这条已经不在了（别处删了/恢复了），结果与用户意图一致。
      (r) => r.ok || r.status === 404,
    );
  }}

  // 一次绑定，覆盖全部行的两个动作。`closest` 让点中按钮里的文字也能命中。
  document.addEventListener('click', (ev) => {{
    const btn = ev.target.closest('[data-kb-action]');
    if (!btn) return;
    if (btn.dataset.kbAction === 'retry') {{ retryOne(btn); }}
    else if (btn.dataset.kbAction === 'delete') {{ deleteOne(btn); }}
  }});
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


def _failure_block(item: ItemSummary) -> str:
    """一条抓取失败的通知块。**没有抓取失败时返回空串**。

    ## 判据是 `fetch_failed`，不是 `fetch_error` 是否非空

    `state='failed'` 但 `error` 为 NULL 的条目在 SQL 里两种 NULL 无法区分
    （`items._LIST_SQL` 的注释记着那两种情形），只有布尔列说得清「这条到底
    有没有失败的 fetch 任务」。用 `fetch_error` 判会让这类条目**静默不显示**
    原因句——用户看到红徽标却没有任何解释，与今天一样。

    反过来也危险：用 `props.fetchError` 非空当判据是错的，`run_fetch` 的
    「无链接可抓」兜底会给纯文字条目也写上这个键（PRD §6 有明文）。

    ## 为什么用 `data-*` 属性而不是内联 onclick

    一页可能同时有 20 个按钮。内联 onclick 要把 item id 拼进字符串，而
    `json.dumps` + `html.escape` 两层转义容易出错；事件委托一次绑定，
    id 从 `dataset` 读，没有拼接。

    ## 为什么类名是 `kb-fail-*` 且**不用** `role="alert"`

    `kb-alert-banner` 与 `role="alert"` 是 E-23 判据 9 的 grep 依赖（PRD §1.2）。
    一条链接 404 让首页亮红条，用户会以为系统坏了。

    ## 原始失败串**一个字都不出现在这里**

    只出现 `FETCH_FAILURES[code]` 的中文句。PRD §3 的五条理由：用户非技术背景、
    串里带 URL（会撑坏排版）、带英文类名与多行文本、是英文、同一处境有五六种写法。
    这条由 `tests/test_pages_failure.py` 逐条断言（判据 4）。
    """
    if not item.fetch_failed:
        return ""

    # 分类只在这里做一次：`classify` 收 `str`，而 `fetch_error` 可能是 `None`
    # （`state='failed'` 但 error 为 NULL，设计 §3.4 第 1 条）。传空串而不是
    # None，因为「库里没记原因」与「记了个空串」在这里是同一件事：我们确实
    # 不知道原因。
    code = failure.classify(item.fetch_error or "")
    # `.get(code) or ...` 的兜底只在「有人手改了 CODES 但没改表」时生效——
    # 那种情况会被 `tests/test_pages_failure.py` 的「表的键集合 == CODES」拦住。
    reason = FETCH_FAILURES.get(code) or FETCH_FAILURES["other"]

    if code in failure.RETRYABLE:
        # 可重试的五类：原因句 + 「已经自动试过 N 次」+ [重试]
        #
        # N 从 `jobs.MAX_ATTEMPTS` 拼，**不写字面量**（PRD §7 M2-10-08）。
        # 它表达的是「系统还会自动试几次」这个产品承诺，不是「这条历史上
        # 一共失败了几次」这个统计量——归零之后这两个量已经不同了，
        # 用常量不会撒谎（设计 §6.2）。
        actions = (
            '<span class="kb-fail-hint">'
            f"已经自动试过 {jobs.MAX_ATTEMPTS} 次"
            "</span>"
            f'<button type="button" class="kb-fail-btn" '
            f'data-kb-action="retry" data-kb-id="{item.id}">重试</button>'
        )
    else:
        # 不可重试的四类：原因句 + 「这条不用再试了」+ [删掉]
        #
        # 不给重试按钮是 PRD US-3 的明文：「我不想被一个没用的按钮耍」。
        # 而给一条删除出路：用户对一条永久失败的条目最想做的就是删掉它，
        # 不给的话他得先记住「回收站里能删」，而列表行上没有第二个入口。
        actions = (
            f'<span class="kb-fail-hint">{html.escape(FETCH_NO_RETRY_HINT)}</span>'
            f'<button type="button" class="kb-fail-btn" '
            f'data-kb-action="delete" data-kb-id="{item.id}">删掉</button>'
        )

    return (
        f'<div class="kb-fail">{html.escape(reason)}</div>'
        f'<div class="kb-fail-actions">{actions}</div>'
        # 行内错误位：**只在这一行真的有失败时才出现**。
        #
        # 没有失败的行（含「摘要失败」那种 `status='failed'` 但
        # `fetch_failed=False` 的）输出与今天**逐字相同**——PRD §6 的边界表
        # 要求它们「长得跟今天完全一样」，而一个空的错误位虽然看不见，
        # 仍然是「多了一些东西」。判据 3 用「不含任何 `kb-fail` 类名」表达
        # 同一个要求，这里更严。
        #
        # `hidden` 由前端在出错时摘掉（`showRowError`）。
        f'<div class="kb-item-err" data-kb-err="{item.id}" hidden></div>'
    )


def _item_row(item: ItemSummary) -> str:
    label, css = _STATUS_LABELS.get(item.status, ("—", "idle"))
    title = item.title or "未命名"
    # 副标题：有域名就显示域名；否则按 kind 回落（图片/文件），再否则「纯文字」。
    meta = item.source_domain or _KIND_FALLBACK.get(item.kind, "纯文字")
    # M2-08：有快照才出现这一行。
    #
    # **没有快照 → 空串，不留占位、不加灰字**（PRD M2-08-11）：这样「无快照的
    # 行」的输出与改动前**逐字相同**，列表里也不会出现「暂无快照」这类噪声
    # ——存量条目与视频平台条目本来就没有快照，那是设计里的正常状态。
    #
    # 三条纪律（都是既有约定，不是本轮新立）：
    # 1. 零内联 onclick、事件委托（M2-10 §4.4）——这条是纯 `<a href>`，
    #    **不需要任何 JS**，全页新增 0 行 JS。
    # 2. 类名不叫 `kb-alert-banner`、不加 `role` 属性：那两个是 E-23 判据 9 的
    #    grep 依赖，加了会让「首页红条」的检查误判。
    # 3. 点名区高度见 `.kb-snap` 的 CSS（44px，按用户手指的需求取）。
    snap = (
        f'<a class="kb-snap" href="/api/items/{item.id}/snapshot">保存时的原样</a>'
        if item.has_snapshot
        else ""
    )
    return (
        '<div class="row item">'
        f'<div class="item-main"><div class="item-title">{html.escape(title)}</div>'
        f'<div class="item-meta muted">{html.escape(meta)}</div>'
        # 快照链接在副标题之后、失败块之前（PRD §6.2 的示意图就是这个位置）。
        # 失败块的三行是「这条坏了」的完整叙事，不该被一个正常态的链接隔断；
        # 而「有快照」与「有抓取失败」在数据上几乎互斥（快照只在 ok=True 时写）。
        f"{snap}"
        # 失败通知块放在副标题之后、徽标之前（视觉上跟着这一条走）。
        # 没有失败时 `_failure_block` 返回空串，这一行的输出与今天逐字相同。
        f"{_failure_block(item)}"
        "</div>"
        f'<span class="badge {css}">{label}</span></div>'
    )


def _fmt(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "正常" if value else "异常"
    return str(value)
