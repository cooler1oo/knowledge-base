"""② 开 PR 时：只跑和这次改动相关的测试（Python 项目通用版）。

用法：python scripts/related_tests.py [对比的分支]
      不写分支时：CI 里用 origin/<PR 的目标分支>，本地用 main。

怎么判断「相关」：
- 改了测试文件 → 跑它
- 改了源码 → 顺着 import 关系，找出直接、间接用到它的模块，再跑 import 了这些模块的测试
- 改了 `.sql` 迁移 → 跑全部「夹具链触达 `pg_cfg`」的测试文件（`PATH_RULES`）
- 改了依赖、配置、conftest.py、`__init__.py`、CI 文件、`layer_rules.toml`、`deploy/`
  → 影响面说不清，跑全部快测试
- 改了文档（`.md` / `.mermaid` / AGENTS.md / HANDOFF.md）→ 跑文档规则与去绑定那两组
  （`DOC_TARGETS`）。文档本身就是被断言的输入：`test_doc_rules` 检查禁用词与
  复用调研表，`test_no_harness_binding` 扫 AGENTS.md 与 HANDOFF.md 里的私有绑定。
  不选它们等于「改了被判据检查的东西，却不跑判据」。
- 其余非 py 且没命中任何规则 → **选出 0 个测试，退出码 2**（不是成功）
慢测试（`@pytest.mark.slow`，或文件里写 `pytestmark = pytest.mark.slow`）一律不跑，
留给 ③。不依赖任何第三方库，src/ 布局和平铺布局都能用，认得相对导入。

## 三条「不要再退回旧行为」的口子（报告 F-06 / F-07）

| 旧行为 | 为什么危险 | 现在 |
|---|---|---|
| 非 `.py` 改动「没有相关测试」+ `return 0` | 改迁移零测试，PR 绿灯无意义 | 空集 `return 2`，并打印「命中几类规则、选出 0 个」 |
| 退出码 5（选了但全被过滤）→ `return 0` | 选的测试全被 `-m` 筛掉也算过 | `return 3` |
| 子进程用 `-m "not slow"` | **覆盖** addopts 的 `-m "not external"`，3 个 `external` 文件从 deselected 变 collected，PR 会去连真实外网（F-07 实测） | `-m "not external and not slow"` |

退出码表：0 = 跑了且全绿；2 = 改动命中规则但选出 0 个测试；3 = 选出的文件里没有
可跑的用例（pytest 退出码 5）；其它 = pytest 的原退出码。
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from tools.eng_checks.pg_index import pg_test_files

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "build",
    "dist",
    "__pycache__",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "site-packages",
}
# 改到这些，影响面说不清，跑全部快测试
RUN_ALL_FILES = {
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "poetry.lock",
    "uv.lock",
    "Pipfile",
    "Pipfile.lock",
    "tox.ini",
    "pytest.ini",
    "noxfile.py",
    "conftest.py",
    "__init__.py",
    ".pre-commit-config.yaml",
    # 架构规则是声明式的：改它等于改「哪层能写库」，影响面说不清
    "layer_rules.toml",
}
RUN_ALL_PREFIXES = (".github/", ".gitlab-ci", "scripts/related_tests.py", "deploy/")
SLOW_MARK = "slow"

#: 子进程的标记表达式。**必须同时写 external 与 slow**：pytest 的 `-m` 是覆盖
#: 而不是追加，只写 `not slow` 会把 addopts 里的 `not external` 顶掉（F-07 实测：
#: 不加 `-m` 是 `3 deselected`，加 `-m "not slow"` 变成 `3 collected`）。
MARK_EXPR = f"not external and not {SLOW_MARK}"

#: 非 `.py` 改动的映射：扩展名 → 「该跑哪一类测试」。值目前只有 `pg` 一类，
#: 真值表在 `tools/eng_checks/pg_index.py`（避免 scripts 依赖 pytest）。
PATH_RULES: dict[str, str] = {".sql": "pg"}

#: 文档类改动要跑的测试。**为什么不是「0 个测试」**：
#: 文档本身就是这两组用例的输入——`test_doc_rules` 读 `docs/**` 判禁用词与复用
#: 调研表，`test_no_harness_binding` 扫 `AGENTS.md` / `HANDOFF.md` 里的私有绑定。
#: 只改文档却选出 0 个，等于「改了被判据检查的东西，却不跑判据」；而 CI 又把 0
#: 个判成失败，于是**只改文档的 PR 永远红**（2026-12-02 实测：PR #2 的 fast 检查
#: 就是死在「改动命中 0 类规则、选出 0 个测试」）。
DOC_SUFFIXES = {".md", ".mermaid"}
DOC_TARGETS: tuple[str, ...] = (
    "tests/test_doc_rules.py",
    "tests/test_no_harness_binding.py",
)

#: 退出码：空集与「选了但全被过滤」都不再是成功。
EXIT_EMPTY = 2
EXIT_FILTERED_OUT = 3


def git(*args: str) -> str:
    """跑一条 git 命令并返回 stdout。测试会 monkeypatch 它。"""
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def default_base() -> str:
    target = os.environ.get("GITHUB_BASE_REF")
    return f"origin/{target}" if target else "main"


def py_files() -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [
            d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")
        ]
        for f in filenames:
            if f.endswith(".py"):
                yield Path(dirpath, f)


def is_test(p: Path) -> bool:
    return p.name.startswith("test_") or p.name.endswith("_test.py")


def module_name(p: Path) -> str | None:
    """文件 → 模块名。从文件往上找，一直到不再有 __init__.py 的那层目录为止。"""
    parts = [] if p.name == "__init__.py" else [p.stem]
    d = p.parent
    while (d / "__init__.py").exists() and d != ROOT:
        parts.insert(0, d.name)
        d = d.parent
    return ".".join(parts) or None


def imports_of(p: Path, mod: str | None) -> set[str]:
    """这个文件 import 了哪些模块。

    含 from a import b 里可能是子模块的 a.b，也含相对导入。
    """
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    pkg = (mod or "").split(".")
    if p.name != "__init__.py":
        pkg = pkg[:-1]
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg[: len(pkg) - (node.level - 1)] if node.level > 1 else pkg
                base_name = ".".join(base + ([node.module] if node.module else []))
            else:
                base_name = node.module or ""
            if base_name:
                out.add(base_name)
            out.update(
                f"{base_name}.{a.name}" if base_name else a.name for a in node.names
            )
    return out


def only_slow(p: Path) -> bool:
    """整个测试文件都是慢测试吗。"""
    text = p.read_text(encoding="utf-8")
    if (
        f"pytestmark = pytest.mark.{SLOW_MARK}" in text
        or f"pytest.mark.{SLOW_MARK}]" in text
    ):
        return True
    n_tests = text.count("def test_")
    return n_tests > 0 and n_tests == text.count(f"@pytest.mark.{SLOW_MARK}")


def pytest_command(targets: Sequence[str]) -> list[str]:
    """子进程命令行。单独抽出来是为了让 `-m` 的值能被断言（F-07 的回归点）。"""
    return [sys.executable, "-m", "pytest", "-m", MARK_EXPR, *targets]


def exit_code(code: int) -> int:
    """把 pytest 的退出码翻成选测器的退出码。

    `5` 的语义是「选了测试但一条都没跑」（全被 `-m` / `-k` 过滤掉）。旧实现把它
    当成功（`return 0 if code == 5 else code`），于是「选出的 3 个文件里 0 条用例
    可跑」也算过。现在它是 3。
    """
    if code == 0:
        return 0
    if code == 5:
        return EXIT_FILTERED_OUT
    return code


def select_targets(changed: Sequence[str]) -> tuple[list[str], list[str]]:
    """`(要跑的测试文件, 命中的规则说明)`。空列表表示「选出 0 个」。"""
    files = list(py_files())
    tests = [p for p in files if is_test(p)]
    sources = {p: module_name(p) for p in files if not is_test(p)}
    by_path = {p.relative_to(ROOT).as_posix(): p for p in files}

    run_all = [
        f
        for f in changed
        if Path(f).name in RUN_ALL_FILES
        or f.startswith(RUN_ALL_PREFIXES)
        or Path(f).name.startswith("requirements")
    ]
    hits: list[str] = []
    if run_all:
        hits.append(f"配置/入口类 {len(run_all)} 个文件（影响面说不清，跑全部快测试）")
        targets = [p.relative_to(ROOT).as_posix() for p in tests if not only_slow(p)]
        return targets, hits

    selected: set[str] = set()

    # 文档改动 → 文档规则与去绑定那两组（它们把文档当输入来断言）
    doc_matched = [
        f
        for f in changed
        if Path(f).suffix in DOC_SUFFIXES or Path(f).name in {"AGENTS.md", "HANDOFF.md"}
    ]
    if doc_matched:
        selected.update(DOC_TARGETS)
        hits.append(
            f"文档 {len(doc_matched)} 个 → 文档规则/去绑定用例 {len(DOC_TARGETS)} 个"
        )

    # 非 .py 的映射：改 .sql → 跑全部真库测试文件
    for suffix, kind in PATH_RULES.items():
        matched = [f for f in changed if Path(f).suffix == suffix]
        if not matched:
            continue
        if kind == "pg":
            pg_files = [f for f in pg_test_files(ROOT) if not only_slow(ROOT / f)]
            selected.update(pg_files)
            hits.append(
                f"{suffix} 迁移 {len(matched)} 个 → pg 用例文件 {len(pg_files)} 个"
            )

    # 源码改动 → 受影响的模块（顺着 import 往上找，直到不再扩大）
    affected = {
        sources[by_path[f]]
        for f in changed
        if f in by_path and by_path[f] in sources and sources[by_path[f]]
    }
    if affected:
        hits.append(f"源码模块 {len(affected)} 个（顺 import 图扩散）")
    graph = {m: imports_of(p, m) for p, m in sources.items() if m}
    grew = True
    while grew:
        grew = False
        for m, deps in graph.items():
            if m not in affected and deps & affected:
                affected.add(m)
                grew = True
    for t in tests:
        rel = t.relative_to(ROOT).as_posix()
        if rel in changed or imports_of(t, module_name(t)) & affected:
            if not only_slow(t):
                selected.add(rel)

    return sorted(selected), hits


def main(argv: Sequence[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    # 行缓冲：CI 里边跑边看得到输出，否则失败时只有一段没头没尾的 traceback
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(line_buffering=True)

    base = args[0] if args else default_base()
    # -z：默认输出会把中文路径转成 "\351\252\214" 这种八进制转义，
    # 后面按路径找文件会全部落空（表现为"没有相关测试"，实际是漏跑）。按 NUL 切。
    changed = [
        f for f in git("diff", "--name-only", "-z", f"{base}...HEAD").split("\0") if f
    ]
    print(
        f"和 {base} 相比，改了 {len(changed)} 个文件：",
        *changed or ["（没有）"],
        sep="\n  ",
    )

    targets, hits = select_targets(changed)
    total = sum(1 for p in py_files() if is_test(p) and not only_slow(p))
    if not targets:
        print(
            f"改动命中 {len(hits)} 类规则、选出 0 个测试（快测试共 {total} 个）：",
            *(hits or ["没有命中任何规则"]),
            sep="\n  ",
        )
        print(
            "「选出 0 个测试」不算成功——旧实现在这里 return 0，于是改迁移零测试、"
            "PR 绿灯无意义（报告 F-06）。要确认这是有意的，请显式说明影响面。"
        )
        return EXIT_EMPTY

    print(
        f"要跑的测试文件：{len(targets)} 个（快测试共 {total} 个）",
        *hits,
        *targets,
        sep="\n  ",
    )
    code = subprocess.run(pytest_command(targets), cwd=ROOT).returncode
    if code == 5:
        print(
            f"选中的 {len(targets)} 个文件里没有可跑的用例（pytest 退出码 5）："
            "这不等于验证通过，按 3 退出",
        )
    return exit_code(code)


if __name__ == "__main__":
    sys.exit(main())
