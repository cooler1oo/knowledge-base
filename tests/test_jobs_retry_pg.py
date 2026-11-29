"""真库：`retry_fetch` 的四个结局与算术闭环。M2-10 T03 判据 3–11。

## 本机全 skip —— 这是本轮最需要注意的一件事

`fresh_db` 是 **session 级** fixture（重建 kb_test 并跑迁移），所以：

- **不要在每个用例里重建库**：那会在 `-q` 下把一个 session 变成几十次 drop/create。
- **`fresh_db` 的 scope 必须是 session**，而需要「干净数据」的用函数级事务回滚
  （本文件 `conn` fixture 的做法）。上一轮踩过「fixture 作用域错配 → 账号/会话
  在函数级被重建」的坑。

## 为什么这一组必须存在

`retry_fetch` 保证的三件事**只存在于真实 SQL 语义里**：

| 断言 | 假连接为什么验不了 |
|---|---|
| 归零后 `attempts` 真的是 0、`run_after <= now()` | `now()` 是库的时间 |
| 连点两次第二次是 `ALREADY_QUEUED` 且 `attempts` 仍是 0 | 需要第一次的写入真的落地 |
| `running` 的行**一个字没变** | 谓词 `state='failed'` 的求值要库才能证明 |

所以本文件的每条断言都对应设计 §10.3 的一条真库判据（R1 / R2 / R3）。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from kb.store import items as items_store
from kb.store import jobs as jobs_store
from kb.store.db import connect
from kb.store.migrate import discover, migrate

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
    """每个用例一个事务，结束回滚。"""
    c = connect(fresh_db)
    c.run("begin")
    try:
        yield c
    finally:
        c.run("rollback")
        c.close()


def _create(conn, url: str) -> int:
    """造一条带 `fetch` 任务的链接条目，返回 item id。"""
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


def _fetch_job(conn, item_id: int) -> int:
    rows = conn.run(
        "select id from jobs where item_id = :i and step = 'fetch' order by id desc",
        i=item_id,
    )
    return int(rows[0][0])


def _set_failed(conn, job_id: int, *, attempts: int, error: str) -> None:
    """把一条 fetch 任务直接改成 `failed`（跳过三次退避，省时间）。"""
    conn.run(
        "update jobs set state = 'failed', attempts = :a, error = :e where id = :j",
        j=job_id,
        a=attempts,
        e=error,
    )


def _job_row(conn, job_id: int) -> dict[str, object]:
    row = conn.run(
        "select state, attempts, error, run_after from jobs where id = :j", j=job_id
    )[0]
    return {
        "state": str(row[0]),
        "attempts": int(row[1]),
        "error": None if row[2] is None else str(row[2]),
        "run_after": row[3],
    }


# ── R1：failed → pending、attempts 归零、run_after ────────────


def test_失败任务被放回队列并归零attempts(conn) -> None:
    """判据 3（R1）。三件事必须同时成立：

    - `state` 变 `pending` —— 否则 worker 不会领它
    - `attempts` 归零 —— 否则下次失败当场再判 failed
    - `run_after <= now()` —— 否则用户点了重试却要等退避
    - `error` 变 null —— 否则新原因句旁边挂着上一轮的串
    """
    item_id = _create(conn, "https://x.invalid/a")
    job_id = _fetch_job(conn, item_id)
    _set_failed(conn, job_id, attempts=3, error="HTTP 404，页面没拿到（已保留链接）")

    result = jobs_store.retry_fetch(conn, item_id)

    assert result.status is jobs_store.RetryStatus.RETRIED
    assert result.item_id == item_id
    assert result.job_id == job_id

    row = _job_row(conn, job_id)
    assert row["state"] == "pending"
    assert row["attempts"] == 0
    assert row["error"] is None
    run_after = row["run_after"]
    assert isinstance(run_after, datetime)
    now_row = conn.run("select now()")[0][0]
    assert run_after <= now_row, "run_after 必须不晚于现在，否则 worker 领不到"


# ── R2：连点两次 ────────────────────────────────────────────


def test_连点两次第二次是ALREADY_QUEUED且不再改动attempts(conn) -> None:
    """判据 4（R2）。第二次点击**不产生第二个任务**，也不消耗任何上游请求。

    `attempts` 仍为 0 是关键：若第二次调用把 `attempts` 又改了什么（哪怕是
    重写 0），「两次点击」与「一次点击」在库里就不可区分了。
    """
    item_id = _create(conn, "https://x.invalid/b")
    job_id = _fetch_job(conn, item_id)
    _set_failed(conn, job_id, attempts=3, error="抓取超时（连接 5s / 读 20s / 总 30s）")

    first = jobs_store.retry_fetch(conn, item_id)
    second = jobs_store.retry_fetch(conn, item_id)

    assert first.status is jobs_store.RetryStatus.RETRIED
    assert second.status is jobs_store.RetryStatus.ALREADY_QUEUED
    assert second.job_id is None

    row = _job_row(conn, job_id)
    assert row["state"] == "pending"
    assert row["attempts"] == 0

    # 只有一条 fetch 任务（原地改那一行，不插入新的）
    rows = conn.run(
        "select id from jobs where item_id = :i and step = 'fetch'", i=item_id
    )
    assert len(rows) == 1, "第二次调用不许产生第二个 fetch 任务"


# ── R3：running 不许被动 ────────────────────────────────────


def test_running的fetch任务不被改动(conn) -> None:
    """判据 5（R3）。**这一条同时验「谓词 `state='failed'` 生效」**。

    设计 §5.3：省掉那个谓词会打断 `recover_stale` 的 15 分钟保护——一条正在跑
    的长任务被打回 `pending` 且 `run_after = now()`，下一 tick（≤2 秒）立刻被
    重新领走，上游被请求两次。
    """
    item_id = _create(conn, "https://x.invalid/c")
    job_id = _fetch_job(conn, item_id)
    conn.run(
        "update jobs set state = 'running', attempts = 1, error = :e where id = :j",
        j=job_id,
        e="旧原因",
    )

    result = jobs_store.retry_fetch(conn, item_id)

    assert result.status is jobs_store.RetryStatus.ALREADY_QUEUED
    row = _job_row(conn, job_id)
    assert row["state"] == "running", "正在运行的任务被打回了 pending"
    assert row["attempts"] == 1, "attempts 被改动了"
    assert row["error"] == "旧原因", "error 被清掉了"


# ── 只重跑 fetch ────────────────────────────────────────────


def test_摘要失败回NOT_FAILED且那条summarize一个字没变(conn) -> None:
    """判据 6。本轮只做抓取失败；`summarize` / `tag` / `index` 归 AI-16。

    若重试顺手也改了 summarize，用户点一次「重试抓取」会连带重跑摘要
    ——那是**另一件要花钱的事**（AI 调用）。
    """
    item_id = _create(conn, "https://x.invalid/d")
    jobs_store.enqueue(conn, item_id, "summarize")
    fetch_job = _fetch_job(conn, item_id)
    # 让 fetch 成功，只留 summarize 失败——用户看到「失败」但原因是摘要
    conn.run("update jobs set state = 'done' where id = :j", j=fetch_job)
    summarize_id = int(
        conn.run(
            "select id from jobs where item_id = :i and step = 'summarize'", i=item_id
        )[0][0]
    )
    _set_failed(conn, summarize_id, attempts=3, error="AI 调用失败")

    result = jobs_store.retry_fetch(conn, item_id)

    assert result.status is jobs_store.RetryStatus.NOT_FAILED
    row = _job_row(conn, summarize_id)
    assert row["state"] == "failed"
    assert row["attempts"] == 3
    assert row["error"] == "AI 调用失败"


def test_fetch已done回NOT_FAILED(conn) -> None:
    """判据 7。已经成功过的条目点重试 → 409「这条没有抓取失败」。

    悄悄重跑是错的：那条内容已经抓好了，用户是在别处看到「失败」徽标
    （可能来自摘要失败）才点的按钮。
    """
    item_id = _create(conn, "https://x.invalid/e")
    job_id = _fetch_job(conn, item_id)
    conn.run("update jobs set state = 'done' where id = :j", j=job_id)

    assert (
        jobs_store.retry_fetch(conn, item_id).status
        is jobs_store.RetryStatus.NOT_FAILED
    )
    assert _job_row(conn, job_id)["state"] == "done"


def test_没有fetch任务的纯文字条目回NOT_FAILED(conn) -> None:
    """判据 7 的另一半。纯文字条目入库时入队的是 `summarize`。"""
    result = items_store.create_item(
        conn,
        kind="text",
        url=None,
        url_norm=None,
        title="一段笔记",
        source_domain="",
        content_text="正文",
        step="summarize",
    )
    assert (
        jobs_store.retry_fetch(conn, result.id).status
        is jobs_store.RetryStatus.NOT_FAILED
    )


# ── 404 的两种来源 ──────────────────────────────────────────


def test_软删的条目回NOT_FOUND(conn) -> None:
    """判据 8。与 `detail` / `edit` 同一口径：回收站里的条目一律 404。"""
    item_id = _create(conn, "https://x.invalid/f")
    job_id = _fetch_job(conn, item_id)
    _set_failed(conn, job_id, attempts=3, error="HTTP 404，页面没拿到（已保留链接）")
    items_store.soft_delete(conn, item_id)

    assert (
        jobs_store.retry_fetch(conn, item_id).status is jobs_store.RetryStatus.NOT_FOUND
    )


def test_不存在的id回NOT_FOUND(conn) -> None:
    """判据 9。"""
    assert (
        jobs_store.retry_fetch(conn, 999_999_999).status
        is jobs_store.RetryStatus.NOT_FOUND
    )


# ── 判据 10：算术闭环（设计 §6.1 那张表跑成真行）────────────────


def test_归零后mark_failed三次才判死(conn) -> None:
    """判据 10。**这一条把设计 §6.1 的表格跑成真行。**

    | 归零后第 N 次自动失败 | attempts | 落到 state |
    |---|---|---|
    | 1 | 1 | pending |
    | 2 | 2 | pending |
    | 3 | 3 | failed |

    「恰好 3 次」是 PRD §5.2 的承诺：每次手动重试买到 3 次自动重试的额度。
    归零若漏了，第一次 `mark_failed` 就让 `attempts + 1 >= 3` 成立、当场判死。
    """
    item_id = _create(conn, "https://x.invalid/g")
    job_id = _fetch_job(conn, item_id)
    _set_failed(conn, job_id, attempts=3, error="上一轮的原因")

    assert (
        jobs_store.retry_fetch(conn, item_id).status is jobs_store.RetryStatus.RETRIED
    )
    assert _job_row(conn, job_id)["attempts"] == 0

    first = jobs_store.mark_failed(conn, job_id, "第 1 次")
    assert first == "pending"
    assert _job_row(conn, job_id)["attempts"] == 1

    second = jobs_store.mark_failed(conn, job_id, "第 2 次")
    assert second == "pending"
    assert _job_row(conn, job_id)["attempts"] == 2

    third = jobs_store.mark_failed(conn, job_id, "第 3 次")
    assert third == "failed"
    assert _job_row(conn, job_id)["attempts"] == 3


def test_归零后第一次失败的退避是1分钟(conn) -> None:
    """退避也对：`power(2, attempts)` 用的是**旧值**，所以归零后第一次等
    1 分钟、第二次等 2 分钟——与一条全新任务完全一致。

    这正是用户点这个按钮时脑子里想的意思（「就像刚存进来那样再试」）。
    """
    item_id = _create(conn, "https://x.invalid/h")
    job_id = _fetch_job(conn, item_id)
    _set_failed(conn, job_id, attempts=3, error="上一轮")
    jobs_store.retry_fetch(conn, item_id)

    jobs_store.mark_failed(conn, job_id, "第 1 次")

    rows = conn.run("select run_after - now() from jobs where id = :j", j=job_id)
    delta = rows[0][0]
    seconds = delta.total_seconds()  # type: ignore[union-attr]
    assert 55 <= seconds <= 65, f"退避 {seconds}s，期望约 60s"


# ── 判据 11：attempts 与 MAX_ATTEMPTS 的一致性 ────────────────


def test_抓取判死时attempts等于MAX_ATTEMPTS(conn) -> None:
    """判据 11。**这条钉住设计 §6.2 的前提。**

    `pages` 的「已经自动试过 N 次」里的 N 从 `jobs.MAX_ATTEMPTS` 拼（不读列值）。
    那个做法成立的前提是：fetch 判死**只经** `mark_failed`，所以
    `attempts == MAX_ATTEMPTS == 3` 在 fetch 路径上恒成立。

    `fail_hard`（AI 的 401/403）会一次判死且 `attempts = 1`。若将来有人把
    `fail_hard` 用在 fetch 上，界面会显示「已经自动试过 3 次」而实际只试了
    1 次——**这条用例会让那一刻立刻红**。
    """
    item_id = _create(conn, "https://x.invalid/i")
    job_id = _fetch_job(conn, item_id)

    states = [jobs_store.mark_failed(conn, job_id, f"第 {n} 次") for n in (1, 2, 3)]

    assert states == ["pending", "pending", "failed"]
    assert _job_row(conn, job_id)["attempts"] == jobs_store.MAX_ATTEMPTS
