"""抓取层的纯逻辑单测：把 ParseHub 的三种 media 形状归一成统一结构。

为什么不连网：这些用例全部用 `tests/fixtures/` 里的真实响应快照（已脱敏），
毫秒级跑完。真抓取由 `tests/test_extract_live.py` 标 `external` 单独跑。

夹具来源（2026-11-27 实测，两条都是真实抖音链接）：
- `douyin_video.json`：`media` 是 **dict**
- `douyin_image.json`：`media` 是 **list**

这两条形状差异是本模块存在的理由：不归一，视频能跑、图文必崩。
"""

from __future__ import annotations

import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict[str, object]:
    data = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


# ── 归一化：media 三形态 ──────────────────────────────────────


def test_视频的_media_是单个_dict_也要归一成列表():
    """ParseHub 对视频返回 dict、对图文返回 list。归一后调用方只处理列表。"""
    from kb.extract.normalize import normalize_payload

    result = normalize_payload(load("douyin_video"))

    assert result.kind == "video"
    assert len(result.media) == 1
    assert result.media[0].role == "video"


def test_图文的_media_是列表_每一张都要保留():
    from kb.extract.normalize import normalize_payload

    result = normalize_payload(load("douyin_image"))

    assert result.kind == "image"
    assert len(result.media) == 1
    assert result.media[0].role == "image"


def test_多图图文_每张图都变成独立媒体项():
    """实测那条图文只有 1 张图，多图行为按源码推断。这里用构造数据把契约钉住：
    ImageParseResult 的 media 是 Sequence，有几张就该出几项。"""
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "douyin",
        "type": "image",
        "title": "三张图",
        "content": "",
        "raw_url": "https://example.invalid/note/1",
        "media": [
            {
                "url": "https://example.invalid/a.jpg",
                "ext": "jpg",
                "width": 100,
                "height": 200,
            },
            {
                "url": "https://example.invalid/b.jpg",
                "ext": "jpg",
                "width": 100,
                "height": 200,
            },
            {
                "url": "https://example.invalid/c.jpg",
                "ext": "jpg",
                "width": 100,
                "height": 200,
            },
        ],
    }
    result = normalize_payload(payload)

    assert len(result.media) == 3
    assert [m.url for m in result.media] == [
        "https://example.invalid/a.jpg",
        "https://example.invalid/b.jpg",
        "https://example.invalid/c.jpg",
    ]


def test_media_为_None_时不崩():
    """上游可能对某些内容不给媒体。归一后应是空列表，不是 None。"""
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "douyin",
        "type": "video",
        "title": "没有媒体",
        "content": "",
        "raw_url": "https://example.invalid/x",
        "media": None,
    }
    result = normalize_payload(payload)

    assert result.media == []


# ── duration 换算：单位因平台而异 ─────────────────────────────
#
# 2026-11-27 实测发现上游库自身不一致，这是本模块最容易写错的地方：
#
#   抖音   duration = 445071   整数，**毫秒**  （按秒解释是 123.6 小时，不可能）
#   B站    duration = 302.934  浮点，**秒**    （ParseHub 注释说「秒」对 B站 成立）
#
# 也就是说「所有平台都是毫秒」是错的，「所有平台都是秒」也是错的。
# 判据是数值本身：真实视频不可能超过约 12 小时（43200 秒 = 43200000 毫秒），
# 所以毫秒值一定 ≥ 43200000 量级。用这个下界区分，比按平台名硬编码可靠——
# 平台名会变，数值量级不会。


def test_抖音毫秒值要换算成秒():
    """实测 duration=445071 是毫秒。不换算会把 7 分钟视频记成 5 天。"""
    from kb.extract.normalize import normalize_payload

    result = normalize_payload(load("douyin_video"))

    assert result.media[0].duration_sec == 445


def test_B站秒值不换算_浮点取整():
    """实测 B站 duration=302.934，单位就是秒。再除以 1000 会变成 0。

    浮点必须能收：上一版 `_as_int` 对 float 返回 None，导致 B站 时长整条丢失。
    """
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "bilibili",
        "type": "video",
        "title": "B站视频",
        "content": "",
        "raw_url": "https://www.bilibili.com/video/BV1esyZz7ExF",
        "media": {
            "url": "https://example.invalid/v.mp4",
            "ext": "mp4",
            "duration": 302.934,
        },
    }
    result = normalize_payload(payload)

    assert result.media[0].duration_sec == 302


def test_B站第二条秒值也要正确():
    """第二条实测 214.738。单条通过不算通过。"""
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "bilibili",
        "type": "video",
        "title": "t",
        "content": "",
        "raw_url": "https://www.bilibili.com/video/BV1oSyJz1EiC",
        "media": {
            "url": "https://example.invalid/v.mp4",
            "ext": "mp4",
            "duration": 214.738,
        },
    }
    assert normalize_payload(payload).media[0].duration_sec == 214


def test_短视频的毫秒值也不能被误判成秒():
    """边界：3 秒的抖音短视频 = 3000 毫秒。若阈值设得太高（比如 10000），
    它会走「当秒处理」分支变成 3000 秒 = 50 分钟。这条钉住下界要够低。"""
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "douyin",
        "type": "video",
        "title": "三秒视频",
        "content": "",
        "raw_url": "https://example.invalid/x",
        "media": {
            "url": "https://example.invalid/v.mp4",
            "ext": "mp4",
            "duration": 3000,
        },
    }
    assert normalize_payload(payload).media[0].duration_sec == 3


def test_图文没有时长字段_给_None_而不是_0():
    """0 表示「时长 0 秒」，None 表示「这个概念不适用」。两者不能混。"""
    from kb.extract.normalize import normalize_payload

    result = normalize_payload(load("douyin_image"))

    assert result.media[0].duration_sec is None


def test_时长为_0_或缺失都不崩():
    from kb.extract.normalize import normalize_payload

    for value in (0, None):
        payload = {
            "platform": "douyin",
            "type": "video",
            "title": "t",
            "content": "",
            "raw_url": "https://example.invalid/x",
            "media": {
                "url": "https://example.invalid/v.mp4",
                "ext": "mp4",
                "duration": value,
            },
        }
        result = normalize_payload(payload)
        assert result.media[0].duration_sec == (0 if value == 0 else None)


# ── 字段缺失与畸形输入 ─────────────────────────────────────────


def test_图文有空的_backup_urls_视频有三条_都要能取到():
    """实测差异：图文的 backup_urls 存在但为空，视频有 3 条。
    v9.10 曾推断「图文没有该字段」，实测是错的（有字段、值为空）。"""
    from kb.extract.normalize import normalize_payload

    video = normalize_payload(load("douyin_video"))
    image = normalize_payload(load("douyin_image"))

    assert len(video.media[0].backup_urls) == 3
    assert image.media[0].backup_urls == []


def test_标题里的首尾空白被去掉():
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "douyin",
        "type": "video",
        "title": "  前后有空格  ",
        "content": "",
        "raw_url": "https://example.invalid/x",
        "media": None,
    }
    assert normalize_payload(payload).title == "前后有空格"


def test_未知的_type_降级为_link_而不是抛异常():
    """抓取层新增平台时会出现没见过的 type。降级比崩掉好：记录不能丢（§4.10）。"""
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "unknown_platform",
        "type": "weird_kind",
        "title": "t",
        "content": "",
        "raw_url": "https://example.invalid/x",
        "media": None,
    }
    assert normalize_payload(payload).kind == "link"


def test_空标题与空内容不报错():
    from kb.extract.normalize import normalize_payload

    payload = {
        "platform": "douyin",
        "type": "video",
        "title": "",
        "content": "",
        "raw_url": "https://example.invalid/x",
        "media": None,
    }
    result = normalize_payload(payload)
    assert result.title == ""
    assert result.content_text == ""


# ── 类型判定（技术方案 §5.1）────────────────────────────────────


def test_类型判定_有视频媒体就是_video():
    from kb.extract.normalize import decide_kind

    assert (
        decide_kind(post_type="video", media_roles=["video"], word_count=0) == "video"
    )


def test_类型判定_图文多图且文字少是_image_text():
    from kb.extract.normalize import decide_kind

    roles = ["image", "image", "image"]
    assert (
        decide_kind(post_type="image", media_roles=roles, word_count=10) == "image_text"
    )


def test_类型判定_长正文且无视频是_article():
    from kb.extract.normalize import decide_kind

    assert (
        decide_kind(post_type="image", media_roles=["image"], word_count=500)
        == "article"
    )


def test_类型判定_单图是_image():
    from kb.extract.normalize import decide_kind

    assert (
        decide_kind(post_type="image", media_roles=["image"], word_count=5) == "image"
    )


def test_类型判定_什么都没有是_link():
    from kb.extract.normalize import decide_kind

    assert decide_kind(post_type="", media_roles=[], word_count=0) == "link"


# ── domain_of（M3-08 T02）─────────────────────────────────────
#
# 它取的是「规则表的键」，所以判据是**精确**：只去 `www.`，不归约到二级域。
# 这与 `router.py::_matches` 的后缀匹配刻意不同（那里问「该走哪条抓取路线」）。


def test_domain_去掉www前缀():
    from kb.extract.normalize import domain_of

    assert domain_of("https://www.douyin.com/video/123") == "douyin.com"


def test_domain_保留子域因为类型不同():
    """`mp.weixin.qq.com` 必须原样保留。

    公众号文章与微信主站是不同的内容形态。归约到 `qq.com` 的话，用户在
    公众号上的一次类型修正会污染整个 qq.com（含 QQ 空间、腾讯新闻）。
    """
    from kb.extract.normalize import domain_of

    assert domain_of("https://mp.weixin.qq.com/s/xxx") == "mp.weixin.qq.com"
    assert domain_of("https://v.douyin.com/abc") == "v.douyin.com"


def test_domain_大小写归一():
    from kb.extract.normalize import domain_of

    assert domain_of("http://WWW.DouYin.COM/x") == "douyin.com"


def test_domain_去掉端口():
    """端口不表达内容类型，留着会让「同站点换端口」变成两条规则。"""
    from kb.extract.normalize import domain_of

    assert domain_of("http://localhost:8000/x") == "localhost"
    assert domain_of("https://example.com:443/p") == "example.com"


def test_domain_去掉userinfo():
    from kb.extract.normalize import domain_of

    assert domain_of("https://user:pass@Example.com/p") == "example.com"


def test_domain_两种协议都认():
    """同一站点的内容类型不因协议而变。"""
    from kb.extract.normalize import domain_of

    assert domain_of("http://douyin.com/x") == "douyin.com"
    assert domain_of("https://douyin.com/x") == "douyin.com"


def test_domain_非http协议返回None():
    """`file:` / `ftp:` 不是网页内容，没有「域名类型」这回事。"""
    from kb.extract.normalize import domain_of

    assert domain_of("ftp://x.com/a") is None
    assert domain_of("file:///tmp/x") is None
    assert domain_of("javascript:void(0)") is None


def test_domain_非法输入返回None不抛():
    """`domain_of` 的失败必须是 `None` 而不是异常。

    调用链是「建内容 → 取域名 → 查规则」。取不到域名只是「没有规则可用」，
    不该让一条普通的纯文字入库失败。
    """
    from kb.extract.normalize import domain_of

    assert domain_of("") is None
    assert domain_of("   ") is None
    assert domain_of("not-a-url") is None
    assert domain_of("http://[::1") is None  # 坏方括号让 urlsplit 抛 ValueError


def test_domain_www之后为空时返回None():
    """`http://www./x` 这种畸形输入：剥掉 `www.` 之后是空串。"""
    from kb.extract.normalize import domain_of

    assert domain_of("http://www./x") is None


# ── 正文长度上限（M2-02 T03）──────────────────────────────────


def test_超长正文被截到上限():
    """`items.content_text` 是 `text` 列，**没有长度约束**，而抓取层收的是第三方
    字节。一个 20 MB 的表格页能抽出上百万字符，直接落库会让列表页与检索索引
    都被拖慢。上限只能落在抓取层——store 层不该知道「多少字算合理」。
    """
    from kb.extract.normalize import MAX_CONTENT_CHARS, clip_content

    long_text = "正" * (MAX_CONTENT_CHARS + 12345)

    clipped = clip_content(long_text)

    assert len(clipped) <= MAX_CONTENT_CHARS, "上限没生效"
    assert clipped.startswith("正"), "截断把开头也吃了"


def test_未超上限的正文一个字符都不动():
    """截断只在超限时发生。给短正文加省略号会让每一篇都看起来被切过。"""
    from kb.extract.normalize import clip_content

    text = "这是一段正常长度的正文。" * 10

    assert clip_content(text) == text


def test_截断点在换行处而不是切半句话():
    """截断结果会进沉浸阅读视图。切在句子中间，读者看到的是半句。"""
    from kb.extract.normalize import clip_content

    # 每 100 字一个段落，共 6000 段；上限 500 字符时必然落在段落边界上
    text = "\n".join("段" * 100 for _ in range(6000))

    clipped = clip_content(text, limit=500)

    assert clipped.endswith("段"), f"切在了半句话里：{clipped[-20:]!r}"
    assert "\n" not in clipped[-1:]


def test_没有换行可退时硬切且不返回空():
    """回退必须有上限。不设上限时一篇没有换行的长文会一路退到 0。"""
    from kb.extract.normalize import clip_content

    clipped = clip_content("字" * 5000, limit=300)

    assert 0 < len(clipped) <= 300


def test_normalize_payload_落库前就收口正文上限():
    """上限必须落在 `normalize_payload` 里，而不是只在文章路线生效：
    走 ParseHub 的视频/图文 `content` 同样来自第三方，同样可能超长。
    """
    from kb.extract.normalize import MAX_CONTENT_CHARS, normalize_payload

    result = normalize_payload(
        {
            "type": "image",
            "title": "标题",
            "content": "正" * (MAX_CONTENT_CHARS + 100),
            "raw_url": "https://www.douyin.com/x",
            "platform": "抖音",
            "media": [],
        }
    )

    assert len(result.content_text) <= MAX_CONTENT_CHARS


# ── T01 / M2-08：`ExtractResult.html` 承载快照字节 ─────────────
#
# 判据编号与设计 §15.2 的 T01 一致（本文件负责 4 / 5 / 6 三条；1 / 2 / 3 在
# `tests/test_extract_article.py`，第 7 条是两个文件全绿，第 8 条是
# `tests/test_failure_sources.py` 零改动仍全绿）。


def test_parsehub路线不填html_字段():
    """判据 4。`normalize_payload()` 的返回 `html == b""`。

    这是「parsehub 路线零快照」在抓取层的唯一依据：`run_fetch` 的判据是
    **字节非空**，不是 route 名。所以这条断言同时也是「抖音链接不会存快照」
    这条验收（A3）的第一环。

    顺带断言 `media` 的长度仍与既有用例一致：证明本轮没有碰 parsehub 路径。
    """
    from kb.extract.normalize import normalize_payload

    result = normalize_payload(load("douyin_video"))

    assert result.html == b""
    assert isinstance(result.html, bytes)
    assert len(result.media) == 1, "parsehub 的媒体归一被改动了"


def test_图文路线也不填html_字段():
    """判据 4 的另一半：图文（`media` 是 list 那一支）同样不填。"""
    from kb.extract.normalize import normalize_payload

    result = normalize_payload(load("douyin_image"))

    assert result.html == b""
    assert len(result.media) == 1


def test_html是最后一个字段且默认空字节():
    """判据 5。字段顺序的末位是 `html`，默认值是 `b""`。

    **为什么钉顺序**：今天全仓 13 处 `ExtractResult(` 全是关键字构造，把 `html`
    挪到 `media` 之前不会有任何东西报错；但明天有人按位置构造时就会错位——而
    `bytes` 与 `list[MediaItem]` 互换的位置错误在运行时表现为「媒体全丢」或
    「快照存了一坨媒体列表的 repr」，两者都不报错。
    """
    import dataclasses

    from kb.extract.normalize import ExtractResult

    fields = dataclasses.fields(ExtractResult)

    assert [f.name for f in fields][-1] == "html"
    assert fields[-1].default == b""
    assert fields[-1].default_factory is dataclasses.MISSING


def test_六个既有字段一个不少且顺序不变():
    """判据 6 的机器版（替代 `git diff` 的人工读数）。

    `media` 仍在、六个既有字段名一个不少、顺序与加字段之前完全一致。这条与
    判据 5 互补：判据 5 只说末位是 `html`，本条说前面那六个没被动过。
    """
    import dataclasses

    from kb.extract.normalize import ExtractResult

    names = [f.name for f in dataclasses.fields(ExtractResult)]

    assert names[:6] == [
        "kind",
        "title",
        "content_text",
        "raw_url",
        "platform",
        "media",
    ]
    # `media` 的默认值仍是 `list`（`default_factory`），不是 `None`：
    # 改成 `None` 会让所有 `for m in data.media` 的调用点炸掉。
    media_field = next(
        f for f in dataclasses.fields(ExtractResult) if f.name == "media"
    )
    assert media_field.default_factory is list


def test_关键字构造时不必给html():
    """`b""` 默认值存在的全部意义：13 处既有构造点一行都不用改。

    这条用一个只给六个字段的关键字构造证明它成立——若哪一天 `html` 变成必填，
    这里会先红，而不是等 13 个调用点各自在生产上炸。
    """
    from kb.extract.normalize import ExtractResult

    result = ExtractResult(
        kind="link",
        title="标题",
        content_text="正文",
        raw_url="https://x.invalid/a",
        platform="示例",
    )

    assert result.html == b""
