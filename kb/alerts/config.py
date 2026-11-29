"""告警层的全部常量与路径解析，集中一处（E-23 T01）。

## 为什么单独成文件

这里的每个数字都对应 `docs/tech/2026-11-29-E-23运维告警设计.md` 的一条论证
（§1.2 的六项进/三项不进、§1.4 的重复间隔算术、§4.4 的两个 worker 阈值）。
散在 `checks.py` / `policy.py` / `notify.py` 里，改「warn 多久重发一次」要翻三个
文件核对口径，而 `policy.repeat_interval()` 与邮件正文里的「每 24 小时提醒一次」
必须是同一个数——两处各写一次必然漂移，漂移之后的表现是「邮件说 24 小时、
实际 4 小时发一次」，没有任何地方会报错。

与 `kb/backup/config.py` 同型：常量 + `xxx_default()` 形式的环境变量解析函数。

## 本模块唯一的 IO

`smtp_config()` 要读密码文件（`/etc/kb/alert-smtp.pass`），这是全文件唯一的
文件读取。**不把它拆到别处**：密码路径的解析（`smtp_passfile()`）与读取必须
挨在一起，否则 `notify.py` 与 `scripts/kb_alert.py` 会各写一份「去哪儿读密码」，
而两份的差异（一个 strip 一个不 strip）在「密码末尾有换行」时就变成
`SMTPAuthenticationError`——那时没人会想到是换行。

## 密码不进 supervisor 配置

`deploy/supervisor/*.conf` 是 644，密码进那里等于公开（与 E-24 的 restic 密码
同一立场）。所以配置里只有 `KB_ALERT_SMTP_PASSFILE`（一个路径），密码本身在
600 的文件里。`KB_ALERT_SMTP_PASS` 这个环境变量只给测试与临时排查用。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

# ── 时区 ──────────────────────────────────────────────────────
#: 展示时区。容器内系统时区是 UTC（E-24 §3.5 实测 `date +%Z` → `UTC`），
#: 邮件正文、日志与 `/api/alerts` 的响应都按这个时区格式化。
#: 依据设计 §8 共享知识第 4 条。
DISPLAY_TZ = "Asia/Shanghai"

# ── 节拍 ──────────────────────────────────────────────────────
#: 检查周期（秒）。300 秒 = 一天 288 次检查。依据设计 §1.4：
#: worker 心跳 30 秒一次，5 分钟 = 10 个心跳周期，一次慢抓取（R3 实测 10–20 秒）
#: 不会让 `worker_down` 误报。60 秒会让日志噪声翻五倍且对日级事件（备份）
#: 没有额外信息量；900 秒会让 `worker_down` 的发现延迟最坏到半小时。
TICK_SECONDS = 300.0

#: 覆盖节拍的变量。**只给测试与排查用，生产不设**：设计 §6 判据 2b 靠它把
#: 「停 Meili → 等一个周期」压到 20 秒。生产必须是 300。
TICK_ENV = "KB_ALERT_TICK_SECONDS"

# ── 六项检查的阈值 ────────────────────────────────────────────
#: worker 心跳多久算死（**通知口径**）。15 分钟 = 30 个心跳周期。
#:
#: **与 `kb/api/health.py::WORKER_STALE_AFTER`（90 秒）必须不同**，这不是矛盾，
#: 是两个问题（设计 §4.4）：
#:   - 90 秒回答「现在打开网页，worker 是不是正活着」→ 只影响显示，误报无代价
#:   - 15 分钟回答「要不要发一封邮件打扰用户」→ 误报三次之内用户就不再看了
#: 合并成一个常量的后果是同时牺牲两边：选 90 秒告警充满误报，选 15 分钟
#: 网页在 worker 已死 14 分钟时仍显示绿色。
WORKER_STALE_MINUTES = 15

#: 磁盘告警线（GB）。161 GB 的约 9%。平板 2026-11-29 实测可用 161 GB。
DISK_WARN_GB = 15.0

#: 磁盘严重线（GB）。低于它 `disk_low` 从 warn 升为 crit：
#: PG 的 WAL 与系统本身都可能出问题（设计 §9 第 6 条）。
DISK_CRIT_GB = 5.0

#: 距上次**成功**备份多久算陈旧（小时）。48 而不是 24：E-24 的保留策略是
#: 7 天日级快照，一天没备仍有 6 天余量；48 小时是「连两天都没备成」，
#: 那时候才值得 crit。
BACKUP_STALE_HOURS = 48

#: 备份连续失败几次后从 warn 升 crit（设计 §9 第 7 条）。
#: 2 次：一次失败仍有 6 天余量，两次说明不是偶发。改成 1 只需改这个数，
#: `tests/test_alerts_policy.py` 里只有一条用例跟着改。
BACKUP_FAILED_CRIT_AFTER = 2

# ── 重复间隔（抑制窗口）────────────────────────────────────────
#: `crit` 重发间隔（小时）。4 小时：夜间睡眠 8 小时期间最多 2 条，
#: 不会把「严重」变成噪声；而磁盘在 24 小时内从 15 GB 掉到 0 是可能的，
#: 一天一条太稀。
CRIT_REPEAT_HOURS = 4

#: `warn` 重发间隔（小时）。24 小时：警告的定义就是「不紧急」，
#: 一天提醒一次、直到修好，是「不忘记」与「不烦人」的中间点。
WARN_REPEAT_HOURS = 24

#: 级别 → 重发间隔。**`None` 表示从不推送**（`info` 只进表与日志）。
#:
#: 为什么用 `None` 而不是一个很大的 `timedelta`：后者是伪装——它让
#: 「从不推送」变成一个可以过期的状态，读代码的人无法从 `timedelta(days=3650)`
#: 看出意图。两状态（推 / 不推）用一个可空值表达，比一个魔法大数诚实。
#:
#: 键是 `Level` 的**字符串值**（不是枚举对象），因为抑制状态文件里存的也是
#: 字符串；`dict[Level, ...]` 与 `dict[str, ...]` 混用会在 `StrEnum` 的
#: 哈希等价上留下「看起来一样其实不一样」的隐患。
REPEAT_INTERVAL: dict[str, timedelta | None] = {
    "crit": timedelta(hours=CRIT_REPEAT_HOURS),
    "warn": timedelta(hours=WARN_REPEAT_HOURS),
    "info": None,
}

# ── 路径 ──────────────────────────────────────────────────────
#: 抑制状态文件。**刻意与 E-24 的 `.backup-state.json` 同目录**：两者都是
#: 「运维状态」，且都必须在 PG 挂掉时仍然可用——`db_down` 正是头号告警场景，
#: 抑制状态一旦存进 PG，那条告警每 5 分钟都会判定「查不到上次通知」，
#: 一天 288 封邮件（设计 §1.6）。
STATE_FILE = Path("/backups/.alerts-state.json")

#: SMTP 授权码文件。600 权限。**不是邮箱登录密码**：QQ / 163 都要单独申请。
SMTP_PASSFILE = Path("/etc/kb/alert-smtp.pass")

# ── SMTP ──────────────────────────────────────────────────────
#: STARTTLS 端口（先明文连上再升级加密）。
SMTP_PORT_DEFAULT = 587
#: SSL 端口（一开始就加密）。`KB_ALERT_SMTP_SSL=1` 且未显式给端口时用它。
SMTP_SSL_PORT = 465


@dataclass(frozen=True)
class SmtpConfig:
    """发信所需的全部参数。

    `password` 在这里是**明文**，因此 `__repr__` 不能直接用它——`repr()` 会进
    日志、进异常消息、进 `--status` 的输出。要打印就用 `describe()`。
    """

    host: str
    port: int
    user: str
    password: str
    to: str
    use_ssl: bool = False

    def describe(self) -> str:
        """给人看的一句话，**不含密码**。日志与 `--status` 用它。"""
        mode = "SSL" if self.use_ssl else "STARTTLS"
        return f"{self.host}:{self.port} → {self.to}（用户 {self.user}，{mode}）"


def _env(name: str) -> str:
    """取环境变量并 strip。空串视同未设置。

    strip 是必须的：supervisor 的 `environment=` 一行里多打一个空格，
    值就带尾空格，而 `smtplib` 拿它去登录报的是「认证失败」，
    看不出是空格。
    """
    return os.environ.get(name, "").strip()


def _flag(name: str) -> bool:
    """布尔环境变量。只有显式的几种「开」写法算真，其余（含未设置）算假。"""
    return _env(name).lower() in {"1", "true", "yes", "on"}


def alert_enabled() -> bool:
    """告警节拍是否要在 api 进程里装配。

    默认**开**。`KB_ALERT_ENABLED=0` 关掉——用于「临时检修不想被邮件打扰」。
    默认开是对的：AGENTS.md 的立场是「能机器执行的不靠自觉」，默认关等于
    要靠人记得开，而没人记得。
    """
    return _env("KB_ALERT_ENABLED").lower() not in {"0", "false", "no", "off"}


def channel() -> str:
    """通知渠道：`"smtp"` 或 `"none"`。

    默认 `smtp`——**但「默认 smtp」不等于「默认能发」**：`smtp_config()`
    在参数不齐时返回 `None`，装配层据此构造 `NullNotifier`。
    「没有渠道」是一条正常路径，不是异常分支（设计 §8 共享知识第 8 条）。
    """
    raw = _env("KB_ALERT_CHANNEL").lower()
    if raw in {"none", "off", "0", "false", "no"}:
        return "none"
    return "smtp"


def tick_seconds() -> float:
    """检查周期（秒）。`KB_ALERT_TICK_SECONDS` 可覆盖，非法或非正数退回默认。"""
    raw = _env(TICK_ENV)
    if not raw:
        return TICK_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return TICK_SECONDS
    # 0 或负数会让 `stop.wait(0)` 变成忙循环，把平板电池烧掉。
    # 静默退回默认比崩溃好：这是排查用的变量，不是生产配置。
    return value if value > 0 else TICK_SECONDS


def state_file_default() -> Path:
    """抑制状态文件路径。`KB_ALERT_STATE_FILE` 可覆盖（测试用临时文件）。"""
    raw = _env("KB_ALERT_STATE_FILE")
    return Path(raw) if raw else STATE_FILE


def smtp_passfile() -> Path:
    """SMTP 授权码文件路径。`KB_ALERT_SMTP_PASSFILE` 可覆盖。"""
    raw = _env("KB_ALERT_SMTP_PASSFILE")
    return Path(raw) if raw else SMTP_PASSFILE


def _read_password() -> str:
    """读密码：环境变量优先，其次是 600 的密码文件。

    环境变量优先是为了让「故意写错密码」这条判据（T03 判据 5）能一行命令
    构造出来，不用去改 600 的文件。文件读不到时返回空串——空密码等于
    「没配好」，由 `smtp_config()` 判成 `None` 走降级，不抛异常。
    """
    direct = _env("KB_ALERT_SMTP_PASS")
    if direct:
        return direct
    try:
        # `read_text` 后 strip：`echo xxx > file` 会留一个换行，
        # 带着换行去认证必然失败，而报错只说「认证失败」。
        return smtp_passfile().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def smtp_config() -> SmtpConfig | None:
    """SMTP 参数齐备时返回配置，否则返回 `None`（= 走 `NullNotifier`）。

    **`None` 是正常返回，不是错误**（设计 §1.3）：未配 SMTP 时告警仍然落库、
    仍然进日志、仍然在首页亮红条。反向判据是「无配置时
    `--test-notify` 必须 exit 0」——没有渠道不能算失败。

    四个必需项（host / user / to / password）缺任意一个都返回 `None`：
    少一个就发不出去，构造一个「注定失败的 SmtpNotifier」只会让 5 分钟后
    的日志里多一条 `SMTPAuthenticationError`，而真正的问题（没配）被埋掉。
    """
    if channel() == "none":
        return None
    host = _env("KB_ALERT_SMTP_HOST")
    user = _env("KB_ALERT_SMTP_USER")
    to = _env("KB_ALERT_SMTP_TO")
    password = _read_password()
    if not (host and user and to and password):
        return None

    use_ssl = _flag("KB_ALERT_SMTP_SSL")
    raw_port = _env("KB_ALERT_SMTP_PORT")
    port = SMTP_SSL_PORT if use_ssl else SMTP_PORT_DEFAULT
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            # 端口写错时保住「SSL/非 SSL」的默认端口，而不是退回 587：
            # 465 上的 587 端口连不上，报错是超时，排查方向会跑偏。
            pass
    return SmtpConfig(
        host=host,
        port=port,
        user=user,
        password=password,
        to=to,
        use_ssl=use_ssl,
    )


__all__ = [
    "BACKUP_FAILED_CRIT_AFTER",
    "BACKUP_STALE_HOURS",
    "CRIT_REPEAT_HOURS",
    "DISK_CRIT_GB",
    "DISK_WARN_GB",
    "DISPLAY_TZ",
    "REPEAT_INTERVAL",
    "SMTP_PASSFILE",
    "SMTP_PORT_DEFAULT",
    "SMTP_SSL_PORT",
    "STATE_FILE",
    "TICK_ENV",
    "TICK_SECONDS",
    "WARN_REPEAT_HOURS",
    "WORKER_STALE_MINUTES",
    "SmtpConfig",
    "alert_enabled",
    "channel",
    "smtp_config",
    "smtp_passfile",
    "state_file_default",
    "tick_seconds",
]
