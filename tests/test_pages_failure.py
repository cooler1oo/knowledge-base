"""列表行的失败原因渲染 + 前端交互 + 九句文案（M2-10 T05 判据 1–8）。

## 两组东西，坏起来的原因不同

| 组 | 验什么 | 坏了会怎样 |
|---|---|---|
| 渲染（判据 1–5、7） | `_item_row` 对四种 jobs 形状各输出什么 | 用户看到错误的那句话，或该有的按钮消失 |
| 文案（判据 6） | 九个代号各一句中文、互不相同、不含技术词 | 用户看到「HTTP 404」或两句一样的文案 |
| 交互（判据 8） | JS 里有几个动作函数、几个 `fetch` | 同一个动作写两遍，或某个按钮点了没反应 |

## 判据 4 是这一组最重要的

**原始失败串一个字都不许出现在首页 HTML 里**（PRD §7 M2-10-06）。理由不是
安全问题（单用户、串里没有凭证），是排版与可读性：串里带完整 URL（会撑坏
列表行）、带英文类名与多行文本（`FallbackError.__str__` 是多行结构）、是英文。
对非技术用户是噪音。这条逐条对四种形状都验一次。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from kb import failure
from kb.api import pages
from kb.store.items import ItemSummary

#: 原始串里**绝对不许**出现在 HTML 里的片段。五条对应 PRD §3 的五条理由。
_RAW_LEAKS: tuple[str, ...] = (
    "HTTP",  # 状态码前缀
    "404",  # 具体状态码
    "ConnectTimeout",  # 英文异常类名
    "FallbackError",
    "Cookie",
    "://",  # URL
    "字节",
    "字符",  # 原始串里的量词（「9000000 字节」「37 字符」）
)


def _summary(**kwargs: object) -> ItemSummary:
    """造一条 `ItemSummary`。只填被测字段，其余给安全的默认值。

    与 `tests/test_pages_upload.py::_summary` 同一手法——`ItemSummary` 的两个
    新字段有默认值正是为了让那边**一行都不用改**。
    """
    base: dict[str, object] = {
        "id": 7,
        "kind": "link",
        "url": "https://v.douyin.com/abc/",
        "title": "一条抖音",
        "source_domain": "douyin.com",
        "saved_at": datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        "status": "failed",
        "read_status": "unread",
    }
    base.update(kwargs)
    return ItemSummary(**base)  # type: ignore[arg-type]


# ── 判据 1：不可重试类渲染「不用再试了」+「删掉」 ──────────────


def test_对方没有这条时给删掉不给重试() -> None:
    """PRD US-3：「我不想被一个没用的按钮耍」。

    `gone` 是「内容本身不在了」，再抓一次结果不会变——给重试等于让用户反复点
    一个永远失败的键。
    """
    row = pages._item_row(  # noqa: SLF001
        _summary(fetch_failed=True, fetch_error="HTTP 404，页面没拿到（已保留链接）")
    )
    assert "对方网站上这条已经没有了" in row
    assert "这条不用再试了" in row
    assert 'data-kb-action="delete"' in row
    assert 'data-kb-action="retry"' not in row
    # 「已经自动试过 N 次」只在可重试类显示——两个说法会打架
    assert "已经自动试过" not in row


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (
            "正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）",
            "这条里没有能读的文字（视频没字幕，或页面是空壳）",
        ),
        (
            "抓取返回空（无法解析出任何字段）",
            "这条的内容认不出来（页面结构不认识，或这种内容还支持不了）",
        ),
        (
            "页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）",
            "这个页面太大，抓不下来",
        ),
    ],
)
def test_四类不可重试都给删掉(raw: str, reason: str) -> None:
    """`gone` / `no_text` / `parse` / `toolarge` 四类共用同一套动作与同一句
    固定说明（`FETCH_NO_RETRY_HINT`）——原因句已经把「为什么」说清了。"""
    row = pages._item_row(_summary(fetch_failed=True, fetch_error=raw))  # noqa: SLF001
    assert reason in row
    assert "这条不用再试了" in row
    assert 'data-kb-action="delete"' in row
    assert 'data-kb-action="retry"' not in row


# ── 判据 2：可重试类渲染次数 + 重试按钮 ────────────────────────


def test_网络失败给次数与重试按钮() -> None:
    """判据 2。N 从 `jobs.MAX_ATTEMPTS` 拼（PRD §7 M2-10-08），不写字面量。"""
    row = pages._item_row(  # noqa: SLF001
        _summary(fetch_failed=True, fetch_error="取 HTML 异常：ConnectTimeout: 超时")
    )
    from kb.store import jobs

    assert "没能连上对方网站（网络不通或太慢）" in row
    assert f"已经自动试过 {jobs.MAX_ATTEMPTS} 次" in row
    assert 'data-kb-action="retry"' in row
    assert 'data-kb-action="delete"' not in row
    assert "这条不用再试了" not in row


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("HTTP 403，页面没拿到（已保留链接）", "对方网站不让抓，可能要登录或过验证"),
        ("HTTP 429，页面没拿到（已保留链接）", "对方网站现在忙不过来"),
        (
            "OSError: [Errno 28] No space left on device",
            "平板空间不够了，先清一下回收站",
        ),
        ("抓取器未注入，无法抓取", "这条没抓成功"),
    ],
)
def test_五类可重试都给次数与重试(raw: str, reason: str) -> None:
    """`net` / `denied` / `busy` / `disk` / `other` 五类的共同点是
    **再抓一次结果可能不同**。"""
    row = pages._item_row(_summary(fetch_failed=True, fetch_error=raw))  # noqa: SLF001
    assert reason in row
    assert "已经自动试过" in row
    assert 'data-kb-action="retry"' in row
    assert 'data-kb-action="delete"' not in row


def test_次数用常量而不是硬编码的三() -> None:
    """**防「顺手写个 3」**（PRD §7 M2-10-08 的原文要求）。

    用常量表达的是「系统还会自动试几次」这个产品承诺，不是「这条历史上一共
    失败了几次」这个统计量——归零之后这两个量已经不同了，用常量不会撒谎。
    """
    from kb.store import jobs

    row = pages._item_row(  # noqa: SLF001
        _summary(fetch_failed=True, fetch_error="抓取超时（连接 5s / 读 20s / 总 30s）")
    )
    assert "已经自动试过 3 次" in row
    assert jobs.MAX_ATTEMPTS == 3, "常量与文案里的数字必须一致"


# ── 判据 3：没有抓取失败的行不含任何 kb-fail 类名 ────────────────


def test_没有抓取失败的行不含任何失败块() -> None:
    """含 `status='failed'` 但 `fetch_failed=False` 的条目（摘要失败那类）。

    **PRD §6 的边界表写死**：这类条目本轮「长得跟今天完全一样」，不许出现
    原因句、按钮或次数行。
    """
    row = pages._item_row(_summary(status="done", fetch_failed=False))  # noqa: SLF001
    assert "kb-fail" not in row
    assert "data-kb-action" not in row


def test_摘要失败的条目也不含失败块() -> None:
    """`status='failed'` 但没有任何 failed 的 fetch 任务。

    这条是「两列而不是一列」的可见后果：只用 `fetch_error` 判的话，这类条目
    的 `fetch_error` 也是 `None`，看不出区别；而 `fetch_failed=False` 才是
    唯一能说清「这条不是抓取失败」的东西。
    """
    row = pages._item_row(_summary(status="failed", fetch_failed=False))  # noqa: SLF001
    assert "kb-fail" not in row
    # 徽标仍然是「失败」（PRD §4.6：徽标不改）
    assert ">失败<" in row
    assert "badge fail" in row


def test_fetch_error有值但fetch_failed为假时不渲染() -> None:
    """判据以 `fetch_failed` 为准，不是「`fetch_error` 非空」。

    这种形状在真实库里不该出现（两列来自同一批行），但它守的是判据本身：
    若有人把条件写成 `if item.fetch_error:`，这一条立刻红。
    """
    row = pages._item_row(  # noqa: SLF001
        _summary(fetch_failed=False, fetch_error="HTTP 404，页面没拿到（已保留链接）")
    )
    assert "kb-fail" not in row


def test_fetch失败但error为空时仍渲染原因句() -> None:
    """设计 §3.4 第 1、2 条：真因不明时如实说「这条没抓成功」，比不显示更诚实。

    US-1 要的是「知道为什么」；我们确实不知道的时候，说「没抓成功」是唯一
    不撒谎的回答。
    """
    row = pages._item_row(_summary(fetch_failed=True, fetch_error=None))  # noqa: SLF001
    assert "这条没抓成功" in row
    assert 'data-kb-action="retry"' in row


# ── 判据 4：原始串一个字都不出现在 HTML 里 ────────────────────

_RAW_SAMPLES: tuple[str, ...] = (
    "HTTP 404，页面没拿到（已保留链接）",
    "取 HTML 异常：ConnectTimeout: 连接超时",
    "正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）",
    "FallbackError: 全部失败: LoginRequiredError: 需要登录: ParseError: x",
    "ContentUnavailableError: 作品不可用: 解析视频信息失败: https://v.douyin.com/abc/",
    "页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）",
)


@pytest.mark.parametrize("raw", _RAW_SAMPLES)
def test_原始串不出现在行的HTML里(raw: str) -> None:
    """判据 4（PRD §7 M2-10-06）。**逐条对每种形状都验一次。**

    理由不是安全（单用户、串里没凭证），是排版与可读性：串带完整 URL 会撑坏
    列表行、带英文类名与多行文本对非技术用户是噪音、且是英文。
    """
    row = pages._item_row(_summary(fetch_failed=True, fetch_error=raw))  # noqa: SLF001
    for leak in _RAW_LEAKS:
        assert leak not in row, f"原始串的「{leak}」漏进了 HTML：{row}"


@pytest.mark.parametrize("raw", _RAW_SAMPLES)
def test_原始串不出现在整页HTML里(raw: str) -> None:
    """判据 4 的整页版：**那一整条原始串**不许出现在页面里。

    判据比「行里」更弱一档（`HTTP` 这种片段在页面上合法存在——M1-01 的保存
    失败提示里有「保存失败（HTTP 500）」），所以这里断言的是**整串**，而不是
    逐个片段。这也正是 PRD §7 M2-10-06 的原文口径：「原始失败串**不出现在**
    首页 HTML 里」。

    整页版存在的理由：失败原因只该出现在行里。多一条渲染路径（比如顶部汇总
    行把所有原因拼起来）就会漏——那种写法在加「最近 20 条里有 N 条没抓成功」
    汇总行时最自然（PRD §4.5 是 P1，本轮不做）。
    """
    html_text = pages.home_page(
        "u", {"ok": True}, [_summary(fetch_failed=True, fetch_error=raw)]
    )
    assert raw not in html_text, f"整页 HTML 里出现了整条原始串：{raw!r}"
    # 整页里也不许出现 URL 与英文类名（这两样无论出现在哪都是错的）
    assert "://" not in html_text.replace("https://none.invalid", "")
    for token in ("ConnectTimeout", "FallbackError", "ContentUnavailableError"):
        assert token not in html_text, f"整页 HTML 里出现英文类名「{token}」"


def test_原始串里的URL与中文前缀都不出现() -> None:
    """额外一条：`不支持的链接（只接受 http/https）：{url}` 里的 URL。

    `router.py` 拼这一句时只截 80 字符，但一个 80 字符的 URL 仍然会撑坏一行。
    """
    raw = "不支持的链接（只接受 http/https）：ftp://example.invalid/" + "x" * 200
    row = pages._item_row(_summary(fetch_failed=True, fetch_error=raw))  # noqa: SLF001
    assert "example.invalid" not in row
    assert "ftp://" not in row
    # 它归 other（设计 §3.3 第二处修正），所以给重试
    assert "这条没抓成功" in row


# ── 判据 5：E-23 红条与 role="alert" 的回归守卫 ────────────────


def test_首页红条出现次数与改动前相同() -> None:
    """E-23 判据 9 的 grep 依赖：`kb-alert-banner` 这个类名**不许被本轮改动**。

    计数而不是「存在」：一条链接 404 让首页多亮一个红条，用户会以为系统坏了
    ——所以「多了一个」与「少了一个」都要红。
    """
    without = pages.home_page("u", {"ok": True})
    assert without.count("kb-alert-banner") == 5, (
        "无告警时 `kb-alert-banner` 的出现次数变了（CSS 里 4 处 + 样式引用 1 处）"
    )
    assert without.count('role="alert"') == 0

    with_alert = pages.home_page("u", {"alertsOpen": 2, "alertsWorst": "crit"})
    assert with_alert.count("kb-alert-banner") == 6
    assert with_alert.count('role="alert"') == 1, (
        '`role="alert"` 只许在 alert_banner 里出现一次'
    )


def test_失败块不使用role_alert也不用kb_alert_banner类名() -> None:
    """本轮新增的任何界面元素**不许用**那两个名字（PRD §1.2 的明文）。"""
    row = pages._item_row(  # noqa: SLF001
        _summary(fetch_failed=True, fetch_error="HTTP 404，页面没拿到（已保留链接）")
    )
    assert 'role="alert"' not in row
    assert "kb-alert-banner" not in row


def test_失败块用kB_fail前缀的类名() -> None:
    """三个类名各自管一件事：原因句 / 动作行 / 行内错误位。"""
    row = pages._item_row(  # noqa: SLF001
        _summary(fetch_failed=True, fetch_error="HTTP 404，页面没拿到（已保留链接）")
    )
    assert 'class="kb-fail"' in row
    assert 'class="kb-fail-actions"' in row
    assert 'class="kb-item-err"' in row


# ── 判据 7：徽标与副标题不改（PRD §4.6）──────────────────────


@pytest.mark.parametrize(
    ("status", "label", "css"),
    [
        ("pending", "待处理", "wait"),
        ("running", "处理中", "busy"),
        ("done", "已完成", "done"),
        ("failed", "失败", "fail"),
    ],
)
def test_徽标文案与配色一个字不改(status: str, label: str, css: str) -> None:
    """PRD §4.6：「状态徽标：四个字与配色都不改」。"""
    row = pages._item_row(_summary(status=status))  # noqa: SLF001
    assert f">{label}<" in row
    assert f"badge {css}" in row


def test_副标题逻辑不改() -> None:
    """PRD §4.6：`文件` / `图片` / 域名 / `纯文字` 四种回落都不改。"""
    assert "douyin.com" in pages._item_row(_summary(source_domain="douyin.com"))  # noqa: SLF001
    assert "文件" in pages._item_row(  # noqa: SLF001
        _summary(kind="file", source_domain="")
    )
    assert "图片" in pages._item_row(  # noqa: SLF001
        _summary(kind="image", source_domain="")
    )
    assert "纯文字" in pages._item_row(  # noqa: SLF001
        _summary(kind="text", source_domain="")
    )


# ── 判据 6：九句文案的六条同型断言（PRD §7 M2-10-07）───────────


def test_九个代号都有文案() -> None:
    """表的键集合与 `failure.CODES` **完全相等**。

    多一个键 = 有句文案永远不会被用到；少一个键 = 某个代号落到
    `FETCH_FAILURES["other"]` 的兜底，用户看到错误的那句话。
    """
    assert set(pages.FETCH_FAILURES) == set(failure.CODES)


def test_每句都是中文() -> None:
    for code, message in pages.FETCH_FAILURES.items():
        assert re.search(r"[\u4e00-\u9fff]", message), (
            f"{code} 的文案里没有中文：{message!r}"
        )


def test_九句互不相同() -> None:
    """同一处境两种措辞只在用户看到不一致时才会被发现——所以机器断言。"""
    assert len(set(pages.FETCH_FAILURES.values())) == 9


def test_不含三位数字状态码() -> None:
    """用户非技术背景，「HTTP 404」对他不是一句话。"""
    for code, message in pages.FETCH_FAILURES.items():
        assert not re.search(r"\b\d{3}\b", message), (
            f"{code} 的文案里出现状态码：{message!r}"
        )


@pytest.mark.parametrize(
    "word", ["HTTP", "Error", "Exception", "http", "://", "Cookie", "Timeout"]
)
def test_不含英文技术词(word: str) -> None:
    """`tests/test_pages_upload.py` 那六条同型断言的第一条（M1-03 定下的口径）。"""
    for code, message in pages.FETCH_FAILURES.items():
        assert word not in message, f"{code} 的文案里出现 {word}: {message!r}"


@pytest.mark.parametrize("word", ["字节", "字符", "timeout", "errno"])
def test_不含原始串的片段(word: str) -> None:
    """原始串里的量词与英文词都不许进文案。

    `disk` 那句含「空间」是允许的（那是给人看的词）；`no_text` 含「字幕」也允许。
    """
    for code, message in pages.FETCH_FAILURES.items():
        assert word not in message, f"{code} 的文案里出现 {word}: {message!r}"


def test_九句都能被分类器覆盖到() -> None:
    """反向守卫：每个代号都有一条**能被真实串判出来**的路径。

    只有表里有九句而 `classify` 永远不会返回其中一个时，那句是死文案。
    这里用「每个代号至少有一条来自 `test_failure_classify` 的样本形状」表达，
    真正的模板级守卫在 `tests/test_failure_sources.py`。
    """
    samples = {
        "net": "抓取超时（连接 5s / 读 20s / 总 30s）",
        "gone": "HTTP 404，页面没拿到（已保留链接）",
        "denied": "HTTP 403，页面没拿到（已保留链接）",
        "busy": "HTTP 503，页面没拿到（已保留链接）",
        "no_text": "正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）",
        "parse": "抓取返回空（无法解析出任何字段）",
        "toolarge": "页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）",
        "disk": "No space left on device",
        "other": "抓取器未注入，无法抓取",
    }
    assert set(samples) == set(failure.CODES)
    for code, raw in samples.items():
        assert failure.classify(raw) == code, f"{raw!r} 没归到 {code}"


def test_可重试性决定给哪套动作() -> None:
    """九类分成两套界面，切分点必须恰好是 `failure.RETRYABLE`。

    这条把「哪些类给重试」与「哪些类判可重试」绑在一起——两处各写一份清单
    必然漂移，而漂移的表现是某个类拿到一个永远点不动的按钮。
    """
    for code in failure.CODES:
        row = pages._item_row(  # noqa: SLF001
            _summary(fetch_failed=True, fetch_error=_raw_for(code))
        )
        if code in failure.RETRYABLE:
            assert 'data-kb-action="retry"' in row, f"{code} 应该给重试"
            assert "已经自动试过" in row
        else:
            assert 'data-kb-action="delete"' in row, f"{code} 应该给删掉"
            assert "这条不用再试了" in row


def _raw_for(code: str) -> str:
    """每个代号一条**真实**串（与上一条用例同源）。"""
    return {
        "net": "抓取超时（连接 5s / 读 20s / 总 30s）",
        "gone": "HTTP 404，页面没拿到（已保留链接）",
        "denied": "HTTP 403，页面没拿到（已保留链接）",
        "busy": "HTTP 503，页面没拿到（已保留链接）",
        "no_text": "无链接可抓（纯文字条目）",
        "parse": "抓取返回空（无法解析出任何字段）",
        "toolarge": "页面 9000000 字节超过 8388608 上限，不抽取（已保留链接）",
        "disk": "No space left on device",
        "other": "抓取器未注入，无法抓取",
    }[code]


# ── 判据 8：JS 的动作函数与 fetch 次数 ─────────────────────────


@pytest.fixture
def script() -> str:
    html_text = pages.home_page("u", {"ok": True})
    start = html_text.index("<script>")
    end = html_text.index("</script>")
    return html_text[start:end]


def _code_lines(block: str) -> str:
    """去掉 `//` 注释行与 CSS 块。

    **不是为好看**：注释里写了「不许照抄 `out` 的发完就跳转」这类话，
    对整块做 `count()` 会把注释当成代码，断言就成了笑话。CSS 里也比比皆是
    `fetch` / `role` 字样。
    """
    kept = [line for line in block.splitlines() if not line.strip().startswith("//")]
    return "\n".join(kept)


def test_只有一个retryOne与一个deleteOne(script: str) -> None:
    """判据 8 的一半：同一个动作不许写两遍。

    两遍的后果不是重复代码，是**两个入口行为不一致**——其中一个没写
    `disabled`，用户在慢网络下会连点出一串请求。
    """
    code = _code_lines(script)
    assert code.count("function retryOne") == 1
    assert code.count("function deleteOne") == 1


def test_fetch_api_items出现恰好两次(script: str) -> None:
    """判据 8 的另一半：retry 与 delete 各一次，不多不少。

    多出来的那次最可能来自「又给某个按钮单独写了一份请求」。
    """
    assert script.count("fetch('/api/items/'") == 2


def test_删除用DELETE重试用POST(script: str) -> None:
    """方法不能写反：`DELETE` 是软删进回收站（既有端点），`POST /retry` 是重排队。

    写反的后果是「点重试把内容删了」——而软删是可恢复的，所以它不会立刻
    引起警觉，只会让用户觉得「重试之后列表少了一条」。
    """
    code = _code_lines(script)
    assert "{{method: 'POST'}}" in script or "{method: 'POST'}" in code
    assert "{{method: 'DELETE'}}" in script or "{method: 'DELETE'}" in code


def test_有confirm且说明了能找回(script: str) -> None:
    """PRD §4.2：`confirm` 文案 `删掉这一条？删了可以在回收站找回来`。

    「能找回来」这一句不能省：不说用户会以为不可逆，于是不敢点，而他真正
    想做的就是让这条消失。
    """
    assert "window.confirm(KB_DELETE_CONFIRM)" in script
    assert pages.FETCH_DELETE_CONFIRM == "删掉这一条？删了可以在回收站找回来"


def test_confirm在发请求之前(script: str) -> None:
    """先发后问等于已经把东西删了才问用户要不要删。

    用「`confirm` 的位置在 `fetch(` 之前」表达，而不是断言两个函数体的顺序
    ——后者会因为函数定义顺序变化而误报。
    """
    body = script[script.index("async function deleteOne") :]
    body = (
        body[: body.index("async function") + 1]
        if "async function" in body[1:]
        else body
    )
    assert body.index("window.confirm") < body.index("fetch('/api/items/'")


def test_事件委托一次绑定(script: str) -> None:
    """一页可能 20 个按钮。委托的收益是**不用在 HTML 里拼 id**。"""
    code = _code_lines(script)
    assert "document.addEventListener('click'" in code
    assert "closest('[data-kb-action]')" in code
    assert code.count("addEventListener('click', (ev) =>") == 1


def test_401跳登录页与uploadOne同口径(script: str) -> None:
    """与既有上传那条路径同一个动作：`location.replace('/login')`。

    不写行内红字：会话过期不是「这条内容有问题」，而红字会让用户去查内容。
    """
    assert "location.replace('/login')" in script


def test_成功与alreadyQueued都reload(script: str) -> None:
    """PRD §4.3：200 的两种结局（`retried:true` / `alreadyQueued:true`）
    对用户是同一件事「已经在处理了」，所以只有 reload 一条路径。

    判据是 `(r) => r.ok`——`r.ok` 覆盖全部 2xx，不做字段级判断。
    """
    assert "(r) => r.ok" in script
    assert "location.reload()" in script


def test_删除把404也当完成(script: str) -> None:
    """删除把 404 当成功：这条已经不在了（别处删了/恢复了），结果与用户意图一致。

    而重试不把 404 当成功——那时用户该看到「没有这条」。
    """
    assert "r.ok || r.status === 404" in script


def test_不写credentials_include(script: str) -> None:
    """同源 `fetch` 默认 `credentials: 'same-origin'`，Cookie 自动带。

    写 `include` 是同源请求不需要的，且它要求服务端 CORS 许可——多写一个字
    就多一个可能失效的地方。
    """
    assert "credentials" not in script


def test_行内错误位按id定位不用ce(script: str) -> None:
    """每一条内容有自己的错误位。

    用 `#ce`（上传的提示位）会让两个来源串味：一次上传失败与一次重试失败的
    红字会互相覆盖，而用户分不清是哪一个出了问题。

    判据是「新加的两个动作函数里不出现 `getElementById('ce')`」——上传那部分
    **本来就在用 `#ce`**，那是它的位置，不该改。
    """
    assert "data-kb-err=" in script
    tail = script[script.index("const KB_FAIL_MESSAGES") :]
    assert "getElementById('ce')" not in tail
    # 新加的部分只经 `errSlotOf` 定位
    assert "document.querySelector('[data-kb-err=\"' + id + '\"]')" in script


def test_原始串不进JS(script: str) -> None:
    """本轮新增的那段 JS 里没有任何**原始串特有**的片段。

    这条防「把 `fetch_error` 塞进 `data-*` 供前端显示」——那会绕过
    `pages._failure_block` 的分类，把原始串直接送到浏览器。

    只看新加的那一段，且只查**原始串特有**的片段：
    - 既有代码里有「保存失败（HTTP 500）」这类**前端自己写的**提示（M1-01 的
      成果，本轮一个字不改，PRD §8）；
    - 新代码里有 `r.status === 404`，那是 HTTP 状态码判断，不是原始串泄漏。

    所以禁的是「原始串的措辞」——中文句、英文类名、URL 与量词。
    """
    tail = script[script.index("const KB_FAIL_MESSAGES") :]
    raw_only = (
        "页面没拿到",
        "已保留链接",
        "验证页",
        "正文过短",
        "ConnectTimeout",
        "FallbackError",
        "ContentUnavailableError",
        "No space left on device",
        "://",
        "字符 <",
        "字节上限",
    )
    for leak in raw_only:
        assert leak not in tail, f"新加的 JS 里出现原始串片段「{leak}」"
    # 前端自己写的中文提示只有三句（重试失败 / 删除失败 / confirm）。
    assert pages.FETCH_RETRY_FAILED in tail
    assert pages.FETCH_DELETE_FAILED in tail


def test_三块CSS都在(script: str) -> None:
    """三个类名各自要有样式，否则「原因句折行」「按钮 32px」都无从谈起。"""
    html_text = pages.home_page("u", {"ok": True})
    style_end = html_text.index("</style>")
    style = html_text[:style_end]
    for selector in (
        ".kb-fail {",
        ".kb-fail-actions {",
        ".kb-fail-btn {",
        ".kb-item-err {",
    ):
        assert selector in style, f"缺样式：{selector}"


def test_按钮高度够大有深色模式(script: str) -> None:
    """US-5「按钮要够大好点」+ 深色模式跟现有 `_BASE_STYLE` 走。

    `min-height: 32px` 是设计 §8.1 的表里写死的值。
    """
    html_text = pages.home_page("u", {"ok": True})
    style = html_text[: html_text.index("</style>")]
    assert "min-height: 32px" in style
    assert "prefers-color-scheme: dark" in style
    # 深色模式给原因句与按钮各一条
    assert "#f2887d" in style
