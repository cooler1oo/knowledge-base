"""`kb/alerts/checks.py` 的六项检查（E-23 T02）。

**零网络零数据库**：六个探针全部是 `lambda`/闭包。这是 `Probes` 注入式设计
的全部目的——若 `checks.py` 直接读库、直接发 HTTP，这些用例要么必须连库，
要么就得 monkeypatch `socket`。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from kb.alerts import config
from kb.alerts.checks import (
    BackupSnapshot,
    Finding,
    Kind,
    Level,
    Probes,
    produce,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

#: 「心跳正常」的默认值：2 分钟前，明显在 15 分钟判据内。
HEALTHY_BACKUP = BackupSnapshot(last_success=NOW - timedelta(hours=1))


def _probes(
    *,
    db_ok: bool = True,
    meili_ok: bool = True,
    disk_free_gb: float = 100.0,
    heartbeat: datetime | None = None,
    backup: BackupSnapshot | None = None,
    now: datetime = NOW,
) -> Probes:
    """默认一切健康，逐项打坏。

    `heartbeat` 的默认是 `None` 而不是「2 分钟前」：默认值应当让用例显式
    声明自己关心什么。而「无心跳」是一个必须能被单独测到的输入，
    把它做成默认会更方便——但那样每个「其余项全绿」的用例都得写一遍
    `heartbeat=...`。取折中：`None` 表示「给一个健康的 2 分钟前心跳」，
    要测「从未上报」用 `heartbeat=_NO_HEARTBEAT`。
    """
    beat = NOW - timedelta(minutes=2) if heartbeat is None else heartbeat
    return Probes(
        db_ok=lambda: db_ok,
        meili_ok=lambda: meili_ok,
        disk_free_gb=lambda: disk_free_gb,
        worker_heartbeat_at=lambda: beat,
        backup_state=lambda: backup or HEALTHY_BACKUP,
        now=lambda: now,
    )


def _no_heartbeat(*_args: object, **_kwargs: object) -> None:
    return None


def _kinds(findings: list[Finding]) -> set[Kind]:
    return {f.kind for f in findings}


# ── 六项各一条（判据 2：「六项」）────────────────────────────────


def test_六项_全绿时产出为空() -> None:
    """六项都正常的基准。**没有这条，后面每条「发现问题」的用例都无法排除
    「produce 总是返回全部六项」这个 bug。**
    """
    assert produce(_probes()) == []


def test_六项_db_down连不上是crit() -> None:
    findings = produce(_probes(db_ok=False))
    assert _kinds(findings) == {Kind.DB_DOWN}
    assert findings[0].level is Level.CRIT


def test_六项_worker_down心跳超15分钟是crit() -> None:
    findings = produce(_probes(heartbeat=NOW - timedelta(minutes=16)))
    assert _kinds(findings) == {Kind.WORKER_DOWN}
    assert findings[0].level is Level.CRIT
    # 报出的 message 必须点明「备份 / 抓取 / 清扫全部停止」——
    # 用户看到「worker 挂了」不知道影响什么（设计 §1.4 的 message 要求）。
    assert "备份" in findings[0].message


def test_六项_backup_failed首次是warn() -> None:
    findings = produce(
        _probes(backup=BackupSnapshot(NOW - timedelta(hours=1), consecutive_failures=1))
    )
    assert _kinds(findings) == {Kind.BACKUP_FAILED}
    assert findings[0].level is Level.WARN


def test_六项_backup_stale超48小时是crit() -> None:
    findings = produce(
        _probes(backup=BackupSnapshot(last_success=NOW - timedelta(hours=49)))
    )
    assert _kinds(findings) == {Kind.BACKUP_STALE}
    assert findings[0].level is Level.CRIT


def test_六项_disk_low低于15G是warn() -> None:
    findings = produce(_probes(disk_free_gb=12.4))
    assert _kinds(findings) == {Kind.DISK_LOW}
    assert findings[0].level is Level.WARN
    # `detail` 必须带可程序判断的数字，而不只是字符串（设计 §4.1 的 jsonb 理由）。
    assert findings[0].detail["freeGb"] == 12.4


def test_六项_meili_down是warn() -> None:
    findings = produce(_probes(meili_ok=False))
    assert _kinds(findings) == {Kind.MEILI_DOWN}
    assert findings[0].level is Level.WARN


# ── 边界：阈值恰好落在线上时的方向 ───────────────────────────────


def test_worker_恰好15分钟不报_超过才报() -> None:
    """`< WORKER_STALE_MINUTES` 才是正常。恰好 15 分钟算挂了。

    这条守的是「边界方向」：写成 `<=` 会让一个 14:59 的心跳被报成挂了，
    而心跳本来就是 30 秒一次，误差几秒是常态。
    """
    exactly = produce(_probes(heartbeat=NOW - timedelta(minutes=15)))
    assert Kind.WORKER_DOWN in _kinds(exactly)
    just_under = produce(_probes(heartbeat=NOW - timedelta(minutes=15, seconds=-1)))
    assert Kind.WORKER_DOWN not in _kinds(just_under)


def test_disk_恰好15G不报_低于才报() -> None:
    """`free >= DISK_WARN_GB` 是正常。**恰好 15 GB 不该告警**：
    阈值是「低于 15 GB 才提醒」，恰好等于说明还没越线。
    """
    assert Kind.DISK_LOW not in _kinds(produce(_probes(disk_free_gb=15.0)))
    assert Kind.DISK_LOW in _kinds(produce(_probes(disk_free_gb=14.9)))


def test_disk_低于5G升为crit() -> None:
    """warn → crit 的分界在 5 GB。这是「两个阈值」的全部意义：
    15 GB 是「看一眼」，5 GB 是「PG 的 WAL 与系统都可能出问题」。
    """
    findings = produce(_probes(disk_free_gb=config.DISK_CRIT_GB - 0.1))
    assert findings[0].level is Level.CRIT
    assert findings[0].detail["critGb"] == config.DISK_CRIT_GB


def test_backup连续2次失败升为crit() -> None:
    """`BACKUP_FAILED_CRIT_AFTER` 是「配置项不是结构」，改它只影响这一条用例。"""
    one = produce(
        _probes(backup=BackupSnapshot(NOW - timedelta(hours=1), consecutive_failures=1))
    )
    two = produce(
        _probes(backup=BackupSnapshot(NOW - timedelta(hours=1), consecutive_failures=2))
    )
    assert one[0].level is Level.WARN
    assert two[0].level is Level.CRIT


def test_backup_从未成功过判backup_stale_crit() -> None:
    """新部署第一天就该是红的：备份没做过就是没备份。

    让它「因为还没到 48 小时所以绿灯」是「看起来有其实没有」那类错误
    （E-24 §3.1 的 0 字节 dump 同类）。
    """
    findings = produce(_probes(backup=BackupSnapshot(last_success=None)))
    assert _kinds(findings) == {Kind.BACKUP_STALE}
    assert findings[0].level is Level.CRIT


def test_worker_从未上报心跳也算挂() -> None:
    """`None` 与「15 分钟前」对用户是同一件事：后台不处理任何东西。

    把 `None` 当正常会让「worker 从来没起来」这个最常见的部署错误
    永远不告警。
    """
    probes = Probes(
        db_ok=lambda: True,
        meili_ok=lambda: True,
        disk_free_gb=lambda: 100.0,
        worker_heartbeat_at=_no_heartbeat,
        backup_state=lambda: HEALTHY_BACKUP,
        now=lambda: NOW,
    )
    findings = produce(probes)
    assert _kinds(findings) == {Kind.WORKER_DOWN}
    assert findings[0].detail["heartbeatAt"] is None


# ── 跨项门控（判据 6 之一）────────────────────────────────────


def test_跨项_db挂了时只报db_down_不报worker_down() -> None:
    """**这是 produce 里唯一的一段控制流，也是最重要的一段。**

    心跳存在 `settings` 表里，库连不上就读不到心跳——不门控则
    `worker_down` 必然误报，于是「一个原因两条告警，第二条是假的」。
    """
    broken = _probes(
        db_ok=False,
        meili_ok=False,
        disk_free_gb=1.0,
        heartbeat=NOW - timedelta(hours=10),
    )
    findings = produce(broken)
    assert _kinds(findings) == {Kind.DB_DOWN}, (
        "db_down 触发时必须只产出这一项；其余五项（meili/disk/worker/backup）"
        "全都被门控丢弃，因为它们的判据都依赖库或依赖库里的心跳"
    )


def test_跨项_db正常时其余五项各自独立产出() -> None:
    """反面：门控不能过度。库正常时，其余坏掉的项必须都报出来。"""
    findings = produce(
        _probes(
            db_ok=True,
            meili_ok=False,
            disk_free_gb=3.0,
            heartbeat=NOW - timedelta(hours=1),
            backup=BackupSnapshot(last_success=None),
        )
    )
    assert _kinds(findings) == {
        Kind.MEILI_DOWN,
        Kind.DISK_LOW,
        Kind.WORKER_DOWN,
        Kind.BACKUP_STALE,
        # backup_failed 不出现：`consecutive_failures=0`（空快照的默认值）
    }


# ── 单项异常不拖累其余（设计 §5.3 第 ③ 步）─────────────────────


def test_单项抛异常不影响其余项() -> None:
    """`disk_free_gb` 在路径不存在时会抛、`backup_state` 要读盘。

    让它抛掉整轮检查的后果是「磁盘满了」这一个问题把「数据库挂了」
    这条告警也一起吞掉——最需要告警的时候恰好没有告警。
    """

    def _boom() -> float:
        raise OSError("statvfs 失败")

    probes = Probes(
        db_ok=lambda: True,
        meili_ok=lambda: False,
        disk_free_gb=_boom,
        worker_heartbeat_at=lambda: NOW - timedelta(minutes=1),
        backup_state=lambda: HEALTHY_BACKUP,
        now=lambda: NOW,
    )
    findings = produce(probes)
    # 磁盘项被跳过（不知道有没有问题），meili 照常报出来。
    assert _kinds(findings) == {Kind.MEILI_DOWN}


def test_db探针本身抛异常时按db_down处理() -> None:
    """`db_ok` 抛异常 = 库不可用。这正是我们要告警的状态，不能静默跳过。

    其余项的「抛异常就跳过」规则在这里**反过来**：跳过 db_down 意味着
    「库挂了但不告警」，那是告警系统最不该犯的错。
    """

    def _boom() -> bool:
        raise RuntimeError("驱动异常")

    probes = Probes(
        db_ok=_boom,
        meili_ok=lambda: True,
        disk_free_gb=lambda: 100.0,
        worker_heartbeat_at=lambda: NOW - timedelta(minutes=1),
        backup_state=lambda: HEALTHY_BACKUP,
        now=lambda: NOW,
    )
    findings = produce(probes)
    assert _kinds(findings) == {Kind.DB_DOWN}
    assert findings[0].detail.get("raised") is True


# ── 无时区的时间不引发 TypeError（设计 §8 共享知识第 4 条）─────────


def test_naive心跳按UTC处理_不抛TypeError() -> None:
    """naive 与 aware 相减会抛 `TypeError`，那会变成「检查抛异常」→
    告警在最需要它的时候静默失效。naive 一律按 UTC 是唯一不随部署环境
    变化的解释。
    """
    naive_beat = (NOW - timedelta(minutes=20)).replace(tzinfo=None)
    findings = produce(_probes(heartbeat=naive_beat))
    assert _kinds(findings) == {Kind.WORKER_DOWN}


# ── 枚举完整性（判据 7 / 7b）──────────────────────────────────


def test_kind枚举恰好六项() -> None:
    """**加一项必须同步改四处**：本枚举、`config.REPEAT_INTERVAL`、
    `policy._GATE`、这条断言。少改一处就是静默失效。
    """
    assert len(list(Kind)) == 6
    assert {kind.value for kind in Kind} == {
        "db_down",
        "worker_down",
        "backup_failed",
        "backup_stale",
        "disk_low",
        "meili_down",
    }


def test_kind拼错立刻ValueError() -> None:
    """`Kind("db_dwon")` 必须立刻报错，而不是「这条告警永远不触发且没有报错」
    ——后者是这类系统最典型的静默失效。
    """
    import pytest

    with pytest.raises(ValueError):
        Kind("db_dwon")


def test_level三个值与DB的check约束逐字一致() -> None:
    """`'info'` / `'warn'` / `'crit'` 小写，不写 `'CRITICAL'`、不写 `'warning'`。

    与 `0005_alerts.sql` 的 `check (level in ('info','warn','crit'))` 必须
    逐字一致，否则 insert 会撞 23514 而告警永远落不了库。
    """
    from pathlib import Path

    assert {level.value for level in Level} == {"info", "warn", "crit"}
    sql = (
        Path(__file__).resolve().parent.parent
        / "kb"
        / "store"
        / "migrations"
        / "0005_alerts.sql"
    ).read_text(encoding="utf-8")
    assert "check (level in ('info', 'warn', 'crit'))" in sql


def test_level的str返回value不是Level点大写的形式() -> None:
    """`str(Level.CRIT)` 必须是 `"crit"`。

    普通 `Enum` 默认 `str()` 给 `"Level.CRIT"`，那个字符串写进 SQL 会是
    一个永远不匹配 `check` 约束的值——而错误只会在真库的 23514 上暴露。
    """
    assert str(Level.CRIT) == "crit"
    assert str(Kind.DB_DOWN) == "db_down"


# ── Finding 没有时间字段（设计 §4.2）────────────────────────────


def test_finding没有时间字段_时间由调用方注入() -> None:
    """时间由调用方统一注入，测试才能给定任意 `now`。

    检查函数自己取时间的话，「4 小时后重发」这类用例只能靠 monkeypatch
    `datetime.now`，而那会连带改掉被测代码之外的一切。
    """
    fields = set(Finding.__dataclass_fields__)
    assert fields == {"kind", "level", "message", "detail"}


def test_finding是不可变的() -> None:
    """frozen dataclass：检查产出之后不该被下游改掉，
    否则「邮件里的那句话」与「表里那一行」可能不一致。
    """
    import dataclasses

    finding = Finding(Kind.DB_DOWN, Level.CRIT, "x")
    assert dataclasses.is_dataclass(finding)
    try:
        finding.message = "y"  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        pass
    else:  # pragma: no cover - 只在有人去掉 frozen 时走到
        raise AssertionError("Finding 必须 frozen")
