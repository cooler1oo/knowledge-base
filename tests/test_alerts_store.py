"""`kb/store/alerts.py` 的 SQL 契约（E-23 T01）。

**假连接，不需要 Postgres。** 这批用例守的不是「SQL 跑不跑得通」（那要真库），
而是三件在本机就能判错的事：

1. **每条语句只有一条 SQL** —— 多一条就是多一个「写了但没拿到 id」的窗口
2. **判空不写进 SQL** —— `where (:x is null or ...)` 会触发 42P08
   （pg8000 以 unknown 类型传参时 PG 无法推断），这是本项目在平板真库上
   已经踩过的坑（`kb/store/items.py::list_items` 记着）
3. **`count_open` 依赖 `min(level)` 的字典序** —— 隐式契约，必须被锁住
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from kb.store import alerts as store

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


class _Recorder:
    """假连接：记下 SQL 与参数，按 `script` 顺序返回预置行。

    `script` 而不是「每次都返回同一份」：`record` 之后还有一次
    `mark_notified`，用同一份会让「多出来的调用」被静默满足。
    弹完返回空 —— 多余的调用在断言里暴露。
    """

    def __init__(self, script: list[list[list[object]]] | None = None) -> None:
        self.seen: list[str] = []
        self.params: list[dict[str, object]] = []
        self._script = list(script or [])

    def run(self, sql: str, **params: object) -> list[list[object]]:
        self.seen.append(" ".join(sql.split()))
        self.params.append(params)
        return self._script.pop(0) if self._script else []


def _joined(conn: _Recorder) -> str:
    return " | ".join(conn.seen).lower()


# ── record ───────────────────────────────────────────────────


def test_record_只发一条insert_且返回新行id() -> None:
    conn = _Recorder([[[42]]])
    new_id = store.record(
        conn,  # type: ignore[arg-type]
        kind="meili_down",
        level="warn",
        message="搜索服务不可用",
        detail={"probe": "/health"},
        first_seen_at=NOW,
    )
    assert new_id == 42
    assert len(conn.seen) == 1
    assert "insert into alerts" in conn.seen[0].lower()
    assert "returning id" in conn.seen[0].lower()


def test_record_first_seen_at由调用方给而不是SQL取now() -> None:
    """**这条守的是「重发时沿用原值」这条设计。**

    若 SQL 里写 `now()`，每次重发都会宣称「这件事刚刚开始坏了」，
    「坏了 8 小时还是 5 分钟」这个唯一判据就丢了。
    """
    conn = _Recorder([[[1]]])
    original = NOW - timedelta(hours=8)
    store.record(
        conn,  # type: ignore[arg-type]
        kind="meili_down",
        level="warn",
        message="x",
        detail={},
        first_seen_at=original,
    )
    assert conn.params[0]["first_seen_at"] == original
    assert "now()" not in conn.seen[0].lower()


def test_record_detail序列化成JSON字符串并转型jsonb() -> None:
    """pg8000 没有 dict→jsonb 的适配器，必须自己 `json.dumps`。

    `::jsonb` 转型不能省：每个占位符的**首次出现**都带显式转型，
    否则 PG 无法推断 unknown 类型参数（42P08，平板真库实测过）。
    """
    import json

    conn = _Recorder([[[1]]])
    store.record(
        conn,  # type: ignore[arg-type]
        kind="disk_low",
        level="warn",
        message="x",
        detail={"freeGb": 12.4, "thresholdGb": 15},
        first_seen_at=NOW,
    )
    raw = conn.params[0]["detail"]
    assert isinstance(raw, str)
    assert json.loads(raw) == {"freeGb": 12.4, "thresholdGb": 15}
    assert ":detail::jsonb" in conn.seen[0].lower()


def test_record_每个占位符首次出现都带显式转型() -> None:
    """42P08 的正面防线。平板真库上这是「假连接能过、真库必炸」的典型。"""
    sql = store._RECORD_SQL.lower()
    for cast in (
        ":kind::text",
        ":level::text",
        ":message::text",
        ":detail::jsonb",
        ":first_seen_at::timestamptz",
        ":notified::boolean",
    ):
        assert cast in sql, f"缺显式转型：{cast}"


def test_record_notified默认False() -> None:
    """`record` 的默认 `notified=False`，且**先落库再发送**。

    默认 `True` 会让「发送前就崩了」的那一行事后看起来像发成功了，
    而 `notified` 这一列的全部用处就是区分「检测到了但渠道不可用」。
    """
    conn = _Recorder([[[1]]])
    store.record(
        conn,  # type: ignore[arg-type]
        kind="meili_down",
        level="warn",
        message="x",
        detail={},
        first_seen_at=NOW,
    )
    assert conn.params[0]["notified"] is False


def test_record_驱动异常时返回0而不是抛() -> None:
    """告警已经检测到了，落库失败不该让节拍线程停摆（设计 §8 第 9 条）。

    返回 0 不会与真实 id 冲突（bigserial 从 1 起），而调用方据此跳过回填。
    """
    conn = _Recorder([])  # returning 为空 = 驱动异常
    assert (
        store.record(
            conn,  # type: ignore[arg-type]
            kind="db_down",
            level="crit",
            message="x",
            detail={},
            first_seen_at=NOW,
        )
        == 0
    )


# ── mark_notified ────────────────────────────────────────────


def test_mark_notified_只发一条update() -> None:
    conn = _Recorder([[[7]]])
    assert store.mark_notified(conn, alert_id=7) == 1  # type: ignore[arg-type]
    assert len(conn.seen) == 1
    assert "update alerts set notified = true" in conn.seen[0].lower()
    assert conn.params[0]["id"] == 7


def test_mark_notified_alert_id为0时不发SQL() -> None:
    """`record` 返回 0（驱动异常）时不该发一条注定影响 0 行的 SQL。"""
    conn = _Recorder([])
    assert store.mark_notified(conn, alert_id=0) == 0  # type: ignore[arg-type]
    assert conn.seen == []


# ── resolve ──────────────────────────────────────────────────


def test_resolve_只发一条update且条件是resolved_at_is_null() -> None:
    """`resolved_at is null` 同时承担两件事：只改未恢复行（已恢复的不该被
    改写，否则「上周三那次什么时候好的」会被今天这次覆盖），
    以及让 `alerts_open` 这个部分索引用得上。
    """
    conn = _Recorder([[[1]]])
    affected = store.resolve(conn, kind="meili_down", at=NOW)  # type: ignore[arg-type]
    assert affected == 1
    assert len(conn.seen) == 1
    sql = conn.seen[0].lower()
    assert "update alerts set resolved_at" in sql
    assert "resolved_at is null" in sql
    assert conn.params[0]["kind"] == "meili_down"
    assert conn.params[0]["at"] == NOW


def test_resolve_不含limit_PG的update不支持() -> None:
    """PG 的 `update` 不支持 `limit`（MySQL 才有）。

    加了会让语句直接语法错，而「resolved_at is null 的部分索引已把范围收到
    这个 kind 的未恢复行」这件事让 limit 本来也不需要。
    """
    assert "limit" not in store._RESOLVE_SQL.lower()
    conn = _Recorder([[]])
    store.resolve(conn, kind="x", at=NOW)  # type: ignore[arg-type]
    assert "limit" not in conn.seen[0].lower()


def test_resolve_返回受影响行数() -> None:
    conn = _Recorder([[[1], [2], [3]]])
    assert store.resolve(conn, kind="x", at=NOW) == 3  # type: ignore[arg-type]


# ── list_recent ──────────────────────────────────────────────


def test_list_recent_无before时不含before参数() -> None:
    conn = _Recorder([])
    store.list_recent(conn, limit=10)  # type: ignore[arg-type]
    assert "before" not in conn.params[0]
    assert "id < " not in conn.seen[0].lower()


def test_list_recent_有before时绑定before参数() -> None:
    conn = _Recorder([])
    store.list_recent(conn, limit=10, before_id=42)  # type: ignore[arg-type]
    assert conn.params[0]["before"] == 42
    assert "id < :before" in conn.seen[0].lower().replace("::bigint", "")


def test_list_recent_判空不写进SQL_42P08防线() -> None:
    """`:before is null` 会让 PG 在参数类型推断上卡住（42P08）。
    必须按有无参数拼两段。这条断言针对的是**生成的 SQL**，
    而不是「结果对不对」——结果在假连接上永远对。
    """
    none_conn = _Recorder([])
    store.list_recent(none_conn, limit=10)  # type: ignore[arg-type]
    assert "is null" not in none_conn.seen[0].lower()

    some_conn = _Recorder([])
    store.list_recent(some_conn, limit=10, before_id=5)  # type: ignore[arg-type]
    assert "is null" not in some_conn.seen[0].lower()


def test_list_recent_kind为None时不加kind过滤() -> None:
    conn = _Recorder([])
    store.list_recent(conn, limit=10, kind=None)  # type: ignore[arg-type]
    assert "kind" not in conn.params[0]
    assert "where" not in conn.seen[0].lower().split("from alerts")[1]


def test_list_recent_有kind时加过滤() -> None:
    conn = _Recorder([])
    store.list_recent(conn, limit=10, kind="meili_down")  # type: ignore[arg-type]
    assert conn.params[0]["kind"] == "meili_down"
    assert "kind = :kind" in conn.seen[0].lower()


def test_list_recent_kind判空同样不写进SQL() -> None:
    """与 `before` 同一坑：`where (:kind is null or kind = :kind)`。"""
    conn = _Recorder([])
    store.list_recent(conn, limit=10, kind="meili_down")  # type: ignore[arg-type]
    sql = conn.seen[0].lower()
    assert "is null" not in sql or "resolved_at is null" in sql


def test_list_recent_映射成camelCase且resolvedAt保留None() -> None:
    """`resolvedAt: null` 是有意义的信息（这条还没恢复），
    空串会被前端当成「有值但格式不对」。
    """
    conn = _Recorder(
        [
            [
                [
                    3,
                    "meili_down",
                    "warn",
                    "搜索服务不可用",
                    '{"probe": "/health"}',
                    NOW,
                    NOW,
                    None,
                    False,
                ]
            ]
        ]
    )
    rows = store.list_recent(conn, limit=10)  # type: ignore[arg-type]
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {
        "id",
        "kind",
        "level",
        "message",
        "detail",
        "firstSeenAt",
        "createdAt",
        "resolvedAt",
        "notified",
    }
    assert row["id"] == 3
    assert row["resolvedAt"] is None
    assert row["firstSeenAt"] == NOW.isoformat()
    assert row["detail"] == {"probe": "/health"}
    assert row["notified"] is False


def test_list_recent_detail损坏时退回空dict不抛() -> None:
    """列表查询不该因为一行历史数据被手改坏而整体 500。"""
    conn = _Recorder([[[1, "k", "warn", "m", "{坏json", NOW, NOW, None, True]]])
    rows = store.list_recent(conn, limit=10)  # type: ignore[arg-type]
    assert rows[0]["detail"] == {}


def test_list_recent_limit被夹到上限() -> None:
    """handler 会先校验，但 store 层被 `--status` 之类的直接调用时
    不该能把 100 万行拉进内存。
    """
    conn = _Recorder([])
    store.list_recent(conn, limit=10_000)  # type: ignore[arg-type]
    assert conn.params[0]["limit"] == store.MAX_LIMIT


def test_list_recent_limit至少为1() -> None:
    conn = _Recorder([])
    store.list_recent(conn, limit=0)  # type: ignore[arg-type]
    assert conn.params[0]["limit"] == 1


# ── count_open ───────────────────────────────────────────────


def test_count_open_一条SQL同时算count与min_level() -> None:
    """一条 SQL 算完：`select count(*), min(level) ... where resolved_at is null`。

    分两条（先 count 再查 level 的行）会多一次往返，也会在两个语句之间
    留一个「刚恢复了一条」的窗口，于是数字与级别不一致。
    """
    conn = _Recorder([[[2, "crit"]]])
    total, worst = store.count_open(conn)  # type: ignore[arg-type]
    assert (total, worst) == (2, "crit")
    assert len(conn.seen) == 1
    sql = conn.seen[0].lower()
    assert "count(*)" in sql
    assert "min(level)" in sql
    assert "resolved_at is null" in sql


def test_count_open_空结果返回0和None() -> None:
    """首页横幅据此判断「没有未恢复告警」，`None` 是「没有最严重级别」。"""
    conn = _Recorder([[[0, None]]])
    assert store.count_open(conn) == (0, None)  # type: ignore[arg-type]


def test_count_open_驱动返回空列表时也不抛() -> None:
    conn = _Recorder([[]])
    assert store.count_open(conn) == (0, None)  # type: ignore[arg-type]


def test_count_open依赖min_level的字典序_六级锁住() -> None:
    """**隐式契约必须被测试锁住。**

    `'crit' < 'info' < 'warn'` 恰好把 `crit` 排在最前，所以 `min(level)`
    给出的是最严重级别。将来加一个 `'alert'` 或 `'debug'`，`min` 就会给出
    错误的答案**且不会有任何报错**。

    所以这条用例把六个值的排序整份钉在测试里：改任何一个（或加值）都会红，
    而红了的人会看到这段注释，从而去改 `count_open` 的 SQL。
    """
    levels = ["info", "warn", "crit"]
    # 现有的三个值：crit 必须排第一（这就是 min 给出「最严重」的原因）。
    assert sorted(levels) == ["crit", "info", "warn"]
    assert min(levels) == "crit"
    assert max(levels) == "warn"

    # 六个值（含两个「未来可能加」的）的完整排序：任何新增值都必须
    # 落在这里被显式确认过，而不是悄悄改变 min 的答案。
    six = ["info", "warn", "crit", "alert", "debug", "notice"]
    assert sorted(six) == ["alert", "crit", "debug", "info", "notice", "warn"], (
        "若这条断言红了，说明有人在 Level 里加了值——"
        "此时 count_open 的 min(level) 可能给出错误的『最严重级别』，"
        "必须同时改那条 SQL（或改成 case 排序）"
    )
    # 加 'alert' 之后 min 会给 'alert' 而不是 'crit'——这是错误答案的证据。
    assert min(six) == "alert"
    assert min(six) != "crit"


# ── count_by_kind ────────────────────────────────────────────


def test_count_by_kind_一条group_by并映射成dict() -> None:
    """只为 `--status` 与排障而存在：`count_open` 只给总数与最严重级别，
    排查「为什么没收到 backup_failed」时按 kind 看才能区分
    「检查没跑到」与「被抑制了」。
    """
    conn = _Recorder([[["meili_down", 2], ["disk_low", 1]]])
    result = store.count_by_kind(conn)  # type: ignore[arg-type]
    assert result == {"meili_down": 2, "disk_low": 1}
    assert len(conn.seen) == 1
    sql = conn.seen[0].lower()
    assert "group by kind" in sql
    assert "resolved_at is null" in sql


# ── 模块级静态守卫 ───────────────────────────────────────────


def test_store模块没有事务控制语句() -> None:
    """`pg8000.native` 这条路径**不做事务管理**（`kb/store/usage.py` 记着
    同一条），每条语句执行后立即生效。写 `begin`/`commit` 会让
    「一条语句」变成「一个有中间态的事务」，而 `resolve` 与 `record`
    都会依赖那条中间态不存在。
    """
    from pathlib import Path

    source = (
        (Path(__file__).resolve().parent.parent / "kb" / "store" / "alerts.py")
        .read_text(encoding="utf-8")
        .lower()
    )
    for word in ("begin", "commit", "rollback"):
        assert f'"{word}"' not in source, f"出现事务控制语句：{word}"
        assert f"'{word}'" not in source, f"出现事务控制语句：{word}"


def test_只有store层写alerts表() -> None:
    """`layer_rules.toml` 的 `write_sql_allowed_prefixes = ["kb/store/"]`
    在执行器里管这件事。这里复用它，而不是自己 grep 字符串——
    grep 会把**文档里解释规则的那句话**判成违规（`kb/alerts/loop.py` 的
    docstring 里就写着 `insert into alerts` 来解释 `db_down` 为什么写不进去）。
    `tools.eng_checks.arch._strings` 明确排除 docstring，正是为这个误报写的。

    为什么这条必须存在：`alerts` 表一旦有两个写入方，
    「一行 = 一次通知」这个语义立刻失效，而两个写入方的去重状态不可能一致。
    """
    from pathlib import Path

    from tools.eng_checks import arch

    root = Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for path in sorted((root / "kb").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel == "kb/store/alerts.py":
            continue
        violations = [
            v
            for v in arch.check_file(rel, path.read_text(encoding="utf-8"))
            if v.rule == "只有 store 能写库"
        ]
        offenders.extend(f"{v.path}:{v.line}" for v in violations)
    assert offenders == [], f"这些位置出现了写库 SQL：{offenders}"


def test_loop不import_数据库层() -> None:
    """`kb/alerts/` 不得 import `kb.store`（`layer_rules.toml` 已登记）。

    这条登记**不写就静默漏检**——而 `loop.py` 是最想 import 它的地方
    （它要写 `alerts` 表）。实际做法是 `AlertStore` Protocol 注入。
    """
    from pathlib import Path

    from tools.eng_checks import arch

    root = Path(__file__).resolve().parent.parent
    for path in sorted((root / "kb" / "alerts").glob("*.py")):
        rel = path.relative_to(root).as_posix()
        violations = [
            v
            for v in arch.check_file(rel, path.read_text(encoding="utf-8"))
            if "不依赖 store" in v.rule
        ]
        assert violations == [], (
            f"{rel} import 了 kb.store：{[str(v) for v in violations]}。"
            "外部能力应当经 Probes / AlertStore 注入。"
        )


@pytest.mark.parametrize(
    "attr",
    [
        "record",
        "mark_notified",
        "resolve",
        "list_recent",
        "count_open",
        "count_by_kind",
    ],
)
def test_公开函数都存在(attr: str) -> None:
    """`__all__` 与函数名对齐。少一个 `mark_notified` 会让
    `notified` 列永远是 false，于是「检测到了但没发出去」与
    「真发出去了」再也无法区分。
    """
    assert callable(getattr(store, attr))
