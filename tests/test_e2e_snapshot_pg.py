"""端到端（**真库**）：整页快照从入库到 HTTP 取回、到重抓、到软删的整条链路。

## 本机全 skip

`pytestmark = pytest.mark.pg` + `tests/conftest.py` 的 `pg_cfg`：没有任何
`KB_PG_*` 时 `skip` 并写明原因，**不在用例里 `if` 兜底**。平板上的跑法见文件末。

## 为什么需要这一条

`test_media_snapshot.py` / `test_worker_snapshot.py` / `test_api_snapshot.py`
全部跑在假连接上。假连接验不了三件事，而这三件事恰好是 M2-08 最贵的三条性质：

| 性质 | 为什么假连接验不了 |
|---|---|
| 软删守卫（`join items + deleted_at is null`） | 假连接是「用例说返回什么就返回什么」，它不执行 SQL |
| 条件插入只留一份（`where not exists`） | 同上：假连接不跑谓词 |
| `_LIST_SQL` 的第 15 列与第二个 lateral | 新 SQL 要靠**真 PG 解析**一次；`summaries_by_ids` 还在它上面做了字符串手术 |

一次性脚本验完就过时了：下一个人改动时没有任何东西会红。所以这三条落成用例。

## 与 `tests/test_failure_e2e_pg.py` 同骨架

`fresh_db`（session 级重建 kb_test）→ `conn`（每例 `begin` / `rollback`）→
`_Pool`（把同一条连接借给 worker，worker 的写入与本用例的断言落在同一个事务里）。
**不另发明一套**：两次借还之间不 commit/rollback，结束一起回滚。

## 不用真网络、不用真 HTTP 栈

`extractor` 注入按剧本返回的假实现；下载端点**直接调 handler**并手工构造一个真
`starlette.requests.Request`，而不是起 `TestClient`——`TestClient` 会把 ASGI 应用
跑在另一个线程里，而这条用例的 `conn` 是主线程开的事务，跨线程用一个
pg8000 连接是不必要的风险。直接 `asyncio.run(handler(request))` 走的是**同一份**
`handler`、同一个连接、同一个事务，语义完全一致。

## 平板上的跑法

```
KB_PG_HOST=127.0.0.1 KB_PG_USER=u0_a201 KB_PG_DATABASE=kb_test \
PYTHONPATH=/opt/kb-app /opt/kb-venv/bin/python -m pytest tests/test_e2e_snapshot_pg.py -q
```
"""

from __future__ import annotations

import asyncio
import gzip
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

import pytest
from starlette.requests import Request
from starlette.responses import Response

from kb.api import snapshot as snapshot_api
from kb.extract.normalize import KIND_ARTICLE, ExtractResult, MediaItem
from kb.extract.router import ROUTE_ARTICLE, ExtractOutcome
from kb.media.models import MediaResult, StoredBlob
from kb.store import attachments as attachments_store
from kb.store import items as items_store
from kb.store.db import connect
from kb.store.migrate import discover, migrate
from kb.worker import loop as worker_loop
from kb.worker import steps as worker_steps

pytestmark = pytest.mark.pg

#: 条目标题。`filename*` 的解码断言要用它，所以只用常量一处。
TITLE = "聊聊定价心理学"

#: 写进快照的字节。**故意用 GBK 编码**：本轮的核心承诺是「不解码、原样存」，
#: 用 utf-8 的字节证明不了这一点（两种编码在纯 ASCII 段落上完全一样）。
HTML_V1 = (
    b"<html><head><meta charset=gbk><title>"
    + TITLE.encode("gbk")
    + b"</title></head><body><p>"
    + "正文段落，重复很多次。".encode("gbk") * 60
    + b"</p><p>V1</p></body></html>"
)

#: 重抓时用的**不同**内容。只有它不同，「storage_key 不变」才有信息量。
HTML_V2 = HTML_V1.replace(b"<p>V1</p>", b"<p>V2</p>")

#: 五个响应头的期望值。写成常量而不是散在断言里：一处改了，六处一起红。
EXPECTED_CSP = "sandbox; default-src 'none'"
EXPECTED_CACHE = "private, no-store"


# ══════════════════════════════════════════════════════════════════════
# 夹具（与 `tests/test_failure_e2e_pg.py` 同骨架）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(scope="session")
def fresh_db(pg_cfg):
    """重建 kb_test 并跑一遍迁移。**session 级**：一个 session 只做一次。"""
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


class _Pool:
    """把一条连接包成 worker / 端点认的 pool。

    `run_once` 与 `snapshot_api.download` 都通过 `with pool.connection()` 借连接。
    本用例已经在外层持有一个事务，所以这里把**同一条**连接借出去——两次借还之间
    不 commit/rollback，worker 的写入与本用例的断言落在同一个事务里（结束一起回滚）。
    """

    def __init__(self, conn: object) -> None:
        self._conn = conn

    def connection(self) -> object:
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self._conn

        return _cm()


class _ScriptedExtractor:
    """按剧本返回 `ExtractOutcome`。`calls` 用来断言它真的被调用过。"""

    def __init__(self, outcome: ExtractOutcome) -> None:
        self._outcome = outcome
        self.calls = 0

    async def __call__(self, url: str) -> ExtractOutcome:
        self.calls += 1
        return self._outcome


class _RecordingStage:
    """假媒体阶段。**带 `media_root`**，因为生产路径上 `run_fetch` 就是从它取的。

    这个 `media_root` 字段不是测试的方便，而是被测的机制本身：
    `run_fetch(media_root=None)` 时从 `media_stage.media_root` 取，所以
    `run_once` 那一行不用改就能拿到快照目录。
    """

    def __init__(self, media_root: Path) -> None:
        self.media_root = media_root
        self.runs: list[int] = []

    def run(self, specs: object, *, item_id: int) -> MediaResult:
        self.runs.append(item_id)
        return MediaResult(stored=(), skipped=())


def _ok_outcome(html: bytes, *, title: str = TITLE) -> ExtractOutcome:
    """成功抓取的结果。带一条 `media`：没有 specs 时 `_download_media` 会在
    `media_stage.run` 之前 return，「快照写在媒体阶段之前」就无从断言了。"""
    return ExtractOutcome(
        ok=True,
        route=ROUTE_ARTICLE,
        kind=KIND_ARTICLE,
        data=ExtractResult(
            kind=KIND_ARTICLE,
            title=title,
            content_text="正文段落，重复很多次。" * 5,
            raw_url="https://x.invalid/m208",
            platform="x.invalid",
            media=[
                MediaItem(role="image", url="https://x.invalid/a.jpg", ext="jpg"),
            ],
            html=html,
        ),
    )


def _create(conn, url: str, *, title: str = "一条内容") -> int:
    result = items_store.create_item(
        conn,
        kind="link",
        url=url,
        url_norm=items_store.normalize_url(url),
        title=title,
        source_domain=items_store.host_of(url),
        content_text=None,
        step="fetch",
    )
    return result.id


def _fetch_job_id(conn, item_id: int) -> int:
    rows = conn.run(
        "select id from jobs where item_id = :i and step = 'fetch' order by id limit 1",
        i=item_id,
    )
    assert rows, f"item {item_id} 没有 fetch job"
    return int(str(rows[0][0]))


def _snapshot_rows(conn, item_id: int) -> list[list[object]]:
    """该 item 的全部 `role='snapshot'` 行（`storage_key, mime, size_bytes, created_at`）。"""
    return conn.run(
        "select storage_key, mime, size_bytes, created_at from attachments "
        " where item_id = :i and role = 'snapshot' order by id",
        i=item_id,
    )


def _strip_comments(sql: str) -> str:
    """去掉 `--` 注释行。源码守卫只该看代码，不该被注释里的词绊倒。"""
    return "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    )


def _request(item_id: int) -> Request:
    """手工造一个真 `Request`。只需 `path_params`（handler 只读它）。"""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/api/items/{item_id}/snapshot",
            "headers": [],
            "query_string": b"",
            "path_params": {"item_id": str(item_id)},
        }
    )


def _download(conn, media_root: Path, item_id: int) -> Response:
    """直接调端点 handler：同一份实现、同一个连接、同一个事务、不跨线程。"""
    handler = snapshot_api.download(_Pool(conn), media_root)  # type: ignore[arg-type]
    return asyncio.run(handler(_request(item_id)))


def _seed_snapshot(conn, tmp_path: Path, url: str, html: bytes = HTML_V1) -> int:
    """建条目 → 跑一次 worker → 断言快照真的落了盘与库。返回 item_id。

    每一步都断言：如果连「种一条有快照的条目」都失败，后面 4 条用例的失败信息
    会指向不相干的地方。
    """
    item_id = _create(conn, url)
    stage = _RecordingStage(tmp_path)
    extractor = _ScriptedExtractor(_ok_outcome(html))

    assert worker_loop.run_once(_Pool(conn), extractor, media_stage=stage) is True
    assert extractor.calls == 1, "worker 没领到那条 fetch job"
    assert stage.runs == [item_id], "媒体阶段没被调用（media_root 也就取不到）"

    rows = _snapshot_rows(conn, item_id)
    assert len(rows) == 1, f"快照行数不是 1：{rows}"
    path = tmp_path / str(rows[0][0])
    assert path.is_file(), f"库里那行指向的文件不存在：{path}"
    return item_id


# ══════════════════════════════════════════════════════════════════════
# 1. 入库 → worker 抓取 → 快照落盘落库
# ══════════════════════════════════════════════════════════════════════


def test_入库到抓取_快照落盘落库且字节一致(conn, tmp_path) -> None:
    """真库 + 真磁盘：一行 `role='snapshot'`，`size_bytes` 与**磁盘**大小相等。

    五条断言各自挡一种退化：
    ① 行数与 role —— 挡「写了两行」与「role 拼错被 CHECK 拒后静默跳过」；
    ② `size_bytes == os.stat(...).st_size` —— 挡「记原始大小而不是压缩后」。
       注意断言的是**磁盘上那个文件的实际大小**，不是内存里的 `len(blob.data)`：
       后者在「写盘写了一半」时仍是「正确」的；
    ③ `gzip.decompress(磁盘字节) == 已知字节` —— 逐字节，而且用的是 GBK 页面，
       挡「先 decode 再 encode 回去」这类改动；
    ④ mime —— 挡 CHECK 取值漂移；
    ⑤ `props` 里没有 bytes、没有 `html` 键 —— 挡「快照字节进了 jsonb」。
    """
    item_id = _create(conn, "https://x.invalid/m208-e2e-basic")
    stage = _RecordingStage(tmp_path)
    extractor = _ScriptedExtractor(_ok_outcome(HTML_V1))

    # `run_once` 走的是**生产分派**：media_root 从 media_stage 上取，
    # 不是用例直接传进来的。
    assert worker_loop.run_once(_Pool(conn), extractor, media_stage=stage) is True
    assert extractor.calls == 1
    assert stage.runs == [item_id]

    # ── ① 有且只有一行 role='snapshot' ──────────────────────
    rows = _snapshot_rows(conn, item_id)
    assert len(rows) == 1, f"快照行数不是 1：{rows}"
    storage_key, mime, size_bytes, _created_at = rows[0]

    # 同一 item 不该有别的附件（假 media_stage 什么都没存下来）
    all_rows = conn.run(
        "select role from attachments where item_id = :i order by id", i=item_id
    )
    assert [str(r[0]) for r in all_rows] == ["snapshot"], (
        f"附件里出现了别的 role：{all_rows}"
    )

    # ── ② size_bytes == 磁盘上那个文件的实际大小 ────────────
    path = tmp_path / str(storage_key)
    assert path.is_file(), f"库里那行指向的文件不存在：{path}"
    on_disk = os.stat(path).st_size
    assert int(str(size_bytes)) == on_disk, (
        f"size_bytes={size_bytes} 与磁盘 {on_disk} 不一致（记错口径了）"
    )

    # ── ③ 解压回来逐字节相同 ────────────────────────────────
    assert gzip.decompress(path.read_bytes()) == HTML_V1
    assert HTML_V1 != HTML_V2, "夹具要能区分两版内容"

    # ── ④ mime ─────────────────────────────────────────────
    assert str(mime) == "application/octet-stream"

    # ── ⑤ props 里没有字节也没有 html ───────────────────────
    detail = items_store.get_item(conn, item_id)
    assert detail is not None
    props = detail.props
    assert "html" not in props
    assert not any(isinstance(v, (bytes, bytearray)) for v in props.values())
    assert "snapshotError" not in props, (
        "成功路径没清掉 snapshotError（三态没走空串分支）"
    )
    assert detail.title == TITLE, "标题应来自这次抓取结果"


# ══════════════════════════════════════════════════════════════════════
# 2. HTTP 取回
# ══════════════════════════════════════════════════════════════════════


def test_下载端点_五个头与逐字节内容(conn, tmp_path) -> None:
    """真 `pool` + 真 handler：200、`text/html` 逐字、体逐字节、五个头齐。

    `content-type` 必须**逐字等于** `text/html`：多一个 `; charset=utf-8` 就会
    压过 GBK 页面自己的 `<meta charset>`，一屏乱码。用 `in` 断言会让那种实现
    照样绿（Starlette 的 `media_type="text/html"` 会自动补）。
    """
    item_id = _seed_snapshot(conn, tmp_path, "https://x.invalid/m208-e2e-http")
    storage_key = str(_snapshot_rows(conn, item_id)[0][0])

    response = _download(conn, tmp_path, item_id)

    # ── ① 200 ──────────────────────────────────────────────
    assert response.status_code == 200, response.body

    # ── ② content-type 逐字等于 text/html ──────────────────
    assert response.headers["content-type"] == "text/html"
    assert "charset" not in response.headers["content-type"].lower()

    # ── ③ 体逐字节等于第一步存进去的那份字节 ────────────────
    assert response.body == HTML_V1
    assert response.body != (tmp_path / storage_key).read_bytes(), (
        "返回了磁盘上的 gzip 字节，没解压"
    )

    # ── ④ 五个头齐 ─────────────────────────────────────────
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == EXPECTED_CSP
    assert response.headers["cache-control"] == EXPECTED_CACHE
    assert response.headers["content-length"] == str(len(HTML_V1))

    # ── ⑤ filename* 解码后是「标题.html」────────────────────
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="snapshot-')
    assert "filename*=UTF-8''" in disposition
    extended = disposition.split("filename*=UTF-8''", 1)[1]
    assert unquote(extended) == f"{TITLE}.html", (
        f"下载名不是「{TITLE}.html」：{unquote(extended)!r}"
    )
    # `filename=` 那个槽是常量（只有数字 id），标题一个字符都没进去
    assert f'filename="snapshot-{item_id}.html"' in disposition


# ══════════════════════════════════════════════════════════════════════
# 3. 重抓不替换（一条一份、首次写入后只读）
# ══════════════════════════════════════════════════════════════════════


def test_重抓不替换_行_key_磁盘_下载四者都不变(conn, tmp_path) -> None:
    """同一条 item 用**不同** HTML 再抓一次：四样东西全都不变。

    「一条一份」不是靠 `run_fetch` 里的一句 `if`，而是靠真库上的
    `has_snapshot` 查询 + `add_snapshot` 的 `where not exists`。假连接两条都
    验不了（它只会返回用例编好的答案）。
    """
    item_id = _seed_snapshot(conn, tmp_path, "https://x.invalid/m208-e2e-refetch")

    before = _snapshot_rows(conn, item_id)
    assert len(before) == 1
    key_before = str(before[0][0])
    size_before = int(str(before[0][2]))
    created_before = before[0][3]
    assert isinstance(created_before, datetime)
    disk_before = (tmp_path / key_before).read_bytes()
    body_before = _download(conn, tmp_path, item_id).body
    assert body_before == HTML_V1

    # ── 第二次抓取：同样走生产分派的 `run_fetch`，内容换成 V2 ──
    job_id = _fetch_job_id(conn, item_id)
    worker_steps.run_fetch(
        conn,
        item_id,
        job_id,
        extractor=_ScriptedExtractor(_ok_outcome(HTML_V2)),
        media_stage=_RecordingStage(tmp_path),
    )

    # ── ① 仍然只有一行 ────────────────────────────────────
    after = _snapshot_rows(conn, item_id)
    assert len(after) == 1, f"重抓之后有 {len(after)} 行快照"

    # ── ② storage_key 与 created_at 不变 ──────────────────
    assert str(after[0][0]) == key_before
    assert int(str(after[0][2])) == size_before
    assert after[0][3] == created_before, "created_at 变了说明这一行被删后重插"

    # ── ③ 磁盘字节没变 ────────────────────────────────────
    assert (tmp_path / key_before).read_bytes() == disk_before
    assert gzip.decompress(disk_before) == HTML_V1

    # ── ④ 下载端点返回的仍是第一次那份 ────────────────────
    assert _download(conn, tmp_path, item_id).body == HTML_V1

    # 第二次也没有留下孤儿文件（`has_snapshot` 的唯一用途就是这个）
    leftovers = sorted(p.name for p in tmp_path.rglob("*.gz"))
    assert leftovers == [Path(key_before).name], f"磁盘上多了文件：{leftovers}"


# ══════════════════════════════════════════════════════════════════════
# 4. 软删之后 404
# ══════════════════════════════════════════════════════════════════════


def test_软删之后下载端点404且同形(conn, tmp_path) -> None:
    """软删条目的快照不该还能下载。

    这一条**只能**在真库上验：守卫写在 SQL 里（`join items … deleted_at is null`），
    假连接永远会说「查到了」。文件明明还在磁盘上，但端点必须回同形 404。
    """
    item_id = _seed_snapshot(conn, tmp_path, "https://x.invalid/m208-e2e-delete")
    key = str(_snapshot_rows(conn, item_id)[0][0])
    assert _download(conn, tmp_path, item_id).status_code == 200

    assert (
        items_store.soft_delete(conn, item_id).status
        is items_store.DeleteStatus.DELETED
    )

    response = _download(conn, tmp_path, item_id)

    assert response.status_code == 404
    assert response.body == b"", f"404 带了响应体：{response.body!r}"
    assert response.headers["x-content-type-options"] == "nosniff"
    # 磁盘上的文件还在（软删不删附件，回收站恢复要能用）
    assert (tmp_path / key).is_file(), "软删不该动磁盘"
    # 且响应里不泄露任何路径或 key
    assert key not in response.body.decode("utf-8", "replace")
    assert str(tmp_path) not in response.body.decode("utf-8", "replace")


# ══════════════════════════════════════════════════════════════════════
# 5. `replace_for_item` 不碰快照行（M2-08-05，本条最值得真库验）
# ══════════════════════════════════════════════════════════════════════


def _blob(role: str, storage_key: str, sha256: str, sort_order: int) -> StoredBlob:
    return StoredBlob(
        role=role,
        storage_key=storage_key,
        mime="image/jpeg",
        size_bytes=1024,
        width=640,
        height=480,
        duration_sec=None,
        sha256=sha256,
        sort_order=sort_order,
    )


def test_替换封面不会删掉快照行(conn, tmp_path) -> None:
    """一次 fetch 重跑会 `replace_for_item` 换掉 cover/image —— 快照必须留下。

    为什么这是本轮最值得真库验的一条：`_REPLACE_SQL` 用
    `role = any(:roles)` 过滤，把 `'snapshot'` 加进 `REPLACEABLE_ROLES` 只是改
    一个常量、**没有任何东西会报错**，而后果是「重试一次永久失去最初那一版」。
    纯单测只能断言那个元组，断言不了「这条 SQL 在真 PG 上的实际删除范围」。
    """
    item_id = _seed_snapshot(conn, tmp_path, "https://x.invalid/m208-e2e-replace")
    seeded = _snapshot_rows(conn, item_id)[0]
    snapshot_key = str(seeded[0])
    snapshot_created = seeded[3]
    assert isinstance(snapshot_created, datetime)

    cover_a = _blob("cover", "cd/" + "a" * 32 + ".jpg", "a" * 64, 0)
    cover_b = _blob("cover", "cd/" + "b" * 32 + ".jpg", "b" * 64, 0)

    written = attachments_store.replace_for_item(conn, item_id, [cover_a])
    assert written == 1

    roles = conn.run(
        "select role, storage_key from attachments where item_id = :i order by role",
        i=item_id,
    )
    assert [str(r[0]) for r in roles] == ["cover", "snapshot"]
    assert str(roles[0][1]) == cover_a.storage_key, "cover 没换上去"
    assert str(roles[1][1]) == snapshot_key, "快照行被换了"

    # ── 第二次替换：cover 换成另一张，快照仍然不动 ──────────
    assert attachments_store.replace_for_item(conn, item_id, [cover_b]) == 1

    roles_after = conn.run(
        "select role, storage_key, created_at from attachments "
        " where item_id = :i order by role",
        i=item_id,
    )
    assert [str(r[0]) for r in roles_after] == ["cover", "snapshot"]
    assert str(roles_after[0][1]) == cover_b.storage_key
    assert str(roles_after[1][1]) == snapshot_key
    assert roles_after[1][2] == snapshot_created, (
        "快照行的 created_at 变了：它被删过又重插（这就是 M2-08-05 要挡的坑）"
    )

    # 快照文件与内容都还在（不是只留了行）
    assert gzip.decompress((tmp_path / snapshot_key).read_bytes()) == HTML_V1
    assert _download(conn, tmp_path, item_id).body == HTML_V1


# ══════════════════════════════════════════════════════════════════════
# 6. 列表带出第 15 列（`has_snapshot`）
# ══════════════════════════════════════════════════════════════════════


def test_列表与批量摘要都能带出has_snapshot(conn, tmp_path) -> None:
    """三条：列表入口、批量入口、以及「字符串手术在真 PG 上真的能解析」。

    `summaries_by_ids` 在 `_LIST_SQL` 上做 `.replace("order by i.id desc","")` 与
    `.replace("limit :limit","")` 再包一层 `select * from (…)`。本轮给
    `_LIST_SQL` 加了第二个 `left join lateral` 和第 15 列——**这个手术只有在真 PG
    上 parse 一次才算验过**（解不出来的表现是整条 SQL 语法错，而不是少一列）。
    """
    with_id = _seed_snapshot(conn, tmp_path, "https://x.invalid/m208-e2e-list-with")
    without_id = _create(conn, "https://x.invalid/m208-e2e-list-without")

    # ── ① 列表入口（`pages.home` 调的就是它）────────────────
    summaries = items_store.list_items(conn, limit=50, before_id=None)
    by_id = {item.id: item for item in summaries}
    assert with_id in by_id and without_id in by_id
    assert by_id[with_id].has_snapshot is True
    assert by_id[without_id].has_snapshot is False

    # ── ② 批量入口能解析（新 SQL 的两个 lateral + 15 列）────
    batch = items_store.summaries_by_ids(conn, [with_id, without_id])
    batch_by_id = {item.id: item for item in batch}
    assert set(batch_by_id) == {with_id, without_id}, (
        f"批量查询漏了条目（SQL 大概解析失败或列错位）：{sorted(batch_by_id)}"
    )
    assert batch_by_id[with_id].has_snapshot is True
    assert batch_by_id[without_id].has_snapshot is False

    # ── ③ 两个入口对同一条的结论必须一致 ────────────────────
    for item_id in (with_id, without_id):
        assert by_id[item_id].has_snapshot is batch_by_id[item_id].has_snapshot
        assert by_id[item_id].title == batch_by_id[item_id].title
        assert by_id[item_id].fetch_failed is batch_by_id[item_id].fetch_failed

    # ── ④ 列表 SQL 不取 storage_key（安全性质，真库版复核）──
    # 先剥掉注释行再断言：注释里出现这个词不该让用例红（而代码里出现才是问题）。
    assert "storage_key" not in _strip_comments(items_store._LIST_SQL)  # noqa: SLF001


def test_软删之后列表不再带出它(conn, tmp_path) -> None:
    """软删的条目从列表消失（`where i.deleted_at is null`），回收站里还在。

    与第 4 条互补：那里验下载端点，这里验列表入口。两处用的是**两条不同的
    SQL**（`_SNAPSHOT_FOR_ITEM_SQL` 与 `_LIST_SQL`），各自都要有软删守卫。
    """
    item_id = _seed_snapshot(conn, tmp_path, "https://x.invalid/m208-e2e-list-del")
    assert item_id in [
        i.id for i in items_store.list_items(conn, limit=50, before_id=None)
    ]

    assert (
        items_store.soft_delete(conn, item_id).status
        is items_store.DeleteStatus.DELETED
    )

    assert item_id not in [
        i.id for i in items_store.list_items(conn, limit=50, before_id=None)
    ]
    assert items_store.summaries_by_ids(conn, [item_id]) == []
