"""抑制状态的本地 JSON 读写（E-23 T01）。

## 为什么抑制状态不能进 PG（本模块存在的全部理由）

`db_down` 这条告警的定义就是「PG 连不上」。抑制状态若存在 `alerts` 表里，
那么 PG 挂掉时这条告警每 5 分钟都会判定「查不到上次通知时刻」→ 每 5 分钟发
一封邮件 → 一天 288 封。这不是理论风险，是 `db_down` 的字面含义（设计 §1.6、
时序图「图二」）。

所以两种东西分工不可互换：

| 东西 | 存哪 | 为什么不能换 |
|---|---|---|
| 通知事件的历史 | `alerts` 表 | 要能 SQL 过滤 + 时间范围查询（「上周三为什么没备份」） |
| **抑制状态**（上次通知时刻 / 是否在坏） | **本地 JSON** | **PG 挂了正是要告警的头号场景** |

## 与 `kb/backup/state.py` 逐字同型的三个共同点（不是巧合）

| 共同点 | 理由 |
|---|---|
| JSON + `version` 字段 | 结构变更时读不懂就退回空状态（最坏后果：多发一条通知，比「读不懂就崩」好） |
| 原子写（`.tmp` + `os.replace`） | 节拍线程写、另一个线程/进程可能同时在读；直接 `write_text` 会留一个空文件窗口，读到空 = 「从未通知过」= 立刻重发 |
| 任何异常退回空状态、绝不抛 | 它是辅助信息。损坏的最坏后果是多发一封邮件；抛异常会让节拍线程每 5 分钟崩一次 |

## 为什么不把抑制状态放日志里

日志无结构、无原子写、会被 supervisor 轮转。「上次通知时刻」是一个必须精确
读回的值，不是一个可以事后 grep 的痕迹。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .checks import Level
from .config import state_file_default

#: 状态文件格式版本。读到不认识的版本按空状态处理（见模块注释的表格）。
STATE_VERSION = 1


@dataclass(frozen=True)
class ItemState:
    """抑制状态文件里每个 `kind` 的值。

    **只有两个持久状态**（`ok` / `firing`），靠 `notified_at` 是否为 `None`
    区分，没有第三个字段（设计 §5.1）：

    | `notified_at` | 含义 |
    |---|---|
    | `None` | `ok`：从没通知过（或已恢复并被清空） |
    | 非 `None` | `firing`：上次通知是这个时刻，抑制窗口由 `now - notified_at` 算出来 |

    为什么「抑制窗口过了没有」不存成状态：它完全由时间算得出来，存下来只会
    多一个「状态与时间不一致」的故障源。
    """

    #: 上次**真的发出去**通知的时刻。`info` 级永远是 `None`（从不推送）。
    notified_at: datetime | None = None
    #: 这件事最初被发现的时刻。重复提醒时要沿用原值，不能覆盖——
    #: 覆盖之后「这件事从什么时候开始坏的」就丢了（设计 §4.1 `first_seen_at`）。
    first_seen_at: datetime | None = None
    #: 上次判定时的级别。两处用它：
    #: ① 恢复通知的级别（用「当时的严重程度」说「已恢复」，而不是用今天的级别）；
    #: ② `warn` 升 `crit` 时抑制窗口会**自动缩短**——`is_suppressed` 按
    #:    `repeat_interval(当前级别)` 判，而 crit 是 4 小时、warn 是 24 小时。
    #:    所以「磁盘从 15 GB 掉到 5 GB 以下」会在下一次检查就重发一次，
    #:    不需要额外的「升级通知」代码路径（设计 §5.1 只有两张状态、一个参数）。
    last_level: Level | None = None


@dataclass(frozen=True)
class AlertState:
    """整个抑制状态文件。

    `items` 的键是 `Kind` 的**字符串值**（`"db_down"`），不是枚举对象：
    文件里存的就是字符串，读回时也不必再转一次。
    """

    version: int = STATE_VERSION
    items: dict[str, ItemState] = field(default_factory=dict)
    #: 未知的顶层字段原样保留：旧版本代码读到新版本写的文件时不丢信息。
    extra: dict[str, object] = field(default_factory=dict)

    def item(self, kind: str) -> ItemState:
        """取某项状态；不存在时返回一个全空值（= `ok`）。

        返回空值而不是 `None`：调用方（`policy`）对「不存在」与「存在但全空」
        的处理完全一样，多一个 `None` 分支只是多一处要写 `if x is None`。
        """
        return self.items.get(kind, ItemState())

    def with_item(self, kind: str, item: ItemState) -> AlertState:
        """返回替换了某项的新状态。`AlertState` 不可变，每次改动产新对象。"""
        items = dict(self.items)
        items[kind] = item
        return replace(self, items=items)

    def without_item(self, kind: str) -> AlertState:
        """返回删掉某项的新状态。恢复后调用——清空等于回到 `ok`。"""
        items = {k: v for k, v in self.items.items() if k != kind}
        return replace(self, items=items)


def _parse_dt(raw: object) -> datetime | None:
    """ISO 字符串 → 带时区的 `datetime`。

    **不带时区的按 UTC 处理**：容器内系统时区是 UTC，而文件里写的是带时区的
    字符串；若某次人工改文件漏了时区，按本地时间解释会把「4 小时前」
    算成「8 小时前」或「刚刚」，抑制窗口就错了。按 UTC 是唯一不会随部署环境
    变化的解释（设计 §8 共享知识第 4 条）。
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _parse_level(raw: object) -> Level | None:
    """级别字符串 → `Level`。不认识的值返回 `None`（等于「上次级别未知」）。"""
    if not isinstance(raw, str):
        return None
    try:
        return Level(raw)
    except ValueError:
        return None


#: `_KNOWN` 之外的一律进 `AlertState.extra`。
_KNOWN = ("version", "items")


def _load_item(raw: object) -> ItemState:
    """把一个 item 的原始 JSON 收成 `ItemState`。

    只认三个已知键，其余忽略：`version` 门控已经保证「结构对得上」，
    而多留一份「未知键」的副本会让「写回时是否要合并旧值」变成一个新的
    判断点，收益是零（这些键下一次写入就没了）。
    """
    if not isinstance(raw, dict):
        return ItemState()
    return ItemState(
        notified_at=_parse_dt(raw.get("notified_at")),
        first_seen_at=_parse_dt(raw.get("first_seen_at")),
        last_level=_parse_level(raw.get("last_level")),
    )


def load_state(path: Path | None = None) -> AlertState:
    """读抑制状态。**任何异常都退回空状态**，绝不抛。

    理由见模块注释的第三行表格：抛异常会让 api 的节拍线程每 5 分钟崩一次，
    而它损坏的最坏后果只是多发一封邮件。
    """
    target = path or state_file_default()
    try:
        raw_text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return AlertState()
    try:
        data = json.loads(raw_text)
    except (ValueError, TypeError):
        return AlertState()
    if not isinstance(data, dict):
        return AlertState()
    if data.get("version") not in (None, STATE_VERSION):
        # 不认识的版本：按空状态处理。最坏后果是多发一条通知，
        # 比「读不懂就崩」好（与 `kb/backup/state.py` 同一立场）。
        return AlertState()

    raw_items = data.get("items")
    items: dict[str, ItemState] = {}
    if isinstance(raw_items, dict):
        items = {str(k): _load_item(v) for k, v in raw_items.items()}
    extra = {k: v for k, v in data.items() if k not in _KNOWN}
    return AlertState(version=STATE_VERSION, items=items, extra=extra)


def _dump_item(item: ItemState) -> dict[str, object]:
    return {
        "notified_at": item.notified_at.isoformat() if item.notified_at else None,
        "first_seen_at": (
            item.first_seen_at.isoformat() if item.first_seen_at else None
        ),
        "last_level": str(item.last_level) if item.last_level else None,
    }


def save_state(state: AlertState, path: Path | None = None) -> None:
    """原子写状态文件（临时文件 + `os.replace`）。

    **必须原子**：节拍线程写这个文件时，另一个读方（下一次 tick、或手工跑的
    `--status`）可能在读。直接 `write_text` 会留一个「已清空但未写入」的窗口，
    读到的空文件会让 `load_state` 退回空状态——即「从未通知过」——于是立刻
    重发一封邮件。这不是理论风险：一次检查要查 4 次库 + 1 次 HTTP，窗口足够撞上。

    目录不存在时 `mkdir(parents=True)`：`/backups/` 由 E-24 建，但测试与
    `KB_ALERT_STATE_FILE` 覆盖时可能指向一个还不存在的临时路径。
    """
    target = path or state_file_default()
    payload: dict[str, object] = {
        "version": STATE_VERSION,
        "items": {k: _dump_item(v) for k, v in state.items.items()},
        **state.extra,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


__all__ = [
    "STATE_VERSION",
    "AlertState",
    "ItemState",
    "load_state",
    "save_state",
]
