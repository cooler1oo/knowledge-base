"""M2-02 真库验收：article 路线抓完，`items.kind` 与 `content_text` 真的变了。

## 为什么这一层必须用真库

`run_fetch` 的效果只有两个观测点：`items` 里落下的 `kind` / `content_text`，
以及 `jobs` 里的 `state` / `error`。用假连接只能断言「SQL 字符串里有这些词」，
证明不了 `apply_extract` 真的把正文写进去了——而「抽到了但没落库」正是这条
链路最容易出现的空洞：日志显示「文章抽取成功 6897 字」，界面上正文是空的。

## 网络怎么办

**不打真网。** 这两条用例验的是「接线 + 落库」，不是「trafilatura 抽得好不好」
（那件事由 `tests/test_extract_article.py` 用固定的 HTML 验，覆盖更准）。
所以注入一个读本地 HTML 的 `LocalHtmlGetter`，走的是**真实**的
`ArticleFetcher.fetch()` → `extract_main_text()` → `apply_extract` 全链路，
只有最外层的字节来源是本地文件。

真网抓取在 `tests/test_extract_article_live.py`（标 `external`，默认跳过）。

## 判据对应

| 用例 | 判据 |
|---|---|
| 抓取成功 | `items.kind='article'` 且 `content_text` 非空（真机判据 4 的等价物） |
| 抓取失败 | 降级 `kind='link'`、`jobs.error` 有原因、条目仍在（真机判据 5） |
"""

from __future__ import annotations

import pytest

from kb.extract.article import ArticleFetcher, HtmlResponse
from kb.store import items as items_store
from kb.store.db import connect
from kb.store.migrate import discover, migrate
from kb.worker import steps

pytestmark = pytest.mark.pg

#: 一段「真实网页」形状的 HTML：导航 + 广告 + 正文 + 表格 + 页脚。
#: 正文来源是本地文件，抽取链路是真的。
ARTICLE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>本地验收入口 - 测试站</title>
<meta property="og:site_name" content="测试站"/>
</head><body>
<nav><a href="/">首页</a><a href="/about">关于</a><a href="/login">登录</a></nav>
<div class="ad">广告位招租</div>
<article><h1>真库验收用的文章</h1>
<p>这一段是正文的第一段，用来验证抽取结果真的落进了 items.content_text 而不是只出现在日志里。再补一些字数让正文长度超过阈值。文章正文长度必须超过 MIN_ARTICLE_CHARS（200 字符）才会被判为抽取成功，否则走的是「正文过短，降级为 link」那条路——而两条路的断言完全不同，所以这堆铺垫文字是必要的，不是凑数。</p>
<p>第二段继续说明：导航、广告、页脚都不该出现在抽取结果里，而下面的表格数据必须保留，因为表格里的数字就是正文本身。这一段再补充一些内容，确保抽取出来的正文长度稳稳超过两百个字符，让这条用例测的是「成功抽取」，而不是在无意中测「正文过短降级」。</p>
<p>第三段：测试数据与实现阈值必须对齐。阈值是 200 字符（kb/extract/article.py::MIN_ARTICLE_CHARS），当测试页面的正文只有一百多字时，用例会因为「正文过短」而失败，但失败信息指向的是 kind 不对——这会让人误以为是类型判定坏了，实际是测试数据不够长。这类「用例数据与实现约定不一致」的错，是最容易误导排障方向的一种，所以在数据里写清为什么。</p>
<table><tr><th>项目</th><th>数值</th></tr><tr><td>单价</td><td>199</td></tr></table>
</article>
<footer>版权所有 · 京ICP备00000000号</footer>
</body></html>"""


@pytest.fixture(scope="session")
def fresh_db(pg_cfg):
    admin = connect(pg_cfg.with_database("postgres"))
    admin.run(f'drop database if exists "{pg_cfg.database}" with (force)')
    admin.run(f'create database "{pg_cfg.database}"')
    admin.close()

    conn = connect(pg_cfg)
    try:
        migrate(conn, discover())
    finally:
        conn.close()
    return pg_cfg


@pytest.fixture
def conn(fresh_db):
    c = connect(fresh_db)
    c.run("begin")
    try:
        yield c
    finally:
        c.run("rollback")
        c.close()


class LocalHtmlGetter:
    """把「取 HTML」换成读预置字节。`error` 与状态码都能造。"""

    def __init__(self, html: str = "", *, status: int = 200, error: str = "") -> None:
        self.html = html
        self.status = status
        self.error = error
        self.calls: list[str] = []

    async def __call__(self, url: str) -> HtmlResponse:
        self.calls.append(url)
        if self.error:
            return HtmlResponse(error=self.error)
        return HtmlResponse(
            status=self.status, final_url=url, content=self.html.encode("utf-8")
        )


def _make_item(conn, url: str) -> tuple[int, int]:
    """建一条 URL 条目并领出它的 fetch job。返回 `(item_id, job_id)`。"""
    created = items_store.create_item(
        conn,
        kind="link",
        url=url,
        url_norm=items_store.normalize_url(url),
        title="从分享文案来的标题",
        source_domain=items_store.host_of(url),
        content_text=None,
        step="fetch",
    )
    job = conn.run(
        "select id from jobs where item_id = :i and step = 'fetch'", i=created.id
    )[0]
    return created.id, int(job[0])


def _article_kind_registered(conn) -> None:
    """`article` 必须真的登记在 `item_kinds` 里，否则写库会被外键挡下。

    单独断言这一条的理由：`decide_kind` 早就会返回 `article`（R3 就有），
    而「`item_kinds` 里有没有这一行」是另一件事——少了它，现象是「抓取成功但
    `apply_extract` 抛外键冲突」，而错误信息只提到 item_kinds 这个表名。
    """
    rows = conn.run("select 1 from item_kinds where kind = 'article'")
    assert rows, "item_kinds 里没有 article，正文抽取落库会被外键拒绝"


def test_抓取文章成功后_kind_是_article_且正文非空(conn):
    _article_kind_registered(conn)

    url = "https://example.com/blog/post"
    item_id, job_id = _make_item(conn, url)
    fetcher = ArticleFetcher(html_getter=LocalHtmlGetter(ARTICLE_HTML))

    steps.run_fetch(conn, item_id, job_id, extractor=fetcher.fetch)

    row = conn.run(
        "select kind, title, content_text from items where id = :i", i=item_id
    )[0]
    kind, title, content = str(row[0]), str(row[1]), str(row[2] or "")

    assert kind == "article", f"kind 没变成 article，实际是 {kind}"
    assert content.strip(), "content_text 是空的——抽到了但没落库"
    assert "这一段是正文的第一段" in content
    assert "单价" in content, "表格数据丢了"
    assert "首页" not in content, "导航被写进正文了"
    assert "广告位招租" not in content, "广告被写进正文了"
    assert "京ICP备" not in content, "页脚被写进正文了"

    assert title.strip(), "标题被覆盖成空串了"
    assert "真库验收用的文章" in title or "本地验收入口" in title

    job = conn.run("select state, error from jobs where id = :j", j=job_id)[0]
    assert str(job[0]) == "done"
    assert job[1] is None


def test_抓取失败时降级为_link_记录不丢且原因可见(conn):
    """技术方案 §4.10 第三层降级的真库证据：条目仍在、kind 仍是 link、
    `jobs.error` 写明原因。少任何一条，用户在界面上就看不到这条内容。"""
    url = "https://example.com/blog/not-exist"
    item_id, job_id = _make_item(conn, url)
    fetcher = ArticleFetcher(html_getter=LocalHtmlGetter(status=404))

    steps.run_fetch(conn, item_id, job_id, extractor=fetcher.fetch)

    row = conn.run("select kind, url, title from items where id = :i", i=item_id)[0]
    assert str(row[0]) == "link", "失败不该改 kind"
    assert str(row[1]) == url, "链接丢了"
    assert str(row[2]).strip(), "标题不该被清空"

    job = conn.run("select state, error, attempts from jobs where id = :j", j=job_id)[0]
    # **第 1 次失败不是 `failed` 而是 `pending`**（2026-11-29 实测修正）。
    # `jobs.mark_failed` 的 SQL 是
    #   `state = case when attempts + 1 >= 3 then 'failed' else 'pending' end`
    # 即「失败计一次、退避重试，第 3 次才放弃」——这是刻意设计的重试机制
    # （退避 1 分钟 × 2^attempts，避免上游被打爆或一次抖动饿死任务）。
    # 本条用例原先断言 `failed`，是把「一次失败」当成了「彻底失败」，
    # 会与重试机制直接冲突。断言改成：计了一次失败、进了 pending 等待重试。
    assert str(job[0]) == "pending", f"第 1 次失败应进 pending 等重试，实际 {job[0]}"
    assert int(job[2]) == 1, f"attempts 应计为 1，实际 {job[2]}"
    assert "404" in str(job[1] or ""), f"失败原因没写清：{job[1]}"


def test_正文过短时也降级并说明原因(conn):
    """验证页 / 空壳页抽出几十个字。判成功的话，用户拿到一篇「有标题没正文」
    的条目，而且没有任何提示说明为什么。"""
    url = "https://example.com/blog/verify"
    item_id, job_id = _make_item(conn, url)
    page = (
        "<html><head><title>请稍后</title></head>"
        "<body><div>当前环境异常，完成验证后即可继续访问。</div></body></html>"
    )
    fetcher = ArticleFetcher(html_getter=LocalHtmlGetter(page))

    steps.run_fetch(conn, item_id, job_id, extractor=fetcher.fetch)

    kind = conn.run("select kind from items where id = :i", i=item_id)[0][0]
    assert str(kind) == "link"

    error = conn.run("select error from jobs where id = :j", j=job_id)[0][0]
    assert "正文过短" in str(error or "")
