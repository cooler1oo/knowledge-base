"""真库：`ItemSummary` 带出 `fetch_failed` / `fetch_error`。M2-10 T02 判据 1–7。

## 为什么单独一个文件而不是塞进 `test_items_pg.py`

`test_items_pg.py` 的 `fresh_db` 是 session 级 fixture，塞进去会与它共享那个
「重建过的 kb_test」。本轮这两条判据验的是**列语义**（两个新字段在四种 jobs
形状下各是什么），与本文件自己的 fixture 更贴近；分文件也让「哪一组只有真库
能验」在 `-ra` 输出里一眼看得出。

## 本机全 skip

`fresh_db` 是 **session 级**（一个 session 只 drop/create 一次），函数级用事务
回滚隔离。上一轮踩过「fixture 作用域错配」的坑，这里照 `test_items_pg.py` 的
写法抄。
"""

from __future__ import annotations

import pytest

from kb.store import items as items_store
from kb.store.db import connect
from kb.store.migrate import discover, migrate

pytestmark = pytest.mark.pg


@pytest.fixture(scope="session")
def fresh_db(pg_cfg):
    """重建 kb_test 并跑一遍迁移。**session 级**。"""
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


def _create(conn, url: str) -> int:
    result = items_store.create_item(
        conn,
        kind="link",
        url=url,
        url_norm=items_store.normalize_url(url),
        title="一条内容",
        source_domain=items_store.host_of(url),
        content_text=None,
        step="fetch",
    )
    return result.id


def _one(conn, item_id: int) -> items_store.ItemSummary:
    listed = items_store.list_items(conn, limit=100, before_id=None)
    match = [item for item in listed if item.id == item_id]
    assert len(match) == 1, f"列表里找不到 id={item_id}"
    return match[0]


def _fail_fetch(conn, item_id: int, error: str | None) -> None:
    conn.run(
        "update jobs set state = 'failed', attempts = 3, error = :e "
        "where item_id = :i and step = 'fetch'",
        i=item_id,
        e=error,
    )


# ── 判据 1：failed 的 fetch 任务带出原因 ────────────────────


def test_失败的fetch任务带出原因(conn) -> None:
    """判据 1。这是本轮真正的缺口：`/api/items/{id}` 早就有原因，
    但**列表行拿不到**——`ItemSummary` 不带它，界面只能显示一个红徽标。"""
    item_id = _create(conn, "https://x.invalid/one")
    _fail_fetch(conn, item_id, "HTTP 404，页面没拿到（已保留链接）")

    item = _one(conn, item_id)
    assert item.fetch_failed is True
    assert item.fetch_error == "HTTP 404，页面没拿到（已保留链接）"
    assert item.status == items_store.FAILED


# ── 判据 2：摘要失败不给原因句（PRD §6 边界）────────────────


def test_摘要失败不带抓取失败原因(conn) -> None:
    """判据 2。**PRD §6 写死的边界**：`summarize` / `tag` / `index` 失败而显示
    「失败」的条目，本轮「长得跟今天完全一样」，不许出现原因句。

    这一条是「两列」而不是「一列」的直接理由之一：一条 `step='summarize'`
    的 failed 任务会让 `jobs` 里有 failed 行，但**没有** `step='fetch'` 的
    failed 行，所以 `fetch_failed` 必须是 `false`。
    """
    item_id = _create(conn, "https://x.invalid/two")
    conn.run("update jobs set state = 'done' where item_id = :i", i=item_id)
    conn.run(
        "insert into jobs (item_id, step, state, error) "
        "values (:i, 'summarize', 'failed', 'AI 调用失败')",
        i=item_id,
    )

    item = _one(conn, item_id)
    assert item.status == items_store.FAILED, "徽标仍然是「失败」（PRD §4.6 不改）"
    assert item.fetch_failed is False
    assert item.fetch_error is None


# ── 判据 3：error 为 NULL 时 fetch_failed 仍为 True（两列的理由）──


def test_fetch失败但error为空时仍算抓取失败(conn) -> None:
    """判据 3。**设计 §2.2 的核心情形。**

    两种真实情形在 SQL 里都得到 NULL，聚合函数把它们抹平了：

    | 真实情形 | `(array_agg(error) filter (…))[1]` |
    |---|---|
    | 没有任何 failed 的 fetch job | NULL |
    | 有，但那一行 `error` 本身是 NULL | NULL |

    若只用 `fetch_error` 一列判「有没有抓取失败」，第二种会被漏掉——而
    PRD §6 的判据是「**只有存在 `step='failed'` 且 `step='fetch'` 的任务时**，
    才渲染原因句与按钮」，它要求区分这两种。所以要多一列布尔。
    """
    item_id = _create(conn, "https://x.invalid/three")
    _fail_fetch(conn, item_id, None)

    item = _one(conn, item_id)
    assert item.fetch_failed is True, "布尔列必须为真——列值得不到这个信息"
    assert item.fetch_error is None


# ── 判据 4：正常条目两个字段都是假/空 ───────────────────────


def test_正常完成条目的两个新字段是假与空(conn) -> None:
    """判据 4。绝大多数条目走这条路（20 条里 19 条没有抓取失败）。

    它们只多算两个 `filter` 谓词，与既有那四个 `count(*) filter` 在**同一遍
    扫描**里算完，不产生额外扫描、往返或内存申请。
    """
    item_id = _create(conn, "https://x.invalid/four")
    conn.run("update jobs set state = 'done' where item_id = :i", i=item_id)

    item = _one(conn, item_id)
    assert item.fetch_failed is False
    assert item.fetch_error is None
    assert item.status == items_store.DONE


# ── 判据 5：两条 fetch job 时取 id 最大的那条 ────────────────


def test_两条fetch任务时取id最大的那条原因(conn) -> None:
    """判据 5。`order by id desc` 取第一条 = 最新那条。

    为什么必须是最新：一条内容重试过一次，用户该看到的是**这一轮**的原因。
    显示上一轮的串会让他以为「重试没有生效」——而实际上重试生效了，
    只是这一轮换了个原因（`net` 变成 `gone` 时他就是靠读这句话知道该删了）。
    """
    item_id = _create(conn, "https://x.invalid/five")
    _fail_fetch(conn, item_id, "抓取超时（连接 5s / 读 20s / 总 30s）")
    # 第二条 fetch job：`jobs_pending_uniq` 只约束 pending/running，
    # 两条都 failed 是允许的（历史行不会被删）。
    conn.run(
        "insert into jobs (item_id, step, state, attempts, error) "
        "values (:i, 'fetch', 'failed', 3, :e)",
        i=item_id,
        e="HTTP 404，页面没拿到（已保留链接）",
    )

    item = _one(conn, item_id)
    assert item.fetch_error == "HTTP 404，页面没拿到（已保留链接）", (
        "取到了较旧那条——用户会以为重试没生效"
    )
    assert item.fetch_failed is True


def test_failed与pending并存时仍算抓取失败(conn) -> None:
    """判据 5 的另一半：`fetch_failed` 是「存在 failed 的 fetch 任务」，
    与是否还有 pending 的同步骤任务无关。

    这种形状出现在「用户刚点了重试，但库里旧的 failed 行还在」——
    界面上那条已经变「待处理」，下一页刷新时 `fetch_failed` 才转假。
    本轮的实现是**原地改那一行**（不插入），所以真实库里不会出现这个形状；
    这条用例守的是「将来若改成插入新行，聚合判据仍然正确」。
    """
    item_id = _create(conn, "https://x.invalid/six")
    _fail_fetch(conn, item_id, "HTTP 503，页面没拿到（已保留链接）")
    _fail_fetch(conn, item_id, "HTTP 503，页面没拿到（已保留链接）")
    conn.run(
        "insert into jobs (item_id, step, state) values (:i, 'fetch', 'pending')",
        i=item_id,
    )

    item = _one(conn, item_id)
    assert item.fetch_failed is True
    assert item.fetch_error == "HTTP 503，页面没拿到（已保留链接）"


# ── 判据 6：`summaries_by_ids` 同样受益 ─────────────────────


def test_summaries_by_ids也带出两个新字段(conn) -> None:
    """判据 6。它套的是**同一个** `_LIST_SQL`（掏空 order by / limit 后包一层
    `select * from (…) sub`），所以这一改是两处同时受益：
    `/api/search` 的 20 条命中也会带上失败原因。

    这条用例存在的理由：`summaries_by_ids` 里对 `_LIST_SQL` 做了两次字符串
    替换（去 `order by`、去 `limit`），若将来有人改了 `_LIST_SQL` 的形态而让
    替换失效，这一条会红。
    """
    item_id = _create(conn, "https://x.invalid/seven")
    _fail_fetch(
        conn, item_id, "正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）"
    )

    found = items_store.summaries_by_ids(conn, [item_id])
    assert len(found) == 1
    assert found[0].fetch_failed is True
    assert found[0].fetch_error == (
        "正文过短（37 字符 < 200），可能是验证页或空壳页（已保留链接）"
    )


# ── 判据 7：软删的仍被过滤（回归守卫）──────────────────────────


def test_软删的条目仍然不进列表(conn) -> None:
    """判据 7。`where i.deleted_at is null` 未变——加两个聚合表达式不该动它。

    软删后那条从列表消失是 M4-03 已真机验过的行为；本轮改了同一个 SQL，
    所以要有这一条回归守卫。
    """
    keep = _create(conn, "https://x.invalid/keep")
    gone = _create(conn, "https://x.invalid/gone")
    _fail_fetch(conn, gone, "HTTP 404，页面没拿到（已保留链接）")
    conn.run("update items set deleted_at = now() where id = :i", i=gone)

    listed = items_store.list_items(conn, limit=100, before_id=None)
    ids = [item.id for item in listed]
    assert keep in ids
    assert gone not in ids


def test_游标翻页也带出两个新字段(conn) -> None:
    """判据 1 的翻页变体：`list_items(before_id=…)` 那条 SQL 是
    `_LIST_SQL` 的 `where` 替换版，列数必须一致——否则第二页会 `IndexError`。"""
    first = _create(conn, "https://x.invalid/p1")
    second = _create(conn, "https://x.invalid/p2")
    _fail_fetch(conn, second, "HTTP 410，页面没拿到（已保留链接）")

    page = items_store.list_items(conn, limit=10, before_id=first + 1)
    assert [item.id for item in page] == [first]
    assert page[0].fetch_failed is False
