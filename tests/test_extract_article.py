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
