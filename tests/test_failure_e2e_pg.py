"""端到端：一条 404 链接从入库到重试成功的整条链路。M2-10 T05 判据 13（R9）。

## 本机全 skip（需要真库）

## 这一条与前面几组的分工

| 组 | 覆盖 |
|---|---|
| `test_failure_classify.py` | 分类器（喂字符串） |
| `test_failure_sources.py` | 模板防退化（扫源码） |
| `test_store_items_failure_pg.py` | 列表带出两个字段（真库） |
| `test_jobs_retry_pg.py` | `retry_fetch` 的四个结局（真库） |
| `test_api_retry.py` | HTTP 契约（假 pool） |
| `test_pages_failure.py` | 渲染与 JS（纯单测） |
| **本文件** | **它们串起来还成立吗** |

只有这一条能证明「worker 判死 → 列表带出原因 → 分类对 → 渲染对 → 重试 →
重新排队 → 抓到 → 原因消失」这条链上没有任何一环把上一环的产物丢掉。

## 不用真网络

`extractor` 注入一个按剧本返回的假实现（与 `tests/test_worker_fetch_*.py`
同一手法）：真网络抓不出稳定的 404，而本文件要验的是**链路**，不是抓取。
真网络那一半在 R9 的真机判据里（设计 §10.3）。
"""

from __future__ import annotations

import pytest

from kb.api import pages
from kb.store import items as items_store
from kb.store import jobs as jobs_store
from kb.store.db import connect
from kb.store.migrate import discover, migrate
from kb.worker import loop as worker_loop

pytestmark = pytest.mark.pg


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
    """把一条连接包成 `run_once` 认的 pool。

    `run_once` 每次 `with pool.connection()` 借一条连接；本用例已经在外层持有一个
    事务，所以这里把**同一条**连接借出去——两次借还之间不 commit/rollback，
    worker 的写入与本用例的断言落在同一个事务里（结束一起回滚）。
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
    """按剧本返回 `ExtractOutcome`。每次取一条；用完之后重复最后一条。

    `fail` / `succeed` 两种剧本各一个实例：本用例要在同一条内容上先失败、
    手动重试后成功。
    """

    def __init__(self, outcome: object) -> None:
        self._outcome = outcome
        self.calls = 0

    async def __call__(self, url: str) -> object:
        self.calls += 1
        return self._outcome


def _failed_outcome(error: str):
    from kb.extract.normalize import KIND_LINK
    from kb.extract.router import ROUTE_ARTICLE, ExtractOutcome

    return ExtractOutcome(ok=False, route=ROUTE_ARTICLE, kind=KIND_LINK, error=error)


def _ok_outcome():
    from kb.extract.normalize import KIND_ARTICLE, ExtractResult
    from kb.extract.router import ROUTE_ARTICLE, ExtractOutcome

    return ExtractOutcome(
        ok=True,
        route=ROUTE_ARTICLE,
        kind=KIND_ARTICLE,
        data=ExtractResult(
            kind=KIND_ARTICLE,
            title="重试之后抓到了",
            content_text="字" * 400,
            raw_url="https://x.invalid/e2e",
            platform="x.invalid",
        ),
    )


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


def _home_row(conn, item_id: int) -> str:
    """按 `app.py::home` 的做法取 20 条并渲染，从中挑出那一条的行。"""
    recent = items_store.list_items(conn, limit=20, before_id=None)
    match = [item for item in recent if item.id == item_id]
    assert len(match) == 1, f"列表里找不到 id={item_id}"
    return pages._item_row(match[0])  # noqa: SLF001


def _fail_until_dead(conn, extractor: object) -> None:
    """让 worker 把那一条 fetch 跑到判死（三次 `mark_failed`）。

    不真的等退避：`run_after` 会被推到 1/2 分钟后，所以每轮之间手工把它拨回
    `now()`。拨回是**用例**的动作，不改产品代码——真实退化时间在真机 R9 里验。
    """
    pool = _Pool(conn)
    for _ in range(jobs_store.MAX_ATTEMPTS):
        assert worker_loop.run_once(pool, extractor) is True
        conn.run("update jobs set run_after = now() where state = 'pending'")


def test_404全链路_判死_渲染_重试_抓成功(conn) -> None:
    """判据 13（R9）的核心断言，一次跑完。

    1. 一条必然 404 的链接
    2. worker 判死（三次退避后 `state='failed'`）
    3. 首页出现「对方网站上这条已经没有了」+「删掉」，**不出现**原始串
    4. `props.fetchError` 有值（后端存什么不变）
    5. 手动重试 → 回到 `pending`
    6. 再跑一次 worker（这次成功）→ `status` 变 `done`
    7. **`props.fetchError` 这个键不存在**（`apply_extract(ok=True)` 会删它）
    8. 首页那一行不再有任何失败块
    """
    error = "HTTP 404，页面没拿到（已保留链接）"
    item_id = _create(conn, "https://x.invalid/e2e-404")

    # ── ①② worker 判死 ──────────────────────────────────────
    failing = _ScriptedExtractor(_failed_outcome(error))
    _fail_until_dead(conn, failing)
    assert failing.calls == jobs_store.MAX_ATTEMPTS

    job = conn.run(
        "select state, attempts, error from jobs where item_id = :i and step = 'fetch'",
        i=item_id,
    )[0]
    assert str(job[0]) == "failed"
    assert int(job[1]) == jobs_store.MAX_ATTEMPTS, (
        "这同时钉住设计 §6.2 的前提：fetch 判死只经 mark_failed"
    )
    assert str(job[2]) == error

    # ── ③ 首页渲染 ─────────────────────────────────────────
    row = _home_row(conn, item_id)
    assert "对方网站上这条已经没有了" in row
    assert "这条不用再试了" in row
    assert 'data-kb-action="delete"' in row
    # 原始串一个字都不进 HTML（PRD §7 M2-10-06）
    assert "HTTP" not in row
    assert "404" not in row
    assert error not in row

    # ── ④ 后端存的东西不变 ─────────────────────────────────
    detail = items_store.get_item(conn, item_id)
    assert detail is not None
    assert detail.props.get("fetchError") == error, (
        "`apply_extract` 往 props.fetchError 写什么本轮不改（PRD §8 末行）"
    )

    # ── ⑤ 手动重试 ─────────────────────────────────────────
    result = jobs_store.retry_fetch(conn, item_id)
    assert result.status is jobs_store.RetryStatus.RETRIED
    after_retry = conn.run(
        "select state, attempts, error from jobs where item_id = :i and step = 'fetch'",
        i=item_id,
    )[0]
    assert str(after_retry[0]) == "pending"
    assert int(after_retry[1]) == 0
    assert after_retry[2] is None, "新的一轮没有错误可说"

    # 重试之后那一行不再是「抓取失败」——徽标变「待处理」，失败块消失
    row_after = _home_row(conn, item_id)
    assert "kb-fail" not in row_after
    assert ">待处理<" in row_after

    # ── ⑥ 再跑一次 worker（这次成功）─────────────────────────
    succeeding = _ScriptedExtractor(_ok_outcome())
    assert worker_loop.run_once(_Pool(conn), succeeding) is True
    assert succeeding.calls == 1

    fetch_job = conn.run(
        "select state from jobs where item_id = :i and step = 'fetch'", i=item_id
    )[0]
    assert str(fetch_job[0]) == "done"

    # ── ⑦ fetchError 键被删掉 ──────────────────────────────
    detail_after = items_store.get_item(conn, item_id)
    assert detail_after is not None
    assert "fetchError" not in detail_after.props, (
        "`apply_extract(ok=True)` 会 `props - 'fetchError'`；留着会让重试成功后"
        "界面永远显示「处理失败」"
    )
    assert detail_after.title == "重试之后抓到了"

    # ── ⑧ 首页那一行彻底干净 ────────────────────────────────
    final_row = _home_row(conn, item_id)
    assert "kb-fail" not in final_row
    assert "对方网站上这条已经没有了" not in final_row


def test_重试后仍是404_原因句仍然是同一句(conn) -> None:
    """第二次失败后走的还是同一套界面（PRD §4.4）。

    **不额外弹窗、不做 toast**：同一个界面元素重复出现，本身就是「又试了一轮
    还是不行」。用户真正的判断依据是原因句有没有变。
    """
    item_id = _create(conn, "https://x.invalid/e2e-twice")
    failing = _ScriptedExtractor(_failed_outcome("HTTP 404，页面没拿到（已保留链接）"))
    _fail_until_dead(conn, failing)

    assert (
        jobs_store.retry_fetch(conn, item_id).status is jobs_store.RetryStatus.RETRIED
    )
    _fail_until_dead(conn, failing)

    row = _home_row(conn, item_id)
    assert "对方网站上这条已经没有了" in row
    assert "这条不用再试了" in row
    assert 'data-kb-action="delete"' in row


def test_重试后换成网络原因_界面换一套动作(conn) -> None:
    """同一个条目第二次失败的原因变了 → 界面跟着换（这正是用户要的信息）。

    `net` 给重试、`gone` 给删掉——用户靠读这句话知道该不该继续点。
    """
    item_id = _create(conn, "https://x.invalid/e2e-switch")
    _fail_until_dead(
        conn, _ScriptedExtractor(_failed_outcome("HTTP 404，页面没拿到（已保留链接）"))
    )
    assert "这条不用再试了" in _home_row(conn, item_id)

    jobs_store.retry_fetch(conn, item_id)
    _fail_until_dead(
        conn,
        _ScriptedExtractor(_failed_outcome("抓取超时（连接 5s / 读 20s / 总 30s）")),
    )

    row = _home_row(conn, item_id)
    assert "没能连上对方网站（网络不通或太慢）" in row
    assert 'data-kb-action="retry"' in row
    assert "这条不用再试了" not in row


def test_删除之后那一行从列表消失(conn) -> None:
    """判据 13 的删除分支（真机 R6 的一半）。

    「删掉后列表少一条」不需要新代码：软删写 `deleted_at`，`_LIST_SQL` 的
    `where i.deleted_at is null` 过滤掉它。这条用例把那个「不需要新代码」的
    结论验一次。
    """
    item_id = _create(conn, "https://x.invalid/e2e-delete")
    _fail_until_dead(
        conn, _ScriptedExtractor(_failed_outcome("HTTP 404，页面没拿到（已保留链接）"))
    )

    assert (
        items_store.soft_delete(conn, item_id).status
        is items_store.DeleteStatus.DELETED
    )

    recent = items_store.list_items(conn, limit=20, before_id=None)
    assert item_id not in [item.id for item in recent]
    # 回收站里还在（可恢复）
    assert "https://x.invalid/e2e-delete" in [
        entry.url
        for entry in items_store.list_trash(
            conn, limit=20, before_deleted_at=None, before_id=None
        )
    ]
