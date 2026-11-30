"""文章正文抽取：httpx 取 HTML → trafilatura 抽正文（M2-02）。

## 本文件在链路里的位置

`router.choose_route()` 判出「这条该走 `article`」之后，`router.extract()` 把 URL
交给本文件的 `ArticleFetcher.fetch()`。**路由与降级逻辑不在这里**——`fetch()` 只负责
「把一个 URL 变成一条 `ExtractOutcome`」，包括它自己的失败（超时 / 4xx / 正文过短），
因为只有本层知道「正文该多长才算抽到」。

## 为什么抽正文要和抓视频分开

技术方案 §4.10 定的两层：ParseHub 负责视频与图文（要签名链路），文章是静态页，
httpx + trafilatura 就够。混成一条路会让「抖音能不能抓通」和「文章能不能抽干净」
共用一套验收判据，出问题分不清是哪一半坏的。

## 四条装配口径（都在真机上踩过，别「优化」掉）

1. **`trust_env=False`。** 容器里残留 `HTTP_PROXY`/`HTTPS_PROXY` 会让请求走到不存在的
   地址然后卡死——`kb/media/fetch.py` 与 `kb/ai/transport.py` 记的是同一个坑。这一行是
   「仍然直连」的唯一保证。
2. **`follow_redirects=True`（与媒体层相反，有理由）。** 媒体层不跟随是因为一个
   `302 → http://127.0.0.1:8000/` 能绕过 SSRF 判定的三层；图片是 CDN 直链，不跟随不牺牲
   功能。文章不行：`mp.weixin.qq.com` 的短链、`http → https`、`t.cn` 都靠 302，不跟随
   等于「整站抽不到正文」。
3. **超时要短且要总闸门。** 抓取在 worker 主循环里跑，一次 60 秒不动就是整个库停摆。
   连接 5 秒 / 读 20 秒是**每次**的边界；`httpx.Timeout` 没有 `total` 字段
   （`kb/media/config.py` 记过），所以慢速滴流（每 9 秒 1 字节）要靠 `asyncio.wait_for`
   的总闸门拦住，而不是靠 read 超时。
4. **UA 要像正常浏览器。** 公众号 / 知乎对明显爬虫 UA 直接返 403 或验证页，
   抽出来是空壳，会被下面的长度阈值判成失败——那时日志里只看到「正文过短」，
   看不出真正原因是 UA。

## 编码：把字节直接交给 trafilatura

`bare_extraction()` 收 `bytes` 时会自己按 `<meta charset>` 解。中文站里 GBK 页面不少，
先自己 `decode("utf-8", errors="replace")` 会得到一屏 U+FFFD 替换字符（本机实测：整段
正文全是问号），而把字节交给 trafilatura 是正常的。所以本文件**不手工解码**。

## 元信息只解析一次

`bare_extraction(..., with_metadata=True)` 一次解析同时给正文与标题/作者/日期/站点。
另调 `extract_metadata()` 会让同一份 HTML 被 lxml 解析两遍——平板上这是纯浪费，
而且两次解析的边界可能不同（一个给了标题、另一个没给）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Final, Protocol, TypedDict

from . import headless
from .normalize import (
    KIND_ARTICLE,
    KIND_LINK,
    ExtractResult,
    clip_content,
    domain_of,
)
from .router import ROUTE_ARTICLE, ExtractOutcome

log = logging.getLogger(__name__)

# ── 阈值与超时（每个数字都有依据，改之前先看注释）──────────────────

#: 正文短于这个字符数就判「抽取失败」。依据：验证页 / 付费墙提示页 / 空壳页
#: 抽出来的都是几十个字的「请稍后…」「环境异常」。真正的文章——哪怕是一条
#: 短公告——也在 200 字以上。判失败后走 §4.10 第三层降级：保留链接 + 写原因。
MIN_ARTICLE_CHARS: Final[int] = 200

#: HTML 字节上限。8 MiB 与 `kb/media/config.MAX_SOURCE_BYTES` 同值：再大的页面
#: 只可能是「服务端把视频/压缩包当 HTML 吐」或错误页，抽正文没有意义。
MAX_HTML_BYTES: Final[int] = 8 * 1024 * 1024

#: 建连上限。与 `kb/media/config.CONNECT_SEC` 同值（同一台设备实测可用）。
ARTICLE_CONNECT_SEC: Final[float] = 5.0
#: **单次**读上限。比媒体层的 10 秒长：文章页要传完整个 DOM 才有正文，
#: 而图片是流式的。
ARTICLE_READ_SEC: Final[float] = 20.0
#: 整次抓取的总闸门。`httpx.Timeout` 没有 total 字段，慢速滴流只能靠它拦。
ARTICLE_TOTAL_SEC: Final[float] = 30.0

#: 标题上限。与 `kb.store.items.TITLE_LIMIT` 同值——那边是列表卡的显示宽度，
#: 这里先截断，避免「库里一个 300 字的标题」。**不 import store**：抓取层不许
#: 依赖数据库层（`layer_rules.toml` 登记）。
TITLE_LIMIT: Final[int] = 120

#: 浏览器 UA。桌面 Chrome：公众号与知乎的桌面页正文最全，移动页常被裁成摘要。
USER_AGENT: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_HEADERS: Final[dict[str, str]] = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class ArticleMeta(TypedDict):
    """`extract_main_text()` 的元信息。

    结构上是 `dict`（调用方可以直接 `meta["title"]`），只是把键名钉死：
    拼错 `sitename` 不会报错，只会静默拿到空串。
    """

    title: str
    author: str
    date: str
    sitename: str
    url: str
    text_len: int


def empty_meta() -> ArticleMeta:
    """全空的元信息。失败路径统一返回它，调用方不必判 `None`。"""
    return ArticleMeta(title="", author="", date="", sitename="", url="", text_len=0)


def _text_of(value: object) -> str:
    """trafilatura 的字段可能是 `None` / `str` / `list`（categories 之类），收成 str。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " ".join(str(v).strip() for v in value if str(v).strip())
    return ""


def extract_main_text(
    html: str | bytes | None, *, url: str = ""
) -> tuple[str, ArticleMeta]:
    """从 HTML 抽正文。**永不抛异常**：失败返回 `("", 全空元信息)`。

    参数收 `str | bytes | None` 而不是只有 `str`：`ArticleFetcher` 手里是响应字节，
    而 trafilatura 收字节时会自己按 `<meta charset>` 解（GBK 页面靠这一步才对）。
    见模块 docstring「编码」一节。

    `url` 只用于元信息（OG 标签、相对链接），不参与抓取——本函数**不发请求**，
    它是个纯函数，测试可以直接塞字符串。

    ## 为什么不用 `extract()`

    `trafilatura.extract()` 只返回正文文本，元信息要另调 `extract_metadata()`，
    等于把同一份 HTML 解析两遍。`bare_extraction(with_metadata=True)` 一次给全。

    ## 为什么吞掉所有异常

    trafilatura 对畸形 HTML 的行为不统一：空串与 `None` 返回 `None`，但某些
    结构（坏字符集声明、极深嵌套）会从 lxml 层抛 `ValueError` / `ParserError`。
    抓取层的契约是「失败也要能入库」（技术方案 §4.10），让一条脏页面把 worker
    打断是这个契约最直接的违背。`Exception` 不含 `KeyboardInterrupt`，
    退出信号不会被吞。
    """
    meta = empty_meta()
    meta["url"] = url.strip()

    if not html:
        return "", meta

    try:
        from trafilatura import bare_extraction
    except ImportError as exc:  # pragma: no cover - 依赖缺失只可能是装歪了
        log.warning("trafilatura 不可用，正文抽取降级为保留链接：%s", exc)
        return "", meta

    try:
        doc: Any = bare_extraction(
            html,
            url=url.strip() or None,
            # favor_precision：宁可少抽（漏掉一句引言）也不要多抽（带上导航与推荐位）。
            # 「去广告去导航」是本任务的验收判据，多抽的那点内容是负分。
            favor_precision=True,
            include_comments=False,  # 评论区不是正文，且量常常大于正文
            include_tables=True,  # 表格里的数据也是正文，不能丢
            with_metadata=True,
        )
    except Exception as exc:  # noqa: BLE001 抓取层兜底，见本函数 docstring
        log.debug("正文抽取失败 url=%s：%s: %s", url, type(exc).__name__, exc)
        return "", meta

    # **用 `.as_dict()` 而不是 `as_dict=True`**：2.4.0 起后者带
    # `DeprecationWarning: "as_dict" will be removed`，而 2.5 会真的删掉它。
    # pyproject 锁的是 `<2.5`，但锁上界不是「永远不升」——写成方法调用，
    # 升到 2.5 时这个文件一行都不用改。
    data = _as_mapping(doc)
    if data is None:
        return "", meta

    text = data.get("text")
    body = text.strip() if isinstance(text, str) else ""

    meta["title"] = _text_of(data.get("title"))
    meta["author"] = _text_of(data.get("author"))
    meta["date"] = _text_of(data.get("date"))
    meta["sitename"] = _text_of(data.get("sitename"))
    # 元信息里的 url 优先于入参：跟随重定向后 trafilatura 拿到的是规范地址
    meta["url"] = _text_of(data.get("url")) or meta["url"]
    meta["text_len"] = len(body)
    return body, meta


def _as_mapping(doc: object) -> dict[str, Any] | None:
    """把 `bare_extraction` 的返回值统一成 dict。

    两种形态都要收：`Document` 对象（2.4 的默认）与 `as_dict=True` 给的 dict。
    只认一种的话，升级/降级 trafilatura 时现象是「正文全空但不报错」。
    """
    if doc is None:
        return None
    if isinstance(doc, dict):
        return doc
    to_dict = getattr(doc, "as_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, dict):
            return result
    return None


# ── 取 HTML：本文件唯一出网点 ─────────────────────────────────────


@dataclass(frozen=True)
class HtmlResponse:
    """一次取 HTML 的结果。`status == 0` 表示**没拿到响应**（超时 / 连接失败）。

    返回结构而不是抛异常：抓取失败是常态业务结果（对方 404、被墙、验证页），
    每一处都要 `try/except` 会把「为什么失败」这段信息拆散到多个 except 分支。
    """

    status: int = 0
    final_url: str = ""
    content: bytes = b""
    error: str = ""


class HtmlGetter(Protocol):
    """`ArticleFetcher` 依赖的唯一能力。假实现让本文件的用例完全不联网。"""

    async def __call__(self, url: str) -> HtmlResponse: ...


class HttpxHtmlGetter:
    """`httpx` 的装配。四条口径见模块 docstring。"""

    def __init__(self, *, client_factory: Callable[..., Any] | None = None) -> None:
        """`client_factory` 是普通构造参数，不 monkeypatch：让用例毫秒级跑完。

        默认值延迟到 `__call__` 里取——模块顶层不 `import httpx`，
        `import kb.extract.article` 就不必要求 httpx 已装。
        """
        self._client_factory = client_factory

    async def __call__(self, url: str) -> HtmlResponse:
        import httpx

        factory = self._client_factory or httpx.AsyncClient
        client = factory(
            # 容器里残留代理变量会让请求走到不存在的地址然后卡死
            trust_env=False,
            timeout=httpx.Timeout(
                connect=ARTICLE_CONNECT_SEC,
                read=ARTICLE_READ_SEC,
                write=ARTICLE_CONNECT_SEC,
                pool=ARTICLE_CONNECT_SEC,
            ),
            # 文章的短链与 http→https 都靠 302，不跟随等于整站抽不到
            follow_redirects=True,
            headers=dict(_HEADERS),
        )
        try:
            return await self._get(client, url)
        finally:
            await _close(client)

    async def _get(self, client: Any, url: str) -> HtmlResponse:
        """发一次 GET，边读边判字节上限，总时长被 `wait_for` 兜住。

        ## 为什么必须边读边判，不能读完再看 `len(content)`

        `MAX_HTML_BYTES` 是为了防「服务端把一个 2 GB 的文件当 HTML 吐」。若先
        `response.content` 收全再判，内存已经吃满了——在平板上那是 OOM kill，
        不是一条降级记录。`kb/media/fetch.py` 的 `_read` 是同一个理由。

        ## 为什么总时长用 `wait_for` 而不是只靠 `httpx.Timeout`

        `httpx.Timeout` 没有 total 字段（`kb/media/config.py` 记过），服务端每
        19 秒吐一个字节就能让 `read` 超时永不触发，一次抓取挂死。
        `wait_for` 取消底层任务时连接被丢弃，这正是我们要的。
        """
        try:
            return await asyncio.wait_for(
                self._stream(client, url), timeout=ARTICLE_TOTAL_SEC
            )
        except TimeoutError:
            return HtmlResponse(
                error=(
                    f"抓取超时（连接 {ARTICLE_CONNECT_SEC:.0f}s / "
                    f"读 {ARTICLE_READ_SEC:.0f}s / 总 {ARTICLE_TOTAL_SEC:.0f}s）"
                )
            )
        except _TooLarge as exc:
            return HtmlResponse(error=str(exc))
        except Exception as exc:  # noqa: BLE001 传输层异常一律收成记录
            # 不把 httpx 的异常类型漏给上层：让 router / worker 认识 httpx，
            # 等于把传输实现漏出本模块（`kb/media/fetch.py` 同一个口径）
            return HtmlResponse(error=f"{type(exc).__name__}: {exc}")

    async def _stream(self, client: Any, url: str) -> HtmlResponse:
        collected: list[bytes] = []
        total = 0
        async with client.stream("GET", url) as response:
            status = int(response.status_code)
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_HTML_BYTES:
                    # 不读完就抛：剩下的字节对「抽正文」毫无用处，读它只是烧流量
                    raise _TooLarge(
                        f"页面超过 {MAX_HTML_BYTES} 字节上限（已读 {total}），"
                        "不抽取（已保留链接）"
                    )
                collected.append(chunk)
            return HtmlResponse(
                status=status,
                final_url=str(getattr(response, "url", "") or url),
                content=b"".join(collected),
            )


class _TooLarge(Exception):
    """读到超过 `MAX_HTML_BYTES`。内部异常，`_get` 立刻把它收成 `HtmlResponse`。"""


async def _close(client: Any) -> None:
    """关客户端。假实现可能只有 `close()`，也可能两个都没有。"""
    for name in ("aclose", "close"):
        closer = getattr(client, name, None)
        if closer is None:
            continue
        result = closer()
        if asyncio.iscoroutine(result):
            await result
        return


# ── 组装：把 HTML 变成一条可入库的结果 ────────────────────────────


def _fallback_title(text: str) -> str:
    """trafilatura 没给出标题时的兜底：取正文首行。

    **必须有兜底**：`store.items.apply_extract` 成功时无条件
    `title = :t`，传空串会把入库时从分享文案里提取的标题**覆盖成空**。
    用户看到的是「抓取成功但标题没了」，而这不会报任何错。
    """
    first = text.strip().splitlines()[0].strip() if text.strip() else ""
    return clip_title(first)


def clip_title(title: str) -> str:
    """把标题截到 `TITLE_LIMIT`。空标题原样返回空串（由调用方决定兜底）。

    ## 为什么截断点在抓取层

    `store.items.apply_extract` 写 `title` 时**不做长度校验**：`TITLE_LIMIT`
    只在 `title_from_text` / `title_from_share_text` 这两个入库入口生效。
    所以一条 OG 标题写了 400 字（或整段 description 被当成 title）的页面，
    标题会原样进库，在列表卡上占满三行。抓取层是唯一见过它的地方。

    截断用 `…` 收尾而不是硬切：硬切的结果看起来像「标题本来就这样」，
    而省略号明确告诉读者后面还有。
    """
    text = (title or "").strip()
    if len(text) <= TITLE_LIMIT:
        return text
    return text[: TITLE_LIMIT - 1] + "…"


@dataclass
class ArticleFetcher:
    """`router.extract()` 期望的文章抓取器。

    ```python
    fetcher = ArticleFetcher()            # 生产
    outcome = await fetcher.fetch(url)    # 永不抛，失败也是 ExtractOutcome
    ```

    `html_getter` 可注入：用例塞假实现就不联网，也能精确造出「404」「超时」
    「正文只有 30 字」这些真实场景（打真网造不出来）。
    """

    html_getter: HtmlGetter = field(default_factory=HttpxHtmlGetter)

    async def fetch(self, url: str) -> ExtractOutcome:
        """抓一条 URL，返回可直接入库的 `ExtractOutcome`。**永不抛异常。**

        失败一律 `ok=False` + `kind="link"` + `error` 有原因——这是技术方案 §4.10
        第三层降级的落点：记录不能丢，`worker` 会把 `error` 写进 `jobs.error`，
        条目保持 `kind='link'`，用户仍能在界面上看到它并重试。
        """
        target = (url or "").strip()
        if not target:
            return _failed("链接为空，无法抓取")

        try:
            response = await self.html_getter(target)
        except Exception as exc:  # noqa: BLE001 取 HTML 的任何异常都是「这次没抓到」
            log.warning("取 HTML 异常 url=%s：%s: %s", target, type(exc).__name__, exc)
            return _failed(f"取 HTML 异常：{type(exc).__name__}: {exc}")

        if response.error:
            return _failed(f"抓取失败：{response.error}")

        status = response.status
        if not 200 <= status < 300:
            return _failed(f"HTTP {status}，页面没拿到（已保留链接）")

        if not response.content:
            return _failed("响应为空（0 字节），页面没拿到（已保留链接）")

        if len(response.content) > MAX_HTML_BYTES:
            # 正常路径下 `HttpxHtmlGetter._stream` 已经在读的时候拦住了。
            # 这一条兜的是**注入的 getter**（比如读本地文件的假实现）：
            # `HtmlGetter` 是 Protocol，本类不能假设对方也做了体积守卫。
            return _failed(
                f"页面 {len(response.content)} 字节超过 {MAX_HTML_BYTES} 上限，"
                "不抽取（已保留链接）"
            )

        # 正文解析用**重定向之后的地址**：`<base href>` 与相对链接要靠它解析成
        # 绝对地址，拿到的是短链（`t.cn/xxx`）时 meta 里的 url 就没有意义。
        # `raw_url` 仍写入参那个：去重用的是用户存进来的链接，不是跳转终点。
        base_url = response.final_url or target
        body, meta = extract_main_text(response.content, url=base_url)
        # 与 parsehub 路线同一条上限：超过 50 万字符的正文截断并记日志
        text = clip_content(body)
        length = len(text)
        if length < MIN_ARTICLE_CHARS:
            # M2-07：静态路径只拿到几十字时，先试一次无头浏览器渲染。
            # 六条判据全在 `_render_fallback` 里；返回 `None` 表示「没法兜底」，
            # 走下面那句既有的「正文过短」——**那条路径的文案一个字不动**。
            fallback = self._render_fallback(
                target, length, raw=response.content, base_url=base_url
            )
            if fallback is not None:
                return fallback
            return _failed(
                f"正文过短（{length} 字符 < {MIN_ARTICLE_CHARS}），"
                "可能是验证页或空壳页（已保留链接）"
            )

        title = clip_title(meta["title"]) or _fallback_title(text)
        platform = meta["sitename"] or (domain_of(meta["url"] or target) or "")
        log.info("文章抽取成功 url=%s 正文=%d 字 标题=%r", target, length, title[:40])
        return ExtractOutcome(
            ok=True,
            route=ROUTE_ARTICLE,
            # 走 article 路线且已抽到正文，就是文章：不套 `decide_kind` 的 300 字门槛
            # ——那条门槛是给「平台返回多形态、要按媒体与字数猜」的路线用的，
            # 而这里类型已经确定。套上去会让 200–300 字的短公告被判成 link。
            kind=KIND_ARTICLE,
            data=ExtractResult(
                kind=KIND_ARTICLE,
                title=title,
                content_text=text,
                raw_url=target,
                platform=platform,
                # M2-08：抽正文用的就是这份字节，快照要的就是它（原始字节、不解码）。
                html=response.content,
            ),
        )

    def _render_fallback(
        self, url: str, static_length: int, *, raw: bytes, base_url: str
    ) -> ExtractOutcome | None:
        """静态路径只拿到几十字时，试一次无头浏览器渲染（M2-07）。

        **返回 `None` 表示「没法兜底」**，调用方走既有「正文过短」文案。返回
        `ExtractOutcome` 时可能是成功，也可能是三条新文案之一。

        ## 六条判据（`kb/extract/headless.py` 只提供第 ④⑤⑥ 条的判定结果）

        | # | 判据 | 这里怎么判 |
        |---|---|---|
        | ① | 已走到正文阈值分支 | 由控制流保证——本方法只在那一个分支里被调用 |
        | ② | 原始 HTML 里真的有脚本 | `b"<script" in raw.lower()`，**在 fork 之前** |
        | ③ | 开关没关 | `headless.enabled()` |
        | ④ | 本机有可执行文件 | `headless.binary() is not None` |
        | ⑤ | 本进程没熔断 | `headless.disabled()` |
        | ⑥ | 没有另一个渲染在跑 | `headless.acquire(blocking=False)` |

        ## 为什么判据 ② 必须在 fork 之前

        平板实测：极简静态页（`example.com` 这种页面里一个 `<script>` 都没有）用
        `--virtual-time-budget` 会**超时 rc=124**——它等不到 JS 活动就一直挂着。
        而「正文太短」与「页面没有 JS」在现实里高度重合（空壳页、纯图页、极简首页
        都是这样）。不先挡这一道，兜底本身就会变成主要成本：每条 20 秒。
        """
        # ② 先挡最容易触发兜底的那一类，零网络成本、零等待
        if b"<script" not in raw.lower():
            return None
        # ③④⑤⑥ 四条，任一为假都不 fork，走既有文案
        if not _render_enabled():
            return None
        if headless.binary() is None:
            return None
        if headless.disabled():
            return None
        if not headless.acquire(blocking=False):
            log.debug("另一个渲染正在跑，本条不兜底 url=%s", url)
            return None
        try:
            try:
                result = headless.render(
                    url,
                    # UA 的唯一来源是本模块的 `USER_AGENT`：两条抓取路径必须是同一个
                    # 身份，否则同一个页面在两条路径下是**不同的 DOM**，而那种差异
                    # 在日志里与「页面真的没内容」长得一样。
                    user_agent=USER_AGENT,
                    max_bytes=MAX_HTML_BYTES,
                    timeout=headless.RENDER_TOTAL_SEC,
                )
            except Exception as exc:  # noqa: BLE001 见下
                # `render()` 唯一「故意上抛」的异常是 `OSError`（含磁盘满：
                # `mkstemp` / `open` 写不下时抛 `No space left on device`）。
                # **不许吞成「渲染失败」**：`disk` 类的文案正是用户该看到的那句
                # （「平板空间不够了，先清一下回收站」），归到 `other` 会让他去反复
                # 点重试。这里原样拼进「取 HTML 异常」——这个模板已在登记表里，
                # 而 `_DISK_WORDS` 的判定排在最前，所以它稳定归 `disk`。
                #
                # 捕 `Exception` 而不是只捕 `OSError`：`fetch()` 对外的承诺是
                # 「永不抛」，而 `render()` 的实现将来可能多出别的异常类型。
                log.warning("渲染异常 url=%s：%s: %s", url, type(exc).__name__, exc)
                return _failed(f"取 HTML 异常：{type(exc).__name__}: {exc}")
        finally:
            # 与 `acquire()` 成对：漏掉这一行，本进程之后**再也不会兜底**
            headless.release()

        if not result.ok:
            return self._render_failure(result, static_length)

        # 渲染成功：用同一套抽取再跑一遍（不另写一套 DOM 文本提取）
        body, meta = extract_main_text(result.html, url=base_url)
        text = clip_content(body)
        rendered_length = len(text)
        if rendered_length < MIN_ARTICLE_CHARS:
            return _failed(
                f"正文过短（{static_length} 字符 < {MIN_ARTICLE_CHARS}），"
                f"无头浏览器渲染后仍只有 {rendered_length} 字符（已保留链接）"
            )

        title = clip_title(meta["title"]) or _fallback_title(text)
        platform = meta["sitename"] or (domain_of(meta["url"] or url) or "")
        # 这条日志是「兜底到底有没有生效」的唯一证据。没有它，一次白跑的渲染
        # 与一次真的救回来的渲染在别处长得一样。
        log.info(
            "无头浏览器兜底生效 url=%s 静态=%d 字 渲染=%d 字 DOM=%d 字节 耗时=%dms",
            url,
            static_length,
            rendered_length,
            result.size,
            result.elapsed_ms,
        )
        # 与静态路径**同一套字段**：两条路径的产物必须同构，否则下游（标题兜底、
        # platform 显示）会在其中一条上悄悄缺一项。
        return ExtractOutcome(
            ok=True,
            route=ROUTE_ARTICLE,
            kind=KIND_ARTICLE,
            data=ExtractResult(
                kind=KIND_ARTICLE,
                title=title,
                content_text=text,
                raw_url=url,
                platform=platform,
                # M2-08：渲染兜底时「用来抽正文的那一份」是渲染后的 DOM，
                # 与静态路径同一条纪律（快照与正文同源）。
                html=result.html,
            ),
        )

    def _render_failure(
        self, result: headless.RenderResult, static_length: int
    ) -> ExtractOutcome | None:
        """把 `RenderResult` 的失败码翻译成一条 `ExtractOutcome`。

        **`RENDER_UNAVAILABLE` / `RENDER_DISABLED` 返回 `None`**：这两种「本刻
        不可用」不产生新文案（设计 §5.4）。给它们一句「本机没有可用的无头浏览器」
        并归 `other`（可重试）会让用户得到一个**永远点不动**的重试按钮——重试一百
        次 chromium 还是没装。

        `RENDER_TOOLARGE` 单独走 `toolarge`（不可重试：页面就是那么大）；
        其余三种（超时 / 退出码 / 空输出）合起来走 `other`（可重试：本地浏览器是
        这台机器上最不稳定的组件，崩一次下一分钟自己好了是这里最常见的形态）。
        """
        if result.code in (headless.RENDER_UNAVAILABLE, headless.RENDER_DISABLED):
            log.debug("渲染不可用（%s），本条走既有降级", result.code)
            return None
        if result.code == headless.RENDER_TOOLARGE:
            return _failed(
                f"无头浏览器渲染结果 {result.size} 字节超过 {MAX_HTML_BYTES} 上限，"
                "不抽取（已保留链接）"
            )
        # ⚠️ 这句里**不许**出现 `Timeout` / `抓取超时` / `响应为空` / `SSL`
        # （会被 `_NET_WORDS` 抢走判成 `net`），也**不许**带 `正文过短` 前缀
        # （会被 `_NO_TEXT_WORDS` 抢走判成 `no_text`，夺走重试按钮）。
        detail = result.detail or headless.failure_detail(result.code)
        return _failed(
            f"页面渲染失败（{detail}），静态路径只拿到 {static_length} 字符（已保留链接）"
        )


def _render_enabled() -> bool:
    """`KB_HEADLESS_ENABLED` 判据的落点。

    直接转给 `headless.enabled()`，不在本文件再解析一遍环境变量：两份解析是必然
    漂移的坑（`kb/backup/config.py` 的 `KB_BACKUP_ENABLED` 就是唯一落点）。
    单独留一个函数是因为设计 §1.1 把它列为判据 ③，用例要能定位到它。
    """
    return headless.enabled()


def _failed(error: str) -> ExtractOutcome:
    """失败的统一形状：`ok=False` + `link` + 有原因。**别在别处再造一份。**"""
    return ExtractOutcome(ok=False, route=ROUTE_ARTICLE, kind=KIND_LINK, error=error)


def make_fetcher() -> ArticleFetcher:
    """生产装配点。`worker` 只调它，不关心 `HttpxHtmlGetter` 的存在。"""
    return ArticleFetcher(html_getter=HttpxHtmlGetter())
