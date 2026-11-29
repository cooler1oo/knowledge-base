"""告警层（E-23）：六项检查 + 一个通知渠道 + 去重抑制 + 告警历史表。

## 包内分层

| 模块 | 职责 | 边界 |
|---|---|---|
| `config.py` | 全部阈值、间隔、SMTP 与路径解析 | 零 IO（除读密码文件） |
| `checks.py` | 六项检查，产出 `Finding` | **不 import `kb.store` / `kb.api`**，能力由 `Probes` 注入 |
| `policy.py` | 跨项抑制、去重、抑制窗口、级别决策 | **纯函数**，不读盘不写盘 |
| `state.py` | 抑制状态本地 JSON（原子写） | 与 `kb/backup/state.py` 同型 |
| `notify.py` | `Notifier` 协议 + `SmtpNotifier` + `NullNotifier` | 发送失败返回 `False`，不抛 |
| `loop.py` | 节拍线程 + `run_once()` | 九步流程，异常一律吞掉 |

## 为什么这个包不 import `kb.store`

外部能力（库探活、Meili 探活、磁盘余量、worker 心跳、备份状态）全部通过
`Probes` 注入。`layer_rules.toml` 里登记了这条禁令——**不登记时它会被静默
漏检**，而 `kb/store` 是写库层，让判据直接摸库会让「改表结构」与「改告警
阈值」变成同一件事。

写 `alerts` 表只经 `kb/store/alerts.py`（`write_sql_allowed_prefixes`
会拦下其余位置的写库 SQL）。

## 导出的两样东西

`alert_loop`（装配到 api 的 lifespan）与 `run_once`（`--check-once` 与测试用）。
**不做惰性导出**：本包无重依赖（最重的 `smtplib` 是标准库），
`import kb.alerts` 的代价可以忽略，而 `__getattr__` 那种惰性写法会让
「`kb.alerts.alert_loop` 到底存不存在」在 IDE 与 mypy 里都变成谜。
"""

from __future__ import annotations

from .checks import BackupSnapshot, Finding, Kind, Level, Probes, produce
from .loop import CycleReport, alert_loop, run_once
from .notify import Notifier, NullNotifier, SmtpNotifier, build_notifier
from .policy import Decision, apply_gates, decide, next_state, repeat_interval
from .state import AlertState, ItemState, load_state, save_state

__all__ = [
    "AlertState",
    "BackupSnapshot",
    "CycleReport",
    "Decision",
    "Finding",
    "ItemState",
    "Kind",
    "Level",
    "Notifier",
    "NullNotifier",
    "Probes",
    "SmtpNotifier",
    "alert_loop",
    "apply_gates",
    "build_notifier",
    "decide",
    "load_state",
    "next_state",
    "produce",
    "repeat_interval",
    "run_once",
    "save_state",
]
