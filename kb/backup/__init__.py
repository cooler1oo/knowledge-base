"""数据自动备份（E-24）。技术方案 §6.5 的落地实现。

## 一句话

**每晚 22:30 把库 `pg_dump` 出来、连同媒体文件一起塞进 restic 仓库，并按
7 天/4 周/6 月保留快照。**

## 为什么备份的是 dump 而不是 PG 数据目录

技术方案 §6.5 修 N2 的核心：运行中的数据目录处于不断写入状态，直接拷贝得到
**页级撕裂副本**（各文件来自不同时间点），`initdb` 恢复时会因 WAL 不一致
拒绝启动。更坏的是「空闲期备份 + 立刻恢复」能成功，给出**假绿灯**——判据
过了，真出事时恢复不了。

`pg_dump -Fc` 拿的是事务一致的逻辑快照，恢复走 `pg_restore`，与 WAL 无关。

## 三个模块各管一段

| 模块 | 管什么 | 不碰什么 |
|---|---|---|
| `config` | 常量与路径解析 | 不执行命令、不做 IO |
| `runner` | 一次备份的全部动作（预检 → dump → restic backup → forget → 清本地） | 不知道「该不该跑」 |
| `scheduler` | 决定「现在该不该跑」 | 不执行备份动作 |

这样拆的理由：`runner.run_backup()` 是纯动作，可以手工跑、可以从
`scripts/backup_kb.py` 跑、可以从节拍线程跑，三处行为逐字相同。
「该不该跑」的判断一旦混进 runner，手工触发就会变成「重跑要先改状态文件」。
"""

from __future__ import annotations

from .config import (
    BACKUP_HOUR,
    BACKUP_MINUTE,
    DATABASE,
    DISPLAY_TZ,
    DUMP_DIR,
    DUMP_KEEP_DAYS,
    KEEP_DAILY,
    KEEP_MONTHLY,
    KEEP_WEEKLY,
    MEDIA_ROOT_DEFAULT,
    PASSFILE,
    RESTIC_REPO_DEFAULT,
    SNAPSHOT_TAG,
    STALE_AFTER_HOURS,
    media_root,
    restic_repo_default,
)
from .runner import BackupError, BackupResult, run_backup
from .scheduler import BackupScheduler, backup_loop, should_run_now

__all__ = [
    "BACKUP_HOUR",
    "BACKUP_MINUTE",
    "DATABASE",
    "DISPLAY_TZ",
    "DUMP_DIR",
    "DUMP_KEEP_DAYS",
    "KEEP_DAILY",
    "KEEP_MONTHLY",
    "KEEP_WEEKLY",
    "MEDIA_ROOT_DEFAULT",
    "PASSFILE",
    "RESTIC_REPO_DEFAULT",
    "SNAPSHOT_TAG",
    "STALE_AFTER_HOURS",
    "BackupError",
    "BackupResult",
    "BackupScheduler",
    "backup_loop",
    "media_root",
    "restic_repo_default",
    "run_backup",
    "should_run_now",
]
