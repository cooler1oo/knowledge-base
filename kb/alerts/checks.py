"""六项告警检查（E-23 T02）。

## 分层边界（`layer_rules.toml` 已登记）

本模块**不 import `kb.store`、不 import `kb.api`**。所有外部能力通过
`Probes` 这个 frozen dataclass 注入进来，全部是 `Callable`：测试里给
`lambda: False` 就够了，零网络零数据库。

这不是洁癖。`checks.py` 一旦 `from kb.api import health`，改 `health.py` 的
签名就会连带改这里；而真正的问题是这个包在架构检查里被登记为「纯逻辑层」，
不登记 import 禁令时它和 store 层的耦合会静默发生（`layer_rules.toml`
里四处注释说的都是这件事）。

## 六项进、三项不进

进：`db_down`(crit)、`worker_down`(crit)、`backup_failed`(warn→2 次 crit)、
`backup_stale`(crit)、`disk_low`(warn→<5GB crit)、`meili_down`(warn)。

不进（每条都有淘汰理由，不重开）：

| 候选 | 淘汰理由 |
|---|---|
| 抓取连续失败 | 不丢数据（条目已入库）、`jobs.state='failed'` 已是终态且可查、**阈值定不出来**——抖音改版一次可能连续几十条失败，「5」是猜的，猜错的结果是每周一次误报，训练人忽略红色 |
| AI 额度 | 闸门（`can_spend` 在 100% 处直接不发请求）比告警更硬，而 80% 预警已实现。再加一层是同一件事的第三个实现 |
| api 自身存活 | api 挂了的表现是「网页打不开」，比任何推送都直接，且用户此刻正好在手边。给一个已经会响的铃铛再装一个铃铛，收益是负的 |

## `WORKER_STALE_MINUTES` 与 `health.WORKER_STALE_AFTER` 必须不同

前者 15 分钟（要不要发邮件打扰），后者 90 秒（网页显示是不是活着）。
论证在 `kb/alerts/config.py` 的注释里，`--status` 会同时打印两个口径。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

from .config import (
    BACKUP_FAILED_CRIT_AFTER,
    BACKUP_STALE_HOURS,
    DISK_CRIT_GB,
    DISK_WARN_GB,
    WORKER_STALE_MINUTES,
)


class Level(Enum):
    """告警级别。三个值与 DB 的 `check (level in (...))` 逐字一致。

    **为什么不是 `enum.StrEnum`**：`StrEnum` 需要 Python 3.11+，而
    `pyproject.toml` 的 mypy 配置是 `python_version = "3.10"`——在 3.10 目标下
    mypy 报 `Module "enum" has no attribute "StrEnum"`，`mypy kb` 直接红。

    取值靠 `value` 而不是靠 `str()`：`str(Level.CRIT)` 在普通 Enum 下是
    `"Level.CRIT"`，写进 SQL 会是一个永远不匹配约束的字符串。
    所有出库/入库都走 `.value`，`__str__` 被重写成返回 `value`，让日志与
    f-string 里也拿到 `"crit"`。
    """

    INFO = "info"
    WARN = "warn"
    CRIT = "crit"

    def __str__(self) -> str:
        return self.value


class Kind(Enum):
    """六大告警项。**稳定标识符，不得改名、不得复用**。

    用枚举而不是裸字符串：写错一个字符时 `Kind("db_dwon")` 立刻 `ValueError`，
    而不是「这条告警永远不触发且没有任何报错」——后者是这类系统最典型的
    静默失效。

    改名的代价是实打实的：`alerts` 表靠这个字段做过滤，「上周三为什么没备份」
    就是 `where kind = 'backup_failed'`。改名会让历史行与新行断开。
    新增一个 kind 要同步改四处：本枚举、`config.REPEAT_INTERVAL`、
    `policy._GATE`（跨项抑制表）、`tests/test_alerts_checks.py` 的
    `len(list(Kind)) == 6`。
    """

    DB_DOWN = "db_down"
    WORKER_DOWN = "worker_down"
    BACKUP_FAILED = "backup_failed"
    BACKUP_STALE = "backup_stale"
    DISK_LOW = "disk_low"
    MEILI_DOWN = "meili_down"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class Finding:
    """一次检查的产物。

    **没有时间字段**：时间由调用方统一注入（`Probes.now()` / `policy.decide`
    的 `now` 参数），这样测试能给任意 `now` 而不用冻结时钟。
    检查函数自己取时间的话，「4 小时后再检查一次」这类用例只能靠
    `monkeypatch` 改 `datetime.now`，而那会连带改掉被测代码之外的一切。
    """

    kind: Kind
    level: Level
    #: 给人看的一句话。**邮件正文与首页横幅共用这一句**，避免两处措辞漂移
    #: （设计 §8 共享知识第 12 条）。
    message: str
    #: 结构化细节，进 `alerts.detail` 的 jsonb。有它 `/api/alerts` 才能返回
    #: 可程序判断的字段（如 `{"freeGb": 12.4, "thresholdGb": 15}`）。
    detail: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class BackupSnapshot:
    """`kb/backup/state.py::BackupState` 投影出来的窄结构。

    **刻意不复用 `BackupState` 本身**：它带 `attempts_date` / `attempts_count` /
    `extra` 等调度专用字段，告警层依赖它们会让「改备份调度」与「改告警判据」
    变成同一件事。窄结构让这份依赖只有四个字段，改调度时不会波及这里。

    `last_success` 是 `datetime | None` 而 `BackupState.last_success` 是
    ISO 字符串——投影时解析一次，检查函数里就不再碰字符串。
    """

    last_success: datetime | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    last_snapshot: str | None = None


@dataclass(frozen=True)
class Probes:
    """外部能力的唯一入口。全部是 `Callable`，全部无参。

    为什么无参：每个探针的参数（连接池、URL、路径）由装配层
    （`kb/api/app.py`）绑定好，`checks.py` 不必知道连的是哪个库、哪个端口。
    测试里给 `lambda: False` 就是「库挂了」这个场景。

    `backup_state` 返回 `BackupSnapshot`；读失败时由探针自己返回一个空快照
    （`consecutive_failures=0`、`last_success=None`）还是让它抛，由装配层决定
    ——`checks.produce()` 对每项独立 try/except，抛了也只会被记成
    `backup_*` 检查自身的错误，不影响其余五项。
    """

    db_ok: Callable[[], bool]
    meili_ok: Callable[[], bool]
    disk_free_gb: Callable[[], float]
    worker_heartbeat_at: Callable[[], datetime | None]
    backup_state: Callable[[], BackupSnapshot]
    now: Callable[[], datetime]


def _aware(value: datetime) -> datetime:
    """补上时区。naive 时间按 UTC 解释（容器内系统时区就是 UTC）。

    为什么必须统一：`now - heartbeat` 在一边 aware 一边 naive 时抛
    `TypeError: can't subtract offset-naive and offset-aware datetimes`，
    而那会变成「检查抛异常」，告警在最需要它的时候静默失效。
    naive 一律按 UTC 是唯一不随部署环境变化的解释（`health.parse_heartbeat`
    对心跳用的是同一条规则）。
    """
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _check_db_down(probes: Probes) -> Finding | None:
    """`select 1` 连不上 → crit。

    数据源 `health.db_ok`，口径「连不上就是挂了」，不区分超时与拒绝：
    对用户而言两件事的后果一样（打不开、存不进）。
    """
    if probes.db_ok():
        return None
    return Finding(
        kind=Kind.DB_DOWN,
        level=Level.CRIT,
        message="数据库连不上：select 1 失败，网页与后台都不可用",
        detail={"probe": "select 1"},
    )


def _check_worker_down(probes: Probes) -> Finding | None:
    """心跳距今超过 15 分钟 → crit。

    **无心跳（`None`）也算挂了**：worker 从未启动与 worker 已死，对用户
    是同一件事——后台不处理任何东西。把 `None` 当正常会让「worker 从来没
    起来」这个最常见的部署错误永远不告警。
    """
    heartbeat = probes.worker_heartbeat_at()
    now = probes.now()
    if heartbeat is None:
        return Finding(
            kind=Kind.WORKER_DOWN,
            level=Level.CRIT,
            message=(
                f"后台 worker 从未上报心跳，抓取 / 摘要 / 备份 / 清扫全部停止"
                f"（判据 {WORKER_STALE_MINUTES} 分钟）"
            ),
            detail={"heartbeatAt": None, "staleMinutes": WORKER_STALE_MINUTES},
        )
    beat = _aware(heartbeat)
    moment = _aware(now)
    age = moment - beat
    if age < timedelta(minutes=WORKER_STALE_MINUTES):
        return None
    return Finding(
        kind=Kind.WORKER_DOWN,
        level=Level.CRIT,
        message=(
            f"后台 worker 已 {age.total_seconds() / 60:.0f} 分钟没有心跳"
            f"（判据 {WORKER_STALE_MINUTES} 分钟），期间抓取 / 摘要 / 备份 / 清扫全部停止"
        ),
        detail={
            "heartbeatAt": beat.isoformat(),
            "staleMinutes": WORKER_STALE_MINUTES,
            "ageMinutes": round(age.total_seconds() / 60, 1),
        },
    )


def _check_backup_failed(probes: Probes) -> Finding | None:
    """连续失败次数 ≥ 1 → warn；≥ 2 次转 crit。

    读 `kb/backup/state.py` 的状态文件（E-24 已写）。阈值 2 的依据：
    E-24 是 7 天日级快照，一次失败仍有 6 天余量；两次说明不是偶发
    （设计 §9 第 7 条）。
    """
    snapshot = probes.backup_state()
    failures = snapshot.consecutive_failures
    if failures < 1:
        return None
    level = Level.CRIT if failures >= BACKUP_FAILED_CRIT_AFTER else Level.WARN
    reason = snapshot.last_error or "原因未记录"
    return Finding(
        kind=Kind.BACKUP_FAILED,
        level=level,
        message=(
            f"备份已连续失败 {failures} 次（{reason}）"
            f"；连续 {BACKUP_FAILED_CRIT_AFTER} 次判为严重"
        ),
        detail={
            "consecutiveFailures": failures,
            "lastError": snapshot.last_error,
            "critAfter": BACKUP_FAILED_CRIT_AFTER,
            "lastSuccess": (
                snapshot.last_success.isoformat() if snapshot.last_success else None
            ),
        },
    )


def _check_backup_stale(probes: Probes) -> Finding | None:
    """距上次**成功**备份超过 48 小时 → crit。从未成功过也算。

    **「从未成功」判 crit 而不是跳过**：新部署的第一天就应该是红的吗？
    是——备份没做过就是没备份。让它「因为还没到 48 小时所以绿灯」是
    「看起来有其实没有」的那类错误（E-24 §3.1 的 0 字节 dump 是同一类）。
    """
    snapshot = probes.backup_state()
    _now = probes.now()
    now = _aware(_now)
    if snapshot.last_success is None:
        return Finding(
            kind=Kind.BACKUP_STALE,
            level=Level.CRIT,
            message=f"从未成功备份过（判据 {BACKUP_STALE_HOURS} 小时），数据没有任何副本",
            detail={"lastSuccess": None, "staleHours": BACKUP_STALE_HOURS},
        )
    last = _aware(snapshot.last_success)
    age = now - last
    if age < timedelta(hours=BACKUP_STALE_HOURS):
        return None
    return Finding(
        kind=Kind.BACKUP_STALE,
        level=Level.CRIT,
        message=(
            f"距上次成功备份已 {age.total_seconds() / 3600:.0f} 小时"
            f"（判据 {BACKUP_STALE_HOURS} 小时），数据没有新副本"
        ),
        detail={
            "lastSuccess": last.isoformat(),
            "staleHours": BACKUP_STALE_HOURS,
            "ageHours": round(age.total_seconds() / 3600, 1),
            "lastSnapshot": snapshot.last_snapshot,
        },
    )


def _check_disk_low(probes: Probes) -> Finding | None:
    """剩余空间 < 15 GB → warn；< 5 GB 转 crit。

    两个阈值都在 `config.py`：15 GB 是 161 GB 的约 9%，5 GB 是「PG 的 WAL
    与系统本身都可能出问题」的经验线（设计 §9 第 6 条，标了未实测）。
    """
    free = float(probes.disk_free_gb())
    if free >= DISK_WARN_GB:
        return None
    level = Level.CRIT if free < DISK_CRIT_GB else Level.WARN
    return Finding(
        kind=Kind.DISK_LOW,
        level=level,
        message=(
            f"磁盘剩余 {free:.1f} GB，低于 {DISK_WARN_GB:.0f} GB 警戒线"
            + (
                f"，且已低于 {DISK_CRIT_GB:.0f} GB 严重线"
                if free < DISK_CRIT_GB
                else ""
            )
        ),
        detail={
            "freeGb": free,
            "thresholdGb": DISK_WARN_GB,
            "critGb": DISK_CRIT_GB,
        },
    )


def _check_meili_down(probes: Probes) -> Finding | None:
    """`/health` 不返回 `available` → warn。

    只认 `{"status":"available"}`（`health.meili_ok` 的口径）。级别 warn
    而不是 crit：检索是降级能力，`/api/search` 有 PG 兜底路径
    （`searchMode: "fallback"`），数据没丢、只是搜索结果质量下降。
    """
    if probes.meili_ok():
        return None
    return Finding(
        kind=Kind.MEILI_DOWN,
        level=Level.WARN,
        message="搜索服务不可用：/health 未返回 available，检索降级为字面匹配",
        detail={"probe": "/health", "expected": "available"},
    )


#: 六项检查，**顺序即产出顺序**。`db_down` 在第一：
#: `produce()` 靠这个顺序实现「db 挂了只报 db_down」的跨项门控。
_CHECKS: tuple[tuple[Kind, Callable[[Probes], Finding | None]], ...] = (
    (Kind.DB_DOWN, _check_db_down),
    (Kind.WORKER_DOWN, _check_worker_down),
    (Kind.BACKUP_FAILED, _check_backup_failed),
    (Kind.BACKUP_STALE, _check_backup_stale),
    (Kind.DISK_LOW, _check_disk_low),
    (Kind.MEILI_DOWN, _check_meili_down),
)


def produce(probes: Probes) -> list[Finding]:
    """跑六项检查，返回「当前有问题」的项。

    ## 跨项门控在这里做，不在 policy 里

    `db_ok == False` 时**只产出 `db_down` 一项**，后面五项全部跳过。

    为什么必须这样：worker 心跳存在 `settings` 表里、备份状态要读本地文件但
    `backup_failed` 的判据依赖备份节拍在跑（而备份跑在 worker 里）。
    库连不上时 `worker_heartbeat_at()` 返回 `None` → `worker_down` 必然触发，
    于是一个原因产生两条告警，而第二条是假的。

    为什么放在 `produce` 而不是 `policy.apply_gates`：`policy` 的输入是
    `findings`，而这里要拦的是**检查本身不要跑**。先产出再丢弃的写法会让
    `CycleReport.findings` 里留下一条注定被丢弃的假告警，读日志的人会被误导。
    `policy.apply_gates` 仍然保留，处理「两条都真的触发了」的跨项抑制
    （`worker_down` 在 → 丢弃 `backup_*`）。

    ## 每项独立 try/except

    一项抛异常不影响其余五项。`disk_free_gb` 在路径不存在时会走到祖先目录、
    `backup_state` 要读盘——两处都可能抛。让它抛掉整轮检查的后果是
    「磁盘满了」这一个问题把「数据库挂了」这条告警也一起吞掉。
    出错的项记进日志，不产出 `Finding`（我们不知道它到底有没有问题）。
    """
    findings: list[Finding] = []

    db_broken = False
    for kind, check in _CHECKS:
        if kind is Kind.DB_DOWN:
            try:
                finding = check(probes)
            except Exception:  # noqa: BLE001 单项失败不拖累其余五项，见函数注释
                _log_failure(kind)
                # db_ok 抛异常按「库挂了」处理：这正是我们要告警的状态。
                finding = Finding(
                    kind=Kind.DB_DOWN,
                    level=Level.CRIT,
                    message="数据库探活本身失败：select 1 抛异常，按不可用处理",
                    detail={"probe": "select 1", "raised": True},
                )
            if finding is not None:
                db_broken = True
                findings.append(finding)
            continue

        if db_broken:
            # 门控：其余五项全部跳过。见函数注释的第一段。
            continue
        try:
            finding = check(probes)
        except Exception:  # noqa: BLE001 单项失败不拖累其余五项，见函数注释
            _log_failure(kind)
            continue
        if finding is not None:
            findings.append(finding)
    return findings


def _log_failure(kind: Kind) -> None:
    """记一条检查自身的失败。**不产出 Finding**。

    为什么不是一个 `Finding`：「检查跑不起来」与「被检查的东西坏了」是两件事。
    把它写成一条 crit 会在 `backup_state` 文件被删掉时天天报「备份失败」，
    而真实情况是告警自己读不到状态文件。
    """
    import logging

    logging.getLogger(__name__).exception("告警检查 %s 执行失败，本轮跳过该项", kind)


__all__ = [
    "BackupSnapshot",
    "Finding",
    "Kind",
    "Level",
    "Probes",
    "produce",
]
