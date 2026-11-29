"""一次备份的完整动作链（E-24 T02）。

## 五步，每步失败都指得出是哪一步

| 步 | 做什么 | 失败意味着 |
|---|---|---|
| 1. 预检 | restic 在？仓库认不认？PG 连得上？磁盘够？客户端版本对不对？ | 环境问题，**没动任何数据** |
| 2. pg_dump | 导出到 `kb-YYYY-MM-DD.dump.tmp`，校验后改名 | 库或客户端问题，**旧 dump 还在** |
| 3. restic backup | dump 目录 + 媒体目录 → 一个快照 | 仓库问题，**本地 dump 还在**（明天能补） |
| 4. restic forget | 按 7/4/6 保留策略清理 | 只影响磁盘占用，**快照还在** |
| 5. 清本地 dump | 删 7 天前的 `kb-*.dump` | 只影响磁盘占用，**仓库里的还在** |

这个顺序的设计意图：**每一步失败都不破坏已完成步骤的成果**。特别是 2 失败时
绝不能删旧 dump——「今天 dump 失败」和「今天没有备份」是两件事，前者仓库里
还有昨天的快照。

## 为什么 dump 先写 `.tmp` 再改名

实测（见 `proc.py` 模块注释）：`pg_dump` 17.12 连 PG 18.7 时 exit 1，**却留下了
一个 0 字节的 `kb.dump`**。若直接写正式名，那个空壳会被 restic 备份进去，
而「文件存在」看起来像成功——恢复演练可能几天后才发现，那时连报错日志都滚掉了。

所以正式名只在两个条件同时成立时出现：`pg_dump` exit 0 **且** `pg_restore --list`
读出了 TOC 条目。后者是关键——`-Fc` 的完整性检查只有 `pg_restore` 会做。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .proc import CommandTimeout, run_command, select_client
from .state import BackupState, load_state, save_state

log = logging.getLogger(__name__)

#: restic 的几条固定退出码（实测 0.18.0）。判「仓库不存在」与「密码错」要分开，
#: 因为处置完全不同：前者该 `init`，后者该去翻密码文件。
RESTIC_EXIT_REPO_NOT_FOUND = 10
RESTIC_EXIT_WRONG_PASSWORD = 12


class BackupError(RuntimeError):
    """某一步失败。`step` 指出是哪一步，`detail` 是给人看的原因。

    `step` 单独成字段而不是拼在消息里：调用方要按步骤决定「明天能不能补」。
    比如 `dump` 失败可以明天补（仓库里还有昨天的），而 `precheck` 里的
    「磁盘不足」必须人去腾空间，重试没有意义。
    """

    def __init__(self, step: str, detail: str) -> None:
        self.step = step
        self.detail = detail
        super().__init__(f"[{step}] {detail}")


@dataclass
class BackupResult:
    """一次成功备份的产物摘要。"""

    #: 当天的 dump 文件（已改名成正式名，且已通过 `pg_restore --list` 校验）
    dump_path: Path
    #: dump 的字节数
    dump_bytes: int
    #: `pg_restore --list` 读出的 TOC 条目数。**这是「dump 不是空壳」的证据。**
    dump_toc_entries: int
    #: restic 快照 id（完整 64 位）
    snapshot_id: str
    #: 本次 restic 实际新增的字节数（增量语义：没变动的块不计）
    added_bytes: int
    #: 本次 forget 删掉的快照数
    removed_snapshots: int
    #: 本次清掉的本地 dump 文件
    removed_dumps: list[Path] = field(default_factory=list)
    #: 备份后仓库占用（字节），`None` 表示没量出来
    repo_bytes: int | None = None
    #: 备份对象里的媒体文件数（0 是正常的：一笔媒体都没下过）
    media_files: int = 0
    #: 走完整个流程的时刻
    finished_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def summary_lines(self) -> list[str]:
        """给人看的几行。用户非技术背景，不出现裸字节数与哈希。"""
        return [
            f"数据库已导出：{self.dump_path.name}"
            f"（{config.human_bytes(self.dump_bytes)}，"
            f"{self.dump_toc_entries} 个数据库对象）",
            f"已存入备份仓库，快照 {self.snapshot_id[:8]}"
            f"（本次新增 {config.human_bytes(self.added_bytes)}）",
            f"媒体文件 {self.media_files} 个"
            + (
                "（一笔媒体都还没下载过，数量为 0 是正常的）"
                if not self.media_files
                else ""
            ),
            f"按保留策略清理了 {self.removed_snapshots} 个旧快照、"
            f"{len(self.removed_dumps)} 个旧导出文件",
        ]


@dataclass
class BackupOptions:
    """一次备份的全部可变参数。**默认值来自 config，命令行可逐项覆盖。**

    做成一个对象而不是十几个关键字参数：`run_backup()` 的签名会稳定，
    加参数时手工调用点不用全改。也让「这次是试跑还是真跑」这种状态
    能一路传下去。
    """

    repo: Path = field(default_factory=config.restic_repo_default)
    dump_dir: Path = field(default_factory=config.dump_dir_default)
    media_root: Path = field(default_factory=config.media_root)
    passfile: Path = field(default_factory=config.passfile_default)
    state_file: Path | None = None
    database: str = config.DATABASE
    #: 只做预检与 dump，不写仓库、不清任何东西。用于「先确认能不能导出来」。
    dry_run: bool = False
    #: 跳过 `restic forget --prune`。手工排查时用得上（prune 会重写仓库索引，
    #: 期间不能有别的进程写）。
    skip_forget: bool = False


# ── 步骤 1：预检 ──────────────────────────────────────────────


def _require_restic() -> str:
    """确认 restic 在。**错误文案必须带安装命令**：用户非技术背景。"""
    found = shutil.which("restic")
    if not found:
        raise BackupError(
            "precheck",
            "找不到 restic 命令。安装方式（容器内）：\n"
            "    apt-get install -y restic\n"
            "  或从 https://github.com/restic/restic/releases 下 linux_arm64 的"
            "静态二进制放进 /usr/local/bin/ 并 chmod +x",
        )
    return found


def _resolve_password(passfile: Path, *, create: bool) -> str:
    """取 restic 密码。环境变量优先，其次密码文件。

    **为什么允许自动生成**：首次部署时不该要求用户先想一个密码——他会写一个
    弱密码或者复用别处的。随机生成的 32 字节密码写入 600 权限的文件，
    安全性远高于人想的密码。

    **为什么只打印一次**：密码文件丢了仓库就解不开（restic 没有后门）。打印在
    首次初始化那一行，用户有机会抄下来；每次备份都打印会让它进日志、进截图、
    进聊天记录。
    """
    env_password = os.environ.get("RESTIC_PASSWORD", "").strip()
    if env_password:
        return env_password

    if passfile.exists():
        try:
            content = passfile.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise BackupError(
                "precheck", f"密码文件读不出来：{passfile}（{exc}）"
            ) from exc
        if not content:
            raise BackupError(
                "precheck",
                f"密码文件是空的：{passfile}。若仓库已存在，从备份里恢复它；"
                "若仓库还没建，删掉这个空文件再跑一次。",
            )
        return content

    if not create:
        raise BackupError(
            "precheck",
            f"没有密码可用：环境变量 RESTIC_PASSWORD 未设置，{passfile} 也不存在。"
            "首次使用请先跑一次 `python scripts/backup_kb.py --init`。",
        )

    import secrets

    password = secrets.token_urlsafe(32)
    passfile.parent.mkdir(parents=True, exist_ok=True)
    # 先创建再写内容，避免「文件已存在但权限还是默认 644」的窗口
    passfile.touch(mode=0o600, exist_ok=True)
    passfile.chmod(0o600)
    passfile.write_text(password + "\n", encoding="utf-8")
    log.warning(
        "已生成 restic 仓库密码并写入 %s（600 权限）。\n"
        "  ★ 请现在抄一份到安全的地方：这个文件丢了，备份就再也解不开。\n"
        "  ★ 密码：%s",
        passfile,
        password,
    )
    return password


def _restic_env(password: str) -> dict[str, str]:
    """restic 的环境变量。三件事，每件都对应一条实测或既有教训。

    1. **`RESTIC_PASSWORD` 用环境变量传，不走命令行**。命令行参数在
       `ps aux` 里对所有进程可见，而密码文件是 600。
    2. **清掉 `RESTIC_REPOSITORY`**。仓库位置只由 `-r` 决定：若环境里残留
       一个 `RESTIC_REPOSITORY` 指向别处，`restic forget --prune` 可能作用在
       另一个仓库上——两个仓库都「工作正常」，只是备份写 A、清理删 B。
    3. **清掉代理变量**。容器里可能残留 `HTTP_PROXY`，restic 读 sftp/s3 后端
       时会带上它，表现为「连不上某地」——与 `kb/ai/transport.py` 的
       `trust_env=False` 是同一个教训。
    """
    env = dict(os.environ)
    env["RESTIC_PASSWORD"] = password
    for key in ("RESTIC_REPOSITORY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(key, None)
        env.pop(key.lower(), None)
    return env


def _run_step(
    argv: list[str],
    *,
    step: str,
    timeout: float = config.COMMAND_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """跑一条命令，把超时与「命令不存在」转成带步骤名的 `BackupError`。

    **超时不能透传**：`CommandTimeout` 一路冒到 `scheduler.tick` 的
    `except Exception` 会被记成 `[unexpected]`，于是日志说「出现了未预期的
    错误」而实际只是「这条命令挂了 30 分钟」。带上步骤名才有定位价值。
    """
    try:
        return run_command(argv, timeout=timeout, env=env)
    except CommandTimeout as exc:
        raise BackupError(
            step,
            f"{exc}。挂死比失败更需要人看一眼：先手工跑同一条命令看它卡在哪。",
        ) from exc
    except FileNotFoundError as exc:
        raise BackupError(step, f"命令不存在：{argv[0]}（{exc}）") from exc
    except OSError as exc:  # pragma: no cover - fork 失败等
        raise BackupError(step, f"执行 {argv[0]} 失败：{exc}") from exc


def _repo_exists(restic: str, repo: Path, env: dict[str, str]) -> bool:
    """仓库是否已初始化。用 `cat config` 而不是看目录在不在：

    目录存在但里面没有 `config` 时，`restic init` 会失败（目录非空），
    而 `restic backup` 会报「仓库不存在」。只有 `cat config` 能区分
    「空目录」「半个仓库」「好仓库」三种状态。
    """
    done = _run_step(
        [restic, "-r", str(repo), "cat", "config"],
        step="precheck",
        env=env,
    )
    if done.returncode == 0:
        return True
    if done.returncode == RESTIC_EXIT_REPO_NOT_FOUND:
        return False
    combined = f"{done.stdout}\n{done.stderr}"
    if "does not exist" in combined or "unable to open config file" in combined:
        return False
    raise BackupError(
        "precheck",
        f"仓库 {repo} 访问失败（restic exit {done.returncode}）：{combined.strip()[:400]}",
    )


def init_repo(options: BackupOptions) -> str:
    """初始化仓库。**幂等**：已存在时直接返回，不算失败。

    幂等很重要：首次部署的自动化脚本会跑这一条，而它可能被跑第二次。
    """
    restic = _require_restic()
    password = _resolve_password(options.passfile, create=True)
    env = _restic_env(password)
    repo = config.expand_repo(options.repo)
    if config.is_local_repo(repo):
        repo.mkdir(parents=True, exist_ok=True)
    if _repo_exists(restic, repo, env):
        log.info("备份仓库已存在，跳过初始化：%s", repo)
        return str(repo)
    done = _run_step(
        [restic, "-r", str(repo), "init"],
        step="init",
        env=env,
    )
    if done.returncode != 0:
        raise BackupError(
            "init",
            f"仓库初始化失败（restic exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:400]}",
        )
    log.info("备份仓库已创建：%s", repo)
    return str(repo)


def _pg_server_major(psql_hint: Path | None = None) -> int | None:
    """问服务端版本。用 `SHOW server_version_num`（180007 → 18）。

    为什么不解析 `psql --version`：那是**客户端**版本，与服务端无关。技术方案
    成文时以为「有 pg_dump 就能导」，实测才发现容器装的是 client 17 而服务端
    是 18.7，两者不匹配时 `pg_dump` 直接拒绝工作。
    """
    client = select_client("psql", 0)
    psql = str(client[0]) if client else (str(psql_hint) if psql_hint else "psql")
    host, port, user, database = config.pg_connection()
    done = _run_step(
        [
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
            "-tAc",
            "show server_version_num",
        ],
        step="precheck",
        timeout=60.0,
    )
    if done.returncode != 0:
        return None
    raw = (done.stdout or "").strip()
    if not raw.isdigit():
        return None
    # 180007 → 18；90624（PG 9.6）→ 9。PG 10 起版本号是 MMmmmm，之前是 Mmmpp。
    num = int(raw)
    return num // 10000 if num >= 100000 else num // 10000


def _disk_free(path: Path) -> int:
    """`path` 所在文件系统的剩余字节。路径不存在时往上找最近的祖先。"""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return 0


def _database_size(dump_dir: Path, database: str) -> int:
    """库大小的粗略上界，用于磁盘预检。

    优先问 PG（`pg_database_size`），问不到就用「现有 dump 文件大小 × 4」估。
    估错不要紧：这是一个**下限保护**，不是精确配额。
    """
    client = select_client("psql", 0)
    if client:
        host, port, user, _db = config.pg_connection()
        done = _run_step(
            [
                str(client[0]),
                "--no-password",
                "-h",
                host,
                "-p",
                str(port),
                "-U",
                user,
                "-d",
                database,
                "-tAc",
                f"select pg_database_size('{database}')",
            ],
            step="precheck",
            timeout=60.0,
        )
        if done.returncode == 0:
            raw = (done.stdout or "").strip()
            if raw.isdigit():
                return int(raw)
    existing = sorted(dump_dir.glob(f"{config.DUMP_PREFIX}*{config.DUMP_SUFFIX}"))
    if existing:
        try:
            return max(p.stat().st_size for p in existing) * 4
        except OSError:
            pass
    return 64 * 1024 * 1024


def precheck(options: BackupOptions) -> tuple[str, str, int]:
    """步骤 1：把所有「环境不对」的情况在动数据之前查出来。

    返回 `(restic 路径, 密码, 服务端主版本号)`——后面几步都要用。

    **预检不写任何文件**（除了首次生成密码）。理由：预检失败是最常见的情况
    （restic 没装、密码文件丢了、磁盘满了），如果它留下副作用，反复重试会
    积累垃圾。
    """
    log.info("[1/5] 预检")
    restic = _require_restic()
    log.info("      restic：%s", restic)

    repo = config.expand_repo(options.repo)
    password = _resolve_password(options.passfile, create=False)
    env = _restic_env(password)

    if not _repo_exists(restic, repo, env):
        raise BackupError(
            "precheck",
            f"备份仓库还没初始化：{repo}。先跑一次 `python scripts/backup_kb.py --init`。",
        )
    log.info("      仓库：%s", repo)

    host, port, user, database = config.pg_connection()
    psql_client = select_client("psql", 0)
    psql = str(psql_client[0]) if psql_client else "psql"
    done = _run_step(
        [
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
            "-tAc",
            "select 1",
        ],
        step="precheck",
        timeout=60.0,
    )
    if done.returncode != 0:
        raise BackupError(
            "precheck",
            f"连不上数据库 {user}@{host}:{port}/{database}："
            f"{(done.stderr or done.stdout).strip()[:300]}。"
            "PG 跑在平板的 Termux 原生层，确认它起来了（`pg_ctl status`）。",
        )
    log.info("      数据库：%s@%s:%s/%s 可连", user, host, port, database)

    server_major = _pg_server_major()
    if server_major is None:
        raise BackupError(
            "precheck", "读不到服务端版本号（`show server_version_num` 失败）"
        )
    selected = select_client("pg_dump", server_major)
    if selected is None:
        raise BackupError(
            "precheck",
            f"没有可用的 pg_dump：服务端是 PostgreSQL {server_major}，"
            "而机器上所有 pg_dump 都比它旧。pg_dump 拒绝连接比自己新的服务端"
            "（实测报 `server version mismatch`）。\n"
            "  修复：装一个不旧于服务端的客户端。平板上 Termux 原生层已有"
            f" 18.7（{config.TERMUX_BIN_DIR}/pg_dump），若它不见了，在 Termux 里跑"
            " `pkg install postgresql`。",
        )
    pg_dump_path, pg_dump_major = selected
    log.info(
        "      pg_dump：%s（客户端 %s，服务端 %s）",
        pg_dump_path,
        pg_dump_major,
        server_major,
    )

    db_size = _database_size(options.dump_dir, database)
    free = _disk_free(options.dump_dir)
    need = config.required_free_bytes(db_size)
    if free < need:
        raise BackupError(
            "precheck",
            f"磁盘空间不足：{options.dump_dir} 所在分区只剩 "
            f"{config.human_bytes(free)}，本次备份至少需要 "
            f"{config.human_bytes(need)}（库 {config.human_bytes(db_size)} 的 "
            f"{config.FREE_RESERVE_MULTIPLIER} 倍，且不低于 "
            f"{config.human_bytes(config.FREE_RESERVE_MIN_BYTES)}）。\n"
            "  restic 写满磁盘会留下锁住的半成品仓库，比不备份更难处理。"
            "先清空间再跑。",
        )
    log.info(
        "      磁盘：剩余 %s，需要 %s，足够",
        config.human_bytes(free),
        config.human_bytes(need),
    )
    return restic, password, server_major


# ── 步骤 2：pg_dump ──────────────────────────────────────────


def _count_toc_entries(list_output: str) -> int:
    """数 `pg_restore --list` 里的 TOC 条目。

    条目行形如 `;     TOC Entries: 93` 是**头注释**，真正的条目行不以 `;` 开头
    且非空。只数真正的条目：头注释里的 `TOC Entries: 93` 是 pg_dump 自称的
    数字，用它等于信一个自述——而那正是「空壳 dump」会骗人的地方。

    实际条目形如：
    ```
    216; 1259 16385 TABLE public items kb
    ```
    所以行首是「数字;」，据此判定。
    """
    count = 0
    for line in list_output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        head = stripped.split(";", 1)[0]
        if head.isdigit():
            count += 1
    return count


def _verify_dump(dump: Path, server_major: int) -> int:
    """用 `pg_restore --list` 验证 dump 能读，返回 TOC 条目数。

    **这是「备份是否真有效」的第一道关。** 只检查文件非空是不够的：`pg_dump`
    中途被杀时留下的是一个「有内容但截断」的文件，`stat().st_size > 0` 会放行。

    `pg_restore` 同样要求版本不旧于 dump 的来源。这里按 `server_major` 挑，
    与 `pg_dump` 同一套逻辑。
    """
    selected = select_client("pg_restore", server_major)
    if selected is None:
        # 退一步：试容器自带的。实测 17.12 的 pg_restore 能读 18.7 产出的
        # custom 格式（TOC 格式是向后兼容的），所以「找不到同级客户端」不该
        # 直接判失败——但也只在能读出条目时才算过。
        restore = shutil.which("pg_restore")
        if not restore:
            raise BackupError(
                "dump",
                "找不到 pg_restore，无法验证 dump 是否有效。"
                "只凭文件大小判断会放过「有内容但被截断」的坏备份。",
            )
        restore_path = Path(restore)
    else:
        restore_path = selected[0]

    done = _run_step(
        [str(restore_path), "--list", str(dump)],
        step="dump",
    )
    if done.returncode != 0:
        raise BackupError(
            "dump",
            f"导出的文件读不出来（pg_restore --list 失败，exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:400]}。"
            "这个 dump 不可用，已丢弃，没有覆盖上一次的备份。",
        )
    entries = _count_toc_entries(done.stdout or "")
    if entries <= 0:
        raise BackupError(
            "dump",
            f"导出的文件里没有任何数据库对象（{dump.name}，"
            f"{config.human_bytes(dump.stat().st_size)}）。"
            "这是一个空壳，已丢弃，没有覆盖上一次的备份。",
        )
    return entries


def dump_database(options: BackupOptions, server_major: int) -> tuple[Path, int, int]:
    """步骤 2：导出数据库，返回 `(正式路径, 字节数, TOC 条目数)`。

    写入顺序：`.tmp` → 校验 → `os.replace` 成正式名。见模块注释。
    """
    log.info("[2/5] 导出数据库")
    selected = select_client("pg_dump", server_major)
    if selected is None:
        raise BackupError(
            "dump", f"没有可用的 pg_dump（服务端 PostgreSQL {server_major}）"
        )
    pg_dump_path, _major = selected

    options.dump_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    final = config.dump_path(options.dump_dir, now, database=options.database)
    tmp = final.with_name(final.name + config.DUMP_TMP_SUFFIX)
    # 上次被 kill 留下的 .tmp：先清掉，否则 pg_dump -f 会覆盖它（无害）但
    # 目录里留垃圾文件让人误判。清不掉也不影响本次（下面会覆盖）。
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            log.warning("旧的临时文件删不掉，将被本次写入覆盖：%s", tmp)

    host, port, user, database = config.pg_connection()
    argv = config.build_dump_argv(
        pg_dump_path,
        target=tmp,
        host=host,
        port=port,
        user=user,
        database=database,
    )
    log.info("      执行：%s", " ".join(argv))
    done = _run_step(argv, step="dump")
    if done.returncode != 0:
        # 失败时**必须**删掉临时文件。实测 pg_dump 版本不匹配时 exit 1 却留下
        # 0 字节文件；留着它会让下一次「今天备份过了吗」的判断失去依据。
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - 删不掉也只能继续报错
            pass
        raise BackupError(
            "dump",
            f"pg_dump 失败（exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:500]}",
        )

    if not tmp.exists():
        raise BackupError("dump", f"pg_dump 报成功但没有产出文件：{tmp}")

    size = tmp.stat().st_size
    if size == 0:
        tmp.unlink(missing_ok=True)
        raise BackupError(
            "dump",
            "pg_dump 报成功但产出的是 0 字节文件。已丢弃，没有覆盖上一次的备份。",
        )

    entries = _verify_dump(tmp, server_major)
    os.replace(tmp, final)
    log.info(
        "      已导出：%s（%s，%d 个数据库对象）",
        final.name,
        config.human_bytes(size),
        entries,
    )
    return final, size, entries


# ── 步骤 3：restic backup ────────────────────────────────────


def _count_files(root: Path) -> int:
    """数目录下的文件数。目录不存在返回 0（媒体目录在没下过媒体时确实不存在）。"""
    if not root.is_dir():
        return 0
    total = 0
    for _dirpath, _dirnames, filenames in os.walk(root):
        total += len(filenames)
    return total


def restic_backup(
    restic: str,
    password: str,
    options: BackupOptions,
    dump: Path,
) -> tuple[str, int]:
    """步骤 3：把 dump 与媒体目录打成一个快照，返回 `(快照 id, 新增字节)`。

    **只传两个具体目录，不传它们的父目录**：`/backups` 里还有 restic 自己的
    仓库，备份 `/backups` 会把仓库塞进仓库（restic 会跳过自己的目录，但那
    让「备份了什么」变得难以解释）。传 `dump_dir` 与 `media_root` 精确可控。

    **媒体目录不存在时自动跳过**：实测 `restic backup <不存在的路径>` 的
    表现是 stderr 打一行 `does not exist, skipping`、**exit 1**（`Fatal: all
    source directories/files do not exist`）。媒体目录现在还不存在（一笔都
    没下过），若不过滤就会天天报失败。
    """
    log.info("[3/5] 写入备份仓库")
    env = _restic_env(password)
    sources: list[str] = [str(options.dump_dir)]
    media_root = options.media_root
    if media_root.is_dir():
        sources.append(str(media_root))
        media_files = _count_files(media_root)
        log.info("      媒体目录：%s（%d 个文件）", media_root, media_files)
    else:
        media_files = 0
        log.info(
            "      媒体目录：%s 不存在，本次只备份数据库"
            "（一笔媒体都没下载过时这是正常的）",
            media_root,
        )

    argv = [
        restic,
        "-r",
        str(config.expand_repo(options.repo)),
        "backup",
        *sources,
        "--tag",
        config.SNAPSHOT_TAG,
        "--json",
    ]
    log.info("      执行：%s", " ".join(argv))
    done = _run_step(argv, step="backup", env=env)
    if done.returncode != 0:
        raise BackupError(
            "backup",
            f"restic backup 失败（exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:500]}",
        )

    snapshot_id, added = _parse_backup_json(done.stdout or "")
    if not snapshot_id:
        raise BackupError(
            "backup",
            "restic backup 报成功但输出里没有 snapshot_id，无法确认快照已写入。"
            f"原始输出尾部：{(done.stdout or '')[-300:]}",
        )
    log.info(
        "      快照 %s 已写入（本次新增 %s，媒体 %d 个文件）",
        snapshot_id[:8],
        config.human_bytes(added),
        media_files,
    )
    return snapshot_id, added


def _parse_backup_json(stdout: str) -> tuple[str | None, int]:
    """从 `restic backup --json` 的逐行 JSON 里取出 summary 那一行。

    restic 用 NDJSON（每行一个 JSON 对象）输出进度与摘要。**必须逐行解析**：
    整段当一个 JSON 会失败，而失败时若退回正则匹配，就会把日志里的
    `"snapshot_id"` 字样（如果有）当成结果。
    """
    snapshot_id: str | None = None
    added = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("message_type") != "summary":
            continue
        raw_id = payload.get("snapshot_id")
        if isinstance(raw_id, str):
            snapshot_id = raw_id
        # **优先 `data_added_packed`**：它是压缩后真正写进仓库的字节数。
        # `data_added` 是压缩前的量，拿它当「本次新增占用」会高估——实测同一
        # 次备份两个值是 2399 / 1832，差 24%。用户看的是磁盘占用。
        for key in ("data_added_packed", "data_added"):
            value = payload.get(key)
            if isinstance(value, int) and value > 0:
                added = value
                break
    return snapshot_id, added


# ── 步骤 4：restic forget ────────────────────────────────────


def restic_forget(restic: str, password: str, options: BackupOptions) -> int:
    """步骤 4：按保留策略清理，返回删掉的快照数。

    **`--tag` 不能省**：不加时 forget 作用于仓库里**所有**快照，将来这个仓库
    若还存别的（Meili 数据、配置），一律按「日/周/月」判断，可能把刚备份的
    另一类数据当天就删掉。

    **`--prune` 必须有**：`forget` 只删快照的索引条目，底层数据块还在，
    磁盘不会释放。只有 `--prune` 会重写索引并删无用块。代价是它要几分钟
    并重写整个仓库索引，期间不能有别的 restic 进程写。
    """
    log.info("[4/5] 按保留策略清理旧快照")
    env = _restic_env(password)
    argv = [
        restic,
        "-r",
        str(config.expand_repo(options.repo)),
        "forget",
        "--keep-daily",
        str(config.KEEP_DAILY),
        "--keep-weekly",
        str(config.KEEP_WEEKLY),
        "--keep-monthly",
        str(config.KEEP_MONTHLY),
        "--tag",
        config.SNAPSHOT_TAG,
        "--prune",
    ]
    log.info("      执行：%s", " ".join(argv))
    done = _run_step(argv, step="forget", env=env)
    if done.returncode != 0:
        raise BackupError(
            "forget",
            f"restic forget 失败（exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:500]}",
        )
    return _count_forgotten(done.stdout or "")


#: forget 的输出里，每删一个快照会有一行 `removed snapshot <id>`。
#: 空仓库时是 `no snapshots to remove`——所以只能数「removed」行，
#: 不能按「有没有输出」判断。
def _count_forgotten(stdout: str) -> int:
    return sum(
        1 for line in stdout.splitlines() if line.strip().startswith("removed snapshot")
    )


def list_removed_snapshots(restic: str, password: str, options: BackupOptions) -> int:
    """`forget --dry-run` 会删多少。给 `--dry-run` 与自检用。"""
    env = _restic_env(password)
    done = _run_step(
        [
            restic,
            "-r",
            str(config.expand_repo(options.repo)),
            "forget",
            "--keep-daily",
            str(config.KEEP_DAILY),
            "--keep-weekly",
            str(config.KEEP_WEEKLY),
            "--keep-monthly",
            str(config.KEEP_MONTHLY),
            "--tag",
            config.SNAPSHOT_TAG,
            "--dry-run",
            "--json",
        ],
        step="forget",
        env=env,
    )
    if done.returncode != 0:
        raise BackupError(
            "forget",
            f"restic forget --dry-run 失败（exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:400]}",
        )
    return _parse_forget_dry_run(done.stdout or "")


def _parse_forget_dry_run(stdout: str) -> int:
    """数 `forget --dry-run --json` 里 remove 数组的总长度。

    输出是**一个顶层数组**，每个元素是「一组（按 hosts+paths+tags 归类）」
    的 keep/remove 结果。空仓库时是 `[]`，此时返回 0。
    """
    try:
        payload = json.loads(stdout.strip() or "[]")
    except ValueError:
        return 0
    if not isinstance(payload, list):
        return 0
    total = 0
    for group in payload:
        if not isinstance(group, dict):
            continue
        removed = group.get("remove")
        if isinstance(removed, list):
            total += len(removed)
    return total


def snapshot_count(restic: str, password: str, options: BackupOptions) -> int:
    """仓库里带本标签的快照数。自检与「至少一条快照」的判据用。"""
    env = _restic_env(password)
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
        step="snapshots",
        env=env,
    )
    if done.returncode != 0:
        raise BackupError(
            "snapshots",
            f"restic snapshots 失败（exit {done.returncode}）："
            f"{(done.stderr or done.stdout).strip()[:400]}",
        )
    return _parse_snapshot_count(done.stdout or "")


def _parse_snapshot_count(stdout: str) -> int:
    try:
        payload = json.loads(stdout.strip() or "[]")
    except ValueError:
        return 0
    return len(payload) if isinstance(payload, list) else 0


# ── 步骤 5：清本地 dump ─────────────────────────────────────


def clean_local_dumps(options: BackupOptions) -> list[Path]:
    """步骤 5：删超过保留期的本地 dump，返回删掉的文件。

    **在 restic backup 之后才跑**，顺序不能换：先删本地再备份，等于把备份源
    删了再去备份。技术方案 §6.5 的三步顺序是同一个道理，只是那里把清理写成
    `find -mtime +7 -delete`。

    **只删 `kb-*.dump`**：dump 目录可能被别的工具用过。同理不删 `.tmp`
    ——那是「正在写」的标志，删了会让并发的 pg_dump 写到不存在的句柄上。
    """
    log.info("[5/5] 清理本地旧导出文件")
    stale = config.dump_candidates(options.dump_dir, keep_days=config.DUMP_KEEP_DAYS)
    removed: list[Path] = []
    for path in stale:
        try:
            path.unlink()
            removed.append(path)
        except OSError as exc:
            log.warning("删不掉 %s（%s），跳过；它占的空间下次再清", path, exc)
    if removed:
        log.info(
            "      删除 %d 个超过 %d 天的导出文件：%s",
            len(removed),
            config.DUMP_KEEP_DAYS,
            ", ".join(p.name for p in removed),
        )
    else:
        log.info("      没有超过 %d 天的导出文件需要清理", config.DUMP_KEEP_DAYS)
    return removed


def repo_size(path: Path) -> int | None:
    """仓库占用字节数。目录不存在返回 `None`。"""
    if not path.is_dir():
        return None
    total = 0
    try:
        for _dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                try:
                    total += os.stat(os.path.join(_dirpath, name)).st_size
                except OSError:
                    continue
    except OSError:  # pragma: no cover - walk 本身失败很少见
        return None
    return total


# ── 编排 ─────────────────────────────────────────────────────


def run_backup(
    options: BackupOptions | None = None,
    *,
    state: BackupState | None = None,
    now: datetime | None = None,
) -> BackupResult:
    """跑完整的一次备份。

    **成功才写状态文件的 `last_success`**：失败写成「上次成功 = 刚才」会让
    「距上次成功超过 26 小时就补跑」这条兜底彻底失效——而那正是失败之后
    最需要的机制。

    `state`/`now` 可注入是为了单测能在不碰真文件、不等真时间的前提下验证
    「什么时候该跑」与「状态怎么记」。
    """
    opts = options or BackupOptions()
    started = now or datetime.now(timezone.utc)
    state_path = opts.state_file or config.state_file_default()
    current = state if state is not None else load_state(state_path)

    restic, password, server_major = precheck(opts)
    dump, dump_bytes, toc_entries = dump_database(opts, server_major)

    media_files = _count_files(opts.media_root)
    if opts.dry_run:
        # **dry-run 不记成功状态**：它只证明了「能导出来」，没有写进仓库。
        # 记成成功会让「26 小时没成功就补跑」这条兜底被一次试跑骗过去——
        # 试跑完之后的 26 小时里，真正的备份一次都不会跑。
        log.info(
            "[dry-run] 到此为止：dump 已生成并校验（%d 个对象），未写入仓库、未清理，"
            "也未记为成功备份。",
            toc_entries,
        )
        return BackupResult(
            dump_path=dump,
            dump_bytes=dump_bytes,
            dump_toc_entries=toc_entries,
            snapshot_id="",
            added_bytes=0,
            removed_snapshots=0,
            media_files=media_files,
            finished_at=datetime.now(timezone.utc),
        )

    snapshot_id, added = restic_backup(restic, password, opts, dump)

    removed_snapshots = 0
    if opts.skip_forget:
        log.info("[4/5] 按 --skip-forget 要求跳过保留策略清理")
    else:
        removed_snapshots = restic_forget(restic, password, opts)

    removed_dumps = clean_local_dumps(opts)
    size = repo_size(config.expand_repo(opts.repo))

    finish = datetime.now(timezone.utc)
    # `with_attempt(finish, None)` 已经把 last_success/last_attempt 设成 finish、
    # last_error 清空、consecutive_failures 归零；它**不动** last_snapshot，
    # 所以只需补这一个字段。不要在这里重建整个 BackupState——那样每加一个字段
    # 都要记得在两处补，漏一处就是「字段悄悄被清零」。
    updated = replace(current.with_attempt(finish, None), last_snapshot=snapshot_id)
    save_state(updated, state_path)

    result = BackupResult(
        dump_path=dump,
        dump_bytes=dump_bytes,
        dump_toc_entries=toc_entries,
        snapshot_id=snapshot_id,
        added_bytes=added,
        removed_snapshots=removed_snapshots,
        removed_dumps=removed_dumps,
        repo_bytes=size,
        media_files=media_files,
        finished_at=finish,
    )
    for line in result.summary_lines():
        log.info("      %s", line)
    if size is not None:
        log.info("      备份仓库当前占用：%s", config.human_bytes(size))
    log.info("备份完成（耗时 %.0f 秒）", (finish - started).total_seconds())
    return result


def record_failure(
    error: BackupError,
    *,
    options: BackupOptions | None = None,
    state: BackupState | None = None,
    now: datetime | None = None,
) -> BackupState:
    """把一次失败记进状态文件，返回新状态。

    **不清 `last_success`**：昨天成功过就是成功过。清掉会让「上次成功时间」
    在不该归零的时候归零，于是「26 小时没成功就补跑」的逻辑失去参照。
    """
    opts = options or BackupOptions()
    state_path = opts.state_file or config.state_file_default()
    current = state if state is not None else load_state(state_path)
    moment = now or datetime.now(timezone.utc)
    detail = f"[{error.step}] {error.detail}"
    # `with_attempt(moment, detail)` 会加失败计数、记 last_attempt、写 last_error，
    # 且**保留** last_success 与 last_snapshot（它的成功分支才改这两个）。
    # 「不清 last_success」的理由见 docstring。
    updated = current.with_attempt(moment, detail)
    try:
        save_state(updated, state_path)
    except OSError as exc:  # pragma: no cover - 磁盘满时连状态都写不了
        log.warning("失败状态写不进 %s：%s（不影响本次报错）", state_path, exc)
    return updated


def last_success_age_hours(
    state: BackupState, *, now: datetime | None = None
) -> float | None:
    """距上次成功备份的小时数。从未成功返回 `None`。"""
    last = state.success_at()
    if last is None:
        return None
    moment = now or datetime.now(timezone.utc)
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (moment - last).total_seconds() / 3600.0


def require_restic_and_password(options: BackupOptions) -> tuple[str, str]:
    """取「restic 路径 + 密码」这一对，供只读命令（`snapshots` / `forget --dry-run`）用。

    **单独暴露成公共函数**：`scripts/backup_kb.py --status` 与
    `--forget-dry-run` 都要这两样，但它们不想跑预检（预检会连库、查磁盘，
    而那两项不该因为「PG 恰好没起」而失败）。
    """
    return _require_restic(), _resolve_password(options.passfile, create=False)


__all__ = [
    "BackupError",
    "BackupOptions",
    "BackupResult",
    "clean_local_dumps",
    "dump_database",
    "init_repo",
    "last_success_age_hours",
    "list_removed_snapshots",
    "precheck",
    "record_failure",
    "repo_size",
    "require_restic_and_password",
    "restic_backup",
    "restic_forget",
    "run_backup",
    "snapshot_count",
]
