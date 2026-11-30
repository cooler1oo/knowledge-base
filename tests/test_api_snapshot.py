"""T04 / M2-08：`GET /api/items/{id}/snapshot` 与文件名安全。

判据编号与设计 §15.2 的 T04 一致（1–9；第 10 条是本文件全绿）。

## 这一层验的不是 SQL

`snapshot_for_item` 的 SQL 形状在 `tests/test_media_snapshot.py`（纯单测）与
`tests/test_store_attachments_pg.py`（真库）里验。本文件验的是**HTTP 契约**：
四种状态码、五个响应头、以及「注入串一个字符都进不了头」。

## 为什么用假连接 + 迷你 app

生产 `create_app` 牵扯数据库、bcrypt、登录页与告警线程，会把「响应头对不对」
埋在一堆无关依赖里。与 `tests/test_api_media.py` 同一手法：只挂这一条路由，
鉴权那条性质用源码守卫单独验（`/api/items/{id}/snapshot` 不在 `PUBLIC_PATHS`）。
"""

from __future__ import annotations

import gzip
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from kb.api import snapshot as snapshot_api

#: 一份合法的 `storage_key`：2 位十六进制目录 + 32 位十六进制名 + `.gz`。
KEY = "ab/" + "c" * 32 + ".gz"
#: 存进磁盘的 HTML（原始字节，含中文以证明「不解码」这一路）。
HTML = (
    "<html><head><meta charset=utf-8><title>标题</title></head>"
    "<body><p>正文段落，重复很多次。</p></body></html>"
).encode()
#: 库里记的标题。注意它是**用户可控**的（来自第三方页面），也是注入面的入口。
TITLE = "一篇公众号文章"


class _Conn:
    """假连接：只回答 `snapshot_for_item` 那一条查询。"""

    def __init__(self, row: list[object] | None) -> None:
        self._row = row
        self.seen: list[tuple[str, dict[str, object]]] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        self.seen.append((" ".join(sql.split()), params))
        # `row=[]` / `row=None` 都表示「查不到」（软删、没有快照行都是这个形状）。
        return [self._row] if self._row else []


class _Pool:
    def __init__(self, conn: object) -> None:
        self._conn = conn

    def connection(self) -> object:
        @contextmanager
        def _cm() -> Iterator[object]:
            yield self._conn

        return _cm()


def _row(*, key: str = KEY, title: str = TITLE) -> list[object]:
    return [key, "application/octet-stream", 123, title]


def _client(media_root: Path, *, row: list[object] | None = None) -> TestClient:
    conn = _Conn(row if row is not None else _row())
    handler = snapshot_api.download(_Pool(conn), media_root)  # type: ignore[arg-type]
    app = Starlette(routes=[Route("/api/items/{item_id:int}/snapshot", handler)])
    client = TestClient(app)
    client.conn = conn  # type: ignore[attr-defined]
    return client


@pytest.fixture
def media_root(tmp_path: Path) -> Path:
    """在 `tmp_path` 里放一份真实的 gzip 快照。"""
    path = tmp_path / KEY
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress(HTML, compresslevel=6, mtime=0))
    return tmp_path


# ── 判据 1：200 与「逐字等于 text/html」的 content-type ─────────


def test_有快照时返回200与解压后的字节(media_root: Path):
    """判据 1。状态 200，body 等于**解压后**的字节（不是磁盘上的 gzip 字节）。"""
    response = _client(media_root).get("/api/items/7/snapshot")

    assert response.status_code == 200
    assert response.content == HTML
    assert response.content != (media_root / KEY).read_bytes()


def test_content_type逐字等于text_html且不含charset(media_root: Path):
    """判据 1 的关键一半。**逐字等于 `text/html`，不许出现 `charset`。**

    为什么这条不能写成 `"text/html" in content_type`：Starlette 对
    `Response(media_type="text/html")` 会自动补 `; charset=utf-8`，而那份 charset
    会**压过页面自己的 `<meta charset>`**——GBK 页面打开就是一屏乱码（比 404 更
    让人困惑）。`in` 会让那种实现照样绿。

    反面自证放在下面一条：把 `media_type=None` 改成 `media_type="text/html"`
    必然让本条红。
    """
    response = _client(media_root).get("/api/items/7/snapshot")

    assert response.headers["content-type"] == "text/html"
    assert "charset" not in response.headers["content-type"].lower()


# ── 判据 2：五个响应头 ────────────────────────────────────────


def test_五个响应头逐个到位(media_root: Path):
    """判据 2。四个头的值各有断言，`content-length` 等于解压后字节数。"""
    response = _client(media_root).get("/api/items/7/snapshot")

    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert 'filename="snapshot-7.html"' in disposition
    assert "filename*=UTF-8''" in disposition

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-length"] == str(len(HTML))


def test_没有多出来的头(media_root: Path):
    """判据 2 的反面：除了上面那五个 + 必备的 `content-type`，不该多出别的头。

    多出来的头通常意味着「有人把库里/页面里的东西反射进了响应」——那正是
    `Cache-Control` 之外最容易被忽略的注入面。
    """
    response = _client(media_root).get("/api/items/7/snapshot")

    assert set(response.headers) == {
        "content-type",
        "content-disposition",
        "x-content-type-options",
        "content-security-policy",
        "cache-control",
        "content-length",
    }


# ── 判据 3：404 的三种形态完全同形 ────────────────────────────


def test_没有快照行返回404带nosniff(media_root: Path):
    """没有 `role='snapshot'` 行（`snapshot_for_item` 返回 `None`）。"""
    response = _client(media_root, row=[]).get("/api/items/7/snapshot")

    assert response.status_code == 404
    assert response.content == b""
    assert response.headers["x-content-type-options"] == "nosniff"


def test_条目已软删时也是404(media_root: Path):
    """软删条目：SQL 的 `deleted_at is null` 让 `snapshot_for_item` 返回 `None`，
    端点拿到的就是「没有快照行」。两种情形在端点上**同形**——这正是设计意图：
    拒绝原因不泄露。"""
    response = _client(media_root, row=[]).get("/api/items/7/snapshot")

    assert response.status_code == 404
    assert response.content == b""


def test_文件不在磁盘上也是404(tmp_path: Path):
    """有行、key 合法，但文件没了（孤儿记录：磁盘被清、备份恢复不完整）。"""
    response = _client(tmp_path).get("/api/items/7/snapshot")

    assert response.status_code == 404
    assert response.content == b""
    assert response.headers["x-content-type-options"] == "nosniff"


def test_key不合法时也是404(media_root: Path):
    """`storage_key` 过不了 `KEY_RE` → 404（挡「有人手改了库」）。

    三种形态（无行 / 软删 / 文件不在 / key 不合法）全部同形：同样 404、同样空
    响应体、同样带 `nosniff`。差异化的响应会把这个端点变成存在性探针。
    """
    response = _client(media_root, row=_row(key="../etc/passwd")).get(
        "/api/items/7/snapshot"
    )

    assert response.status_code == 404
    assert response.content == b""


# ── 判据 4：非整数 id ────────────────────────────────────────


def test_路由正则让非整数id根本到不了handler(media_root: Path):
    """判据 4（前半）。`{item_id:int}` 的正则是 `[0-9]+`，`/api/items/abc/snapshot`
    在路由层就 404，不会进 handler——所以「它返回 400」不是我们要的行为。"""
    client = _client(media_root)
    response = client.get("/api/items/abc/snapshot")

    assert response.status_code == 404
    # 关键：handler 一次都没跑（假连接没收到任何查询）。这比断言响应体更本质——
    # Starlette 的默认 404 带一句 `Not Found`，而我们的 404 是空响应体，
    # 两者形状不同恰好证明「这条请求没进我们的 handler」。
    conn = client.conn  # type: ignore[attr-defined]
    assert conn.seen == []


def test_handler内部对非整数id回400(media_root: Path):
    """判据 4（后半）。handler 单独挂载（或将来别处复用它）时要自己判。

    形状与 `items_api.detail` 的 400 一致：`{"error": "id 必须是整数"}`。
    """
    handler = snapshot_api.download(_Pool(_Conn(_row())), media_root)  # type: ignore[arg-type]
    # 故意挂一条**不吃 int 约束**的路由，模拟 path_params 里塞了非数字。
    app = Starlette(routes=[Route("/api/items/{item_id}/snapshot", handler)])
    response = TestClient(app).get("/api/items/abc/snapshot")

    assert response.status_code == 400
    assert response.json() == {"error": "id 必须是整数"}


# ── 判据 5：解压失败 → 500 且不泄露路径 ─────────────────────


def test_文件不是gzip时回500且不暴露路径(tmp_path: Path):
    """判据 5。磁盘上那份文件写成非 gzip 字节 → 500 + 一句人话。

    它**不是** 404：那条行明明在、文件也在，坏的是文件内容，属于服务端故障。
    而响应体里不许出现文件路径——`/root/media/ab/….gz` 是基础设施细节。
    """
    path = tmp_path / KEY
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is definitely not gzip")

    response = _client(tmp_path).get("/api/items/7/snapshot")

    assert response.status_code == 500
    assert response.json() == {"error": "快照文件损坏，读不出来"}
    assert response.headers["x-content-type-options"] == "nosniff"
    assert str(tmp_path) not in response.text
    assert KEY not in response.text
    assert ".gz" not in response.text


def test_截断的gzip也是500(tmp_path: Path):
    """半份 gzip（写到一半被 kill）：`EOFError` 那一支，同样收成 500。"""
    path = tmp_path / KEY
    path.parent.mkdir(parents=True)
    full = gzip.compress(HTML, compresslevel=6, mtime=0)
    path.write_bytes(full[: len(full) // 2])

    response = _client(tmp_path).get("/api/items/7/snapshot")

    assert response.status_code == 500
    assert response.json() == {"error": "快照文件损坏，读不出来"}


# ── 判据 6 / 7 / 8：文件名两段式与注入面 ─────────────────────


#: 注入串表。每一条都是「如果实现把标题直接拼进头」会出事的形状。
_INJECTIONS: tuple[str, ...] = (
    'a"; filename=evil.html\r\nX-Injected: 1',
    "..\\..\\..\\etc\\passwd",
    "%2e%2e%2f%0d%0aSet-Cookie: a=b",
    "中文标题",
    "标题; filename=x.html",
    "",
    "标" * 120,
    '"<>:|?*/\\',
    "标题\u2028换行",
    "a\tb\nc",
)


def _extended_part(disposition: str) -> str:
    """取出 `filename*=UTF-8''` 之后的部分（判据 6 只对这一段的字符集下断言）。"""
    marker = "filename*=UTF-8''"
    return disposition.split(marker, 1)[1]


@pytest.mark.parametrize("title", _INJECTIONS)
def test_注入串一个字符都进不了头(title: str):
    """判据 6。十条恶意/奇怪标题逐个过 `content_disposition()`。

    四条断言：

    1. 返回值里没有 `\\r` / `\\n`（那是响应头注入的经典形态）；
    2. `filename="` 之后的引号就是常量名的收尾引号（标题没进那个槽）；
    3. `filename*=` 部分只含 `A-Za-z0-9%_.~-`（`quote` 的输出字符集）；
    4. 常量名逐字存在，与标题无关。
    """
    disposition = snapshot_api.content_disposition(title, 12)

    assert "\r" not in disposition
    assert "\n" not in disposition
    assert disposition.startswith('attachment; filename="snapshot-12.html"; ')
    # 槽 1 的收尾引号位置是固定的：常量名之后紧跟 `"; filename*=`。
    assert "snapshot-12.html\"; filename*=UTF-8''" in disposition
    extended = _extended_part(disposition)
    assert re.fullmatch(r"[A-Za-z0-9%_.~-]*", extended), extended


def test_ascii兜底名完全常量(media_root: Path):
    """判据 7。`filename="snapshot-12.html"` 逐字存在，与标题无关。

    两段式的性质：可控的字符一个都没进 `filename=` 那个槽——它只有数字 id。
    所以「注入不可能发生」不是因为黑名单全，是因为攻击者的字符没有被写进去的
    位置。
    """
    for title in ("任意标题", "", '"/', "标" * 120):
        disposition = snapshot_api.content_disposition(title, 12)
        assert 'filename="snapshot-12.html"' in disposition


def test_中文标题以quote形式出现():
    """正常路径：中文标题经 `quote` 之后进 `filename*=`，浏览器据此给出中文名。"""
    disposition = snapshot_api.content_disposition("聊聊定价心理学", 12)

    assert (
        "filename*=UTF-8''%E8%81%8A%E8%81%8A%E5%AE%9A%E4%BB%B7%E5%BF%83%E7%90%86%E5%AD%A6.html"
        in disposition
    )
    assert "聊聊定价心理学" not in disposition, "原文不该出现在头里"


def test_百分号不逃逸二次解码():
    """判据 8。标题 `%0d%0a` → 头里出现 `%250d%250a`（`%` 自己被编码）。

    如果实现用的是 `quote(title, safe="%")` 或先 `unquote` 再 `quote`，
    这串会被客户端二次解码成 CRLF——那是响应头注入。
    """
    disposition = snapshot_api.content_disposition("%0d%0a", 12)

    assert "%250d%250a" in disposition
    assert "%0d%0a" not in _extended_part(disposition).replace("%250d%250a", "")


def test_超长标题被截到80字符():
    """`_safe_stem` 的第 4 步：截 80 字符（按码位，不是字节）。

    理由：HTTP 头一行不宜超过 1 KB 量级，80 个中文字符经 `quote` 后约 720 字节；
    同时它比 `items.title` 的 120 字符上限更短，所以不会出现「界面是省略号、
    下载名是全文」的割裂。
    """
    stem = snapshot_api._safe_stem("标" * 120)  # noqa: SLF001

    assert len(stem) == 80


def test_清洗掉文件名危险字符与首尾点和空格():
    """`_safe_stem` 的 1–3 步：危险字符换下划线、空白压成单空格、去掉首尾点与空格。

    这条**不是**防注入（防注入靠 `quote`），它管的是「用户拿到的文件名能双击
    打开」：`?` `*` 留在 Windows 文件名里会让文件打不开，而那种失败用户无法自救。
    """
    assert snapshot_api._safe_stem('a<b>c:d"e/f\\g|h?i*j') == "a_b_c_d_e_f_g_h_i_j"  # noqa: SLF001
    assert snapshot_api._safe_stem("  标题   带空格  ") == "标题 带空格"  # noqa: SLF001
    assert snapshot_api._safe_stem("...标题...") == "标题"  # noqa: SLF001
    # 第 1 步先把 Cc 换成下划线，第 2 步再压空白 —— 顺序按设计，所以控制字符
    # 留下的是下划线而不是「被空白压缩吃掉」。
    assert snapshot_api._safe_stem("\r\n标题\t") == "__标题_"  # noqa: SLF001
    assert snapshot_api._safe_stem("") == ""  # noqa: SLF001


def test_标题清洗后为空时用常量名做filename_star():
    """`_safe_stem` 第 5 步：结果为空 → 用常量名作为 `filename*` 的值。

    纯符号标题（`"<>:|?*/\\`）会全被换成下划线，但六个下划线不是空串；真正的
    空串来自空标题。两种情形都必须给一个能用的名字。
    """
    disposition = snapshot_api.content_disposition("", 12)

    assert disposition == (
        "attachment; filename=\"snapshot-12.html\"; filename*=UTF-8''snapshot-12.html"
    )


def test_端到端头逐字等于拼出来的那串(media_root: Path):
    """判据 6 的端到端版：真实发一次请求，`content-disposition` 逐字比对。

    标题里塞了引号与分号，若实现把它们拼进了 `filename=`，这里当场红。
    """
    title = 'a"; filename=evil.html'
    response = _client(media_root, row=_row(title=title)).get("/api/items/7/snapshot")

    expected = snapshot_api.content_disposition(title, 7)
    assert response.headers["content-disposition"] == expected
    assert response.headers["content-disposition"] == (
        'attachment; filename="snapshot-7.html"; '
        "filename*=UTF-8''a_%3B%20filename%3Devil.html.html"
    )


# ── 判据 9：源码守卫 ────────────────────────────────────────


def test_源码里没有把标题直接拼进filename():
    """判据 9。`kb/api/snapshot.py` 里不许出现 `filename="{title…}"` 这种写法。

    正则扫 `filename="` 后面紧跟 `{` 的模式（f-string 插值）。标题只能经
    `quote()` 出现在 `filename*=` 里。
    """
    source = Path(snapshot_api.__file__).read_text(encoding="utf-8")

    assert re.search(r'filename="\s*\{', source) is None, (
        '有把变量直接拼进 filename="…" 的写法，响应头注入面打开了'
    )
    assert re.search(r"quote\(extended, safe=(\"\"|'')\)", source), (
        "quote 的 safe 被放宽了（`%` 或 `/` 被放过就等于允许二次解码逃逸）"
    )


# ── 收口 ③：解压是「边解边限量」，不是「解完再判」 ─────────────
#
# 这一组守的是**内存**，不是状态码。背景：deflate 的最大压缩比约 1032:1，而这条
# 路径是 HTTP 请求路径，所以「2 MiB 的 gzip 解成 2 GiB」不是理论问题——平板可用
# 内存 2.7 GB，一次请求就够。
#
# 本机实测（CPython 3.13.12，32 MiB 的零字节载荷，压完 32 635 字节）：
#
# | 实现 | 峰值分配 |
# |---|---|
# | `gzip.decompress(data)` 之后判上限（改动前） | **77.4 MiB** |
# | `GzipFile(...).read(MAX + 1)`（改动后，裸调） | **16.1 MiB** |
# | 上面那个走一遍 TestClient | **17.0 MiB** |
#
# 所以阈值取 20 MiB：比实测高 3 MiB（容忍 CPython 小版本漂移与 TestClient 开销），
# 但比 `gzip.decompress` 的 77.4 MiB 低近 4 倍——「改回一把解完」必红。

#: 峰值分配的硬上限。**不是** `MAX_HTML_BYTES * 2 = 16 MiB`：那条达不到，因为
#: `read(MAX + 1)` 本身要分配 8 MiB 的结果缓冲，`GzipFile` 内部的
#: `BufferedReader` 还会再攒一份（实测裸调已是 16.1 MiB）。要压到 16 以下只能
#: 放弃「返回一份 8 MiB 的 `bytes`」这件事本身——而那正是端点的输出。
_PEAK_LIMIT = 20 * 1024 * 1024


def _put_payload(media_root: Path, payload: bytes) -> None:
    """把任意解压内容写进 `media_root` 的那个 key（重新压缩，不碰磁盘布局）。"""
    path = media_root / KEY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(payload, compresslevel=6, mtime=0))


def test_解压炸弹只解到上限为止(tmp_path: Path):
    """32 MiB 的零字节压成三十几 KB，端点必须**不把 32 MiB 分配出来**。

    三条断言各自守一件事：

    1. 状态码仍是 500（与「解完再判」版本逐字一致——收口不改对外行为）；
    2. 磁盘上那份文件远小于 2 MiB 闸门（证明这是「合法大小的 gzip」造成的放大，
       不是「超大文件」）；
    3. 峰值分配 < 20 MiB（证明是边解边停，而不是解完再判）。
    """
    import tracemalloc

    from kb.extract import article

    payload = b"\x00" * (article.MAX_HTML_BYTES * 4)  # 32 MiB
    _put_payload(tmp_path, payload)
    on_disk = (tmp_path / KEY).stat().st_size
    assert on_disk < 64 * 1024, f"载荷没压小（{on_disk} 字节），这条用例的前提不成立"

    client = _client(tmp_path)
    tracemalloc.start()
    try:
        response = client.get("/api/items/7/snapshot")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert response.status_code == 500
    assert response.json() == {"error": "快照文件损坏，读不出来"}
    assert peak < _PEAK_LIMIT, (
        f"峰值分配 {peak / 1048576:.1f} MiB 超过 {_PEAK_LIMIT / 1048576:.0f} MiB："
        "解压又变成「一把解完再判上限」了（实测那种写法要 77.4 MiB）"
    )


def test_解压上限恰好是MAX而不是MAX加1(tmp_path: Path):
    """边界方向：**正好 8 MiB 仍然 200**，多 1 字节才 500。

    这条钉的是 `read(_MAX_HTML_BYTES + 1)` 里的那个 `+1`：只读 `MAX` 个字节时
    分不清「文件正好这么多」与「还有更多」，于是「正好 8 MiB 的正文」会被误判成
    超限——而 8 MiB 正是抓取层的上限，边界上那一类页面（超长技术文档）会全部
    打不开。
    """
    from kb.extract import article

    _put_payload(tmp_path, b"a" * article.MAX_HTML_BYTES)
    assert _client(tmp_path).get("/api/items/7/snapshot").status_code == 200

    _put_payload(tmp_path, b"a" * (article.MAX_HTML_BYTES + 1))
    assert _client(tmp_path).get("/api/items/7/snapshot").status_code == 500


def test_上限常量是MAX加1(tmp_path: Path):
    """`_DECOMPRESS_LIMIT == MAX + 1` 写成一条常量断言：把 `+1` 挪掉时这条先红，
    而不是等边界用例在别的机器上偶发失败。"""
    from kb.extract import article

    assert snapshot_api._MAX_HTML_BYTES == article.MAX_HTML_BYTES  # noqa: SLF001
    assert snapshot_api._DECOMPRESS_LIMIT == article.MAX_HTML_BYTES + 1  # noqa: SLF001
