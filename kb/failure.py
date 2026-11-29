"""抓取失败原因归类：一个自由文本串 → 九个代号之一。

## 为什么是一个独立模块（设计 §7.1）

它读的是「人读的失败串」，出的是「产品口径的分类」，两件事都不属于任何一层：

- 不属于 `kb/extract/`：那里只负责「把一个 URL 变成一条 `ExtractOutcome`」，
  而本模块要处理的串里有 worker 装配类的（「无链接可抓（纯文字条目）」）。
- 不属于 `kb/api/`：那里每个文件都 import starlette，本模块没有任何 HTTP 概念。
- 不属于 `kb/store/`：它不认识表。

放在 `kb/` 顶层，与 `kb/store/` `kb/extract/` 并列，表达「谁都能用、它谁都不依赖」。
这条边界由 `layer_rules.toml` 的一条 `import_deny` 机器守住（设计 §4.6）。

## 为什么零依赖

`page` 渲染是每个请求都跑的路径。纯正则使它可被高频调用，也让「分类器」与
「文案」可以各自被用例独立驱动（一个喂字符串、一个喂代号）。

## 为什么**不**在这里产生文案（设计 §7.3）

文案里要拼一个数字（「已经自动试过 N 次」的 N 来自 `jobs.MAX_ATTEMPTS`）。
若本模块返回整句，它就必须 import `kb.store.jobs` 拿那个常量——零依赖当场
破产，而且「九句互不相同」从结构性质退化成措辞性质，无法机器断言。

## 它读的是自由文本，所以有一条「悄悄退化」的失效模式

任何一处 `error=` 文案改动都可能让某一类静默落到 `other`——不报错、不红灯，
只是信息量变少。防线是 `tests/test_failure_sources.py` 的四条机器判据
（AST 扫模板 + 双向差集 + `other` 白名单 + 核心集不许落 `other`）。
"""

from __future__ import annotations

import re
from typing import Final

#: 九个代号。顺序即 `FETCH_FAILURES` 的书写顺序，不参与判定。
CODES: Final[tuple[str, ...]] = (
    "net",
    "gone",
    "denied",
    "busy",
    "no_text",
    "parse",
    "toolarge",
    "disk",
    "other",
)

#: 哪几类给「重试」按钮。四类不可重试，判据是「用户的下一个动作」而不是技术
#: 分类：对方没有这条（`gone`）/ 没有文字可读（`no_text`）/ 内容认不出
#: （`parse`）/ 页面太大（`toolarge`）——它们的共同点是**再抓一次结果不会变**。
#: 给它们一个「重试」按钮等于让用户反复点一个永远失败的键（PRD US-3）。
RETRYABLE: Final[frozenset[str]] = frozenset({"net", "denied", "busy", "disk", "other"})

#: 从串里抠状态码。`(?!\d)` 不能省：`HTTP 40` 后面跟一个数字的串（例如
#: `HTTP 4040`，畸形但可能存在）不该被读成 404——宁可判不出，也不要判错。
_HTTP_RE = re.compile(r"HTTP\s+(\d{3})(?!\d)")

#: 磁盘满。**排在判定顺序第一位**（设计 §3.2）：它是本机状态，与上游无关，
#: 跨所有抓取路线都可能出现，而其它类的处置都比它更「不可逆」。
_DISK_WORDS: Final[tuple[str, ...]] = (
    "No space left on device",
    "Errno 28",
    "空间不够",
)

#: `parsehub` 的异常类名，**子类在前**（设计 §3.2 第 ③ 步）。
#:
#: ## 为什么顺序重要到必须写死
#:
#: `FallbackError.__str__` 是 `MSG + ":\n" + format_attempts(attempts)`，而
#: `format_attempts` 会**逐层递归**列出每一次尝试的内部异常类名。所以一条真实的
#: 失败串长这样（多层嵌套，父子类名同时出现）：
#:
#: ```
#: 所有解析方式均失败:
#: - 网页直解:
#:   - TimeoutError: 请求超时
#: - 接口兜底:
#:   - LoginRequiredError: 需要登录
#: ```
#:
#: 先判父类 `FallbackError` / `ParseError` 会把这条吃掉 → 归 `parse`
#: （「内容认不出来」，不给重试、只给删掉），而正确动作是「换时间再试」。
#: `denied` 会因此变成**死类**：它在单层串的用例里绿，在真实的多层串里永远
#: 判不出来。所以 `LoginRequiredError` **必须在 `ParseError` / `FallbackError` /
#: `ContentUnavailableError` 之前**。
#:
#: 这条失效模式是本轮唯一一个「本机全绿、真机跑一周后用户发现」的：
#: 模板扫描（`tests/test_failure_sources.py`）用 `ast.unparse` 拿到的是**模板**，
#: 看不到运行时嵌套后的样子，所以只能靠纯单测喂一条多层形状串来守
#: （`tests/test_failure_classify.py::test_多层嵌套的真实串仍判denied`）。
_PARSEHUB_CLASSES: Final[tuple[tuple[str, str], ...]] = (
    # ① 最能改变用户动作的那个必须最前：它给「重试」（可自愈）。
    ("LoginRequiredError", "denied"),
    # ② 以下五个**彼此可以互换**——它们同归 `parse`，先后顺序不影响结果。
    #    不合并成一行是因为「同归一类」是当前口径的巧合，不是结构约束：
    #    将来若把 `ContentUnavailableError`（内容被下架/不可用）单独拆成一类
    #    （它其实更接近 `gone` 而不是 `parse`），拆的人只需要挪这一行，
    #    不需要先拆开一个合并的正则。
    ("UnsupportedError", "parse"),
    ("UnknownPlatform", "parse"),
    ("ContentUnavailableError", "parse"),
    ("InvalidUrlError", "parse"),
    # ③ 父类殿后：它们会同时出现在多层串里，放在前面就会盖住上面的子类。
    ("FallbackError", "parse"),
    ("ParseError", "parse"),
)

#: 体积超限。来源：`kb/extract/article.py` 两处——`:319`（边读边拦）
#: 与 `:426`（注入的 getter 没做守卫时的兜底）。
#:
#: ⚠️ 这一类的判定**排在 `net` 之前**（与排在 `no_text` 之前是同一个理由）：
#: 超限的页面根本不会被抽取，正文必然是 0 字，所以它不该被任何网络词抢走。
#:
#: 曾经这里排在 `net` 之后，而 `_NET_WORDS` 里有一个裸子串 `"0 字节"`——
#: 于是 `页面 9000000 字节超过 8388608 上限` 会被判成 `net`（`9000000` 的末位 0
#: 后面紧跟一个空格，子串匹配命中）。而真实串里的字节数以 `MAX_HTML_BYTES`
#: （8388608）为量级、**几乎必然以 0 结尾**，所以 `toolarge` 整类会失效，
#: 用户拿到一个永远点不动的「重试」。
#:
#: 修法两条一起上（双保险）：① 删掉 `"0 字节"` 这个裸子串（`响应为空` 已经
#: 覆盖它唯一那个产生点）；② 把本类提到 `net` 之前，这样即便将来有人又往
#: `_NET_WORDS` 里加一个会被数字粘上的词，这一类仍然是安全的。
_TOOLARGE_WORDS: Final[tuple[str, ...]] = ("字节上限", "不抽取")

#: 网络层。来源：`kb/extract/article.py:297` 的超时串、
#: `kb/extract/article.py:410` 的 `取 HTML 异常`、`kb/extract/article.py:420`
#: 的 `响应为空（0 字节）`，以及 httpx 的异常类名（`article.py:308` 用
#: `f"{type(exc).__name__}: {exc}"` 拼串，类名一定在）。
#:
#: ## 为什么表里**没有** `"0 字节"`
#:
#: 它是从「响应为空（0 字节）」抠出来的短词，而 `"响应为空"` 已经覆盖了那唯一
#: 一个产生点（全库 grep 确认：只有 `article.py:420`）。留着它只有一个效果：
#: 让**任何以 0 结尾的字节数**都被判成网络故障（见 `_TOOLARGE_WORDS` 的注释）。
#: 一个词有零收益、有一个已实测的害处，就删掉而不是「加个左边界凑合」——
#: 边界正则也能修，但留下一个「必须记住它为什么带正则」的例外，比删掉贵。
#:
#: 其余词逐个核过「会不会被中文数字粘上」：`Timeout` / `ConnectError` /
#: `ConnectTimeout` / `ReadTimeout` / `RemoteProtocolError` / `ProxyError` /
#: `SSL` / `getaddrinfo` 都是英文（中文串里不会紧挨着数字出现），
#: `抓取超时` / `取 HTML 异常` / `响应为空` / `Network is unreachable` 都是完整短语。
_NET_WORDS: Final[tuple[str, ...]] = (
    "抓取超时",
    "Timeout",
    "ConnectError",
    "ConnectTimeout",
    "ReadTimeout",
    "RemoteProtocolError",
    "ProxyError",
    "SSL",
    "getaddrinfo",
    "Network is unreachable",
    "取 HTML 异常",
    "响应为空",
)

#: 没有文字可读。来源：`kb/extract/article.py:440` 的 `正文过短`、
#: `kb/worker/steps.py:182` 的 `无链接可抓`。
#:
#: ⚠️ `正文过短` 那句里含「验证页」，而 PRD §3.1 把「验证页」列在 `denied` 的
#: 判定依据里。**本模块刻意不把 `验证页` 收进 `_DENIED_WORDS`**：全库只有这一处
#: 产生这个词，收进去就会让这一句先被判成 `denied`（给重试），而它按判定顺序
#: 第 ⑥ 步的正确归属是 `no_text`（不给重试）。去掉这个词 `denied` 什么也没损失
#: ——它真正的产生点全是类名（`LoginRequiredError`）与状态码（401/403）。
_NO_TEXT_WORDS: Final[tuple[str, ...]] = ("正文过短", "无链接可抓")

#: 内容认不出来。来源：`kb/extract/router.py:172` / `:182` 的两条、
#: `kb/extract/router.py:167` 的 parsehub 类名兜底串。
#:
#: ⚠️ PRD §3.1 的 `parse` 依据里还有 `不支持` 与 `未知平台` 两个词，本模块
#: **都不收**：
#: - `不支持` 会把 `router.py:146` 的「不支持的链接（只接受 http/https）」
#:   抢过来，而 PRD 自己把那一句登记在 `other`。去掉它 `parse` 也没损失——
#:   `UnsupportedError` 的类名一定出现在串里，第 ③ 步按类名命中。
#: - `未知平台` 不是任何一处文案：真正的产生点是 `UnknownPlatform` 类名。
_PARSE_WORDS: Final[tuple[str, ...]] = (
    "抓取返回空",
    "抓取结果为空",
    "无法解析",
    "解析失败",
    "解析商品",
    "番剧",
)

#: 弱信号，放在最后（设计 §3.2 第 ⑧ 步）。这两个词在串里出现时通常已经是
#: 「对方要求登录/风控」的最后线索，前面几步都判不出来才轮到它们。
_DENIED_WORDS: Final[tuple[str, ...]] = ("需要登录", "账号风控")

#: 判 `gone` 的状态码。这两个是「内容本身不在了」，再抓一次也不会变。
_GONE_STATUS: Final[frozenset[int]] = frozenset({404, 410})
#: 判 `busy` 的状态码。5xx 在下面按区间判，429 单列是因为它语义上属于
#: 「等一下再来」而不是「对面出错」。
_BUSY_STATUS: Final[frozenset[int]] = frozenset({429})


def classify(raw: str) -> str:
    """把一条失败串归到 `CODES` 之一。

    **永不对输入提要求**：`None` 与空串都返回 `other`（设计 §3.4 第 1、2 条）。
    真正没记下原因时如实说「这条没抓成功」比不显示更诚实——用户要的是
    「知道为什么」，而我们确实不知道。

    ## 判定顺序写死在这里，不靠词表顺序碰运气

    | 步 | 判据 | 为什么在这个位置 |
    |---|---|---|
    | ① | 磁盘满 | 本机状态，跨所有路线；「HTTP 404 且临时目录满」必须判 `disk`——`gone` 会让用户去删一条其实还在的内容，误报可重试最坏是多点一次，误报不可重试会让人删掉东西 |
    | ② | `HTTP <三位数>` | 必须先于关键词：`HTTP 403，页面没拿到` 同时含「页面没拿到」这个网络味儿的词，先判关键词会给一个永远 403 的重试按钮 |
    | ③ | parsehub 类名（子类先于父类） | `FallbackError` 是多层嵌套串，父子类名同时出现，先判父类会让 `denied` 变成死类 |
    | ④ | 体积 | **必须在 `net` 之前**：超限页面根本不会被抽取，正文必然是 0 字。曾经排在 `net` 之后 + 词表里有裸子串 `"0 字节"`，导致 `页面 9000000 字节超过…` 被判成 `net`（`toolarge` 整类失效） |
    | ⑤ | 网络 | 抓取层已经把传输异常收成「取 HTML 异常」「抓取超时」「响应为空」三种形状 |
    | ⑥ | 没有文字 | |
    | ⑦ | 认不出来 | |
    | ⑧ | 弱信号（需要登录 / 账号风控） | 只在前面都没命中时才用，避免抢走状态码那条 |
    | ⑨ | 其余 | `other` |

    ② 里 `2xx` / `3xx` **不判**、继续往下走（设计 §3.4 第 4 条）：
    「拿到了响应」已经排除网络问题，这类串只可能来自「拿到了页面但正文不合格」，
    而那一句是 `正文过短` → `no_text`。

    ⚠️ **④ 与设计 §3.2 的步次编号不同**（设计把体积放在第 ⑤ 步、网络在第 ④ 步）。
    调换的理由只有一条：`net` 的词表里有过一个会把数字粘上的裸子串，而 `toolarge`
    的产生点必然带一个以 0 结尾的大数字。设计给 `toolarge` 排 `no_text` 之前的
    理由（「超限页面根本不会被抽取」）同样适用于 `net`——一次抓取要么超限、
    要么不是，两者不该共存；共存时「超限」是更确定、更可解释的那一个。
    """
    text = raw or ""

    # ① 磁盘满
    for word in _DISK_WORDS:
        if word in text:
            return "disk"

    # ② 状态码
    match = _HTTP_RE.search(text)
    if match is not None:
        status = int(match.group(1))
        if status in _GONE_STATUS:
            return "gone"
        if status in _BUSY_STATUS or 500 <= status <= 599:
            return "busy"
        if 400 <= status <= 499:
            return "denied"
        # 2xx / 3xx：不判，继续往下走（见 docstring 末段）

    # ③ parsehub 类名，子类在前（`LoginRequiredError` 必须第一个）
    for class_name, code in _PARSEHUB_CLASSES:
        if class_name in text:
            return code

    # ④ 体积（在 `net` 之前，理由见 docstring 的 ⚠️ 段）
    for word in _TOOLARGE_WORDS:
        if word in text:
            return "toolarge"

    # ⑤ 网络
    for word in _NET_WORDS:
        if word in text:
            return "net"

    # ⑥ 没有文字
    for word in _NO_TEXT_WORDS:
        if word in text:
            return "no_text"

    # ⑦ 认不出来
    for word in _PARSE_WORDS:
        if word in text:
            return "parse"

    # ⑧ 弱信号
    for word in _DENIED_WORDS:
        if word in text:
            return "denied"

    # ⑨ 其余
    return "other"
