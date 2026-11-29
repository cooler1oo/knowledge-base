"""每日 22:30 的备份节拍（E-24 T03）。

## 照 `kb/worker/purge.py` 的模式，但有一处**必须相反**

`purge_loop` 启动时立刻跑一次，理由写在它自己的注释里：停机多天后起来不清，
用户看到半年前的东西躺在回收站。备份反过来——**启动时不立刻跑**：

| 情形 | 启动就跑的后果 |
|---|---|
| 调试时反复重启 worker | 每次重启一个快照。一天重启 20 次就是 20 个内容几乎相同的快照，仓库里「哪一份是今天 22:30 的」变得不可辨 |
| supervisor `autorestart=true` + 启动即崩 | 崩溃循环里无限刷快照，直到仓库锁住 |
| 用户白天主动重启一次 | 22:30 那次变成「今天第二次」，`last_success` 被提前写入 |

所以这里改成两条独立规则，任一成立才跑：

1. **到了 22:30**（本地时间），且今天还没成功过 → 跑。
2. **距上次成功超过 26 小时** → 跑（启动时也适用）。

第 2 条是「停机多天」的兜底：平板关机三天再开，第 1 条要等到当天 22:30，
而第 2 条会在启动后一个节拍内就补上。这比「启动就跑」精确：它只在**真的
欠了一次备份**时跑，而不是「每次启动都跑」。

## 为什么不用 apscheduler

`kb/worker/purge.py` 的表格里已经留了话：「技术方案 §6.5 的 22:30 备份才是
它（apscheduler）的场景，那时一并引入」。本轮实测后的结论仍然是不引入：

- 需要的能力只有「每天 22:30」+「错过补偿」。后一条 apscheduler 的
  `misfire_grace_time` 做得比这里好，但它要一个 jobstore、一个配置面，
  而这里的状态文件本来就要有（`state.py` 的两个理由）。
- 更重要的是**可测**：`should_run_now(state, now)` 是纯函数，给定
  `(上次成功时间, 当前时间, 今天是否成功)` 就能断言「该不该跑」。
  换成 scheduler 对象，测试要先跑事件循环、注入时钟、等 tick。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config
from .runner import (
    BackupError,
    BackupOptions,
    last_success_age_hours,
    record_failure,
    run_backup,
)
from .state import BackupState, load_state

log = logging.getLogger(__name__)

#: 连续失败多少次之后日志降级成 WARNING（仍每天记一条）。
#: 3 次：一天的失败可能是平板正好在重启，两天的可能是 PG 没起，
#: 三天的就该有人看一眼了。
NOISY_FAILURES = 3


def _local_time(now: datetime) -> datetime:
    """把任意时刻转成本地时间（`DISPLAY_TZ`）。

    **必须有这一步**：容器内系统时区是 UTC（实测 `date +%Z` → `UTC`），
    直接比 `now.hour == 22` 会在北京时间早上 6 点跑。
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ZoneInfo(config.DISPLAY_TZ))


def is_due(state: BackupState, now: datetime) -> bool:
    """今天 22:30 之后跑过没有。**只看成功的**。

    「跑过」的判据是 `state.last_success` 的本地日期 == `now` 的本地日期。
    用 `attempts_today() == 0` 是错的：一次失败也算「尝试过」，那样晚上
    22:30 那次失败之后就再也不会自动重试，直到明天。

    `now` 早于 22:30 时返回 `False`——今天的窗口还没到。
    """
    local = _local_time(now)
    if (local.hour, local.minute) < (config.BACKUP_HOUR, config.BACKUP_MINUTE):
        return False
    last = state.success_at()
    if last is None:
        return True
    return _local_time(last).date() != local.date()


def is_stale(state: BackupState, now: datetime) -> bool:
    """距上次成功是否超过 `STALE_AFTER_HOURS`。从未成功过算「是」。"""
    age = last_success_age_hours(state, now=now)
    if age is None:
        return True
    return age > config.STALE_AFTER_HOURS


def should_run_now(state: BackupState, now: datetime) -> tuple[bool, str]:
    """该不该现在跑，以及为什么。返回值第二个元素直接进日志。

    **两个「不该跑」的理由要分开说**，否则排查时没法区分「今天已经备过了」
    与「还没到 22:30」——前者正常，后者说明时间算错了。
    """
    if is_stale(state, now):
        age = last_success_age_hours(state, now=now)
        if age is None:
            return True, "从未成功备份过，补跑一次"
        return (
            True,
            f"距上次成功备份已 {age:.0f} 小时（超过 {config.STALE_AFTER_HOURS} 小时），补跑一次",
        )

    if is_due(state, now):
        return (
            True,
            f"已到每日 {config.BACKUP_HOUR:02d}:{config.BACKUP_MINUTE:02d}，执行今日备份",
        )

    attempts = state.attempts_today(now)
    if attempts > 0 and state.last_error:
        # 今天试过但没成功，且还没到 26 小时兜底线。等下一个重试窗口。
        return (
            False,
            f"今天已尝试 {attempts} 次未成功，等待重试窗口：{state.last_error}",
        )
    return False, "今天已备份过，或还没到执行时刻"


def retry_allowed(state: BackupState, now: datetime) -> bool:
    """失败后的重试间隔是否已过。避免每 60 秒刷一条同样的错误。

    **这条与 `should_run_now` 分开**：`should_run_now` 回答「今天这件事做了吗」，
    这条回答「现在能不能再试一次」。混在一起的话，「今天没成功」和「30 分钟内
    刚试过」两种情形会互相矛盾。

    今天的尝试次数为 0（跨天、或从未试过）时永远允许——这时等间隔没有意义。
    """
    if state.attempts_today(now) == 0:
        return True
    last = state.attempt_at()
    if last is None:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return moment - last >= timedelta(minutes=config.MIN_RETRY_GAP_MINUTES)


def minutes_since_attempt(state: BackupState, now: datetime) -> float | None:
    """距上次尝试的分钟数。从未尝试过返回 `None`。

    单独成函数是为了让跳过日志能说「刚试过 12 分钟，还要等 18 分钟」——
    只打印「30 分钟内刚试过（间隔 30 分钟）」是两个常量相乘，没有信息量，
    看日志的人无法判断「下一次什么时候会再试」。
    """
    last = state.attempt_at()
    if last is None:
        return None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return (moment - last).total_seconds() / 60.0


class BackupScheduler:
    """把状态、判断、执行三件事串起来的对象。

    **状态常驻内存、每次改完落盘**：`load_state()` 每次都读盘会有频率问题
    （60 秒一次可接受），但更重要的是「判断用的状态」与「写入的状态」必须
    是同一份，否则同一次 tick 里可能读到旧值。内存持有 + 落盘两手都做。
    """

    def __init__(
        self,
        options: BackupOptions | None = None,
        *,
        state: BackupState | None = None,
    ) -> None:
        self.options = options or BackupOptions()
        self._state_path = self.options.state_file or config.state_file_default()
        self._state = state if state is not None else load_state(self._state_path)

    @property
    def state(self) -> BackupState:
        return self._state

    def tick(self, now: datetime | None = None) -> bool:
        """跑一次判断与（可能）执行。返回「本次是否真的备份了」。

        异常一律在这里吞掉并记日志。与 `purge_loop` 同一立场：备份失败不该让
        worker 退出——worker 还在干活，退出只会让内容入库也停掉。
        """
        moment = now or datetime.now(timezone.utc)
        run, reason = should_run_now(self._state, moment)
        if not run:
            log.debug("备份跳过：%s", reason)
            return False
        if not retry_allowed(self._state, moment):
            waited = minutes_since_attempt(self._state, moment)
            left = config.MIN_RETRY_GAP_MINUTES - waited if waited is not None else 0.0
            log.debug(
                "备份跳过：%.0f 分钟前刚试过，还需等 %.0f 分钟才允许重试",
                waited if waited is not None else 0.0,
                max(left, 0.0),
            )
            return False

        log.info("开始备份：%s", reason)
        try:
            run_backup(self.options, state=self._state, now=moment)
        except BackupError as exc:
            self._state = record_failure(
                exc, options=self.options, state=self._state, now=moment
            )
            self._log_failure(exc)
            return False
        except Exception as exc:  # noqa: BLE001 非预期异常同样不该让 worker 退出
            wrapped = BackupError("unexpected", f"{type(exc).__name__}: {exc}")
            self._state = record_failure(
                wrapped, options=self.options, state=self._state, now=moment
            )
            log.exception("备份出现未预期的错误（已记录，节拍继续）")
            return False

        # run_backup 已经写盘，这里只把内存状态刷新成落盘后的值
        self._state = load_state(self._state_path)
        return True

    def _log_failure(self, error: BackupError) -> None:
        """失败日志分级。

        前两次用 ERROR（要看得到），从第三次起降成 WARNING 并带一句「已连续
        N 次」——持续失败时一天一条就够了，刷屏会把真正的新错误埋掉。
        """
        count = self._state.consecutive_failures
        message = "备份失败（第 %d 次连续失败）：%s"
        if count >= NOISY_FAILURES:
            log.warning(message, count, error)
            log.warning(
                "  已连续失败 %d 次，最后一次成功：%s。"
                "备份目录与数据库都需要人工看一眼。",
                count,
                self._state.last_success or "从未成功",
            )
        else:
            log.error(message, count, error)


def backup_loop(
    stop: threading.Event,
    options: BackupOptions | None = None,
    *,
    tick_seconds: float = config.SCHEDULER_TICK_SECONDS,
    scheduler: BackupScheduler | None = None,
) -> None:
    """节拍线程主体。形状与 `purge_loop` 相同（`stop.wait()` 返回 `True` 即退出）。

    **第一个 tick 立刻执行**（不等 `tick_seconds`）：启动时那次判断由
    `should_run_now` 决定——它只在「真的欠一次备份」时才跑。这与 `purge_loop`
    的「无条件先跑一次」不同，理由见模块注释。
    """
    engine = scheduler or BackupScheduler(options)
    log.info(
        "备份节拍启动：每日 %02d:%02d（%s），节拍 %d 秒",
        config.BACKUP_HOUR,
        config.BACKUP_MINUTE,
        config.DISPLAY_TZ,
        int(tick_seconds),
    )
    while True:
        try:
            engine.tick()
        except Exception:  # noqa: BLE001 tick 内部的兜底再兜一层，节拍必须活着
            log.exception("备份节拍出错，%d 秒后继续", int(tick_seconds))
        if stop.wait(tick_seconds):
            return


__all__ = [
    "NOISY_FAILURES",
    "BackupScheduler",
    "backup_loop",
    "is_due",
    "is_stale",
    "minutes_since_attempt",
    "retry_allowed",
    "should_run_now",
]
