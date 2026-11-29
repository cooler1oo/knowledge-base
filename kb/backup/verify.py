"""恢复演练：证明「备份真能救命」（E-25）。

## 为什么这件事比 E-24 更重要

E-24 的判据是「dump 能生成、快照能写入、`pg_restore --list` 能读出条目」。
这三条都**不证明数据能回到一个可用的库里**：

- `restic snapshots` 说「有 2 个快照」，可快照里可能只有一个 0 字节的 dump；
- `pg_restore --list` 说「93 个对象」，可那是目录，不是数据；
- 最关键的一条——**导入之后的表与生产库是不是同一份数据**，没人验过。

一个永远报「通过」的验证脚本等于没有验证。所以本模块的判据是**双向的**：

1. 正常情况必须 exit 0 且 8 张表逐格「一致」；
2. 往生产库插一行之后必须 exit 非 0，并指出**是哪张表、差多少**。

第 2 条是这套脚本存在的全部意义，也是 `tests/test_verify_backup.py` 与
真机判据里都要单独跑一遍的那条。

## 七步，每步失败都指得出是哪一步

| 步 | 做什么 | 失败意味着 |
|---|---|---|
| 1. 选快照 | 列快照、按 `latest` 或 id 选一个；顺带确认 restic/PG/`pg_restore` 都在 | 环境问题，**没动任何数据** |
| 2. 恢复到临时目录 | `restic restore <id> --target /tmp/verify-<时间戳>` | 仓库或快照问题，**生产库无关** |
| 3. 校验 dump 完整性 | `pg_restore --list <dump>` 的 TOC 条目数 > 0 | dump 是空壳或被截断 |
| 4. 建临时库并导入 | `create database kb_verify_<时间戳>` → `pg_restore -d <临时库> --no-owner` | dump 内容与当前服务端不兼容 |
| 5. 数据一致性比对 | 逐表比行数；`item_kinds` 逐行比内容 | **备份与生产库不是同一份数据** |
| 6. 清理 | `drop database` 临时库、删临时目录（`--keep` 保留） | 只影响磁盘与库列表 |
| 7. 结论 | 全部一致 → 0；任一不一致 → 非 0 并指出表和差值 | — |

## 绝不允许碰生产库：三道防呆

1. **所有写操作的库名都要过 `assert_verify_db_name()`**：必须以 `kb_verify_`
   开头，且不得等于生产库名。建库、导库、删库三处各调一次，不靠调用者自觉。
2. **临时库名带时间戳 + 撞名重试**：`kb_verify_20261129_035140`。并发跑两次
   不会互相删库（第二次自动退到 `..._2`）。
3. **演练前后各读一次生产库的行数**，把两个数字都打印出来。这不是「检测」，
   是**证据**：脚本自己说「我只读了你，没写你」，并且能被第三方复核。

读生产库只有两种语句：`select count(*)` 与 `select ...`（逐行内容）。写语句
一条都没有——这是 `layer_rules.toml` 里「只有 store 能写库」那条规则在本层的
延伸：备份层不认识表结构，也不该改数据。

## 为什么必须真机做

`pg_restore` 与服务端版本必须匹配（E-24 踩过 `pg_dump` 的同一个坑：容器里
client 17.12 拒绝连服务端 18.7）。这个约束只在真机上存在——开发机上的
Mock 永远同版本，永远通过。同理「临时库建在哪个 PG 实例上」「`createdb`
连的是 socket 还是 TCP」「媒体目录在不在」都只有真机才有答案。

**结论：本模块的纯函数可以单测，`run_verify()` 只能在平板上跑。**
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from unicodedata import east_asian_width
from zoneinfo import ZoneInfo

from . import config
from .proc import CommandTimeout, run_command, select_client
from .runner import (
    BackupError,
    BackupOptions,
    _count_toc_entries,
    _pg_server_major,
    _restic_env,
    _run_step,
    require_restic_and_password,
)

log = logging.getLogger(__name__)

# ── 常量 ──────────────────────────────────────────────────────

#: 临时库名前缀。**判据的一部分**：`assert_verify_db_name()` 只认这个前缀，
#: 于是「手滑把生产的 kb 传给 pg_restore -d」会在执行前被拦下，而不是事后
#: 从一张被覆盖的表里发现。
VERIFY_DB_PREFIX = "kb_verify_"

#: 临时库名里的时间戳格式。带日期分隔符而不是纯数字：`kb_verify_20261129_035140`
#: 肉眼能读出是哪天几点跑的，排查「这个残库是哪次演练留下的」时不用去算。
VERIFY_DB_STAMP_FORMAT = "%Y%m%d_%H%M%S"

#: 撞名时的最大重试次数。并发跑到第 10 个的概率已经是零；设上限只是为了
#: 让「一直撞名」变成一个明确的报错，而不是死循环。
MAX_DB_NAME_ATTEMPTS = 10

#: 建库/删库时连的维护库。**不能用生产库 `kb` 当连接目标**：`create database`
#: 不能在自己的事务里跑，而 psql 连到 `kb` 之后那条语句就在 `kb` 的会话里。
MAINTENANCE_DB = "postgres"

#: 要逐表比对行数的 8 张表。顺序固定：报告表格按这个顺序排，读起来与
#: 「items → attachments → tags → item_kinds → settings → jobs → 规则 → 查询」
#: 的业务顺序一致。
COMPARED_TABLES: tuple[str, ...] = (
    "items",
    "attachments",
    "tags",
    "item_kinds",
    "settings",
    "jobs",
    "domain_type_rules",
    "queries",
)

#: 需要**逐行比对内容**的表 → 列清单。
#:
#: 为什么 `item_kinds` 不能只比行数：它是种子数据，8 行几乎不会变。行数比对
#: 对它的保护等于零——「`video` 的 `sort_order` 被改成 1」这种错误，行数一模一样，
#: 而它会静默改变整个 UI 的排序。内容比对才能抓到。
#:
#: 放在这个字典里而不是把 SQL 写死：将来给别的种子表（比如 `settings`）加检查，
#: 只改这一处。
CONTENT_TABLES: dict[str, tuple[str, ...]] = {
    "item_kinds": ("kind", "display_name", "is_preset", "sort_order", "created_at"),
}

#: 需要按 UTC 固定格式取文本的列。
#:
#: **不能直接 `row_to_json`**：`timestamptz` 的文本表现随会话 `TimeZone` 变，
#: 同一个时刻在一个会话里是 `2026-11-26 21:56:47.42235+08`、在另一个里是
#: `...13:56:47.42235+00`。生产库与临时库若会话时区不同（比如有人改过
#: `ALTER DATABASE ... SET timezone`），内容比对会天天报不一致，而数据其实
#: 完全正确——这种假警报比不检查更糟，因为它会训练人忽略红色。
_TIME_COLUMNS = frozenset({"created_at"})

#: 时间戳格式化模板。`US` 是微秒（PG 的 timestamptz 精度就是微秒）。
_UTC_ISO_TEMPLATE = 'YYYY-MM-DD"T"HH24:MI:SS.US'

#: 合法的表名/列名。只用于拼 SQL 标识符，防止将来有人把外部输入传进
#: `CONTENT_TABLES` 一类的地方。
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

#: 合法的临时库名（`assert_verify_db_name` 的格式校验）。
_VERIFY_DB_RE = re.compile(rf"^{VERIFY_DB_PREFIX}\d{{8}}_\d{{6}}(_\d+)?$")


# ── 纯逻辑：库名与防呆 ───────────────────────────────────────


def make_verify_db_name(now: datetime, *, attempt: int = 0) -> str:
    """按 `now` 的**本地时间**（`DISPLAY_TZ`）生成临时库名。

    容器内系统时区是 UTC，而人是按北京时间读日志的（`config.DISPLAY_TZ`
    存在的理由与此相同）。用 UTC 命名会让「凌晨 3 点跑的那次」在名字里写成
    前一天的 19 点。

    `attempt` 是撞名重试序号：0 → `kb_verify_20261129_035140`，
    1 → `..._2`。**从 2 开始编号**而不是从 1：第 1 次成功的那次没有后缀，
    若重试也用 `_1`，看日志的人会以为「`_1` 是第一次」。编号与「第几次尝试」
    差一的错觉，比多一个字符更贵。
    """
    local = now.astimezone(ZoneInfo(config.DISPLAY_TZ))
    base = f"{VERIFY_DB_PREFIX}{local.strftime(VERIFY_DB_STAMP_FORMAT)}"
    if attempt <= 0:
        return base
    return f"{base}_{attempt + 1}"


def assert_verify_db_name(name: str, *, production: str = config.DATABASE) -> None:
    """断言 `name` 是一个可以写数据的临时库名。**每一处写操作前都必须调它。**

    三道检查，对应三种真实的搞错方式：

    1. **等于生产库名** → 直接拒绝。这是最坏的一种：`pg_restore -d kb` 会往
       生产库里灌数据，撞主键报一半、改掉一半，而 dump 是昨天的——库就退回到
       昨天了，且没有备份能覆盖这个新状态。
    2. **不以 `kb_verify_` 开头** → 拒绝。防的是「随手一个 `kb`」「`postgres`」
       「`template1`」。
    3. **格式不对** → 拒绝。`kb_verify_x` 这种没有时间戳的名字会在下一次演练时
       被复用，于是「上一次残留的库」被当成「这一次新建的库」，比对结果是上一次
       的数据——一个看起来通过、实际什么都没验的演练。

    错误信息里**带上正确的名字长什么样**：看到报错的人下一步就是改参数。
    """
    cleaned = name.strip()
    if cleaned.lower() == production.strip().lower():
        raise BackupError(
            "guard",
            f"拒绝操作生产库「{production}」。恢复演练的所有写操作只能指向 "
            f"{VERIFY_DB_PREFIX}* 临时库。这条检查存在的理由：`pg_restore -d {production}` "
            "会用昨天的数据覆盖今天，而覆盖之后没有任何备份能救回来。",
        )
    if not cleaned.startswith(VERIFY_DB_PREFIX):
        raise BackupError(
            "guard",
            f"临时库名「{cleaned}」必须以 {VERIFY_DB_PREFIX} 开头。"
            f"正确形式：{make_verify_db_name(datetime.now(timezone.utc))}",
        )
    if not _VERIFY_DB_RE.match(cleaned):
        raise BackupError(
            "guard",
            f"临时库名「{cleaned}」格式不对（缺时间戳）。"
            f"正确形式：{make_verify_db_name(datetime.now(timezone.utc))}。"
            "没有时间戳的名字会被下一次演练复用，于是比对到的是上一次残留的库。",
        )


def quote_ident(name: str) -> str:
    """把表名/列名加双引号。名字来自本模块的常量，仍然校验一次。

    校验而不是信任：`CONTENT_TABLES` 是可编辑的字典，将来有人从配置文件里
    读列名，那就是外部输入了。拼 SQL 的地方只认 `[a-z_][a-z0-9_]*`。
    """
    if not _IDENT_RE.match(name):
        raise BackupError("guard", f"标识符「{name}」不合法，拒绝拼进 SQL")
    return f'"{name}"'


def count_query(table: str) -> str:
    """逐表行数的 SQL。只有 `count(*)`，不读任何列。"""
    return f"select count(*) from {quote_ident(table)}"


def content_query(table: str) -> str:
    """逐行内容的 SQL：每行一个 JSON 数组文本，便于精确比对与打印差异。

    用 `json_build_array` 而不是拼接字符串：`display_name` 里出现制表符或
    换行时，拼接会把它拆成两行，比对结果就变成「行数不同」——一个错得离谱
    但看起来很像真的结论。JSON 会转义，一行永远是一行。
    """
    columns = CONTENT_TABLES[table]
    exprs: list[str] = []
    for column in columns:
        ident = quote_ident(column)
        if column in _TIME_COLUMNS:
            exprs.append(f"to_char({ident} at time zone 'UTC', '{_UTC_ISO_TEMPLATE}')")
        else:
            exprs.append(f"{ident}::text")
    order = ", ".join(quote_ident(c) for c in columns)
    return (
        f"select json_build_array({', '.join(exprs)})::text "
        f"from {quote_ident(table)} order by {order}"
    )


# ── 纯逻辑：快照选择 ─────────────────────────────────────────


@dataclass(frozen=True)
class SnapshotInfo:
    """仓库里的一条快照。只保留判断所需的字段。"""

    id: str
    short_id: str
    time: datetime | None
    paths: tuple[str, ...] = ()

    def label(self) -> str:
        """人话一行：`ff4eb717  2026-11-29 11:12  /backups/dump`。"""
        when = (
            self.time.astimezone(ZoneInfo(config.DISPLAY_TZ)).strftime("%Y-%m-%d %H:%M")
            if self.time
            else "时间读不到"
        )
        where = ", ".join(self.paths) if self.paths else "路径读不到"
        return f"{self.short_id}  {when}  {where}"


def _parse_restic_time(text: str) -> datetime | None:
    """解析 restic 的 RFC3339 时间，失败返回 `None`。

    **必须自己截断小数位**：restic 输出 `2026-11-29T02:48:34.889278679Z`
    是 9 位纳秒，而 `datetime.fromisoformat` 只认 6 位（微秒），多出来的
    3 位会抛 `ValueError`。项目 `pyproject.toml` 的 mypy 目标是 3.10，
    那里连结尾的 `Z` 都不认，所以 `Z` 也要手动换成 `+00:00`。

    解析不出来不算错——排序时用 ISO 字符串兜底即可（同格式的 ISO 串
    字典序就是时间序）。
    """
    raw = text.strip()
    if not raw:
        return None
    match = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", raw)
    if match:
        head, frac, tail = match.group(1), match.group(2) or "", match.group(3)
        if frac:
            frac = "." + frac[1:7].ljust(6, "0")
        raw = f"{head}{frac}{tail}"
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def parse_snapshots(json_text: str) -> tuple[SnapshotInfo, ...]:
    """解析 `restic snapshots --json` 的输出。

    跳过没有 `id` 的条目而不是抛异常：restic 的 JSON 结构随版本变过
    （0.16 起加了 `summary`），将来多一个「不是快照」的对象时，
    「整段解析失败」会让演练完全跑不起来，而「跳过那一项」毫无损失。
    """
    try:
        payload = json.loads(json_text.strip() or "[]")
    except ValueError:
        return ()
    if not isinstance(payload, list):
        return ()
    out: list[SnapshotInfo] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            continue
        raw_short = item.get("short_id")
        short_id = raw_short if isinstance(raw_short, str) and raw_short else raw_id[:8]
        raw_time = item.get("time")
        when = _parse_restic_time(raw_time) if isinstance(raw_time, str) else None
        raw_paths = item.get("paths")
        paths = (
            tuple(p for p in raw_paths if isinstance(p, str))
            if isinstance(raw_paths, list)
            else ()
        )
        out.append(SnapshotInfo(id=raw_id, short_id=short_id, time=when, paths=paths))
    return tuple(out)


def _snapshot_sort_key(snapshot: SnapshotInfo) -> tuple[int, float, str]:
    """排序键：先按「解析出的时间」，再按 ISO 字符串兜底。

    两个分量而不是一个：时间解析失败时用 `datetime.min` 会把那一条排到最前，
    而「latest」应当选**最新**的——所以第二分量必须是原始字符串（同格式的
    ISO 串字典序=时间序）。返回 `float` 时间戳是为了让元组可比较。
    """
    if snapshot.time is None:
        return (0, 0.0, snapshot.id)
    return (1, snapshot.time.timestamp(), snapshot.id)


def latest_snapshot(snapshots: Sequence[SnapshotInfo]) -> SnapshotInfo:
    """最新的一条。空列表抛 `BackupError`。"""
    if not snapshots:
        raise BackupError(
            "snapshot",
            f"仓库里没有标签为 {config.SNAPSHOT_TAG} 的快照，没有可演练的对象。"
            "先确认备份跑过：`python scripts/backup_kb.py --status`。",
        )
    return max(snapshots, key=_snapshot_sort_key)


def pick_snapshot(snapshots: Sequence[SnapshotInfo], selector: str) -> SnapshotInfo:
    """按 `latest` / 完整 id / id 前缀选一条快照。

    **前缀歧义必须报错而不是随便选一条**：`ff` 同时匹配两条快照时，选哪一条
    都可能是用户没想选的那条，而演练结果（通过/不通过）会因此不同。让人补几位
    字符的成本，远低于「演练通过了但验的是别的快照」。
    """
    if not snapshots:
        raise BackupError(
            "snapshot",
            f"仓库里没有标签为 {config.SNAPSHOT_TAG} 的快照，没有可演练的对象。"
            "先确认备份跑过：`python scripts/backup_kb.py --status`。",
        )
    choice = selector.strip()
    if not choice or choice == "latest":
        return latest_snapshot(snapshots)

    exact = [s for s in snapshots if s.id == choice or s.short_id == choice]
    if len(exact) == 1:
        return exact[0]
    prefix = [s for s in snapshots if s.id.startswith(choice)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        listed = "\n".join("    " + s.label() for s in prefix)
        raise BackupError(
            "snapshot",
            f"快照 id 前缀「{choice}」匹配到 {len(prefix)} 条，请多写几位：\n{listed}",
        )
    listed = "\n".join("    " + s.label() for s in snapshots)
    raise BackupError(
        "snapshot",
        f"找不到快照「{choice}」。仓库里现有 {len(snapshots)} 条：\n{listed}",
    )


# ── 纯逻辑：一致性比对 ───────────────────────────────────────


@dataclass(frozen=True)
class TableVerdict:
    """一张表的比对结论。

    `production` / `restored` 是行数（`None` 表示读不到，通常是这张表不存在）。
    `ok` 是**唯一**的通过判据；`detail` 只在 `ok=False` 时非空，写的是人话。
    """

    table: str
    production: int | None
    restored: int | None
    ok: bool
    detail: str = ""
    #: `行数` 或 `逐行内容`。表格最后多一列会让报告变宽，所以放在 detail 里
    #: 一起体现——但保留字段本身，测试与将来的 JSON 输出都要用它。
    mode: str = "行数"

    def production_cell(self) -> str:
        return "读不到" if self.production is None else str(self.production)

    def restored_cell(self) -> str:
        return "读不到" if self.restored is None else str(self.restored)

    def verdict_cell(self) -> str:
        return "一致" if self.ok else "不一致"


def compare_table(
    table: str,
    *,
    production_count: int | None,
    restored_count: int | None,
    production_rows: Sequence[str] | None = None,
    restored_rows: Sequence[str] | None = None,
) -> TableVerdict:
    """比对一张表。给了 `*_rows` 就逐行比内容，否则只比行数。

    四种「不一致」，各自的 `detail` 不同——因为处置方式完全不同：

    | 情形 | detail 说的是 | 该做什么 |
    |---|---|---|
    | 恢复库读不到 | 恢复库里缺这张表 | 备份太旧（缺迁移）或 dump 不完整 |
    | 生产库读不到 | 生产库读不到 | 环境问题，与备份无关 |
    | 行数不同 | 差多少行 | 备份时间点与现在不同 → **正常**，说明有人写入过 |
    | 行数相同但内容不同 | 第一处不同在哪 | **最危险**：数据被改过而不是被增删 |

    最后一种是最值得怕的：行数一模一样，只有内容变了。种子数据被改、迁移写错
    一个字、`upsert` 覆盖了错误的值——这些都不会改变行数。
    """
    if production_rows is not None and restored_rows is not None:
        return _compare_rows(
            table,
            production_count=production_count,
            restored_count=restored_count,
            production_rows=production_rows,
            restored_rows=restored_rows,
        )
    return _compare_counts(table, production=production_count, restored=restored_count)


def _compare_counts(
    table: str, *, production: int | None, restored: int | None
) -> TableVerdict:
    if production is None and restored is None:
        return TableVerdict(
            table,
            production,
            restored,
            False,
            "两边都读不到这张表。生产库与恢复库都缺它，说明这个库根本不是本项目的库。",
        )
    if production is None:
        return TableVerdict(
            table,
            production,
            restored,
            False,
            "生产库读不到这张表——这是环境问题，不是备份问题。",
        )
    if restored is None:
        return TableVerdict(
            table,
            production,
            restored,
            False,
            "恢复库里没有这张表。dump 很可能早于建这张表的迁移，"
            "或 dump 不完整——这份备份恢复不出完整的库。",
        )
    if production == restored:
        return TableVerdict(table, production, restored, True)
    diff = restored - production
    direction = "少" if diff < 0 else "多"
    return TableVerdict(
        table,
        production,
        restored,
        False,
        f"生产库 {production} 行，恢复库 {restored} 行，恢复库{direction} {abs(diff)} 行。"
        "若两次备份之间有人写入过，这是正常的；否则备份与生产库不是同一份数据。",
    )


def _compare_rows(
    table: str,
    *,
    production_count: int | None,
    restored_count: int | None,
    production_rows: Sequence[str],
    restored_rows: Sequence[str],
) -> TableVerdict:
    """逐行比内容。行数相同但内容不同 → 不一致，并指出第一处差异。

    排序后再比：SQL 的 `order by` 只保证「这次」的顺序，而比对的是
    「两次查询的结果集合」。集合语义必须显式 `sorted()`，否则生产库与恢复库
    的物理顺序不同（VACUUM 之后就会有差别）会变成假警报。
    """
    prod = sorted(production_rows)
    back = sorted(restored_rows)
    prod_n = production_count if production_count is not None else len(prod)
    back_n = restored_count if restored_count is not None else len(back)

    if prod_n != back_n or len(prod) != len(back):
        base = _compare_counts(table, production=prod_n, restored=back_n)
        return TableVerdict(table, prod_n, back_n, False, base.detail, mode="逐行内容")

    if prod == back:
        return TableVerdict(table, prod_n, back_n, True, mode="逐行内容")

    prod_set, back_set = set(prod), set(back)
    only_prod = [row for row in prod if row not in back_set]
    only_back = [row for row in back if row not in prod_set]
    parts: list[str] = [
        f"行数相同（都是 {prod_n} 行）但内容不同——这一类比行数不同更危险，"
        "因为它不会出现在任何「行数」指标里。"
    ]
    # 措辞是「只在某一边出现」而不是「恢复库缺少」：脚本无法知道哪一边才是对的。
    # 实测造过这种不一致（把生产库 `video` 的 sort_order 改成 99），那时「错的」
    # 是生产库而不是备份。写成「恢复库缺少」会把人引向错误的方向。
    if only_prod:
        parts.append(f"只在生产库出现的行：{only_prod[0]}")
    if only_back:
        parts.append(f"只在恢复库出现的行：{only_back[0]}")
    return TableVerdict(table, prod_n, back_n, False, " ".join(parts), mode="逐行内容")


# ── 纯逻辑：报告渲染 ─────────────────────────────────────────


def display_width(text: str) -> int:
    """终端显示宽度。中文/全角算 2 列。

    不这么做表格就是歪的：`items` 是 5 列宽，`item_kinds` 是 10 列宽，但
    「生产库」是 6 列宽而「表名」只有 4 列——按 `len()` 补空格，中日韩字符
    那一列永远对不齐。用户非技术背景，一张东倒西歪的表会让人怀疑数据本身。
    """
    width = 0
    for char in text:
        width += 2 if east_asian_width(char) in ("W", "F") else 1
    return width


def _pad(text: str, width: int, *, align: str = "left") -> str:
    filler = " " * max(0, width - display_width(text))
    return filler + text if align == "right" else text + filler


def render_verdicts(verdicts: Sequence[TableVerdict]) -> str:
    """把比对结果渲染成一张对比表（表名 | 生产库 | 恢复库 | 一致?）。"""
    headers = ("表名", "生产库", "恢复库", "一致?")
    rows: list[tuple[str, str, str, str]] = [
        (v.table, v.production_cell(), v.restored_cell(), v.verdict_cell())
        for v in verdicts
    ]
    widths = [
        max([display_width(headers[i])] + [display_width(r[i]) for r in rows])
        for i in range(len(headers))
    ]
    aligns = ("left", "right", "right", "left")

    def line(cells: Sequence[str]) -> str:
        return "  ".join(
            _pad(cell, widths[i], align=aligns[i]) for i, cell in enumerate(cells)
        ).rstrip()

    out = [line(headers), "  ".join("-" * w for w in widths)]
    out.extend(line(row) for row in rows)
    return "\n".join(out)


# ── 纯逻辑：清理计划 ─────────────────────────────────────────


@dataclass(frozen=True)
class CleanupPlan:
    """清理动作。**单独成对象是为了让「保留/不保留」这个分支能被单测**。

    `--keep` 的真实用途是「失败了想进去看看」：那时临时目录里躺着 dump，
    临时库里有导入到一半的数据，删掉就什么都没了。
    """

    drop_database: bool
    remove_directory: bool


def cleanup_plan(*, keep: bool) -> CleanupPlan:
    """默认全清；`--keep` 时全留。

    失败时**也**清（除非 `--keep`）：一次失败会把残库留在 `psql -l` 里，
    而下次演练的撞名重试会绕开它——残库于是永远留在那里，占着 8+ MB 且
    没人知道它是什么。要排查就显式 `--keep`，这是有意的摩擦。
    """
    return CleanupPlan(drop_database=not keep, remove_directory=not keep)


def cleanup_hint(db: str | None, temp_dir: Path) -> str:
    """`--keep` 时打印的「看完怎么清」提示。**必须给命令**，不能只说「记得清理」。"""
    lines = ["保留的内容（排查完请手工清掉）："]
    if db:
        lines.append(
            f"    临时库：psql -h 127.0.0.1 -U u0_a201 -d postgres "
            f"-c 'drop database if exists \"{db}\" with (force)'"
        )
    lines.append(f"    临时目录：rm -rf {temp_dir}")
    return "\n".join(lines)


# ── 结果对象 ─────────────────────────────────────────────────


@dataclass(frozen=True)
class VerifyReport:
    """一次演练的完整结果。`ok` 是唯一的通过判据。"""

    snapshot: SnapshotInfo
    dump_path: Path
    toc_entries: int
    temp_dir: Path
    verdicts: tuple[TableVerdict, ...]
    #: 本次建的临时库名（`--keep` 时仍然存在）
    verify_db: str | None = None
    #: 是否保留了临时资源
    kept: bool = False
    #: 清理阶段的问题。**不影响 `ok`**：数据一致性已经验完了，
    #: 残留的临时库是另一件事，但它必须在报告里显式出现。
    cleanup_errors: tuple[str, ...] = ()
    #: 演练开始前/后各读一次的生产库行数（`items`）。证据，不是判据。
    production_guard: tuple[int | None, int | None] | None = None
    #: 演练耗时（秒）
    elapsed_seconds: float = 0.0

    @property
    def failed_tables(self) -> tuple[str, ...]:
        return tuple(v.table for v in self.verdicts if not v.ok)

    @property
    def ok(self) -> bool:
        """全部表一致即为通过。清理问题单独在 `cleanup_errors` 里报。"""
        return bool(self.verdicts) and not self.failed_tables

    def table_text(self) -> str:
        return render_verdicts(self.verdicts)

    def mismatch_lines(self) -> list[str]:
        """逐条说明为什么不一致。只列不一致的表，通过的表不占篇幅。"""
        return [f"{v.table}：{v.detail}" for v in self.verdicts if not v.ok]

    def guard_line(self) -> str | None:
        """生产库自检那一行。`None` 表示没量到（早期失败）。"""
        if self.production_guard is None:
            return None
        before, after = self.production_guard
        if before is None or after is None:
            return f"生产库自检：items 行数读不到（演练前 {before}，演练后 {after}）"
        if before == after:
            return (
                f"生产库自检：items 演练前 {before} 行 → 演练后 {after} 行（未被改动）"
            )
        return (
            f"生产库自检：items 演练前 {before} 行 → 演练后 {after} 行（变了）。"
            "本脚本只对 kb_verify_* 执行写操作，这期间若有 worker 在处理条目，"
            "行数变化是正常的——它不代表演练动了生产库。"
        )

    def summary_line(self) -> str:
        """最后那一行。**格式固定**：`✅ 恢复演练通过：8 张表全部一致，快照 ff4eb717`。

        固定格式是为了能被 `grep` / 肉眼一眼看出结论。结论行里带快照短 id：
        「哪一天的备份被验过」是这条记录最有价值的部分，下次出事要恢复时，
        第一个问题就是「验过的那份还在不在」。
        """
        short = self.snapshot.short_id
        total = len(self.verdicts)
        if self.ok:
            line = f"✅ 恢复演练通过：{total} 张表全部一致，快照 {short}"
            if self.cleanup_errors:
                line += "（但临时资源没清干净，见上）"
            return line
        failed = self.failed_tables
        names = "、".join(failed[:5]) + ("…" if len(failed) > 5 else "")
        return f"❌ 恢复演练失败：{len(failed)}/{total} 张表不一致（{names}），快照 {short}"


# ── 步骤 1：列出快照 ─────────────────────────────────────────


def list_snapshots(
    restic: str, options: BackupOptions, env: dict[str, str]
) -> tuple[SnapshotInfo, ...]:
    """列仓库里带本标签的快照。空仓库返回空元组，不是错误。"""
    done = _run_step(
        [
            restic,
            "-r",
            str(config.expand_repo(options.repo)),
            "snapshots",
            "--tag",
            config.SNAPSHOT_TAG,
            "--json",
        ],
        step="snapshot",
        env=env,
    )
    if done.returncode != 0:
        raise BackupError(
            "snapshot",
            f"读不出快照列表（restic exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:400]}",
        )
    return parse_snapshots(done.stdout or "")


# ── 步骤 2：restic restore ───────────────────────────────────


def restore_to_temp(
    restic: str,
    options: BackupOptions,
    env: dict[str, str],
    snapshot: SnapshotInfo,
    target: Path,
) -> Path:
    """把快照恢复到 `target`，返回恢复出的第一个 `*.dump` 路径。

    **`--target` 必须是全新目录**：`restic restore` 会以「合并」语义写进已存在
    的目录，不会清空它。若复用上次演练的目录，里面可能留着上一次的 dump，
    而 `find *.dump` 找到的就是它——演练变成「验上次的备份」，通过与否都与
    这次选中的快照无关。所以时间戳目录名 + 存在即报错。

    **不能只恢复某个文件路径**：`restic restore <id>:/path/to/file` 也行，但那
    要求先知道快照里的目录结构。整个恢复再找，多花的只是一次 31 KiB 的拷贝。
    """
    log.info("[2/7] 把快照恢复到临时目录")
    if target.exists() and any(target.iterdir()):
        raise BackupError(
            "restore",
            f"临时目录已存在且非空：{target}。"
            "restic restore 是「合并」语义，不会清空目录；"
            "复用目录会让本次演练验到上一次的 dump。请先删掉它再跑。",
        )
    target.mkdir(parents=True, exist_ok=True)

    done = _run_step(
        [
            restic,
            "-r",
            str(config.expand_repo(options.repo)),
            "restore",
            snapshot.id,
            "--target",
            str(target),
        ],
        step="restore",
        env=env,
    )
    if done.returncode != 0:
        raise BackupError(
            "restore",
            f"restic restore 失败（exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:500]}",
        )
    log.info("      已恢复快照 %s 到 %s", snapshot.short_id, target)
    return find_dump_file(target)


def find_dump_file(root: Path, *, prefix: str = config.DUMP_PREFIX) -> Path:
    """在恢复出的目录树里找 dump 文件。

    只认 `kb-*.dump`（`config.DUMP_PREFIX` / `config.DUMP_SUFFIX` 同一口径），
    并**排除 `.dump.tmp`**：那是 pg_dump 写到一半的中间态。备份流程不会把
    `.tmp` 留在 dump 目录里（校验通过才改名），但万一有，拿它去比对会得到
    「读不出 TOC」的结论，而真正的问题是「找错了文件」。

    多条候选时按文件名倒序取第一条（文件名里带日期，倒序=最新），并把总数
    打进日志：出现多条说明 dump 目录没按 7 天清理，那件事本身值得知道。
    """
    if not root.is_dir():
        raise BackupError("restore", f"恢复目录不存在：{root}")

    candidates = [
        path
        for path in root.rglob(f"{prefix}*{config.DUMP_SUFFIX}")
        if path.is_file() and not path.name.endswith(config.DUMP_TMP_SUFFIX)
    ]
    if not candidates:
        raise BackupError(
            "restore",
            f"快照里没有 {prefix}*{config.DUMP_SUFFIX} 文件（{root} 下）。"
            "这个快照备份的可能是媒体目录而不是 dump 目录，"
            "或备份时 dump 步骤没有产出任何文件。",
        )
    candidates.sort(key=lambda p: p.name, reverse=True)
    if len(candidates) > 1:
        log.warning(
            "      快照里有 %d 个 dump 文件，取最新的 %s（说明本地清理没生效？）",
            len(candidates),
            candidates[0].name,
        )
    return candidates[0]


# ── 步骤 3：校验 dump ────────────────────────────────────────


def verify_dump_toc(dump: Path, server_major: int) -> int:
    """用 `pg_restore --list` 验 dump 能读，返回 TOC 条目数（要求 > 0）。

    **`pg_restore` 必须不旧于服务端**（E-24 的 `pg_dump` 同一个坑，实测容器里
    只有 client 17.12 而服务端是 18.7）。所以版本选择复用
    `proc.select_client()`，不硬编码 `/usr/bin/pg_restore`。
    """
    log.info("[3/7] 校验 dump 完整性")
    selected = select_client("pg_restore", server_major)
    if selected is None:
        fallback = shutil.which("pg_restore")
        if not fallback:
            raise BackupError(
                "toc",
                "找不到 pg_restore，无法校验 dump。只凭文件大小判断会放过"
                "「有内容但被截断」的坏备份。",
            )
        restore_path = Path(fallback)
        log.warning(
            "      没有不旧于服务端（PostgreSQL %s）的 pg_restore，"
            "退用 %s——它可能读不了这个 dump",
            server_major,
            restore_path,
        )
    else:
        restore_path, restore_major = selected
        log.info(
            "      pg_restore：%s（客户端 %s，服务端 %s）",
            restore_path,
            restore_major,
            server_major,
        )

    done = _run_step([str(restore_path), "--list", str(dump)], step="toc")
    if done.returncode != 0:
        raise BackupError(
            "toc",
            f"dump 读不出来（pg_restore --list exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:400]}。"
            "这份备份不可用。",
        )
    entries = _count_toc_entries(done.stdout or "")
    if entries <= 0:
        raise BackupError(
            "toc",
            f"dump 里没有任何数据库对象（{dump.name}，"
            f"{config.human_bytes(dump.stat().st_size)}）。这是一个空壳，"
            "备份流程本该在写仓库前就拦下它。",
        )
    log.info(
        "      %s 可读：%d 个数据库对象，%s",
        dump.name,
        entries,
        config.human_bytes(dump.stat().st_size),
    )
    return entries


# ── SQL 执行 ─────────────────────────────────────────────────


def _psql_path() -> str:
    """要用的 psql。与 E-24 同一套选择逻辑（`select_client(..., 0)`）。

    `server_major=0` 表示「任何版本都行」：`psql` 反向兼容，17 连 18 没问题
    （只有 `pg_dump`/`pg_restore` 有「不旧于服务端」的硬约束）。
    """
    selected = select_client("psql", 0)
    return str(selected[0]) if selected else "psql"


def _psql_argv(psql: str, database: str) -> list[str]:
    """拼 psql 的参数表。**`-h` 必须显式给**：PG 在 Termux 原生层，容器里
    看不到它的 unix socket，不给 `-h` 会去找 `/var/run/postgresql` 然后失败。

    `-v ON_ERROR_STOP=1` 也不能省：没有它 psql 遇到错误照样继续跑后面的语句
    并返回 0——`create database` 失败会被当成成功。
    """
    host, port, user, _db = config.pg_connection()
    return [
        psql,
        "--no-password",
        "-h",
        host,
        "-p",
        str(port),
        "-U",
        user,
        "-d",
        database,
        "-tA",
        "-v",
        "ON_ERROR_STOP=1",
    ]


def exec_sql(
    psql: str,
    database: str,
    sql: str,
    *,
    step: str,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[str]:
    """跑一段 SQL（**从 stdin 传，不走 `-c`**），返回 `CompletedProcess`。

    为什么走 stdin 而不是 `psql -c "<sql>"`：`-c` 要经过 shell 的引号层，
    而 `content_query()` 生成的 SQL 里同时有单引号、双引号、反斜杠
    （`to_char(created_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US')`）。

    实测（平板 2026-11-29）：手工在 ssh 里拼 `psql -c "select kind||\"|\"||..."`
    报 `column "|" does not exist`——一个看起来像 SQL 错误、实际是 shell 引号
    被剥掉两层的东西。走 stdin 之后这一整类问题消失，因为 SQL 里不再经过任何
    解释器。

    **调用方自己判 `returncode`**：与 `_run_step` 同一口径，本函数不抛
    「SQL 报错」，只把结果交回去——「这张表不存在」是有诊断价值的信息。
    """
    try:
        return run_command(
            _psql_argv(psql, database), timeout=timeout, input_text=sql + "\n"
        )
    except CommandTimeout as exc:
        raise BackupError(
            step,
            f"SQL 执行超时（{timeout:.0f} 秒）：{sql.splitlines()[0][:120]}。"
            "挂死比失败更需要人看一眼。",
        ) from exc
    except FileNotFoundError as exc:
        raise BackupError(step, f"找不到 psql：{psql}（{exc}）") from exc
    except OSError as exc:  # pragma: no cover - fork 失败等
        raise BackupError(step, f"执行 psql 失败：{exc}") from exc


# ── 步骤 4：建临时库并导入 ──────────────────────────────────


def create_verify_database(psql: str, now: datetime, *, production: str) -> str:
    """建临时库，返回实际用的名字（撞名会自动加后缀）。

    **用 `psql -d postgres -c "create database ..."` 而不是 `createdb`**：
    容器里的 `createdb` 可能连 unix socket 而不是 TCP（实测容器内
    `createdb -h 127.0.0.1` 才可靠），而 psql 的参数我们已经在用了，
    没必要为一条语句再引一个二进制。

    **撞名不报错而是换个名字重试**：两次演练并发时（比如人手工跑一次、
    定时任务又跑一次），后到的直接失败会让人以为是脚本坏了。重试 10 次都撞
    才报错——那时说明环境里有残库堆积，需要人看一眼。
    """
    log.info("[4/7] 建临时库并导入")
    last_error = ""
    for attempt in range(MAX_DB_NAME_ATTEMPTS):
        name = make_verify_db_name(now, attempt=attempt)
        assert_verify_db_name(name, production=production)
        result = exec_sql(
            psql, MAINTENANCE_DB, f'create database "{name}"', step="import"
        )
        if result.returncode == 0:
            log.info("      临时库：%s", name)
            return name
        combined = f"{result.stderr or ''}{result.stdout or ''}"
        if "already exists" in combined:
            log.info("      临时库 %s 已存在，换下一个名字", name)
            last_error = combined.strip()[:200]
            continue
        raise BackupError(
            "import",
            f"建临时库失败（exit {result.returncode}）：{combined.strip()[:400]}",
        )
    raise BackupError(
        "import",
        f"连续 {MAX_DB_NAME_ATTEMPTS} 次临时库名都撞上了已有库。"
        f"环境里可能堆积了演练残库，先看一眼：psql -l | grep kb_verify_\n"
        f"  最后一次错误：{last_error}",
    )


def drop_verify_database(psql: str, name: str, *, production: str) -> None:
    """删临时库。**同样要过防呆**：删错库比建错库更难挽回。

    `with (force)` 断开残留连接（PG 13+）：演练中途失败时可能还挂着
    一个 psql/gp_restore 的连接，不带 force 的 `drop database` 会报
    「being accessed by other users」然后永远删不掉。
    """
    assert_verify_db_name(name, production=production)
    result = exec_sql(
        psql,
        MAINTENANCE_DB,
        f'drop database if exists "{name}" with (force)',
        step="cleanup",
    )
    if result.returncode != 0:
        raise BackupError(
            "cleanup",
            f"删临时库 {name} 失败（exit {result.returncode}）："
            f"{(result.stderr or result.stdout).strip()[:300]}",
        )


def restore_dump_into_db(
    dump: Path, database: str, *, server_major: int, production: str
) -> None:
    """把 dump 导入临时库。

    **`--no-owner` 必须带**：dump 里的 owner 是 `u0_a201`，恢复到临时库时
    若目标实例没有这个 role，`pg_restore` 会因 `role "..." does not exist`
    大面积失败（每一张表一条 ERROR），而退出码仍然是 1——看起来像「dump 坏了」，
    实际只是 owner 对不上。

    **`--exit-on-error` 必须带**：不带时 pg_restore 会跑完剩下的对象，
    留下一半导入的库，最后的比对结论是「不一致」，而真实原因是导入期间
    就失败了。早失败早定位。
    """
    selected = select_client("pg_restore", server_major)
    if selected is None:
        fallback = shutil.which("pg_restore")
        if not fallback:
            raise BackupError("import", "找不到 pg_restore，无法导入 dump")
        restore_path = Path(fallback)
    else:
        restore_path = selected[0]

    # 防呆：写目标必须是临时库
    assert_verify_db_name(database, production=production)

    host, port, user, _prod = config.pg_connection()
    done = _run_step(
        [
            str(restore_path),
            "--no-password",
            "-h",
            host,
            "-p",
            str(port),
            "-U",
            user,
            "-d",
            database,
            "--no-owner",
            "--exit-on-error",
            str(dump),
        ],
        step="import",
        timeout=config.COMMAND_TIMEOUT_SECONDS,
    )
    if done.returncode != 0:
        raise BackupError(
            "import",
            f"导入失败（pg_restore exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:500]}",
        )
    log.info("      已导入 %s → %s", dump.name, database)


# ── 步骤 5：一致性比对 ──────────────────────────────────────


def read_row_counts(
    psql: str, database: str, tables: Iterable[str], *, step: str
) -> dict[str, int | None]:
    """逐表读行数。读不到的记 `None`（通常是这张表不存在），不中断整轮。

    不中断的理由：如果恢复库缺一张表，我们要的结果是「这张表不一致，其余
    7 张正常」——那是完整的诊断。在第一张缺表处抛异常，只会得到「演练失败」
    四个字，人还得手工去数剩下 7 张。
    """
    out: dict[str, int | None] = {}
    for table in tables:
        result = exec_sql(psql, database, count_query(table), step=step)
        if result.returncode != 0:
            log.warning(
                "      读不到 %s.%s 的行数：%s",
                database,
                table,
                (result.stderr or result.stdout).strip()[:200],
            )
            out[table] = None
            continue
        raw = (result.stdout or "").strip().splitlines()
        value = raw[0].strip() if raw else ""
        out[table] = int(value) if value.isdigit() else None
    return out


def read_row_contents(
    psql: str, database: str, table: str, *, step: str
) -> tuple[str, ...] | None:
    """读一张表的逐行内容（每行一个 JSON 数组文本）。读不到返回 `None`。"""
    result = exec_sql(psql, database, content_query(table), step=step)
    if result.returncode != 0:
        log.warning(
            "      读不到 %s.%s 的内容：%s",
            database,
            table,
            (result.stderr or result.stdout).strip()[:200],
        )
        return None
    return tuple(line for line in (result.stdout or "").splitlines() if line.strip())


def compare_all(
    psql: str, *, production: str, verify_db: str
) -> tuple[TableVerdict, ...]:
    """步骤 5：逐表比对，`item_kinds` 额外逐行比内容。

    生产库只跑 `select count(*)` 与 `select ...`（逐行内容），一条写语句都没有。
    """
    log.info("[5/7] 逐表比对生产库与恢复库")
    prod_counts = read_row_counts(psql, production, COMPARED_TABLES, step="compare")
    back_counts = read_row_counts(psql, verify_db, COMPARED_TABLES, step="compare")

    verdicts: list[TableVerdict] = []
    for table in COMPARED_TABLES:
        if table in CONTENT_TABLES:
            verdicts.append(
                _compare_content_table(
                    psql,
                    table,
                    production=production,
                    verify_db=verify_db,
                    prod_count=prod_counts.get(table),
                    back_count=back_counts.get(table),
                )
            )
            continue
        verdicts.append(
            compare_table(
                table,
                production_count=prod_counts.get(table),
                restored_count=back_counts.get(table),
            )
        )
    return tuple(verdicts)


def _compare_content_table(
    psql: str,
    table: str,
    *,
    production: str,
    verify_db: str,
    prod_count: int | None,
    back_count: int | None,
) -> TableVerdict:
    """内容比对。**在行数不一致时不做内容拉取**——行数都不一样了，结论已定，
    再拉一遍内容只是多两次查询。

    但 `prod_count is None` 或 `back_count is None` 时仍然要拉：那种情况可能
    是「count 那条语句失败而 select 成功」（极少见），拉一次能给出更准的话。
    """
    if prod_count is not None and back_count is not None and prod_count != back_count:
        return compare_table(
            table,
            production_count=prod_count,
            restored_count=back_count,
            production_rows=(),
            restored_rows=(),
        )
    prod_rows = read_row_contents(psql, production, table, step="compare")
    back_rows = read_row_contents(psql, verify_db, table, step="compare")
    if prod_rows is None or back_rows is None:
        return compare_table(
            table, production_count=prod_count, restored_count=back_count
        )
    return compare_table(
        table,
        production_count=prod_count if prod_count is not None else len(prod_rows),
        restored_count=back_count if back_count is not None else len(back_rows),
        production_rows=prod_rows,
        restored_rows=back_rows,
    )


# ── 步骤 6：清理 ─────────────────────────────────────────────


def run_cleanup(
    plan: CleanupPlan,
    *,
    db: str | None,
    temp_dir: Path,
    psql: str | None = None,
    production: str = config.DATABASE,
    drop_db: Callable[[str], None] | None = None,
) -> tuple[str, ...]:
    """按计划清理，返回问题清单（空 = 干净）。

    **不抛异常**：它跑在 `finally` 里。在 `finally` 里抛异常会吞掉原始错误
    （Python 会用新异常替换掉正在传播的那个），于是「导入失败」变成
    「删库失败」——真正的信息没了。清理失败只记下来，由报告打印。
    """
    problems: list[str] = []
    if plan.drop_database and db:
        try:
            if drop_db is not None:
                drop_db(db)
            else:
                drop_verify_database(psql or _psql_path(), db, production=production)
            log.info("      已删除临时库 %s", db)
        except BackupError as exc:
            problems.append(f"临时库 {db} 没删掉：{exc.detail.splitlines()[0]}")
    elif db:
        log.info("      按 --keep 保留临时库 %s", db)

    if plan.remove_directory:
        try:
            shutil.rmtree(temp_dir)
            log.info("      已删除临时目录 %s", temp_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            problems.append(f"临时目录 {temp_dir} 没删掉：{exc}")
    else:
        log.info("      按 --keep 保留临时目录 %s", temp_dir)
    return tuple(problems)


# ── 编排 ─────────────────────────────────────────────────────


@dataclass
class VerifyOptions:
    """一次演练的可变参数。默认值来自 config，命令行可逐项覆盖。

    继承 `BackupOptions` 而不是另起一个类：仓库路径、密码文件、库名的解析
    口径必须与备份**逐字相同**——演练验的正是备份产出的那个仓库。
    两套默认值迟早漂移成「备份写 A、演练读 B」。
    """

    repo: Path = field(default_factory=config.restic_repo_default)
    passfile: Path = field(default_factory=config.passfile_default)
    dump_dir: Path = field(default_factory=config.dump_dir_default)
    media_root: Path = field(default_factory=config.media_root)
    database: str = config.DATABASE
    #: `latest` 或快照 id / id 前缀
    snapshot: str = "latest"
    #: 保留临时资源以便排查
    keep: bool = False
    #: 临时目录的父目录
    temp_root: Path = Path("/tmp")

    def as_backup_options(self) -> BackupOptions:
        """给 `runner` 的只读函数（`require_restic_and_password`）用。

        `dry_run=True` 只是为了让这个对象在任何路径下都不会触发写操作——
        演练脚本自己不发备份，它只读仓库。
        """
        return BackupOptions(
            repo=self.repo,
            dump_dir=self.dump_dir,
            media_root=self.media_root,
            passfile=self.passfile,
            database=self.database,
            dry_run=True,
        )


def run_verify(
    options: VerifyOptions | None = None, *, now: datetime | None = None
) -> VerifyReport:
    """跑一次完整恢复演练，返回报告（不因「数据不一致」抛异常）。

    **返回值 vs 异常的分工**：
    - 步骤失败（restic 挂了、PG 连不上、dump 空壳）→ 抛 `BackupError`，
      `step` 指出卡在哪一步。这些是环境问题，没有报告可给。
    - 数据不一致 → **正常返回**，`report.ok is False`。这是演练的**结论**，
      不是故障。把结论做成异常会让「演练跑完并得出否定结论」和「演练跑崩了」
      共用同一个 catch 分支，而这两件事该有不同的输出。

    清理走 `finally`：失败时也清（除非 `--keep`），否则残库会一直躺在
    `psql -l` 里，下次演练的撞名重试绕开它，它就永远留在那了。
    """
    opts = options or VerifyOptions()
    started = now or datetime.now(timezone.utc)
    stamp = started.astimezone(ZoneInfo(config.DISPLAY_TZ)).strftime(
        VERIFY_DB_STAMP_FORMAT
    )
    temp_dir = opts.temp_root / f"verify-{stamp}"
    backup_opts = opts.as_backup_options()
    psql = _psql_path()

    log.info("[1/7] 选快照（并确认 restic / 数据库 / pg_restore 都在）")
    restic, password = require_restic_and_password(backup_opts)
    env = _restic_env(password)
    snapshots = list_snapshots(restic, backup_opts, env)
    log.info("      仓库里有 %d 条快照（标签 %s）", len(snapshots), config.SNAPSHOT_TAG)
    snapshot = pick_snapshot(snapshots, opts.snapshot)
    log.info("      选中：%s", snapshot.label())

    server_major = _pg_server_major()
    if server_major is None:
        raise BackupError(
            "snapshot",
            f"连不上数据库或读不到服务端版本。演练要把 dump 导进临时库，"
            f"PG 必须在线（{config.pg_connection()[0]}:{config.pg_connection()[1]}）。",
        )

    # 演练开始前读一次生产库（只读），作为「没碰生产库」的证据
    prod_before = read_row_counts(psql, opts.database, ("items",), step="snapshot")
    log.info(
        "      生产库 %s 当前 items=%s 行（演练前快照）",
        opts.database,
        prod_before.get("items"),
    )

    verify_db: str | None = None
    verdicts: tuple[TableVerdict, ...] = ()
    dump_path: Path | None = None
    toc_entries = 0
    cleanup_errors: tuple[str, ...] = ()
    plan = cleanup_plan(keep=opts.keep)

    try:
        dump_path = restore_to_temp(restic, backup_opts, env, snapshot, temp_dir)
        log.info("      快照里的 dump：%s", dump_path.relative_to(temp_dir))
        toc_entries = verify_dump_toc(dump_path, server_major)
        verify_db = create_verify_database(psql, started, production=opts.database)
        restore_dump_into_db(
            dump_path, verify_db, server_major=server_major, production=opts.database
        )
        verdicts = compare_all(psql, production=opts.database, verify_db=verify_db)
    finally:
        log.info("[6/7] 清理临时资源")
        cleanup_errors = run_cleanup(
            plan,
            db=verify_db,
            temp_dir=temp_dir,
            psql=psql,
            production=opts.database,
        )

    prod_after = read_row_counts(psql, opts.database, ("items",), step="compare")
    guard = (prod_before.get("items"), prod_after.get("items"))
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()

    if dump_path is None:  # pragma: no cover - 上面任何失败都会抛异常
        raise BackupError("restore", "内部错误：没有拿到 dump 路径")

    report = VerifyReport(
        snapshot=snapshot,
        dump_path=dump_path,
        toc_entries=toc_entries,
        temp_dir=temp_dir,
        verdicts=verdicts,
        verify_db=verify_db,
        kept=opts.keep,
        cleanup_errors=cleanup_errors,
        production_guard=guard,
        elapsed_seconds=elapsed,
    )
    log.info("[7/7] 结论")
    log.info("      %s", report.summary_line())
    return report


__all__ = [
    "COMPARED_TABLES",
    "CONTENT_TABLES",
    "VERIFY_DB_PREFIX",
    "CleanupPlan",
    "SnapshotInfo",
    "TableVerdict",
    "VerifyOptions",
    "VerifyReport",
    "assert_verify_db_name",
    "cleanup_hint",
    "cleanup_plan",
    "compare_all",
    "compare_table",
    "content_query",
    "count_query",
    "display_width",
    "drop_verify_database",
    "find_dump_file",
    "latest_snapshot",
    "list_snapshots",
    "make_verify_db_name",
    "parse_snapshots",
    "pick_snapshot",
    "quote_ident",
    "read_row_contents",
    "read_row_counts",
    "render_verdicts",
    "restore_dump_into_db",
    "restore_to_temp",
    "run_cleanup",
    "exec_sql",
    "run_verify",
    "verify_dump_toc",
]
