"""`POST /api/items/upload`：201 / 200 duplicate / 400 / 413 / 415 / 507 / 401。

## 这一组守什么

十二步里**最容易写错的四处**，每处一条判据：

1. **413 不能只信 `Content-Length`**（判据 3、4）。服务端可以声明 100 字节
   然后吐 20 MiB（`kb/ai/transport.py` 的 `max_response_bytes` 是同一个教训）。
   所以有一条用例专门「声明 100、实际 20 MiB」，它必须仍然 413。
2. **幂等命中不许写盘**（判据 2）。`store_bytes` 的最后一步就是写盘，而查重
   必须在它之前——命中就一个字节都不该落盘。判据用文件系统断言，不用计数器：
   「有没有文件」是用户能看见的事实。
3. **415 与 400 不能混**（判据 5、6）。415 是「换一张图」，400 是「这张图坏了，
   重存一次」。混成一个会让用户对着一张本来就没法存的格式反复重试。
4. **磁盘闸门在解码之前**（判据 7）。解码要占几十 MB 内存，而磁盘满时本来就
   要拒——8 GB 平板刚因为并发解码崩过一次（`kb/vision/grab.py`）。

## 为什么用真的 `PillowEncoder`

判据 6（截断的 PNG → 400）**只有真解码器能验**：文件头完好、中段坏了，
`Image.open` 会成功而 `load()` 会失败。假编码器验不了这条。
只有在「想断言 handler 传了哪一组常量」时才用假编码器（判据 1 的附带断言）。

## 依赖判据（判据 11）

本文件末尾有一条 `"multipart" not in sys.modules` 的断言。它把「没有偷偷用
`request.form()`」从「上线后平板才发现」变成「本机红灯」，因为
`python-multipart` 在本机 `.venv` 与平板都没装、`pyproject.toml` 也没声明。
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from kb.api import upload as upload_api
from kb.media import config, layout, persist
from kb.media.encode import PillowEncoder

UPLOAD_PATH = "/api/items/upload"


# ── 素材 ────────────────────────────────────────────────────


def _png(width: int = 40, height: int = 30) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── 假 pool / 假连接 ────────────────────────────────────────


class _FakeConn:
    """按 SQL 形状分派的假连接。四条语句，各自有可脚本化的返回。

    **为什么按 SQL 形状分派而不是按调用顺序**：顺序断言会让用例变成
    「handler 先查了什么」的测试，而真正要验的是「拿到了什么、写进去了什么」。
    分派之后，某天 handler 调换两条无关语句的顺序，用例不会误报。
    """

    def __init__(
        self,
        *,
        existing_item: int | None = None,
        existing_primary: int | None = None,
        next_ids: tuple[int, int] = (41, 88),
        insert_error: Exception | None = None,
    ) -> None:
        self.existing_item = existing_item
        self.existing_primary = existing_primary
        self.next_ids = next_ids
        self.insert_error = insert_error
        self.seen: list[str] = []
        self.inserted: dict[str, object] = {}

    def run(self, sql: str, **params: object) -> list[list[object]]:
        flat = " ".join(sql.split()).lower()
        self.seen.append(flat)

        if "nextval" in flat:
            return [[self.next_ids[0], self.next_ids[1]]]
        if "from attachments a" in flat:  # find_image_by_sha256
            return [] if self.existing_item is None else [[self.existing_item]]
        if flat.startswith("select id from attachments"):
            if self.existing_primary is None:
                return []
            return [[self.existing_primary]]
        if "with new_item as" in flat:
            if self.insert_error is not None:
                raise self.insert_error
            self.inserted = dict(params)
            return [[params["item_id"], params["att_id"]]]
        raise AssertionError(f"假连接没有这条 SQL 的分派：{flat}")

    def sql_kinds(self) -> set[str]:
        """这次请求碰过哪几类语句。用来断言「幂等命中时没有预留 id」。"""
        kinds = set()
        for sql in self.seen:
            if "nextval" in sql:
                kinds.add("reserve")
            elif "from attachments a" in sql:
                kinds.add("find")
            elif sql.startswith("select id from attachments"):
                kinds.add("primary")
            elif "with new_item as" in sql:
                kinds.add("insert")
        return kinds


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def connection(self) -> object:
        @contextmanager
        def _cm() -> Iterator[object]:
            yield self._conn

        return _cm()


class _Auth(BaseHTTPMiddleware):
    """模拟 `app.py` 的 `SessionMiddleware`：不在白名单且未登录就 401。

    用迷你中间件而不是真实 `create_app`：后者牵扯数据库、bcrypt 与登录页，
    会把「状态码对不对」埋在一堆无关依赖里。判据 8（真 `create_app` 的 401）
    单独一条用例，两件事分开验。
    """

    def __init__(self, app: object, *, logged_in: bool = True) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._logged_in = logged_in

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if self._logged_in:
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "未登录"}, status_code=401)
        return Response(status_code=303)


class _ConstantEncoder:
    """假编码器：返回固定结果并记录调用参数。

    只在「断言 handler 传了哪一组常量」时用——真解码器验不了「传的是 88 还是 82」。
    """

    def __init__(self) -> None:
        self.rewrite_calls: list[tuple[int, int, int]] = []

    def normalize(  # pragma: no cover - 上传路径不调它
        self, data: bytes, *, long_side: int, max_bytes: int
    ) -> tuple[bytes, int | None, int | None]:
        raise AssertionError("上传路径不该调 normalize")

    def rewrite(
        self, data: bytes, *, long_side: int, max_bytes: int, max_pixels: int
    ) -> tuple[bytes, str, int, int]:
        self.rewrite_calls.append((long_side, max_bytes, max_pixels))
        return data, "image/png", 40, 30


def _client(
    media_root: Path,
    *,
    conn: _FakeConn | None = None,
    encoder: object | None = None,
    logged_in: bool = True,
) -> TestClient:
    fake = conn or _FakeConn()
    handler = upload_api.upload(
        _FakePool(fake),  # type: ignore[arg-type]
        media_root,
        encoder or PillowEncoder(),  # type: ignore[arg-type]
    )
    app = Starlette(
        routes=[Route(UPLOAD_PATH, handler, methods=["POST"])],
        middleware=[Middleware(_Auth, logged_in=logged_in)],
    )
    client = TestClient(app)
    client.conn = fake  # type: ignore[attr-defined]
    return client


# ── 判据 1：201 ────────────────────────────────────────────


def test_上传合法PNG返回201(tmp_path: Path) -> None:
    body = _png()

    response = _client(tmp_path).post(
        UPLOAD_PATH,
        content=body,
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["id"] == 41
    assert payload["kind"] == "image"
    assert payload["primaryMedia"] == 88
    assert payload["duplicate"] is False
    assert layout.is_valid_key(payload["mediaKey"])


def test_落盘且落库的字段互相自洽(tmp_path: Path) -> None:
    """`mediaKey` / `size_bytes` / `sha256` / `width` 必须描述**同一份字节**。

    三者取自不同源头（layout 派生 / len(payload) / sha256(payload) / 编码器），
    任何一处错位都会表现为「图能打开但库里信息不对」，而不报错。
    """
    body = _png(60, 20)
    client = _client(tmp_path)

    payload = client.post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    ).json()

    on_disk = (tmp_path / payload["mediaKey"]).read_bytes()
    inserted = client.conn.inserted  # type: ignore[attr-defined]
    assert inserted["size"] == len(on_disk)
    assert inserted["sha"] == _sha(on_disk)
    assert inserted["w"] == 60
    assert inserted["h"] == 20
    assert inserted["mime"] == "image/png"
    assert inserted["role"] == "image"
    assert inserted["kind"] == "image"
    assert inserted["step"] == "index"


def test_上传路径传给编码器的是上传那一组常量(tmp_path: Path) -> None:
    """串了常量的表现是「截图被压到 200 KiB」（字迹糊）或「不受像素闸门保护」。"""
    encoder = _ConstantEncoder()
    client = _client(tmp_path, encoder=encoder)

    client.post(UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"})

    assert encoder.rewrite_calls == [
        (config.UPLOAD_LONG_SIDE, config.UPLOAD_TARGET_BYTES, config.UPLOAD_MAX_PIXELS)
    ]


def test_响应里不含items里没有的字段猜测(tmp_path: Path) -> None:
    """只返回前端真正用得上的四个键 + duplicate。

    多返「猜测值」（比如没有查库就填的 `title`）会让前端与后端各有一份真值，
    而两份真值漂移时没有人报错。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert set(response.json()) == {
        "id",
        "kind",
        "primaryMedia",
        "mediaKey",
        "duplicate",
    }


# ── 判据 2：幂等命中 ───────────────────────────────────────


def test_同一张图第二次上传返回200且不写盘(tmp_path: Path) -> None:
    """**判据 2 的核心。**

    第二次上传命中已有条目：200 + `duplicate=true` + **一个字节都不落盘**、
    **不预留 id**（预留会烧编号，还会让 `items.id` 出现空洞）。
    """
    conn = _FakeConn(existing_item=37, existing_primary=62)
    client = _client(tmp_path, conn=conn)

    response = client.post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["id"] == 37
    assert payload["duplicate"] is True
    assert payload["primaryMedia"] == 62
    assert list(tmp_path.rglob("*.png")) == [], "幂等命中却写了盘"
    assert conn.sql_kinds() == {"find", "primary"}, (
        f"幂等命中时还碰了别的语句：{conn.sql_kinds()}"
    )


def test_幂等命中不做mediaKey查询(tmp_path: Path) -> None:
    """重复响应里刻意不带 `mediaKey`。

    要它就得再加一条「按 id 查 key」的语句，而前端拿到 duplicate 后本来就
    只是 `location.reload()`——多一次往返换一个没人读的字段不划算。
    """
    conn = _FakeConn(existing_item=37, existing_primary=62)

    payload = (
        _client(tmp_path, conn=conn)
        .post(UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"})
        .json()
    )

    assert "mediaKey" not in payload


# ── 判据 3：413（Content-Length 预判）───────────────────────


def test_十七MiB直接413且带具体数字(tmp_path: Path) -> None:
    """文案带具体数字：只说「文件太大」用户不知道该压到多小。"""
    body = _png() + b"\x00" * (config.UPLOAD_MAX_BYTES + 1024 * 1024)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 413, response.text
    message = response.json()["error"]
    assert "上限 16 MB" in message
    assert "17.0 MB" in message, f"文案里没有具体数字：{message}"


def test_413时一个字节都没落盘(tmp_path: Path) -> None:
    body = _png() + b"\x00" * (config.UPLOAD_MAX_BYTES + 1)

    _client(tmp_path).post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    )

    assert list(tmp_path.iterdir()) == []


# ── 判据 4：不依赖声明的 Content-Length ────────────────────


def _direct_request(
    chunks: list[bytes],
    *,
    headers: dict[str, str],
    query: str = "",
) -> tuple[Request, list[bytes]]:
    """造一个「声明 X 字节、实际吐 Y 字节」的请求。

    `TestClient`（httpx）会按 content 自动算 `Content-Length`，所以「声明 100、
    实际 20 MiB」这种**必须撒谎**的形态只能手工构造 ASGI scope 才验得到。
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": UPLOAD_PATH,
        "raw_path": UPLOAD_PATH.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
    }
    produced: list[bytes] = []

    async def receive() -> dict[str, object]:
        if chunks:
            chunk = chunks.pop(0)
            produced.append(chunk)
            return {"type": "http.request", "body": chunk, "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive), produced


def test_声明100字节但实际吐20MiB仍然413(tmp_path: Path) -> None:
    """**`Content-Length` 可以撒谎。**

    服务端可以声明 100 字节然后吐 20 MiB（`kb/ai/transport.py` 的
    `max_response_bytes` 是同一个教训）。所以「边读边累计」是唯一可信的判据，
    而这条用例证明它真的在跑。

    ## 第一块为什么必须以 PNG 魔数开头（M1-04 起）

    族由**内容**判（`filetype.head_family`）。全是 0 的字节判不出族 → 415，
    于是「20 MiB 到底读了多少」这件事根本走不到。要让这条用例仍然验
    「边读边累计」，内容必须真的是图片——第一块带上 PNG 魔数，后面十九块
    是填充。这样 413 的判据（累计超 16 MiB）才被执行到。
    """
    first = _png() + b"\x00" * (1024 * 1024 - len(_png()))
    rest = b"\x00" * (1024 * 1024)
    request, produced = _direct_request(
        [first] + [rest] * 19,
        headers={"content-type": "image/png", "content-length": "100"},
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    response = asyncio.run(handler(request))

    assert response.status_code == 413
    assert "上限 16 MB" in response.body.decode()
    # 到上限就停，不该把 20 MiB 全读完
    assert len(produced) <= config.UPLOAD_MAX_BYTES // len(rest) + 2


def test_读完就停不会把整个请求体收进内存(tmp_path: Path) -> None:
    """`request.stream()` 逐块读，超限立即停读。

    换成 `await request.body()` 的话，拒绝一个 1 GB 的请求这一步自己先吃掉
    1 GB——8 GB 平板上这不是理论问题。

    第一块带 PNG 魔数（理由同上一条）：判不出族的内容会在第 2 块之前就 415，
    那条路径验不到「边读边累计到上限才停」。
    """
    first = _png() + b"\x00" * (256 * 1024 - len(_png()))
    chunk = b"\x00" * (256 * 1024)
    request, produced = _direct_request(
        [first] + [chunk] * 99, headers={"content-type": "image/png"}
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    response = asyncio.run(handler(request))

    assert response.status_code == 413
    assert len(produced) < 100, "把整个请求体读完了才判超限"


# ── 判据 5：415 ────────────────────────────────────────────


def test_HTML字节即使声明image也是415(tmp_path: Path) -> None:
    """魔数不是图、也不是文件 → 415，且**只读了 64 KiB 就停**。

    若放它进解码，Pillow 会抛「不是图片」，被映射成 400「这张图打不开」——
    而真实原因是「这根本不是图」。措辞与原因不符会让用户去重存一个 HTML。

    ## 文案为什么是「两族都列」的那一句（M1-04 起）

    判不出族时我们**不知道**用户想传图片还是文件，所以文案把两族的格式都列出来。
    只列文件族（「只收 PDF、Word…」）的后果是：一个上传 BMP 的用户会以为这个库
    根本不支持图片。这一句是设计 §8.2「判不出族 → 415」的唯一友好写法。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH,
        content=b"<!DOCTYPE html><html><body>403</body></html>",
        headers={"Content-Type": "text/html"},
    )

    assert response.status_code == 415, response.text
    message = response.json()["error"]
    assert "只收图片" in message, f"415 文案没有列出收什么：{message}"
    assert "PDF" in message
    # 不回显客户端声明的 mime：它对用户没有意义，还会让「服务端在读我的头」变得可疑
    assert "text/html" not in message


def test_声明image但字节不是图时是415(tmp_path: Path) -> None:
    """客户端撒一个假的 `Content-Type: image/png`，字节却是 HTML → **415**。

    ## 这条在 M1-04 改过一次口径，理由要留下

    M1-03 的行为是 400：声明头 `image/*` 是「可采信」的，所以第 ① 层不早退，
    字节进了解码器，Pillow 说「这不是图」→ `BrokenImageError` → 400。

    M1-04 起**族的判定只由字节给出**（设计 §2.1 / §12）：声明头不再决定
    走哪个分支，而这段字节既不像图片也不像文件 → 「判不出族」→ 415
    （设计 §8.1 第 3 步、§8.2 第一行）。声明头唯一还起作用的地方是
    `Content-Length` 预判时选 413 的那一句文案。

    ## 真正需要 400 的那一类没有被这条改动影响

    「文件头完好、中段坏了」的截断图片仍然走图片族（魔数认得出来），
    仍然由解码器给出 400 —— 见 `test_截断的PNG是400而不是415`。
    这两条合起来说明 415/400 的分界（换文件 vs 重传）仍然成立。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH,
        content=b"<html><body>not an image</body></html>",
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 415, response.text


def test_BMP等未登记格式是415(tmp_path: Path) -> None:
    """BMP 能解码，但不在五种登记格式里 → 415。

    存进去的后果更糟：`layout` 没有 bmp 的扩展名，`/api/media` 会 404，
    变成「存进去了但读不出来」。
    """
    buf = BytesIO()
    Image.new("RGB", (20, 10), (1, 2, 3)).save(buf, "BMP")

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=buf.getvalue(), headers={"Content-Type": "image/bmp"}
    )

    assert response.status_code == 415, response.text


# ── 判据 6：400 ────────────────────────────────────────────


def test_截断的PNG是400而不是415(tmp_path: Path) -> None:
    """**只有真解码器能分辨这两类。**

    截断的 PNG 文件头完好（`sniff` 认为是 PNG，`Image.open` 也成功），
    损坏要到 `load()` 才暴露。它属于「这张图坏了，重存一次试试」（400），
    不属于「这个格式存不了」（415）。
    """
    data = _png(200, 200)
    truncated = data[: len(data) // 2]

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=truncated, headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 400, response.text
    assert "打不开" in response.json()["error"]


def test_零字节是400且文案说没收到内容(tmp_path: Path) -> None:
    """0 字节不能走到「解码失败」那边去：用户看到「这张图打不开」会以为是图的问题，
    而真实原因是请求根本没带内容。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH, content=b"", headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 400
    assert "没有收到" in response.json()["error"]


def test_400与415的文案不同(tmp_path: Path) -> None:
    """两类错误的**下一步动作不同**，文案必须能区分。

    混成一个会让用户对着一张本来就没法存的格式反复重试。
    """
    client = _client(tmp_path)
    broken = client.post(
        UPLOAD_PATH, content=_png()[:40], headers={"Content-Type": "image/png"}
    )
    unsupported = client.post(
        UPLOAD_PATH, content=b"<html></html>", headers={"Content-Type": "text/html"}
    )

    assert broken.json()["error"] != unsupported.json()["error"]


# ── 判据 7：507 ────────────────────────────────────────────


def test_磁盘不足是507(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """磁盘闸门在**解码之前**：解码要占几十 MB 内存，而磁盘满时本来就要拒。

    这里 monkeypatch `persist.free_bytes` 而不是 `shutil.disk_usage`：
    被测的是「闸门的判定」这件事，而 `free_bytes` 已经由
    `tests/test_media_persist_upload.py` 单独验过它自己的实现。
    """
    monkeypatch.setattr(persist, "free_bytes", lambda _root: 100 * 1024 * 1024)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 507, response.text
    assert "空间不够" in response.json()["error"]
    assert list(tmp_path.rglob("*.png")) == [], "磁盘不足却写了盘"


def test_写盘失败也是507(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """写盘失败（磁盘满 / 只读）回 507 而不是 500。

    用户就站在那儿等结果，「服务器出错了」对他没有任何下一步动作，
    而「空间不够，先清理一下」有。
    """
    import kb.media.persist as persist_module

    def boom(_src: object, _dst: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(persist_module.os, "replace", boom)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 507, response.text
    assert "空间不够" in response.json()["error"]


def test_写库失败是500且不谎报成功(tmp_path: Path) -> None:
    """写库失败回 500「保存失败，请重试」。

    此时磁盘上留一个孤儿文件（不可见、R9 清理），而 `items` 里**不会**出现一条
    「标题空、没有图、状态却显示已完成」的卡片——这正是「先写盘再插行」的收益。
    """
    conn = _FakeConn(insert_error=RuntimeError("连接断了"))

    response = _client(tmp_path, conn=conn).post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 500, response.text
    assert response.json()["error"] == "保存失败，请重试"
    assert list(tmp_path.rglob("*.png")), "这一层本来就该留下孤儿文件（R9 清理）"


# ── 判据 8：401 ────────────────────────────────────────────


def test_未登录返回401且响应体是JSON(tmp_path: Path) -> None:
    response = _client(tmp_path, logged_in=False).post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 401
    assert response.json() == {"error": "未登录"}


def test_upload路径不进PUBLIC_PATHS() -> None:
    """**这条是规格断言**：把上传路径加进白名单等于把写入口暴露给未登录请求。

    在白名单里则中间件直接放行、请求不经过会话校验——与 `/api/media` 同一条口径。
    """
    from kb.api.app import PUBLIC_PATHS

    assert UPLOAD_PATH not in PUBLIC_PATHS
    assert not any(p.startswith("/api/items/upload") for p in PUBLIC_PATHS)


def test_真实app里未登录上传是401_json(tmp_path: Path) -> None:
    """走真的 `create_app`（判据 8）：中间件在 handler 之前返回 401。

    此时请求体**一个字节都没读**，浏览器发大文件时会看到连接被关闭、
    表现为「网络错误」而不是 401。前端因此把 401 映射成「登录过期了」。
    """

    class _EmptyPool:
        def connection(self) -> object:  # pragma: no cover - 构造期不取连接
            raise AssertionError("未登录的请求不该取数据库连接")

        def close_all(self) -> None:  # pragma: no cover - 同上
            pass

    from kb.api.app import AppConfig, create_app

    app = create_app(
        _EmptyPool(),  # type: ignore[arg-type]
        AppConfig(meili_url="http://127.0.0.1:7700", media_root=tmp_path),
    )
    client = TestClient(app)

    response = client.post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 401
    assert response.json() == {"error": "未登录"}


# ── 判据 9：文件名不可信 ───────────────────────────────────


def test_路径穿越的文件名被洗成标题且不进路径(tmp_path: Path) -> None:
    """**文件名不可能造成路径穿越**：`storage_key` 只由
    `item_id + 内容 sha256 + 扩展名（由 mime 映射）` 派生。

    这条同时验两件事：标题被洗干净（不含 `/` 与 `..`），以及 `mediaKey`
    仍符合 `KEY_RE`——文件名没有进路径。
    """
    client = _client(tmp_path)

    payload = client.post(
        UPLOAD_PATH + "?filename=..%2F..%2Fetc%2Fpasswd.png",
        content=_png(),
        headers={"Content-Type": "image/png"},
    ).json()

    title = str(client.conn.inserted["title"])  # type: ignore[attr-defined]
    assert "/" not in title
    assert ".." not in title
    assert title == "passwd", f"标题清洗的结果不对：{title!r}"
    assert layout.is_valid_key(payload["mediaKey"])


def test_control字符与零宽字符被剔掉(tmp_path: Path) -> None:
    client = _client(tmp_path)

    client.post(
        UPLOAD_PATH + "?filename=%E6%88%AA%E5%9B%BE%00%E2%80%8B%20%20%20a.png",
        content=_png(),
        headers={"Content-Type": "image/png"},
    )

    assert str(client.conn.inserted["title"]) == "截图 a"  # type: ignore[attr-defined]


def test_没有filename时标题为空(tmp_path: Path) -> None:
    """粘贴截图不传 `filename`：剪贴板里的 `File.name` 是 `image.png` 这类占位名，
    写进标题等于每条都叫同一个名字。

    空标题是合法的（`items.title not null default ''`），列表显示「未命名」。
    """
    client = _client(tmp_path)

    client.post(UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"})

    assert str(client.conn.inserted["title"]) == ""  # type: ignore[attr-defined]


def test_标题截到TITLE_LIMIT(tmp_path: Path) -> None:
    client = _client(tmp_path)

    client.post(
        UPLOAD_PATH + "?filename=" + "长" * 400 + ".png",
        content=_png(),
        headers={"Content-Type": "image/png"},
    )

    title = str(client.conn.inserted["title"])  # type: ignore[attr-defined]
    assert len(title) == upload_api.TITLE_LIMIT
    assert upload_api.TITLE_LIMIT == 120, "与 items_store.TITLE_LIMIT 漂移了"


# ── clean_filename 的单元用例 ──────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("截图.png", "截图"),
        ("/tmp/a/b/photo.JPG", "photo"),
        ("a\\b\\c.jpg", "c"),
        ("no-extension", "no-extension"),
        (".bashrc", ".bashrc"),  # 以点开头不是扩展名
        ("evil.html", "evil"),
        ("  many   spaces  .png ", "many spaces"),
        ("", ""),
    ],
)
def test_clean_filename的六步(raw: str, expected: str) -> None:
    """纯函数单测：清洗规则不依赖请求。

    `.bashrc` 那一行是「去掉最后一个扩展名」与 `os.path.splitext` 的区别：
    后者会把整个名字吃掉变成空串。
    """
    assert upload_api.clean_filename(raw, keep_ext=False) == expected


def test_clean_filename按字符数截断而不是报错() -> None:
    """超长文件名截断而不报错——文件名不是功能，为它回 400 是拿用户的耐心
    换一个他没做错的事。
    """
    cleaned = upload_api.clean_filename("a" * 900 + ".png", keep_ext=False)
    assert len(cleaned) == upload_api.TITLE_LIMIT


def test_clean_filename不吃控制字符与换行() -> None:
    """控制字符、ESC、换行都剔掉（`str.isprintable()` 一条覆盖三类）。

    留着它们的后果不是安全漏洞（`pages.py` 全过 `html.escape`），而是标题里
    出现一段看不见的东西，用户没法解释「为什么这两条看起来一样却搜不一样」。
    """
    assert upload_api.clean_filename("a\x00b\x1bc\nd.png", keep_ext=False) == "abcd"


# ── 判据 11：没有偷偷用 multipart ──────────────────────────


def test_upload模块里没有request_form调用() -> None:
    """`grep -c "request.form(" kb/api/upload.py` 必须为 0。

    `python-multipart` 在本机 `.venv` 与平板都没装、`pyproject.toml` 也没声明。
    用它就是「本机全绿、真机 500」，而这条把那个风险变成本机红灯。

    断言的粒度是**整份文件**（连注释一起），因为门禁的 `grep` 就是数整份文件
    ——注释里写了这几个字，门禁照样红。所以讲解「为什么不这么做」的散文里
    用的是 `Request.form(...)`（大写的 R）。
    """
    source = Path(upload_api.__file__).read_text(encoding="utf-8")
    assert "request.form(" not in source


def test_上传用例跑完之后没有加载multipart() -> None:
    """判据 11 的可执行形态。

    只要有人在 handler 里写一句 `await Request.form(...)`，Starlette 的
    `formparsers` 就会把 `python-multipart` 当作 `multipart` 名字加载，
    这条立刻红——而不是等平板上线才发现。

    ## 为什么**不**断言 `python_multipart` 不在 `sys.modules`

    实测：`starlette/requests.py` 在**模块顶层**就 `try: from
    python_multipart.multipart import parse_options_header`，所以任何用到
    Starlette Request 的进程只要装了 python-multipart，这个名字就在
    `sys.modules` 里——与我们的代码无关。断言它等于在测 Starlette，
    而且在本机（B 环境装了 python-multipart）永远红。
    """
    assert "multipart" not in sys.modules, (
        "有代码触发了 multipart 解析（很可能是 Request.form(...)），"
        "而 python-multipart 未在 pyproject.toml 声明"
    )


# ── 其他边界 ───────────────────────────────────────────────


def test_非法Content_Length不报错而是走逐块判定(tmp_path: Path) -> None:
    """`Content-Length: abc` 是客户端的问题，不该变成一个错误响应。

    逐块累计本来就能兜住，合法的一张小图照常 201。
    """
    request, _ = _direct_request(
        [_png()], headers={"content-type": "image/png", "content-length": "abc"}
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    response = asyncio.run(handler(request))

    assert response.status_code == 201


def test_负数Content_Length也不报错(tmp_path: Path) -> None:
    request, _ = _direct_request(
        [_png()], headers={"content-type": "image/png", "content-length": "-5"}
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    assert asyncio.run(handler(request)).status_code == 201


def test_mediaKey符合KEY_RE因为_filename不进路径(tmp_path: Path) -> None:
    """即使文件名带 `.tar.gz`，扩展名也只来自 mime（`layout.MIME_EXT`）。"""
    payload = (
        _client(tmp_path)
        .post(
            UPLOAD_PATH + "?filename=archive.tar.gz",
            content=_png(),
            headers={"Content-Type": "image/png"},
        )
        .json()
    )

    assert payload["mediaKey"].endswith(".png")


def test_同一个客户端连传两张不同的图得到两条条目(tmp_path: Path) -> None:
    """`items.id` 每次预留一个新的（判据 1 之外的正常路径覆盖）。"""
    conn = _FakeConn(next_ids=(41, 88))
    client = _client(tmp_path, conn=conn)

    first = client.post(
        UPLOAD_PATH, content=_png(10, 10), headers={"Content-Type": "image/png"}
    )
    conn.next_ids = (42, 89)
    second = client.post(
        UPLOAD_PATH, content=_png(11, 11), headers={"Content-Type": "image/png"}
    )

    assert (first.json()["id"], second.json()["id"]) == (41, 42)
    assert first.json()["mediaKey"] != second.json()["mediaKey"]


def test_响应头是application_json(tmp_path: Path) -> None:
    """前端 `r.json()` 解析。返回 text/plain 会让它在 catch 里变成「网络错误」。"""
    response = _client(tmp_path).post(
        UPLOAD_PATH, content=_png(), headers={"Content-Type": "image/png"}
    )

    assert response.headers["content-type"].startswith("application/json")


def test_GET上传路径不被接受(tmp_path: Path) -> None:
    """只注册了 `methods=["POST"]`，Starlette 对 GET 回 405。"""
    response = _client(tmp_path).get(UPLOAD_PATH)

    assert response.status_code == 405
