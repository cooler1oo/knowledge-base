"""`kb/alerts/loop.py` 的九步流程与节拍线程（E-23 T03）。

## 这一组用例的核心是「顺序」与「抑制」

`record` 必须在 `send` 之前；状态文件只写一次；同一故障连跑三次只产生
一条通知。后者是本轮最重要的性质，而**单次测试看不出来**——「每次检查都
通知」的错误实现在任何单次用例里都是绿的。

`smtplib` 不涉及（用 `RecordingNotifier` / `NullNotifier`），零真实发信。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kb.alerts.checks import BackupSnapshot, Finding, Kind, Probes
from kb.alerts.loop import AlertStore, CycleReport, run_once
from kb.alerts.notify import NullNotifier
from kb.alerts.state import AlertState, load_state, save_state

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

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
    beat = NOW - timedelta(minutes=2) if heartbeat is None else heartbeat
    return Probes(
        db_ok=lambda: db_ok,
        meili_ok=lambda: meili_ok,
        disk_free_gb=lambda: disk_free_gb,
        worker_heartbeat_at=lambda: beat,
        backup_state=lambda: backup or HEALTHY_BACKUP,
        now=lambda: now,
    )


class FakeStore:
    """`AlertStore` Protocol 的内存实现。

    **刻意不继承任何东西**：Protocol 是结构化匹配，这正是选 Protocol
    而不是 ABC 的理由之一。
    """

    def __init__(self, *, fail_record: bool = False, fail_resolve: bool = False):
        self.records: list[dict[str, object]] = []
        self.resolved: list[tuple[str, datetime]] = []
        self.notified_ids: list[int] = []
        self.fail_record = fail_record
        self.fail_resolve = fail_resolve
        self._next_id = 1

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
        if self.fail_record:
            raise RuntimeError("库挂了")
        new_id = self._next_id
        self._next_id += 1
        self.records.append(
            {
                "id": new_id,
                "kind": kind,
                "level": level,
                "message": message,
                "detail": detail,
                "first_seen_at": first_seen_at,
                "notified": notified,
            }
        )
        return new_id

    def mark_notified(self, *, alert_id: int) -> int:
        self.notified_ids.append(alert_id)
        for row in self.records:
            if row["id"] == alert_id:
                row["notified"] = True
        return 1

    def resolve(self, *, kind: str, at: datetime) -> int:
        if self.fail_resolve:
            raise RuntimeError("库挂了")
        self.resolved.append((kind, at))
        return 1


class RecordingNotifier:
    """记下发了什么，返回固定值。`ok=False` 模拟「配了但发不出去」。"""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[Finding] = []

    def send(self, finding: Finding, *, now: datetime) -> bool:
        self.sent.append(finding)
        return self.ok


# ══ run_once：九步流程 ═══════════════════════════════════════════


def test_run_once_全绿时什么都不做(tmp_path: Path) -> None:
    store = FakeStore()
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"

    report = run_once(store, _probes(), notifier, state_path=state_path, now=NOW)

    assert report.findings == []
    assert report.recorded == 0
    assert report.notified == 0
    assert store.records == []
    assert notifier.sent == []
    # 全绿时也不写状态文件——288 次/天都写盘会把闪存无意义地磨掉。
    assert not state_path.exists()


def test_run_once_首次异常先record再send再回填(tmp_path: Path) -> None:
    """**顺序是这条用例的全部内容。**

    `record` 在 `send` 之前：反过来的话，发送成功但落库失败时用户收到了邮件
    而表里没有，`resolved_at` 永远不会有那一行、首页横幅不会亮——
    「打扰过你但不承认」。
    """
    store = FakeStore()
    notifier = RecordingNotifier()
    report = run_once(
        store,
        _probes(meili_ok=False),
        notifier,
        state_path=tmp_path / "s.json",
        now=NOW,
    )

    assert [f.kind for f in report.findings] == [Kind.MEILI_DOWN]
    assert report.recorded == 1
    assert report.notified == 1
    assert len(store.records) == 1
    assert store.records[0]["notified"] is True, "回填必须发生"
    assert store.notified_ids == [1]
    assert len(notifier.sent) == 1


def test_run_once_无渠道时recorded大于0而notified为0(tmp_path: Path) -> None:
    """**降级路径的指纹。**

    `recorded > 0 and notified == 0` 这个组合只在「检测到了但渠道不可用」
    时出现。没有这条断言，「recorded 与 notified 分开」这个设计就没有
    被验证过。
    """
    store = FakeStore()
    report = run_once(
        store,
        _probes(disk_free_gb=12.4),
        NullNotifier(),
        state_path=tmp_path / "s.json",
        now=NOW,
    )
    assert report.recorded == 1
    assert report.notified == 0
    assert store.records[0]["notified"] is False


def test_run_once_db挂了仍然发信且写状态文件(tmp_path: Path) -> None:
    """**时序图「图二」的全部内容。**

    `db_down` 那条告警写不进 PG（`record` 会失败），但它**仍然要发信、
    仍然要写本地状态文件**——后者正是抑制状态不能存 PG 的理由：
    状态在表里时，这条告警每 5 分钟都会判定「查不到上次通知」→
    一天 288 封邮件。
    """
    store = FakeStore(fail_record=True)
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"

    report = run_once(
        store, _probes(db_ok=False), notifier, state_path=state_path, now=NOW
    )

    assert [f.kind for f in report.findings] == [Kind.DB_DOWN]
    assert report.recorded == 0, "库挂了写不进 PG——这是物理事实，不是 bug"
    assert report.notified == 1, "仍然发信"
    assert len(report.errors) == 1
    assert "落库失败" in report.errors[0]

    saved = load_state(state_path)
    assert saved.item("db_down").notified_at == NOW, (
        "仍然写本地状态文件——否则下一轮又会判定「从未通知过」→ 每 5 分钟一封"
    )


def test_run_once_db挂了下一轮被抑制不再发信(tmp_path: Path) -> None:
    """**db_down 抑制的正面证据。**

    第一轮发信 + 写状态文件；5 分钟后第二轮必须静默。若抑制状态存在 PG 里，
    第二轮会读到「查不到上次通知」→ 再发一封 → 一天 288 封。
    """
    store = FakeStore(fail_record=True)
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"

    first = run_once(
        store, _probes(db_ok=False), notifier, state_path=state_path, now=NOW
    )
    second = run_once(
        store,
        _probes(db_ok=False),
        notifier,
        state_path=state_path,
        now=NOW + timedelta(minutes=5),
    )

    assert first.notified == 1
    assert second.notified == 0, "5 分钟后必须被抑制"
    assert len(second.decision.silent) == 1
    assert second.decision.silent[0][0] is Kind.DB_DOWN


def test_run_once同一故障连跑三次只有一条通知(tmp_path: Path) -> None:
    """**判据 4 的单元测试版本：抑制生效的正面证据。**

    真机上要等三个 5 分钟周期才验得出来；这里用注入的 `now` 一秒内验完。
    断言的是「1 条通知、1 行落库」而不是「> 0」——后者在「每次都通知」的
    错误实现下同样通过。
    """
    store = FakeStore()
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"

    reports = [
        run_once(
            store,
            _probes(meili_ok=False),
            notifier,
            state_path=state_path,
            now=NOW + timedelta(minutes=5 * i),
        )
        for i in range(3)
    ]

    assert [r.notified for r in reports] == [1, 0, 0]
    assert len(store.records) == 1, "三次检查只能有一行 alerts"
    assert len(notifier.sent) == 1


def test_run_once_crit满4小时后重发_且first_seen沿用原值(tmp_path: Path) -> None:
    store = FakeStore()
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"

    # 用 worker_down（crit）做主角。
    first = run_once(
        store,
        _probes(heartbeat=NOW - timedelta(minutes=20)),
        notifier,
        state_path=state_path,
        now=NOW,
    )
    assert first.notified == 1
    original_first_seen = store.records[0]["first_seen_at"]

    later = NOW + timedelta(hours=4, minutes=1)
    second = run_once(
        store,
        _probes(heartbeat=later - timedelta(minutes=20), now=later),
        notifier,
        state_path=state_path,
        now=later,
    )
    assert second.notified == 1, "crit 满 4 小时该重发"
    assert store.records[1]["first_seen_at"] == original_first_seen, (
        "重发必须沿用原 first_seen_at，否则「坏了 8 小时还是 5 分钟」这个判据丢了"
    )


def test_run_once_恢复时发已恢复通知并resolve(tmp_path: Path) -> None:
    store = FakeStore()
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"

    run_once(store, _probes(meili_ok=False), notifier, state_path=state_path, now=NOW)
    notifier.sent.clear()

    later = NOW + timedelta(minutes=5)
    report = run_once(
        store, _probes(meili_ok=True), notifier, state_path=state_path, now=later
    )

    assert report.decision.resolve == [Kind.MEILI_DOWN]
    assert store.resolved == [("meili_down", later)]
    assert len(notifier.sent) == 1
    assert "已恢复" in notifier.sent[0].message
    assert load_state(state_path).item("meili_down").notified_at is None


def test_run_once_从未通知过的项恢复时不发恢复邮件(tmp_path: Path) -> None:
    """`info` 级项从未告知过用户，说「已恢复」很莫名。

    但 `resolve` 仍要执行——否则那行永远挂在「未恢复」里，
    首页横幅的数永远下不去。
    """
    store = FakeStore()
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"
    # 造一个「firing 但从未通知过」的状态（就是 info 项的样子）。
    save_state(
        AlertState(
            items={
                "disk_low": __import__(
                    "kb.alerts.state", fromlist=["ItemState"]
                ).ItemState(notified_at=None, first_seen_at=NOW - timedelta(hours=1))
            }
        ),
        state_path,
    )

    report = run_once(
        store, _probes(disk_free_gb=100.0), notifier, state_path=state_path, now=NOW
    )

    assert report.decision.resolve == [Kind.DISK_LOW]
    assert store.resolved == [("disk_low", NOW)], "仍要更新 resolved_at"
    assert notifier.sent == [], "但不发恢复邮件"


def test_run_once_落库失败不影响发信(tmp_path: Path) -> None:
    """`_record_one` 返回错误后仍然 `send`。

    用户收到邮件而表里没有，比「表里有而邮件没到」好——
    后者至少有 `notified=false` 可查。
    """
    store = FakeStore(fail_record=True)
    notifier = RecordingNotifier()
    report = run_once(
        store,
        _probes(meili_ok=False),
        notifier,
        state_path=tmp_path / "s.json",
        now=NOW,
    )
    assert report.recorded == 0
    assert report.notified == 1
    assert report.errors


def test_run_once_resolve落库失败仍写状态文件(tmp_path: Path) -> None:
    """恢复通知已发出，落库失败只记日志——状态文件仍然要清掉该项，
    否则下一轮又会发一次「已恢复」。
    """
    store = FakeStore(fail_resolve=True)
    notifier = RecordingNotifier()
    state_path = tmp_path / "s.json"
    run_once(store, _probes(meili_ok=False), notifier, state_path=state_path, now=NOW)

    later = NOW + timedelta(minutes=5)
    run_once(store, _probes(meili_ok=True), notifier, state_path=state_path, now=later)
    assert load_state(state_path).item("meili_down").notified_at is None


def test_run_once_九步里状态文件只写一次(tmp_path: Path, monkeypatch) -> None:
    """**每条告警写一次文件时，第 3 条的写失败会让前 2 条的状态与第 3 条
    不一致，而下一次检查会按「前 2 条已通知过」抑制——于是第 3 条被永久静默。
    一次写整个 AlertState 没有这个中间态。**
    """
    calls: list[int] = []
    original = save_state

    def _counting(state: AlertState, path: Path | None = None) -> None:
        calls.append(1)
        original(state, path)

    monkeypatch.setattr("kb.alerts.loop.save_state", _counting)

    store = FakeStore()
    report = run_once(
        store,
        _probes(meili_ok=False, disk_free_gb=12.4),
        NullNotifier(),
        state_path=tmp_path / "s.json",
        now=NOW,
    )
    assert len(report.decision.notify) == 2
    assert len(calls) == 1, f"应当只写一次状态文件，实际 {len(calls)} 次"


def test_run_once_检查阶段抛异常时返回带errors的报告(tmp_path: Path) -> None:
    """`produce` 整体抛（理论上不会，内部已逐项兜底）时返回空报告，
    不抛给节拍线程。
    """

    def _boom(_probes_arg: Probes) -> list[Finding]:
        raise RuntimeError("检查整体炸了")

    import kb.alerts.loop as loop_mod

    original = loop_mod.produce
    loop_mod.produce = _boom  # type: ignore[assignment]
    try:
        report = run_once(
            FakeStore(),
            _probes(),
            RecordingNotifier(),
            state_path=tmp_path / "s.json",
            now=NOW,
        )
    finally:
        loop_mod.produce = original  # type: ignore[assignment]

    assert isinstance(report, CycleReport)
    assert report.errors
    assert "检查阶段失败" in report.errors[0]


# ══ alert_loop 的形状 ═══════════════════════════════════════════


def test_alert_loop_收到stop就退出(tmp_path: Path) -> None:
    """与 `purge_loop` / `backup_loop` 同形状：`stop.wait()` 返回 True 即退出。"""
    import threading

    from kb.alerts.loop import alert_loop

    stop = threading.Event()
    stop.set()  # 立刻要求退出
    alert_loop(
        FakeStore(),
        _probes(),
        NullNotifier(),
        stop,
        tick_seconds=0.01,
        state_path=tmp_path / "s.json",
    )  # 应当返回而不是死循环


def test_alert_loop_单轮抛异常不会让线程死掉(tmp_path: Path, monkeypatch) -> None:
    """双层兜底的第二层：告警节拍出错不能让 api 退出
    （api 还在提供网页，退出只会让用户连「打开网页看看」也断掉）。
    """
    import threading

    import kb.alerts.loop as loop_mod

    calls: list[int] = []

    def _boom(*_a, **_k):  # type: ignore[no-untyped-def]
        calls.append(1)
        raise RuntimeError("这一轮炸了")

    monkeypatch.setattr(loop_mod, "run_once", _boom)
    stop = threading.Event()
    thread = threading.Thread(
        target=loop_mod.alert_loop,
        args=(FakeStore(), _probes(), NullNotifier(), stop),
        kwargs={"tick_seconds": 0.01, "state_path": tmp_path / "s.json"},
        daemon=True,
    )
    thread.start()
    # 让它跑几轮

    deadline = time.monotonic() + 2.0
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    thread.join(timeout=2.0)

    assert not thread.is_alive(), "线程必须能正常退出"
    assert len(calls) >= 2, "抛异常后必须继续下一轮，而不是退出"


def test_alert_loop启动日志写明周期与六项(caplog) -> None:
    """T04 判据 1 要 grep 到这一行，含「每 300 秒」「6 项检查」。

    日志里出现的是**配置的周期**，而不是硬编码的 300——
    否则排查时改 `KB_ALERT_TICK_SECONDS` 后日志会骗人。
    """
    import logging
    import threading

    from kb.alerts.loop import alert_loop

    stop = threading.Event()
    stop.set()
    with caplog.at_level(logging.INFO):
        alert_loop(
            FakeStore(),
            _probes(),
            NullNotifier(),
            stop,
            tick_seconds=300.0,
            state_path=None,
        )
    text = caplog.text
    assert "告警节拍启动" in text
    assert "300 秒" in text
    assert "6 项检查" in text


# ══ AlertStore Protocol ═════════════════════════════════════════


def test_FakeStore满足AlertStore协议() -> None:
    """结构化匹配：`FakeStore` 不继承任何东西，但方法签名对得上。

    这条用例的存在意义是：若 `AlertStore` 加了一个方法，
    `mypy` 会在 `run_once(store, ...)` 的调用点报错，
    而这条断言会在运行期先红一次。
    """
    store: AlertStore = FakeStore()
    assert (
        store.record(
            kind="k",
            level="warn",
            message="m",
            detail={},
            first_seen_at=NOW,
            notified=False,
        )
        == 1
    )
