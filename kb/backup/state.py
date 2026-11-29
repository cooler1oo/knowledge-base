"""备份调度状态：上次成功、上次尝试、失败次数（E-24）。

## 为什么状态要落盘

「今天备份过了吗」不能靠内存里的变量：worker 会被 supervisor 重启（`autorestart=true`），
平板也会重启。状态在内存里，每次重启都会认为「今天没备过」，于是每次重启都跑一次
备份——而重启正好是最频繁的操作。

## 为什么用 JSON 而不是数据库表

此刻 PG 可能正是**连不上**才需要这个文件来判断「要不要重试」。把调度状态放进
要备份的那个数据库里，是一种循环依赖：库挂了 → 读不到「上次成功时间」→ 判断
不了 → 只好盲跑。

## 为什么字段是「日期 + 计数」而不是「最后一次尝试时间」

只有时间戳时，判「今天试了几次」要遍历日志。有 `attempts_date` + `attempts_count`
两个字段，`attempts_today()` 是一次比较。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from .config import DISPLAY_TZ, state_file_default

#: 状态文件格式版本。将来改结构时据此决定要不要迁移；读到不认识的版本按空状态处理
#: （最坏后果是多重跑一次备份，比「读不懂就崩」好）。
STATE_VERSION = 1


def _local_date(now: datetime) -> str:
    """本地日期（`DISPLAY_TZ`）的 `YYYY-MM-DD`。

    **不能用 `now.date()`**：容器内系统时区是 UTC（实测 `date +%Z` → `UTC`），
    而 22:30 是北京时间。UTC 22:30 已经是北京次日 06:30，用 UTC 日期会把
    「今天」算错一天。
    """
    from zoneinfo import ZoneInfo

    return now.astimezone(ZoneInfo(DISPLAY_TZ)).date().isoformat()


@dataclass(frozen=True)
class BackupState:
    """调度状态的不可变快照。

    不可变是为了让「读 → 判断 → 写」这条链上的中间态不会被人手改掉：
    `should_run_now()` 拿到的一定是读盘那一刻的值。
    """

    #: 上次**成功**备份的完成时刻（带时区的 ISO 字符串）。`None` 表示从未成功。
    last_success: str | None = None
    #: 上次**尝试**的时刻，成功失败都记。用来算重试间隔。
    last_attempt: str | None = None
    #: 上次失败的原因。成功后清空。
    last_error: str | None = None
    #: 上次成功的快照 id。排查「哪天的快照对应哪天的库」时用得上。
    last_snapshot: str | None = None
    #: 连续失败次数。达到 3 次后日志降级（见 `runner`），避免刷屏。
    consecutive_failures: int = 0
    #: 尝试计数所属的本地日期。
    attempts_date: str = ""
    #: 该日期内已尝试次数。
    attempts_count: int = 0
    #: 未知字段原样保留：旧版本代码读到新版本写的文件时不丢信息。
    extra: dict[str, object] = field(default_factory=dict)

    def success_at(self) -> datetime | None:
        """上次成功时间解析成带时区的 `datetime`；解析失败返回 `None`。"""
        return _parse_dt(self.last_success)

    def attempt_at(self) -> datetime | None:
        return _parse_dt(self.last_attempt)

    def attempts_today(self, now: datetime) -> int:
        """`now` 所在本地日期已尝试的次数。跨天后自动归零。"""
        return self.attempts_count if self.attempts_date == _local_date(now) else 0

    def with_attempt(self, now: datetime, error: str | None) -> BackupState:
        """记录一次尝试。失败时 `consecutive_failures` 加一，成功时清零。"""
        today = _local_date(now)
        same_day = self.attempts_date == today
        count = (self.attempts_count if same_day else 0) + 1
        if error is None:
            return replace(
                self,
                last_attempt=now.isoformat(),
                last_success=now.isoformat(),
                last_error=None,
                consecutive_failures=0,
                attempts_date=today,
                attempts_count=count,
            )
        return replace(
            self,
            last_attempt=now.isoformat(),
            last_error=error,
            consecutive_failures=self.consecutive_failures + 1,
            attempts_date=today,
            attempts_count=count,
        )


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


#: `_KNOWN` 之外一律进 `extra`，见 `BackupState.extra` 的说明。
_KNOWN = (
    "version",
    "last_success",
    "last_attempt",
    "last_error",
    "last_snapshot",
    "consecutive_failures",
    "attempts_date",
    "attempts_count",
)


def load_state(path: Path | None = None) -> BackupState:
    """读状态。**任何异常都退回空状态**，绝不抛。

    理由：这个文件是辅助信息。它损坏（原子写中断、磁盘满）时最坏后果是「多跑
    一次备份」；而抛异常会让调度线程在每次 tick 上崩一次，那才是真故障。
    """
    target = path or state_file_default()
    try:
        raw_text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return BackupState()
    try:
        data = json.loads(raw_text)
    except (ValueError, TypeError):
        return BackupState()
    if not isinstance(data, dict):
        return BackupState()
    if data.get("version") not in (None, STATE_VERSION):
        # 不认识的版本：按空状态处理，理由见 STATE_VERSION 的注释
        return BackupState()

    def _str(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) and value else None

    def _int(key: str) -> int:
        value = data.get(key)
        return value if isinstance(value, int) and value >= 0 else 0

    extra = {k: v for k, v in data.items() if k not in _KNOWN}
    return BackupState(
        last_success=_str("last_success"),
        last_attempt=_str("last_attempt"),
        last_error=_str("last_error"),
        last_snapshot=_str("last_snapshot"),
        consecutive_failures=_int("consecutive_failures"),
        attempts_date=_str("attempts_date") or "",
        attempts_count=_int("attempts_count"),
        extra=extra,
    )


def save_state(state: BackupState, path: Path | None = None) -> None:
    """原子写状态文件（临时文件 + `os.replace`）。

    **必须原子**：节拍线程写这个文件时，`load_state` 可能在另一个线程/另一个
    进程里读。直接 `write_text` 会留一个「已清空但未写入」的窗口，读到的空文件
    会让 `load_state` 退回空状态——即「从未备份过」——于是立刻重跑一次备份。
    这不是理论风险：备份本身要几十秒，窗口足够撞上。
    """
    target = path or state_file_default()
    payload: dict[str, object] = {
        "version": STATE_VERSION,
        "last_success": state.last_success,
        "last_attempt": state.last_attempt,
        "last_error": state.last_error,
        "last_snapshot": state.last_snapshot,
        "consecutive_failures": state.consecutive_failures,
        "attempts_date": state.attempts_date,
        "attempts_count": state.attempts_count,
        **state.extra,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
