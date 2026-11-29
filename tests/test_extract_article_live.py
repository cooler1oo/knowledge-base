"""真机验收：真实 URL 的正文抽取。**默认不跑**（标 `external`）。

跑法：
    python -m pytest tests/test_extract_article_live.py -q -m external

## 为什么单独一个文件

`tests/test_extract_article.py` 全部用固定 HTML，跑得快但证明不了「真实页面抽得出来」；
本文件打真网，证明的是另一件事：**真实网站的 DOM、编码、重定向路径都在本实现的
覆盖面之内**。两者的失败含义完全不同——前者红说明代码坏了，后者红可能只是
「对方站点改版/被墙」，所以它不能进默认套件（否则抖音改版会让整个测试变红，
掩盖真正的代码回归，与 `tests/test_extract_live.py` 同一个口径）。

## URL 的选择

不用公众号与知乎：前者需要 `__biz` 之类的一次性参数（链接几天就失效，钉在测试里
必然变红），后者未登录会返「安全验证」页。用**长期稳定**的博客文章页：

- `ruanyifeng.com` 的周刊页：静态 HTML、无登录、URL 自 2019 年起未变
- `example.com`：IANA 保留域名，专门用于文档与测试，它的 404 是稳定的
"""

from __future__ import annotations

import pytest

from kb.extract.article import ArticleFetcher, make_fetcher
from kb.extract.router import extract

pytestmark = pytest.mark.external

#: 2026-11-29 本机实测：HTTP 200，抽出 6897 字，标题「科技爱好者周刊（第 285 期）…」
STABLE_ARTICLE = "https://www.ruanyifeng.com/blog/2024/01/weekly-issue-285.html"
#: IANA 保留域名。`/` 是 200 的空壳页（正文过短），下面那条路径是稳定 404。
STABLE_404 = "https://example.com/definitely-not-a-real-path-xyz"


@pytest.mark.asyncio
async def test_真实文章能抽出正文与标题():
    """判据 4 的等价物：真实 URL → `kind='article'` 且 `content_text` 有内容。"""
    fetcher = make_fetcher()

    outcome = await extract(STABLE_ARTICLE, article_fetcher=fetcher)

    assert outcome.ok is True, f"抓取失败：{outcome.error}"
    assert outcome.route == "article"
    assert outcome.kind == "article"

    assert outcome.data is not None
    data = outcome.data
    assert data.title.strip(), "标题是空的"
    assert len(data.content_text) >= 200, f"正文太短：{len(data.content_text)} 字"
    assert data.raw_url == STABLE_ARTICLE
    # 正文里不该出现导航词（真实页面的导航是「关于」/「存档」这类链接）
    assert "京ICP备" not in data.content_text, "页脚被抽进正文了"


@pytest.mark.asyncio
async def test_不存在的_URL_降级为_link_且原因可见():
    """判据 5：抓不到不能丢记录。这条钉的是「HTTP 4xx 也走降级」。

    降级路径比成功路径更容易被后来的改动破坏：把 `raise` 加回去、或把
    `ok=False` 改成抛异常，单测里的假 getter 不会发现。
    """
    fetcher = ArticleFetcher()

    outcome = await extract(STABLE_404, article_fetcher=fetcher)

    assert outcome.ok is False
    assert outcome.kind == "link", "失败必须降级成 link，不能留个空的 article"
    assert outcome.data is None
    assert outcome.error, "失败原因不能是空串——界面要靠它显示「处理失败，可重试」"
    assert "404" in outcome.error or "抓取失败" in outcome.error
