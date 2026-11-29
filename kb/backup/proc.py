"""外部命令执行与版本探测（E-24 内部工具）。

**为什么单独一个文件**：`runner.py` 要做五件事，每件都要起子进程。把
`subprocess` 的细节（超时、编码、错误形态）摊在业务步骤里，就没法一眼看出
「这一步在做什么」——而排查备份失败时，恰恰最需要知道它是哪一步。

## 两条口径

1. **超时一律转成异常**。挂死的子进程比失败的更糟：节拍线程会一直等它，
   之后的 22:30 全部不再触发，而且日志里连一行都没有。
2. **编码失败不抛 `UnicodeDecodeError`**。`pg_dump` / `restic` 的输出里出现
   非 UTF-8 字节时（文件名、错误信息都可能），用 `errors="replace"` 保留可读
   部分。为一段乱码丢掉整条错误信息是净亏。

## 「按版本挑 pg_dump」是本轮实测出来的必需项

平板实测（2026-11-29）：

```
$ pg_dump --version                 # 容器 apt 装的
pg_dump (PostgreSQL) 17.12
$ psql -tAc 'show server_version_num'
180007                              # 服务端 PG 18.7
$ pg_dump -Fc -f /tmp/kb.dump kb
pg_dump: error: aborting because of server version mismatch
pg_dump: detail: server version: 18.7; pg_dump version: 17.12
$ echo $?
1
$ ls -l /tmp/kb.dump
-rw-r--r-- 1 root root 0 ...        # ← exit 1，但留下了一个 0 字节的 dump
```

两个后果都写进了实现：① 必须挑一个「不比自己连的服务端旧」的客户端；
② dump 必须先写临时名，校验通过才改正式名（否则零字节空壳会被 restic 备份走）。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from .config import TERMUX_BIN_DIR

#: `pg_dump (PostgreSQL) 18.7 (Debian ...)` 里取主版本号。
_VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?")


class CommandTimeout(RuntimeError):
    """子进程超时。调用方必须把它变成「这一步失败」，不能当成「没输出」。"""


def run_command(
    argv: list[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """执行一条外部命令，返回带解码后 stdout/stderr 的 `CompletedProcess`。

    **不检查返回码**：每个调用点对「非 0」的处理不同（`pg_dump` 要报错退出，
    `pg_restore --list` 也要报错，但 `restic snapshots` 在空仓库返回 0）。
    统一在这里判等于把判断挪到看不见的地方。

    `argv[0]` 不存在时抛 `FileNotFoundError`（原样上抛）：那是「装没装」的问题，
    错误文案该由调用方给（要带安装命令），不是这里能编的。
    """
    try:
        return subprocess.run(  # noqa: S603 - 命令与参数都是本模块构造的常量
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
            input=input_text,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandTimeout(
            f"命令超时（{timeout:.0f} 秒仍未结束）：{argv[0]}"
        ) from exc


def parse_major_version(version_text: str) -> int | None:
    """从 `pg_dump --version` 的输出里取主版本号，取不到返回 `None`。

    只认第一个「数字.数字」或独立数字：输出形如
    `pg_dump (PostgreSQL) 18.7 (Debian 18.7-0+deb13u1)`，第一个匹配是 18。
    取不到就返回 `None` 而不是抛——调用方据此跳过这个候选，继续找下一个。
    """
    match = _VERSION_RE.search(version_text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):  # pragma: no cover - 正则已保证是数字
        return None


def pg_client_candidates(bin_name: str = "pg_dump") -> list[Path]:
    """可能可用的 PostgreSQL 客户端二进制，按「优先试谁」排序。

    顺序的理由：

    1. **Termux 原生层目录优先**。实测：容器 `apt` 只有 client 17，而服务端
       是 18.7，client 17 直接拒绝工作；Termux 侧装的是 18.7，且在容器内**可执行**。
       不知道这条就会一直在容器里找，然后得出「没法备份」的错误结论。
    2. `/usr/lib/postgresql/<ver>/bin/`：Debian 的多版本布局，按版本号**从高到低**，
       高版本客户端能连低版本服务端。
    3. `PATH` 里的（`/usr/bin/pg_dump`）。
    4. `shutil.which` 的结果：容器里的 `PATH` 可能与交互 shell 不同。

    去重保留首次出现的顺序（同一个文件可能被上面多条规则同时命中）。
    """
    seen: set[str] = set()
    out: list[Path] = []

    def _add(p: Path) -> None:
        try:
            key = str(p.resolve())
        except OSError:  # 悬空符号链接
            key = str(p)
        if key in seen:
            return
        seen.add(key)
        out.append(p)

    _add(TERMUX_BIN_DIR / bin_name)
    # 数字目录按 int 排序，字符串排会把 9 排在 18 后面
    versioned: list[tuple[int, Path]] = []
    for path in Path("/usr/lib/postgresql").glob(f"*/bin/{bin_name}"):
        major = parse_major_version(path.parent.parent.name)
        if major is not None:
            versioned.append((major, path))
    for _major, path in sorted(versioned, reverse=True):
        _add(path)
    for literal in (f"/usr/local/bin/{bin_name}", f"/usr/bin/{bin_name}"):
        _add(Path(literal))
    found = shutil.which(bin_name)
    if found:
        _add(Path(found))
    return out


def probe_client_major(path: Path, *, timeout: float = 30.0) -> int | None:
    """跑一次 `<bin> --version` 取主版本号。跑不起来或解析不出都返回 `None`。

    跑不起来是**正常情况**，不是异常：`/usr/lib/postgresql/*/bin/pg_dump` 在
    只装了 client 包的环境里可能缺共享库，`--version` 就失败。这类候选跳过即可。
    """
    if not path.exists():
        return None
    try:
        done = run_command([str(path), "--version"], timeout=timeout)
    except (CommandTimeout, OSError):
        return None
    if done.returncode != 0:
        return None
    return parse_major_version(done.stdout or "")


def select_client(
    bin_name: str,
    server_major: int,
    *,
    timeout: float = 30.0,
) -> tuple[Path, int] | None:
    """挑一个能连 `server_major` 的客户端，返回 `(路径, 主版本)`。

    **判据是 `client_major >= server_major`**，不是 `==`：PostgreSQL 官方口径是
    「pg_dump 可以导出同级或更旧的服务端」，往旧的方向兼容。反过来（客户端比
    服务端旧）就是实测踩到的 `server version mismatch`。

    多个候选都合格时取**主版本最小**的那个：够用即可，用最新版客户端导旧库会
    应用新版本的默认行为（压缩算法、TOC 格式），而恢复端可能还是旧版
    `pg_restore`。实测容器 `pg_restore` 17.12 能读 18.7 产出的 custom 格式，
    但那是「恰好能读」，不是保证。
    """
    eligible: list[tuple[int, Path]] = []
    for candidate in pg_client_candidates(bin_name):
        major = probe_client_major(candidate, timeout=timeout)
        if major is None:
            continue
        if major >= server_major:
            eligible.append((major, candidate))
    if not eligible:
        return None
    eligible.sort(key=lambda item: item[0])
    major, path = eligible[0]
    return path, major
