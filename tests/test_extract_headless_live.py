"""真机验收：无头浏览器渲染。**默认不跑**（标 `external`）。

跑法：
    python -m pytest tests/test_extract_headless_live.py -q -m external

## 为什么单独一个文件

`tests/test_extract_headless.py` 全部用假 `Popen`，证明的是「分支逻辑对」；
本文件真起 chromium，证明的是另一件事：**这条路在这台设备上真的能跑**——而
「能不能跑」恰好是这条路线唯一的风险点（proot + `--no-sandbox` + 4KB 的
`/dev/shm` 加起来是一个很脆的组合）。

两者的失败含义完全不同：
- 前者红 = 代码坏了。
- 后者红 = 这台机器上装歪了、或者目标站点改版了。所以它不能进默认套件
  （否则知乎改版会让整个测试变红，掩盖真正的代码回归）。

## 这四条用例对应设计 §12.3 的哪些判据

| 用例 | 判据 | 证伪什么 |
|---|---|---|
| `test_R1_动态页能渲染出正文` | R1 | 「chromium 装上了且能用 `--dump-dom` 跑」这个前提 |
| `test_R1_渲染出来的引用文字真的在_DOM_里` | R1 | 同上，且「JS 真的执行了」 |
| `test_R3_极简静态页不触发渲染` | R3 | 平板实测 `example.com` 用 `--virtual-time-budget` 会超时 rc=124；判据 ② 要挡住它 |
| `test_R5_渲染后没有残留进程` | R5 | `killpg` 没杀掉那 8 个子进程 |
| `test_R7_连续失败后熔断` / `test_R7_熔断之后不再启动子进程` | R7 | 「连续三条之后真的停了」——单测只能验变量 |
| `test_R8_超时后进程树被杀干净` | R8 | **`killpg` 是否真的打到了整棵树**——代码读不出来 |
| `test_R9_孤儿残留重启后能自愈` | R9 | 「每进程一个 profile 目录」这个翻案是否真的解决了问题 |
| `test_R4_dev_shm_大小可见` | R4 | 只记录不断言（阈值取决于 Chromium 版本，钉死只会变假红） |

### R8 / R9 为什么必须存在（设计 §12.3b）

R5 只验「正常退出时 0 个进程残留」——**正常退出本来就不需要 `killpg` 生效**，
所以 R5 通过不代表杀树是对的。R8 用「超时路径」造出必须杀树的场景；R9 造出
「孤儿持锁」的场景，验「重启即自愈」这个翻案的唯一理由。

R2a / R2b / R2c / R6 仍是**人工**判据（要读日志与数字对比）。把它们写成断言只会
得到一条「跑两次打真网」的慢用例，而它证明的东西与人工读一遍日志是同一件
（§9.7 把 R2 拆三条就是为了让人去读那两个数）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from kb.extract import headless

pytestmark = pytest.mark.external

#: 正文完全靠 JS 注入的页面。选它的理由：静态抓取只拿到一句加载提示，
#: 渲染后能拿到十几段引言——R2a / R2b 需要的那个「渲染带来了新内容」在这里
#: 一定成立，不需要挑一条正文恰好在 200 字边缘的页面。
DYNAMIC_PAGE = "https://quotes.toscrape.com/js"
#: 极简静态页，页面里一个 `<script>` 都没有。R3 用它。
STATIC_PAGE = "https://example.com"

#: 桌面 UA。**测试里显式写一份**而不是 import `article.USER_AGENT`：真机验收要
#: 验的是「传进去的那个值真的到了 Chromium」，从被测模块 import 会让这条断言
#: 退化成同义反复。
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _chromium_count() -> int:
    """当前 chromium 进程数。`grep -c` 用 `[c]hromium` 那个技巧避开匹配自己。"""
    try:
        done = subprocess.run(
            ["ps", "-ef"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 非 POSIX
        pytest.skip("没有 ps，无法统计进程数")
    return sum(
        1
        for line in (done.stdout or "").splitlines()
        if "chromium" in line and "grep" not in line
    )


@pytest.fixture(autouse=True)
def _require_chromium(monkeypatch: pytest.MonkeyPatch):
    """没装 chromium 就**跳过而不是失败**。

    这条路线是 P1 兜底，不是主路径：一台没装浏览器的机器上，全部用例跳过是
    正确的结论（`worker` 启动日志会说「兜底已关闭」）。写成失败会让「本该全绿」
    的机器上出现一条与代码无关的红。
    """
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()
    monkeypatch.delenv(headless._ENABLED_ENV, raising=False)
    if headless.binary() is None:
        pytest.skip("本机没有 chromium，跳过真机渲染用例")
    yield
    headless.reset_probe()
    headless.reset_breaker()
    headless.release()


def test_R1_动态页能渲染出正文() -> None:
    """判据 R1：`--dump-dom` 输出含正文文本、退出码 0，且 DOM 非空。

    断言 `"<html" in html.lower()` 而不是「长度 > 0」：后者在「Chromium 打了一屏
    错误提示到 stdout」时也会过，而那恰好是最需要被抓住的一种失败。
    """
    result = headless.render(
        DYNAMIC_PAGE, user_agent=DESKTOP_UA, max_bytes=headless.MAX_DOM_BYTES
    )

    assert result.ok is True, f"渲染失败：code={result.code} detail={result.detail}"
    dom = result.html.lower()
    assert b"<html" in dom, "DOM 里没有 <html>，说明 stdout 不是 DOM"
    assert result.size == len(result.html)
    assert result.elapsed_ms > 0


def test_R1_渲染出来的引用文字真的在_DOM_里() -> None:
    """R1 的第二半：**DOM 里有页面内容**，不只是有 HTML 结构。

    `quotes.toscrape.com/js` 的每一段引言都带 `class="text"`，而那是 JS 注入的
    ——静态 HTML 里没有。所以这条断言同时证明了「JS 真的执行了」。
    """
    result = headless.render(
        DYNAMIC_PAGE, user_agent=DESKTOP_UA, max_bytes=headless.MAX_DOM_BYTES
    )

    assert result.ok is True, f"渲染失败：code={result.code} detail={result.detail}"
    assert b'class="text"' in result.html, (
        "DOM 里没有 JS 注入的引言节点——JS 可能没执行（virtual-time-budget 不够？）"
    )


def test_R3_极简静态页不触发渲染(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 R3：`example.com` 这种页面**不该**进渲染。

    这条在真机上很重要：平板实测极简静态页用 `--virtual-time-budget` 会
    **超时 rc=124**（它等不到 JS 活动就一直挂着）。所以判据 ②（HTML 里不含
    `<script` 就不渲染）不是优化，是必需的。

    这里直接调 `render()` 会得到 `RENDER_TIMEOUT`——那正是「不挡就会发生的事」。
    所以用例分两段：① 该页面的 HTML 确实不含 `<script`；② 走 `ArticleFetcher.fetch`
    时 `render` 一次都没被调。
    """
    from kb.extract.article import ArticleFetcher, HttpxHtmlGetter

    fetcher = ArticleFetcher(html_getter=HttpxHtmlGetter())
    calls: list[str] = []
    real_render = headless.render

    def counting_render(url: str, **kwargs: object) -> headless.RenderResult:
        calls.append(url)
        return real_render(url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(headless, "render", counting_render)

    # 同步跑一个 async fetch：external 用例不必为了一行 asyncio.run 引 pytest-asyncio
    import asyncio

    outcome = asyncio.run(fetcher.fetch(STATIC_PAGE))

    assert calls == [], f"{STATIC_PAGE} 触发了渲染（应该被 <script 判据挡住）"
    # 静态页可能抽出几十字的「Example Domain」→ 判 no_text。不 pin 具体文案：
    # 那个页面的内容由 IANA 维护，改一个字就会让这条红成假红。
    assert outcome.ok is False
    assert outcome.error, "失败原因不能为空"


def test_R5_渲染后没有残留进程() -> None:
    """判据 R5：渲染结束后 chromium 进程数回到渲染前水平。

    Chromium 一次渲染起 **9 个进程**。`proc.kill()` 只杀直接子进程，其余 8 个会
    活下来占住 `--user-data-dir` 的 `SingletonLock`——表现是「第一条动态页正常，
    之后每一条都失败」，而且日志里只有 `RENDER_EXIT`。

    留 2 秒让内核收尸：`killpg` 之后子进程从 `SIGKILL` 到完全消失有一个极短的窗口。

    ⚠️ **这条通过不代表 `killpg` 是对的**：正常退出时本来就没有进程要杀，
    所以它不需要 `killpg` 也能绿。杀树的正确性由 R8 用「超时路径」验。
    """
    before = _chromium_count()
    result = headless.render(
        DYNAMIC_PAGE, user_agent=DESKTOP_UA, max_bytes=headless.MAX_DOM_BYTES
    )
    assert result.ok is True, f"渲染失败：code={result.code} detail={result.detail}"

    time.sleep(2.0)
    after = _chromium_count()

    assert after <= before, (
        f"渲染前 {before} 个 chromium 进程，渲染后 {after} 个——有进程没被 killpg 杀掉"
    )


def test_R8_超时后进程树被杀干净(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 R8：**超时路径**下整棵进程树被杀干净。

    ## 为什么这条比 R5 可靠

    R5 验的是「正常退出后 0 个残留」——而正常退出**本来就不需要 `killpg`**。
    也就是说 R5 全绿时，把 `_kill_tree` 整个删掉它还是绿（Chromium 自己退干净了）。

    R8 用 `timeout=0.001` 造出「一定超时」：这时 `proc.wait` 立刻抛
    `TimeoutExpired`，唯一能让 chromium 停下来的是 `_kill_tree`。之后
    `pgrep -c chromium` 必须归零——**代码读不出这件事**，`killpg` 打没打到整棵树
    只能看进程表。

    ⚠️ 用 `sleep 60` 包一个假二进制太绕（要给 `--dump-dom` 造参数处理），
    直接对真 chromium 用一个几乎为 0 的超时更直接：它一定来不及渲染完。
    """
    before = _chromium_count()
    result = headless.render(
        DYNAMIC_PAGE,
        user_agent=DESKTOP_UA,
        max_bytes=headless.MAX_DOM_BYTES,
        timeout=0.001,  # 一定超时：进程启动都还没完成
    )
    assert result.code == headless.RENDER_TIMEOUT, (
        f"超时路径没被触发：code={result.code} detail={result.detail}"
    )

    # 收尸之后才数，但留 2 秒给内核把整棵树清掉
    time.sleep(2.0)
    after = _chromium_count()

    assert after <= before, (
        f"超时后还有 {after} 个 chromium 进程（渲染前 {before} 个）——"
        "进程树没被杀干净，它们会占住 profile 的 SingletonLock"
    )
    headless.reset_breaker()  # 别把熔断留给后面的用例


def test_R9_孤儿残留重启后能自愈(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 R9：造一个孤儿持锁 → `reap_orphans()` → 新渲染仍成功。

    ## 这条验的是 §3.3 翻案的**唯一理由**

    原定案是「固定一个 profile 目录」，翻案成「每进程一个」。翻案的依据就是
    「一次孤儿残留不该让全部渲染永久失效」。不验这条，翻案就没有依据。

    造孤儿的方式：建一个 `-<一个已死的 pid>` 目录（带 `SingletonLock` 文件），
    模拟「上次渲染被 kill -9、子进程留下来持锁」。然后：
    1. `reap_orphans()` 应清掉它（返回 ≥ 1）
    2. 之后真渲染一次，**必须成功**

    第 2 步是关键：如果新渲染用的是同一个目录（固定目录方案的形状），它会因为
    `SingletonLock` 残留而 `RENDER_EXIT`。只有「每进程一个目录 + pid 变了就换目录」
    才能让它成功。
    """
    prefix_name = Path(headless.PROFILE_DIR_PREFIX).name
    # 一个几乎不可能存活的 pid：Linux 默认 pid_max 通常远小于这个数
    orphan = Path(f"{headless.PROFILE_DIR_PREFIX}999999")
    orphan.mkdir(parents=True, exist_ok=True)
    (orphan / "SingletonLock").write_text("stale", encoding="utf-8")

    try:
        cleaned = headless.reap_orphans()
        assert cleaned >= 1, f"孤儿目录没被清掉（cleaned={cleaned}）"
        assert not orphan.exists(), f"{orphan} 还在"

        result = headless.render(
            DYNAMIC_PAGE, user_agent=DESKTOP_UA, max_bytes=headless.MAX_DOM_BYTES
        )
        assert result.ok is True, (
            f"清理孤儿之后渲染仍失败：code={result.code} detail={result.detail}；"
            "说明 profile 目录没有被有效隔离"
        )
    finally:
        # 清理现场：不留目录给下一次真机跑
        shutil.rmtree(orphan, ignore_errors=True)
        headless.reset_breaker()
        assert prefix_name  # 保留变量，说明前缀是从常量取的而不是写死的


def test_R7_连续失败后熔断(monkeypatch: pytest.MonkeyPatch) -> None:
    """判据 R7：连续 3 次失败之后**本进程不再 fork**。

    ## 怎么造「一定失败」而仍然走完整路径

    `KB_HEADLESS_BIN=/nonexistent` 造不出来：那样连 `binary()` 都过不了，渲染
    根本不会被调用，测的是判据 ④ 而不是熔断。这里把探针指到 **`/bin/false`**
    （POSIX 标准命令，一定存在，忽略参数、退出码恒 1）——于是 `render()` 的
    每个分支都真的跑一遍，只是 Chromium 换成了一个必然失败的进程。

    这条链单测验不了：单测能证「计数到 3 就置位」，证不了「第 4 次真的不 fork」。
    """
    headless.reset_breaker()
    headless.reset_probe()
    monkeypatch.setattr(headless, "_probe", lambda: "/bin/false")
    headless.reset_probe()

    for index in range(headless._MAX_CONSECUTIVE_FAILURES):
        result = headless.render(
            DYNAMIC_PAGE, user_agent=DESKTOP_UA, max_bytes=headless.MAX_DOM_BYTES
        )
        assert result.ok is False, f"第 {index + 1} 次竟然成功了？"
        assert result.code == headless.RENDER_EXIT, (
            f"第 {index + 1} 次的结果码是 {result.code}，期望 exit"
        )
        assert headless.disabled() is (index + 1 >= headless._MAX_CONSECUTIVE_FAILURES)

    assert headless.disabled() is True, "连续 3 次失败后没有熔断"


def test_R7_熔断之后不再启动子进程(monkeypatch: pytest.MonkeyPatch) -> None:
    """R7 的第二半，也是熔断的**全部意义**：停用之后一次 `Popen` 都不该发生。

    没有这一半，熔断就只是三个变量在变，而「一屏 20 条各付 20 秒」那个场景照旧。
    """
    from kb.extract.article import ArticleFetcher, HtmlResponse

    headless.reset_breaker()
    headless.reset_probe()
    monkeypatch.setattr(headless, "_probe", lambda: "/bin/false")
    headless.reset_probe()

    fork_count: list[list[str]] = []
    real_popen = subprocess.Popen

    def counting_popen(argv: list[str], **kwargs: object):  # type: ignore[no-untyped-def]
        if argv and argv[0] == "/bin/false":
            fork_count.append(list(argv))
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", counting_popen)

    for _ in range(headless._MAX_CONSECUTIVE_FAILURES):
        headless.render(
            DYNAMIC_PAGE, user_agent=DESKTOP_UA, max_bytes=headless.MAX_DOM_BYTES
        )
    assert headless.disabled() is True
    forked_before = len(fork_count)

    # 第 4 次走**完整的 fetch 链路**：`render()` 自己不判熔断（那是调用方的事），
    # 所以这里验的是 `_render_fallback` 会先问 `disabled()`。
    shell = (
        b'<html><head><script src="/a.js"></script></head>'
        b"<body><div id=root>loading</div></body></html>"
    )

    class _Shell:
        async def __call__(self, url: str) -> HtmlResponse:
            return HtmlResponse(status=200, final_url=url, content=shell)

    import asyncio

    outcome = asyncio.run(ArticleFetcher(html_getter=_Shell()).fetch(DYNAMIC_PAGE))

    assert len(fork_count) == forked_before, "熔断之后仍在 fork 新的浏览器进程"
    assert outcome.ok is False
    assert "正文过短" in outcome.error, "熔断后应走既有「正文过短」文案"


def test_R4_dev_shm_大小可见() -> None:
    """判据 R4 的自动化部分：把 `/dev/shm` 的大小**记进日志**。

    它不设阈值——阈值该是多少取决于 Chromium 版本，钉一个数只会变成假红。
    这条用例的价值是「跑一遍真机套件就有一条记录」，而不是「断言某个数」。

    `--disable-dev-shm-usage` 的存在理由就是它（容器 `/dev/shm` 实测只有 4KB 级）。
    """
    if not os.path.isdir("/dev/shm"):  # pragma: no cover - 非容器环境
        pytest.skip("没有 /dev/shm，这条判据不适用")
    stats = os.statvfs("/dev/shm")
    size_mb = stats.f_blocks * stats.f_frsize / (1024 * 1024)
    # 只记录不断言：`print` 在 tests 里不算违规（ruff 的 T20 只对 kb/ 生效），
    # 但用 `pytest` 的 -s 才看得到，所以走断言消息之外的 warning。
    import warnings

    warnings.warn(f"/dev/shm 可用 {size_mb:.1f} MiB", stacklevel=1)
    assert size_mb >= 0
