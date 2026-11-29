"""两个极简页面：登录页、首页。

不引前端框架、不引构建步骤，一个文件里内联样式。首页的提交框是 R4 的
「最小可用入口」——能在手机上粘一条进来就算达标，真正的取用界面在后续轮次。
"""

from __future__ import annotations

import html
import json
from collections.abc import Sequence

from kb.store.items import ItemSummary

_ALERT_LEVEL_LABEL = {"crit": "严重", "warn": "警告", "info": "信息"}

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
  <p class="muted">粘一条链接或一段文字进来，先存下，后台慢慢处理。</p>
  <form class="composer" id="composer">
    <textarea id="q" rows="2" placeholder="粘贴链接或一段文字，丢进来就行"></textarea>
    <button id="save" type="submit">存起来</button>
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


def _item_row(item: ItemSummary) -> str:
    label, css = _STATUS_LABELS.get(item.status, ("—", "idle"))
    title = item.title or "未命名"
    meta = item.source_domain or "纯文字"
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
