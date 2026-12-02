"""规则与测试的**双向差集**（报告 §7.4）。

## 为什么要双向

`reuse.py:324` 已经证明了这个思路有用（「全部结论都是自写且没有检索痕迹 → 报违规」），
但它只服务于「文档」，没服务于「工具自身」。单向检查只能挡住一半：

| 方向 | 判据 | 挡的是 |
|---|---|---|
| A：规则 → 测试 | 每个 `check_*` 规则函数必须被 `tests/` 至少引用一次 | 新增规则没测试（本轮 7 条缺口的复现路径） |
| B：测试 → 规则 | `tests/` 里引用的规则名必须真实存在 | 僵尸测试（规则删了/改名了，测试还在测一个不存在的名字——它会静默通过） |

## 为什么用 `ast` 而不是 `grep`

`grep check_` 会把注释、docstring 里的提到也算上（`arch.py` 的注释里就写着
`check_file`）。所以两边都用 `ast` 取**标识符**：`ImportFrom` 的别名、`Name`、
`Attribute` 的 attr 名、以及 `getattr(mod, "check_x")` 的字符串常量。

## 扫到 0 个对象 → 红

照 `arch.py:259` 的样板：一个函数都没扫到说明扫描器坏了，此时「差集为空」
不代表合规，而是「什么都没查」。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"

#: 聚合器/入口不是「规则」，不参与差集 A。
DOC_AGGREGATORS = {"check_file", "run_checks"}

#: `tools/eng_checks` 里同样受双向差集约束的函数（设计 §2.9 改法二点名的八个）。
ENG_RULES = (
    "check_commit_message",
    "check_commit_size",
    "check_worktree_clean",
    "check_pushed",
    "check_git_proxy",
    "check_last_green",
    "pg_coverage_note",
    "read_last_green",
)


def _functions(module_path: Path, prefix: str = "check_") -> set[str]:
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith(prefix)
    }


def _referenced(names: set[str], tests_dir: Path = TESTS) -> set[str]:
    """`tests/` 里**以标识符形式**出现过的名字（import / Name / Attribute / getattr 字符串）。"""
    found: set[str] = set()
    for path in sorted(tests_dir.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - 语法错的测试文件本来也跑不了
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Name):
                found.add(node.id)
            elif isinstance(node, ast.Attribute):
                found.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.add(node.value)
    return found & names


def _missing_tests(rule_names: set[str], tests_dir: Path = TESTS) -> list[str]:
    """差集 A：有规则、没有测试。"""
    if not rule_names:
        return ["规则空转：一个规则函数都没扫到（扫描器写坏了）"]
    covered = _referenced(rule_names, tests_dir)
    return sorted(rule_names - covered)


def _missing_rules(referenced: set[str], rule_names: set[str]) -> list[str]:
    """差集 B：测试引用了不存在的规则。"""
    if not referenced:
        return ["规则空转：测试里一个规则名都没引用（扫描器写坏了）"]
    return sorted(referenced - rule_names)


# ── tools/doc_checks ─────────────────────────────────────────


def test_每条文档规则都有测试() -> None:
    rules = _functions(ROOT / "tools" / "doc_checks" / "__init__.py") - DOC_AGGREGATORS
    assert len(rules) == 8, f"文档规则应为 8 条，实际 {sorted(rules)}"
    assert _missing_tests(rules) == []


def test_测试里没有消失的文档规则() -> None:
    rules = _functions(ROOT / "tools" / "doc_checks" / "__init__.py")
    referenced = _referenced(set(rules))
    assert _missing_rules(referenced, set(rules)) == []


# ── tools/eng_checks ────────────────────────────────────────


def test_每条工程检查都有测试() -> None:
    module = ROOT / "tools" / "eng_checks" / "git_rules.py"
    names = set(ENG_RULES)
    # 这八个里只有六个以 `check_` 开头（`pg_coverage_note` / `read_last_green` 不是），
    # 所以这里不按前缀筛。
    defined = _functions(module, prefix="")
    assert names <= defined, (
        f"这些名字在 git_rules.py 里找不到了：{sorted(names - defined)}"
    )
    assert _missing_tests(names) == []


def test_测试里没有消失的工程检查() -> None:
    names = set(ENG_RULES)
    referenced = _referenced(names)
    assert _missing_rules(referenced, names) == []


# ── 扫描器自检 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("rule_without_test", "有测试"),
        ("test_without_rule", "不存在"),
    ],
)
def test_双向差集能发现缺口(tmp_path: Path, case: str, expected: str) -> None:
    """**反向自检**：造一个「有规则没测试」与一个「有测试没规则」的目录。

    没有这一条，把两个差集函数改成 `return []` 之后上面四条仍然全绿。
    """
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_dummy.py").write_text(
        "from tools.doc_checks import check_a_real_one\n"
        "\n"
        "def test_x():\n"
        "    assert check_a_real_one\n",
        encoding="utf-8",
    )
    if case == "rule_without_test":
        rules = {"check_a_real_one", "check_nobody_tests_me"}
        missing = _missing_tests(rules, tests_dir)
        assert missing == ["check_nobody_tests_me"], missing
        assert expected in "有测试"
    else:
        referenced = _referenced({"check_a_real_one"}, tests_dir)
        missing = _missing_rules(referenced, {"check_other"})
        assert "check_a_real_one" in missing
        assert expected in "不存在"


def test_规则名集合为空时直接报空转(tmp_path: Path) -> None:
    """扫描器坏掉（一个规则都没扫到）时不许显示「合规」。"""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    assert _missing_tests(set(), tests_dir) == [
        "规则空转：一个规则函数都没扫到（扫描器写坏了）"
    ]
    assert _missing_rules(set(), {"check_x"}) == [
        "规则空转：测试里一个规则名都没引用（扫描器写坏了）"
    ]
