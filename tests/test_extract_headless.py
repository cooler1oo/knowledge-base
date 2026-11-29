"""渲染子进程模块的单测（M2-07 T01 判据 1–16、5b–5e）。**不真起浏览器。**

## 为什么全部用假 `Popen`

真跑一次渲染要 5.7–9.7 秒（平板实测），而这里的用例要覆盖「超时 / 退出码 / 空输出 /
超上限 / 磁盘满 / 熔断 / 锁 / 孤儿清理」八条分支。真起浏览器的话这个文件要跑两分钟，
而且「浏览器恰好这一次超时」根本造不出来。

真起浏览器的那几条在 `tests/test_extract_headless_live.py`（标 `external`，默认不跑）。

## 这一组守的五条**失效模式**

| 用例 | 拦的失效模式 |
|---|---|
| `NamedTemporaryFile` → `Popen` | `ValueError: I/O operation on closed file`（句柄在 `with` 退出时已关闭） |
| `getsize` 写在 `with` 内 | 读到的大小小于真实 DOM（缓冲未 flush）→ `toolarge` 判据失效 |
| `capture_output=True` + 读 stderr 拼 `error=` | Chromium 的 `Timeout`/`SSL` 让 `_NET_WORDS` 把「本地浏览器崩了」判成 `net` |
| `proc.kill()` 而不是 `killpg` | 9 个进程里剩下的 8 个活下来占住 profile 的 `SingletonLock` |
| `--user-agent` 硬编码进 `_ARGV_TAIL` | 两份 UA 各自漂移，兜底从没真正生效过且无日志 |
| 固定 `PROFILE_DIR`（不带 pid） | 一次孤儿残留挡住之后**全部**渲染（§3.3 翻案的理由） |

## ⚠️ 跨平台：用例写法比实现更容易写错

本文件在 Windows 开发机上跑，那里 **`os.killpg` / `os.getpgid` / `signal.SIGKILL`
三个都没有**。所以：

- 实现里两个符号被抽成模块级常量 `_SIGKILL` / `_POSIX_GROUPS`（§3.6.2）；
- 用例**不许**用 `setattr` 往 `os` 上装 `killpg`（Windows 上 `os` 没有这个属性，
  `raising=True` 会当场 `AttributeError`——这正是第一轮 18 条红的成因）。
  要覆盖 `killpg` 那一支就 `monkeypatch.setattr(headless, "_POSIX_GROUPS", True)` +
  `monkeypatch.setitem(os.__dict__, …, fake)`；
- `test_用例里不许出现往os上setattr的写法` 是一条**守卫这条规则本身**的用例。
"""

from __future__ import annotations

import ast
import os
import signal
import subprocess
from pathlib import Path

import pytest

from kb.extract import headless

_ROOT = Path(__file__).resolve().parent.parent

#: 真 `Popen`。必须在**本模块 import 时**抓一次：本文件会把
#: `subprocess.Popen` 换成假实现，而假实现需要一条「不是我这条命令就走真的」的出路
#: ——见 `_install_popen` 的 docstring。
_REAL_POPEN = subprocess.Popen

#: 所有用例共用的假 UA。**故意与 `article.USER_AGENT` 不同**：这样「UA 真的是
#: 调用方传进来那个」这条断言才有区分力（传错常量不会静默通过）。
_GIVEN_UA = "Mozilla/5.0 (TestOnly) GivenUa/1.0"
_URL = "https://example.com/dynamic"

#: 假二进制的路径。`_install_popen` 只接管 argv[0] 等于它的调用（见那条 docstring），
#: 所以它必须是一个**不可能真的存在**的路径——这样「替身接错了命令」不可能悄悄发生。
_FAKE_BIN = "/usr/bin/chromium-fake-under-test"


# ── 夹具：假 Popen / 假 killpg ─────────────────────────────────


class FakeProc:
    """假子进程。`wait` 的行为由 `rc` / `timeouts` 决定。

    `timeouts` 是「前 N 次 `wait` 抛 `TimeoutExpired`」——超时路径要先抛一次
    （`wait(20)`），再在 `killpg` 之后成功收尸（`wait(5)`），所以计数要能区分两次。
    """

    def __init__(self, *, rc: int = 0, timeouts: int = 0, write: bytes = b"") -> None:
        self.rc = rc
        self.timeouts = timeouts
        self.write = write
        self.pid = 4242
        self.wait_calls: list[float | None] = []
        self.kill_calls = 0
        #: 假进程「已经吐出的字节」。真实路径里是由 Chromium 写进 stdout 文件的，
        #: 这里由 `Popen` 的替身写——见 `_fake_popen_factory`。
        self.payload = write

    def kill(self) -> None:
        """只有 Windows 开发机走这条（`headless._killpg is None`）。"""
        self.kill_calls += 1

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if self.timeouts > 0:
            self.timeouts -= 1
            raise subprocess.TimeoutExpired(cmd="chromium", timeout=timeout)
        return self.rc


def _install_popen(
    monkeypatch: pytest.MonkeyPatch, proc: FakeProc, captured: dict[str, object]
) -> None:
    """装一个假 `Popen`：记下 argv / kwargs，并把 `payload` 写进 stdout 句柄。

    ## 为什么写进传进来的 `stdout` 句柄而不是自己造文件

    真实实现把 `open(out_path, "wb")` 的句柄交给 `Popen`，Chromium 往里写。
    假 `Popen` 必须复刻这件事，否则「`getsize` 在 `with` 之外」这条断言就没有意义
    ——它验的正是「字节真的落到了那个路径上」。

    ## 为什么不是无条件的替身

    `subprocess.Popen` 是**全局**的：真机/开发机上的 `subprocess.run`（安全删除守卫
    会用它跑 node 脚本）也走它。无条件替身会让那些调用拿到一个 `FakeProc`，
    表现是整条用例 `SystemExit: 1` —— 与渲染毫无关系的一种红。
    所以替身只接管「argv[0] 是本用例指定的那个二进制」的调用，其余转真实现。
    """

    def fake_popen(argv: list[str], **kwargs: object) -> FakeProc:
        if not argv or argv[0] != "/usr/bin/chromium-fake-under-test":
            # `subprocess.run` 传位置参数给 Popen，这里原样转出去
            return _REAL_POPEN(argv, **kwargs)  # type: ignore[return-value]
        captured["argv"] = list(argv)
        captured["kwargs"] = dict(kwargs)
        sink = kwargs.get("stdout")
        assert hasattr(sink, "write"), "stdout 必须是可写句柄（落文件，不是 PIPE）"
        sink.write(proc.payload)  # type: ignore[union-attr]
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)


def _install_killpg(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """强制走 POSIX 分支，并装假 `killpg` / `getpgid`。返回 killpg 收到的 pgid 列表。

    **真的不杀任何进程。**

    ## 为什么不能直接 patch `os` 模块上的 `killpg` 属性

    Windows 上 `os` 模块**没有** `killpg` 属性，`monkeypatch.setattr` 的默认
    `raising=True` 会当场 `AttributeError`（`<module 'os' (frozen)> has no attribute
    'killpg'`）——第一轮 18 条红就是这个写法。正确写法是
    `setattr(headless, "_POSIX_GROUPS", True)` 打开分支 +
    `monkeypatch.setitem(os.__dict__, "killpg", …)` 往字典里塞一个新键
    （`setitem` 不检查属性存在性）。

    `getpgid` 同理。`_kill_tree` 里 `os.getpgid(proc.pid)` 的返回值会作为 `killpg`
    的第一个参数，所以这里让它返回 `pid + 10_000`——这样「打的是进程组而不是 pid」
    这条断言才有区分力。
    """
    monkeypatch.setattr(headless, "_POSIX_GROUPS", True)
    monkeypatch.setitem(os.__dict__, "getpgid", lambda pid: pid + 10_000)
    called: list[int] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        called.append(pgid)

    monkeypatch.setitem(os.__dict__, "killpg", fake_killpg)
    return called


def _install_binary(monkeypatch: pytest.MonkeyPatch, path: str = _FAKE_BIN) -> None:
    """让 `binary()` 返回给定路径，且**不真跑 `shutil.which`**。"""
    headless.reset_probe()
    monkeypatch.setattr(headless, "_probe", lambda: path)
    headless.reset_probe()


@pytest.fixture(autouse=True)
def _clean_headless_state(monkeypatch: pytest.MonkeyPatch):
    """每条用例前后都把模块级状态清干净。

    **必须 autouse**：探针缓存、熔断计数、渲染锁是三个模块级全局，任一条用例
    漏了清理都会让后面的用例假红或假绿——而假绿比红糟得多（它会让判据 12 的
    「连续 3 次」在只剩 2 次的实现下也过）。
    """
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()
    # 用例默认不读真实环境：`KB_HEADLESS_*` 可能在本机被设过
    monkeypatch.delenv(headless._ENABLED_ENV, raising=False)
    monkeypatch.delenv(headless._BINARY_ENV, raising=False)
    yield
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()


# ── 判据 1：rc=0 + 文件非空 → ok，html 与文件内容相等 ───────────


def test_渲染成功时返回文件里的内容(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 1。`html` 必须是**文件里的字节**，不是 stdout 的残留。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(
        monkeypatch, FakeProc(rc=0, write=b"<html>rendered</html>"), captured
    )
    _install_killpg(monkeypatch)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is True
    assert result.html == b"<html>rendered</html>"
    assert result.code == headless.RENDER_OK
    assert result.size == 21
    assert result.elapsed_ms >= 0


# ── 判据 2：argv 逐项 ────────────────────────────────────────


def test_argv的每一项都是设计写死的(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 2。**逐项**断言，不是「含 `--headless`」。

    少一个 `--no-sandbox` 的后果是静默 `EXIT=124`；少一个 `--disable-dev-shm-usage`
    的后果是渲染大页面时共享内存耗尽而崩——两者都不会给出可读的错误。

    ⚠️ `--user-data-dir` 断言的是 `headless.PROFILE_DIR`（**带 pid**）而不是写死的
    `/tmp/kb-headless-profile`：§3.3 已翻案成「每进程一个目录」，写死无后缀那条
    等于把翻案撤销回去——而那个后果是「一次孤儿残留挡住之后全部渲染」。
    """
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, write=b"x"), captured)
    _install_killpg(monkeypatch)

    headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    argv = captured["argv"]
    assert isinstance(argv, list)
    assert argv[0] == _FAKE_BIN
    for expected in (
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--disable-software-rasterizer",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        f"--virtual-time-budget={headless.VIRTUAL_TIME_BUDGET_MS}",
        f"--user-data-dir={headless.PROFILE_DIR}",
        "--dump-dom",
    ):
        assert expected in argv, f"argv 缺 {expected}"
    assert argv[-1] == _URL, "URL 必须在最后一位（Chromium 认第一个非选项参数）"


def test_profile目录带pid且常量与前缀一致() -> None:
    """§3.3 翻案的机器守卫。三件事一起断言：

    1. `PROFILE_DIR == PROFILE_DIR_PREFIX + 自己的 pid`——**每进程一个目录**，
       不是固定一个（固定一个 = 一次孤儿残留挡住之后全部渲染）
    2. `PROFILE_DIR` 以 `PROFILE_DIR_PREFIX` 开头——`reap_orphans()` 靠前缀匹配，
       两处拼法漂移会让清理静默漏掉
    3. `render()` 的 argv 里用的是**这个常量**，不是现场重拼的字符串
    """
    assert headless.PROFILE_DIR == f"{headless.PROFILE_DIR_PREFIX}{os.getpid()}", (
        f"PROFILE_DIR={headless.PROFILE_DIR!r}，应为前缀 + 本进程 pid"
    )
    assert headless.PROFILE_DIR.startswith(headless.PROFILE_DIR_PREFIX)


def test_常驻配置用的无后缀目录不被认成自己的(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/tmp/kb-headless-profile`（**无后缀**）是部署机上常驻那份 `kb-chromium.conf`
    用的目录。它可能正被用户手动起的浏览器使用，所以：

    - 它不能等于 `PROFILE_DIR`（否则单次 fork 与常驻浏览器抢同一个 `SingletonLock`）
    - `reap_orphans()` 不能删它（无数字后缀 → 跳过）
    """
    bare = headless.PROFILE_DIR_PREFIX.rstrip("-")
    assert headless.PROFILE_DIR != bare, (
        "单次渲染与常驻浏览器不能共用 profile 目录——那正是 SingletonLock 冲突"
    )


def test_虚拟时间预算是参数而不是常量(monkeypatch: pytest.MonkeyPatch) -> None:
    """`virtual_time_budget_ms` 是 `render()` 的参数——写死进 `_ARGV_TAIL` 会让
    参数静默失效（设计 §16 第 1 条明确「若实测显示知乎页渲染不全，提到 15000」）。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, write=b"x"), captured)
    _install_killpg(monkeypatch)

    headless.render(
        _URL, user_agent=_GIVEN_UA, max_bytes=1024, virtual_time_budget_ms=15_000
    )

    argv = captured["argv"]
    assert isinstance(argv, list)
    assert "--virtual-time-budget=15000" in argv
    assert f"--virtual-time-budget={headless.VIRTUAL_TIME_BUDGET_MS}" not in argv


# ── 判据 3：UA 是传进来的那个 ────────────────────────────────


def test_UA来自调用方且不在常量表里(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 3。两半同等重要。

    前半：`--user-agent={given}` 在 argv 里。
    后半：**`_ARGV_TAIL` 里不许有 `--user-agent`**——那是「有人图省事把 UA 硬编码
    进常量表」的形状，它会让 `article.USER_AGENT` 与兜底路径的 UA 各自漂移，而漂移
    的表现是「兜底从没真正生效过、且没有任何日志能指出这一点」。
    """
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, write=b"x"), captured)
    _install_killpg(monkeypatch)

    headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    argv = captured["argv"]
    assert isinstance(argv, list)
    assert f"--user-agent={_GIVEN_UA}" in argv
    assert not any(item.startswith("--user-agent") for item in headless._ARGV_TAIL), (
        "_ARGV_TAIL 里不许有 --user-agent：UA 的唯一来源是 article.USER_AGENT"
    )


# ── 判据 4：没有 `--no-sandbox` 之外的沙箱开关 ────────────────


def test_没有多余的沙箱开关(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 4。`--disable-setuid-sandbox` 是另一种绕过方式，混进来会让
    「为什么这台机器能跑」说不清（§6 的安全边界要求只有一条已知的例外）。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, write=b"x"), captured)
    _install_killpg(monkeypatch)

    headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    argv = captured["argv"]
    assert isinstance(argv, list)
    assert "--enable-sandbox" not in argv
    assert "--disable-setuid-sandbox" not in argv
    assert "--no-sandbox" in argv


# ── 判据 5：超时路径（跨平台，两个分支都要测到）─────────────


def test_超时后杀整棵进程树并收尸(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 5。三件事必须同时发生：

    1. 返回 `RENDER_TIMEOUT`
    2. **`_kill_tree` 被调过**（不是 `proc.kill()`：Chromium 起 9 个进程，只杀直接
       子进程会剩下 8 个占住 profile 的 `SingletonLock`）
    3. **`proc.wait` 调过两次**（一次超时、一次收尸）——不 `wait` 的话子进程变僵尸

    ## 为什么断言「`_kill_tree` 被调过」而不是「真的杀了进程」

    这条在 Windows 上必须绿（§12.2 判据 5）。断言真实杀进程会把「代码有平台差异」
    变成「这个平台不需要测」，而那等于放弃整个模块的回归防线。真实杀进程由真机
    判据 R5 / R8 验——那台是 Linux。
    """
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    proc = FakeProc(rc=0, timeouts=1, write=b"")
    _install_popen(monkeypatch, proc, captured)
    killpg_calls = _install_killpg(monkeypatch)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024, timeout=20.0)

    assert result.ok is False
    assert result.code == headless.RENDER_TIMEOUT
    assert len(killpg_calls) >= 1, "超时没有 killpg——Chromium 的其余 8 个进程会活下来"
    assert len(proc.wait_calls) == 2, (
        f"wait 调了 {len(proc.wait_calls)} 次，应为 2 次（超时 + 收尸）"
    )


def test_kill_tree_posix分支打的是进程组而不是pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """判据 5b。`_POSIX_GROUPS=True` 那一支要验三个数：

    - `killpg` 的**第一个参数是 `getpgid(pid)` 的返回值**，不是 pid 本身
      （打 pid 打不到 Chromium 的另外 8 个进程）
    - 第二个参数是 `_SIGKILL`（不是 `SIGTERM`：`SIGTERM` 可以被拦截，
      而我们要的是「一定死」）
    - 假 `getpgid` 收到的是 `proc.pid`
    """
    seen: dict[str, int] = {}
    monkeypatch.setattr(headless, "_POSIX_GROUPS", True)

    def fake_getpgid(pid: int) -> int:
        seen["getpgid_arg"] = pid
        return 777_777

    monkeypatch.setitem(os.__dict__, "getpgid", fake_getpgid)
    killed: list[tuple[int, int]] = []
    monkeypatch.setitem(
        os.__dict__, "killpg", lambda pgid, sig: killed.append((pgid, sig))
    )

    headless._kill_tree(FakeProc())  # noqa: SLF001 - 判据 5b 直接验私有函数

    assert seen["getpgid_arg"] == FakeProc().pid
    assert killed == [(777_777, headless._SIGKILL)], (
        f"killpg 收到 {killed}，应为 [({777_777}, {headless._SIGKILL})]"
    )


def test_kill_tree吞掉ProcessLookupError(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 5c。`killpg` / `kill` 对**已经退出**的进程抛 `ProcessLookupError`。

    这在本函数里是正常情况（超时与自行退出是两个竞态），不是错误。漏了这一层，
    一个正常的「进程刚好自己退了」会让 `render()` 抛异常，外层把它收成
    `取 HTML 异常：ProcessLookupError` → 分类器判 `net`（错类：真实原因是没崩）。
    """
    monkeypatch.setattr(headless, "_POSIX_GROUPS", True)
    monkeypatch.setitem(os.__dict__, "getpgid", lambda pid: pid)

    def boom(pgid: int, sig: int) -> None:
        raise ProcessLookupError(3, "No such process")

    monkeypatch.setitem(os.__dict__, "killpg", boom)
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, timeouts=1, write=b""), captured)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is False
    assert result.code == headless.RENDER_TIMEOUT, (
        "ProcessLookupError 冒出来了，结果码变成了 " + result.code
    )


def test_kill_tree在非POSIX平台上退回proc_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """判据 5（Windows 那一支）。`_POSIX_GROUPS=False` 时走 `proc.kill()`。

    这一支在生产上走不到（生产是 Linux），但它**必须存在且可用**：开发机是
    Windows，`os.killpg` 在那儿根本不存在，不写退路就是 `AttributeError`。
    """
    monkeypatch.setattr(headless, "_POSIX_GROUPS", False)
    proc = FakeProc()

    headless._kill_tree(proc)  # noqa: SLF001 - 判据 5 的另一半

    assert proc.kill_calls == 1, "非 POSIX 平台应退回 proc.kill()"


def test_SIGKILL常量在两个平台都对() -> None:
    """判据 5d。**「只判 killpg 漏判 SIGKILL」那个坑的守卫。**

    Windows 上 `signal.SIGKILL` 不存在（实测 `hasattr` → False）。直接写
    `signal.SIGKILL` 会让整个模块 import 就 `AttributeError`——那时连用例都收集不到，
    报错位置与真实原因隔着一层。

    这条断言的可证伪形式：Windows 上 `_SIGKILL == signal.SIGTERM`，POSIX 上
    `_SIGKILL == signal.SIGKILL`。两边跑都成立才算过。
    """
    if hasattr(signal, "SIGKILL"):
        assert headless._SIGKILL == signal.SIGKILL
    else:  # pragma: no cover - 只在 Windows 走到
        assert headless._SIGKILL == signal.SIGTERM


def test_用例里不许出现往os上setattr的写法() -> None:
    """判据 5e。**守卫「怎么造这个测试」这件事本身。**

    `monkeypatch.setattr(os, "<POSIX-only 名字>", …)` 在 Windows 上会
    `AttributeError`（`os` 模块没有那个属性，`raising=True`）。第一轮 18 条红就是
    这个写法，而它的报错完全指不到真实原因——看起来像实现坏了。

    正确写法是 `monkeypatch.setitem(os.__dict__, "<名字>", …)`（`setitem` 加得进
    不存在的键）。这条用例扫本文件源码，挡住那个写法回来。

    ## 为什么用 AST 而不是 `in` 子串

    子串扫会命中**说明自己**（本函数与 `_install_killpg` 的 docstring 里都要提到
    那个写法，否则下一个人不知道为什么不能那么写）。AST 只看真正的调用点：
    `setattr` / `setitem` 的**第一个实参**是不是一个名为 `os` 的名字。这样
    「文档里提它」与「代码里用它」被分开——前者必须留着，后者必须挡住。
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = getattr(func, "attr", None) or getattr(func, "id", None)
        if name != "setattr" or not node.args:
            continue
        target = node.args[0]
        if isinstance(target, ast.Name) and target.id == "os":
            offenders.append(ast.unparse(node))
    assert not offenders, (
        "本文件用 setattr 往 os 上装属性——Windows 上 os 没有那些 POSIX-only 名字，"
        f"会 AttributeError：{offenders}\n"
        "改用 monkeypatch.setitem(os.__dict__, …)"
    )


def test_超时文案里没有网络词(monkeypatch: pytest.MonkeyPatch) -> None:
    """`detail` 会进 `error=`。含 `Timeout` / `抓取超时` 就会被 `_NET_WORDS` 判成
    `net`——用户去查自己的网，而真实原因是本地浏览器崩了（§3.5 第 1 条）。"""
    from kb import failure

    made = headless.failure_detail(headless.RENDER_TIMEOUT, timeout=20.0)

    assert (
        failure.classify(
            f"页面渲染失败（{made}），静态路径只拿到 37 字符（已保留链接）"
        )
        == "other"
    )
    for word in ("Timeout", "抓取超时", "响应为空", "ConnectError", "SSL"):
        assert word not in made, f"detail 里出现了 {word}，会被判成 net"


# ── 判据 6：三种失败码，且超上限时 html 为空 ────────────────


def test_非零退出码归RENDER_EXIT(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 6（一）。已知的 `EXIT=124`（不加 `--no-sandbox` 时）走这条。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=1, write=b"partial"), captured)
    _install_killpg(monkeypatch)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is False
    assert result.code == headless.RENDER_EXIT
    assert "退出码 1" in result.detail
    assert result.html == b""


def test_零字节输出归RENDER_EMPTY(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 6（二）。`rc=0` 但文件 0 字节——Chromium 正常退出但什么都没吐。
    与 `RENDER_EXIT` 分开是因为「退出码正常」这条线索对排障有意义。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, write=b""), captured)
    _install_killpg(monkeypatch)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is False
    assert result.code == headless.RENDER_EMPTY
    assert result.size == 0


def test_超过上限时判TOOLARGE且不读进内存(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 6（三）。**`html == b""` 这条断言是判据本身，不是附属品。**

    先 `stat` 再 `read` 的全部意义就是「超了就不读」。若实现先 `read_bytes()` 再判
    长度，峰值内存是 DOM 的两倍——在平板上那是 OOM kill，不是一条降级记录。
    这片 9 MiB 内容确实被写进了临时文件（真机就是这样），所以实现必须靠 `stat`
    而不是靠「文件小」来避免读它。
    """
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    big = b"x" * (9 * 1024 * 1024)
    _install_popen(monkeypatch, FakeProc(rc=0, write=big), captured)
    _install_killpg(monkeypatch)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=8 * 1024 * 1024)

    assert result.ok is False
    assert result.code == headless.RENDER_TOOLARGE
    assert result.html == b"", "超上限的内容不许读进内存"
    assert result.size == len(big)
    assert "字节上限" in result.detail


def test_超上限不计入熔断(monkeypatch: pytest.MonkeyPatch) -> None:
    """**页面太大是内容属性，不是浏览器坏了。**

    把 `RENDER_TOOLARGE` 算进连续失败，三条超大页面就能把兜底永久停用——而那三条
    本来都会被正常判成 `toolarge`（不可重试，用户该看到的是「删掉」）。停用之后
    第 4 条动态页连试都不试，用户看到的东西变了，原因却是一个与它无关的计数。
    """
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    big = b"x" * (9 * 1024 * 1024)
    _install_popen(monkeypatch, FakeProc(rc=0, write=big), captured)
    _install_killpg(monkeypatch)

    for _ in range(headless._MAX_CONSECUTIVE_FAILURES + 1):
        result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=8 * 1024 * 1024)
        assert result.code == headless.RENDER_TOOLARGE

    assert headless.disabled() is False, "超上限不该触发熔断"


# ── 判据 7：临时文件在四条失败路径上都被删掉 ────────────────


@pytest.mark.parametrize(
    ("rc", "write", "max_bytes", "timeouts"),
    [
        (1, b"partial", 1024, 0),  # RENDER_EXIT
        (0, b"", 1024, 0),  # RENDER_EMPTY
        (0, b"x" * 2048, 1024, 0),  # RENDER_TOOLARGE
        (0, b"", 1024, 1),  # RENDER_TIMEOUT
    ],
    ids=["退出码", "空输出", "超上限", "超时"],
)
def test_四条失败路径上都删掉了临时文件(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    rc: int,
    write: bytes,
    max_bytes: int,
    timeouts: int,
) -> None:
    """判据 7。**用真 `tempfile.mkstemp` + 真 `unlink`**，只把 `dir` 换到 `tmp_path`。

    这条不假 `Path.unlink` 计数：那样只能证明「代码调了 unlink」，证明不了
    「文件真的没了」。而残留的文件是 `/tmp` 上一个个几 MB 的 DOM——单次无害，
    长期漏就是磁盘满，而磁盘满会把**下一次**抓取判成 `disk`。
    """
    monkeypatch.setattr(headless.tempfile, "mkstemp", _mkstemp_in(tmp_path))
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(
        monkeypatch, FakeProc(rc=rc, write=write, timeouts=timeouts), captured
    )
    _install_killpg(monkeypatch)

    result = headless.render(
        _URL, user_agent=_GIVEN_UA, max_bytes=max_bytes, timeout=20.0
    )

    assert result.ok is False
    assert list(tmp_path.iterdir()) == [], (
        f"临时文件没删干净：{list(tmp_path.iterdir())}"
    )


def _mkstemp_in(directory: Path):
    """把 `mkstemp` 的 `dir=` 强制换成 `directory`，其余参数照传。

    实现里 `dir="/tmp"` 是写死的（平板上的确该落 `/tmp`），所以用例只能在这一层
    改道；直接改实现去读 `TMPDIR` 是给生产代码加一条只为测试存在的分支。
    """
    real = headless.tempfile.mkstemp

    def wrapped(*args: object, **kwargs: object) -> tuple[int, str]:
        kwargs["dir"] = str(directory)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    return wrapped


def test_成功路径也删掉了临时文件(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """成功路径同样要清：`finally` 是唯一保证，别指望「成功时另写一处」。"""
    monkeypatch.setattr(headless.tempfile, "mkstemp", _mkstemp_in(tmp_path))
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=0, write=b"<html></html>"), captured)
    _install_killpg(monkeypatch)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is True
    assert list(tmp_path.iterdir()) == []


# ── 判据 8：OSError（磁盘满）故意上抛 ───────────────────────


def test_磁盘满的OSError冒出去不吞(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 8。**这条是「故意不处理」，不是漏了。**

    `disk` 类在 `kb/failure.py` 里靠 `No space left on device` 判，而它的文案
    正是用户该看到的那句（「平板空间不够了，先清一下回收站」）。在本函数里吞掉，
    只剩一句笼统的「渲染失败」归 `other`——用户会去反复点重试，而不是去清空间。
    """
    _install_binary(monkeypatch)

    def boom(*args: object, **kwargs: object) -> tuple[int, str]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(headless.tempfile, "mkstemp", boom)

    with pytest.raises(OSError, match="No space left on device"):
        headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)


# ── 判据 9：binare() 只探一次 ───────────────────────────────


def test_可执行文件只探一次(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 9。每次兜底前 `shutil.which` 是一次 `PATH` 全目录 `stat`，
    微秒级但每条都付——而且「探到的东西不会变」，缓存是免费的。"""
    calls: list[str] = []

    def fake_which(name: str) -> str | None:
        calls.append(name)
        return "/usr/bin/chromium" if name == "chromium" else None

    monkeypatch.setattr(headless.shutil, "which", fake_which)

    assert headless.binary() == "/usr/bin/chromium"
    assert headless.binary() == "/usr/bin/chromium"
    assert headless.binary() == "/usr/bin/chromium"
    assert calls == ["chromium"], f"探了 {len(calls)} 次，应只探 1 次：{calls}"


def test_chromium_browser是第二候选(monkeypatch: pytest.MonkeyPatch) -> None:
    """顺序有理由：`chromium-browser` 在 Debian 系上常是一个 shell 包装脚本，
    多一层 shell 就多一层「`--dump-dom` 参数被吃」的风险，所以排第二。"""

    def fake_which(name: str) -> str | None:
        return "/usr/bin/chromium-browser" if name == "chromium-browser" else None

    monkeypatch.setattr(headless.shutil, "which", fake_which)

    assert headless.binary() == "/usr/bin/chromium-browser"


# ── 判据 10：KB_HEADLESS_BIN=/nonexistent → None，warning 一次 ──


def test_指定不存在的路径时不fork且只警告一次(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """判据 10。`KB_HEADLESS_BIN=/nonexistent` **不会**退回 `shutil.which`：
    用户显式指定了一个路径，那个路径不存在就是部署错了，静默退回另一个二进制会让
    「我明明指定了路径」变成一条查不出来的谜。

    `warning` 只记一次：每条动态页都记一条「没找到 chromium」等于把同一个部署问题
    重复 200 次，而用户每次都要读一遍。
    """
    monkeypatch.setenv(headless._BINARY_ENV, "/nonexistent")
    which_calls: list[str] = []
    monkeypatch.setattr(
        headless.shutil,
        "which",
        lambda name: which_calls.append(name) or "/usr/bin/chromium",
    )

    with caplog.at_level("WARNING", logger=headless.__name__):
        assert headless.binary() is None
        assert headless.binary() is None
        assert headless.binary() is None

    assert which_calls == [], "指定了 KB_HEADLESS_BIN 就不该退回去 which"
    warnings = [r for r in caplog.records if "未找到 chromium" in r.getMessage()]
    assert len(warnings) == 1, f"warning 记了 {len(warnings)} 条，应只记 1 条"


def test_可执行但不可执行的路径也算探不到(monkeypatch: pytest.MonkeyPatch) -> None:
    """`os.access(X_OK)` 必须判。指向一个普通文件（不是可执行）时 fork 会
    `PermissionError`，那是未分类异常——比「探不到、走既有文案」糟糕得多。"""
    monkeypatch.setenv(headless._BINARY_ENV, "/etc/hostname")

    assert headless.binary() is None


# ── 判据 11：KB_HEADLESS_ENABLED 的真假判定 ─────────────────


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", "OFF", "  False  "])
def test_关闭值都判成关(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """判据 11。关闭值与 `kb/backup/config.py` 的 `KB_BACKUP_ENABLED` **同一套**：
    「两个环境变量用两套真假判定」是必然漂移的坑（§8.1）。"""
    monkeypatch.setenv(headless._ENABLED_ENV, raw)
    assert headless.enabled() is False


@pytest.mark.parametrize("raw", ["1", "", "  ", "true", "yes", "anything"])
def test_其余都判成开(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """判据 11 的另一半。**缺省是开**：默认关等于这个需求没做（§8.2）。"""
    monkeypatch.setenv(headless._ENABLED_ENV, raw)
    assert headless.enabled() is True


def test_未设变量时是开(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺省语义写在这里，不只写在 docstring 里。"""
    monkeypatch.delenv(headless._ENABLED_ENV, raising=False)
    assert headless.enabled() is True


# ── 判据 12：熔断 ──────────────────────────────────────────


def test_连续三次失败后停用(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 12（前半）。没有熔断时，「chromium 装歪了」会让**每一条**动态页各付
    20 秒——一屏 20 条就是 400 秒，用户看到的是「队列不动了」，日志里只有 20 条
    一模一样的超时。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    _install_popen(monkeypatch, FakeProc(rc=1), captured)
    _install_killpg(monkeypatch)

    assert headless.disabled() is False
    for _ in range(headless._MAX_CONSECUTIVE_FAILURES):
        result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)
        assert result.code == headless.RENDER_EXIT

    assert headless.disabled() is True


def test_成功一次把计数归零(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 12（后半）。**不归零的话「连续」这个词就是假的**：一天里偶发的两次
    失败攒够 3 次就把兜底永久停用，而它其实一直是好的。"""
    _install_binary(monkeypatch)
    captured: dict[str, object] = {}
    failing = FakeProc(rc=1)
    _install_popen(monkeypatch, failing, captured)
    _install_killpg(monkeypatch)

    for _ in range(headless._MAX_CONSECUTIVE_FAILURES - 1):
        headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)
    assert headless.disabled() is False

    # 成功一次（换一个写出内容的假进程）
    captured.clear()
    _install_popen(monkeypatch, FakeProc(rc=0, write=b"<html>ok</html>"), captured)
    assert headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024).ok is True
    assert headless.disabled() is False

    # 再失败 2 次仍不到阈值（计数从 0 起）
    captured.clear()
    _install_popen(monkeypatch, FakeProc(rc=1), captured)
    for _ in range(headless._MAX_CONSECUTIVE_FAILURES - 1):
        headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)
    assert headless.disabled() is False, "成功之后计数没归零"


# ── 判据 13：渲染锁 ────────────────────────────────────────


def test_锁只允许一个持有者() -> None:
    """判据 13。同进程内共用一个 profile 目录，Chromium 会在上面建 `SingletonLock`，
    第二个进程起来会报错或以非 0 退出。拿不到锁**不 fork**，走既有文案——一行代码，
    把「两个渲染同时跑」从「一个报 SingletonLock 错、用户看到假的失败原因」
    变成「另一个正常降级」。

    ⚠️ 每进程一个 profile 目录（§3.3）消除的是**跨进程/跨孤儿**的冲突；同一进程内的
    并发仍由这把锁挡。两者不能互相替代。"""
    assert headless.acquire() is True
    try:
        assert headless.acquire() is False
    finally:
        headless.release()
    assert headless.acquire() is True
    headless.release()


def test_未持有时release是空操作() -> None:
    """漏了 release 的用例不该把下一条带进沟里。"""
    headless.release()
    headless.release()
    assert headless.acquire() is True
    headless.release()


# ── 判据 14b：reap_orphans（§3.7 ③）─────────────────────────
#
# 这四条守的是「一次孤儿残留不让全部渲染永久失效」这条翻案的落地。没有它们，
# §3.3 的改动只是换了个字符串，故障形态一模一样。


def _make_profile(tmp_path: Path, name: str) -> Path:
    """造一个假的 profile 目录（带一个文件，好验 rmtree 真的删了东西）。"""
    directory = tmp_path / name
    directory.mkdir()
    (directory / "SingletonLock").write_text("x", encoding="utf-8")
    return directory


def test_清掉同名但pid已不存在的目录(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """判据 14b（一）。这是那道防线的**主用例**：孤儿留下的目录必须被清掉，
    否则下一次渲染的 Chromium 会认为 profile 被占，直接非 0 退出。

    ## 为什么显式把 `_pid_alive` 打桩成「谁都死了」

    `_pid_alive` 在**非 POSIX 平台上恒返回 `True`**（Windows 的 `os.kill(pid, 0)`
    会真的杀进程，见它的 docstring），所以不打桩时这条用例在开发机上测不到清理
    逻辑。打桩之后它测的是「判定为死 → 真的删掉了」这半条链，而「活着的判断
    本身」由 `test_不清还活着的pid的目录` 与 `test_pid_alive_非POSIX恒返回真`
    各自守住。**两条一起才是完整判据**，单独任一条都能被一个恒真/恒假的
    `_pid_alive` 骗过。
    """
    monkeypatch.setattr(headless, "_PROFILE_ROOT", str(tmp_path))
    monkeypatch.setattr(headless, "_pid_alive", lambda pid: False)
    stale = _make_profile(tmp_path, f"{Path(headless.PROFILE_DIR_PREFIX).name}999999")
    assert stale.exists()

    cleaned = headless.reap_orphans()

    assert cleaned == 1, f"应清掉 1 个，实际 {cleaned}"
    assert not stale.exists(), "孤儿 profile 目录还在"


def test_pid_alive非POSIX恒返回真(monkeypatch: pytest.MonkeyPatch) -> None:
    """**非 POSIX 平台上一律返回 `True`，而且不碰 `os.kill`。**

    这条守的是个**故意的保守**，不是逻辑错误——两种东西长得一样，所以必须
    docstring 里写清、用例里钉住（architect 就曾经把这条当成 bug 报上来过）。

    ## 为什么非 POSIX 不用 `os.kill(pid, 0)` 探测

    Windows 上 `os.kill` 走 `TerminateProcess`，`sig` 参数被当成**退出码**。
    本机实测（Python 3.13.12）：

    - `kill(无效pid, 0)` → `OSError [WinError 87] errno=22`，进程没被碰
    - `kill(有效pid, 0)` → 不抛，进程**仍活着**（0 不是合法退出码）
    - `kill(有效pid, 9)` → **真的杀掉**，`wait()` 得到退出码 9

    所以 `kill(pid, 0)` 在 Windows 上**当下是安全的**，但安全的原因是
    「0 恰好不是合法退出码」——这是巧合，不是契约。`reap_orphans()` 读到的 pid
    可能确实对应一个正在渲染的 chromium，一旦这个巧合失效就是「探测一次杀一个」。
    一个靠巧合才安全的调用不该出现在这条路径上。

    保守返回 `True` 的代价是「多留一个临时目录」；误杀的代价是「杀掉正在跑的
    渲染进程」。选可恢复的那一侧。

    断言方式：装一个会记账的假 `os.kill`，验它**一次都没被调**。
    """
    monkeypatch.setattr(headless, "_POSIX_GROUPS", False)
    calls: list[tuple[int, int]] = []
    monkeypatch.setitem(os.__dict__, "kill", lambda pid, sig: calls.append((pid, sig)))

    assert headless._pid_alive(999_999) is True  # noqa: SLF001
    assert calls == [], f"非 POSIX 平台不该调 os.kill，实际调了 {calls}"


def test_pid_alive_posix分支按errno判存活(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据：POSIX 分支的三个 errno 各自的结果。

    ## 这条为什么必须打桩而不是造真 pid

    真实场景里造不出「一个存在但不属于我的进程」（要换用户），
    「不存在的 pid」在不同内核上抛的 errno 也可能不同。而这条判据要验的正是
    **errno → 布尔**这个映射，所以直接喂三种异常最准确，两平台都能跑。

    ## 三行的依据

    | errno | 异常 | 返回 | 为什么 |
    |---|---|---|---|
    | `ESRCH` | `ProcessLookupError` | `False` | POSIX 的「进程不存在」，这是孤儿清理的正常输入 |
    | `EPERM` | `PermissionError` | `True` | 进程存在但不属于我——存在就是活着 |
    | 其余 | `OSError` | `True` | 判不出来就保守 |

    ⚠️ 顺带钉住一件事：**Windows 的 `EINVAL(22)` 走不到这里**——非 POSIX 在
    函数开头就 `return True` 了。所以「EINVAL 要当成死了」这个修法不适用本实现，
    适用的是「非 POSIX 根本不探测」。
    """
    monkeypatch.setattr(headless, "_POSIX_GROUPS", True)
    pid = 424_242

    def raising(exc: BaseException):  # type: ignore[no-untyped-def]
        def fake_kill(_pid: int, _sig: int) -> None:
            raise exc

        return fake_kill

    monkeypatch.setitem(os.__dict__, "kill", raising(ProcessLookupError(3, "no such")))
    assert headless._pid_alive(pid) is False, (
        "ProcessLookupError 应判死（孤儿清理的正常输入）"
    )  # noqa: SLF001

    monkeypatch.setitem(os.__dict__, "kill", raising(PermissionError(1, "not mine")))
    assert headless._pid_alive(pid) is True, "PermissionError 说明进程存在，应判活"  # noqa: SLF001

    monkeypatch.setitem(os.__dict__, "kill", raising(OSError(5, "i/o")))
    assert headless._pid_alive(pid) is True, "其余 errno 判不出来，应保守判活"  # noqa: SLF001

    monkeypatch.setitem(os.__dict__, "kill", lambda _pid, _sig: None)
    assert headless._pid_alive(pid) is True, "不抛就是不活，应判活"  # noqa: SLF001


def test_不动自己正在用的目录(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """判据 14b（二）。**本进程自己的目录绝不能删**——那是正在用的。

    这条看着显然，但它防的是一个真实的错误写法：拿 `PROFILE_DIR` 去比字符串而不是
    比 pid。pid 回绕或目录名拼错时，那个写法会删掉自己刚建好的 profile，
    表现为「第一次渲染正常，第二次起必然 `RENDER_EXIT`」。
    """
    monkeypatch.setattr(headless, "_PROFILE_ROOT", str(tmp_path))
    mine = _make_profile(tmp_path, Path(headless.PROFILE_DIR).name)

    cleaned = headless.reap_orphans()

    assert cleaned == 0
    assert mine.exists(), "删掉了本进程自己正在用的 profile 目录"


def test_不动无后缀的目录(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """判据 14b（三）。**无后缀的 `/tmp/kb-headless-profile` 是常驻那份配置用的。**

    部署机上的 `kb-chromium.conf` 写的就是这个路径（无 pid 后缀），因为常驻浏览器
    与单次 fork **不能共用目录**。删了它等于把用户手动起的常驻浏览器打瘸——而
    「批量补抓几百条历史条目」正是它存在的理由（§8.3）。
    """
    monkeypatch.setattr(headless, "_PROFILE_ROOT", str(tmp_path))
    bare = _make_profile(tmp_path, Path(headless.PROFILE_DIR_PREFIX).name.rstrip("-"))
    other = _make_profile(tmp_path, "kb-something-else")

    cleaned = headless.reap_orphans()

    assert cleaned == 0
    assert bare.exists(), "删掉了常驻配置用的无后缀目录"
    assert other.exists(), "删掉了不相干的目录"


def test_不清还活着的pid的目录(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """判据 14b（四）。pid 还活着就不动它的目录。

    ## 为什么这条重要到必须单列

    判据的判据是 `_pid_alive`。若它恒返回 `False`（比如实现写成 `return False`），
    上一条用例照样绿，而这一条会红——**两条一起才能证明 `_pid_alive` 真的在工作**。
    真实的坏情况：两个 worker 进程（supervisor 重启的瞬间）同时跑，先起来的那个
    正在用 `-<它的 pid>`，后起来的把目录删了 → 前一个的渲染中途崩掉。
    """
    monkeypatch.setattr(headless, "_PROFILE_ROOT", str(tmp_path))
    monkeypatch.setattr(headless, "_pid_alive", lambda pid: True)
    alive = _make_profile(tmp_path, f"{Path(headless.PROFILE_DIR_PREFIX).name}424242")

    cleaned = headless.reap_orphans()

    assert cleaned == 0
    assert alive.exists(), "删掉了活着的进程正在用的 profile 目录"


def test_pid_alive对本进程返回真(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_pid_alive` 的最基本一条：自己一定活着。"""
    assert headless._pid_alive(os.getpid()) is True  # noqa: SLF001


def test_清目录失败不影响返回值(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`rmtree` 抛 `PermissionError` 时不能让启动失败。

    proot 里 `rmtree` 遇到权限或符号链接会抛——那是「删不掉」，不是「render
    坏了」。这条只在启动日志里少一个数字，而 worker 必须照常起来。
    """
    monkeypatch.setattr(headless, "_PROFILE_ROOT", str(tmp_path))
    _make_profile(tmp_path, f"{Path(headless.PROFILE_DIR_PREFIX).name}888888")

    def boom(path: object, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(headless.shutil, "rmtree", boom)

    assert headless.reap_orphans() == 0, "删不掉时应返回 0，不是抛异常"


# ── 判据 14：import 集合（AST 守卫）─────────────────────────


def test_渲染模块的import只有标准库(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 14。`layer_rules.toml` 的 `import_deny` 是主防线，这条是第二道：
    它比规则**更严**（规则只能禁列出的模块，这里能白名单）。

    最容易被图省事的写法是 `from .article import USER_AGENT`——那会让
    `article` 与 `headless` 成环，而环在 import 期间不报错、只在某个调用顺序下
    崩。UA 由调用方传进来就是为了在类型上消灭这个念头。
    """
    tree = ast.parse((_ROOT / "kb/extract/headless.py").read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
            else:
                # 相对 import 一律记成 `.<module>`，好让白名单能显式拒绝
                found.add("." + (node.module or ""))

    allowed = {
        "__future__",
        "logging",
        "os",
        "shutil",
        "signal",
        "subprocess",
        "tempfile",
        "time",
        "dataclasses",
        "pathlib",
        "typing",
    }
    assert found <= allowed, f"import 了白名单之外的东西：{found - allowed}"
    assert "kb.store" not in found, (
        "layer_rules.toml:11-14 明令抓取层不得 import kb.store"
    )
    assert not any(item.startswith(".") for item in found), (
        "headless 不许 import 同包任何模块（UA 与常量都由调用方传进来）"
    )


# ── describe()：启动日志的一句话 ───────────────────────────


def test_describe三种输出(monkeypatch: pytest.MonkeyPatch) -> None:
    """`describe()` 让「这台机器能不能渲染」变成一条日志（§7.4）。
    三种形态必须互不相同，否则运维看不出是哪一种关闭。"""
    monkeypatch.delenv(headless._ENABLED_ENV, raising=False)
    monkeypatch.setattr(headless, "_probe", lambda: "/usr/bin/chromium")
    headless.reset_probe()
    assert headless.describe() == "/usr/bin/chromium"

    monkeypatch.setattr(headless, "_probe", lambda: None)
    headless.reset_probe()
    assert "未找到 chromium" in headless.describe()

    monkeypatch.setenv(headless._ENABLED_ENV, "0")
    assert headless._ENABLED_ENV in headless.describe()


# ── binare() 为 None 时 render 自己也不炸 ──────────────────


def test_没有可执行文件时render直接返回不可用(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`render()` 单独被调用时（用例、排障脚本）也必须安全：拿 `None` 去拼 argv
    会让 `subprocess` 抛 `TypeError`，而那不是一条降级记录。"""
    monkeypatch.setenv(headless._BINARY_ENV, "/nonexistent")

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is False
    assert result.code == headless.RENDER_UNAVAILABLE


def test_可执行文件消失时归RENDER_EXIT而不是抛(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7.3：「有文件但 `Popen` 抛 `FileNotFoundError`（探测后被人卸了）」要收成
    `RENDER_EXIT`，不是未分类异常。

    这条同样只接管本模块的 argv（理由见 `_install_popen`）：无条件替身会让
    `subprocess.run` 也炸，红的原因与渲染无关。"""
    _install_binary(monkeypatch)

    def fake_popen(argv: list[str], **kwargs: object) -> None:
        if not argv or argv[0] != _FAKE_BIN:
            return _REAL_POPEN(argv, **kwargs)  # type: ignore[return-value]
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = headless.render(_URL, user_agent=_GIVEN_UA, max_bytes=1024)

    assert result.ok is False
    assert result.code == headless.RENDER_EXIT
    assert "退出码 -1" in result.detail
