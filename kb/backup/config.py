"""备份层的全部常量与路径解析，集中一处（E-24）。

**为什么单独成文件**：这里的每个数字都对应技术方案 §6.5 的一条约束或一次
平板实测结论。散在 `runner.py` / `scheduler.py` / `scripts/backup_kb.py` 里，
改保留策略要翻三个文件核对口径，而「保留 7 天」在 restic forget 与本地 dump
清理两处必须是同一个数——两处各写一次必然漂移，漂移之后的表现是「restic
里有 7 天快照、本地 dump 只剩 3 天」，恢复时先发现少了一天，没有日志能指出来。

## 与技术方案 §6.5 的路径差异（实测为准）

| 技术方案写的 | 实测 | 说明 |
|---|---|---|
| `/data/dump` | `/backups/dump` | 容器内可写路径。技术方案成文时 `/data` 的归属没核实 |
| `/data/media` | `/root/media` | worker 日志实测：`媒体目录：/root/media`。`KB_MEDIA_ROOT` 未设时 `media_root_from_env()` 返回 `Path.home()/"media"`，容器内 root 的 home 是 `/root` |
| `/data/backups` | `/backups/restic` | 同上 |

**`/media` 不是媒体目录**：容器里确实有 `/media` 且是空的，但 worker 实际用的是
`/root/media`（那个目录现在还不存在——一笔媒体都没下过）。把 `/media` 当备份源
会备份一个空目录然后报成功，这是最坏的一种绿灯。

所以媒体路径**不硬编码**：`media_root()` 复用 `kb.media.config.media_root_from_env()`，
与 worker 走同一个函数。两处共用一个解析入口，就不可能指着不同的目录。

## 密码不落在代码、不落在命令行

`restic` 的密码来自环境变量 `RESTIC_PASSWORD` 或密码文件 `/backups/.restic-pass`
（600 权限）。首次初始化时生成随机密码写入文件并**明确打印一次**——打印是因为
密码文件丢了就再也解不开仓库，用户需要有机会抄下来。
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

# ── 数据库 ────────────────────────────────────────────────────
#: 生产库名。备份只备这一个；`kb_test` 是测试库，没有备份价值。
DATABASE = "kb"

#: 默认主机。**必须是 TCP 而不是 unix socket**：PG 跑在 Termux 原生层
#: （`/data/data/com.termux/files/home/pgdata`），容器里看不到它的 socket。
#: 实测 `psql -h 127.0.0.1` 通、不带 `-h` 会去找 `/var/run/postgresql` 而失败。
PG_HOST_DEFAULT = "127.0.0.1"
PG_PORT_DEFAULT = 5432
#: 平板上的 PG role。容器内 `getpass.getuser()` 返回 `root`，而 PG 没有这个
#: role（`kb/store/config.py` 记着同一条坑）。supervisor 给 worker 设了
#: `KB_PG_USER`，但从 SSH 手工跑 `scripts/backup_kb.py` 时没有那个变量，
#: 所以这里必须有默认值——否则手工跑必然报 `role "root" does not exist`，
#: 而「手工跑一次看看」正是排查备份问题的第一步。
PG_USER_DEFAULT = "u0_a201"

# ── 路径 ──────────────────────────────────────────────────────
#: restic 仓库默认位置（容器内视角）。`--repo` 可以覆盖，以便将来指向
#: `sftp:` 异地副本（技术方案 §6.5 要求的 Windows 侧拉取）。
RESTIC_REPO_DEFAULT = Path("/backups/restic")
#: pg_dump 产物落地目录。restic 备份的就是它 + 媒体目录。
DUMP_DIR = Path("/backups/dump")
#: restic 密码文件。600 权限；丢了仓库就解不开。
PASSFILE = Path("/backups/.restic-pass")
#: 调度状态文件（上次成功 / 上次尝试）。**刻意放在备份目录下**：
#: 它描述的是「备份这件事做到哪了」，和仓库同生共死才对。
STATE_FILE = Path("/backups/.backup-state.json")

#: 媒体根目录的**兜底**值。正常路径走 `media_root()`（复用 worker 的解析函数）。
#: 这个常量只在 `kb.media.config` 不可导入时使用——那种情况本身说明装配错了，
#: 但备份不该因此起不来。
MEDIA_ROOT_DEFAULT = Path("/media")
#: 媒体根目录的环境变量名，与 `kb.media.config.MEDIA_ROOT_ENV` 同值。
MEDIA_ROOT_ENV = "KB_MEDIA_ROOT"

# ── 保留策略 ──────────────────────────────────────────────────
#: restic 保留的天级快照数。与技术方案 §6.5「清理 7 天前的 dump」同一口径：
#: 本地 dump 与仓库快照的时间跨度必须一致，否则「本地没了、仓库也刚好没留」
#: 的那一天会两边都空。
KEEP_DAILY = 7
#: 周级快照。7 个日级只能覆盖一周，不小心两周没开机就全丢了，所以要周级垫底。
KEEP_WEEKLY = 4
#: 月级快照。半年。半年前的库几乎没有恢复价值，但它让「整个月都没备份成功」
#: 这种慢性故障有痕迹可查。
KEEP_MONTHLY = 6

#: 本地 dump 文件保留天数。与 `KEEP_DAILY` 一致，见上面的理由。
DUMP_KEEP_DAYS = 7

#: 快照标签。restic forget 只作用于打了这个标签的快照——将来往同一个仓库里
#: 备份别的东西（比如 Meili 数据）时，不会被这条策略顺手删掉。
SNAPSHOT_TAG = "kb-daily"

#: 备份文件名前缀与后缀。`kb-2026-11-29.dump`。
DUMP_PREFIX = "kb-"
DUMP_SUFFIX = ".dump"
#: 写盘中间态后缀。**dump 先写成 `.dump.tmp`，校验通过才 `os.replace` 成正式名。**
#: 实测：`pg_dump 17.12` 连 PG 18.7 时 exit 1，却留下了一个 **0 字节的
#: `kb.dump`**。若直接写正式名，一个「看起来存在」的空 dump 会被 restic 备份进去，
#: 而恢复演练可能几天后才发现——那时连报错日志都没了。
DUMP_TMP_SUFFIX = ".tmp"

# ── 磁盘预检 ──────────────────────────────────────────────────
#: 磁盘余量的绝对下限。低于 2 GiB 时整个备份跳过——restic 写满磁盘会让
#: 仓库进入「有锁、写不进、也删不掉」的状态，比不备份难处理得多。
FREE_RESERVE_MIN_BYTES = 2 * 1024**3
#: 相对余量：库大小的倍数。7 个日级 + 4 个周级 + 6 个月级快照，按「增量后
#: 每次只多变动的部分」估算，20 倍库大小是宽裕的上界。
FREE_RESERVE_MULTIPLIER = 20

# ── 命令 ──────────────────────────────────────────────────────
#: 单条外部命令的超时（秒）。30 分钟：8.6 MB 的库 dump 只要秒级，但媒体目录
#: 将来有几千张图时 restic 首次全量扫描要几分钟。挂死比失败更糟（节拍线程
#: 会一直等），所以必须有上限。
COMMAND_TIMEOUT_SECONDS = 1800.0

#: Termux 原生层的 bin 目录。**PG 18.7 的客户端只在这里有**：
#: 容器 `apt` 装的是 postgresql-client-17，而 `pg_dump` 拒绝连比自己新的服务端
#: （实测 `aborting because of server version mismatch`）。这个目录在容器内可读可执行。
TERMUX_BIN_DIR = Path("/data/data/com.termux/files/usr/bin")

# ── 调度 ──────────────────────────────────────────────────────
#: 技术方案 §6.5 定的执行时刻（当地时间 22:30）。选晚上是因为那时用户基本不用，
#: dump 期间的一点点 IO 不会被感知到。
BACKUP_HOUR = 22
BACKUP_MINUTE = 30
#: 调度用的时区。容器内 `date` 返回 UTC，直接按 22:30 算会在北京时间早上 6:30
#: 跑——那时用户可能正在用，而且「今天」的日期会算错（UTC 22:30 已经是北京
#: 次日 06:30，dump 文件名会写错一天）。
DISPLAY_TZ = "Asia/Shanghai"
#: 超过这个时长没成功备份，启动时补跑一次。26 而不是 24：给「22:30 跑、跑了
#: 20 分钟」和「平板白天离线一段」留余量。用 24 会让正常的一天一次偶尔触发补跑。
STALE_AFTER_HOURS = 26
#: 两次尝试之间的最小间隔。失败后不留这个间隔，节拍线程会每 60 秒重试一次，
#: 一天 1440 条同样的错误日志，真正的问题被淹掉。
MIN_RETRY_GAP_MINUTES = 30
#: 调度节拍。60 秒：22:30 的准点误差不超过一分钟，而每次只是一次时间比较，
#: 没有 IO。
SCHEDULER_TICK_SECONDS = 60.0


def media_root() -> Path:
    """媒体根目录。**复用 worker 的解析函数**，不在这里硬编码。

    优先级：`KB_BACKUP_MEDIA_ROOT`（本轮新增，仅给测试与临时排查用）
    → `kb.media.config.media_root_from_env()`（与 worker/api 同一个入口）
    → `MEDIA_ROOT_DEFAULT`（只在 import 失败时）。

    为什么多加一层 `KB_BACKUP_MEDIA_ROOT` 而不是直接用 `KB_MEDIA_ROOT`：
    前者只影响备份，改它不会让 worker 写到别处去。让备份「看别的地方」是
    合法的（比如从旧盘补备一次），让 worker 换落盘目录不是。
    """
    override = os.environ.get("KB_BACKUP_MEDIA_ROOT", "").strip()
    if override:
        return Path(override)
    try:
        from kb.media.config import media_root_from_env

        return media_root_from_env()
    except ImportError:  # pragma: no cover - 只在装配错位的环境里发生
        return MEDIA_ROOT_DEFAULT


def restic_repo_default() -> Path:
    """restic 仓库路径。`KB_BACKUP_REPO` 可覆盖（将来指向 sftp 异地副本）。"""
    raw = os.environ.get("KB_BACKUP_REPO", "").strip()
    return Path(raw) if raw else RESTIC_REPO_DEFAULT


def dump_dir_default() -> Path:
    """dump 落地目录。`KB_BACKUP_DUMP_DIR` 可覆盖（测试用临时目录）。"""
    raw = os.environ.get("KB_BACKUP_DUMP_DIR", "").strip()
    return Path(raw) if raw else DUMP_DIR


def state_file_default() -> Path:
    """调度状态文件。`KB_BACKUP_STATE_FILE` 可覆盖。"""
    raw = os.environ.get("KB_BACKUP_STATE_FILE", "").strip()
    return Path(raw) if raw else STATE_FILE


def passfile_default() -> Path:
    """restic 密码文件。`KB_BACKUP_PASSFILE` 可覆盖。"""
    raw = os.environ.get("KB_BACKUP_PASSFILE", "").strip()
    return Path(raw) if raw else PASSFILE


def backup_enabled() -> bool:
    """备份节拍是否要在本进程里装配。

    默认开。`KB_BACKUP_ENABLED=0` 关掉——用于「这台机器没有 restic」或
    「临时检修不想动备份」这两种情况。默认开是对的：`AGENTS.md` 的立场是
    「能机器执行的不靠自觉」，默认关等于要靠人记得开。
    """
    raw = os.environ.get("KB_BACKUP_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def dump_filename(now: datetime, *, database: str = DATABASE) -> str:
    """当天的 dump 文件名，按 `now` 的**本地日期**（`DISPLAY_TZ`）取 `YYYY-MM-DD`。

    **同一天重跑必须覆盖**：名字里只有日期，`pg_dump -f` 会截断重写。若名字
    带时分秒，一天重启几次就有几个 dump，7 天清理窗口内的磁盘占用不可预测，
    而它们内容几乎相同。
    """
    from zoneinfo import ZoneInfo

    local = now.astimezone(ZoneInfo(DISPLAY_TZ))
    return f"{DUMP_PREFIX}{local.date().isoformat()}{DUMP_SUFFIX}"


def dump_path(dump_dir: Path, now: datetime, *, database: str = DATABASE) -> Path:
    """当天 dump 的完整路径。文件名与 `dump_filename` 同一口径。"""
    return dump_dir / dump_filename(now, database=database)


def required_free_bytes(db_size: int) -> int:
    """磁盘预检要求的最小剩余字节。

    `max(绝对下限, 库大小 × 倍数)`：库只有 8.6 MB 时绝对下限起作用（2 GiB），
    库长到 500 MB 时相对值起作用（10 GiB）。只用绝对值会在库变大后失效，
    只用相对值会在库很小时放过「磁盘只剩 100 MB」这种必死的局面。
    """
    return max(FREE_RESERVE_MIN_BYTES, db_size * FREE_RESERVE_MULTIPLIER)


def human_bytes(n: int) -> str:
    """字节数转人话（`1.2 MB`）。用户非技术背景，日志里不出现裸数字。"""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(size)} B"  # pragma: no cover - 上面的循环一定会返回


def dump_candidates(dump_dir: Path, *, keep_days: int = DUMP_KEEP_DAYS) -> list[Path]:
    """列出该清理的本地 dump 文件。

    只认 `kb-*.dump`：dump 目录可能被别的工具用过，按 `*.dump` 通配会误删
    别人的产物。也**不区分今天的备份是否成功**——这是独立的清理步骤，
    今天新写的那个文件 mtime 是现在，永远不在删除集里。
    """
    if not dump_dir.is_dir():
        return []
    cutoff = keep_days * 86400
    now_ts = datetime.now().timestamp()
    out: list[Path] = []
    for path in sorted(dump_dir.glob(f"{DUMP_PREFIX}*{DUMP_SUFFIX}")):
        try:
            age = now_ts - path.stat().st_mtime
        except OSError:  # 列目录与被删之间被别的进程抢了，忽略
            continue
        if age > cutoff:
            out.append(path)
    return out


def pg_connection() -> tuple[str, int, str, str]:
    """PG 连接四元组 `(host, port, user, database)`，环境变量优先。

    与 `kb/store/config.PgConfig.from_env()` 同一批环境变量名（`KB_PG_*`），
    但**不 import 那个类**：本模块只给 `pg_dump` 拼参数，不需要连接池、不需要
    pg8000。这里多一层 `PG_USER_DEFAULT` 兜底，理由见它的注释。
    """
    host = os.environ.get("KB_PG_HOST", "").strip() or PG_HOST_DEFAULT
    try:
        port = int(os.environ.get("KB_PG_PORT", "") or PG_PORT_DEFAULT)
    except ValueError:
        port = PG_PORT_DEFAULT
    user = os.environ.get("KB_PG_USER", "").strip() or PG_USER_DEFAULT
    database = os.environ.get("KB_PG_DATABASE", "").strip() or DATABASE
    return host, port, user, database


def build_dump_argv(
    client: Path,
    *,
    target: Path,
    host: str,
    port: int,
    user: str,
    database: str,
) -> list[str]:
    """拼 `pg_dump -Fc` 的参数表。

    `-Fc` 是 custom 格式，不是纯文本：它被压缩、可 `pg_restore --list` 校验、
    可选择性恢复单表（`-t items`）。纯文本也能存，但要 `psql -f` 才能恢复，
    而恢复时一条语句报错就整段中断，没有「先看目录再决定」的余地。

    `-h`/`-p` 显式给：PG 在 Termux 原生层，容器里没有它的 unix socket，
    不给 `-h` 会去找 `/var/run/postgresql` 然后失败（实测）。
    """
    return [
        str(client),
        "-Fc",
        "--no-password",
        "-h",
        host,
        "-p",
        str(port),
        "-U",
        user,
        "-f",
        str(target),
        database,
    ]


def expand_repo(repo: Path) -> Path:
    """把 `~` 展开，并保持 `sftp:` / `s3:` 这类远端 URL 原样。

    `Path("/backups/restic")` 与 `Path("sftp:host:/path")` 在 restic 眼里是两种
    东西，但这里只需要「本地路径才做目录操作」。判断方式：含 `:` 且冒号前
    不是单个盘符即视为远端。
    """
    raw = str(repo)
    if ":" in raw and not (len(raw) > 1 and raw[1] == ":"):
        return repo
    return Path(os.path.expanduser(raw))


def is_local_repo(repo: Path) -> bool:
    """是否本地路径。远端仓库不能做 `(repo / "config").exists()` 这种判断。"""
    return ":" not in str(repo) or (len(str(repo)) > 1 and str(repo)[1] == ":")
