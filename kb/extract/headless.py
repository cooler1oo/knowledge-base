"""无头浏览器一次性渲染：`chromium --dump-dom` 子进程。

## 它只做一件事

`render(url, ...) -> RenderResult`：起一个 chromium 子进程，等它把渲染后的 DOM
打到 stdout，收好，杀掉，返回。**不做常驻、不说 CDP、不解析 DOM 以外的任何东西。**

## 为什么是一次 fork 而不是常驻

平板实测：单次渲染 5.7–9.7 秒；常驻时 9 个 chromium 进程让可用内存从 2.78 GB
降到 2.6 GB 且持续抖动。为省 3 秒冷启动付这份代价不划算。而手写 CDP WebSocket
客户端在同一环境连续 3 次超时（`.local/cdp_probe.py`），那条路不通。

## `--no-sandbox` 的安全边界（改动本文件前必读）

它拆掉的是 Chromium 的内核级沙箱：渲染进程不再有独立的 PID/mount namespace 与
seccomp 过滤器，网页里的恶意代码攻破渲染进程后，拿到的是**本进程用户的权限**
（本部署里是 proot 容器内的 root）。

在本部署可接受，四条理由：① proot 靠 ptrace 模拟系统调用，本来就没有内核
namespace，沙箱想给的那层隔离在这里不存在，开着它只会启动即挂（实测静默
EXIT=124）；② 只有一个用户，渲染的全是他自己保存的链接；③ 容器内没有 worker
用不到的额外凭证；④ DOM 只被当文本抽取，不被执行。

**以下任一成立则不可接受**，必须拿掉 `--no-sandbox`（意味着这条路线在本环境
不可用，要重新选型）：多用户；渲染别人提交的 URL；容器内新增 worker 用不到的
凭证；对外暴露端口；Chromium 不再从安全源更新。

## 失败原因为什么不由 stderr 合成

Chromium 的 stderr 里有 `Timeout` / `ConnectError` / `SSL`。拼进 `error=` 会被
`kb/failure.py` 的 `_NET_WORDS` 抢走，把「本地浏览器崩了」判成「网络不通」。
`detail` 一律由结果码 + 退出码合成（与 M2-10 §3.5 的 `0 字节` 那个 bug 同类）。

## 三处口径，别「优化」掉

1. **`tempfile.mkstemp` 取路径 + `open` 给句柄**，不用
   `with NamedTemporaryFile() as fh`——后者退出 `with` 时 `fh` 已关闭，再传给
   `Popen(stdout=fh)` 会当场 `ValueError: I/O operation on closed file`。
   `mkstemp` 只负责给一个不重名的路径，句柄生命周期由本文件自己管。
2. **`getsize` 必须在 `with open(...)` 之外。** 写在里面也能跑，但那时 sink 还
   开着、缓冲可能没 flush 完，读到的大小可能小于真实 DOM——而 DOM 的大小正是
   `toolarge` 的判据。
3. **杀进程树之后立刻 `proc.wait(5)`。** `with` 只管文件句柄，进程表项不归它管；
   不 `wait` 的话子进程变僵尸，占着进程表名额。Chromium 一次渲染起 **9 个进程**，
   `proc.kill()` 只杀直接子进程，其余 8 个会活下来占住 `--user-data-dir` 的
   `SingletonLock`，让下一次渲染必然失败。

## `--user-data-dir` 是「每进程一个」，不是「固定一个」

原设计定的是固定目录（省下每次几百毫秒的 profile 首次初始化）。**那是错的**：

`SingletonLock` 只在同一个目录上冲突。固定目录意味着「任何一个没被清干净的孤儿
进程」都能挡住之后**所有**的渲染，而熔断会在 3 次失败后把这个功能整个停掉——用户
看到「渲染突然不工作了、重启才好」，日志里只有「浏览器异常退出（退出码 …）」。

几百毫秒换「可能永久失效」，这个交换不成立。所以改成
`/tmp/kb-headless-profile-<pid>`：`pid` 变了自然换目录（**重启即自愈**），同一
进程内的多次渲染仍复用同一个 profile（省掉重复初始化）。

是「**每进程**一个目录」，不是「每次渲染一个」——后者每次都要付初始化。

旧目录由 `reap_orphans()` 在**启动时**清一次，**不在渲染路径里清**：`rmtree` 在
proot 里遇到权限或符号链接会抛异常，而那在一个已经 `try/finally` 的渲染函数里，
会把「渲染失败」变成「渲染函数抛异常」。

## 熔断只数「浏览器崩了」这一种

`RENDER_TIMEOUT` / `RENDER_EXIT` / `RENDER_EMPTY` 计入连续失败；**`RENDER_TOOLARGE`
不计**——页面太大是内容属性，不是浏览器坏了。把它算进去，三条超大页面就能把兜底
永久停用，而那三条本来都会被正常判成 `toolarge`。

## 渲染锁是进程内的

`acquire()` / `release()` 用一个模块级标志，不是文件锁。理由：worker 单线程串行
（`kb/worker/loop.py`），渲染只发生在它里面；文件锁要处理「process 被 SIGKILL
之后 /tmp 里留着一个锁文件」，那会让兜底**永久静默失效**——比它要解决的问题更糟。

每进程一个 profile 目录消除的是**跨进程 / 跨孤儿**的冲突；同一进程内的并发仍由
这把锁挡。
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final

log = logging.getLogger(__name__)

# ── 七个结果码 ────────────────────────────────────────────────
#
# `RENDER_OK` 是空串：`RenderResult().code` 的缺省值就是「成功」，调用方判
# `result.ok` 即可，判 `code == ""` 只是日志里的便利。

RENDER_OK: Final[str] = ""
#: 探不到可执行文件。**不产生新文案**（走既有「正文过短」→ `no_text`）。
RENDER_UNAVAILABLE: Final[str] = "unavailable"
#: 开关关了 / 已熔断 / 拿不到渲染锁。同上，不产生新文案。
RENDER_DISABLED: Final[str] = "disabled"
#: `wait(20)` 超时 → `other`（可重试）。
RENDER_TIMEOUT: Final[str] = "timeout"
#: `rc != 0` → `other`（可重试）。
RENDER_EXIT: Final[str] = "exit"
#: `rc == 0` 但输出 0 字节 → `other`（可重试）。
RENDER_EMPTY: Final[str] = "empty"
#: 输出超过 `max_bytes` → `toolarge`（不可重试）。
RENDER_TOOLARGE: Final[str] = "toolarge"

# ── 五个常量 ──────────────────────────────────────────────────

#: 单次硬上界。实测最慢 9.66 秒（知乎首页），取 2 倍余量兜住冷启动抖动。
#: 不能更大：`article.ARTICLE_TOTAL_SEC` 是 30 秒，两者相加要留在心跳窗口
#: （`WORKER_STALE_AFTER = 90` 秒）里有余量。
RENDER_TOTAL_SEC: Final[float] = 20.0

#: 虚拟时间预算。让 Chromium 的虚拟时钟推进 10 秒后强制退出，用来对付永远
#: 不 idle 的页面。实测最慢那一次（知乎首页 9.66 秒）用的就是这个值。
VIRTUAL_TIME_BUDGET_MS: Final[int] = 10_000

#: 输出上限。与 `article.MAX_HTML_BYTES` **同值**：渲染结果与原始 HTML 是同一个
#: 页面的两种形态，两个不同的上限只会让「为什么原始 HTML 没超、渲染后却失败了」
#: 变成需要查两个常量的谜题。
MAX_DOM_BYTES: Final[int] = 8 * 1024 * 1024

#: 遗留 profile 目录的前缀。`reap_orphans()` 靠它做前缀匹配，而 `PROFILE_DIR`
#: **必须**以它开头——两处拼法一旦漂移，清理就会静默漏掉。
PROFILE_DIR_PREFIX: Final[str] = "/tmp/kb-headless-profile-"

#: **每进程一个** profile 目录（见模块 docstring）。
#:
#: ⚠️ 模块级常量，`render()` 里**不许重拼**：重拼在语义上等价（同一个进程 pid
#: 不变），但会让「谁能改这个路径」变成两处，而 `reap_orphans()` 的前缀匹配一旦
#: 与第二处拼法漂移，清理就会漏。
PROFILE_DIR: Final[str] = f"{PROFILE_DIR_PREFIX}{os.getpid()}"

# ── 两个平台常量（本模块唯一的平台判断）────────────────────────

#: 杀信号。**Windows 没有 `SIGKILL`**（实测 `hasattr(signal, "SIGKILL")` → False），
#: 退到 `SIGTERM`。`killpg` 那一支在 Windows 上本来就走不到，所以这个退路的**值**
#: 不影响任何真实行为；但 `getattr` 的三参数形式是必需的——直接写
#: `signal.SIGKILL` 会让整个模块 import 就 `AttributeError`，那时连用例都收集不到，
#: 报错位置与真实原因隔着一层。
_SIGKILL: Final[int] = getattr(signal, "SIGKILL", signal.SIGTERM)

#: 本机有没有 POSIX 进程组语义。
#:
#: ⚠️ **两个符号一起判**：Windows 上 `os.killpg` 与 `os.getpgid` 都不存在
#: （实测两者皆 False）。只判 `killpg` 会让 `_kill_tree` 里的 `os.getpgid` 在
#: 调用点 `AttributeError`——那是同一个坑的第二种形态。
#:
#: 集中成一处常量（而不是在函数里临时判）还有一个用途：用例可以
#: `monkeypatch.setattr(headless, "_POSIX_GROUPS", True)` 把 `killpg` 那一支在
#: Windows 开发机上也测到。两个分支都不能只靠「生产上大概是对的」。
_POSIX_GROUPS: Final[bool] = hasattr(os, "killpg") and hasattr(os, "getpgid")

# ── 命令行 ────────────────────────────────────────────────────

#: 除「可执行文件、预算、UA、URL」之外的全部参数。
#:
#: **里面没有 `--user-agent`，这是有意的**（T01 判据 3）：UA 的唯一来源是
#: `kb/extract/article.py::USER_AGENT`，`render()` 的 `user_agent` 是必填参数。
#: 把 UA 硬编码进常量表会让两份值各自漂移，而漂移的表现是「兜底从没真正生效过、
#: 且没有任何日志能指出这一点」。
#:
#: **也没有 `--virtual-time-budget`**：它是 `render()` 的参数，写进常量会让那个
#: 参数静默失效（设计 §16 第 1 条留了「budget 若不够就提到 15000」的余地，靠的
#: 正是它是参数而不是常量）。
_ARGV_TAIL: Final[tuple[str, ...]] = (
    "--headless=new",
    # proot 用 ptrace，与沙箱的 namespace 冲突。不加时 `--dump-dom` 静默 EXIT=124。
    "--no-sandbox",
    "--disable-gpu",
    # 容器 /dev/shm 实测只有 4KB 级；不关会让渲染大页面时共享内存耗尽而崩。
    "--disable-dev-shm-usage",
    "--disable-software-rasterizer",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    # 关掉 Chromium 自己的后台请求（组件更新、安全浏览名单）。一次渲染多打几十个
    # 无关请求，在按流量计费的移动网络上是净亏。
    "--disable-background-networking",
    f"--user-data-dir={PROFILE_DIR}",
)

#: 开关变量。与 `kb/backup/config.py` 的 `KB_BACKUP_ENABLED` 同一写法、同一缺省
#: 语义、同一组关闭值——「两个环境变量用两套真假判定」是必然漂移的坑。
_ENABLED_ENV: Final[str] = "KB_HEADLESS_ENABLED"
#: 让「chromium 装在别处」不必改代码；也给用例一个造「不存在」的手段。
_BINARY_ENV: Final[str] = "KB_HEADLESS_BIN"
#: 探测顺序。`chromium-browser` 常在 Debian 系上是一个 shell 包装脚本，
#: 多一层 shell 就多一层「`--dump-dom` 参数被吃」的风险，所以放第二位。
_BINARY_NAMES: Final[tuple[str, ...]] = ("chromium", "chromium-browser")
#: 关闭值。缺省（未设 / 空串 / `1`）都是开。
_OFF_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})

#: 连续失败多少次后本进程停用渲染。
_MAX_CONSECUTIVE_FAILURES: Final[int] = 3
#: 熔断后收尸的上界。进程处于不可中断睡眠时 `wait` 也可能超时，那层不死等。
_REAP_SEC: Final[float] = 5.0
#: 遗留 profile 目录所在的父目录。抽成常量是为了让用例能把它指到 `tmp_path`。
_PROFILE_ROOT: Final[str] = "/tmp"


@dataclass(frozen=True)
class RenderResult:
    """一次渲染的结果。`code` 是机器判据，`detail` 是日志用语。

    **两者都不许整句当 `error=`**：`detail` 里只有本文件合成的中文，没有
    Chromium 的 stderr（理由见模块 docstring）。`kb/extract/article.py` 把
    `detail` 拼进固定的前后缀里，那两段前后缀才是分类器认得的形状。
    """

    ok: bool
    html: bytes = b""
    code: str = RENDER_OK
    detail: str = ""
    elapsed_ms: int = 0
    size: int = 0


# ── 进程内状态（探针缓存、熔断、渲染锁）──────────────────────────

_BINARY_CACHE: str | None = None
_PROBED: bool = False
_FAIL_COUNT: int = 0
_DISABLED: bool = False
_LOCK_HELD: bool = False


def _is_executable(path: str) -> bool:
    """路径存在且可执行。`KB_HEADLESS_BIN` 填错时不 fork，走降级。"""
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _probe() -> str | None:
    """按「环境变量 → chromium → chromium-browser」的顺序找可执行文件。"""
    override = os.environ.get(_BINARY_ENV, "").strip()
    if override:
        # 显式指定了路径时**不退回** `shutil.which`：用户说了它在那儿，它不在
        # 就是部署错了。静默退回另一个二进制会让「我明明指定了路径」变成一条
        # 查不出来的谜。
        return override if _is_executable(override) else None
    for name in _BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def binary() -> str | None:
    """返回 chromium 的可执行路径；**本进程只探一次**。

    ## 为什么惰性探 + 缓存

    每次兜底前 `shutil.which` 是一次 `PATH` 全目录 `stat`，微秒级但每条都付，
    不必要。缓存换来的代价是「装了 chromium 但 worker 已经在跑」需要重启 worker
    才生效——接受它，重启是常识动作。

    探不到时记一次 warning，并且**只记一次**（缓存让第二次调用直接返回）：每条
    动态页都记一条「没找到 chromium」等于把同一个部署问题重复 200 次，而用户每次
    都要读一遍。这是部署故障唯一会自己浮出来的地方（`worker.__main__` 启动时也调
    一次 `describe()`，两处共用这份缓存）。
    """
    global _BINARY_CACHE, _PROBED
    if not _PROBED:
        _PROBED = True
        _BINARY_CACHE = _probe()
        if _BINARY_CACHE is None:
            log.warning(
                "无头浏览器兜底已关闭：未找到 chromium。"
                "装法：apt install chromium（约 379 MB）；"
                "或用 KB_HEADLESS_BIN 指向已有路径"
            )
    return _BINARY_CACHE


def describe() -> str:
    """启动日志用的一句话。三种输出之一，见设计 §7.4。

    它让「这台机器到底能不能渲染」变成**一条日志**，而不是一条条内容的失败原因。
    """
    if not enabled():
        return f"关闭（{_ENABLED_ENV}=0）"
    found = binary()
    if found is None:
        return "关闭（未找到 chromium）"
    return found


def enabled() -> bool:
    """`KB_HEADLESS_ENABLED`，**默认开**。

    默认关等于这个需求没做：用户装完 chromium 之后还要再配一个环境变量才生效，
    那不是「默认安全」，是「默认不工作」。成本有上界（单次 5.7–9.7 秒、退出后
    0 残留），且真有问题时最坏形态是「连续 3 次 20 秒后停用」（熔断），不是
    「一直拖」。
    """
    raw = os.environ.get(_ENABLED_ENV, "1").strip().lower()
    return raw not in _OFF_VALUES


def disabled() -> bool:
    """本进程是否已熔断。熔断后**不 fork**，走既有「正文过短」文案。"""
    return _DISABLED


def acquire(*, blocking: bool = False) -> bool:
    """拿渲染锁。同一时刻只允许一个渲染（同进程内共用一个 profile 目录）。

    `blocking=False`（缺省）时拿不到就返回 `False`，调用方**不 fork**、走既有
    文案。用 `False` 而不是等：等一次最长 20 秒，而这一刻拿不到锁说明另一个渲染
    正在跑，这一条晚一条再抓不会更差。

    `blocking=True` 只留给手工排障（本仓库的生产路径不用它）。
    """
    global _LOCK_HELD
    if _LOCK_HELD:
        if not blocking:
            return False
        log.warning("渲染锁被占用，等待前一个渲染结束（blocking=True）")
        # 不引入 threading：worker 单线程串行，等锁只会出现在手工排障。
        for _ in range(int(RENDER_TOTAL_SEC * 10)):
            if not _LOCK_HELD:
                break
            time.sleep(0.1)
        if _LOCK_HELD:
            return False
    _LOCK_HELD = True
    return True


def release() -> None:
    """放渲染锁。**必须与 `acquire()` 成对**（调用方用 `try/finally` 保证）。

    未持有时调用是空操作：这样「用例漏了 release」不会把下一条用例带进沟里。
    """
    global _LOCK_HELD
    _LOCK_HELD = False


def reset_probe() -> None:
    """清可执行文件探测缓存。测试用（也用于「刚装完 chromium」后手工重探）。"""
    global _BINARY_CACHE, _PROBED
    _BINARY_CACHE = None
    _PROBED = False


def reset_breaker() -> None:
    """清熔断状态。测试用。"""
    global _FAIL_COUNT, _DISABLED
    _FAIL_COUNT = 0
    _DISABLED = False


def _record_failure() -> None:
    """记一次「浏览器崩了」。达到阈值就本进程停用，并**只记一次** warning。"""
    global _FAIL_COUNT, _DISABLED
    _FAIL_COUNT += 1
    if _FAIL_COUNT >= _MAX_CONSECUTIVE_FAILURES and not _DISABLED:
        _DISABLED = True
        log.warning(
            "无头浏览器兜底已停用：连续 %d 次渲染失败。"
            "动态页暂时只能走既有降级（正文过短）；重启 worker 可恢复",
            _FAIL_COUNT,
        )


def _record_success() -> None:
    """成功一次即把连续失败计数归零。

    **不归零的话「连续」这个词就是假的**：一天里偶发的两次失败攒够 3 次就把兜底
    永久停用，而它其实一直是好的。
    """
    global _FAIL_COUNT
    _FAIL_COUNT = 0


def failure_detail(
    code: str,
    rc: int = 0,
    *,
    timeout: float = RENDER_TOTAL_SEC,
    size: int = 0,
    max_bytes: int = MAX_DOM_BYTES,
) -> str:
    """把结果码（+退出码 / 大小）翻译成一句中文，**只由本文件的常量拼出来**。

    ## 为什么不允许出现 `Timeout` / `SSL` / `抓取超时`

    `kb/failure.py` 的 `_NET_WORDS` 含这些词。一旦它们出现在 `error=` 的整句里，
    一条「本地浏览器崩了」会被判成 `net`（「网络不通或太慢」），用户去查自己的网。
    这是 M2-10 §3.5 那个 `0 字节` 粘在 `9000000 字节` 上的同一类 bug：让自由文本里
    的巧合决定归类。所以本函数刻意只用中文，且不含任何网络味儿的词。
    """
    if code == RENDER_TIMEOUT:
        return f"渲染超时（{timeout:.0f} 秒）"
    if code == RENDER_EXIT:
        return f"浏览器异常退出（退出码 {rc}）"
    if code == RENDER_EMPTY:
        return "浏览器没吐出任何内容"
    if code == RENDER_TOOLARGE:
        return f"渲染结果 {size} 字节超过 {max_bytes} 字节上限"
    if code == RENDER_UNAVAILABLE:
        return "本机没有可用的无头浏览器"
    if code == RENDER_DISABLED:
        return "无头浏览器兜底已停用"
    return ""


def _elapsed_ms(started: float) -> int:
    """毫秒级耗时。只进日志与 `RenderResult`，不参与任何判定。"""
    return max(0, int((time.monotonic() - started) * 1000))


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """杀掉 `proc` 及其派生的整棵进程树。**永不抛**（进程可能已经自己退了）。

    POSIX：`killpg(getpgid(pid), _SIGKILL)` 打整个进程组。这是**唯一**能砍掉
    Chromium 那 9 个进程的做法——`proc.kill()` 只杀直接子进程，其余 8 个被 init
    收养后继续跑，而它们持有 profile 锁。
    Windows：`proc.kill()` 只杀直接子进程，**派生进程可能残留**。

    ## 为什么 Windows 那一支的残缺可以接受

    1. 生产在 Linux/proot，走的是 `killpg` 那一支，语义完整。
    2. 开发机上的用例全部用假 `Popen`，`proc.kill()` 只是记一笔调用，不涉及真实
       进程树。
    3. 开发机不真跑 chromium（没装）。真跑的是 R1–R9 的真机判据，那台是 Linux。

    ## 为什么 `ProcessLookupError` / `OSError` 必须吞掉

    `killpg` / `kill` 对**已经退出**的进程抛 `ProcessLookupError`。这在本函数里
    是正常情况（超时与自行退出是两个竞态），不是错误。漏了这一层，一个正常的
    「进程刚好自己退了」会让 `render()` 抛异常，外层把它收成
    `取 HTML 异常：ProcessLookupError` → 分类器判 `net`（错类，真实原因是没崩）。
    """
    try:
        if _POSIX_GROUPS:
            # 两个符号由 `_POSIX_GROUPS` 保证存在（它判的就是它们）
            #
            # `unused-ignore` 这一项也是必须的，理由是**两个平台的 typeshed 不同**：
            # Windows 里 `os.killpg` / `os.getpgid` 不存在，这个 ignore 是**用到**
            # 的；Linux 里它们存在，同一行就变成「多余的 ignore」，mypy 以
            # `unused-ignore` 报错。CI 跑 ubuntu、开发机是 Windows，只写
            # `[attr-defined]` 的结果是**本机全绿、CI 永久红**——实测连续 8 次 CI
            # 都卡在这一行，而它后面四步（架构/文档/测试/覆盖率）全部被跳过。
            os.killpg(os.getpgid(proc.pid), _SIGKILL)  # type: ignore[attr-defined, unused-ignore]
        else:  # pragma: no cover - 只在非 POSIX 平台走到（用例会 monkeypatch 到）
            proc.kill()
    except (ProcessLookupError, OSError) as exc:
        # 已经退出 / 权限不足 / 进程组不存在：都当「它已经不在了」
        log.debug("杀渲染进程树失败 pid=%s：%s", proc.pid, exc)


def _discard(path: str) -> None:
    """删临时文件。失败只记 debug——清理失败不该把「渲染失败」变成「渲染函数抛」。"""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as exc:
        log.debug("删除渲染临时文件失败 path=%s：%s", path, exc)


def _pid_alive(pid: int) -> bool:
    """`pid` 还在不在。用 `kill(pid, 0)` 而不是 `pgrep`：不依赖外部命令。

    ## ⚠️ 只在 POSIX 上用 `os.kill(pid, 0)`

    Windows 上 `os.kill` **不是发信号**，它直接走 `TerminateProcess`，而且
    `sig` 参数被当成**退出码**而不是信号编号。三组实测（Windows，Python 3.13.12）：

    ```
    os.kill(无效pid, 0)   -> OSError [WinError 87] errno=22 (EINVAL)，进程没被碰
    os.kill(有效pid, 0)   -> 不抛，进程**仍然活着**（0 不是 TerminateProcess 的有效退出码）
    os.kill(有效pid, 9)   -> 不抛，进程**被杀**，wait() 得到退出码 9（不是 POSIX 的 -9）
    ```

    所以要按 sig 分开说，**不能一句话概括**：

    | 调用 | Windows 上会发生什么 |
    |---|---|
    | `kill(pid, 0)`，pid 无效 | 抛 `EINVAL`。安全，只是"探测"失败 |
    | `kill(pid, 0)`，pid 有效 | **不杀**（本机实测：连调三次 `poll()` 仍是 `None`）。与 POSIX 的「探测」语义碰巧一致 |
    | `kill(pid, 非0)`，pid 有效 | **真的杀掉**，且退出码就是那个数 |

    也就是说 `kill(pid, 0)` 在 Windows 上**恰好安全**，但它安全的原因是
    「0 不是合法退出码」，**不是**「Windows 支持探测」——这是巧合，不是契约。

    ## 那为什么还是在非 POSIX 上一律返回 `True`

    留给 `reap_orphans()` 用的是「这个 pid 还活着吗」。改调 `kill(pid, 0)`
    虽然当下安全，但**语义靠巧合**：CPython 或 Windows 哪天把 0 当成
    `TerminateProcess` 的合法退出码，这行就变成「探测一次杀一个」，
    而它杀的可能是一个正在渲染的 chromium。**一个靠巧合才安全的调用，不该
    出现在这条路径上。**

    保守返回 `True` 的代价是「多留一个临时目录」，误杀的代价是「杀掉正在跑的
    渲染进程」。**永远选可恢复的那一侧。**

    `PermissionError` 说明进程存在但不属于我们——仍算「活着」，同一个理由。
    """
    if pid == os.getpid():
        # 自己一定活着。走到这里说明有别的进程用了同一个 pid——只可能是 pid
        # 回绕，那时保护自己更重要。
        return True
    if not _POSIX_GROUPS:
        # 非 POSIX：不冒「靠巧合才安全」的险（见 docstring）。
        # 保守返回 True → `reap_orphans()` 不删它的目录。
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        # POSIX 的「进程不存在」。这是常态：孤儿进程早就退了。
        return False
    except PermissionError:
        # 存在，但不属于本用户。EPERM 在 Linux 上就是「活着」的证据。
        return True
    except OSError:
        # 其余 errno 一律保守。注意这里**不会**收到 Windows 的 EINVAL——
        # 非 POSIX 在函数开头就 return 了，走不到这一行。
        return True
    return True


def reap_orphans() -> int:
    """清掉**本进程之前**留下的 profile 目录，返回删掉的个数。

    只删 `<PROFILE_DIR_PREFIX><纯数字>` 形态里 pid **不是自己**、且那个 pid
    **已经不存在**的目录。

    ## 为什么不杀孤儿进程

    在 proot 容器里 `pgrep chromium` 可能匹配到**不是本程序起的**进程（用户手动
    跑的常驻那份、或调试时留下的）。用「pid 判存活 + 删目录」两条一起，能达到
    「新渲染不受影响」的目的，而风险只有「删一个不在用的临时目录」。

    **杀进程是不可逆的，删临时目录是可恢复的——永远选可恢复的那一侧。**

    孤儿进程发现自己的 profile 被删会自己退出，而新渲染用新目录（`-<pid>`）不受
    影响——这才是「每进程一个目录」这条改动的全部意义。

    ## 为什么这里是唯一允许 `rmtree` 的地方

    它不在渲染路径上、也不在任何 `try/finally` 里：失败只记一条 debug，不影响任何
    渲染。而渲染路径里 `rmtree` 抛异常会污染 `finally`（见模块 docstring）。

    ## 为什么必须在**启动时**跑，而不是熔断后

    熔断在孤儿场景下会掩盖真因：3 次 `RENDER_EXIT` 之后停用，用户看到的是「渲染
    不工作了」，而真因是「profile 被占」。启动时清一次 + 把那行日志打出来，是这条
    故障唯一的可观测点。
    """
    prefix_name = Path(PROFILE_DIR_PREFIX).name
    try:
        entries = list(Path(_PROFILE_ROOT).glob(f"{prefix_name}*"))
    except OSError as exc:  # pragma: no cover - 目录不存在只可能是极端环境
        log.debug("扫描遗留 profile 目录失败：%s", exc)
        return 0

    cleaned = 0
    for entry in entries:
        suffix = entry.name[len(prefix_name) :]
        # 只认「纯数字」后缀：无后缀的 `/tmp/kb-headless-profile` 是**常驻**那份
        # 配置用的目录（`kb-chromium.conf`），可能正在被用户手动起的浏览器使用。
        # 任何别的形状也不动——这条判据的作用是「宁可不删」。
        if not suffix.isdigit():
            continue
        pid = int(suffix)
        if pid == os.getpid() or _pid_alive(pid):
            continue
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            # 权限 / 符号链接 / 正在被删：都不该让启动失败
            log.debug("删除遗留 profile 目录失败 path=%s：%s", entry, exc)
            continue
        cleaned += 1
    return cleaned


def render(
    url: str,
    *,
    user_agent: str,
    max_bytes: int,
    timeout: float = RENDER_TOTAL_SEC,
    virtual_time_budget_ms: int = VIRTUAL_TIME_BUDGET_MS,
) -> RenderResult:
    """起一次 `chromium --dump-dom`，返回渲染后的 DOM。

    **永不抛 `TimeoutExpired` / `ProcessLookupError`**；`OSError`（含磁盘满）
    **故意上抛**——那条要交调用方判成 `disk`（「清一下回收站」），在本地吞掉
    就只剩一句「渲染失败」，用户会去反复点重试。

    `user_agent` 是**必填**（不是带默认值的可选参数）：这样「谁来提供 UA」在类型上
    只有一个答案（`article.USER_AGENT`），本模块不存在第二份 UA 常量。
    """
    binary_path = binary()
    if binary_path is None:
        # 调用方已经用 `binary()` 挡过一次；这里再挡一次是为了让本模块单独被调用
        # 时（用例、排障脚本）也不会拿 `None` 去拼 argv（会抛 `TypeError`）。
        return RenderResult(
            ok=False, code=RENDER_UNAVAILABLE, detail=failure_detail(RENDER_UNAVAILABLE)
        )

    started = time.monotonic()
    # mkstemp 只给一个不重名的路径，句柄由我们自己 open/close（见模块 docstring）。
    # **它抛 OSError（磁盘满）时原样上抛**：这里还没有文件要清理。
    fd, out_path = tempfile.mkstemp(
        prefix="kb-render-", suffix=".html", dir=_PROFILE_ROOT
    )
    try:
        os.close(fd)  # 不需要这个 fd：Popen 会自己 open(out_path, "wb")
        argv = [
            binary_path,
            *_ARGV_TAIL,
            f"--virtual-time-budget={virtual_time_budget_ms}",
            f"--user-agent={user_agent}",
            "--dump-dom",
            url,  # 必须最后一位：Chromium 把第一个非选项参数当作 URL
        ]
        # 句柄在 Popen 与 wait 期间保持打开
        with open(out_path, "wb") as sink:
            try:
                proc = subprocess.Popen(  # noqa: S603 - argv 全部由本模块构造
                    argv,
                    stdout=sink,  # 落文件而不是 PIPE，见模块 docstring 第 3 条
                    stderr=subprocess.DEVNULL,  # 绝不读 stderr 拼 error=
                    # POSIX 上让子进程成为新进程组组长（`killpg` 才能一刀砍整棵树
                    # 而不连带 worker）；Windows 上 CPython 显式忽略它（形参名是
                    # `unused_start_new_session`），所以不必判平台，照传。
                    start_new_session=True,
                    close_fds=True,
                )
            except FileNotFoundError:
                # 探测之后被人卸了（`apt remove chromium`）。收成 `RENDER_EXIT` +
                # 退出码 -1 而不是上抛：这是「浏览器没了」，语义与「一跑就崩」
                # 同一类，用户该看到的是可重试的失败，不是一条未分类的异常。
                # **只捕 FileNotFoundError**：其余 `OSError`（含磁盘满）必须上抛。
                result = RenderResult(
                    ok=False,
                    code=RENDER_EXIT,
                    detail=failure_detail(RENDER_EXIT, -1),
                    elapsed_ms=_elapsed_ms(started),
                )
                _record_failure()
                log.debug(
                    "浏览器可执行文件不见了 url=%s code=%s elapsed=%dms",
                    url,
                    result.code,
                    result.elapsed_ms,
                )
                return result
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                try:
                    proc.wait(timeout=_REAP_SEC)
                except subprocess.TimeoutExpired:
                    # 进程处于不可中断睡眠。这里**不死等**：外层还有一条链路要往前
                    # 走，残留的僵尸由 init 在 worker 退出时收掉。
                    log.warning(
                        "渲染进程收尸超时 pid=%s（进程可能处于不可中断睡眠）", proc.pid
                    )
                except OSError as exc:
                    log.debug("收尸时 wait 失败：%s", exc)
                result = RenderResult(
                    ok=False,
                    code=RENDER_TIMEOUT,
                    detail=failure_detail(RENDER_TIMEOUT, timeout=timeout),
                    elapsed_ms=_elapsed_ms(started),
                )
                _record_failure()
                log.debug(
                    "渲染超时 url=%s code=%s elapsed=%dms",
                    url,
                    result.code,
                    result.elapsed_ms,
                )
                return result

        # 这句之后 sink 已关闭、字节已落盘，才敢 stat（模块 docstring 第 2 条）
        size = os.path.getsize(out_path)
        elapsed_ms = _elapsed_ms(started)

        if size > max_bytes:
            result = RenderResult(
                ok=False,
                code=RENDER_TOOLARGE,
                detail=failure_detail(RENDER_TOOLARGE, size=size, max_bytes=max_bytes),
                elapsed_ms=elapsed_ms,
                size=size,
            )
            # **不计入熔断**：页面太大是内容属性，不是浏览器坏了（见模块 docstring）
            log.debug(
                "渲染结果超上限 url=%s code=%s size=%d elapsed=%dms",
                url,
                result.code,
                size,
                elapsed_ms,
            )
            return result

        if rc != 0:
            result = RenderResult(
                ok=False,
                code=RENDER_EXIT,
                detail=failure_detail(RENDER_EXIT, rc),
                elapsed_ms=elapsed_ms,
                size=size,
            )
            _record_failure()
            log.debug(
                "浏览器异常退出 url=%s code=%s rc=%d size=%d elapsed=%dms",
                url,
                result.code,
                rc,
                size,
                elapsed_ms,
            )
            return result

        if size == 0:
            result = RenderResult(
                ok=False,
                code=RENDER_EMPTY,
                detail=failure_detail(RENDER_EMPTY),
                elapsed_ms=elapsed_ms,
            )
            _record_failure()
            log.debug(
                "浏览器没吐出内容 url=%s code=%s elapsed=%dms",
                url,
                result.code,
                elapsed_ms,
            )
            return result

        html = Path(out_path).read_bytes()
        _record_success()
        log.debug(
            "渲染成功 url=%s code=%s size=%d elapsed=%dms",
            url,
            RENDER_OK,
            size,
            elapsed_ms,
        )
        return RenderResult(ok=True, html=html, elapsed_ms=elapsed_ms, size=size)
    finally:
        _discard(out_path)
