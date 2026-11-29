"""去重、抑制、跨项门控与级别决策——**全部是纯函数**（E-23 T02）。

## 为什么必须是纯函数

`decide(findings, state, now)` 三个输入、一个输出，不读盘不写盘不取时间。
测试给三个值就能断言「该不该通知」，不需要跑事件循环、注入时钟、等 tick。

对照方案是 `apscheduler` 的 `IntervalTrigger`：它确实能做「每 5 分钟一次、
错过不补」，但要断言「4 小时后该重发」得先跑事件循环。本项目已经有两条
节拍线程（`purge_loop` / `backup_loop`），第三条用同一形状，装配代码是
复制粘贴级（设计 §7 复用调研的取舍）。

## 两状态，不引入第三状态

| `notified_at` | 语义 | 存成状态吗 |
|---|---|---|
| `None` | `ok`：没通知过，或已恢复并被清空 | 是（这就是「不在抑制窗口」） |
| 非 `None` | `firing`：上次通知是这个时刻 | 是 |

「抑制窗口过了没有」**不存**：它由 `now - notified_at >= repeat_interval(level)`
算出来。存成第三状态只多一个「状态与时间不一致」的故障源。

## 算术先摆出来（为什么必须有抑制）

一天 288 次检查。一个持续 3 小时的故障不抑制就是 36 条通知。手机上 36 封
同主题邮件的结果是**用户把发件人加进黑名单**——于是下一次真正的新故障也
收不到。抑制不是为了省事，是为了让告警长期有效（设计 §1.4）。

## 跨项抑制：一个原因不该报两条

| 上游故障触发中 | 被抑制 | 为什么 |
|---|---|---|
| `db_down` | `worker_down` | 心跳存在 `settings` 表，库连不上就读不到 → 必然误报，且是假的 |
| `worker_down` | `backup_failed` / `backup_stale` | 备份节拍跑在 worker 里，worker 不在 = 备份不跑。两条不增加信息 |
| `meili_down` | **不抑制任何项** | 检索是降级能力，与备份、库、磁盘互不影响。抑制它会掩盖真实问题 |

`db_down → worker_down` 这一条在 `checks.produce()` 里已经拦掉了（检查根本
不跑，因为那条假告警的 `message` 会写「worker 已 X 分钟没心跳」，而真相是
读不到心跳）。这里再留一份是为了 `apply_gates` 能被单独测试与调用——
两处口径必须一致，`tests/test_alerts_policy.py` 有一条用例断言它。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .checks import Finding, Kind, Level
from .config import REPEAT_INTERVAL
from .state import AlertState, ItemState

#: 跨项抑制表：键在，值里的项全部丢弃。
#:
#: **只写「真实触发」的抑制，不写「可能相关」的**：`meili_down` 不出现在任何
#: 键上（不抑制任何项），`disk_low` 也不抑制任何项——磁盘满与备份失败可能是
#: 因果，但「备份失败 + 磁盘将满」两条一起看才能判断该先清什么。抑制掉其中
#: 一条会让人对着「磁盘将满」发愁而不知道备份已经坏了。
_GATE: dict[Kind, tuple[Kind, ...]] = {
    Kind.DB_DOWN: (Kind.WORKER_DOWN,),
    Kind.WORKER_DOWN: (Kind.BACKUP_FAILED, Kind.BACKUP_STALE),
}


@dataclass(frozen=True)
class Decision:
    """`decide()` 的返回值。

    `silent` 带一句「为什么不说」——排查「为什么没收到告警」时，这条比
    `notify` 更有用：`notify` 为空可能意味着「一切正常」，也可能意味着
    「坏了但被静默了」，只有 `silent` 能区分。
    """

    #: 本次要发通知（并落库）的项。
    notify: list[Finding] = field(default_factory=list)
    #: 本次要标成已恢复的项。包含「从未通知过的 info 项」——要更新
    #: `resolved_at`，但不发恢复邮件（见 `decide` 的注释）。
    resolve: list[Kind] = field(default_factory=list)
    #: 被抑制/静默的项及原因。`(kind, 原因)`。
    silent: list[tuple[Kind, str]] = field(default_factory=list)


def repeat_interval(level: Level) -> timedelta | None:
    """该级别的重复通知间隔。`None` 表示**从不推送**（`info`）。

    键用 `level.value` 而不是 `level` 本身：`config.REPEAT_INTERVAL` 的键是
    字符串（与状态文件里存的一致）。`Level` 是普通 `Enum` 不是 `StrEnum`，
    拿枚举对象去 `dict[str, ...]` 里查不到——这个错会表现成「所有项都被当成
    `info` 从不推送」，静默且致命。
    """
    return REPEAT_INTERVAL.get(level.value)


def is_suppressed(item: ItemState, level: Level, now: datetime) -> bool:
    """该项现在是否处于抑制窗口内（= 不该再打扰）。

    三种情况返回 `True`：
    1. 从未通知过但**也不该通知**（`info` 级，`repeat_interval` 为 `None`）
       ——不对，从未通知过时应该放行首次通知。这一条见下面的实现。
    2. 通知过，且距上次通知未达间隔。
    3. 通知时刻在未来（时钟回拨 / 状态文件被手改）——按「刚通知过」处理，
       否则时间倒退会让 `now - notified_at` 是负数，永远 `< interval`，
       也就是永远抑制。等等：负数是 `< interval`，所以本来就抑制，
       显式写出来只是为了让这个分支有名字。

    实际实现只判第 2/3 种：第 1 种由 `decide` 在调用前用 `notified_at is None`
    短路掉，因为「首次通知」与「抑制窗口」是两件事。
    """
    if item.notified_at is None:
        return False
    interval = repeat_interval(level)
    if interval is None:
        # `info` 从不推送。它没有「首次通知」这回事，`notified_at` 永远是 None，
        # 走到这里说明状态文件被人手改过；按抑制处理（不发）是最安全的方向。
        return True
    last = item.notified_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return moment - last < interval


def suppressed_reason(item: ItemState, level: Level, now: datetime) -> str:
    """抑制原因的**人话**，进 `Decision.silent` 与 debug 日志。

    单独成函数而不是在 `is_suppressed` 里拼字符串：`is_suppressed` 会被
    `--status` 之类的只读路径调用很多次，那里不需要造字符串。
    """
    if item.notified_at is None:
        return "从未通知过"
    interval = repeat_interval(level)
    if interval is None:
        return f"{level} 级别从不推送"
    last = item.notified_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    elapsed = moment - last
    total = int(interval.total_seconds() // 60)
    return (
        f"距上次通知 {elapsed.total_seconds() / 60:.0f} 分钟，"
        f"{level} 每 {total} 分钟重发"
    )


def apply_gates(
    findings: list[Finding],
) -> tuple[list[Finding], list[tuple[Kind, str]]]:
    """跨项抑制：丢被抑制的项，返回 `(保留, [(被丢的 kind, 原因)])`。

    **只在「上游真的在这一轮的 findings 里」时抑制**。不查数据库、不看历史：
    一轮检查是一个快照，跨轮的状态判断会让「worker 恢复了但 backup_failed
    还在」这类情形被错误地继续静默。

    `db_down` 自己永远不会被丢（它不在任何值里）。顺序无关：先算出「哪些
    kind 触发了」，再逐项判，避免「db_down 排在 worker_down 之后就被漏掉」
    这种依赖输入顺序的错误。
    """
    present = {f.kind for f in findings}
    dropped: dict[Kind, str] = {}
    for upstream, victims in _GATE.items():
        if upstream not in present:
            continue
        for victim in victims:
            # 只记**真的在本轮 findings 里**的被抑制项。记一个根本没出现的
            # victim 会让 `Decision.silent` 里出现「backup_stale 被抑制」而它
            # 本来就没坏——读日志的人会以为它坏了，而 `silent` 的存在意义
            # 恰恰是排查「为什么没收到告警」时区分「正常」与「被静默」。
            if victim not in present:
                continue
            # 上游自己也可能被别的项抑制（`db_down` → `worker_down`，而
            # `worker_down` 又想抑制 `backup_*`）。因果链是传递的：
            # `backup_*` 仍然算被抑制，而 `setdefault` 保留第一个写入的原因
            # （`db_down` 在 `_GATE` 里排在前面），于是原因指向真正的根因。
            dropped.setdefault(
                victim, f"{upstream} 触发中，同一原因的连带项不再单独告警"
            )
    kept = [f for f in findings if f.kind not in dropped]
    return kept, [(kind, reason) for kind, reason in dropped.items()]


def decide(findings: list[Finding], state: AlertState, now: datetime) -> Decision:
    """纯函数：给「本轮发现」「抑制状态」「当前时刻」，答「该通知什么、该恢复什么」。

    逐项规则（设计 §5.1 的五种情形，第六种「ok + 正常」什么都不做）：

    | 状态 | 本轮 | 动作 |
    |---|---|---|
    | `ok`（`notified_at is None`） | 异常 | 通知（`info` 除外）+ 记 `notified_at` |
    | `firing` | 异常，未到间隔 | 静默，进 `silent` |
    | `firing` | 异常，已到间隔 | 再通知一次 |
    | `firing` | 正常 | 进 `resolve` |
    | `ok` | 正常 | 什么都不做 |

    ## `info` 项：写表但从不推送

    `info` 的 `notified_at` 永远是 `None` 而状态是 `firing`（表里已经有行）。
    恢复时它**仍然进 `resolve`**（要更新 `resolved_at`，否则那行永远挂着），
    但 `loop` 侧会用 `notified_at is not None` 判断要不要发「已恢复」邮件——
    对一件从未告知过的事说「已恢复」很莫名。

    这个区分放在 `loop` 而不是这里：`Decision.resolve` 只表达「这些项不再异常」，
    它不知道也不该知道「要不要发邮件」。`loop` 从 `state` 里能读到
    `notified_at`，而 `decide` 的返回值里塞一个「发不发恢复邮件」的字段
    会让 `Decision` 同时描述两件事。

    ## 为什么先 gate 再逐项判

    `apply_gates` 必须在抑制判断**之前**：被抑制的项根本不该进入抑制状态机
    （它的 `notified_at` 不该被刷新）。反过来的话，`worker_down` 恢复时
    `backup_failed` 会因为「上游抑制期间它的 notified_at 被刷新过」而继续静默，
    直到它自己的 24 小时窗口重新走完。
    """
    kept, gated = apply_gates(findings)
    silent: list[tuple[Kind, str]] = [(kind, reason) for kind, reason in gated]

    current = {f.kind for f in kept}
    notify: list[Finding] = []
    for finding in kept:
        item = state.item(finding.kind.value)
        if item.notified_at is None:
            # 首次发现。`info` 级也走到这里，但不进 notify——见下。
            if finding.level is Level.INFO:
                silent.append((finding.kind, f"{finding.level} 级别只记录不推送"))
                continue
            notify.append(finding)
            continue
        if is_suppressed(item, finding.level, now):
            silent.append((finding.kind, suppressed_reason(item, finding.level, now)))
            continue
        notify.append(finding)

    # 恢复：状态里有记录、但本轮不再异常。
    #
    # `state.items` 而不是「六项枚举全扫」：只有出现过的项才可能在
    # `firing`。扫全枚举会给一个从没坏过的项产出 `resolve`，然后
    # `update alerts ... where resolved_at is null` 影响 0 行——无害但会让
    # `CycleReport` 的计数骗人。
    resolve: list[Kind] = []
    for raw_kind in state.items:
        try:
            kind = Kind(raw_kind)
        except ValueError:
            # 状态文件里有不认识的 kind（旧版本残留 / 手改）。跳过而不是清掉：
            # 清掉要写盘，而这个值可能属于一个我们还不认识的检查项。
            continue
        if kind in current:
            continue
        resolve.append(kind)
    # 保持稳定顺序：`Kind` 的声明顺序，让测试与日志可复现。
    order = {kind: index for index, kind in enumerate(Kind)}
    resolve.sort(key=lambda kind: order[kind])

    return Decision(notify=notify, resolve=resolve, silent=silent)


def next_state(
    state: AlertState, decision: Decision, findings: list[Finding], now: datetime
) -> AlertState:
    """算出本轮的**新抑制状态**（不写盘，`loop` 负责一次原子写）。

    规则：

    - 进了 `notify` 的项：`notified_at = now`；`first_seen_at` **沿用原值**
      （首次发现时就是 `now`）。`last_level` 更新成本轮级别。
    - 在 `firing` 但本轮被静默的项：什么都不改（`notified_at` 保持上次通知时刻，
      这是抑制窗口的计算基准；刷新它等于永远不重发）。
    - `info` 项（本轮异常但不推送）：记 `first_seen_at` 与 `last_level`，
      `notified_at` 保持 `None`——它从未「通知过」。
    - 进 `resolve` 的项：从 `items` 里删掉，等于回到 `ok`。

    ## `first_seen_at` 沿用原值，但**没东西可沿用时按本轮异常给**

    `alerts.first_seen_at` 不能在每次重发时变成「刚刚开始坏的」——那样
    「这件事坏了 8 小时还是 5 分钟」这个唯一判据就丢了（设计 §4.1 与时序图
    「图一续」的 `first_seen_at = 沿用原值` 都是这条）。

    但「首次通知」不等于「首次发现」。跨项抑制期间的项就是反例：
    worker 挂了 3 小时，`backup_failed` 在这 3 小时里一直被抑制，它进
    `silent` 时就记下了 `first_seen_at`（那时它已经坏了），所以 worker 一恢复、
    它真的被通知时，`first_seen_at` 是「3 小时前」而不是「刚刚」——这才是
    诚实的读数。若沿用 `or now`，它会宣称「worker 一恢复备份就坏了」。
    """
    was_silent = {kind for kind, _reason in decision.silent}
    by_kind = {f.kind: f for f in findings}
    updated = state
    for finding in decision.notify:
        existing = state.item(finding.kind.value)
        # `first_seen` 优先取状态里的（可能是被抑制期间记下的），
        # 其次取 `findings` 的顺序回退（同一轮里已被 `silent` 覆盖过的情况），
        # 最后才是 `now`。三段里只有最后一段是「真的第一次发现」。
        updated = updated.with_item(
            finding.kind.value,
            ItemState(
                notified_at=now,
                first_seen_at=existing.first_seen_at or now,
                last_level=finding.level,
            ),
        )
    # 异常但没通知的项（`info`，或本次被静默）：维护 first_seen_at 与级别。
    #
    # 这里也顺带覆盖了「被跨项抑制的项」：它的 notified_at 保持 `None`（下次
    # 不再被抑制时会立刻作为首次发现通知），而 first_seen_at 记下「它在
    # worker 挂掉期间就已经坏了」这个事实——这是诚实的，比事后宣称
    # 「worker 一恢复备份就坏了」更接近真相。
    for silent_kind in was_silent:
        silent_finding = by_kind.get(silent_kind)
        if silent_finding is None:
            continue
        existing = state.item(silent_kind.value)
        updated = updated.with_item(
            silent_kind.value,
            ItemState(
                notified_at=existing.notified_at,
                first_seen_at=existing.first_seen_at or now,
                last_level=silent_finding.level,
            ),
        )
    for kind in decision.resolve:
        updated = updated.without_item(kind.value)
    return updated


__all__ = [
    "Decision",
    "apply_gates",
    "decide",
    "is_suppressed",
    "next_state",
    "repeat_interval",
    "suppressed_reason",
]
