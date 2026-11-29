"""上传的存储层：预留 id、单语句写三表、FK 时序、sha256 查重（真库）。

连不上 Postgres 时整组 skip（见 `tests/conftest.py`）。在平板上跑：

```bash
KB_PG_HOST=127.0.0.1 KB_PG_USER=u0_a201 python -m pytest tests/test_store_uploads_pg.py -q
```

## 为什么这一组必须在真库跑

假连接（`tests/test_api_upload.py` 里的 `_FakeConn`）只能验「handler 传了什么
参数、状态码对不对」。它**永远**发现不了下面这几类错：

1. **`items.primary_media` 写成还没插进去的 `attachments.id` 能不能成立**
   ——这是整个上传顺序设计的命门（判据 1）。`primary_media` 是裸 bigint 没有
   外键，而 `attachments.item_id` 的外键由 PG 的 RI 触发器在**语句结束时**
   校验。这条判断成立与否只有真 PG 能回答。
2. `on conflict (item_id, step) where state in ('pending','running')` 需要
   **部分唯一索引** `jobs_pending_uniq` 存在——没有它 PG 报
   `there is no unique or exclusion constraint matching the ON CONFLICT`。
3. `pg_get_serial_sequence` 在 `bigserial` 上是真的能查出序列名。
4. `attachments_mime_allowed` / `attachments_role_allowed` 两个 CHECK 会不会
   把 `image/*` + `role='image'` 的组合拒掉。
5. `attachments_key_uniq` 真的会拦「同一个 key 插两次」（判据 4）。
6. 软删后的条目在 `find_image_by_sha256` 里真的查不到（判据 5）。
7. 迁移 0006 的 `attachments_sha256` 索引真的建出来了、且可重复执行（判据 6）。

判据 1 若红：说明对 RI 触发器时序的判断不成立，按 M1-03 设计 §3.5.1 的**退化
方案 C**（三条语句 + `props.uploadPending` 标记 + 用户重粘）改，
**不许**改成 `soft_delete` + `purge_item` 兜底。
"""

from __future__ import annotations

import pytest

from kb.store import attachments as attachments_store
from kb.store import items as items_store
from kb.store import uploads as uploads_store
from kb.store.db import connect
from kb.store.migrate import discover, migrate

#: 整份文件都要真库。**这个标记不能省**：它让 `-m pg` 能选中本文件。
#:
#: 2026-11-28 在 `tests/test_store_attachments_pg.py` 上踩过一次——只有
#: `pg_cfg` fixture 而没有这个标记，本机能跑（照样 skip）但 `-m pg` 收集不到，
#: 于是在平板上「只跑 pg 用例」会静默漏掉整个文件。
pytestmark = pytest.mark.pg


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
def conn(fresh_db):
    """每个用例一个事务，结束回滚。"""
    c = connect(fresh_db)
    c.run("begin")
    try:
        yield c
    finally:
        c.run("rollback")
        c.close()


def _key(seed: str = "c", ext: str = "png") -> str:
    return "ab/" + seed * 32 + "." + ext


def _insert(
    conn,
    *,
    item_id: int,
    attachment_id: int,
    key: str | None = None,
    mime: str = "image/png",
    size: int = 12345,
    width: int = 640,
    height: int = 480,
    sha: str = "0" * 64,
    title: str = "截图",
    step: str = "index",
) -> None:
    uploads_store.insert_uploaded_image(
        conn,
        item_id=item_id,
        attachment_id=attachment_id,
        storage_key=key or _key(),
        mime=mime,
        size_bytes=size,
        width=width,
        height=height,
        sha256=sha,
        title=title,
        step=step,
    )


def _count(conn, table: str) -> int:
    # 表名只来自本文件的字面量（不是用户输入），所以 f-string 拼接是安全的
    rows = conn.run(f"select count(*) from {table}")
    return int(str(rows[0][0]))


# ── 判据 1：FK 时序（本文件的命门）──────────────────────────


def test_预留id后一条语句写三表且外键不报错(conn):
    """**判据 1。这一条红了整个上传顺序设计就要退回方案 C。**

    `insert into items (... primary_media) values (..., :att_id)` 里的 `att_id`
    此时还不在 `attachments` 表里，而 `attachments.item_id` 又指向同一句里刚插的
    `items` 行。两个方向都「先有鸡还是先有蛋」，PG 能接受全靠两点：

    1. `items.primary_media` 是**裸 bigint 没有外键**（`0001_schema.sql`）
    2. `attachments.item_id` 的外键由 RI 触发器在**语句结束时**校验，
       触发器用新快照，所以它能看见同一句插入的 `items` 行

    这条用例不抛异常 = 两点都成立。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=item_id, attachment_id=attachment_id)

    assert _count(conn, "items") == 1
    assert _count(conn, "attachments") == 1
    assert _count(conn, "jobs") == 1


# ── 判据 2：预留 id 不插行 ─────────────────────────────────


def test_reserve_ids连续两次拿到不同编号(conn):
    first = uploads_store.reserve_ids(conn)
    second = uploads_store.reserve_ids(conn)

    assert first[0] != second[0], "items.id 撞了"
    assert first[1] != second[1], "attachments.id 撞了"
    assert first[0] < second[0], "nextval 该单调递增"


def test_reserve_ids不插入任何行(conn):
    """**这是「先算 key、再写盘、最后插行」能成立的全部前提。**

    如果 `reserve_ids` 顺手插了一行，那「写盘失败时留下的是孤儿文件而不是
    空卡片」这条就不成立了——用户会看到一条标题空、没有图的卡片。
    """
    before_items = _count(conn, "items")
    before_atts = _count(conn, "attachments")
    before_jobs = _count(conn, "jobs")

    uploads_store.reserve_ids(conn)

    assert _count(conn, "items") == before_items
    assert _count(conn, "attachments") == before_atts
    assert _count(conn, "jobs") == before_jobs


def test_reserve_ids返回的编号还没被用过(conn):
    """预留的编号必须真的没被用过，否则 INSERT 会撞主键。"""
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    assert conn.run("select 1 from items where id = :i", i=item_id) == []
    assert conn.run("select 1 from attachments where id = :i", i=attachment_id) == []


# ── 判据 3：三个字段的口径 ─────────────────────────────────


def test_jobs里是pending的index任务(conn):
    """上传只入队 `index`（M1-03 设计 §4.4）。

    入队 `fetch` 会让条目带上「抓取失败」（它没有 URL 可抓）；入队 `summarize`
    会在没配 AI 时把它永久推后 30 分钟；入队 `ocr` 会走
    `mark_failed("步骤 ocr 尚未实现")` 并在 3 次后显示「处理失败」。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=item_id, attachment_id=attachment_id)

    rows = conn.run("select step, state from jobs where item_id = :i", i=item_id)
    assert [(str(r[0]), str(r[1])) for r in rows] == [("index", "pending")]


def test_primary_media等于附件id(conn):
    """`items.primary_media` 在插入 `items` 的同一条语句里就写好，
    不经过第二次 `update`（M1-03 设计 §9）。

    语义是「这条内容用来做展示图的那张附件」——图片条目没有 `role='cover'`，
    展示图就是这张 `role='image'`。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=item_id, attachment_id=attachment_id)

    rows = conn.run("select primary_media from items where id = :i", i=item_id)
    assert int(str(rows[0][0])) == attachment_id


def test_items的kind与url口径(conn):
    """`kind='image'`（`item_kinds` 的内置预设值之一）、`url`/`url_norm` 为 null。

    `url_norm` 为 null 意味着永远不会触发 `items_url_norm_uniq`
    （那条是 `where url_norm is not null` 的部分索引），所以同一张图存两次
    不会在条目层撞唯一约束。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=item_id, attachment_id=attachment_id, title="微信截图")

    row = conn.run(
        "select kind, url, url_norm, title, source_domain, content_text "
        "from items where id = :i",
        i=item_id,
    )[0]
    assert str(row[0]) == "image"
    assert row[1] is None
    assert row[2] is None
    assert str(row[3]) == "微信截图"
    assert str(row[4]) == ""
    assert row[5] is None


def test_附件的role与mime与尺寸写入并被读回(conn):
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(
        conn,
        item_id=item_id,
        attachment_id=attachment_id,
        key=_key("d", "webp"),
        mime="image/webp",
        size=2048,
        width=3200,
        height=1800,
        sha="a" * 64,
    )

    row = conn.run(
        "select role, storage_key, mime, size_bytes, width, height, duration_sec, "
        "sha256, sort_order from attachments where item_id = :i",
        i=item_id,
    )[0]
    assert str(row[0]) == "image"
    assert str(row[1]) == _key("d", "webp")
    assert str(row[2]) == "image/webp"
    assert int(str(row[3])) == 2048
    assert (int(str(row[4])), int(str(row[5]))) == (3200, 1800)
    assert row[6] is None, "不下视频"
    assert str(row[7]) == "a" * 64
    assert int(str(row[8])) == 0


def test_标题为空也能写进去(conn):
    """粘贴截图不带文件名（剪贴板里的 `File.name` 是 `image.png` 这类占位名，
    写进标题等于每条都叫同一个名字）。空标题合法：`items.title not null default ''`。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=item_id, attachment_id=attachment_id, title="")

    row = conn.run("select title from items where id = :i", i=item_id)[0]
    assert str(row[0]) == ""


# ── 判据 4：key 唯一性仍在生效 ─────────────────────────────


def test_同一个key插第二次被唯一索引拒绝(conn):
    """`attachments_key_uniq` 是 `storage_key` 上的全局唯一索引。

    这条证明 `insert_uploaded_image` 没有偷偷写 `on conflict do nothing`
    ——写了的话「第二个条目静默失去图」这类故障排查起来极慢。
    """
    import pg8000.exceptions

    first_item, first_att = uploads_store.reserve_ids(conn)
    _insert(conn, item_id=first_item, attachment_id=first_att, key=_key("e"))

    second_item, second_att = uploads_store.reserve_ids(conn)
    conn.run("savepoint sp")
    with pytest.raises(pg8000.exceptions.DatabaseError):
        _insert(conn, item_id=second_item, attachment_id=second_att, key=_key("e"))
    conn.run("rollback to savepoint sp")


def test_不同key可以共存(conn):
    """同一份内容在两条条目上派生不同 key（key 里混了 item_id），两者都能存。

    磁盘上因此可能有两份同样的字节——R8 §0.3 刻意接受的代价，换掉的是整个
    「跨 item 删除竞态」问题类别。
    """
    first_item, first_att = uploads_store.reserve_ids(conn)
    second_item, second_att = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=first_item, attachment_id=first_att, key=_key("1"))
    _insert(conn, item_id=second_item, attachment_id=second_att, key=_key("2"))

    assert _count(conn, "attachments") == 2


# ── 判据 5：sha256 查重 ────────────────────────────────────


def test_find_image_by_sha256命中活条目(conn):
    item_id, attachment_id = uploads_store.reserve_ids(conn)
    _insert(conn, item_id=item_id, attachment_id=attachment_id, sha="b" * 64)

    assert attachments_store.find_image_by_sha256(conn, "b" * 64) == item_id


def test_find_image_by_sha256查不到返回None(conn):
    assert attachments_store.find_image_by_sha256(conn, "f" * 64) is None


def test_软删之后查不到(conn):
    """**判据 5 的关键一半。**

    软删（M4-03）只 `update items set deleted_at = now()`，`attachments` 行原样
    保留。所以「命中一条已删的条目」是常态而非边界情况。

    处理是**不命中、存成新条目**：软删的语义是「我不想看到它」，把它当成
    「已存在」会让一次粘贴变成静默失败（界面回「已存过 id=37」，可列表里没有 37，
    它在回收站里、标题是空的）。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)
    _insert(conn, item_id=item_id, attachment_id=attachment_id, sha="c" * 64)
    assert attachments_store.find_image_by_sha256(conn, "c" * 64) == item_id

    items_store.soft_delete(conn, item_id)

    assert attachments_store.find_image_by_sha256(conn, "c" * 64) is None
    # 附件行必须还在：回收站恢复要能恢复出完整内容，包括图
    assert conn.run("select 1 from attachments where item_id = :i", i=item_id), (
        "软删把附件行也删了，回收站恢复不回来"
    )


def test_视频封面的同字节内容不会被当成本图(conn):
    """**判据 5 的另一半，最容易漏。**

    `role='cover'` 的视频封面若与用户上传的图字节相同，不加 `role`/`kind`
    条件时查询会返回那条**视频**条目——用户粘一张图，界面回「已存过，id=37」，
    点进去是一段视频。字节相同不代表语义相同，而幂等的承诺是「同一条内容」。
    """
    video_item = conn.run(
        "insert into items (kind, title) values ('video', '一段视频') returning id"
    )[0][0]
    conn.run(
        "insert into attachments (item_id, role, storage_key, mime, sha256) "
        "values (:i, 'cover', :k, 'image/jpeg', :s)",
        i=video_item,
        k=_key("9", "jpg"),
        s="d" * 64,
    )

    assert attachments_store.find_image_by_sha256(conn, "d" * 64) is None, (
        "查重命中了视频封面"
    )


def test_非image角色的附件即使kind是image也查不到(conn):
    """`role` 与 `kind` 两个条件都要有：这张图被存成了 `snapshot`（抽帧）时，
    它不是「用户上传的那张图」，不该被当成已存在。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)
    _insert(conn, item_id=item_id, attachment_id=attachment_id, sha="e" * 64)
    # 把 role 改成 snapshot，模拟「同一份字节被别的流程用掉」
    conn.run("update attachments set role = 'snapshot' where id = :i", i=attachment_id)

    assert attachments_store.find_image_by_sha256(conn, "e" * 64) is None


def test_同一份内容出现在多条条目上时返回最新的(conn):
    """跨条目不合并（设计 §5.2），所以同一 sha256 可能有多行。

    取 `a.id desc` 的第一条：用户最可能刚存过它。
    """
    first_item, first_att = uploads_store.reserve_ids(conn)
    _insert(
        conn, item_id=first_item, attachment_id=first_att, key=_key("3"), sha="2" * 64
    )
    second_item, second_att = uploads_store.reserve_ids(conn)
    _insert(
        conn, item_id=second_item, attachment_id=second_att, key=_key("4"), sha="2" * 64
    )

    assert attachments_store.find_image_by_sha256(conn, "2" * 64) == second_item


# ── 判据 6：迁移可重复执行 + 索引真的建出来 ─────────────────


def test_attachments_sha256索引存在(conn):
    """没有这条索引时每次上传全表扫 attachments（10 万行量级）。

    用例查的是**索引真的建出来了**，不是「SQL 文件里有 create index」——
    后者在「迁移文件写对了但没人跑」时照样绿。
    """
    rows = conn.run(
        "select indexname from pg_indexes "
        "where tablename = 'attachments' and indexname = 'attachments_sha256'"
    )
    assert rows, "0006 迁移的索引没建出来"


def test_迁移可重复执行(conn):
    """`migrate` 再跑一次必须「应用 0 个」。

    迁移器按版本号跳过已应用的；0006 的 DDL 带 `if not exists`，所以即使
    版本表丢了也能原地重建。
    """
    applied = migrate(conn, discover())
    assert applied == [], f"重跑迁移应用了 {applied}，说明版本记录或 DDL 有问题"


# ── 写库失败的形态（不再静默）──────────────────────────────


def test_写库语句的返回值必须与预留的item_id一致(conn):
    """**防「回 201 但库里没有这条」**。

    `insert_uploaded_image` 会自检返回的 `item_id`。这条用例验的是正常路径
    的自检不会误报（真库的返回形状是 `[[item_id, att_id]]`）。
    """
    item_id, attachment_id = uploads_store.reserve_ids(conn)

    _insert(conn, item_id=item_id, attachment_id=attachment_id)

    rows = conn.run("select id from items where id = :i", i=item_id)
    assert len(rows) == 1
