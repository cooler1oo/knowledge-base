"""正文抽取的单测：`extract_main_text()` 与 `ArticleFetcher` / router 接线。

**全部不联网。** 假 `HtmlGetter` 直接返回预置字节，假 `ArticleFetcher` 测 router
的分支——真抓取在 `tests/test_extract_article_live.py`（标 `external`，默认跳过）。

每个用例对应一条会真实发生的错误，不是凑数：

| 用例 | 拦什么 |
|---|---|
| 导航/广告文字被剔掉 | 「只留正文」这条需求本身。抽出来带导航，正文阅读视图就成了半个网页 |
| 表格内容不丢 | `include_tables=False` 时数据整张消失，且不报错 |
| 空 / None / 畸形 → 空串不抛 | trafilatura 会从 lxml 层抛各种异常，不兜住就打断 worker |
| 短正文判失败 | 验证页 / 空壳页抽出 30 个字，若判成功，条目就没正文也没链接 |
| 失败保留原因 | §4.10 第三层降级：记录不能丢，界面要能显示「处理失败，可重试」 |
| 标题兜底 | `apply_extract` 成功时无条件写 title，空串会把分享文案里的标题覆盖掉 |
"""

from __future__ import annotations

import pytest

from kb.extract import headless
from kb.extract.article import (
    MIN_ARTICLE_CHARS,
    ArticleFetcher,
    HtmlResponse,
    extract_main_text,
)

# ── 夹具：一段「真实网页」形状的 HTML ─────────────────────────────

_ARTICLE_BODY = (
    "这是一段足够长的正文内容，用来验证抽取器只保留主体文字。" * 6
    + "其中包含一个关键数字：合同金额为 199 元。"
    + "第二段继续说明事情的来龙去脉，以及后续的处理方式。" * 6
)

PAGE_WITH_CHROME = f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"/>
<title>页面标题 - 某某站点</title>
<meta name="author" content="张三"/>
<meta property="og:site_name" content="示例站"/>
<meta property="article:published_time" content="2026-11-20T10:00:00+08:00"/>
</head><body>
<header><nav>
<a href="/">首页</a> <a href="/about">关于我们</a> <a href="/login">登录</a>
<a href="/register">注册</a> <a href="/catalog">全部目录</a>
</nav></header>
<div class="ad-banner">广告位招租：限时特惠，点击立即咨询</div>
<aside class="sidebar">热门推荐 · 相关阅读一二三</aside>
<article>
<h1>真正的标题</h1>
<div class="author">作者：张三</div>
<p>{_ARTICLE_BODY}</p>
<table>
<tr><th>项目</th><th>数值</th></tr>
<tr><td>单价</td><td>199</td></tr>
<tr><td>总量</td><td>42</td></tr>
</table>
</article>
<div class="ad-footer">关注公众号，获取更多内容</div>
<footer>版权所有 · 联系我们 · 京ICP备00000000号</footer>
</body></html>"""

#: 验证页形状：正文只有一句「请稍后」。真实场景是公众号的「环境异常」页。
VERIFY_PAGE = """<html><head><title>请稍后</title></head><body>
<div class="tip">当前环境异常，完成验证后即可继续访问。</div>
</body></html>"""


# ── T01：extract_main_text ──────────────────────────────────────


def test_抽出正文且导航广告页脚都不在内():
    """本任务的核心判据：去广告去导航，只留正文。

    四条断言分别对应四块污染：导航、横幅广告、侧栏推荐、页脚备案号。
    只断言「正文在」是不够的——那种断言在「整页原样落库」的实现下也能过。
    """
    text, meta = extract_main_text(PAGE_WITH_CHROME, url="https://example.com/a")

    assert "合同金额为 199 元" in text, "正文主体丢了"
    assert "首页" not in text, "导航文字被抽进来了"
    assert "广告位招租" not in text, "广告文案被抽进来了"
    assert "热门推荐" not in text, "侧栏推荐被抽进来了"
    assert "京ICP备" not in text, "页脚被抽进来了"
    assert meta["text_len"] == len(text)


def test_元信息带标题与站点_不二次解析():
    """标题、站点、日期、作者都从同一次 `bare_extraction` 拿到。

    元信息是给界面用的：列表卡显示标题，详情页显示来源。缺了它们用户体验是
    「抓到一篇无标题文章」，而正文其实是好的。
    """
    _text, meta = extract_main_text(PAGE_WITH_CHROME, url="https://example.com/a")

    assert meta["title"], "标题是空的"
    assert "真正" in meta["title"] or "页面标题" in meta["title"]
    assert meta["sitename"] == "示例站"
    # author 走 trafilatura 的 `div class="author"` + `作者：` 启发式（本机实测）。
    # 它挑的是「页面上作者署名那段文字」，不是 `<meta name=author>` ——这是上游的
    # 判定口径，不在本项目手上。断言「抽到了张三」而不是断言具体前缀，
    # 免得升级 trafilatura 后因为多带了「作者：」三个字而红。
    assert "张三" in meta["author"]
    assert meta["date"].startswith("2026-11-20")


def test_表格里的数据不能丢():
    """`include_tables=True` 的理由：表格里的数字就是正文本身。

    关掉它，一篇「年度数据对比」抽出来只剩一句引言——数据全没了，而且不报错。
    """
    text, _meta = extract_main_text(PAGE_WITH_CHROME, url="https://example.com/a")

    assert "199" in text
    assert "42" in text


@pytest.mark.parametrize(
    "bad",
    ["", None, "<html><body><p>", "   ", "\x00\x01\x02", "<div><span>"],
    ids=["空串", "None", "未闭合", "纯空白", "控制字符", "空标签"],
)
def test_空或畸形输入返回空串且不抛(bad: object):
    """`extract_main_text` 的契约是**永不抛异常**。

    真实来源：抓到的可能是错误页、压缩包的二进制、被截断的响应。让一条脏页面
    把 worker 打断，等于「存了 100 条，第 37 条是坏的就全停」。
    """
    text, meta = extract_main_text(bad, url="https://example.com/a")  # type: ignore[arg-type]

    assert text == ""
    assert meta["text_len"] == 0
    assert meta["title"] == ""


def test_字节输入不手工解码所以_GBK_页面不会变成乱码():
    """中文站里 GBK 页面不少。先 `decode("utf-8", errors="replace")` 会得到
    一屏 ``（本机实测），而 trafilatura 收字节时会自己按 `<meta charset>` 解。
    """
    html = (
        '<html><head><meta charset="gbk"><title>中文标题</title></head><body>'
        f"<article><p>{_ARTICLE_BODY}</p></article></body></html>"
    )
    text, _meta = extract_main_text(html.encode("gbk"), url="https://example.com/a")

    assert "合同金额为 199 元" in text
    assert "\ufffd" not in text, "出现了替换字符，说明被当成 UTF-8 硬解了"


# ── T02：ArticleFetcher ────────────────────────────────────────


class FakeGetter:
    """按 URL 返回预置响应。`error` / 状态码 / 内容都能造——真网造不出来。"""

    def __init__(self, responses: dict[str, HtmlResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def __call__(self, url: str) -> HtmlResponse:
        self.calls.append(url)
        if url not in self.responses:
            raise AssertionError(f"测试未预置该 URL 的响应：{url}")
        return self.responses[url]


def _fetcher(
    response_html: str, *, status: int = 200
) -> tuple[ArticleFetcher, FakeGetter]:
    getter = FakeGetter(
        {
            "https://example.com/a": HtmlResponse(
                status=status,
                final_url="https://example.com/a",
                content=response_html.encode("utf-8"),
            )
        }
    )
    return ArticleFetcher(html_getter=getter), getter


@pytest.mark.asyncio
async def test_抓取成功返回_article_类型与正文():
    fetcher, getter = _fetcher(PAGE_WITH_CHROME)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True
    assert outcome.route == "article"
    assert outcome.kind == "article"
    assert outcome.data is not None
    assert "合同金额为 199 元" in outcome.data.content_text
    assert outcome.data.title
    assert outcome.data.raw_url == "https://example.com/a"
    assert getter.calls == ["https://example.com/a"]


@pytest.mark.asyncio
async def test_正文过短判为抽取失败并保留链接():
    """200 字以下的抽取结果按失败处理。判据由 `MIN_ARTICLE_CHARS` 定义。"""
    assert MIN_ARTICLE_CHARS == 200, "阈值被改了，下面造的数据就不成立"

    fetcher, _getter = _fetcher(VERIFY_PAGE)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.kind == "link"
    assert outcome.data is None
    assert "正文过短" in outcome.error
    assert "已保留链接" in outcome.error, "失败原因里要说明记录没丢"


@pytest.mark.asyncio
async def test_HTTP_404_降级为_link_并写状态码():
    """不存在的 URL 是真实场景（链接过期、被删）。降级，不抛。"""
    fetcher, _getter = _fetcher("", status=404)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.kind == "link"
    assert "404" in outcome.error


@pytest.mark.asyncio
async def test_超时降级为_link_而不是抛异常():
    """`HtmlResponse(status=0, error=...)` 是「没拿到响应」的统一形状。"""
    getter = FakeGetter(
        {"https://example.com/a": HtmlResponse(error="抓取超时（总 30s）")}
    )
    fetcher = ArticleFetcher(html_getter=getter)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.kind == "link"
    assert "超时" in outcome.error


@pytest.mark.asyncio
async def test_取_html_抛异常也降级为_link():
    """注入的实现（或 httpx 未装）可能直接抛。契约仍是「永不抛」。"""

    class Boom:
        async def __call__(self, url: str) -> HtmlResponse:
            raise RuntimeError("网络不可达")

    fetcher = ArticleFetcher(html_getter=Boom())

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.kind == "link"
    assert "RuntimeError" in outcome.error


@pytest.mark.asyncio
async def test_空响应体降级为_link():
    fetcher, _getter = _fetcher("")

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert "空" in outcome.error


@pytest.mark.asyncio
async def test_空_url_不去取_html():
    fetcher, getter = _fetcher(PAGE_WITH_CHROME)

    outcome = await fetcher.fetch("   ")

    assert outcome.ok is False
    assert getter.calls == []


# ── T02：router 接线（用假 fetcher，不打真网）─────────────────────


class FakeArticleFetcher:
    """router 只认 `fetch(url)` 这一个方法。"""

    def __init__(
        self, outcome: object = None, *, raises: Exception | None = None
    ) -> None:
        self.outcome = outcome
        self.raises = raises
        self.calls: list[str] = []

    async def fetch(self, url: str) -> object:
        self.calls.append(url)
        if self.raises is not None:
            raise self.raises
        assert self.outcome is not None, "测试未预置 outcome"
        return self.outcome


@pytest.mark.asyncio
async def test_router_把文章链接交给注入的_fetcher():
    """路由判出 article 之后必须真的走 fetcher，而不是继续返回「尚未实现」。"""
    from kb.extract.router import ExtractOutcome, extract

    url = "https://mp.weixin.qq.com/s/abc"
    outcome = ExtractOutcome(
        ok=True,
        route="article",
        kind="article",
        data=None,
    )
    fetcher = FakeArticleFetcher(outcome)

    result = await extract(url, article_fetcher=fetcher)  # type: ignore[arg-type]

    assert fetcher.calls == [url], "文章链接没交给 fetcher"
    assert result is outcome


@pytest.mark.asyncio
async def test_router_没注入_fetcher_时降级并说明原因_不联网():
    """缺省**不自己造**生产的抓取器：否则每跑一次单测就打几十个真网站。"""
    from kb.extract.router import extract

    outcome = await extract("https://example.com/a")

    assert outcome.ok is False
    assert outcome.route == "article"
    assert outcome.kind == "link"
    assert "未注入" in outcome.error


@pytest.mark.asyncio
async def test_router_吞掉_fetcher_抛出的异常():
    """`article_fetcher` 是 Protocol，任何实现都可能抛。`extract()` 承诺永不抛。"""
    from kb.extract.router import extract

    fetcher = FakeArticleFetcher(raises=RuntimeError("假实现崩了"))

    outcome = await extract("https://example.com/a", article_fetcher=fetcher)  # type: ignore[arg-type]

    assert outcome.ok is False
    assert outcome.kind == "link"
    assert "RuntimeError" in outcome.error


@pytest.mark.asyncio
async def test_抖音链接不走文章抓取器():
    """路由分叉不能被新分支污染：抖音仍走 hub，article_fetcher 一次都不该被调。"""
    from kb.extract.router import extract

    fetcher = FakeArticleFetcher()

    outcome = await extract("https://v.douyin.com/abc/", article_fetcher=fetcher)  # type: ignore[arg-type]

    assert fetcher.calls == []
    assert outcome.route == "parsehub"
    assert outcome.ok is False  # hub 未注入


# ── 标题兜底（写库边界上最容易丢的东西）─────────────────────────


@pytest.mark.asyncio
async def test_抽不到标题时用正文首行兜底():
    """`apply_extract` 成功时无条件 `title = :t`，传空串会把入库时从分享文案
    提取的标题覆盖成空——界面显示「抓取成功但没标题」，且不报任何错。
    """
    html = (
        "<html><body><article><p>第一行就是标题</p>"
        f"<p>{_ARTICLE_BODY}</p></article></body></html>"
    )
    fetcher, _getter = _fetcher(html)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True
    assert outcome.data is not None
    assert outcome.data.title, "标题空了，会把库里的标题覆盖掉"
    assert "第一行就是标题" in outcome.data.title or "这是一段" in outcome.data.title


@pytest.mark.asyncio
async def test_超长标题被截到_120_字():
    """`apply_extract` 写 title 时不做长度校验，400 字的 OG 标题会原样进库，
    在列表卡上占满三行。截断只能在这里做。
    """
    long_title = "标题" * 200
    html = (
        f"<html><head><title>{long_title}</title></head><body>"
        f"<article><p>{_ARTICLE_BODY}</p></article></body></html>"
    )
    fetcher, _getter = _fetcher(html)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.data is not None
    assert len(outcome.data.title) <= 120
    assert outcome.data.title.endswith("…"), "硬切看起来像「标题本来就这样」"


# ── HttpxHtmlGetter 的装配口径（用假 client，不联网）──────────────


class _ChunkIterator:
    """把块列表包成异步迭代器。

    写成类而不是 `async def aiter_bytes` 的生成器：体量守卫会在迭代中途抛，
    生成器被丢弃时 CPython 会对它的 `aclose` 报 `RuntimeWarning`，
    在 `-W error` 或 CI 的严格模式下会变成假红。
    """

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self._index = 0

    def __aiter__(self) -> _ChunkIterator:
        return self

    async def __anext__(self) -> bytes:
        if self._index >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk


class _FakeStream:
    """`client.stream(...)` 返回的异步上下文。`chunks` 模拟服务端分块吐。"""

    def __init__(self, chunks: list[bytes], status: int = 200) -> None:
        self._chunks = chunks
        self.status_code = status
        self.url = "https://example.com/a"

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def aiter_bytes(self) -> _ChunkIterator:
        return _ChunkIterator(self._chunks)


class _FakeClient:
    """记下构造参数，按预置块返回内容。"""

    last_kwargs: dict[str, object] = {}

    def __init__(self, chunks: list[bytes] | None = None, status: int = 200) -> None:
        self.chunks = chunks or []
        self.status = status
        self.closed = False

    def stream(self, method: str, url: str):  # type: ignore[no-untyped-def]
        assert method == "GET"
        return _FakeStream(self.chunks, self.status)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_客户端必须_trust_env_False_且跟随重定向():
    """两条都是踩出来的口径：

    - `trust_env=True` 时容器里残留的 `HTTP_PROXY` 会让请求走到不存在的地址然后卡死
    - `follow_redirects=False` 时公众号短链 / `http→https` 全部抽不到正文
      （媒体层相反，那边不跟随是为了堵 SSRF，理由写在 `kb/media/fetch.py`）
    """
    from kb.extract.article import HttpxHtmlGetter

    captured: dict[str, object] = {}
    client = _FakeClient(chunks=[b"<html></html>"])

    def factory(**kwargs: object) -> _FakeClient:
        captured.update(kwargs)
        return client

    await HttpxHtmlGetter(client_factory=factory)("https://example.com/a")

    assert captured["trust_env"] is False
    assert captured["follow_redirects"] is True
    headers = captured["headers"]
    assert isinstance(headers, dict)
    assert "Mozilla" in str(headers.get("User-Agent")), "爬虫 UA 会被 403"
    assert client.closed, "客户端必须关掉，否则连接池泄漏"


@pytest.mark.asyncio
async def test_页面超过体积上限时中途放弃并给原因():
    """边读边判：先收全再判的话，2 GB 的「HTML」在平板上是 OOM kill，不是降级记录。"""
    from kb.extract.article import MAX_HTML_BYTES, ArticleFetcher, HttpxHtmlGetter

    big = b"x" * (MAX_HTML_BYTES // 2 + 1)
    client = _FakeClient(chunks=[big, big, big])

    def factory(**kwargs: object) -> _FakeClient:
        return client

    fetcher = ArticleFetcher(html_getter=HttpxHtmlGetter(client_factory=factory))
    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.kind == "link"
    assert "字节上限" in outcome.error


@pytest.mark.asyncio
async def test_流式读取正常时把块拼成完整内容():
    """分块读取不能丢块——`iter_bytes` 的块边界与字符边界无关。"""
    from kb.extract.article import ArticleFetcher, HttpxHtmlGetter

    html = f"<html><body><article><p>{_ARTICLE_BODY}</p></article></body></html>"
    raw = html.encode("utf-8")
    # 故意切在多字节字符中间，模拟真实网络分片
    chunks = [raw[:7], raw[7:301], raw[301:]]

    client = _FakeClient(chunks=chunks)

    def factory(**kwargs: object) -> _FakeClient:
        return client

    fetcher = ArticleFetcher(html_getter=HttpxHtmlGetter(client_factory=factory))
    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True, outcome.error
    assert outcome.data is not None
    assert "合同金额为 199 元" in outcome.data.content_text


# ── M2-07：无头浏览器兜底（六条判据 + 三条新文案）─────────────────
#
# 这一组全部**不真起浏览器**：假 `headless.render` 直接返回一个 `RenderResult`。
# 真起浏览器的那几条在 `tests/test_extract_headless_live.py`（`external`，默认不跑）。
#
# 判据编号与设计 §12.2 T02 一致，红了能直接对回设计。


#: 一个「有脚本但正文靠 JS 注入」的页面：静态抽取只拿到几十字，兜底该被触发。
#: `VERIFY_PAGE` 是同一个形状，但它不含 `<script>`，会先被判据 ② 挡住。
DYNAMIC_SHELL = """<html><head><title>动态页</title>
<script src="/app.js"></script></head>
<body><div id="root">加载中…</div></body></html>"""


def _headless_stub(
    monkeypatch: pytest.MonkeyPatch,
    result: headless.RenderResult | None = None,
    *,
    code: str = headless.RENDER_TIMEOUT,
    raises: Exception | None = None,
) -> list[str]:
    """把 `article.headless.render` 换成假实现，返回它收到的 URL 列表。

    **`calls` 的长度就是判据 1/2/3/11 的分母**：那四条验的都是「不该 fork」，
    而「不该 fork」唯一可机器断言的形式就是「`render` 一次都没被调」。
    """
    from kb.extract import headless as headless_mod

    calls: list[str] = []

    def fake_render(url: str, **kwargs: object) -> headless.RenderResult:
        calls.append(url)
        if raises is not None:
            raise raises
        if result is not None:
            return result
        return headless.RenderResult(
            ok=False,
            code=code,
            detail=headless_mod.failure_detail(code),
        )

    monkeypatch.setattr(headless, "render", fake_render)
    return calls


def _allow_headless(
    monkeypatch: pytest.MonkeyPatch, binary: str | None = "/usr/bin/chromium"
) -> None:
    """让判据 ③④⑤⑥ 全部为真：开关开、有二进制、没熔断、能拿锁。

    `binary=None` 造判据 ④ 为假（也就是「这台机器没装 chromium」）。
    """
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()
    monkeypatch.delenv(headless._ENABLED_ENV, raising=False)
    monkeypatch.delenv(headless._BINARY_ENV, raising=False)
    monkeypatch.setattr(headless, "_probe", lambda: binary)
    headless.reset_probe()


@pytest.fixture(autouse=True)
def _clean_headless():
    """每条用例前后清掉渲染模块的三个模块级全局（探针缓存 / 熔断 / 锁）。

    autouse：漏掉会让「连续 3 次」那类判据在只剩 2 次的实现下也过——假绿比红糟。
    """
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()
    yield
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()


# ── 判据 1：HTML 不含 `<script` 就不渲染 ────────────────────


@pytest.mark.asyncio
async def test_页面没有脚本时不渲染(monkeypatch: pytest.MonkeyPatch):
    """判据 1。平板实测：极简静态页（`example.com`）用 `--virtual-time-budget`
    会超时 rc=124——它等不到 JS 活动就一直挂着。而「正文太短」与「页面没有 JS」
    在现实里高度重合，所以这道判据省下的不是「一点时间」，是**每条 20 秒**。"""
    _allow_headless(monkeypatch)
    calls = _headless_stub(monkeypatch)
    fetcher, _getter = _fetcher(VERIFY_PAGE)  # 无 <script>

    outcome = await fetcher.fetch("https://example.com/a")

    assert calls == [], "没有 JS 的页面不该付 20 秒"
    assert outcome.ok is False
    assert "正文过短" in outcome.error
    assert "可能是验证页或空壳页（已保留链接）" in outcome.error
    assert "无头浏览器" not in outcome.error, "兜底没跑，文案里不该提它"


# ── 判据 2：KB_HEADLESS_ENABLED=0 不渲染 ────────────────────


@pytest.mark.asyncio
async def test_开关关掉时不渲染(monkeypatch: pytest.MonkeyPatch):
    """判据 2。开关存在的意义是「用户能省内存」；它要是失效，用户会以为已经关了
    而功能照跑（§11.4 说的正是这件事）。"""
    _allow_headless(monkeypatch)
    monkeypatch.setenv(headless._ENABLED_ENV, "0")
    calls = _headless_stub(monkeypatch)
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert calls == []
    assert outcome.ok is False
    assert "正文过短" in outcome.error
    assert "无头浏览器" not in outcome.error


# ── 判据 3：探不到二进制不渲染 ──────────────────────────────


@pytest.mark.asyncio
async def test_找不到浏览器时不渲染(monkeypatch: pytest.MonkeyPatch):
    """判据 3。**不产生新文案**（§5.4）：给一句「本机没有可用的无头浏览器」并归
    `other`（可重试）会让用户得到一个永远点不动的重试按钮——重试一百次 chromium
    还是没装。它是部署故障，暴露位置是启动日志，不是每条内容的失败原因。"""
    _allow_headless(monkeypatch, binary=None)
    calls = _headless_stub(monkeypatch)
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert calls == []
    assert outcome.ok is False
    assert "正文过短" in outcome.error
    assert "无头浏览器" not in outcome.error


# ── 判据 4：渲染成功且正文 ≥ 200 → 成功 ─────────────────────


def _long_page() -> bytes:
    """一份「渲染之后才有正文」的 DOM：抽出来远超 `MIN_ARTICLE_CHARS`。"""
    return (
        "<html><head><title>渲染出来的标题</title>"
        '<meta property="og:site_name" content="示例站"/></head>'
        f"<body><article><p>{_ARTICLE_BODY}</p></article></body></html>"
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_渲染成功且正文够长时判成功(monkeypatch: pytest.MonkeyPatch):
    """判据 4。这是本需求唯一真正想要的结果：**同一条内容从失败变成成功**。

    断言 `raw_url == 入参`：去重用的是用户存进来的链接，不是跳转终点。
    """
    _allow_headless(monkeypatch)
    html = _long_page()
    calls = _headless_stub(
        monkeypatch,
        headless.RenderResult(ok=True, html=html, size=len(html), elapsed_ms=6000),
    )
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert calls == ["https://example.com/a"]
    assert outcome.ok is True, outcome.error
    assert outcome.route == "article"
    assert outcome.kind == "article"
    assert outcome.data is not None
    assert len(outcome.data.content_text) >= MIN_ARTICLE_CHARS
    assert outcome.data.raw_url == "https://example.com/a"
    assert outcome.data.title, "标题空了会把库里的标题覆盖掉"


# ── 判据 5：渲染成功但正文仍短 → T-a（no_text）─────────────


@pytest.mark.asyncio
async def test_渲染后正文仍短时给无头浏览器文案(monkeypatch: pytest.MonkeyPatch):
    """判据 5。`error` **逐字**等于 §5.3 的 T-a，且归 `no_text`（不可重试：
    浏览器真的跑完了，页面里确实没有正文——空壳、纯图、付费墙提示）。"""
    from kb import failure
    from kb.extract.article import clip_content

    _allow_headless(monkeypatch)
    still_short = b"<html><body><div id=root>still empty</div></body></html>"
    _headless_stub(
        monkeypatch,
        headless.RenderResult(ok=True, html=still_short, size=len(still_short)),
    )
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.kind == "link"
    # 两个字数都按**真抽取**算，不写死数字：写死会让「trafilatura 换了个版本
    # 多抽出两个词」变成一条与本次改动无关的红。
    static_length = len(clip_content(extract_main_text(DYNAMIC_SHELL)[0]))
    rendered_length = len(clip_content(extract_main_text(still_short)[0]))
    assert rendered_length < MIN_ARTICLE_CHARS, "造的数据不成立：渲染后已经够长"
    assert outcome.error == (
        f"正文过短（{static_length} 字符 < {MIN_ARTICLE_CHARS}），"
        f"无头浏览器渲染后仍只有 {rendered_length} 字符（已保留链接）"
    ), f"T-a 的文案不对：{outcome.error!r}"
    assert failure.classify(outcome.error) == "no_text"


# ── 判据 6：RENDER_TIMEOUT → T-b（other）────────────────────


@pytest.mark.asyncio
async def test_渲染超时时给可重试的失败文案(monkeypatch: pytest.MonkeyPatch):
    """判据 6。`error` 逐字等于 T-b，且归 `other`（**可重试**：本地浏览器是这台
    机器上最不稳定的组件，崩一次下一分钟自己好了是最常见的形态）。"""
    from kb import failure
    from kb.extract.article import clip_content

    _allow_headless(monkeypatch)
    _headless_stub(
        monkeypatch,
        headless.RenderResult(
            ok=False, code=headless.RENDER_TIMEOUT, detail="渲染超时（20 秒）"
        ),
    )
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    static_length = len(clip_content(extract_main_text(DYNAMIC_SHELL)[0]))
    assert outcome.ok is False
    assert outcome.error == (
        f"页面渲染失败（渲染超时（20 秒）），静态路径只拿到 {static_length} 字符（已保留链接）"
    ), f"T-b 的文案不对：{outcome.error!r}"
    assert failure.classify(outcome.error) == "other"
    assert "other" in failure.RETRYABLE, "渲染失败必须给重试按钮"


# ── 判据 7：T-b 的三个 detail 都不许被 net 抢走 ─────────────


@pytest.mark.parametrize(
    "code",
    ["timeout", "exit", "empty"],
)
@pytest.mark.asyncio
async def test_三种渲染失败都归other(monkeypatch: pytest.MonkeyPatch, code: str):
    """判据 7。**这条是本轮最容易被「顺手改一下文案」破坏的判据。**

    Chromium 的 stderr 里有 `Timeout` / `SSL` / `ConnectError`。把它们拼进
    `error=` 会让 `_NET_WORDS` 把「本地浏览器崩了」判成 `net`——用户拿到
    「网络不通或太慢」，而真实原因是本地浏览器（§3.5 第 1 条）。
    """
    from kb import failure

    _allow_headless(monkeypatch)
    _headless_stub(monkeypatch, headless.RenderResult(ok=False, code=code))
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert failure.classify(outcome.error) == "other", (
        f"{code} 的失败串归到了 {failure.classify(outcome.error)}：{outcome.error!r}"
    )


# ── 判据 8：RENDER_TOOLARGE → toolarge（不可重试）───────────


@pytest.mark.asyncio
async def test_渲染结果超上限时判toolarge(monkeypatch: pytest.MonkeyPatch):
    """判据 8。页面就是那么大，再渲染三次还是那么大 → 不变量，给「删掉」。"""
    from kb import failure

    _allow_headless(monkeypatch)
    _headless_stub(
        monkeypatch,
        headless.RenderResult(
            ok=False, code=headless.RENDER_TOOLARGE, size=9_000_000, detail=""
        ),
    )
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.error == (
        "无头浏览器渲染结果 9000000 字节超过 8388608 上限，不抽取（已保留链接）"
    ), f"T-c 的文案不对：{outcome.error!r}"
    assert failure.classify(outcome.error) == "toolarge"
    assert "toolarge" not in failure.RETRYABLE


# ── 判据 9：磁盘满 → disk（OSError 没被吞）──────────────────


@pytest.mark.asyncio
async def test_磁盘满归disk并且文案里带原始短语(monkeypatch: pytest.MonkeyPatch):
    """判据 9。`render()` 故意上抛 `OSError`，由 `fetch()` 的既有
    `except Exception` 收成「取 HTML 异常：…」——那句正好含
    `No space left on device`，`_DISK_WORDS` 认得它。

    在本文件里单独 catch 成「渲染失败」的话，用户会去反复点重试，
    而不是去清空间（那句文案正是「平板空间不够了，先清一下回收站」）。
    """
    from kb import failure

    _allow_headless(monkeypatch)
    _headless_stub(monkeypatch, raises=OSError(28, "No space left on device"))
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert "No space left on device" in outcome.error
    assert failure.classify(outcome.error) == "disk"


# ── 判据 10：既有 9 处 error= 的回归（本轮没动到旧路径）────


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (HtmlResponse(status=404), "gone"),
        (HtmlResponse(status=403), "denied"),
        (HtmlResponse(error="抓取超时（连接 5s / 读 20s / 总 30s）"), "net"),
        (
            HtmlResponse(
                error="页面超过 8388608 字节上限（已读 9000000），不抽取（已保留链接）"
            ),
            "toolarge",
        ),
        (HtmlResponse(status=200, content=VERIFY_PAGE.encode()), "no_text"),
    ],
    ids=["404", "403", "超时", "超体积", "正文过短"],
)
@pytest.mark.asyncio
async def test_既有失败路径的归类一条没变(response: HtmlResponse, expected: str):
    """判据 10。**这五条证明本轮没动到既有 9 处 `error=`。**

    它们全部在正文阈值分支**之前** `return`，所以即便兜底接线写错（比如把兜底挪到
    `fetch()` 开头），这五条也会立刻红——那正是这条用例的价值。
    """
    from kb import failure

    getter = FakeGetter({"https://example.com/a": response})
    fetcher = ArticleFetcher(html_getter=getter)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert failure.classify(outcome.error) == expected, (
        f"归到了 {failure.classify(outcome.error)}，应为 {expected}：{outcome.error!r}"
    )


# ── 判据 11：静态路径成功时一次都不渲染 ─────────────────────


@pytest.mark.asyncio
async def test_正文够长时一次都不渲染(monkeypatch: pytest.MonkeyPatch):
    """判据 11。兜底只在**失败分支**里，正常路径上不该被调用——一次调用就是
    5.7–9.7 秒，而这条内容本来一秒就抽好了。"""
    _allow_headless(monkeypatch)
    calls = _headless_stub(monkeypatch)
    fetcher, _getter = _fetcher(PAGE_WITH_CHROME)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True
    assert calls == [], "静态路径成功了还去渲染，等于每条内容白花 6 秒"


# ── T01 / M2-08：成功分支把 HTML 字节交下来 ────────────────────
#
# 判据 1 / 2 / 3（设计 §15.2）。这三条只验「字节有没有被交下来、交给的是不是
# 抽正文那一份」；「解析后逐字节相同」那条 A1 在 worker 侧（
# `tests/test_worker_snapshot.py`）与真库侧（`tests/test_store_attachments_pg.py`）。


@pytest.mark.asyncio
async def test_静态路径成功时交出原始字节():
    """判据 1。`outcome.data.html` **逐字节等于**假 getter 返回的字节。

    三条容易写错的实现都会被这条挡下：

    | 错误实现 | 这条怎么红 |
    |---|---|
    | 不填（沿用默认 `b""`） | `b"" != 页面字节` |
    | 先 decode 再 encode（`content` 变 `content.decode(...).encode()`） | GBK 页面的字节会变，`==` 不成立 |
    | 填了渲染结果或正文的 repr | 长度与内容都不对 |
    """
    fetcher, getter = _fetcher(PAGE_WITH_CHROME)
    expected = getter.responses["https://example.com/a"].content
    assert expected, "夹具必须真的带字节，否则这条断言恒真"

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True
    assert outcome.data is not None
    assert outcome.data.html == expected
    assert len(outcome.data.html) == len(expected), "长度变了说明做了编码转换"


@pytest.mark.asyncio
async def test_静态路径的字节与非UTF8页面逐字节相同():
    """判据 1 的边界版：GBK 页面的字节必须**原样**交下来。

    `article.py` 的模块 docstring 明写「不手工解码」。这条用真实的 GBK 字节
    钉住它：任何 decode→encode 的往返都会让 `==` 失败（替换字符不可逆）。
    """
    html = (
        '<html><head><meta charset="gbk"><title>中文标题</title></head><body>'
        f"<article><p>{_ARTICLE_BODY}</p></article></body></html>"
    ).encode("gbk")
    getter = FakeGetter(
        {
            "https://example.com/a": HtmlResponse(
                status=200, final_url="https://example.com/a", content=html
            )
        }
    )
    fetcher = ArticleFetcher(html_getter=getter)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True
    assert outcome.data is not None
    assert outcome.data.html == html
    # 反向自证：这份字节**不是** UTF-8，所以「转成 str 再转回来」必不等。
    assert outcome.data.html != html.decode("gbk").encode("utf-8")


@pytest.mark.asyncio
async def test_渲染兜底成功时交出渲染后的DOM(monkeypatch: pytest.MonkeyPatch):
    """判据 2。渲染兜底分支交出的是 `RenderResult.html`，不是静态那份。

    为什么必须是渲染后的 DOM：静态那份抽不出正文（空壳），存它等于存了个空白页。
    「快照与正文同源」这条纪律在这里落地——正文是从 `result.html` 抽的。
    """
    _allow_headless(monkeypatch)
    rendered = _long_page()
    _headless_stub(
        monkeypatch,
        headless.RenderResult(
            ok=True, html=rendered, size=len(rendered), elapsed_ms=6000
        ),
    )
    fetcher, getter = _fetcher(DYNAMIC_SHELL)
    static_bytes = getter.responses["https://example.com/a"].content
    assert rendered != static_bytes, "夹具要求两份字节不同，否则分不清填了哪一份"

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is True
    assert outcome.data is not None
    assert outcome.data.html == rendered
    assert outcome.data.html != static_bytes, "填成了静态那份，快照会是一张空壳页"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "label"),
    [
        (HtmlResponse(status=404), "404"),
        (HtmlResponse(status=403), "403"),
        (HtmlResponse(error="抓取超时（连接 5s / 读 20s / 总 30s）"), "超时"),
        (HtmlResponse(status=200, content=VERIFY_PAGE.encode()), "正文过短"),
    ],
)
async def test_失败分支没有data更没有html(response: HtmlResponse, label: str):
    """判据 3。四种失败路径都是 `data is None`——**不是**「data 有但 html 空」。

    这条区别有实际后果：`run_fetch` 的判据是 `outcome.ok`，而如果哪一天有人给
    失败路径也造一个 `ExtractResult`，`_take_html` 会安静地返回 `b""`、下游一切
    正常，**只有这条断言能发现「失败路径开始携带半成品」**。
    """
    getter = FakeGetter({"https://example.com/a": response})
    fetcher = ArticleFetcher(html_getter=getter)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False, label
    assert outcome.data is None, f"{label}：失败路径不该有 data"
    assert outcome.error


@pytest.mark.asyncio
async def test_渲染失败时也没有data(monkeypatch: pytest.MonkeyPatch):
    """判据 3 的渲染分支：`headless.render` 超时 → 没有 `data`、没有字节。

    渲染失败**有**一份静态字节在手（`raw=response.content`），但那份抽不出正文，
    存下来也没有意义；而「失败就没有快照」这条语义必须一致，不能让「渲染失败」
    成为唯一一条会存空壳快照的路径。
    """
    _allow_headless(monkeypatch)
    _headless_stub(monkeypatch, code=headless.RENDER_TIMEOUT)
    fetcher, _getter = _fetcher(DYNAMIC_SHELL)

    outcome = await fetcher.fetch("https://example.com/a")

    assert outcome.ok is False
    assert outcome.data is None
