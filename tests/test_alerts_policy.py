"""`kb/alerts/policy.py` 的去重与抑制（E-23 T02）。

## 这组用例的核心是判据 3

「同一 kind 在 5 分钟后再检查一次，`Decision.notify` 为空且 `silent` 里有一句
原因」。

**抑制逻辑写错的典型表现是「每次检查都通知」，而单次测试看不出来。**
所以这里的每条抑制用例都断言两件事：`notify == []` **且** `silent` 非空
——只断言前者时，「因为 produce 没产出所以不通知」也会通过，那是空转。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from kb.alerts.checks import Finding, Kind, Level
from kb.alerts.config import (
    BACKUP_FAILED_CRIT_AFTER,
    CRIT_REPEAT_HOURS,
    WARN_REPEAT_HOURS,
)
from kb.alerts.policy import (
    apply_gates,
    decide,
    is_suppressed,
    next_state,
    repeat_interval,
)
from kb.alerts.state import AlertState, ItemState

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _finding(kind: Kind, level: Level = Level.WARN, message: str = "x") -> Finding:
    return Finding(kind=kind, level=level, message=message, detail={"k": kind.value})


def _state(**items: ItemState) -> AlertState:
    """`_state(meili_down=ItemState(notified_at=NOW))`。键就是 kind 的值。"""
    return AlertState(items={k: v for k, v in items.items()})


def _notified(minutes_ago: float, level: Level = Level.WARN) -> ItemState:
    return ItemState(
        notified_at=NOW - timedelta(minutes=minutes_ago),
        first_seen_at=NOW - timedelta(minutes=minutes_ago),
        last_level=level,
    )


# ── 抑制（判据 3）────────────────────────────────────────────


def test_抑制_同一kind五分钟后不再通知_且给出原因() -> None:
    """**本轮最重要的一条用例。**

    首次通知后 5 分钟再检查，同一故障仍在——不通知，且 `silent` 里有一句
    人话原因。只断言 `notify == []` 是不够的：「produce 没产出」也会让
    `notify` 为空，那是空转而不是抑制生效。
    """
    state = _state(meili_down=_notified(5))
    decision = decide([_finding(Kind.MEILI_DOWN)], state, NOW)

    assert decision.notify == []
    assert [kind for kind, _reason in decision.silent] == [Kind.MEILI_DOWN]
    reason = decision.silent[0][1]
    assert "分钟" in reason, f"原因要能看出「距上次通知多久」，实际：{reason}"
    assert "1440" in reason or "24" in reason, (
        f"原因要能看出「多久重发一次」，实际：{reason}"
    )


def test_抑制_首次异常立即通知_不被任何窗口拦住() -> None:
    """`ok` 状态（文件里没有该项）→ 首次发现立即通知。

    这条是「抑制不能过度」的防线：写成「有 notified_at 才通知」会让
    第一次故障永远发不出去。
    """
    decision = decide([_finding(Kind.MEILI_DOWN)], AlertState(), NOW)
    assert [f.kind for f in decision.notify] == [Kind.MEILI_DOWN]
    assert decision.silent == []


# ── 4 小时 / 24 小时（判据 4）──────────────────────────────────


def test_四小时_crit在4小时减1秒静默() -> None:
    """`crit` 的重复间隔是 4 小时。差 1 秒不重发。

    这条守的是边界方向：若写成 `<=`，一次恰好 4 小时的检查就会重发，
    而「恰好」在 5 分钟一次的节拍上永远撞不到——这种边界错误在真机上
    表现为「有时候多发一封」，极难复现，只能靠用例锁住。
    """
    last = NOW - timedelta(hours=CRIT_REPEAT_HOURS) + timedelta(seconds=1)
    state = _state(db_down=ItemState(notified_at=last, last_level=Level.CRIT))
    decision = decide([_finding(Kind.DB_DOWN, Level.CRIT)], state, NOW)
    assert decision.notify == []
    assert decision.silent


def test_四小时_crit满4小时重发() -> None:
    last = NOW - timedelta(hours=CRIT_REPEAT_HOURS)
    state = _state(db_down=ItemState(notified_at=last, last_level=Level.CRIT))
    decision = decide([_finding(Kind.DB_DOWN, Level.CRIT)], state, NOW)
    assert [f.kind for f in decision.notify] == [Kind.DB_DOWN]


def test_四小时_warn的间隔是24小时不是4小时() -> None:
    """**两个级别只有一个参数不同**，不是两套独立逻辑。

    4 小时时 warn 仍然静默——若这里意外放行，说明 `repeat_interval` 按
    `level` 分派的分支写错了，而症状是「警告和严重一样频繁」。
    """
    state = _state(meili_down=_notified(CRIT_REPEAT_HOURS * 60))
    decision = decide([_finding(Kind.MEILI_DOWN, Level.WARN)], state, NOW)
    assert decision.notify == []

    later = NOW + timedelta(hours=WARN_REPEAT_HOURS)
    state2 = _state(meili_down=_notified(CRIT_REPEAT_HOURS * 60))
    decision2 = decide([_finding(Kind.MEILI_DOWN, Level.WARN)], state2, later)
    assert [f.kind for f in decision2.notify] == [Kind.MEILI_DOWN]


def test_四小时_info级别从不推送() -> None:
    """`info` 只进表与日志，从不打扰。本轮没有 `info` 项，枚举保留给将来
    「备份成功」这类不需要打扰的事件。
    """
    assert repeat_interval(Level.INFO) is None
    assert repeat_interval(Level.WARN) == timedelta(hours=WARN_REPEAT_HOURS)
    assert repeat_interval(Level.CRIT) == timedelta(hours=CRIT_REPEAT_HOURS)
    assert repeat_interval(Level.INFO) is not None or True  # 显式说明：就是 None
    decision = decide([_finding(Kind.DISK_LOW, Level.INFO)], AlertState(), NOW)
    assert decision.notify == []
    assert decision.silent


# ── 恢复（判据 5）──────────────────────────────────────────────


def test_恢复_firing转正常时进resolve() -> None:
    state = _state(meili_down=_notified(30))
    decision = decide([], state, NOW)
    assert decision.resolve == [Kind.MEILI_DOWN]
    assert decision.notify == []


def test_恢复_ok转正常什么都不做() -> None:
    """`ok` + 正常 → 既不通知也不恢复。断言 `resolve` 为空是关键：
    若扫全六项枚举，会给一个从没坏过的项产出 `resolve`，
    然后 `update ... where resolved_at is null` 影响 0 行——无害但让
    `CycleReport` 的计数骗人。
    """
    decision = decide([], AlertState(), NOW)
    assert decision.resolve == []
    assert decision.notify == []


def test_恢复_从未通知过的info项仍进resolve() -> None:
    """`info` 项每次都写表、`notified_at` 永远是 `None`，但表里已有行。

    恢复时必须更新 `resolved_at`（否则那行永远挂着「未恢复」），
    但**不发恢复邮件**——对一件从未告知过的事说「已恢复」很莫名。
    这个区分由 `loop` 侧的 `notified_at is not None` 判，见
    `test_alerts_loop.py` 的恢复用例。
    """
    state = _state(
        disk_low=ItemState(notified_at=None, first_seen_at=NOW - timedelta(hours=2))
    )
    decision = decide([], state, NOW)
    assert decision.resolve == [Kind.DISK_LOW]


def test_恢复_多个项按Kind声明顺序排列() -> None:
    """`resolve` 的顺序必须可复现，否则 `CycleReport` 的日志每次不一样，
    对比两次运行看不出差异。
    """
    state = _state(
        meili_down=_notified(30),
        worker_down=_notified(30, Level.CRIT),
        backup_stale=_notified(30, Level.CRIT),
    )
    decision = decide([], state, NOW)
    order = {kind: index for index, kind in enumerate(Kind)}
    assert decision.resolve == sorted(decision.resolve, key=lambda k: order[k])


# ── 跨项抑制（判据 6）──────────────────────────────────────────


def test_跨项_db_down在时无worker_down() -> None:
    findings = [
        _finding(Kind.DB_DOWN, Level.CRIT),
        _finding(Kind.WORKER_DOWN, Level.CRIT),
    ]
    kept, dropped = apply_gates(findings)
    assert [f.kind for f in kept] == [Kind.DB_DOWN]
    assert [kind for kind, _reason in dropped] == [Kind.WORKER_DOWN]
    assert "db_down" in dropped[0][1]


def test_跨项_worker_down在时无backup两项() -> None:
    findings = [
        _finding(Kind.WORKER_DOWN, Level.CRIT),
        _finding(Kind.BACKUP_FAILED, Level.WARN),
        _finding(Kind.BACKUP_STALE, Level.CRIT),
    ]
    kept, dropped = apply_gates(findings)
    assert [f.kind for f in kept] == [Kind.WORKER_DOWN]
    assert {kind for kind, _r in dropped} == {
        Kind.BACKUP_FAILED,
        Kind.BACKUP_STALE,
    }


def test_跨项_meili_down不抑制任何项() -> None:
    """检索是降级能力，与备份、库、磁盘互不影响。抑制它会掩盖真实问题。"""
    findings = [
        _finding(Kind.MEILI_DOWN, Level.WARN),
        _finding(Kind.DISK_LOW, Level.WARN),
        _finding(Kind.BACKUP_FAILED, Level.WARN),
    ]
    kept, dropped = apply_gates(findings)
    assert len(kept) == 3
    assert dropped == []


def test_跨项_抑制是传递的_db挂掉时backup也不报() -> None:
    """`db_down` 抑制 `worker_down`，而 `worker_down` 又抑制 `backup_*`。

    因果链是传递的：库挂了 → 心跳读不到 → worker 看起来挂了 → 备份当然
    不跑。报三条只会让用户以为有三件事坏了。
    """
    findings = [
        _finding(Kind.DB_DOWN, Level.CRIT),
        _finding(Kind.WORKER_DOWN, Level.CRIT),
        _finding(Kind.BACKUP_FAILED, Level.WARN),
    ]
    kept, dropped = apply_gates(findings)
    assert [f.kind for f in kept] == [Kind.DB_DOWN]
    assert {kind for kind, _r in dropped} == {
        Kind.WORKER_DOWN,
        Kind.BACKUP_FAILED,
    }


def test_跨项_上游不在时不抑制() -> None:
    """只有 `backup_failed` 单独出现时必须报出来。

    这条防止「抑制表写反」（把 victim 当 key）：那样写的症状是
    「worker 好的时候备份失败永远不告警」——最难发现的一类错误，
    因为它只在正常时静默。
    """
    kept, dropped = apply_gates([_finding(Kind.BACKUP_FAILED, Level.WARN)])
    assert [f.kind for f in kept] == [Kind.BACKUP_FAILED]
    assert dropped == []


def test_跨项_抑制顺序与输入顺序无关() -> None:
    """`worker_down` 排在 `db_down` 之前也要能传递抑制。

    依赖输入顺序是实现这类表最容易犯的错误（`for` 里一边遍历一边判）。
    `apply_gates` 先算出「哪些 kind 触发了」再逐项判，所以顺序无关。
    """
    findings = [
        _finding(Kind.BACKUP_FAILED, Level.WARN),
        _finding(Kind.WORKER_DOWN, Level.CRIT),
        _finding(Kind.DB_DOWN, Level.CRIT),
    ]
    kept, dropped = apply_gates(findings)
    assert [f.kind for f in kept] == [Kind.DB_DOWN]
    assert {kind for kind, _r in dropped} == {
        Kind.WORKER_DOWN,
        Kind.BACKUP_FAILED,
    }


def test_跨项_decide里也做了gate_两处口径一致() -> None:
    """`checks.produce()` 与 `policy.apply_gates()` 各有一份跨项规则。

    两处必须一致：`produce` 那份拦的是「检查根本不该跑」（避免假告警进
    `findings`），`policy` 这份拦的是「两条都真的触发了」。口径漂移的表现是
    「同一场景在 `--check-once` 与真机节拍上结果不同」。
    """
    findings = [
        _finding(Kind.WORKER_DOWN, Level.CRIT),
        _finding(Kind.BACKUP_FAILED, Level.WARN),
    ]
    decision = decide(findings, AlertState(), NOW)
    assert [f.kind for f in decision.notify] == [Kind.WORKER_DOWN]


# ── next_state：抑制状态的演进 ─────────────────────────────────


def test_next_state_首次通知记notified与first_seen() -> None:
    findings = [_finding(Kind.MEILI_DOWN)]
    decision = decide(findings, AlertState(), NOW)
    updated = next_state(AlertState(), decision, findings, NOW)
    item = updated.item("meili_down")
    assert item.notified_at == NOW
    assert item.first_seen_at == NOW
    assert item.last_level is Level.WARN


def test_next_state_重发时first_seen_at沿用原值() -> None:
    """**覆盖 `first_seen_at` 会让「这件事坏了 8 小时还是 5 分钟」这个唯一
    判据丢掉。** 设计 §4.1 与时序图「图一续」都写死了这一条。
    """
    original = NOW - timedelta(hours=8)
    state = _state(
        meili_down=ItemState(
            notified_at=NOW - timedelta(hours=WARN_REPEAT_HOURS),
            first_seen_at=original,
            last_level=Level.WARN,
        )
    )
    findings = [_finding(Kind.MEILI_DOWN)]
    decision = decide(findings, state, NOW)
    assert [f.kind for f in decision.notify] == [Kind.MEILI_DOWN]

    updated = next_state(state, decision, findings, NOW)
    item = updated.item("meili_down")
    assert item.first_seen_at == original, "重发不能把 first_seen_at 改成 now"
    assert item.notified_at == NOW, "notified_at 要更新成本次通知时刻"


def test_next_state_被静默的项不改notified_at() -> None:
    """静默时**刷新 `notified_at` 等于永远不重发**——抑制窗口的计算基准
    是上次通知时刻，动了它窗口就重新开始计时。
    """
    last = NOW - timedelta(minutes=5)
    state = _state(meili_down=ItemState(notified_at=last, last_level=Level.WARN))
    findings = [_finding(Kind.MEILI_DOWN)]
    decision = decide(findings, state, NOW)
    updated = next_state(state, decision, findings, NOW)
    assert updated.item("meili_down").notified_at == last


def test_next_state_恢复后清掉该项() -> None:
    state = _state(meili_down=_notified(30))
    decision = decide([], state, NOW)
    updated = next_state(state, decision, [], NOW)
    assert "meili_down" not in updated.items
    assert updated.item("meili_down").notified_at is None


def test_next_state_info项记first_seen但不记notified() -> None:
    """`info` 项从未「通知过」，所以 `notified_at` 保持 `None`。

    若误记成非 `None`，`loop` 会在它恢复时发一封「已恢复」邮件——
    对一件从未告知过的事。
    """
    findings = [_finding(Kind.DISK_LOW, Level.INFO)]
    decision = decide(findings, AlertState(), NOW)
    updated = next_state(AlertState(), decision, findings, NOW)
    item = updated.item("disk_low")
    assert item.notified_at is None
    assert item.first_seen_at == NOW


def test_next_state_不认识的kind跳过不崩() -> None:
    """状态文件里有旧版本残留的 kind（或手改）时，`decide` 跳过它。

    清掉它要写盘，而那个值可能属于一个我们还不认识的检查项——
    跳过是唯一不做假设的选择。
    """
    state = AlertState(items={"old_kind_from_v0": ItemState(notified_at=NOW)})
    decision = decide([], state, NOW)
    assert decision.resolve == []


# ── is_suppressed 的边界 ───────────────────────────────────────


def test_is_suppressed_从未通知过返回False() -> None:
    """「首次通知」与「抑制窗口」是两件事。前者由 `decide` 用
    `notified_at is None` 短路，后者才走这里。
    """
    assert is_suppressed(ItemState(), Level.WARN, NOW) is False


def test_is_suppressed_时间倒退时按抑制处理() -> None:
    """时钟回拨（或状态文件被手改到未来）时 `now - notified_at` 是负数。

    负数本来就 `< interval`，所以会被抑制——显式写用例是为了让这个分支
    有名字：它是「永远静默」风险的唯一入口，值得知道它存在。
    """
    future = ItemState(notified_at=NOW + timedelta(hours=1))
    assert is_suppressed(future, Level.WARN, NOW) is True


def test_is_suppressed_naive时间不抛TypeError() -> None:
    """状态文件里漏了时区（人工编辑）时按 UTC 解释，不抛。"""
    naive = ItemState(notified_at=(NOW - timedelta(minutes=5)).replace(tzinfo=None))
    assert is_suppressed(naive, Level.WARN, NOW) is True


# ── 判据 5 的补充：恢复通知只在「曾真发过」时发 ───────────────────


def test_恢复_曾通知过与从未通知过的区分() -> None:
    """`decide` 的 `resolve` 只表达「这些项不再异常」，它不知道也不该知道
    「要不要发恢复邮件」。

    这里断言两者的**状态**不同：通知过的 `notified_at` 非空，从未通知过的
    为空。`loop` 据此决定发不发——把它塞进 `Decision` 会让那个类同时
    描述两件事（设计 §5.1）。
    """
    notified_state = _state(meili_down=ItemState(notified_at=NOW - timedelta(hours=1)))
    never_state = _state(
        disk_low=ItemState(notified_at=None, first_seen_at=NOW - timedelta(hours=1))
    )

    d1 = decide([], notified_state, NOW)
    d2 = decide([], never_state, NOW)

    assert d1.resolve == [Kind.MEILI_DOWN]
    assert d2.resolve == [Kind.DISK_LOW]
    assert notified_state.item("meili_down").notified_at is not None
    assert never_state.item("disk_low").notified_at is None


@pytest.mark.parametrize("level", [Level.WARN, Level.CRIT])
def test_repeat_interval返回值与config一致(level: Level) -> None:
    """`policy.repeat_interval` 必须读 `config.REPEAT_INTERVAL`，
    不能自己写一份。两份必然漂移，而漂移的表现是「邮件说 24 小时、
    实际 4 小时发一次」——没有任何地方会报错。
    """
    from kb.alerts import config

    assert repeat_interval(level) == config.REPEAT_INTERVAL[level.value]


def test_backup_failed_crit阈值是配置项不是结构() -> None:
    """设计 §9 第 7 条：改成 1 只需改 `BACKUP_FAILED_CRIT_AFTER`，
    这条用例跟着改。
    """
    assert BACKUP_FAILED_CRIT_AFTER >= 1
    from kb.alerts import checks

    warn = checks.Finding(Kind.BACKUP_FAILED, Level.WARN, "x")
    crit = checks.Finding(Kind.BACKUP_FAILED, Level.CRIT, "x")
    d_warn = decide([warn], AlertState(), NOW)
    d_crit = decide([crit], AlertState(), NOW)
    # 两者都进 notify（级别不影响「发不发」，只影响「多久重发」）。
    assert len(d_warn.notify) == 1
    assert len(d_crit.notify) == 1


def test_级别升级时抑制窗口自动缩短_同一次检查warn静默而crit重发() -> None:
    """**warn 升 crit 会让抑制窗口从 24 小时自动缩到 4 小时。**

    场景：5 小时前发过一条 `disk_low` 的 warn（当时磁盘 14 GB），现在磁盘
    掉到 4 GB，级别升为 crit。同一个 `now`、同一份状态：

    | 本轮级别 | 间隔 | 距上次 5 小时 | 结果 |
    |---|---|---|---|
    | `warn` | 24 小时 | 5 < 24 | 静默 |
    | `crit` | 4 小时 | 5 >= 4 | **重发** |

    若实现按 `last_level`（warn）取间隔，这条「已跨严重线」的信息要等到
    22 小时后才发出——而那时磁盘可能已经满了。

    实现上不需要「升级通知」的额外代码路径：`decide` 按**当前**级别取
    `repeat_interval`，而 crit 的间隔更短，于是窗口自然缩短。
    这正是「只有两张状态、一个参数」这个设计选择的回报。
    """
    five_hours_ago = NOW - timedelta(hours=5)
    state = _state(
        disk_low=ItemState(
            notified_at=five_hours_ago,
            first_seen_at=five_hours_ago,
            last_level=Level.WARN,
        )
    )

    as_warn = decide([_finding(Kind.DISK_LOW, Level.WARN)], state, NOW)
    as_crit = decide([_finding(Kind.DISK_LOW, Level.CRIT)], state, NOW)

    assert as_warn.notify == [], "warn 的窗口是 24 小时，5 小时远未到"
    assert [f.kind for f in as_crit.notify] == [Kind.DISK_LOW], (
        "crit 的窗口是 4 小时，5 小时已过——升级必须立刻重发，"
        "否则「磁盘已跨严重线」这条信息要等到 22 小时后"
    )
    assert as_crit.notify[0].level is Level.CRIT, "重发的是升级后的级别"


def test_next_state_被抑制期间记下的first_seen在真通知时被沿用() -> None:
    """**「首次通知」不等于「首次发现」。**

    worker 挂了 3 小时，`backup_failed` 在这 3 小时里一直被跨项抑制。
    它进 `silent` 时就记下了 `first_seen_at`（那时它已经坏了）。
    worker 恢复、它真的被通知时，`first_seen_at` 必须是 3 小时前而不是
    「刚刚」——否则历史行会宣称「worker 一恢复备份就坏了」。
    """
    # 第 1 轮：worker_down + backup_failed 同时出现，backup 被抑制。
    findings = [
        _finding(Kind.WORKER_DOWN, Level.CRIT),
        _finding(Kind.BACKUP_FAILED, Level.WARN),
    ]
    d1 = decide(findings, AlertState(), NOW)
    s1 = next_state(AlertState(), d1, findings, NOW)

    backup_item = s1.item("backup_failed")
    assert backup_item.notified_at is None, "被抑制 = 从没通知过"
    assert backup_item.first_seen_at == NOW, "但「已经坏了」这个事实要记下来"

    # 第 2 轮（3 小时后）：worker 恢复，backup 仍然坏 → 现在真的通知。
    later = NOW + timedelta(hours=3)
    d2 = decide([_finding(Kind.BACKUP_FAILED, Level.WARN)], s1, later)
    assert [f.kind for f in d2.notify] == [Kind.BACKUP_FAILED]
    s2 = next_state(s1, d2, [_finding(Kind.BACKUP_FAILED, Level.WARN)], later)

    item = s2.item("backup_failed")
    assert item.notified_at == later
    assert item.first_seen_at == NOW, (
        "first_seen_at 必须是 3 小时前（抑制期间就坏了），"
        "不能是「刚刚」——否则「坏了多久」这个判据丢了"
    )
