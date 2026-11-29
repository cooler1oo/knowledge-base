"""上传端到端：真库 + 真文件 + 真 app（M1-03 T05 判据 3/4/5 + M1-04 T05 判据 4~7）。

连不上 Postgres 时整个模块 skip。平板上跑：

```bash
KB_PG_HOST=127.0.0.1 KB_PG_USER=u0_a201 python -m pytest tests/test_upload_e2e_pg.py -q
```

## 为什么这一层必须存在

前面的用例各验一段：

| 层 | 验了什么 | 验不了什么 |
|---|---|---|
| `test_api_upload.py` | 状态码、参数、幂等分支（假 pool） | 真 SQL 的返回形状、FK 时序、CHECK 约束 |
| `test_api_upload_file.py` | 文件族的分派、文案、响应头（假 pool） | 六个 mime 过不过 `attachments_mime_allowed` 的 CHECK |
| `test_store_uploads_pg.py` | 真库的三个函数 | handler 有没有把它们接对 |
| `test_media_encode_upload.py` | 真 Pillow 的重编码 | 落盘的字节与库里那一行对不对得上 |

**只有这一层能回答「用户拖进来一个 PDF，最后能不能在浏览器里下载它」**：
POST → attachments 行 → `GET /api/media/{key}` 200 且 `Content-Type` 对得上
（对齐技术方案 T9 的判据形态：**M1-04 的交付判据**）。

## ⚠️ 判据 1 若红（`test_上传后能在媒体端点读回来` 报 FK 错）

说明 `uploads.insert_uploaded_attachment` 里「单语句写三表」的触发器时序判断在
真 PG 上不成立。按 M1-03 设计 §3.5.1 的**退化方案 C** 改（三条语句 +
`props.uploadPending` 标记 + 用户重粘），**不许**改成 `soft_delete` +
`purge_item` 兜底（无事务的两次往返，回收站里会出现用户没删过的记录）。

## 素材的体积要求只写在真正需要它的用例上

`_photo()` 的 `min_bytes` 参数是**显式**的（2026-11-29 真机踩过：把「素材必须
≥1 MiB」写进 `_photo()` 本体，于是所有小尺寸调用点在真库上全部
AssertionError，而本机无 PG → 整份文件 skip → 这条永远不红）。
M1-04 新增的两条同一口径：只有「50 MiB 的 zip」那条需要真实量级，
其余用几百字节的假样本就够（本轮的判定不解压、不解析结构）。
"""

from __future__ import annotations

import hashlib
import os
import zipfile
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from starlette.testclient import TestClient

from kb.api import auth
from kb.api.app import AppConfig, create_app
from kb.store import accounts
from kb.store.db import Pool, connect
from kb.store.migrate import discover, migrate

#: 整份文件都要真库。**这个标记不能省**：它让 `-m pg` 能选中本文件
#: （2026-11-28 在 `test_store_attachments_pg.py` 上踩过：本机能跑、`-m pg` 漏收）。
pytestmark = pytest.mark.pg

UPLOAD_PATH = "/api/items/upload"


@pytest.fixture(scope="session")
def fresh_db(pg_cfg):
    """重建 kb_test 并跑一遍迁移。"""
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
def pool(fresh_db) -> Iterator[Pool]:
    p = Pool(fresh_db, size=3)
    try:
        yield p
    finally:
        p.close_all()


@pytest.fixture
def media_root(tmp_path: Path) -> Path:
    return tmp_path / "media"


@pytest.fixture(scope="module")
def session_cookie(fresh_db) -> Iterator[str]:
    """建一次账号 + 一个会话，返回可直接放进请求头的 Cookie 串。

    ## 为什么**不能**写成 function 作用域（2026-11-29 真机踩过）

    `fresh_db` 是 **session** 作用域（整个模块只重建一次库），而建账号要写
    `users` 表，`users_username_key` 是唯一索引。fixture 若是 function 作用域，
    第 1 条用例建成 `tester` 之后，**第 2 条起全部**抛：

    ```
    pg8000.exceptions.DatabaseError: 23505
    duplicate key value violates unique constraint "users_username_key"
    Key (username)=(tester) already exists.
    ```

    本机没有 PG 时整组 skip，所以这个 bug **只在真库上可见**（本机全绿、真机 6 errors）。
    修法是让「建账号」与「建库」同作用域：一个模块只建一次。

    ## 为什么不 try/except 吞掉「已存在」，也不每次先删再建

    - 吞异常：那等于把「唯一索引撞了」当成正常路径，之后会话是否真的建成功
      就没人验了（`create_session` 若那次失败，用例会以 401 的形式红，而报错
      指向的是业务逻辑）。
    - 先删再建：`sessions` 对 `users` 有外键，删用户会连带删会话或直接报外键错
      ——换个顺序就是在测外键约束，而不是测上传。模块级作用域天然只跑一次，
      两个补丁都不需要。

    ## 为什么用 `pytest.MonkeyPatch()` 而不是 `monkeypatch` fixture

    `monkeypatch` 是 function 作用域的内置 fixture，在 module/session 作用域的
    fixture 里引用它会直接 `ScopeMismatch`。直接实例化 `pytest.MonkeyPatch()`
    并在 teardown 里 `undo()` 是同一机制的等价写法。

    降轮数的理由：ARM 上默认 12 轮 bcrypt 要 0.3–0.5 秒，而这里只是造一个
    能通过 `find_session` 的账号，密码强度与被测行为无关。
    """
    monkey = pytest.MonkeyPatch()
    monkey.setenv("KB_BCRYPT_ROUNDS", "4")
    try:
        conn = connect(fresh_db)
        try:
            accounts.create_user(conn, "tester", auth.hash_password("test-password"))
            raw, hashed = auth.new_session_token()
            accounts.create_session(conn, hashed)
        finally:
            conn.close()
        yield f"{auth.COOKIE_NAME}={raw}"
    finally:
        monkey.undo()


@pytest.fixture
def client(pool: Pool, session_cookie: str, media_root: Path) -> TestClient:
    """带会话 Cookie 的真 app。

    ## 为什么账号与会话不在这里建

    见 `session_cookie`：这个 fixture 是 function 作用域，在这里建账号会在第 2 条
    用例撞 `users_username_key`（真机 6 errors 的根因）。本 fixture 只负责
    「拼路由 + 塞 Cookie」，那是它唯一该关心的事。

    ## 为什么不走登录端点

    `POST /api/auth/login` 要跑 bcrypt。这里要验的是上传，不是登录。库里那对
    账号/会话与浏览器登录后的状态完全一致（`find_session` + `first_username`
    的路径不变）。

    ## 为什么不用 `with TestClient(...)`

    用了 `with` 就会跑 lifespan：启动告警节拍线程，退出时 `pool.close_all()`。
    本 fixture 自己管 pool 的关闭（见 `pool` fixture），重复关闭会让后面的用例
    拿到已关闭的连接。
    """
    app = create_app(
        pool,
        AppConfig(meili_url="http://127.0.0.1:7700", media_root=media_root),
    )
    test_client = TestClient(app)
    test_client.headers["cookie"] = session_cookie
    return test_client


def _photo(width: int = 900, height: int = 560, *, min_bytes: int = 0) -> bytes:
    """造一张真 PNG。默认 900×560 的**随机像素**约 1.5 MiB（不可压缩）。

    随机像素而不是纯色图：纯色图只有几百字节，压不到「真实截图」的量级，
    `UPLOAD_TARGET_BYTES`（2 MiB）那条软目标就永远不会被碰到。

    ## `min_bytes` 为什么要做成参数，而不是在这里硬断言「> 1 MiB」

    2026-11-29 真机踩过：这个函数的调用点尺寸从 100×80 到 900×560 都有，
    而「素材必须 ≥ 1 MiB」**只是第一条用例的需求**。硬断言把它变成了所有调用点的
    前置条件，于是 120×90 / 100×80 / 200×150 / 210×150 / 300×200 五处全部
    在真库上炸（随机像素分别只有 24 KB–180 KB）。本机无 PG → 整份文件 skip →
    这条永远不红，只有真机能发现。

    现在只有**确实需要真实量级**的调用点传 `min_bytes`，其余不传（`0` 跳过）；
    每个传了的地方都在调用处写明理由。反过来也**不要**为了过断言把尺寸放大——
    那会让「只入队 index」「多图并存」这类与体积无关的用例白白多传 1.5 MB。
    """
    pixels = os.urandom(width * height * 3)
    buf = BytesIO()
    Image.frombytes("RGB", (width, height), pixels).save(buf, "PNG")
    data = buf.getvalue()
    if min_bytes:
        assert len(data) >= min_bytes, (
            f"素材太小（{len(data)} 字节，要求 ≥ {min_bytes}），验不到真实量级"
        )
    return data


def _attachments(conn, item_id: int) -> list[tuple[str, str, str]]:
    rows = conn.run(
        "select storage_key, mime, role from attachments where item_id = :i",
        i=item_id,
    )
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


# ── 判据 3：端到端 ─────────────────────────────────────────


def test_上传后能在媒体端点读回来(client: TestClient, fresh_db, media_root: Path):
    """**判据 3。** POST → attachments 行 → `GET /api/media/{key}` **200**。

    这条把三段串起来验：写库（key 与 mime 对不对）、写盘（字节在不在）、
    读端点（能不能取回来）。任一段错位都表现为「上传成功但看不到图」。

    ## 为什么这条要 `min_bytes=1 MiB`

    它是整份文件里唯一**必须**用真实量级素材的用例：一张 1.5 MiB 的 PNG 走完
    `rewrite` 之后仍在 2 MiB 目标之内，所以尺寸不被缩、字节不被降档——这正是
    「用户粘一张真实截图」的形态。换成 30 KB 的小图，`UPLOAD_TARGET_BYTES`
    与 `UPLOAD_LONG_SIDE` 这两条口径一次都不会被碰到，端到端就只是「小图能存」。
    """
    body = _photo(min_bytes=1024 * 1024)

    response = client.post(
        UPLOAD_PATH,
        content=body,
        headers={"Content-Type": "image/png"},
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["kind"] == "image"
    assert payload["duplicate"] is False

    conn = connect(fresh_db)
    try:
        rows = _attachments(conn, payload["id"])
        assert len(rows) == 1, f"附件行不对：{rows}"
        key, mime, role = rows[0]
        assert mime == "image/png"
        assert role == "image"
        assert key == payload["mediaKey"]

        primary = conn.run(
            "select primary_media from items where id = :i", i=payload["id"]
        )
        assert int(str(primary[0][0])) == payload["primaryMedia"]
    finally:
        conn.close()

    assert (media_root / key).is_file(), "库里有一行但磁盘上没有文件"

    media = client.get(f"/api/media/{key}")
    assert media.status_code == 200, media.text
    assert media.headers["content-type"].startswith("image/")


def test_上传的图能按image类型筛出来(client: TestClient, fresh_db):
    """`index` 任务的入队是「按类型筛选」的前提（M1-03 设计 §4.4）。

    worker 还没跑过索引，所以这里验的是**入队了**（`jobs` 里有一条 pending 的
    index），而不是搜索结果——搜索层由 `tests/test_qa_search_pg.py` 覆盖。
    """
    response = client.post(
        UPLOAD_PATH, content=_photo(120, 90), headers={"Content-Type": "image/png"}
    )
    item_id = response.json()["id"]

    conn = connect(fresh_db)
    try:
        assert (
            str(conn.run("select kind from items where id = :i", i=item_id)[0][0])
            == "image"
        )
        jobs = conn.run("select step, state from jobs where item_id = :i", i=item_id)
        assert [(str(r[0]), str(r[1])) for r in jobs] == [("index", "pending")]
    finally:
        conn.close()


def test_只入队index_不入队fetch与summarize与ocr(client: TestClient, fresh_db):
    """三条不该入队的理由都能在这里读出来：

    - `fetch` 会让条目带上「抓取失败」（它没有 URL）
    - `summarize` 在没配 AI 时会把它推后 30 分钟，永远停在「待处理」
    - `ocr` 不在 `SUPPORTED_STEPS` 里，会导致 `mark_failed` 并在 3 次后
      显示「处理失败」
    """
    item_id = client.post(
        UPLOAD_PATH, content=_photo(100, 80), headers={"Content-Type": "image/png"}
    ).json()["id"]

    conn = connect(fresh_db)
    try:
        steps = {
            str(r[0])
            for r in conn.run("select step from jobs where item_id = :i", i=item_id)
        }
    finally:
        conn.close()

    assert steps == {"index"}, f"入队了不该入队的步骤：{steps}"


# ── 判据 4：幂等 ───────────────────────────────────────────


def test_同一文件再上传返回200且条目数不变(client: TestClient, fresh_db):
    """判据 4。第二次上传命中已有的活图片条目 → 200 + duplicate，库不变。

    用户最常见的误操作就是连按两次粘贴——这条保证那不会变成两条一样的卡片。

    **不需要 `min_bytes`**：这条验的是 `sha256(重编码后字节)` 的幂等，与文件体积
    无关，用 320×240（约 230 KB）就够，别为了「真实量级」白传 1.5 MB。
    """
    body = _photo(320, 240)
    first = client.post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    )
    assert first.status_code == 201

    conn = connect(fresh_db)
    try:
        before = int(str(conn.run("select count(*) from items")[0][0]))
    finally:
        conn.close()

    second = client.post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    )

    assert second.status_code == 200, second.text
    assert second.json()["duplicate"] is True
    assert second.json()["id"] == first.json()["id"]

    conn = connect(fresh_db)
    try:
        after = int(str(conn.run("select count(*) from items")[0][0]))
    finally:
        conn.close()
    assert after == before, "幂等命中却新增了条目"


def test_不同内容的两张图存成两条条目(client: TestClient, fresh_db):
    first = client.post(
        UPLOAD_PATH, content=_photo(200, 150), headers={"Content-Type": "image/png"}
    )
    second = client.post(
        UPLOAD_PATH, content=_photo(210, 150), headers={"Content-Type": "image/png"}
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert first.json()["mediaKey"] != second.json()["mediaKey"]


# ── 判据 5：EXIF 真的没落盘 ────────────────────────────────


def test_落盘文件里没有EXIF(client: TestClient, fresh_db, media_root: Path):
    """判据 5：**真库 + 真文件一起验一次，防止假编码器掩盖问题。**

    手机照片的 EXIF 里有 GPS。库经 restic 备份到云盘，等于把家庭住址散出去。
    这条与 `test_media_encode_upload.py` 的 EXIF 用例的区别是：那条验单元，
    这条验「穿过整个端点之后，磁盘上那份字节里还有没有」。
    """
    exif = Image.Exif()
    exif[0x8825] = {1: "N", 2: (39.0, 54.0, 27.0)}
    exif[0x0110] = "Pixel 8"
    buf = BytesIO()
    Image.new("RGB", (400, 300), (30, 120, 200)).save(buf, "JPEG", exif=exif)
    body = buf.getvalue()
    assert 0x8825 in Image.open(BytesIO(body)).getexif(), "素材没写进 GPS"

    response = client.post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/jpeg"}
    )

    assert response.status_code == 201, response.text
    key = response.json()["mediaKey"]
    on_disk = (media_root / key).read_bytes()
    assert dict(Image.open(BytesIO(on_disk)).getexif()) == {}, "磁盘上的文件还带 EXIF"


# ── 上传的真实字节口径 ─────────────────────────────────────


def test_上传的是重编码后的字节而不是原始请求体(client: TestClient, media_root: Path):
    """`attachments.sha256` 必须是磁盘上那份字节的指纹。

    若把原始请求体的哈希写进库，同一张图换个客户端（不同的 PNG 编码参数）
    就会算出不同指纹，幂等立刻失效——而两次上传都会「成功」。

    ## 为什么素材要带一段文本块（`tEXt`）

    原版用「随机像素 + 300×200」直接断言 `on_disk != body`，这个差值**靠的是
    Pillow 两次编码的字节恰好不同**（`optimize=True` 与否），属于「大概率成立」
    而不是「必然成立」——真机上万一两次编码产出相同字节，这条就会在平板红一次。
    改写成「请求体里塞一段 `tEXt: Comment=RAW-MARKER`」之后：

    - 重编码一定丢掉这段文本块，所以落盘字节**必然**与请求体不同（有构造性依据）
    - 顺带把「元数据不跟着走」这条隐私口径也验到了

    **不需要 `min_bytes`**：这条的性质是「落盘字节 ≠ 请求体」，与体积无关；
    真实量级由 `test_上传后能在媒体端点读回来` 覆盖（它传 `min_bytes=1 MiB`）。
    """
    from PIL import PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "RAW-MARKER")
    buf = BytesIO()
    Image.frombytes("RGB", (300, 200), os.urandom(300 * 200 * 3)).save(
        buf, "PNG", pnginfo=info
    )
    body = buf.getvalue()
    assert b"RAW-MARKER" in body, "素材没带上文本块，这条用例失去构造性依据"

    response = client.post(
        UPLOAD_PATH, content=body, headers={"Content-Type": "image/png"}
    )

    on_disk = (media_root / response.json()["mediaKey"]).read_bytes()
    assert b"RAW-MARKER" not in on_disk, "请求体里的文本块被原样带到磁盘上了"
    assert on_disk != body, "落盘字节与请求体相同，说明 rewrite 被短路了"
    assert Image.open(BytesIO(on_disk)).size == Image.open(BytesIO(body)).size
    assert hashlib.sha256(on_disk).hexdigest() != hashlib.sha256(body).hexdigest()


# ══════════════════════════════════════════════════════════════
# M1-04：文件族端到端（T05 判据 4~7）
# ══════════════════════════════════════════════════════════════

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _zip_file(names: list[str], payload: bytes = b"") -> bytes:
    """现造一个 zip 容器（docx/xlsx/普通 zip 的差别只在条目名）。"""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as archive:
        for name in names:
            archive.writestr(name, payload)
    return buf.getvalue()


def _fake_pdf(*, size: int = 2 * 1024 * 1024) -> bytes:
    """**约 2 MiB 的 PDF**（T9 判据的量级）。

    内容是 `%PDF-` 头 + 随机字节：本轮不解析 PDF 结构（只读 5 字节魔数），
    而这条要验的是「字节原样落盘 + 能从媒体端点取回来 + mime 正确」，
    与 PDF 是否合法无关。随机字节让它不可压缩、量级接近真实扫描件。
    """
    head = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    body = os.urandom(size - len(head))
    return head + body


def _attachment_row(conn, item_id: int) -> tuple[str, str, str, int, bool, bool]:
    """`(storage_key, mime, role, size_bytes, width_is_null, height_is_null)`。"""
    rows = conn.run(
        "select storage_key, mime, role, size_bytes, width, height "
        "from attachments where item_id = :i",
        i=item_id,
    )
    assert len(rows) == 1, f"附件行数不对：{rows}"
    row = rows[0]
    return (
        str(row[0]),
        str(row[1]),
        str(row[2]),
        int(str(row[3])),
        row[4] is None,
        row[5] is None,
    )


def test_上传PDF后能在媒体端点读回来(client: TestClient, fresh_db, media_root: Path):
    """**M1-04 T05 判据 4 = 技术方案 T9 的勾选项（本轮的交付判据）。**

    POST 一份约 2 MiB 的 PDF →
    ① `attachments` 里 `mime='application/pdf'`、`role='doc'`、`width/height` 为空
    ② `GET /api/media/{key}` **200**、`Content-Type: application/pdf`
    ③ 带 `Content-Disposition: attachment`（浏览器不内联解析我们存的文件）
    ④ 落盘字节与上传字节**逐字节相同**（sha256 双向比对）

    ④ 是本轮唯一能证明「文件不重编码」的断言。图片路径的落盘字节**不等于**
    请求体（要剥 EXIF），而文件路径必须相等——两者的指纹口径不同但都成立，
    这条把文件那一半钉住。
    """
    body = _fake_pdf()

    response = client.post(
        UPLOAD_PATH + "?filename=%E6%8A%A5%E5%91%8A.pdf",
        content=body,
        headers={"Content-Type": PDF_MIME},
    )

    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["kind"] == "file"
    assert payload["primaryMedia"] is None
    assert payload["duplicate"] is False

    conn = connect(fresh_db)
    try:
        key, mime, role, size_bytes, width_null, height_null = _attachment_row(
            conn, payload["id"]
        )
        assert mime == PDF_MIME
        assert role == "doc"
        assert size_bytes == len(body)
        assert width_null and height_null, "文件没有像素尺寸，必须写 null"
        assert key == payload["mediaKey"]

        item = conn.run(
            "select kind, title, primary_media from items where id = :i",
            i=payload["id"],
        )[0]
        assert str(item[0]) == "file"
        assert str(item[1]) == "报告.pdf", "文件的标题必须保留扩展名"
        assert item[2] is None, "文件条目的 primary_media 必须是 null"
    finally:
        conn.close()

    on_disk = (media_root / key).read_bytes()
    assert hashlib.sha256(on_disk).hexdigest() == hashlib.sha256(body).hexdigest(), (
        "落盘字节与上传字节不同——文件路径不该重编码"
    )

    media = client.get(f"/api/media/{key}")
    assert media.status_code == 200, media.text
    assert media.headers["content-type"] == PDF_MIME
    assert media.headers["content-disposition"].startswith("attachment;")
    assert media.headers["x-content-type-options"] == "nosniff"
    assert media.content == body


def test_同一份PDF再上传是200且条目数不变(client: TestClient, fresh_db):
    """T05 判据 5：第二次上传 → 200 duplicate，`count(*) from items` 不变。

    文件路径的幂等比图片更强：指纹对**原始字节**算，所以任何客户端上传同一份
    文件都会算出同一个 sha256（图片路径依赖重编码可复现）。
    """
    body = _fake_pdf()
    first = client.post(UPLOAD_PATH, content=body, headers={"Content-Type": PDF_MIME})
    assert first.status_code == 201, first.text

    conn = connect(fresh_db)
    try:
        before = int(str(conn.run("select count(*) from items")[0][0]))
    finally:
        conn.close()

    second = client.post(UPLOAD_PATH, content=body, headers={"Content-Type": PDF_MIME})

    assert second.status_code == 200, second.text
    assert second.json()["duplicate"] is True
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["kind"] == "file"
    assert second.json()["primaryMedia"] is None

    conn = connect(fresh_db)
    try:
        after = int(str(conn.run("select count(*) from items")[0][0]))
    finally:
        conn.close()
    assert after == before, "幂等命中却新增了条目"


def test_只入队index_文件族也没有别的步骤(client: TestClient, fresh_db):
    """文件条目的 `jobs` 只有一条 `index`（M1-04 设计 §8.3）。

    `fetch` 会让条目带上「抓取失败」（它没有 URL）、`summarize` 会在没配 AI 时
    把它永久推后 30 分钟、`ocr` 不在 `SUPPORTED_STEPS` 里会导致
    `mark_failed` 并在 3 次后显示「处理失败」。
    """
    item_id = client.post(
        UPLOAD_PATH, content=_fake_pdf(size=4096), headers={"Content-Type": PDF_MIME}
    ).json()["id"]

    conn = connect(fresh_db)
    try:
        jobs = conn.run("select step, state from jobs where item_id = :i", i=item_id)
    finally:
        conn.close()

    assert [(str(r[0]), str(r[1])) for r in jobs] == [("index", "pending")]


def test_docx与xlsx落库的mime与扩展名(client: TestClient, fresh_db, media_root: Path):
    """T05 判据 6：真 docx / 真 xlsx（`zipfile` 现造）→ OOXML 的两个全名。

    这条同时验「六个 mime 真的能过 `attachments_mime_allowed` 的 CHECK」：
    OOXML 的两个全名是最长的两个值，若 CHECK 的正则漏了它们，插入会被 PG 拒，
    而本机的假 pool 永远不会发现。
    """
    docx = _zip_file(["[Content_Types].xml", "word/document.xml"], b"<xml/>")
    xlsx = _zip_file(["[Content_Types].xml", "xl/workbook.xml"], b"<xml/>")

    docx_resp = client.post(
        UPLOAD_PATH + "?filename=%E6%8A%A5%E5%91%8A.docx",
        content=docx,
        headers={"Content-Type": "application/octet-stream"},
    )
    xlsx_resp = client.post(
        UPLOAD_PATH + "?filename=%E8%A1%A8%E6%A0%BC.xlsx",
        content=xlsx,
        headers={"Content-Type": "application/octet-stream"},
    )

    assert docx_resp.status_code == 201, docx_resp.text
    assert xlsx_resp.status_code == 201, xlsx_resp.text
    assert docx_resp.json()["mediaKey"].endswith(".docx")
    assert xlsx_resp.json()["mediaKey"].endswith(".xlsx")

    conn = connect(fresh_db)
    try:
        docx_row = _attachment_row(conn, docx_resp.json()["id"])
        xlsx_row = _attachment_row(conn, xlsx_resp.json()["id"])
    finally:
        conn.close()

    assert docx_row[1] == DOCX_MIME
    assert xlsx_row[1] == XLSX_MIME
    assert docx_row[0].endswith(".docx") and xlsx_row[0].endswith(".xlsx")


def test_五十MiB的zip能存下来且哈希一致(client: TestClient, fresh_db, media_root: Path):
    """T05 判据 7：**50 MiB 的 zip 能存下来**，`size_bytes` 与 sha256 都对得上。

    这条验的是「流式写盘没有把文件写坏」：一个 50 MiB 的文件如果 `.part` 与
    `os.replace` 之间出错（或者 `Spool.write` 少写了一块），sha256 必然不等。
    本机验不了——`tmp_path` 的分区行为与平板不同，而且这条要真的写 50 MiB。

    ## 素材为什么是 ZIP_STORED 的单条目

    压缩包会压缩，而我们要的是**文件本身 50 MiB**（验的是写盘量级）。
    单条目也让中央目录很小（远低于 4 MiB 闸门），于是这条只验写盘，
    不会因为条目表太大而 415。
    """
    payload = os.urandom(50 * 1024 * 1024)
    body = _zip_file(["big.bin"], payload)

    response = client.post(
        UPLOAD_PATH + "?filename=big.zip",
        content=body,
        headers={"Content-Type": "application/zip"},
    )

    assert response.status_code == 201, response.text
    assert response.json()["mediaKey"].endswith(".zip")

    on_disk = (media_root / response.json()["mediaKey"]).read_bytes()
    assert len(on_disk) == len(body)
    assert hashlib.sha256(on_disk).hexdigest() == hashlib.sha256(body).hexdigest()

    conn = connect(fresh_db)
    try:
        key, mime, role, size_bytes, width_null, height_null = _attachment_row(
            conn, response.json()["id"]
        )
    finally:
        conn.close()
    assert mime == "application/zip"
    assert role == "doc"
    assert size_bytes == len(body)
    assert width_null and height_null

    media = client.get(f"/api/media/{key}")
    assert media.status_code == 200
    assert media.headers["content-type"] == "application/zip"
