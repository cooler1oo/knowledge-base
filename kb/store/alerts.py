"""`alerts` 表的读写：**全项目唯一写这张表的地方**（E-23 T01）。

## 这张表存什么、不存什么

存「通知事件的历史」：一行 = 一次**打扰过用户**的记录，回答「上周三为什么
没备份」。**不存「每次检查的结果」**——5 分钟一次、一天 288 行，两周后这张表
比 `items` 还大，而它的价值全在「哪几件事打扰过我」，不在「每次检查看了看」。

抑制状态（下次要不要再说）**不在这张表里**，在本地 JSON
（`kb/alerts/state.py`）。理由写在那个模块：PG 挂了正是要告警的头号场景，
抑制状态在表里会让 `db_down` 每 5 分钟发一封邮件。

## 三条实现约束

| 约束 | 为什么 |
|---|---|
| `first_seen_at` 由调用方给，不用 `now()` | 重复提醒时插新行，但「这件事最初什么时候开始的」必须沿用原值。用 `now()` 会让每次重发都宣称「刚刚开始坏了」 |
| 每个占位符**首次出现**带显式转型 | 平板真库实测过 42P08（`could not determine data type of parameter $N`）：pg8000 以 unknown 类型传参时 PG 无法推断。`kb/store/usage.py` 记的是同一条坑 |
| 判空**不写进 SQL** | `where (:x is null or ...)` 同样触发 42P08（参数与 NULL 比较时类型未定）。按有无参数拼两段，与 `items_store.list_items` 同一做法 |

## `count_open` 的 `min(level)` 依赖字典序

`'crit' < 'info' < 'warn'` 恰好把 `crit` 排在最前，所以 `min(level)` 给出的是
**最严重级别**。这是隐式契约：将来加一个 `'alert'` 或 `'debug'` 会让 `min`
给出错误的答案，而不会有任何报错。`tests/test_alerts_store.py` 有一条用例
专门锁住这六个值的字典序。
"""

from __future__ import annotations

import json
from datetime import datetime

import pg8000.native

#: 写一行。
#:
#: `returning id` 而不是写完再查：多一次往返就是多一个「写了但没拿到 id」
#: 的窗口，而调用方要用这个 id 回填 `notified`。
_RECORD_SQL = """
insert into alerts (kind, level, message, detail, first_seen_at, notified)
values (
  :kind::text,
  :level::text,
  :message::text,
  :detail::jsonb,
  :first_seen_at::timestamptz,
  :notified::boolean
)
returning id
"""

#: 标记某类故障恢复。
#:
#: **不加 `limit`**：PG 的 `update` 不支持它。`resolved_at is null` 配合
#: 部分索引 `alerts_open` 已把范围收到「这个 kind 的未恢复行」，通常 0 或 1 行。
#: 用 `returning id` 拿受影响行数——pg8000 对不带 `returning` 的 `update`
#: 返回 `[]`，行数不可靠。
_RESOLVE_SQL = """
update alerts set resolved_at = :at::timestamptz
where kind = :kind::text and resolved_at is null
returning id
"""

#: 列表查询的公共部分。`where` 与 `order` 由调用方按参数拼出来，
#: 见 `list_recent` 的三段说明。
_LIST_SELECT = """
select id, kind, level, message, detail, first_seen_at, created_at, resolved_at, notified
from alerts
"""

#: 未恢复条数 + 最严重级别。一条 SQL 算完，见模块注释的字典序依赖。
_COUNT_OPEN_SQL = """
select count(*), min(level) from alerts where resolved_at is null
"""

#: 按 kind 分组的未恢复条数。只为 `--status` 与排障用。
_COUNT_BY_KIND_SQL = """
select kind, count(*) from alerts where resolved_at is null group by kind
"""

#: `list_recent` 的 `limit` 上限（与 `/api/items` 同口径，handler 侧也会卡）。
MAX_LIMIT = 100


def _as_datetime(value: object) -> datetime | None:
    """pg8000 对 `timestamptz` 通常给 `datetime`；某些路径给字符串。两种都认。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _iso(value: object) -> str | None:
    """时间统一成 ISO 8601 字符串；`None` 原样返回 `None`（不是空串）。

    空串会被前端当成「有值但格式不对」，而 `resolvedAt: null` 是有意义的
    信息（这条还没恢复）。
    """
    stamp = _as_datetime(value)
    return None if stamp is None else stamp.isoformat()


def _detail_dict(value: object) -> dict[str, object]:
    """`jsonb` 列 → dict。

    pg8000 对 `jsonb` 有时给 Python 对象、有时给字符串（`kb/store/settings.py`
    记着同一条）。损坏或不是对象时返回空 dict，不抛——列表查询不该因为
    一行历史数据被手改坏而整体 500。
    """
    payload: object = value
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k): v for k, v in payload.items()}


def record(
    conn: pg8000.native.Connection,
    *,
    kind: str,
    level: str,
    message: str,
    detail: dict[str, object],
    first_seen_at: datetime,
    notified: bool = False,
) -> int:
    """插一行告警历史，返回新行 id。

    `notified` 的默认是 `False` 而不是 `True`：调用方是「先落库、再发送、
    再回填」。默认 `True` 会让「发送前就崩了」的那一行事后看起来像发成功了，
    而 `notified` 这一列的全部用处就是区分「检测到了但渠道不可用」。

    **落库先于发送**（设计 §5.3 第 ⑥ 步）：反过来的话，发送成功但落库失败时
    用户收到了邮件而表里没有，`resolved_at` 永远不会有那一行、首页横幅不会亮
    ——「打扰过你但不承认」。先落库最坏是「表里有、邮件没到」，而 `notified=false`
    让这种情况可查。
    """
    rows = conn.run(
        _RECORD_SQL,
        kind=kind,
        level=level,
        message=message,
        detail=json.dumps(detail, ensure_ascii=False),
        first_seen_at=first_seen_at,
        notified=notified,
    )
    if not rows:
        # `returning id` 一定有行。走到这里说明驱动异常。
        # 返回 0 而不是抛：告警已经检测到了，落库失败不该让节拍线程停摆
        # （设计 §8 共享知识第 9 条）。0 不会与真实 id 冲突（bigserial 从 1 起）。
        return 0
    return int(rows[0][0])


def mark_notified(conn: pg8000.native.Connection, *, alert_id: int) -> int:
    """回填 `notified = true`。返回受影响行数。

    单独成一个函数而不是 `record` 的参数：`record` 时还不知道能不能发出去。
    这条语句在 `send()` 返回 `True` 之后才调用，`alert_id` 为 0（`record`
    遇到驱动异常）时直接返回 0，不发无意义的 SQL。
    """
    if alert_id <= 0:
        return 0
    rows = conn.run(
        "update alerts set notified = true where id = :id::bigint returning id",
        id=alert_id,
    )
    return len(rows)


def resolve(conn: pg8000.native.Connection, *, kind: str, at: datetime) -> int:
    """把某类故障的所有未恢复行标成已恢复，返回受影响行数。

    `resolved_at is null` 这个条件同时承担两件事：只改未恢复行（已恢复的
    不该被改写，否则「上周三那次什么时候好的」会被今天这次覆盖），
    以及让 `alerts_open` 这个部分索引用得上。
    """
    rows = conn.run(_RESOLVE_SQL, at=at, kind=kind)
    return len(rows)


def list_recent(
    conn: pg8000.native.Connection,
    *,
    limit: int = 30,
    before_id: int | None = None,
    kind: str | None = None,
) -> list[dict[str, object]]:
    """按 id 倒序取一页。`before_id` 非空时只取更早的（游标翻页）。

    **判空不写进 SQL**：`:before is null` 会让 pg8000 在参数类型推断上卡住
    （unknown 类型的参数参与 `is null` 时 PG 无法定类型 → 42P08），所以按
    有无参数拼语句。`kind` 同理——`where (:kind is null or kind = :kind)` 是
    同一个坑，写法上必须拼两段。这是 `items_store.list_items` 已经踩过的。

    `limit` 在这里再夹一次（`MAX_LIMIT`）：handler 会先校验，但 store 层被
    `--status` 之类的直接调用时不该能把 100 万行拉进内存。
    """
    capped = max(1, min(int(limit), MAX_LIMIT))
    where: list[str] = []
    params: dict[str, object] = {"limit": capped}
    if before_id is not None:
        where.append("id < :before::bigint")
        params["before"] = int(before_id)
    if kind is not None:
        where.append("kind = :kind::text")
        params["kind"] = kind
    sql = _LIST_SELECT
    if where:
        sql += " where " + " and ".join(where)
    sql += " order by id desc limit :limit::int"

    rows = conn.run(sql, **params)
    return [
        {
            "id": int(row[0]),
            "kind": str(row[1]),
            "level": str(row[2]),
            "message": str(row[3]),
            "detail": _detail_dict(row[4]),
            "firstSeenAt": _iso(row[5]),
            "createdAt": _iso(row[6]),
            "resolvedAt": _iso(row[7]),
            "notified": bool(row[8]),
        }
        for row in rows
    ]


def count_open(conn: pg8000.native.Connection) -> tuple[int, str | None]:
    """未恢复告警的 `(条数, 最严重级别)`。库挂了时由调用方兜底。

    **`min(level)` 的字典序依赖**：`'crit' < 'info' < 'warn'`，所以 `min` 恰好
    给出最严重的那一个。加一个新的 `level` 值（如 `'alert'`）会让这个函数给出
    错误答案且不报错——改 `level` 枚举时必须同时改这条 SQL。
    `tests/test_alerts_store.py` 有一条用例锁住它。
    """
    rows = conn.run(_COUNT_OPEN_SQL)
    if not rows:
        return 0, None
    total = int(rows[0][0] or 0)
    worst = rows[0][1]
    return total, (str(worst) if worst is not None else None)


def count_by_kind(conn: pg8000.native.Connection) -> dict[str, int]:
    """按 kind 分组的未恢复条数。

    **只为 `--status` 与排障而存在**：`count_open` 只给总数与最严重级别，
    排查「为什么没收到 backup_failed」时按 kind 看才能发现「它根本不在列表里
    说明检查没跑到」与「它在列表里但被抑制了」是两件不同的事。
    """
    rows = conn.run(_COUNT_BY_KIND_SQL)
    return {str(row[0]): int(row[1]) for row in rows}


__all__ = [
    "MAX_LIMIT",
    "count_by_kind",
    "count_open",
    "list_recent",
    "mark_notified",
    "record",
    "resolve",
]
