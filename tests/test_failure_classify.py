"""失败分类器：九类的正样本、负样本与边界情形（M2-10 T01）。

## 这一组验的是「归类口径」，不是「文案」

文案在 `tests/test_pages_failure.py`（一个喂代号、一个喂字符串，两套用例互相
不知道对方存在，设计 §7.3 的代价换来的正是这个）。

## 边界情形来自设计 §3.4 的六条

| # | 情形 | 定案 |
|---|---|---|
| 1 | `state='failed'` 但 `error` 为 NULL | `other`（调用方传空串，见下面 `classify("")`） |
| 2 | `error` 是空串 | `other` |
| 3 | 同时含 `HTTP 404` 与「磁盘满」 | `disk`（误报可重试的代价远小于误报不可重试） |
| 4 | 串里出现 `HTTP 200` / `HTTP 302` | 不归状态码分支，继续往下判 |
| 5 | 「正文过短（…验证页…）」 | `no_text`，不是 `denied` |
| 6 | 「不支持的链接（只接受 http/https）」 | `other`，不是 `parse` |

第 5、6 条是设计 §3.3 对 PRD 词表的两处修正，本文件用**正面**用例钉住，
`tests/test_failure_sources.py` 用**反向**守卫（那两句必须各自落到登记的代号）。
"""

from __future__ import annotations

import pytest

from kb import failure

#: 九类的正样本。每条都取自抓取层/worker **真实会产生**的串
#: （`tests/test_failure_sources.py` 把每一条都对着源码模板核过一遍）。
_POSITIVE: tuple[tuple[str, str], ...] = (
    ("抓取超时（连接 5s / 读 20s / 总 30s）", "net"),
    ("取 HTML 异常：ConnectTimeout: 连接超时", "net"),
    ("响应为空（0 字节），页面没拿到（已保留链接）", "net"),
    ("ConnectError: [Errno 111] Connection refused", "net"),
    ("HTTP 404，页面没拿到（已保留链接）", "gone"),
    ("HTTP 410，页面没拿到（已保留链接）", "gone"),
    ("HTTP 403，页面没拿到（已保留链接）", "denied"),
    ("HTTP 401，页面没拿到（已保留链接）", "denied"),
    ("HTTP 418，页面没拿到（已保留链接）", "denied"),
    ("HTTP 429，页面没拿到（已保留链接）", "busy"),
    ("HTTP 503，页面没拿到（已保留链接）", "busy"),
    ("HTTP 500，页面没拿到（已保留链接）", "busy"),
    ("正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）", "no_text"),
    ("无链接可抓（纯文字条目）", "no_text"),
    ("抓取返回空（无法解析出任何字段）", "parse"),
    ("抓取结果为空（title 与 raw_url 均缺失）", "parse"),
    ("UnsupportedError: 不支持: 番剧", "parse"),
    ("未知平台 UnknownPlatform: example.com", "parse"),
    ("页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）", "toolarge"),
    ("No space left on device", "disk"),
    ("OSError: [Errno 28] No space left on device", "disk"),
    ("抓取器未注入，无法抓取", "other"),
    ("不支持的链接（只接受 http/https）：ftp://x", "other"),
    ("步骤 ocr 尚未实现（后续轮次才有），先退回队列", "other"),
    # ── M2-07 的三条（无头浏览器兜底）───────────────────────
    # 加它们**不加代号**：`test_九类都有正样本` 断言 `covered == set(CODES)`，
    # 加第十个代号会让那条红——而这正是设计 §1.4 想要的守卫。
    (
        "正文过短（37 字符 < 200），无头浏览器渲染后仍只有 41 字符（已保留链接）",
        "no_text",
    ),
    (
        "页面渲染失败（渲染超时（20 秒）），静态路径只拿到 37 字符（已保留链接）",
        "other",
    ),
    (
        "页面渲染失败（浏览器异常退出（退出码 1）），静态路径只拿到 37 字符（已保留链接）",
        "other",
    ),
    (
        "页面渲染失败（浏览器没吐出任何内容），静态路径只拿到 37 字符（已保留链接）",
        "other",
    ),
    (
        "无头浏览器渲染结果 9000000 字节超过 8388608 上限，不抽取（已保留链接）",
        "toolarge",
    ),
)


@pytest.mark.parametrize(("raw", "expected"), _POSITIVE)
def test_每类的真实串归到正确代号(raw: str, expected: str) -> None:
    assert failure.classify(raw) == expected


# ── 判据 1：九类各有样本，且返回类型收在 CODES 里 ───────────────


def test_九类都有正样本() -> None:
    """少一类的样本，那类就可能整条走偏而没人发现。

    这一条同时是「`CODES` 与样本表没有漂移」的守卫：加了第十个代号而忘了补
    样本，这条会红。
    """
    covered = {code for _, code in _POSITIVE}
    assert covered == set(failure.CODES), (
        f"样本没覆盖：{set(failure.CODES) - covered}；"
        f"样本里有 CODES 之外的代号：{covered - set(failure.CODES)}"
    )


def test_空串与空白都落到other() -> None:
    """设计 §3.4 第 1、2 条：`error` 为 NULL 或空串时如实说「没抓成功」。

    调用方把 `fetch_error is None` 翻成 `classify("")`（见 `pages._failure_block`），
    所以空串这一条是 NULL 情形的实际入口。
    """
    assert failure.classify("") == "other"
    assert failure.classify("   ") == "other"


def test_None也落到other而不是抛异常() -> None:
    """`classify` 的契约是「永不对输入提要求」（`kb/failure.py` 的 docstring）。

    这条防的是「把 `raw or ''` 优化掉」——`in` 一个 None 会抛 `TypeError`，
    而那个异常从页面渲染里冒出来是 500，不是一句「没抓成功」。
    """
    assert failure.classify(None) == "other"  # type: ignore[arg-type]


def test_返回值一定是CODES之一() -> None:
    """类型收口：`pages.FETCH_FAILURES[code]` 的兜底只在运行时生效，
    真正的保证是分类器只可能返回这九个串之一。"""
    samples = [raw for raw, _ in _POSITIVE] + ["", "完全无关的一句话", "HTTP 999"]
    for raw in samples:
        assert failure.classify(raw) in failure.CODES


# ── 判据 6：`验证页` 不进 denied（设计 §3.3 第一处修正）────────


def test_正文过短那句归no_text不是denied() -> None:
    """全库只有一处产生「验证页」——`article.py` 的正文过短。

    把「验证页」当 `denied` 的判据，这一句就会先被抢走，用户拿到一个
    **永远点不动的「重试」**（判定顺序第 ⑧ 步在 ⑥ 之后，所以这里必须靠
    「词表里没有那个词」而不是靠顺序）。
    """
    raw = "正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）"
    assert failure.classify(raw) == "no_text"
    assert "验证页" not in failure._DENIED_WORDS  # noqa: SLF001


# ── 判据 7：`不支持` 不进 parse（设计 §3.3 第二处修正）────────


def test_不支持的链接归other() -> None:
    """`router.py` 的「不支持的链接（只接受 http/https）」是**边界情形**，
    PRD §3.1 把它登记在 `other`——内容是「入口不接受这个协议」，不是
    「内容认不出来」。归 `parse` 会给一个「这条不用再试了 + 删掉」，
    而真实处置是「换一条 http 链接」。
    """
    assert failure.classify("不支持的链接（只接受 http/https）：ftp://x") == "other"
    assert "不支持" not in failure._PARSE_WORDS  # noqa: SLF001


def test_类名那条仍然命中parse() -> None:
    """去掉宽词 `不支持` 之后 `parse` 什么也没损失：`UnsupportedError` 的
    **类名**一定出现在串里（`router.py` 用 `f"{type(exc).__name__}: {exc}"` 拼）。"""
    assert failure.classify("UnsupportedError: 不支持: 番剧") == "parse"


# ── 判据 8：磁盘满在最前 ────────────────────────────────────


@pytest.mark.parametrize(
    "raw",
    [
        "No space left on device",
        "OSError: [Errno 28] No space left on device",
        "临时目录空间不够",
        # 与状态码并存时 **必须** 判 disk（设计 §3.4 第 3 条）：
        # `gone` 会让用户去删一条其实还在的内容，而 `disk` 给的是
        # 「清回收站再重试」——误报可重试最坏是多点一次。
        "HTTP 404，No space left on device",
        "HTTP 503，Errno 28",
    ],
)
def test_磁盘满永远排在最前(raw: str) -> None:
    assert failure.classify(raw) == "disk"


# ── 判据 9：2xx / 3xx 不归状态码分支 ──────────────────────────


def test_以0结尾的字节数不许被当成0字节() -> None:
    """**这一条是实测出来的坑，不是假想。**

    `article.py:426` 的体积串是 `页面 9000000 字节超过 8388608 上限，不抽取`。
    若把 `0 字节` 写成子串匹配，它会在**任何以 0 结尾的字节数**上命中
    （9000000 的末位 0 后面紧跟一个空格），于是 `toolarge` 被抢成 `net`
    ——用户拿到一个永远点不动的重试，而真实处置是「删掉」。

    那个数以 `MAX_HTML_BYTES`（8388608）为量级，几乎必然以 0 结尾，所以
    这不是理论风险：`toolarge` 这一类会**整类失效**。

    ## 两种形状都要验

    尾 0（9000000）与尾 5（9500000）两两组合，防「只修了尾 0 这一种」。
    """
    assert (
        failure.classify("页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）")
        == "toolarge"
    )
    assert (
        failure.classify("页面 9500000 字节超过 8388608 上限，不抽取（已保留链接）")
        == "toolarge"
    )
    assert failure.classify("页面 1000000 字节超过 8388608 上限，不抽取") == "toolarge"
    assert failure.classify("页面 2000000 字节超过 8388608 上限，不抽取") == "toolarge"
    # 真正的 0 字节仍然归 net（`响应为空` 覆盖它，不靠 `0 字节` 这个短词）
    assert failure.classify("响应为空（0 字节），页面没拿到（已保留链接）") == "net"


def test_词表里没有会被数字粘上的裸子串() -> None:
    """结构守卫：`0 字节` 这个短词**已经删掉**，不许回来。

    它的唯一收益（覆盖 `article.py:420`）已经被更长的 `响应为空` 吃掉了，
    而它有一个已实测的害处（见上一条）。一个词零收益、一个害处，
    正确做法是删掉，而不是「加个左边界正则凑合」——后者会给词表留下一个
    「必须记住它为什么带正则」的例外。

    `test_failure_sources.py` 的模板扫描看不到这件事：它验的是「每条模板归到
    哪个代号」，而 `0 字节` 是一个**跨模板误伤**的词——它不属于任何一条模板。
    """
    assert "0 字节" not in failure._NET_WORDS  # noqa: SLF001
    # 也不许以别的形式藏在任何词表里
    for table in (
        failure._NET_WORDS,  # noqa: SLF001
        failure._TOOLARGE_WORDS,  # noqa: SLF001
        failure._NO_TEXT_WORDS,  # noqa: SLF001
        failure._PARSE_WORDS,  # noqa: SLF001
        failure._DENIED_WORDS,  # noqa: SLF001
        failure._DISK_WORDS,  # noqa: SLF001
    ):
        assert "0 字节" not in table


def test_体积判定排在网络之前() -> None:
    """结构守卫：`toolarge` 必须比 `net` 先判（双保险的第二条）。

    即便将来有人又往 `_NET_WORDS` 里加一个会被数字粘上的词，这个顺序也能
    保住 `toolarge`——因为超限的页面根本不会被抽取，正文必然是 0 字，
    它不该被任何网络词抢走。

    判据用「一句话里同时含超限词与网络词时判 `toolarge`」表达，而不是断言
    源码里的行号顺序（后者会被无关重构弄红）。上面有专测覆盖「数字粘上」
    这一种，这一条覆盖「其余任何网络词共存」那一种。
    """
    raw = "页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）ConnectTimeout"
    assert failure.classify(raw) == "toolarge"


def test_拿到响应但正文不合格归no_text() -> None:
    """设计 §3.4 第 4 条：「拿到了响应」已排除网络问题，这类串只可能来自
    「拿到了页面但正文不合格」，而那一句是 `正文过短` → `no_text`。

    若把 `HTTP 200` 也当状态码判，它会走到「其它 4xx 之外」的兜底，
    结果取决于兜底写在哪——那正是「按表顺序碰运气」。
    """
    raw = "HTTP 200，正文过短（37 字符 < 200），可能是验证页或空壳页"
    assert failure.classify(raw) == "no_text"
    assert failure.classify("HTTP 302，正文过短（37 字符 < 200）") == "no_text"


def test_只有状态码没有其它线索时落到other() -> None:
    """`HTTP 200，页面没拿到` 这种串在今天的代码里不存在（2xx 不会走失败
    分支），但判定顺序必须能自洽地处理它：不归状态码 → 关键词都不命中 →
    `other`（给重试）。判 `gone` 才是错的。"""
    assert failure.classify("HTTP 200，页面没拿到（已保留链接）") == "other"


# ── 判据 3 / 判据 5 的另一半：状态码细分与 parsehub 子类优先 ──────


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("404", "gone"),
        ("410", "gone"),
        ("401", "denied"),
        ("403", "denied"),
        ("429", "busy"),
        ("418", "denied"),
        ("500", "busy"),
        ("503", "busy"),
        ("599", "busy"),
    ],
)
def test_状态码细分(status: str, expected: str) -> None:
    assert failure.classify(f"HTTP {status}，页面没拿到（已保留链接）") == expected


def test_子类名先于父类名判() -> None:
    """`FallbackError.__str__` 会逐层列出每次尝试，父子类名会同时出现。

    先判父类 `ParseError` 会把 `LoginRequiredError` 全吃掉，`denied` 变成死类
    ——用户看到「内容认不出来」（不给重试），而真实原因是「要登录」（可重试）。
    """
    raw = "FallbackError: 全部失败: LoginRequiredError: 需要登录: ParseError: x"
    assert failure.classify(raw) == "denied"
    assert failure.classify("FallbackError: ParseError: 结构不符") == "parse"


#: 一条**多层嵌套**的真实 `FallbackError` 形状串。
#:
#: `FallbackError.__str__` 是 `MSG + ":\n" + format_attempts(attempts)`，而
#: `format_attempts` 会**逐层递归**列出每一次尝试的内部异常类名。所以真实串
#: 通常长这样（父子类名同时出现、带换行与缩进）：
_NESTED_LOGIN_REQUIRED = """所有解析方式均失败:
- 网页直解:
  - TimeoutError: 请求超时
- 接口兜底:
  - LoginRequiredError: 需要登录"""

_NESTED_PARSE_ERROR = """所有解析方式均失败:
- 网页直解:
  - ParseError: 结构不符
- 接口兜底:
  - UnsupportedError: 不支持: 番剧"""


def test_多层嵌套的真实串仍判denied() -> None:
    """**本轮唯一一个「本机全绿、真机跑一周后用户发现」的失效模式。**

    单层串的用例全都会过：`"LoginRequiredError: 需要登录"` 里没有父类名，
    怎么排都对。而真实失败串是多层嵌套的——`TimeoutError`（网络）与
    `LoginRequiredError`（要登录）与父类 `FallbackError` **在同一个串里**。

    判定顺序错一步的后果：先判 `FallbackError` / `ParseError` → 归 `parse`
    （「内容认不出来」，不给重试、只给「删掉」）→ 用户把一条其实换个时间就能
    抓到的内容删掉了。正确动作是「换时间再试」。

    ⚠️ **这条必须写在纯单测里，不能只靠 `test_failure_sources.py`**：
    模板扫描用 `ast.unparse` 拿到的是**模板**（`{…}: {…}`），它看不到运行时
    嵌套后的样子——它只能证明「某条模板归到了某个代号」，证明不了「一个带
    换行与缩进的真实串归到了哪个代号」。
    """
    assert failure.classify(_NESTED_LOGIN_REQUIRED) == "denied"


def test_多层嵌套里父类在前子类在后也判denied() -> None:
    """**父子类名的出现顺序在真实串里是不确定的**。

    `format_attempts` 按尝试顺序列出，而「哪一次尝试先跑」取决于路由与降级
    策略——`FallbackError` 这个父类名通常在最前（它自己那行），子类名在后；
    但也可能反过来（内层异常先被 `str()` 展开）。**判定顺序不能依赖串里的
    文本顺序**，只能依赖词表的优先级。

    所以这条把父类名放在最前面，验「即便它先出现，也不许盖住子类」。
    """
    parent_first = (
        "FallbackError: 所有解析方式均失败:\n"
        "  ParseError: 结构不符\n"
        "  LoginRequiredError: 需要登录"
    )
    assert failure.classify(parent_first) == "denied"


def test_多层嵌套里没有登录类名时归parse() -> None:
    """对照用例：去掉 `LoginRequiredError`，同形状的串该归 `parse`。

    没有这条，「无论什么串都判 denied」也能让上面两条绿——那就是把
    `LoginRequiredError` 写成了一个恒真的判据。
    """
    assert failure.classify(_NESTED_PARSE_ERROR) == "parse"


def test_嵌套串里的网络词不抢denied() -> None:
    """嵌套串里 `TimeoutError`（网络）与 `LoginRequiredError`（要登录）共存。

    设计把类名判定（第 ③ 步）排在网络关键词（第 ⑤ 步）之前，正是为了这个：
    一条串里既有「某一次尝试超时」又有「另一次要登录」时，用户的动作是
    **换时间或登录后再试**（`denied` 给重试），而不是「查我的网络」。
    """
    assert "TimeoutError" in _NESTED_LOGIN_REQUIRED
    assert failure.classify(_NESTED_LOGIN_REQUIRED) == "denied"


def test_需要登录与账号风控是最后的弱信号() -> None:
    """第 ⑧ 步：这两个词只在前面都没命中时才用。

    若把它们提到状态码之前，`HTTP 404，需要登录` 会归 `denied`（给重试），
    而真实结论是这条内容已经不在了。
    """
    assert failure.classify("需要登录") == "denied"
    assert failure.classify("账号风控") == "denied"
    assert failure.classify("HTTP 404，需要登录") == "gone"


# ── 判据 10：零依赖（AST 断言）───────────────────────────────


def test_分类器的import集合只有标准库的三样() -> None:
    """`layer_rules.toml` 那条 `import_deny` 是主防线（`eng_checks --arch` 生效），
    这条是副防线：它比规则更严（规则只能禁列出的模块，这里能白名单）。

    最容易被图省事的写法是 `from kb.store.jobs import MAX_ATTEMPTS`——为了给
    「已试过 3 次」拼数字。那条写法会让「纯函数、零依赖」当场失效，
    且不会有任何报错。
    """
    assert _imports_of("kb/failure.py") <= {"__future__", "re", "typing"}


def _imports_of(relpath: str) -> set[str]:
    """收集一个模块的全部绝对 import（含 `from x import y` 的 x）。"""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    tree = ast.parse((root / relpath).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])
    return found


# ── 可重试性四分法（PRD §3.1 / 设计 §3.1）──────────────────────


def test_可重试性恰好在可重试的五个代号上() -> None:
    """判据是「用户的下一个动作」，不是技术分类：
    `gone` / `no_text` / `parse` / `toolarge` 的共同点是**再抓一次结果不会变**。
    """
    assert set(failure.RETRYABLE) == {"net", "denied", "busy", "disk", "other"}
    assert set(failure.CODES) - set(failure.RETRYABLE) == {
        "gone",
        "no_text",
        "parse",
        "toolarge",
    }


def test_可重试集合是CODES的子集() -> None:
    """防「给 `RETRYABLE` 加了一个拼错的代号」——那时 `pages` 会把它当
    不可重试处理，用户永远看不到重试按钮，而没有任何东西会报错。"""
    assert set(failure.RETRYABLE) <= set(failure.CODES)
