"""告警节拍线程与单轮执行（E-23 T03）。

## 为什么检查跑在 api 进程里，不在 worker 里

「worker 挂了」这条告警**必须由 worker 之外的进程发现**。检查者和被检查者是
同一进程时，那条告警永远报不出来——这是最纯粹的自指。

四个候选的代价（设计 §1.5）：

| 方案 | 结论 |
|---|---|
| **api 进程内节拍线程** | **采用**。零新增 supervisor 程序；已有连接池与 lifespan；`health.py` 的五项判据现成可复用 |
| worker 进程内 | 淘汰：`worker_down` 永远报不出来 |
| 独立 `kb-alertd` | 淘汰：自指只上移一层没消失，代价是多一份 `PgConfig` / Meili 配置装配 + 40–60 MB 常驻内存 |
| api 与 worker 双向检查 | 淘汰：两个进程都写 `alerts` → 抑制状态必须进 PG → PG 挂了抑制彻底失效 |

**「api 挂了谁来告警？」→ 不需要。** api 是用户唯一入口，它挂了的表观是
「App 打不开」，这比任何推送都直接，且用户此刻正好在手边。给一个已经会响的
铃铛再装一个铃铛，收益是负的（多一条误报路径）。supervisor 的
`autorestart=true` + `startsecs=5` 会在 5 秒内拉起它。

**「平板整体死了？」→ 没人能告警，这是硬盲区。** 无公网 IP 就没有外部监控者。
不做任何假装能解决的包装——不写「如果长时间没收到邮件请检查」，
因为「长时间」不可定义，且这条提示本身也需要一个渠道才能送到用户。

## 九步顺序（顺序写错会出现假告警，设计 §5.3）

```
① 取 now
② 跨项门控：先查 db_ok → False 时只产出 db_down（在 checks.produce 里）
③ 六项检查，每项独立 try/except
④ 跨项抑制：worker_down 在 → 丢弃 backup_*（在 policy.decide 里）
⑤ policy.decide(findings, state, now)   ← 纯函数
⑥ 对 decision.notify 逐条：record → send → 回填 notified
⑦ 对 decision.resolve 逐条：send(已恢复) → resolve
⑧ state.save（**一次**原子写，不是每条一次）
⑨ 记一条 INFO 摘要日志
```

**为什么 ⑧ 只写一次**：每条告警写一次文件时，第 3 条的写失败会让前 2 条的状态
与第 3 条不一致，而下一次检查会按「前 2 条已通知过」抑制——于是第 3 条被
永久静默。一次写整个 `AlertState` 没有这个中间态。

## db_down 那条告警写不进 PG——这不是 bug

PG 挂了 `insert into alerts` 必然失败。那一行**永远不会有**。它只能落日志
与邮箱。这是物理事实（设计 §0 第 6 条），不要为了「统一」而假装能写。
`run_once` 把它记进 `CycleReport.errors` 并继续发信、继续写本地状态文件
——后者正是抑制状态不能存 PG 的全部理由。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from . import config
from .checks import Finding, Kind, Level, Probes, produce
from .notify import Notifier
from .policy import Decision, decide, next_state
from .state import load_state, save_state

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CycleReport:
    """`run_once()` 的返回值。`scripts/kb_alert.py --check-once` 直接打印它。

    五个字段各自回答一个问题：`findings` = 有什么坏了；`decision` = 系统
    决定说还是不说；`recorded` = 写了几行；`notified` = 真发出去几条；
    `errors` = 哪几步没做成。

    `recorded` 与 `notified` 分开是必须的：无渠道时 `recorded` 会大于 0 而
    `notified` 恒为 0，这个组合**正是降级路径的指纹**。
    """

    findings: list[Finding] = field(default_factory=list)
    decision: Decision = field(default_factory=Decision)
    recorded: int = 0
    notified: int = 0
    errors: list[str] = field(default_factory=list)


class AlertStore(Protocol):
    """写 `alerts` 表所需的三个动作。**由装配层注入**，不是 store 模块本身。

    ## 为什么是 Protocol 而不是 `import kb.store.alerts`

    `layer_rules.toml` 把 `kb/alerts/` 登记为「不得 import `kb.store`」，而
    `eng_checks --arch` 会真的拦下来。这条边界不是形式主义：`kb/store` 是
    写库层，告警层一旦直接 import 它，「改表结构」与「改告警阈值」就变成
    同一件事，而抑制状态「必须存本地 JSON 而不是 PG」这个结构选择也会被
    顺手破坏（`db_down` 时抑制状态若读库，就是一天 288 封邮件）。

    Protocol 而不是 ABC：`kb/api/app.py` 的实现类不需要继承任何东西，
    结构匹配即可。测试里传一个假的（只记调用）也不用 import 生产代码。

    三个方法而不是把 `conn` 也传进来：那会把「连接从哪来」泄漏到告警层，
    而 `--status` 与 `run_once` 需要的是不同生命周期的连接。
    """

    def record(
        self,
        *,
        kind: str,
        level: str,
        message: str,
        detail: dict[str, object],
        first_seen_at: datetime,
        notified: bool,
    ) -> int:
        """插一行，返回新行 id。**失败应返回 0 而不是抛**（见 `_record_one`）。"""
        ...

    def mark_notified(self, *, alert_id: int) -> int:
        """回填 `notified = true`，返回受影响行数。"""
        ...

    def resolve(self, *, kind: str, at: datetime) -> int:
        """把某类的未恢复行标成已恢复，返回受影响行数。"""
        ...


def _record_one(
    store: AlertStore,
    finding: Finding,
    *,
    first_seen_at: datetime,
) -> tuple[int, str | None]:
    """落库一条。返回 `(新行 id, 错误消息)`。**失败不抛**。

    先落库后发送（设计 §5.3 第 ⑥ 步的理由）：反过来的话，发送成功但落库失败
    时用户收到了邮件而表里没有，`resolved_at` 永远不会有那一行、首页横幅不会亮
    ——「打扰过你但不承认」。先落库最坏是「表里有、邮件没到」，而
    `notified=false` 让这种情况可查。

    **`db_down` 时这里必然失败**，这是预期行为（见模块注释最后一节）。
    """
    try:
        new_id = store.record(
            kind=finding.kind.value,
            level=finding.level.value,
            message=finding.message,
            detail=finding.detail,
            first_seen_at=first_seen_at,
            notified=False,
        )
        return new_id, None
    except Exception as exc:  # noqa: BLE001 库挂了要留下告警，不能让整轮崩掉
        detail = f"{finding.kind}: 落库失败（{type(exc).__name__}: {exc}）"
        # ERROR 级别：`alerts` 表里不会有这一行，日志是它唯一的持久痕迹。
        log.error("告警落库失败，本行只存在于日志与邮箱：%s", detail)
        return 0, detail


def _mark_notified(store: AlertStore, alert_id: int) -> str | None:
    """回填 `notified=true`。返回错误消息或 `None`。"""
    try:
        store.mark_notified(alert_id=alert_id)
        return None
    except Exception as exc:  # noqa: BLE001 回填失败不该让邮件变成没发过
        return f"回填 notified 失败（id={alert_id}，{type(exc).__name__}: {exc}）"


def _resolve_one(store: AlertStore, kind: Kind, at: datetime) -> int:
    """标成已恢复，返回受影响行数。库挂了返回 0（不抛）。"""
    try:
        return store.resolve(kind=kind.value, at=at)
    except Exception as exc:  # noqa: BLE001 恢复通知已发出，落库失败只记日志
        log.error("告警恢复落库失败（%s）：%s: %s", kind, type(exc).__name__, exc)
        return 0


def run_once(
    store: AlertStore,
    probes: Probes,
    notifier: Notifier,
    *,
    state_path: Path | None = None,
    now: datetime | None = None,
) -> CycleReport:
    """跑一个完整检查周期。**异常一律在这里吞掉并记进 `errors`**。

    `alert_loop` 外面还有一层兜底（照 `kb/backup/scheduler.py::backup_loop` 的
    双层写法）：告警节拍失败不得让 api 退出——api 还在提供网页，退出只会让
    用户连「打开网页看看」这条路也断掉。

    `now` 可为 None（生产），也可由测试注入。注入的是**同一个值**贯穿九步：
    每一步各取一次 `datetime.now()` 会让「首次发现」与「记录的通知时刻」
    差几毫秒，而 `first_seen_at` 与 `notified_at` 一旦不等，抑制窗口的计算
    基准就漂了。
    """
    moment = now or probes.now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    errors: list[str] = []

    # ③ 六项检查（② 的跨项门控在 produce 内部）。
    try:
        findings = produce(probes)
    except Exception as exc:  # noqa: BLE001 produce 内部已逐项兜底，这里是最后防线
        log.exception("告警检查阶段整体失败，本轮只记录不通知")
        return CycleReport(errors=[f"检查阶段失败（{type(exc).__name__}: {exc}）"])

    # ④⑤ 跨项抑制 + 抑制窗口判定（纯函数）。
    state = load_state(state_path)
    try:
        decision = decide(findings, state, moment)
    except Exception as exc:  # noqa: BLE001 纯函数不该抛，抛了说明状态文件里是脏数据
        log.exception("告警决策阶段失败，本轮不通知")
        return CycleReport(
            findings=findings,
            errors=[f"决策阶段失败（{type(exc).__name__}: {exc}）"],
        )
    for kind, reason in decision.silent:
        log.debug("静默：%s — %s", kind, reason)

    # ⑥ 逐条：record → send → 回填 notified。
    recorded = 0
    notified = 0
    for finding in decision.notify:
        item = state.item(finding.kind.value)
        # `first_seen_at` 沿用原值；首次发现时用本轮的时刻。
        first_seen = item.first_seen_at or moment
        alert_id, error = _record_one(store, finding, first_seen_at=first_seen)
        if error:
            errors.append(error)
        else:
            recorded += 1
        if notifier.send(finding, now=moment):
            notified += 1
            if alert_id > 0:
                backfill_error = _mark_notified(store, alert_id)
                if backfill_error:
                    errors.append(backfill_error)

    # ⑦ 逐条：send(已恢复) → resolve。**只在「曾真发过触发通知」时发恢复**。
    for kind in decision.resolve:
        item = state.item(kind.value)
        if item.notified_at is not None:
            notifier.send(
                Finding(
                    kind=kind,
                    level=item.last_level or Level.WARN,
                    message=f"已恢复：{kind} 不再异常。",
                    detail={"resolved": True},
                ),
                now=moment,
            )
        # 无论发不发恢复通知，都要更新 `resolved_at`：从未告知过的 info 项
        # 也要把那行收尾，否则它永远挂在「未恢复」里（设计 §5.1 的注释）。
        affected = _resolve_one(store, kind, moment)
        log.info("告警恢复：%s（更新 %d 行）", kind, affected)

    # ⑧ **一次**原子写整个 AlertState。**状态没变就不写**：
    # 全绿时（或全部处于抑制窗口内）每 5 分钟写一次盘，一天 288 次，
    # 而内容一个字都没变——那是把闪存无意义地磨掉（时序图「图一」的注释）。
    try:
        new_state = next_state(state, decision, findings, moment)
        if new_state != state:
            save_state(new_state, state_path)
    except Exception as exc:  # noqa: BLE001 写状态失败只影响下一轮的抑制判断
        errors.append(f"抑制状态写盘失败（{type(exc).__name__}: {exc}）")
        log.exception("抑制状态写盘失败：下一轮可能重复通知，但告警本身不受影响")

    report = CycleReport(
        findings=findings,
        decision=decision,
        recorded=recorded,
        notified=notified,
        errors=errors,
    )
    # ⑨ 摘要日志。**INFO 且一行**：5 分钟一次、一天 288 行，
    # 每项一条会变成 1728 行，真正有用的那条被埋掉。
    _log_summary(report)
    return report


def _log_summary(report: CycleReport) -> None:
    """一条 INFO 摘要。

    `findings` 全空时仍记一条——「检查跑过且一切正常」与「检查没跑」在日志里
    必须能区分，否则「告警系统三天没说话」是一个无法排查的状态。
    """
    kinds = ",".join(str(f.kind) for f in report.findings) or "无"
    if report.findings:
        log.info(
            "告警周期：发现 %d 项（%s），通知 %d 条，落库 %d 行，恢复 %d 项%s",
            len(report.findings),
            kinds,
            report.notified,
            report.recorded,
            len(report.decision.resolve),
            f"，错误 {len(report.errors)} 条" if report.errors else "",
        )
    else:
        log.info("告警周期：6 项检查全部正常")


def alert_loop(
    store: AlertStore,
    probes: Probes,
    notifier: Notifier,
    stop: threading.Event,
    *,
    tick_seconds: float | None = None,
    state_path: Path | None = None,
) -> None:
    """节拍线程主体。形状与 `purge_loop` / `backup_loop` 相同：
    `stop.wait()` 返回 `True` 即退出。

    **第一个 tick 立刻执行**（不等一个周期）：启动时就该知道当前有没有问题。
    这与 `backup_loop` 的「启动不无条件跑」不同，理由是两者的动作代价不同
    ——备份会写快照，检查只是一次读。

    `tick_seconds` 由 `config.tick_seconds()` 给（`KB_ALERT_TICK_SECONDS`
    可覆盖，只给测试与排查用，生产不设，设计 §6 判据 2b）。
    """
    interval = tick_seconds if tick_seconds is not None else config.tick_seconds()
    log.info(
        "告警节拍启动：每 %d 秒检查一次，6 项检查（%s）",
        int(interval),
        ", ".join(kind.value for kind in Kind),
    )
    while True:
        try:
            run_once(store, probes, notifier, state_path=state_path)
        except Exception:  # noqa: BLE001 双层兜底的第二层，节拍必须活着
            log.exception("告警节拍出错，%d 秒后继续", int(interval))
        if stop.wait(interval):
            return


__all__ = [
    "AlertStore",
    "CycleReport",
    "alert_loop",
    "run_once",
]
