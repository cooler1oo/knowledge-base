"""告警的手工入口（E-23 T03）。

```bash
python scripts/kb_alert.py --status        # 六项当前状态 + 两个 worker 阈值口径
python scripts/kb_alert.py --check-once    # 跑一个完整检查周期
python scripts/kb_alert.py --test-notify   # 发一封测试邮件（无渠道时仍 exit 0）
python scripts/kb_alert.py --simulate db_down worker_down   # 造一次假告警，验证链路
```

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 做成了（**包括「未配 SMTP」** ——降级是正常路径，不是失败） |
| 1 | 配了 SMTP 但发不出去（认证失败 / 网络不通） |
| 2 | 参数矛盾（同时给了两个动作）或库不可达 |

**判据 3 的反向语义**：无 SMTP 配置时 `--test-notify` 必须 exit 0。
没有通知渠道不等于不告警，也不等于失败（设计 §1.3）。这条判据专门防
「把降级写成一失败就报错」——那种写法会让用户以为功能坏了，而去排查一个
不存在的故障。

## 为什么 `--simulate` 存在

真机验证「抑制生效」需要等三个 5 分钟周期（判据 4）。`--simulate` 能直接
构造一次假 `Finding` 走完整链路（落库 → 发送 → 回填 → 状态文件），
不必真的把 Meili 停掉。它**不写 `alerts` 表之外的东西**，也不碰真实探针
——`--simulate` 给的是项名，探针全部被替换。

保留它的理由：判据 2/3/4 都是「真机核」，而真机上一次完整周期 5 分钟。
有一个能在 1 秒内重放链路的入口，排查「为什么没收到告警」才有第一步。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 允许直接从仓库根跑（与 `scripts/backup_kb.py` 同一做法）。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb.alerts import checks, config, loop, notify, policy  # noqa: E402
from kb.alerts.state import load_state  # noqa: E402
from kb.api import health  # noqa: E402
from kb.api.app import PooledAlertStore  # noqa: E402
from kb.backup import state as backup_state  # noqa: E402
from kb.store import alerts as alerts_store  # noqa: E402
from kb.store.config import PgConfig  # noqa: E402
from kb.store.db import Pool  # noqa: E402

#: 两个 worker 阈值的展示文案。**必须同时打印两个口径**（设计 §4.4）：
#: 只打印一个会让读的人以为另一个写错了。
_WORKER_THRESHOLD_NOTE = f"""\
worker 「活着」有两个阈值，服务两个不同的问题：
  · 90 秒（health.WORKER_STALE_AFTER）  = 网页显示用，回答「现在是不是正活着」
  · {config.WORKER_STALE_MINUTES} 分钟（alerts.WORKER_STALE_MINUTES）= 通知用，回答「要不要发邮件打扰」
  两者相差一个数量级以上是**刻意的**：合成一个会同时牺牲两边。
"""


def _build_probes(pool: Pool, *, meili_url: str, media_root: Path) -> checks.Probes:
    """把外部能力绑成 `Probes`。

    `backup_state` 探针读 `/backups/.backup-state.json` 并投影成窄结构
    `BackupSnapshot`：**刻意不复用 `BackupState`**，它带调度专用字段
    （`attempts_date` 等），告警层不该依赖它们（见 `checks.py` 的注释）。

    备份状态文件读不到时返回空快照而不是抛：那会让 `backup_stale` 判成
    「从未成功备份」→ crit。这个方向是对的——备份状态文件不见了，
    数据确实没有可确认的副本。

    `now` 用 `datetime.now(timezone.utc)`：容器内系统时区是 UTC，显式带
    `timezone.utc` 免掉「naive 与 aware 相减抛 TypeError」。
    """
    state_path = Path(
        __import__("os").environ.get("KB_BACKUP_STATE_FILE", "")
        or "/backups/.backup-state.json"
    )

    def _snapshot() -> checks.BackupSnapshot:
        raw = backup_state.load_state(state_path)
        return checks.BackupSnapshot(
            last_success=raw.success_at(),
            consecutive_failures=raw.consecutive_failures,
            last_error=raw.last_error,
            last_snapshot=raw.last_snapshot,
        )

    return checks.Probes(
        db_ok=lambda: health.db_ok(pool),
        meili_ok=lambda: health.meili_ok(meili_url),
        disk_free_gb=lambda: health.disk_free_gb(media_root),
        worker_heartbeat_at=lambda: health.worker_heartbeat_at(pool),
        backup_state=_snapshot,
        now=lambda: datetime.now(timezone.utc),
    )


def _pool_from_env() -> Pool:
    return Pool(PgConfig.from_env())


def _cmd_status(args: argparse.Namespace) -> int:
    """`--status`：六项当前状态 + 距上次通知多久 + 两个 worker 阈值口径。"""
    cfg = config.smtp_config()
    state = load_state(config.state_file_default())
    now = datetime.now(timezone.utc)
    channel_desc = (
        f"SMTP（{cfg.describe()}）" if cfg is not None else "无（降级：只写本地与接口）"
    )
    print(f"[告警] 检查周期 {int(config.tick_seconds())} 秒，通知渠道：{channel_desc}")
    print(f"[告警] 抑制状态文件：{config.state_file_default()}")
    print(_WORKER_THRESHOLD_NOTE.rstrip())

    # 抑制状态（本地 JSON）——PG 挂了也能读，这正是它不存库的理由。
    print("\n[抑制状态]（本地文件，PG 挂了也能读到）")
    if not state.items:
        print("  （全部 ok：没有任何项通知过）")
    for kind in checks.Kind:
        item = state.item(kind.value)
        if item.notified_at is None:
            print(f"  {kind.value:<15} ok")
            continue
        interval = policy.repeat_interval(item.last_level or checks.Level.WARN)
        age = now - item.notified_at
        due = (
            "从不重发（info）"
            if interval is None
            else f"{interval.total_seconds() / 3600:.0f} 小时后可重发"
        )
        print(
            f"  {kind.value:<15} firing  "
            f"上次通知 {age.total_seconds() / 60:.0f} 分钟前（{due}）"
        )

    # 未恢复的行（PG）。库不可达时如实说，不当成「没问题」。
    pool = _pool_from_env()
    print("\n[未恢复告警]（来自 alerts 表）")
    try:
        with pool.connection() as conn:
            total, worst = alerts_store.count_open(conn)
            by_kind = alerts_store.count_by_kind(conn)
        if total == 0:
            print("  0 条")
        else:
            print(f"  {total} 条，最严重级别：{worst}")
            for kind, count in sorted(by_kind.items()):
                print(f"    {kind:<15} {count} 条")
    except Exception as exc:  # noqa: BLE001 只读命令，库挂了要如实报告而不是崩
        print(f"  查不到（库不可达：{type(exc).__name__}: {exc}）")
        print("  ⚠ 库挂了正是 db_down 这条告警的场景；它的记录只在日志与邮箱里。")
    finally:
        pool.close_all()
    return 0


def _cmd_check_once(args: argparse.Namespace) -> int:
    """`--check-once`：跑一个完整周期，打印 `CycleReport`。

    **连跑两次第二次 `recorded == 0`** 是 T03 判据 6，也就是抑制生效的
    最小证据。
    """
    cfg = config.smtp_config()
    notifier = notify.build_notifier(cfg)
    probes = _build_probes(
        _pool_from_env(),
        meili_url=_meili_url(),
        media_root=_media_root(),
    )
    pool = _pool_from_env()
    try:
        report = loop.run_once(PooledAlertStore(pool), probes, notifier)
    finally:
        pool.close_all()
    print(
        f"[告警] 发现 {len(report.findings)} 项："
        f"{', '.join(str(f.kind) for f in report.findings) or '无'}"
    )
    if report.decision.silent:
        print("[告警] 静默（不重复打扰）：")
        for kind, reason in report.decision.silent:
            print(f"  {kind}: {reason}")
    print(
        f"[告警] 落库 {report.recorded} 行，通知 {report.notified} 条，"
        f"恢复 {len(report.decision.resolve)} 项"
    )
    if notifier.__class__ is notify.NullNotifier and report.decision.notify:
        print("[告警] 降级：未配置 SMTP，只写本地与接口（首页红条 + GET /api/alerts）")
    for error in report.errors:
        print(f"[告警] 错误：{error}")
    # 有落库错误时仍 exit 0：db_down 时写不进 PG 是预期行为，不是命令失败。
    return 0


def _cmd_test_notify(args: argparse.Namespace) -> int:
    """`--test-notify`：验证渠道。

    三种结果：

    | 情况 | 退出码 | 输出 |
    |---|---|---|
    | 未配 SMTP | **0** | 「降级：未配置 SMTP，只写本地与接口」 |
    | 配了且发出去 | 0 | `SMTP_ACCEPTED` |
    | 配了但失败 | 1 | 异常类型名（如 `SMTPAuthenticationError`），**不含密码** |
    """
    cfg = config.smtp_config()
    if cfg is None:
        print("[告警] 降级：未配置 SMTP，只写本地与接口")
        print(
            "[告警] 这不影响告警可用性：告警仍会落 alerts 表、进日志、"
            "在首页显示红条，GET /api/alerts 可读。"
        )
        print(
            "[告警] 要收邮件，配 KB_ALERT_SMTP_HOST / _PORT / _USER / _TO "
            "与密码文件（KB_ALERT_SMTP_PASSFILE，默认 "
            f"{config.smtp_passfile()}）。"
        )
        return 0

    sender = notify.SmtpNotifier(cfg)
    print(f"[告警] 发送测试邮件：{cfg.describe()}")
    try:
        result = sender.send_test(now=datetime.now(timezone.utc))
    except Exception as exc:  # noqa: BLE001 任何发信异常都要报出来，且绝不打印密码
        # **只打类型名与消息**，不打 `cfg`：`SmtpConfig.__repr__` 含密码。
        # 判据 5 要求输出含异常类型名且不含密码原文。
        print(f"[告警] 发送失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        print(
            "[告警] 提示：587 走 STARTTLS，465 需 KB_ALERT_SMTP_SSL=1；"
            "密码是邮箱的「授权码」而不是登录密码。",
            file=sys.stderr,
        )
        return 1
    print(f"[告警] {result}")
    return 0


def _cmd_simulate(args: argparse.Namespace) -> int:
    """`--simulate <kind>...`：直接构造能让 `produce()` 产出指定项的探针，
    然后走**真实的** `run_once` 九步链路。

    ## 为什么不用「凭空造一条 Finding」

    造 `Finding` 再手动 record/send 会绕过 `produce()` 的跨项门控与
    `decide()` 的抑制判断，于是「模拟通了」并不能证明真链路通。改成造假探针后，
    走的是与生产完全相同的代码路径——包括 `db_down` 触发时**只报一项**这个
    行为（给 `db_down` 与 `meili_down` 同时模拟，输出里只会出现 `db_down`，
    这不是缩水，这就是真机上的样子）。

    ## 状态文件会被真的写

    所以「同一项连跑两次，第二次 `待通知 0 条`」在 `--simulate` 上也能验——
    这正是判据 2/4 需要的抑制证据，而不必等三个 5 分钟周期。
    `KB_ALERT_STATE_FILE` 可以指向临时文件，避免污染生产的抑制状态。
    """
    selected: list[checks.Kind] = []
    for raw in args.simulate:
        try:
            selected.append(checks.Kind(raw))
        except ValueError:
            valid = ", ".join(kind.value for kind in checks.Kind)
            print(f"[告警] 不认识的项：{raw}（可选：{valid}）", file=sys.stderr)
            return 2

    probes = _simulated_probes(set(selected))
    cfg = config.smtp_config()
    notifier = notify.build_notifier(cfg)
    pool = _pool_from_env()
    try:
        report = loop.run_once(PooledAlertStore(pool), probes, notifier)
    finally:
        pool.close_all()

    print(f"[告警] 模拟输入：{', '.join(k.value for k in selected)}")
    print(
        f"[告警] produce 产出 {len(report.findings)} 项："
        f"{', '.join(str(f.kind) for f in report.findings) or '无'}"
        + (
            "（注意：db_down 触发时其余项被跨项门控丢弃，这是设计行为）"
            if checks.Kind.DB_DOWN in selected
            else ""
        )
    )
    # 把每条的 message 与级别打出来：这是模拟的主要产出，
    # 而 `message` 正是会进 `alerts.message` 和邮件正文的同一句话
    # （设计 §8 共享知识第 12 条），所以看到它就等于看到了用户会看到什么。
    for finding in report.findings:
        print(f"  [{finding.level}] {finding.kind}: {finding.message}")
    if report.decision.silent:
        print("[告警] 被抑制（说明抑制逻辑生效）：")
        for kind, reason in report.decision.silent:
            print(f"  {kind}: {reason}")
    print(f"[告警] 待通知 {len(report.decision.notify)} 条")
    print(
        f"[告警] 落库 {report.recorded} 行，通知 {report.notified} 条，"
        f"恢复 {len(report.decision.resolve)} 项"
    )
    if notify.is_null(notifier) and report.decision.notify:
        print("[告警] 降级：未配置 SMTP，只写本地与接口（首页红条 + GET /api/alerts）")
    for error in report.errors:
        print(f"[告警] 错误：{error}")
    print("[告警] 抑制状态已更新：同一项再跑一次会得到 `待通知 0 条`")
    return 0


def _simulated_probes(selected: set[checks.Kind]) -> checks.Probes:
    """造一组探针，让 `produce()` 恰好产出 `selected` 里的项。

    默认一切都是健康的，逐项按选中集合打坏。`db_down` 只打坏 `db_ok`：
    worker 心跳探针仍然返回正常值——而 `produce()` 的门控会让它根本不跑，
    这恰好验证了门控本身。
    """
    now = datetime.now(timezone.utc)
    db_down = checks.Kind.DB_DOWN in selected
    healthy_backup = checks.BackupSnapshot(last_success=now - timedelta(hours=1))
    broken_backup = checks.BackupSnapshot(consecutive_failures=1, last_error="模拟失败")
    stale_backup = checks.BackupSnapshot(last_success=None)
    wants_backup_broken = checks.Kind.BACKUP_FAILED in selected
    wants_backup_stale = checks.Kind.BACKUP_STALE in selected

    if wants_backup_stale:
        backup = stale_backup
    elif wants_backup_broken:
        backup = broken_backup
    else:
        backup = healthy_backup

    return checks.Probes(
        db_ok=lambda: not db_down,
        meili_ok=lambda: checks.Kind.MEILI_DOWN not in selected,
        disk_free_gb=lambda: (
            config.DISK_CRIT_GB - 0.5
            if checks.Kind.DISK_LOW in selected and _wants_crit_disk()
            else (
                config.DISK_WARN_GB - 0.5 if checks.Kind.DISK_LOW in selected else 100.0
            )
        ),
        worker_heartbeat_at=(
            (lambda: None)
            if checks.Kind.WORKER_DOWN in selected
            else (lambda: now - timedelta(minutes=2))
        ),
        backup_state=(lambda: backup),
        now=lambda: now,
    )


def _wants_crit_disk() -> bool:
    """`KB_ALERT_SIMULATE_DISK_CRIT=1` 时把模拟磁盘压到严重线以下，验 warn→crit。"""
    import os

    return os.environ.get("KB_ALERT_SIMULATE_DISK_CRIT", "").strip() == "1"


def _meili_url() -> str:
    import os

    return os.environ.get("KB_MEILI_URL", "http://127.0.0.1:7700")


def _media_root() -> Path:
    import os

    return Path(os.environ.get("KB_MEDIA_ROOT", str(Path.home() / "media")))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/kb_alert.py",
        description="E-23 运维告警的手工入口（四个动作互斥）",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true", help="六项当前状态与阈值口径")
    group.add_argument("--check-once", action="store_true", help="跑一个完整检查周期")
    group.add_argument(
        "--test-notify", action="store_true", help="发一封测试邮件（无渠道时仍 exit 0）"
    )
    group.add_argument(
        "--simulate",
        nargs="+",
        metavar="KIND",
        help="构造假告警走完整链路（可选：db_down worker_down backup_failed "
        "backup_stale disk_low meili_down）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse 的参数矛盾（含同给两个动作）本来就是 exit 2，这里显式
        # 说明一句，让「判据 7：`--init --status` → exit 2」的意图留在代码里。
        return int(exc.code or 2)

    if args.status:
        return _cmd_status(args)
    if args.check_once:
        return _cmd_check_once(args)
    if args.test_notify:
        return _cmd_test_notify(args)
    if args.simulate:
        return _cmd_simulate(args)
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
