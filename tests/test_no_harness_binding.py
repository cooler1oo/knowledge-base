"""可执行面不许绑定任何私有 harness（T05，见设计 §2.10）。

## 为什么这条要机器化

`git_rules.py` 里原本写着「端口是动态的（<产品名> 每次会话重新分配）」、「外部
还有一层 <私有门禁名>，它只认第一段是 python/pytest 的命令」。这两句描述的是
**某一次会话的运行环境**，不是这个仓库的性质。它们带来的后果比措辞问题严重：

* 换一个 harness、换一台机器、或把仓库交给别人，`git config http.proxy` 的提示
  仍然指向一个不存在的端口；
* 「`cd x && python -m pytest` 会被判成没跑验证」这条经验被写成**外部机制的名字**，
  读的人无法判断它是通用约束还是某个工具的特例，于是要么照抄要么忽略；
* 更隐蔽的一层：一旦有人相信「检查是某个外部产品给的」，本地 `--all` 自检就
  会被当成可选项——而它才是本仓库唯一的交付前门禁。

**事实本身是真的、要保留**：命令行首段保持 `python`/`pytest` 确实最稳（多套
外部检查都只认这个形状）。所以做法是**去掉名字、保留结论**，而不是删掉这条经验。

## 扫描范围：可执行面，不是全部文件

| 扫 | 不扫 |
|---|---|
| `kb/ tools/ scripts/ tests/ .github/ deploy/` | `docs/**`（设计文档要能引用历史与事实） |
| 根目录的 `pyproject.toml` `.pre-commit-config.yaml` `.gitignore` `AGENTS.md` `HANDOFF.md` | `deliverables/**`（交付记录是历史，允许出现产品名） |
| | `.workbuddy/**`、`samples/**`、`demo/**`（本地产物与个人上下文） |

设计 §8 待明确第 1 条已定：`AGENTS.md` 与 `HANDOFF.md` **算可执行面**（它们规定
怎么做），`HANDOFF` 里的**历史记录段**允许出现产品名——所以那类记录要显式标注
「历史记录，非可执行面」，而不是靠口径模糊地放过。

## 三个方向都测

1. 真仓库干净（会红的那一面：只要有人写回产品名就红）；
2. 扫描器能抓到（tmp 里塞 `WorkBuddy` 与 `C:\\Users\\x`）；
3. 扫到 0 个文件也红（照 `arch.py:259` 的样板：没扫到 = 没检查）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 被扫描的目录（相对仓库根）。
SCAN_DIRS: tuple[str, ...] = ("kb", "tools", "scripts", "tests", ".github", "deploy")

#: 被扫描的根目录文件。
SCAN_ROOT_FILES: tuple[str, ...] = (
    "pyproject.toml",
    ".pre-commit-config.yaml",
    ".gitignore",
    "AGENTS.md",
    "HANDOFF.md",
)

#: 明确**不扫**的目录：文档与交付记录是历史，允许出现产品名。
NOT_SCANNED: tuple[str, ...] = (
    "docs",
    "deliverables",
    ".workbuddy",
    "samples",
    "demo",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".ruff_cache",
    ".pytest_cache",
    "node_modules",
    "build",
    "dist",
    ".local",
)

#: 禁止出现的东西。每条一个正则 + 一句人话（失败信息直接用）。
FORBIDDEN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("私有 harness 产品名（workbuddy）", re.compile(r"(?i)workbuddy")),
    ("私有 harness 产品名（codebuddy）", re.compile(r"(?i)codebuddy")),
    ("私有门禁名（Stop 门禁）", re.compile(r"Stop\s*门禁")),
    # 只判「某个人的家目录」，不判盘符本身。理由：本仓库**支持 Windows**，
    # `kb/media/persist.py` 要处理盘符路径、`tests/test_search_query.py` 要转义
    # `C:////Users////x`，全仓裸盘符命中 34 处、全是合法的跨平台代码。真正的
    # 「只在本机成立」是**把这台机器的家目录写进代码**，所以收窄成这一条。
    # `(?<![\w])` 是为了不把 `http://` 里的 `p:/` 当成盘符（实测过这个误报）。
    ("某台机器的家目录", re.compile(r"(?<![\w])[A-Za-z]:[\\/]{1,2}Users[\\/]")),
)

#: 白名单：文件 → 为什么它可以命中。**放进来就必须写清理由（≥ 8 字）。**
WHITELIST: dict[str, str] = {
    ".gitignore": (
        "必须保留 `.workbuddy/` 一行：那是本机个人上下文的目录名，写在这里是「不要提交」，"
        "不是把检查绑到某个 harness 上"
    ),
}

#: 本文件自己：里面必然写着被禁的词（它就是判据的定义处）。
SELF = Path(__file__).resolve()


def _is_text(raw: bytes) -> bool:
    return b"\0" not in raw[:8192]


def _iter_targets(root: Path) -> list[Path]:
    """扫可执行面：根目录文件 + 六个目录里的文本文件。"""
    targets: list[Path] = []
    for name in SCAN_ROOT_FILES:
        path = root / name
        if path.is_file():
            targets.append(path)
    for name in SCAN_DIRS:
        base = root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if set(path.relative_to(root).parts) & set(NOT_SCANNED):
                continue
            targets.append(path)
    return targets


def scan_bindings(root: Path = REPO_ROOT) -> tuple[list[str], list[Path]]:
    """返回 `(问题列表, 实际扫到的文件列表)`。

    文件列表要一起返回，因为「扫到 0 个」必须能被判红（只返回问题是判不出来的）。
    """
    problems: list[str] = []
    scanned: list[Path] = []
    for path in _iter_targets(root):
        if path.resolve() == SELF:
            continue  # 判据的定义处必然含被禁的词
        try:
            raw = path.read_bytes()
        except OSError:  # pragma: no cover - 读不了就当没扫到
            continue
        if not _is_text(raw):
            continue
        scanned.append(path)
        text = raw.decode("utf-8", "replace")
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:  # 自检用的 tmp 目录
            rel = path.as_posix()
        if rel in WHITELIST:
            continue
        for label, pattern in FORBIDDEN:
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                problems.append(f"{rel}:{line}: 出现{label}「{match.group(0)}」")
    return problems, scanned


def stale_whitelist(root: Path = REPO_ROOT) -> list[str]:
    """白名单自洽：文件还在、理由够长、**而且它仍然命中**（否则条目就是僵尸）。"""
    out: list[str] = []
    for rel, why in WHITELIST.items():
        path = root / rel
        if not path.is_file():
            out.append(f"白名单里的 {rel} 不存在了")
            continue
        if len(why) < 8:
            out.append(f"{rel} 的白名单理由太短：{why!r}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not any(pattern.search(text) for _label, pattern in FORBIDDEN):
            out.append(f"{rel} 已经不再命中任何禁止模式，白名单条目该删了")
    return out


# ── 用例 ──────────────────────────────────────────────────────


def test_可执行面没有绑定私有harness() -> None:
    """主判据。失败的修法不是加白名单，而是把名字换成通用表述（保留结论）。"""
    problems, scanned = scan_bindings()
    assert len(scanned) >= 100, (
        f"只扫到 {len(scanned)} 个文件，扫描器可能写坏了（应扫到 kb/tools/scripts/tests/…）"
    )
    assert problems == [], (
        "可执行面出现了私有 harness 的痕迹：\n  "
        + "\n  ".join(problems)
        + "\n改法：把产品名换成「某外部检查」这类通用表述，事实与结论照旧写清楚。"
    )


def test_文档与交付记录不被扫(tmp_path: Path) -> None:
    """`docs/` 与 `deliverables/` 是历史，允许出现产品名——但要能证明它们真没被扫。"""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "x.md").write_text("WorkBuddy 历史记录\n", encoding="utf-8")
    (tmp_path / "deliverables").mkdir()
    (tmp_path / "deliverables" / "y.md").write_text("C:\\Users\\x\n", encoding="utf-8")
    (tmp_path / "kb").mkdir()
    (tmp_path / "kb" / "z.py").write_text("x = 1\n", encoding="utf-8")

    problems, scanned = scan_bindings(tmp_path)
    names = {path.name for path in scanned}
    assert "x.md" not in names and "y.md" not in names
    assert "z.py" in names
    assert problems == []


def test_扫到0个文件要红(tmp_path: Path) -> None:
    """照 `arch.py:259`：一个文件都没扫到 = 没检查，不许显示「通过」。"""
    problems, scanned = scan_bindings(tmp_path)
    assert scanned == []
    assert problems == []
    # 判红由上面那条 `len(scanned) >= 100` 承担；这条把「空目录不报违规」的事实钉住，
    # 避免有人把「空目录」当成「合规」的证据。
    assert not (tmp_path / "kb").exists()


def test_扫描器能抓到产品名与家目录(tmp_path: Path) -> None:
    """**反向自检**：塞两个命中物，必须各报一条。"""
    (tmp_path / "kb").mkdir()
    (tmp_path / "kb" / "bound.py").write_text(
        "# 端口是 WorkBuddy 每次会话分配的\nPROFILE = 'C:\\\\Users\\\\x\\\\profile'\n",
        encoding="utf-8",
    )
    problems, _scanned = scan_bindings(tmp_path)
    assert len(problems) == 2, problems
    assert any("workbuddy" in problem.lower() for problem in problems)
    assert any("家目录" in problem for problem in problems)


def test_白名单没有僵尸条目() -> None:
    """`.gitignore` 的 `.workbuddy/` 一旦被删，白名单条目也要删。"""
    assert stale_whitelist() == []


def test_白名单只放必须放的那一个文件() -> None:
    """白名单是「例外清单」，不是「免检清单」。新增条目必须改这里并被 review。"""
    assert set(WHITELIST) == {".gitignore"}, (
        f"白名单被扩大了：{sorted(WHITELIST)}。每多一条，就多一块机器看不见的区域。"
    )
