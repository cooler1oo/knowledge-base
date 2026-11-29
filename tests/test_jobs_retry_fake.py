"""`jobs.retry_fetch` 的 SQL 形状（假连接，本机能跑）。M2-10 T03 判据 1–2。

## 为什么分两层测

SQL 形状（本文件，假连接）+ 真库行为（`tests/test_jobs_retry_pg.py`）。
只测真库的话本机全 skip，新增代码行覆盖率是 0；只测假连接的话「`attempts`
真的归零了」「`running` 真的没被改动」这两条没有库来证明。

## 这一组最重要的断言是 `state = 'failed'` 出现在 where 里

省掉它会把正在 `running` 的任务打回 `pending`，而那条路绕过了
`recover_stale` 的 15 分钟保护（设计 §5.3）。**今天就有具体后果**：
一条正在跑的长任务被打回 `pending` 且 `run_after = now()`，下一 tick（≤2 秒）
立刻被重新领走，上游被请求两次。所以它必须是一条**逐字**断言，
而不是「大概没问题」。
"""

from __future__ import annotations

from kb.store import jobs as jobs_store


class _Recorder:
    """假连接：记下每条 SQL 与参数，按剧本返回行。

    `script` 是「第 N 条语句返回什么」的列表；用完之后一律返回空。
    这让「`update` 命中 0 行 → 走探针」这条路径可以用两三条预设行造出来。
    """

    def __init__(self, script: list[list[list[object]]] | None = None) -> None:
        self.seen: list[str] = []
        self.params: list[dict[str, object]] = []
        self._script = list(script or [])

    def run(self, sql: str, **params: object) -> list[list[object]]:
        self.seen.append(" ".join(sql.split()))
        self.params.append(params)
        if self._script:
            return self._script.pop(0)
        return []


def _joined(conn: _Recorder) -> str:
    """把发出的全部 SQL 压成一行小写，供子串断言。"""
    return " | ".join(conn.seen).lower()


# ── 判据 1：五个子串逐条断言 ────────────────────────────────


def test_重试SQL把state设回pending() -> None:
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    assert "state = 'pending'" in _joined(conn)


def test_重试SQL把attempts归零() -> None:
    """PRD §5.2 的算术：归零后每次手动重试恰好买到 3 次自动重试。

    写成 `attempts = attempts` 或干脆不写，用户点完按钮一秒后就会回到「失败」
    ——他会认为按钮是坏的。
    """
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    assert "attempts = 0" in _joined(conn)


def test_重试SQL重置run_after() -> None:
    """不重置的话，那条任务还压在上一次的退避里（可能是 2 分钟后），
    用户点了重试却看不到任何变化——他会以为按钮没生效。"""
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    assert "run_after = now()" in _joined(conn)


def test_重试SQL清空error() -> None:
    """新的一轮没有错误可说。留着旧串会让「已经自动试过 N 次」旁边挂着一句
    上一轮的原因，而失败原因句是从 `fetch_error` 重算的——两处会不一致。"""
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    assert "error = null" in _joined(conn)


def test_重试SQL的三个谓词一个都不能少() -> None:
    """`state = 'failed'` 是本文件最重要的一条（见模块 docstring）。"""
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    sql = _joined(conn)
    assert "where item_id = :i and step = 'fetch' and state = 'failed'" in sql, sql


def test_重试SQL带deleted_at守卫() -> None:
    """**回收站里的条目不许被重试复活。** 守卫必须写在 `update` 自己的谓词里。

    ## 这一条为什么比真库用例更重要

    真库用例（`test_jobs_retry_pg.py::test_软删的条目回NOT_FOUND`）能验出这个
    bug，但它是 `pg` 用例、**本机全 skip**——也就是说「删掉这个守卫」这件事
    在本机是**完全看不见的**，只有上平板才会红。而平板验证不是每次提交都做。

    这条假连接断言是唯一能在本机挡住它的东西。删掉守卫 → 这条立刻红。

    ## 曾经的真实故障（平板 kb_test 实跑）

    ```
    tests/test_jobs_retry_pg.py::test_软删的条目回NOT_FOUND  FAILED
    E  AssertionError: assert <RetryStatus.RETRIED> is <RetryStatus.NOT_FOUND>
    ```

    根因是「主路径漏了守卫、兜底路径做了守卫」：0 行命中后那段探针查了
    `deleted_at is null`，但主 `update` 一旦命中就 return，探针**根本轮不到
    执行**。两处都校验，顺序让其中一个永久失效。

    ## 为什么不许改成「先查探针再 update」

    那会把一条语句拆成两条，两者之间多一个 worker 可以插入的窗口——而这里
    要的恰好是「这两个条件同时成立」。
    """
    assert "deleted_at" in jobs_store._RETRY_FETCH_SQL  # noqa: SLF001


def test_重试SQL的deleted_at守卫在update自己的谓词里() -> None:
    """结构守卫的另一半：守卫必须是 `exists(select 1 from items …)` 形式，
    **不能**只出现在别处（比如注释里、或探针那条 `select` 里）。

    判据是「`where` 之后、`returning` 之前同时出现 `deleted_at`」——
    那把「写在注释里」与「写在 update 之外」两种假修法都排除掉。
    """
    sql = jobs_store._RETRY_FETCH_SQL  # noqa: SLF001
    lowered = sql.lower()
    where_at = lowered.index("where")
    returning_at = lowered.index("returning")
    assert "deleted_at" in lowered[where_at:returning_at], (
        "`deleted_at` 不在 update 的 where 谓词里——软删的条目会被复活"
    )
    assert "from items" in lowered[where_at:returning_at], (
        "守卫必须关联 items 表（`exists (select 1 from items …)`）"
    )


def test_重试SQL不动其它列() -> None:
    """只改四个状态字段。**不许出现** `attempts = attempts + 1`（那是
    `mark_failed` 的事）、不许碰 `step`、不许碰 `item_id`。

    「顺手把 step 也改一下」这种写法会让 `where` 的语义与 `set` 的语义打架，
    而现象是「重试后那条任务变成 summarize」——完全不可理解。
    """
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    sql = _joined(conn)
    assert "attempts = attempts + 1" not in sql
    assert "step = 'fetch'," not in sql
    assert "set" in sql


# ── 判据 2：不许出现 `for update` ───────────────────────────


def test_重试SQL里不出现for_update() -> None:
    """设计 §5.4 的定案。这一条防「顺手加上」——`claim_one` 用它是因为它
    两步（先选再改），本函数是一条语句完成，加上去只是一层无用的锁。

    而真正的风险不是性能：加了 `for update` 之后下一个人会以为「这里也需要
    事务」，进而把 store 层的事务约束打破（§5.4 末段记着那个风险）。
    """
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    assert "for update" not in _joined(conn)


def test_重试不写begin与commit() -> None:
    """`kb/store/` 没有事务是既有约束（设计 §5.4）。

    忘记 commit 的连接被放回池里，下一个请求会带进一个脏事务——那比它解决的
    问题大得多。
    """
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    sql = _joined(conn)
    assert "begin" not in sql
    assert "commit" not in sql


# ── 四个结局的初判（真库行为在 _pg 文件，这里只验「语句走向」）─────


def test_命中一行返回RETRIED并带job_id() -> None:
    conn = _Recorder([[[42]]])
    result = jobs_store.retry_fetch(conn, 12)
    assert result.status is jobs_store.RetryStatus.RETRIED
    assert result.item_id == 12
    assert result.job_id == 42
    # 命中就不该再探针：多两条查询在每次点按钮时都白花
    assert len(conn.seen) == 1


def test_0行且没有这条返回NOT_FOUND() -> None:
    conn = _Recorder([[], []])  # update 0 行，items 查不到
    result = jobs_store.retry_fetch(conn, 12)
    assert result.status is jobs_store.RetryStatus.NOT_FOUND
    assert result.job_id is None
    # 第 2 步（items 存在性）之后就该返回，不必再查 jobs
    assert len(conn.seen) == 2


def test_0行且条目在回收站返回NOT_FOUND() -> None:
    """软删的条目回 404，与 `detail` / `edit` 同一口径。

    实现在 SQL 里（`deleted_at is null`），所以这里断言「那条查询带了它」——
    在假连接上验不了「软删的行查不到」，但能验「判据写对了」。
    """
    conn = _Recorder([[], []])
    jobs_store.retry_fetch(conn, 12)
    assert "deleted_at is null" in conn.seen[1]


def test_pending算ALREADY_QUEUED() -> None:
    conn = _Recorder([[], [[1]], [["pending"]]])
    assert (
        jobs_store.retry_fetch(conn, 12).status is jobs_store.RetryStatus.ALREADY_QUEUED
    )


def test_running也算ALREADY_QUEUED() -> None:
    """设计 §5.2：用户意图是「让它再跑一次」，正在跑时意图已达成。

    回 409「这条没有抓取失败」是假话——它确实失败过，只是刚被 worker 领走。
    """
    conn = _Recorder([[], [[1]], [["running"]]])
    assert (
        jobs_store.retry_fetch(conn, 12).status is jobs_store.RetryStatus.ALREADY_QUEUED
    )


def test_done算NOT_FAILED() -> None:
    conn = _Recorder([[], [[1]], [["done"]]])
    assert jobs_store.retry_fetch(conn, 12).status is jobs_store.RetryStatus.NOT_FAILED


def test_没有fetch任务算NOT_FAILED() -> None:
    """纯文字条目入库时入队的是 `summarize`，没有 fetch 任务。

    回 409 而不是 200：用户点重试时若那条根本没有抓取步骤，让他以为
    「重新排上了」是谎报——刷新后什么都不会变。
    """
    conn = _Recorder([[], [[1]], []])
    assert jobs_store.retry_fetch(conn, 12).status is jobs_store.RetryStatus.NOT_FAILED


def test_探针取最新一条fetch任务() -> None:
    """`order by id desc limit 1`。取「有没有 failed 过」是错的：一条内容可能
    历史上失败过、后来成功了，此时 `state='failed'` 的行可能还在（jobs 的行
    不删），而真实处境是「它已经成功过」，该回 409 而不是悄悄重跑。"""
    conn = _Recorder([[], [[1]], [["done"]]])
    jobs_store.retry_fetch(conn, 12)
    probe = conn.seen[2].lower()
    assert "step = 'fetch'" in probe
    assert "order by id desc" in probe
    assert "limit 1" in probe


# ── 没碰 mark_failed / defer 等既有函数 ─────────────────────


def test_重试不调用mark_failed也不调用defer() -> None:
    """`retry_fetch` 只发一条 `update` 与至多两条 `select`。

    这条守的是「不要复用 `mark_failed` 实现归零」——那条 SQL 里有
    `attempts = attempts + 1` 与 `case when attempts + 1 >= 3`，
    复用它等于「重试即判死」。
    """
    conn = _Recorder([[[9]]])
    jobs_store.retry_fetch(conn, 12)
    sql = _joined(conn)
    assert "interval" not in sql, "重试不该设退避"
    assert "power(2" not in sql
    assert "case when" not in sql
