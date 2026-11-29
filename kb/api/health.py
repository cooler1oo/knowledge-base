"""五项健康检查 + 两个告警摘要字段（E-23 T04）。

口径按技术方案 §8.2：

```
{ "ok": true, "dbOk": true, "meiliOk": true, "workerOk": true,
  "diskFreeGb": 42.1, "workerHeartbeatAt": "...",
  "alertsOpen": 1, "alertsWorst": "warn" }
```

`workerOk` 必须有真实写入方（worker 每 30s 写 `settings('worker_heartbeat')`）。
本轮还没有 worker，所以它就该是 `false`——**不许为了变绿而写死 true**，
否则这个字段永远通过，等于没有。

## E-23 只加两个输出键，不改任何既有键的语义

`ok` 的定义**不变**，仍是 `dbOk and meiliOk`。告警摘要走 `alertsOpen` /
`alertsWorst` 两个新字段——`pages.home_page` 与既有用例都依赖 `ok` 的现状，
把「有未恢复告警」塞进 `ok` 会让「网页能打开但有一条 meili 警告」变成
整体红，那是把「可用性」与「有告警」两件事混成一件。

## `workerOk`（90 秒）与 `alerts.WORKER_STALE_MINUTES`（15 分钟）必须不同

前者回答「现在打开网页，worker 是不是**正活着**」——只影响一个显示，
误报无代价，所以 90 秒（= 3 个心跳周期）合适。
后者回答「要不要**发一封邮件打扰用户**」——不可撤销的动作，
一次 2 分钟的 GC 停顿就会发一封假邮件，三次之内用户就不再看了。
合并成一个常量会同时牺牲两边（设计 §4.4）。
"""

from __future__ import annotations

import json
import shutil
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kb.store import alerts as alerts_store
from kb.store import settings
from kb.store.db import Pool
from kb.store.settings import WORKER_HEARTBEAT_KEY

WORKER_STALE_AFTER = timedelta(seconds=90)
GB = 1024**3


def db_ok(pool: Pool) -> bool:
    try:
        with pool.connection() as conn:
            return int(conn.run("select 1")[0][0]) == 1
    except Exception:  # noqa: BLE001 健康探针不许抛，库挂=不可用
        return False


def meili_ok(base_url: str, timeout: float = 1.5) -> bool:
    """只认 `{"status":"available"}`。连不上、超时、字段变了都算不可用。"""
    url = base_url.rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False
    # 先确认是对象再取字段：返回数组或裸字符串时 .get 会抛 AttributeError，
    # 而上面那几个 except 抓不到它，健康检查会变成 500。
    if not isinstance(payload, dict):
        return False
    return str(payload.get("status")) == "available"


def worker_heartbeat_at(pool: Pool) -> datetime | None:
    try:
        with pool.connection() as conn:
            raw = settings.get_value(conn, WORKER_HEARTBEAT_KEY)
    except Exception:  # noqa: BLE001 健康探针不许抛，库挂=不可用
        return None
    return parse_heartbeat(raw)


def parse_heartbeat(raw: object) -> datetime | None:
    """心跳可能是纯 ISO 字符串，也可能是 {"at": "..."}，两种都认。"""
    if isinstance(raw, dict):
        raw = raw.get("at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:  # 不带时区的当成本地时间是错的，一律按 UTC
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def disk_free_gb(path: Path) -> float:
    """取 path 所在分区的剩余空间；path 不存在就往上找第一个存在的祖先。"""
    target = path
    while not target.exists() and target != target.parent:
        target = target.parent
    return round(shutil.disk_usage(target).free / GB, 1)


def alerts_summary(pool: Pool) -> tuple[int, str | None]:
    """未恢复告警的 `(条数, 最严重级别)`。

    **库不可达时返回 `(0, None)` 而不是抛**：`/api/health` 是
    `PUBLIC_PATHS` 里唯一的 API（无需登录），它挂了会让本项目的「网页能打开
    但里面全是 500」变成新的故障模式。库挂这件事本身已经由 `dbOk: false`
    如实反映了，这里只需要不添乱。

    返回 `(0, None)` 的语义是「查不到」而不是「没有告警」——两者在 JSON 里
    的形状相同，但读的人会先看到 `dbOk: false`，那个字段才是权威。
    """
    try:
        with pool.connection() as conn:
            return alerts_store.count_open(conn)
    except Exception:  # noqa: BLE001 健康探针不许抛，库挂=不可用
        return 0, None


def check(pool: Pool, meili_url: str, media_root: Path) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    heartbeat = worker_heartbeat_at(pool)
    worker_alive = heartbeat is not None and now - heartbeat < WORKER_STALE_AFTER
    database = db_ok(pool)
    search = meili_ok(meili_url)
    alerts_open, alerts_worst = alerts_summary(pool)
    return {
        "ok": database and search,
        "dbOk": database,
        "meiliOk": search,
        "workerOk": worker_alive,
        "diskFreeGb": disk_free_gb(media_root),
        "workerHeartbeatAt": heartbeat.isoformat() if heartbeat else None,
        # E-23 新增。**不影响 `ok`**，见模块 docstring。
        "alertsOpen": alerts_open,
        "alertsWorst": alerts_worst,
    }
