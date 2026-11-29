"""失败原因模板的**防退化**守卫（M2-10 T01 判据 A/B/C/D）。

## 这一组为什么是本轮的命门

分类器靠正则归纳抓取层的**自由文本**（PRD §9 已定本轮不做结构化原因码）。
代价是一个**不会报错的失效模式**（设计 §1.1）：

```
有人把 kb/extract/article.py 的
  f"HTTP {status}，页面没拿到（已保留链接）"
改成
  f"对方返回 {status}，页面没拿到（已保留链接）"
→ classify() 抠不到 "HTTP 404" → 落到 other
→ 用户看到的是「这条没抓成功」，而不是「对方网站上这条已经没有了」
→ 该类的「删掉」按钮消失，多出一个永远点不动的「重试」
→ 全部用例绿、--arch 绿、doc_checks 绿
```

这类失效一旦发生，**唯一能发现它的人是用户**，而用户只会说「这条失败了」。
所以防线必须是机器的：`ast` 静态扫出全部会写进 `error` 的字符串模板，与一张
写在**本文件源码里**的登记表做**双向差集**。

## 四条判据

| 判据 | 内容 | 挡的是什么 |
|---|---|---|
| **A** | 模板集合与 `KNOWN` 双向差集为空 | 新增文案没登记 / 改了代码表没改 |
| **B** | 每个填充值都归到登记的代号 | 词表被改坏了，某一类静默漂到别的类 |
| **C** | `other` 名单与 `OTHER_JUSTIFIED` 完全一致，每条理由 ≥ 8 字 | 「登记成 other 就完事」 |
| **D** | 8 条核心模板的代号集合不含 `other` | 最要紧的那几类退化成「这条没抓成功」 |

A′（设计 §1.2 未列，见本文件 `DYNAMIC_JUSTIFIED` 的说明）是 A 的补丁：
**变量形式的 `error=` 也必须登记**，否则「改成传一个变量」能整条绕过扫描。

## 怎么复核判据 A 真的会红（自验写在 docstring 里，不写成代码）

临时从 `KNOWN` 里删掉任意一条 → `test_每一条会写进error的模板都被登记` 必红
（`registered - found` 那一半）。临时在 `article.py` 里加一句
`error="测试串"` → 同一条必红（`found - registered` 那一半）。
两个方向都验过，所以它不只是「新加了就红」。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from kb import failure

_ROOT = Path(__file__).resolve().parent.parent

#: 扫哪些目录（设计 §1.2 的表，写死可复核）。
#:
#: 只有这两处会产生最终写进 `jobs.error` / `props.fetchError` 的串。
#: `kb/api/` 的 `{"error": …}` 是 HTTP 响应体，不进 `jobs.error`，**不扫**。
_SCAN_DIRS: tuple[str, ...] = ("kb/extract", "kb/worker")

#: 认哪些调用点（设计 §1.2 的表）。五处覆盖了全部产生点。
#:
#: - `ExtractOutcome(error=…)` / `HtmlResponse(error=…)`：关键字参数
#: - `_failed(…)`：第 1 个位置参数（`article.py` 的失败统一形状）
#: - `apply_extract(…, error=…)`：关键字参数
#: - `mark_failed(conn, job_id, …)`：第 3 个位置参数
_CALL_SITES: tuple[str, ...] = (
    "ExtractOutcome",
    "HtmlResponse",
    "_failed",
    "apply_extract",
    "mark_failed",
)

_PLACEHOLDER = "{…}"


def _template(node: ast.expr) -> str | None:
    """把一个「写进 error 的表达式」收成模板串。不是字面量就返回 `None`。

    规则（设计 §1.2）：f-string 的**常量片段全部保留**，变量部分统一换成占位符
    `{…}`——正则需要的是常量片段，变量叫什么名字与分类无关。

    不用 `ast.unparse` + 正则替换：`unparse` 会给 f-string 加回 `f"` 前缀与引号，
    再去掉它们就要写一个引号/转义的解析器，而 `JoinedStr.values` 本身就是
    常量片段与 `FormattedValue` 的顺序表——直接拼比解析自己生成的源码更短、
    更不会在嵌套引号上出错。
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                # `FormattedValue`（含 `f"{x!r:>3}"` 这类），也可能是嵌套的常量
                parts.append(_PLACEHOLDER)
        return "".join(parts)
    return None


def _error_arg(node: ast.Call, name: str) -> ast.expr | None:
    """从一处调用点里取出「会写进 error」的那个实参表达式。"""
    if name in ("ExtractOutcome", "HtmlResponse", "apply_extract"):
        for keyword in node.keywords:
            if keyword.arg == "error":
                return keyword.value
        return None
    if name == "_failed":
        return node.args[0] if node.args else None
    if name == "mark_failed":
        # `mark_failed(conn, job_id, error)` → 第 3 个位置参数（下标 2）
        if len(node.args) >= 3:
            return node.args[2]
        for keyword in node.keywords:
            if keyword.arg == "error":
                return keyword.value
        return None
    return None


def _sites() -> list[tuple[str, ast.expr]]:
    """扫出全部「会写进 error」的实参表达式，附来源相对路径。"""
    found: list[tuple[str, ast.expr]] = []
    for directory in _SCAN_DIRS:
        for path in sorted((_ROOT / directory).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            relative = path.relative_to(_ROOT).as_posix()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function = node.func
                name = getattr(function, "attr", None) or getattr(function, "id", None)
                if name not in _CALL_SITES:
                    continue
                argument = _error_arg(node, str(name))
                if argument is not None:
                    found.append((relative, argument))
    return found


def scan_sites() -> list[tuple[str, str]]:
    """`[(相对路径, 模板)]`，**按调用点计数、不去重**。

    `router.py` 有两个调用点的模板是同一个 `{…}: {…}`（`extract()` 里 hub 抛异常
    的兜底，与 `_extract_article()` 里注入实现抛异常的兜底）。去重会把它算成
    一条，而设计要求钉住的是「**20 处**产生点」——两个调用点将来可能各自演化
    （一个加前缀、另一个不改），那时只有按调用点计数才能看出少了一处。
    """
    out: list[tuple[str, str]] = []
    for relative, argument in _sites():
        rendered = _template(argument)
        if rendered is not None:
            out.append((relative, rendered))
    return out


def scan_templates() -> set[tuple[str, str]]:
    """`{(相对路径, 模板)}`。**只含字面量模板**，变量形式的见 `scan_dynamic`。

    返回集合（去重）：判据 A 要的是「模板集合与登记表相等」，同一个模板在
    两个调用点重复出现不需要登记两遍。
    """
    return set(scan_sites())


def scan_dynamic() -> set[tuple[str, str]]:
    """`{(相对路径, 源码表达式)}`。**变量形式的 `error=`**（设计 §1.2 的补丁 A′）。

    这一半存在的理由：判据 A 只扫字面量，所以「把 `error="HTTP 404…"` 改成
    `error=reason`」能整条绕过它——扫描器看不到任何模板，双向差集两项都为真。
    而那种改法正是重构时最自然的动作（把三处重复的串提成一个变量）。
    """
    out: set[tuple[str, str]] = set()
    for relative, argument in _sites():
        if _template(argument) is None:
            out.add((relative, ast.unparse(argument)))
    return out


#: 登记表：`(来源文件, 模板) -> (((每个占位符的填充值...), 期望代号), …)`
#:
#: 填充值是**字符串元组**，第 i 个元素替换模板里第 i 个 `{…}`；`None` 表示模板
#: 里没有占位符（此时断言模板确实不含 `{…}`，防止模板改形后填充静默失效）。
#:
#: 这里刻意把「同一条模板的多个填充值」列全：`HTTP {…}` 一条就覆盖了
#: gone / denied / busy 三个方向——词表若被改坏（比如把 4xx 全判成 denied
#: 而漏了 429），判据 B 立刻红。
KNOWN: dict[tuple[str, str], tuple[tuple[tuple[str, ...] | None, str], ...]] = {
    # ── article.py：9 条 ──────────────────────────────────────
    ("kb/extract/article.py", "链接为空，无法抓取"): ((None, "other"),),
    ("kb/extract/article.py", "抓取失败：{…}"): (
        # `response.error` 的真实取值只有三种形状（超时 / 体积 / 异常类名），
        # 外层再包一层 `抓取失败：` 不该改变归类。
        (("抓取超时（连接 5s / 读 20s / 总 30s）",), "net"),
        (
            ("页面超过 8388608 字节上限（已读 9000000），不抽取（已保留链接）",),
            "toolarge",
        ),
        (("ConnectTimeout: 连接超时",), "net"),
    ),
    ("kb/extract/article.py", "HTTP {…}，页面没拿到（已保留链接）"): (
        (("404",), "gone"),
        (("410",), "gone"),
        (("403",), "denied"),
        (("401",), "denied"),
        (("418",), "denied"),
        (("429",), "busy"),
        (("503",), "busy"),
    ),
    ("kb/extract/article.py", "响应为空（0 字节），页面没拿到（已保留链接）"): (
        (None, "net"),
    ),
    ("kb/extract/article.py", "页面 {…} 字节超过 {…} 上限，不抽取（已保留链接）"): (
        # **三种形状，缺一不可**：尾 0（9000000）、尾 5（9500000）、
        # 恰好等于上限（8388608）。词表里曾经有一个裸子串 `"0 字节"`，
        # 它只在「数字以 0 结尾」时才误伤——单一填充值会让这类 bug 漏网。
        (("9000000", "8388608"), "toolarge"),
        (("9500000", "8388608"), "toolarge"),
        (("8388608", "8388608"), "toolarge"),
        (("2000000", "8388608"), "toolarge"),
    ),
    (
        "kb/extract/article.py",
        "正文过短（{…} 字符 < {…}），可能是验证页或空壳页（已保留链接）",
    ): (
        # ⚠️ 这一行是「`验证页` 不许抢 `no_text`」的机器守卫（设计 §3.3）。
        (("37", "200"), "no_text"),
    ),
    ("kb/extract/article.py", "抓取超时（连接 {…}s / 读 {…}s / 总 {…}s）"): (
        (("5", "20", "30"), "net"),
    ),
    ("kb/extract/article.py", "{…}: {…}"): (
        # `HttpxHtmlGetter._get` 的传输层兜底：`f"{type(exc).__name__}: {exc}"`
        (("ConnectTimeout", "连接超时"), "net"),
        (("ReadTimeout", "读取超时"), "net"),
        (("ProxyError", "代理错误"), "net"),
    ),
    ("kb/extract/article.py", "取 HTML 异常：{…}: {…}"): (
        (("ConnectTimeout", "连接超时"), "net"),
        # M2-07：`render()` 故意上抛的 `OSError`（含磁盘满）走同一条模板，
        # `_DISK_WORDS` 的判定排在一切之前，所以它稳定归 `disk`。
        (("OSError", "[Errno 28] No space left on device"), "disk"),
    ),
    # ── M2-07：无头浏览器兜底的三条 ───────────────────────────
    # 三条都没有新代号（`tests/test_pages_failure.py:352` 断言
    # `set(FETCH_FAILURES) == set(CODES)`，加第十个代号等于改需求）。
    (
        "kb/extract/article.py",
        "正文过短（{…} 字符 < {…}），无头浏览器渲染后仍只有 {…} 字符（已保留链接）",
    ): (
        # T-a：渲染**成功**了但页面里确实没正文 → `no_text`（不可重试）。
        # ⚠️ 整句必须保留 `正文过短`（它要的正是 `no_text`），且**不许**含
        # `验证页`（那句是既有模板的措辞，新句里不再加一个会被将来误收的词）。
        (("37", "200", "41"), "no_text"),
        (("199", "200", "199"), "no_text"),
        (("0", "200", "0"), "no_text"),
    ),
    (
        "kb/extract/article.py",
        "页面渲染失败（{…}），静态路径只拿到 {…} 字符（已保留链接）",
    ): (
        # T-b：本地浏览器崩了 → `other`（可重试）。三种 detail 都要验，因为
        # 它们各自含不同的「网络味儿」候选词（超时 / 退出码 / 空输出）。
        # ⚠️ detail 里**不许**出现 `Timeout` / `抓取超时` / `响应为空` /
        # `ConnectError` / `SSL`（会被 `_NET_WORDS` 抢走判 `net`，见设计 §5.3）。
        (("渲染超时（20 秒）", "37"), "other"),
        (("浏览器异常退出（退出码 1）", "37"), "other"),
        (("浏览器没吐出任何内容", "37"), "other"),
    ),
    (
        "kb/extract/article.py",
        "无头浏览器渲染结果 {…} 字节超过 {…} 上限，不抽取（已保留链接）",
    ): (
        # T-c：渲染结果超体积 → `toolarge`（不可重试）。四种字节形状，与既有的
        # 「页面 {…} 字节超过 {…} 上限」那条**同口径**：尾 0 / 尾 5 / 恰好等于
        # 上限 / 远小于上限。少验一种，`_TOOLARGE_WORDS` 被改成带数字的写法
        # （比如 `"0 字节"` 那种）时会静默漏网。
        (("9000000", "8388608"), "toolarge"),
        (("9500000", "8388608"), "toolarge"),
        (("8388608", "8388608"), "toolarge"),
        (("2000000", "8388608"), "toolarge"),
    ),
    # ── router.py：6 条 ───────────────────────────────────────
    ("kb/extract/router.py", "不支持的链接（只接受 http/https）：{…}"): (
        # PRD §3.1 把这一句登记在 `other`（不是 parse），见设计 §3.3 第一处修正。
        (("ftp://x/probe",), "other"),
    ),
    ("kb/extract/router.py", "抓取器未注入，无法抓取"): ((None, "other"),),
    ("kb/extract/router.py", "抓取返回空（无法解析出任何字段）"): ((None, "parse"),),
    ("kb/extract/router.py", "抓取结果为空（title 与 raw_url 均缺失）"): (
        (None, "parse"),
    ),
    (
        "kb/extract/router.py",
        "文章抓取器未注入，已保留链接（worker.default_extractor 需要传 article_fetcher）",
    ): ((None, "other"),),
    ("kb/extract/router.py", "{…}: {…}"): (
        # parsehub 的异常：`f"{type(exc).__name__}: {exc}"`。
        # `FallbackError.__str__` 会逐层列出每次尝试，所以子类名与父类名
        # 可能同时出现——第四条那个填充值就是那个形状（设计 §3.2 第 ③ 步）。
        (("LoginRequiredError", "需要登录"), "denied"),
        (("UnsupportedError", "不支持: 番剧"), "parse"),
        (("UnknownPlatform", "未知平台: example.com"), "parse"),
        (
            (
                "FallbackError",
                "全部失败: LoginRequiredError: 需要登录: ParseError: 结构不符",
            ),
            "denied",
        ),
        (("ContentUnavailableError", "作品不可用: 解析视频信息失败"), "parse"),
        (("InvalidUrlError", "地址不合法"), "parse"),
        (("ParseError", "结构不符"), "parse"),
    ),
    # ── worker/loop.py：1 条 ──────────────────────────────────
    ("kb/worker/loop.py", "步骤 {…} 尚未实现（后续轮次才有），先退回队列"): (
        (("ocr",), "other"),
    ),
    # ── worker/steps.py：3 条 ─────────────────────────────────
    ("kb/worker/steps.py", "无链接可抓（纯文字条目）"): ((None, "no_text"),),
    ("kb/worker/steps.py", "条目不存在，无法摘要"): ((None, "other"),),
    ("kb/worker/steps.py", "索引服务拒绝了请求：{…}"): ((("请求体不合法",), "other"),),
}

#: `other` 白名单：**登记成 other 必须写明为什么它不能归到九类里的任何一类**。
#:
#: 判据 C 挡的是「把新模板登记成 other 就完事」。写一句理由那一步会强迫下一个
#: 人认真想一遍，而不是顺手填一个 other。
OTHER_JUSTIFIED: dict[str, str] = {
    "链接为空，无法抓取": "入库时 url 必填（/api/items 校验），这条实际不可达；落到 other 不崩溃",
    "抓取器未注入，无法抓取": "装配 bug（worker 没传 hub），重试修不好但删掉也不对，给别的类都会撒谎",
    "文章抓取器未注入，已保留链接（worker.default_extractor 需要传 article_fetcher）": (
        "同上，装配类；重试修不好，也不该让用户去删一条可能本来正常的内容"
    ),
    "步骤 {…} 尚未实现（后续轮次才有），先退回队列": "步骤没实现（ocr），既不是网络也不是内容的问题，说成九类里任何一个都是错话",
    "条目不存在，无法摘要": "摘要步的极窄竞态（查询与写入之间被删），且它落在 summarize 步，不进抓取原因句",
    "索引服务拒绝了请求：{…}": "索引步的编程错误（请求体或索引设置写错），与这一条内容的抓取无关",
    "不支持的链接（只接受 http/https）：{…}": "入口不收这个协议（PRD §3.1 自己登记在 other），换一条 http 链接即可，不是内容问题",
    "页面渲染失败（{…}），静态路径只拿到 {…} 字符（已保留链接）": (
        "本地浏览器崩了（超时/异常退出/空输出），不是这条内容的问题也不是网络问题；"
        "它可重试（浏览器可能只是这一刻崩了），归 net 会撒谎、归 no_text 会夺走重试按钮"
    ),
}

#: 变量形式的 `error=`（判据 A′）。键是 `(文件, 源码表达式)`。
#:
#: 每一条都要写清「这个变量的取值来自哪里」——扫不到模板不等于不需要人看一眼。
DYNAMIC_JUSTIFIED: dict[tuple[str, str], str] = {
    (
        "kb/extract/article.py",
        "error",
    ): "`_failed()` 的形参，全部调用点都是本文件里的字面量模板（上面 8 条已登记）",
    (
        "kb/extract/article.py",
        "str(exc)",
    ): "`_TooLarge` 的异常消息，字面量在 `raise _TooLarge(...)` 处；归类靠其中的「字节上限」「不抽取」",
    (
        "kb/worker/steps.py",
        "reason",
    ): '`f"{type(exc).__name__}: {exc}"` 或索引服务的异常串；形态与 router 的同构，靠类名/关键词归类',
    (
        "kb/worker/steps.py",
        "outcome.error or '抓取失败'",
    ): "`ExtractOutcome.error` 原样透传（已由抓取层的模板覆盖），空时兜底串落 other",
    (
        "kb/worker/loop.py",
        "reason",
    ): '`f"{type(exc).__name__}: {exc}"`，单条坏数据的分派异常',
    (
        "kb/worker/ai_runtime.py",
        "text",
    ): "`failure_message(failed)`，AI 层的失败串；落在 summarize 步，不进抓取原因句",
}

#: 判据 D：8 条核心模板**不许落 other**（设计 §1.2）。
#:
#: 它们的共同点：这是用户真正会遇到的那几类。任何一条退化成 `other`，
#: 用户就只看到「这条没抓成功」，而 `gone` 该给的「删掉」按钮消失、
#: `no_text` 该给的「不用再试了」消失——多出一个永远点不动的「重试」。
CORE: frozenset[tuple[str, str]] = frozenset(
    {
        ("kb/extract/article.py", "HTTP {…}，页面没拿到（已保留链接）"),
        ("kb/extract/article.py", "抓取超时（连接 {…}s / 读 {…}s / 总 {…}s）"),
        (
            "kb/extract/article.py",
            "正文过短（{…} 字符 < {…}），可能是验证页或空壳页（已保留链接）",
        ),
        ("kb/extract/article.py", "响应为空（0 字节），页面没拿到（已保留链接）"),
        (
            "kb/extract/article.py",
            "页面 {…} 字节超过 {…} 上限，不抽取（已保留链接）",
        ),
        ("kb/extract/router.py", "抓取返回空（无法解析出任何字段）"),
        ("kb/extract/router.py", "抓取结果为空（title 与 raw_url 均缺失）"),
        ("kb/worker/steps.py", "无链接可抓（纯文字条目）"),
    }
)


def _render(template: str, fill: tuple[str, ...] | None) -> str:
    """把模板里的第 i 个 `{…}` 换成 `fill[i]`。

    `fill is None` 时断言模板不含占位符——**这一条断言不能删**：模板若从
    「无占位符」改成「有占位符」，用 `None` 渲染出来的仍是一个含有 `{…}` 的串，
    `classify` 照样能过，而「填充值」那条判据就静默失效了。
    """
    if fill is None:
        assert _PLACEHOLDER not in template, (
            f"模板「{template}」含占位符，但登记表里给的是 None——填充会静默失效"
        )
        return template
    parts = template.split(_PLACEHOLDER)
    assert len(parts) - 1 == len(fill), (
        f"模板「{template}」有 {len(parts) - 1} 个占位符，登记表给了 {len(fill)} 个填充值"
    )
    out = parts[0]
    for value, tail in zip(fill, parts[1:]):
        out += value + tail
    return out


def _cases() -> list[tuple[str, str, tuple[str, ...] | None, str]]:
    """把 `KNOWN` 摊平成参数化用例。id 里带文件与代号，红了能直接定位。"""
    out: list[tuple[str, str, tuple[str, ...] | None, str]] = []
    for (path, template), samples in KNOWN.items():
        for fill, expected in samples:
            out.append((path, template, fill, expected))
    return out


# ── 判据 A：双向差集 ─────────────────────────────────────────


def test_扫到二十四处的模板分布在这四个文件() -> None:
    """先把扫描本身钉住：**扫到几处、来自哪几个文件**。

    M2-10 落地时是 20 处（`article.py` 9、`router.py` 7、`steps.py` 3、`loop.py` 1）。
    M2-07 加了 4 处，全部在 `article.py`：三条兜底文案 + 一条渲染 `OSError` 的兜底
    （`取 HTML 异常：{…}: {…}` 那条模板复用，但**调用点是新的**——扫描器按调用点
    计数，所以它是 +1）。

    这条数字变了有两种可能：真的新增/删除了一处（要同步改 `KNOWN`），或者
    扫描器的识别规则被改坏了（`KNOWN` 表面看还是绿的，但实际少扫了一批调用点）。

    后者是**更危险**的那种：扫描器坏了之后双向差集依然成立，防线静默消失。
    所以先把总处数与文件分布写死。**按调用点计数不去重**，理由见 `scan_sites`。
    """
    sites = scan_sites()
    by_file: dict[str, int] = {}
    for path, _ in sites:
        by_file[path] = by_file.get(path, 0) + 1
    assert len(sites) == 24, f"扫到 {len(sites)} 处模板，应为 24：{sorted(sites)}"
    assert by_file == {
        "kb/extract/article.py": 13,
        "kb/extract/router.py": 7,
        "kb/worker/loop.py": 1,
        "kb/worker/steps.py": 3,
    }, f"模板的文件分布变了：{by_file}"


def test_去重后的模板集合仍然是二十二条() -> None:
    """`router.py` 两个调用点共用 `{…}: {…}`，所以去重后比调用点少 2 条。

    M2-10 是 19/20；M2-07 之后是 22/24——本轮新增的 4 个调用点里，
    `取 HTML 异常：{…}: {…}` 那条**模板**已存在（渲染的 `OSError` 复用它），
    所以调用点 +4 而模板只 +3。
    """
    assert len(scan_templates()) == 22, f"去重后是 {len(scan_templates())} 条"
    assert len(scan_sites()) == 24


def test_每一条会写进error的模板都被登记() -> None:
    """判据 A。两个方向同等重要。

    `found - registered` 挡「新增了没登记」；
    `registered - found` 挡「代码改了、表没改」——后者是**最容易被漏掉的方向**
    （改文案的人只想着让自己那条绿）。

    自验方式见模块 docstring：从 `KNOWN` 删一条必红，在源码里加一句 `error="…"`
    也必红。
    """
    found = scan_templates()
    registered = set(KNOWN)

    missing = sorted(found - registered)
    assert not missing, (
        "新增了没登记的失败原因模板：{0}\n"
        "请把它加进 KNOWN 并写明期望代号；若它属于 other，还要加进 "
        "OTHER_JUSTIFIED 写一句为什么。"
    ).format(missing)

    stale = sorted(registered - found)
    assert not stale, (
        "登记表里有 {0} 条模板在代码里已经不存在了（改了文案没改表）"
    ).format(stale)


def test_变量形式的error也都登记了_A_prime() -> None:
    """判据 A′（设计 §1.2 未列，理由见 `scan_dynamic` 的 docstring）。

    没有这一条时，「把字面量提成一个变量」能让判据 A **整条失效**：扫描器
    看不到模板，`found` 与 `registered` 同时縮小，双向差集依然为空。
    """
    found = scan_dynamic()
    registered = set(DYNAMIC_JUSTIFIED)
    assert not (found - registered), (
        "新增了没登记的变量形式 error：{0}\n"
        "扫不到模板不等于不需要看一眼——请写清这个变量的取值来自哪里。"
    ).format(sorted(found - registered))
    assert not (registered - found), (
        "登记表里有 {0} 处变量形式的 error 已经不存在了".format(
            sorted(registered - found)
        )
    )


# ── 判据 B：每条填充值归到登记的代号 ─────────────────────────


@pytest.mark.parametrize(
    ("path", "template", "fill", "expected"),
    _cases(),
    ids=[
        f"{path.split('/')[-1]}::{expected}::{index}"
        for index, (path, _, _, expected) in enumerate(_cases())
    ],
)
def test_登记的样本归到登记的代号(
    path: str, template: str, fill: tuple[str, ...] | None, expected: str
) -> None:
    raw = _render(template, fill)
    actual = failure.classify(raw)
    assert actual == expected, (
        f"{path} 的「{template}」（填充 {fill}）归到了 {actual}，"
        f"登记的是 {expected}——渲染成「{raw}」。\n"
        "要么词表被改坏了，要么登记表写错了。两者都会让用户看到错误的那句话。"
    )


def test_每条模板至少一个填充值() -> None:
    """防「登记了一条模板但没给样本」——那种条目在判据 B 里一条用例都不生成，
    等于**登记了但没验**，而它在 `KNOWN` 里看起来是齐的。"""
    for key, samples in KNOWN.items():
        assert samples, f"{key} 没有任何填充值，判据 B 验不到它"


def test_占位符数量与填充值一一对应() -> None:
    """单独再验一次配对关系：`_render` 里的断言只在被调用时才触发，
    而将来若有人加一条 `fill=None` 却写了占位符，那条会在参数化阶段抛
    `AssertionError`——包在这里能给出更清楚的定位。"""
    for (path, template), samples in KNOWN.items():
        for fill, _ in samples:
            _render(template, fill)  # 内部断言即判据


# ── 判据 C：other 白名单必须写理由 ───────────────────────────


def test_落进other的每一条都有登记的理由() -> None:
    """判据 C。

    `others` 从 `KNOWN` **反算**（不是另写一份清单）：这样「登记成 other」
    与「写理由」在结构上被绑在一起，不可能只做一半。
    """
    others = {
        template
        for (_, template), samples in KNOWN.items()
        if any(code == "other" for _, code in samples)
    }
    assert others == set(OTHER_JUSTIFIED), (
        "other 名单与 OTHER_JUSTIFIED 不一致（差集）：{0}".format(
            sorted(others ^ set(OTHER_JUSTIFIED))
        )
    )


def test_每条other理由都够长() -> None:
    """理由 ≥ 8 字。一个字的理由（「装配」「边界」）等于没写——下一个读者
    仍然不知道为什么它不能归到九类里的任何一类。"""
    for template, why in OTHER_JUSTIFIED.items():
        assert len(why) >= 8, f"「{template}」的 other 理由太短：{why!r}"


# ── 判据 D：8 条核心模板不许落 other ─────────────────────────


def test_八条核心模板一个都不许落到other() -> None:
    """判据 D。

    **为什么不用「other 占比阈值」**（设计 §1.2 末段）：装配类串（「抓取器未注入」
    「步骤 ocr 尚未实现」）天然就是 other，20 条里 7 条是装配/边界类。任何固定
    占比阈值都会在**合法新增**一条装配类串时误报，而误报的后果是人开始绕过
    检查。用「哪些模板绝对不许落 other」替代占比，判得准且不会误报。
    """
    for key in CORE:
        assert key in KNOWN, f"核心模板没登记：{key}"
        codes = {code for _, code in KNOWN[key]}
        assert "other" not in codes, (
            f"{key[0]} 的「{key[1]}」落到了 other：这条文案一改，"
            "用户就看不到真正的原因（该给的按钮也一起消失）"
        )


def test_核心集恰好八条() -> None:
    """数字与设计 §1.2 一致。缩水意味着「某条被判成可以退化了」。"""
    assert len(CORE) == 8
    assert CORE <= set(KNOWN)


def test_核心模板覆盖了九类里的六类() -> None:
    """核心集覆盖 net / gone / denied / busy / no_text / parse / toolarge 里的
    前四类之外的部分——用代号集合表达，防止有人把核心集换成八条 `net`。"""
    codes = {code for key in CORE for _, code in KNOWN[key]}
    assert {"net", "gone", "denied", "busy", "no_text", "parse", "toolarge"} <= codes
