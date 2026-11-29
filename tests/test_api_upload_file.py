"""`POST /api/items/upload` 的**文件族**：201 / 200 / 400 / 413 / 415 与两条响应头。

## 这一组与 `tests/test_api_upload.py` 的分工

| 文件 | 验什么 |
|---|---|
| `tests/test_media_filetype.py` | 判定函数本身（`head_family` / `mime_of_file`） |
| **本文件** | **handler 有没有把判定结果接对**：`kind` / `mediaKey` 的扩展名 / `role` / `primary_media` / 两族的文案不串 |
| `tests/test_api_upload.py` | 图片族的既有行为（M1-03 回归） |
| `tests/test_upload_e2e_pg.py` | 真库 + 真文件（T9） |

判据 2 与 T01 判据 2 的差别就是这张表的第一行与第二行：那边验「docx 被判成
docx」，这边验「判成 docx 之后，库里的 `kind`/`role`/`mime` 与 URL 的扩展名
都是对的」。两件事都会错，而且错法不同。

## 判据 9（判族早退）为什么用 `_direct_request` 而不是 `TestClient`

`TestClient`（httpx）会把整个 `content` 交出去，无法统计「服务端实际拉了几次」。
而这条要验的正是「一个 60 MiB 的误传文件只上传 64 KiB 就被拒」——那是本轮
相对「读完再判」的主要收益，在 Tailscale 中继上差一分钟。
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import sys
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from kb.api import upload as upload_api
from kb.media import config, layout
from kb.media.encode import PillowEncoder

UPLOAD_PATH = "/api/items/upload"

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PDF_MIME = "application/pdf"


# ── 素材 ────────────────────────────────────────────────────


def _pdf(seed: bytes = b"", *, size: int = 256) -> bytes:
    """假 PDF：真 `%PDF-` 头 + 填充。

    本轮**不解析 PDF 结构**（只读 5 字节魔数），所以假样本与真样本在判定上
    等价。`seed` 让两份 PDF 内容不同（判据 11 需要两条不同的条目）。
    """
    body = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + seed
    return body + b"0" * max(size - len(body), 0)


def _zip_bytes(names: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name in names:
            archive.writestr(name, b"")
    return buf.getvalue()


def _docx() -> bytes:
    return _zip_bytes(["[Content_Types].xml", "word/document.xml"])


def _xlsx() -> bytes:
    return _zip_bytes(["[Content_Types].xml", "xl/workbook.xml"])


def _pptx() -> bytes:
    return _zip_bytes(["[Content_Types].xml", "ppt/presentation.xml"])


def _plain_zip() -> bytes:
    return _zip_bytes(["a.txt"])


def _png() -> bytes:
    """一张真 PNG。判据 13（图片路径回归）要真字节，因为它要过 Pillow。"""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (24, 18), (9, 8, 7)).save(buf, "PNG")
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── 假 pool / 假连接 ────────────────────────────────────────


class _FakeConn:
    """按 SQL 形状分派的假连接（与 `tests/test_api_upload.py` 同一手法）。

    **按形状而不是按顺序**：顺序断言会让用例变成「handler 先查了什么」的测试，
    而真正要验的是「拿到了什么、写进去了什么」。分派之后，某天 handler 调换
    两条无关语句的顺序，用例不会误报。
    """

    def __init__(
        self,
        *,
        existing_item: int | None = None,
        existing_primary: int | None = None,
        next_ids: tuple[int, int] = (53, 91),
        insert_error: Exception | None = None,
    ) -> None:
        self.existing_item = existing_item
        self.existing_primary = existing_primary
        self.next_ids = next_ids
        self.insert_error = insert_error
        self.inserted: dict[str, object] = {}
        self.find_calls: list[tuple[str, str, str]] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        flat = " ".join(sql.split()).lower()

        if "nextval" in flat:
            return [[self.next_ids[0], self.next_ids[1]]]
        if "from attachments a" in flat:  # find_by_sha256
            self.find_calls.append(
                (
                    str(params.get("sha", "")),
                    str(params.get("role", "")),
                    str(params.get("kind", "")),
                )
            )
            return [] if self.existing_item is None else [[self.existing_item]]
        if flat.startswith("select id from attachments"):  # primary_media_id
            if self.existing_primary is None:
                return []
            return [[self.existing_primary]]
        if "with new_item as" in flat:
            if self.insert_error is not None:
                raise self.insert_error
            self.inserted = dict(params)
            return [[params["item_id"], params["att_id"]]]
        raise AssertionError(f"假连接没有这条 SQL 的分派：{flat}")


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def connection(self) -> object:
        @contextmanager
        def _cm() -> Iterator[object]:
            yield self._conn

        return _cm()


class _Auth(BaseHTTPMiddleware):
    """模拟 `app.py` 的 `SessionMiddleware`：不在白名单且未登录就 401。"""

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


def _client(
    media_root: Path, *, conn: _FakeConn | None = None, logged_in: bool = True
) -> TestClient:
    fake = conn or _FakeConn()
    handler = upload_api.upload(
        _FakePool(fake),  # type: ignore[arg-type]
        media_root,
        PillowEncoder(),
    )
    app = Starlette(
        routes=[Route(UPLOAD_PATH, handler, methods=["POST"])],
        middleware=[Middleware(_Auth, logged_in=logged_in)],
    )
    client = TestClient(app)
    client.conn = fake  # type: ignore[attr-defined]
    return client


def _direct_request(
    chunks: list[bytes], *, headers: dict[str, str], query: str = ""
) -> tuple[Request, list[bytes]]:
    """造一个「声明 X 字节、实际吐 Y 字节」的请求。

    `TestClient`（httpx）会按 content 自动算 `Content-Length`，所以「声明 100、
    实际 70 MiB」这种**必须撒谎**的形态只能手工构造 ASGI scope 才验得到。
    `produced` 记录服务端实际拉走的块，用来断言早退。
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


def _tree(root: Path) -> list[str]:
    """`root` 下所有文件的相对路径（排序）。用来断言「磁盘上一个字节都没多」。"""
    return sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
    )


# ── 判据 1~3：四种文件都能存 ────────────────────────────────


def test_上传合法PDF返回201(tmp_path: Path) -> None:
    """判据 1：`kind="file"` / `primaryMedia=null` / `mediaKey` 以 `.pdf` 结尾。

    `primaryMedia` 必须是 `null`：文件没有展示图，写成附件 id 会让
    `primary_media_id()` 查不到它（它只查 cover/image）——写入与读出不一致，
    两处都不报错。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH,
        content=_pdf(),
        headers={"Content-Type": "application/pdf"},
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["kind"] == "file"
    assert payload["primaryMedia"] is None
    assert payload["duplicate"] is False
    assert payload["mediaKey"].endswith(".pdf"), payload["mediaKey"]
    assert layout.is_valid_key(payload["mediaKey"])
    assert (tmp_path / payload["mediaKey"]).read_bytes() == _pdf()


def test_落库的字段互相自洽(tmp_path: Path) -> None:
    """`mime` / `role` / `kind` / `size` / `sha256` / `title` 必须描述同一份字节。

    三者取自不同源头（判定函数 / 族表 / 请求体长度 / 增量哈希 / 标题清洗），
    任何一处错位都表现为「文件能下载但库里信息不对」，而不报错。
    """
    body = _pdf(b"marker")
    client = _client(tmp_path)

    client.post(
        UPLOAD_PATH + "?filename=%E5%AD%A3%E5%BA%A6%E6%8A%A5%E5%91%8A.pdf",
        content=body,
        headers={"Content-Type": "application/pdf"},
    )

    inserted = client.conn.inserted  # type: ignore[attr-defined]
    assert inserted["kind"] == "file"
    assert inserted["role"] == "doc"
    assert inserted["mime"] == PDF_MIME
    assert inserted["size"] == len(body)
    assert inserted["sha"] == _sha(body)
    assert inserted["w"] is None and inserted["h"] is None, "文件没有像素尺寸"
    assert inserted["primary_media"] is None
    assert inserted["step"] == "index"
    assert inserted["title"] == "季度报告.pdf"


@pytest.mark.parametrize(
    ("body", "mime", "ext"),
    [
        (_docx, DOCX_MIME, "docx"),
        (_xlsx, XLSX_MIME, "xlsx"),
        (_plain_zip, "application/zip", "zip"),
    ],
)
def test_docx与xlsx与zip都能存(
    tmp_path: Path, body: object, mime: str, ext: str
) -> None:
    """判据 2、3：`mediaKey` 的扩展名来自 `mime_of_file`，不是文件名、不是声明。

    **这一条与 T01 判据 2 分工不同**：T01 验判定函数，这条验 handler 有没有把
    判定结果接对。错法有两种，各自都不报错：把 mime 写死成 `application/zip`
    （docx 就变成 .zip），或者把扩展名取自 `?filename`（`报告.docx` 声明成
    `application/zip` 时会存成 .zip 而内容是 docx）。
    """
    client = _client(tmp_path)

    response = client.post(
        UPLOAD_PATH + "?filename=report.bin",
        content=body(),  # type: ignore[operator]
        headers={"Content-Type": "application/octet-stream"},
    )

    assert response.status_code == 201, response.text
    assert response.json()["mediaKey"].endswith("." + ext)
    assert client.conn.inserted["mime"] == mime  # type: ignore[attr-defined]


# ── 判据 4、5：415 ─────────────────────────────────────────


def test_pptx是415且文案列出收什么(tmp_path: Path) -> None:
    """判据 4：PRD 第 120 行只列了 PDF/Word/Excel/压缩包，按原文不收 PPT。

    文案必须**把收什么列出来**：只说「这个文件存不了」，用户不知道下一步该
    做什么（转成 PDF？还是这个库不支持 Office？）。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH + "?filename=%E6%BC%94%E7%A4%BA.pptx",
        content=_pptx(),
        headers={"Content-Type": "application/octet-stream"},
    )

    assert response.status_code == 415, response.text
    message = response.json()["error"]
    assert "只收 PDF" in message, message
    assert "zip" in message
    assert "pptx" not in message, "把用户文件的扩展名回显出来没有任何用处"


def test_HTML文件415且不回显mime(tmp_path: Path) -> None:
    """判据 5：`text/*` 一律 415，且响应体里不出现 `text/html`。

    ## 为什么 text/ 必须拒

    `attachments_mime_allowed` 允许 `text/` 前缀（那是给抓取的正文档用的），
    而 `/api/media` 用库里的 mime 当 `Content-Type` 且是**同源**（Cookie 鉴权）。
    一个 `.html` 存进去再被同源返回，就是一个能读 `/api/items` 的 XSS 入口。
    文件路径**没有解码器**当第二道闸门（图片有 Pillow），所以白名单必须是
    精确枚举（设计 §7.1）。

    ## 为什么不回显 mime

    客户端声明什么我们都不信，把它写进文案只会让用户以为「服务端在读我的请求头
    然后拒绝了它」——而真实原因是字节不认识。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH + "?filename=note.html",
        content=b"<!DOCTYPE html><html><body>x</body></html>",
        headers={"Content-Type": "text/html"},
    )

    assert response.status_code == 415, response.text
    assert "text/html" not in response.json()["error"]


def test_声明msword但内容是普通zip时以内容为准(tmp_path: Path) -> None:
    """判据 6：**内容判据赢过声明**。

    声明 `application/msword` 而字节是 `PK\x03\x04` + 普通 zip → 存成
    `application/zip` + `.zip`。若采信声明，用户下载回来用 Word 打开会报
    「文件已损坏」，而他会认为是**我们的库**把文件弄坏了（设计 §5.5）。
    """
    client = _client(tmp_path)

    response = client.post(
        UPLOAD_PATH + "?filename=report.doc",
        content=_plain_zip(),
        headers={"Content-Type": "application/msword"},
    )

    assert response.status_code == 201, response.text
    assert client.conn.inserted["mime"] == "application/zip"  # type: ignore[attr-defined]
    assert response.json()["mediaKey"].endswith(".zip")


def test_OLE2无声明时按文件名区分doc与xls(tmp_path: Path) -> None:
    """OLE2 是**全设计唯一一处**让客户端输入参与 mime 判定的地方（设计 §5.3）。

    `.doc` 与 `.xls` 的魔数完全相同，stdlib 读不出区别。取值限定在两个 mime
    之间，不可能产出白名单外的类型——不是 OLE2 的字节根本走不到这个分支。
    """
    ole2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 200
    client = _client(tmp_path)

    response = client.post(
        UPLOAD_PATH + "?filename=%E8%A1%A8%E6%A0%BC.XLS",
        content=ole2,
        headers={"Content-Type": "application/octet-stream"},
    )

    assert response.status_code == 201, response.text
    assert client.conn.inserted["mime"] == "application/vnd.ms-excel"  # type: ignore[attr-defined]
    assert response.json()["mediaKey"].endswith(".xls")


def test_截断的zip是400而不是415(tmp_path: Path) -> None:
    """魔数说它是 zip、结构读不出 → 400「可能没传完，重新传一次」。

    这条与 415 的分界是**给用户的下一步动作**：重传一次 vs 换个文件。
    """
    data = _docx()
    response = _client(tmp_path).post(
        UPLOAD_PATH,
        content=data[: len(data) // 2],
        headers={"Content-Type": "application/octet-stream"},
    )

    assert response.status_code == 400, response.text
    assert "重新传一次" in response.json()["error"]


# ── 判据 7：幂等 ───────────────────────────────────────────


def test_同一份PDF第二次上传返回200且磁盘不变(tmp_path: Path) -> None:
    """判据 7：命中已有条目 → 200 + `duplicate=true`，**一个字节都不写盘**。

    断言用文件树而不是计数器：「磁盘上有没有多东西」是用户能看见的事实。
    """
    body = _pdf()
    conn = _FakeConn(existing_item=52, existing_primary=None)
    client = _client(tmp_path, conn=conn)
    before = _tree(tmp_path)

    response = client.post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "application/pdf"}
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["duplicate"] is True
    assert payload["id"] == 52
    assert payload["kind"] == "file"
    assert payload["primaryMedia"] is None
    assert "mediaKey" not in payload
    assert _tree(tmp_path) == before, "幂等命中却写了盘"


def test_幂等查询用的是文件族的role与kind(tmp_path: Path) -> None:
    """查重必须带 `(role='doc', kind='file')`。

    不带限定的话，一份 PDF 与一张字节相同的图会互相命中——用户传一份 PDF，
    界面回「已存过，id=37」，点进去是一张图。
    """
    conn = _FakeConn(existing_item=52)
    client = _client(tmp_path, conn=conn)

    client.post(
        UPLOAD_PATH, content=_pdf(), headers={"Content-Type": "application/pdf"}
    )

    assert conn.find_calls == [(_sha(_pdf()), "doc", "file")]


def test_幂等命中后incoming里没有临时文件(tmp_path: Path) -> None:
    """文件族的临时文件由 `Spool.__exit__` 带走。

    漏这一处的表现是 `.incoming/` 被慢慢吃掉，而 `clean_incoming()` 只在
    进程启动时跑。
    """
    conn = _FakeConn(existing_item=52)
    _client(tmp_path, conn=conn).post(
        UPLOAD_PATH, content=_pdf(), headers={"Content-Type": "application/pdf"}
    )

    incoming = tmp_path / config.INCOMING_DIR
    assert not incoming.is_dir() or list(incoming.iterdir()) == []


# ── 判据 8：两族的 413 文案不能串 ──────────────────────────


def test_文件超限是413且文案说文件(tmp_path: Path) -> None:
    """判据 8：65 MiB 的文件 → 413，文案含「上限 64 MB」。

    上限数字从 `config.UPLOAD_FILE_MAX_BYTES` 算出来，不写死 64。
    """
    body = _pdf() + b"\x00" * (config.UPLOAD_FILE_MAX_BYTES + 1024 * 1024)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "application/pdf"}
    )

    assert response.status_code == 413, response.text
    message = response.json()["error"]
    assert "文件太大" in message
    assert "上限 64 MB" in message
    assert "图片" not in message


def test_图片超限的文案仍是图片那一句(tmp_path: Path) -> None:
    """判据 8 的另一半：**两族文案不能串。**

    串了的表现是「文件的 413 说『这张图太大了』」——一个不会报错、只会让用户
    困惑的错。所以两族的 413 各验一次，且互相断言不含对方的名词。
    """
    body = _png() + b"\x00" * (config.UPLOAD_MAX_BYTES + 1024 * 1024)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    )

    assert response.status_code == 413, response.text
    message = response.json()["error"]
    assert "上限 16 MB" in message
    assert "文件" not in message


def test_413时incoming里没有临时文件(tmp_path: Path) -> None:
    """超限发生在写临时文件的过程中，`discard` 必须把 `.part` 删掉。

    磁盘满与超限是两种不同的失败，但「不要留垃圾」对两者都成立。
    """
    response = _client(tmp_path).post(
        UPLOAD_PATH,
        content=_pdf() + b"\x00" * (config.UPLOAD_FILE_MAX_BYTES + 1),
        headers={"Content-Type": "application/pdf"},
    )

    assert response.status_code == 413
    assert list(tmp_path.rglob("*.part")) == []
    assert list(tmp_path.rglob("*.pdf")) == []


# ── 判据 9：判族早退（本轮的主要收益）─────────────────────


def test_误传的大文件只读64KiB就415(tmp_path: Path) -> None:
    """判据 9：内容是 HTML 的 60 MiB 请求 → 415，且**只读了一个块**。

    这条防「判族必须在读完之后」的退化。收益在局域网外最明显：Tailscale 中继
    上省的可能是一分钟。断言形式是「服务端实际拉走的块数」，`TestClient` 数不了。
    """
    chunk = b"<!DOCTYPE html><html>" + b"x" * (4 * 1024 * 1024)
    request, produced = _direct_request(
        [chunk] * 15, headers={"content-type": "text/html"}
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    response = asyncio.run(handler(request))

    assert response.status_code == 415
    assert len(produced) == 1, f"判族之前读了 {len(produced)} 块"
    assert len(produced[0]) <= config.UPLOAD_SNIFF_BYTES + len(chunk)


def test_判族缓冲的边界是64KiB(tmp_path: Path) -> None:
    """判族缓冲的精确边界：8 KiB 的块，最多读到 64 KiB（8 块 + 一块余量）就停。

    上一条验「没有读完 60 MiB」（一个数量级的差距），这条验「连 64 KiB 都没多读」
    ——块大小是实现的细节（浏览器与 httpx 在 8–64 KiB 之间），所以断言的是
    上限而不是精确块数。内容必须**判不出族**（HTML），否则正常的文件本来就要
    读完（那是相 B 的事，不是判族）。
    """
    chunk = b"<!DOCTYPE html><body>" + b"x" * (8 * 1024 - 22)
    request, produced = _direct_request(
        [chunk] * 200, headers={"content-type": "text/html"}
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    response = asyncio.run(handler(request))

    assert response.status_code == 415
    budget = config.UPLOAD_SNIFF_BYTES // len(chunk) + 1
    assert len(produced) <= budget, f"判族读了 {len(produced)} 块，预算 {budget} 块"
    assert list(tmp_path.rglob("*.part")) == [], "判不出族却建了临时文件"


# ── 判据 10：Content-Length 可以撒谎 ──────────────────────


def test_声明100字节但实际吐70MiB仍然413(tmp_path: Path) -> None:
    """判据 10：声明 100 字节、实际吐 70 MiB 的真 PDF 开头 → 413。

    服务端可以声明很小然后吐很大（`kb/ai/transport.py` 的
    `max_response_bytes` 是同一个教训）。所以「边写边限」是唯一可信的判据。
    """
    chunk = b"\x00" * (16 * 1024 * 1024)
    request, produced = _direct_request(
        [_pdf() + chunk[: -len(_pdf())]] + [chunk] * 5,
        headers={"content-type": "application/pdf", "content-length": "100"},
    )
    handler = upload_api.upload(
        _FakePool(_FakeConn()),  # type: ignore[arg-type]
        tmp_path,
        PillowEncoder(),
    )

    response = asyncio.run(handler(request))

    assert response.status_code == 413
    assert "上限 64 MB" in response.body.decode()
    assert len(produced) <= 6, "把整个请求体写完了才判超限"
    assert list(tmp_path.rglob("*.part")) == [], "超限后留下了临时文件"


# ── 判据 11：两份不同的文件是两条条目 ──────────────────────


def test_两份不同内容的PDF得到两条条目(tmp_path: Path) -> None:
    conn = _FakeConn(next_ids=(53, 91))
    client = _client(tmp_path, conn=conn)

    first = client.post(
        UPLOAD_PATH, content=_pdf(b"one"), headers={"Content-Type": "application/pdf"}
    )
    conn.next_ids = (54, 92)
    second = client.post(
        UPLOAD_PATH, content=_pdf(b"two"), headers={"Content-Type": "application/pdf"}
    )

    assert (first.json()["id"], second.json()["id"]) == (53, 54)
    assert first.json()["mediaKey"] != second.json()["mediaKey"]
    assert len(_tree(tmp_path)) == 2


# ── 判据 12、13：标题 ─────────────────────────────────────


def test_文件的标题保留扩展名(tmp_path: Path) -> None:
    """判据 12：`季度报告.pdf` → **`季度报告.pdf`**（扩展名不剥）。

    文件扩展名是用户在列表里唯一能看见的类型线索：`items.kind` 对文件恒为
    `file`，`attachments.mime` 不在列表响应里。剥掉之后「报告.pdf」与
    「报告.docx」会变成两条一模一样的「报告」。
    """
    client = _client(tmp_path)

    client.post(
        UPLOAD_PATH + "?filename=%E5%AD%A3%E5%BA%A6%E6%8A%A5%E5%91%8A.pdf",
        content=_pdf(),
        headers={"Content-Type": "application/pdf"},
    )

    assert client.conn.inserted["title"] == "季度报告.pdf"  # type: ignore[attr-defined]


def test_路径穿越的文件名只影响标题(tmp_path: Path) -> None:
    """判据 12 的另一半：`?filename=../../etc/passwd.pdf` 最多变成一个难看的标题。

    `storage_key` 只由 `item_id + 内容 sha256 + 扩展名（来自 mime 映射）` 派生，
    文件名不进路径。
    """
    client = _client(tmp_path)

    payload = client.post(
        UPLOAD_PATH + "?filename=..%2F..%2Fetc%2Fpasswd.pdf",
        content=_pdf(),
        headers={"Content-Type": "application/pdf"},
    ).json()

    title = str(client.conn.inserted["title"])  # type: ignore[attr-defined]
    assert "/" not in title
    assert ".." not in title
    assert title == "passwd.pdf"
    assert layout.is_valid_key(payload["mediaKey"])


def test_图片的标题仍然剥掉扩展名(tmp_path: Path) -> None:
    """判据 13：**M1-03 的行为一条不变**——`截图.png` → `截图`。

    这条同时证明端点重构（一条路径两个分支）没有把标题口径统一成一种：
    图片剥、文件留，两个族的第 ⑤ 步由 `keep_ext` 决定。
    """
    client = _client(tmp_path)

    client.post(
        UPLOAD_PATH + "?filename=%E6%88%AA%E5%9B%BE.png",
        content=_png(),
        headers={"Content-Type": "image/png"},
    )

    assert client.conn.inserted["title"] == "截图"  # type: ignore[attr-defined]
    assert client.conn.inserted["kind"] == "image"  # type: ignore[attr-defined]


# ── 判据 14：写库失败 / 幂等命中 的磁盘形态 ────────────────


def test_写库失败是500且留孤儿文件(tmp_path: Path) -> None:
    """判据 14：写库失败 → 500 + 磁盘上留孤儿文件（不可见、R9 清理）。

    **重点是「库里留下什么：空」**——`items` 里不会出现一条「标题空、没有文件、
    状态却显示已完成」的卡片。这是「预留 id → 先写盘 → 一条语句写三表」的收益，
    本轮沿用它，一个字节的顺序都没改。
    """
    conn = _FakeConn(insert_error=RuntimeError("连接断了"))

    response = _client(tmp_path, conn=conn).post(
        UPLOAD_PATH, content=_pdf(), headers={"Content-Type": "application/pdf"}
    )

    assert response.status_code == 500, response.text
    assert response.json()["error"] == "保存失败，请重试"
    assert list(tmp_path.rglob("*.pdf")), "这一层本来就该留下孤儿文件（R9 清理）"


def test_磁盘不足是507且不写盘(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 14 的另一半：磁盘闸门在**建 Spool 之前**。

    `None`（判不出）按「继续尝试」处理，所以这里 monkeypatch 成一个小数字，
    而不是让判定失败。
    """
    from kb.media import persist

    monkeypatch.setattr(persist, "free_bytes", lambda _root: 100 * 1024 * 1024)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=_pdf(), headers={"Content-Type": "application/pdf"}
    )

    assert response.status_code == 507, response.text
    assert "空间不够" in response.json()["error"]
    assert _tree(tmp_path) == [], "磁盘不足却写了盘"


def test_写盘失败也是507(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`os.replace` 抛 OSError（磁盘满 / 只读）→ 507，且临时文件被清掉。"""
    from kb.media import persist as persist_module

    def boom(_src: object, _dst: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(persist_module.os, "replace", boom)

    response = _client(tmp_path).post(
        UPLOAD_PATH, content=_pdf(), headers={"Content-Type": "application/pdf"}
    )

    assert response.status_code == 507, response.text
    assert list(tmp_path.rglob("*.part")) == []


# ── 判据 15：`/api/media` 的两个响应头 ────────────────────


def _media_client(media_root: Path, table: dict[str, str]) -> TestClient:
    from kb.api import media as media_api

    class _Conn:
        def run(self, sql: str, **params: object) -> list[list[object]]:
            key = str(params.get("k", ""))
            return [[table[key]]] if key in table else []

    def _pool() -> object:
        @contextmanager
        def _cm() -> Iterator[object]:
            yield _Conn()

        class _P:
            def connection(self) -> object:
                return _cm()

        return _P()

    handler = media_api.file_response(_pool(), media_root)  # type: ignore[arg-type]
    app = Starlette(routes=[Route("/api/media/{key:path}", handler)])
    return TestClient(app)


def _put(root: Path, key: str) -> None:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"payload")


@pytest.mark.parametrize("mime", [PDF_MIME, "application/zip", DOCX_MIME])
def test_文件族的媒体响应带attachment(tmp_path: Path, mime: str) -> None:
    """判据 15：PDF/zip/docx → `nosniff` + `Content-Disposition: attachment`。

    PDF 在现代浏览器里是内联渲染的（内置查看器）。虽然查看器是沙箱化的、
    且我们已经验过 `%PDF-` 魔数，但「浏览器永不解析我们存的文件」是一条更强
    的性质，代价只是用户多点一次「下载」。
    """
    key = "ab/" + "c" * 32 + "." + (layout.ext_for_mime(mime) or "bin")
    _put(tmp_path, key)

    response = _media_client(tmp_path, {key: mime}).get(f"/api/media/{key}")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert key.rsplit("/", 1)[-1] in disposition


@pytest.mark.parametrize("mime", ["image/png", "image/jpeg"])
def test_图片的媒体响应不带attachment(tmp_path: Path, mime: str) -> None:
    """判据 15 的另一半：**图片必须保持可内联**。

    加了 `attachment` 之后 `<img src>` 仍然能显示（它只影响顶层导航），但
    「把图片地址直接在新标签页打开」会变成下载。M7-01 的大图预览与 M10-08 的
    看图都要那个行为，而本轮没有任何理由提前把它关掉。
    """
    key = "ab/" + "d" * 32 + ".png"
    _put(tmp_path, key)

    response = _media_client(tmp_path, {key: mime}).get(f"/api/media/{key}")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in response.headers


def test_404也带nosniff(tmp_path: Path) -> None:
    """`nosniff` 加在**所有**媒体响应上，含 404。

    404 也是同一个源站返回的字节，而三种拒绝里就有「格式不合法的 key」
    ——那是一个攻击者可控的输入。
    """
    response = _media_client(tmp_path, {}).get("/api/media/abc")

    assert response.status_code == 404
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == b"", "404 的响应体仍然不许泄露信息"


# ── 判据 18、19：没有偷偷用 multipart / 没有新增依赖 ──────


def test_upload模块里没有request_form调用() -> None:
    """判据 18：`grep -c "request.form(" kb/api/upload.py` 必须为 0。

    断言的粒度是**整份文件**（连注释一起），因为门禁的 `grep` 就是数整份文件。
    """
    source = Path(upload_api.__file__).read_text(encoding="utf-8")
    assert "request.form(" not in source


def test_上传用例跑完之后没有加载multipart() -> None:
    """判据 18 的可执行形态：只要有人调一次 `Request.form(...)`，这条立刻红。"""
    assert "multipart" not in sys.modules, (
        "有代码触发了 multipart 解析（很可能是 Request.form(...)），"
        "而 python-multipart 未在 pyproject.toml 声明"
    )


#: 除标准库与 `kb.*` 之外，这两个文件**只允许** import 这两个第三方包。
#: `starlette` 是 Web 框架本身，`pg8000` 是数据库驱动（`kb/store` 用）。
_ALLOWED_THIRD_PARTY = {"starlette", "pg8000"}

#: 明确不许出现的依赖。它们都是「能做但本轮不做」的方案（设计 §10 逐条有理由）：
#: `pypdf` / `python-docx` / `openpyxl` 抽文本，`olefile` 解析 CFB（区分 doc/xls），
#: `python-magic` 要系统装 libmagic。
_BANNED = {"pypdf", "docx", "openpyxl", "olefile", "magic", "pdfminer", "PIL", "httpx"}


def _top_level_imports(path: Path) -> set[str]:
    """文件里所有 `import` 的**顶层模块名**（含函数体内的）。

    含函数体内的：本轮的口径是「零新依赖」，方法体内 import 同样会把包带进
    运行环境（`PIL` 就是这么进来的）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


@pytest.mark.parametrize(
    "relative",
    ["kb/media/filetype.py", "kb/api/upload.py"],
)
def test_只有标准库与既有依赖(relative: str) -> None:
    """判据 19：**零新依赖**的可执行形态。

    在**未安装任何新包**的环境里这条也必须绿——所以它不是「import 了会不会
    报错」（本机的工具链解释器恰好装了 `pypdf`），而是静态白名单断言：
    允许集合是 `{标准库} ∪ {kb.*} ∪ {starlette, pg8000}`。

    依据（设计 §10）：`zipfile` / `struct` 是标准库；文件判定不引 `pypdf`
    / `python-docx` / `openpyxl` / `olefile` / `python-magic`。本机 PATH 上的
    工具链解释器装了其中几个，而项目 `.venv` 里一个都没有——那个环境差异会让
    「本机 pytest 全绿、真机 ImportError」。
    """
    root = Path(__file__).resolve().parents[1]
    imports = _top_level_imports(root / relative)
    stdlib = getattr(sys, "stdlib_module_names", frozenset())

    unexpected = {
        name
        for name in imports
        if name not in stdlib
        and name != "kb"
        and name not in _ALLOWED_THIRD_PARTY
        and name != "__future__"
    }

    assert not (imports & _BANNED), f"出现了本轮明确不引的依赖：{imports & _BANNED}"
    assert unexpected == set(), f"{relative} 出现了白名单外的 import：{unexpected}"
