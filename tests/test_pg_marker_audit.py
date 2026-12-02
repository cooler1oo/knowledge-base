"""`pg` 标记的机器判据：**fixture 闭包触达 `pg_cfg`，与文件名无关**。

## 为什么不能按文件名判（报告 §二 F-05 实测的误报）

| 文件 | 触达真库 | 旧标记数 | 按文件名判的结论 |
|---|---|---|---|
| `test_store_pg.py` | 18 条全触达 | 0 | 漏标（对） |
| `test_items_pg.py` | 10 条全触达 | 0 | 漏标（对） |
| `test_tags_store_pg.py` | 5 条触达 | 7 | **误报 12 条**：那 12 条只查源码字符串（「`kb/store/tags.py` 里不许出现 `insert into tags`」），本机实跑 passed，不该打 `pg` 标记 |

按文件名判会误报 12 条，误报率高到一定程度，这条守护会被加进 ignore 然后作废
——那比没有守护更糟（`reuse.py` 的注释记过同一类教训）。所以判据是
**「这个用例的参数（连同夹具链）能不能追到 `pg_cfg`」**。

## 为什么是静态扫描，而不是读运行期收集钩子的数据

`tests/conftest.py` 的 `pytest_collection_modifyitems` 确实记了「闭包触达
`pg_cfg`」的 nodeid（`_COLLECTED_PG`），但**它只反映本次运行收集到的条目**：
单独跑 `pytest tests/test_pg_marker_audit.py` 时，被审计的那 28 条根本没被收集，
审计会「一条都没扫到 → 通过」——正是报告 §七 5.1b 说的「扫到 0 个对象等于没
检查」。设计文档 §2.3 的反向自检（删掉一处标记后单独跑本文件，期望 1 failed）
也只有在**静态扫描**下才可能成立。

所以这里用 `ast` 自己算闭包（`_computed_pg_tests`），运行期钩子的数据另有用途
（`pgPassed` 统计，见 `tests/conftest.py::_pg_stats`）。

## 两条差集，方向不同、挡的东西也不同

| 差集 | 判据 | 挡的是 |
|---|---|---|
| A | 触达 `pg_cfg` 却没打标记的用例为空 | 漏标（F-05 本体：真库用例不在 `-m pg` 视野内） |
| B | 打了标记却不触达 `pg_cfg` 的用例，必须登记在 `PG_MARK_JUSTIFIED`（每条理由 ≥ 8 字） | 「给静态用例乱打标记」——那会让 `-m pg` 的条数同样上涨，看起来「真库验过了」 |
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
CONFTEST = TESTS / "conftest.py"

#: 真库开关夹具的名字。闭包追到它就是「需要一个真 Postgres」。
PG_FIXTURE = "pg_cfg"

#: 差集 B 的白名单：`{相对路径::测试名: 理由}`。
#:
#: 每一条都要写清「它为什么打了 pg 标记却不触达 `pg_cfg`」。空字典是当前的事实
#: ——本仓不存在这种用例；留着这个变量是为了让「将来真的需要」时有地方登记，
#: 而不是去改断言。
PG_MARK_JUSTIFIED: dict[str, str] = {}


def _is_pytest_fixture(node: ast.expr) -> bool:
    """`@pytest.fixture` / `@pytest.fixture(scope=...)` / `@fixture`。"""
    target = node.func if isinstance(node, ast.Call) else node
    name = getattr(target, "attr", None) or getattr(target, "id", None)
    return name == "fixture"


def _is_pg_mark(node: ast.expr) -> bool:
    """`@pytest.mark.pg` / `@pytest.mark.pg(...)`。"""
    target = node.func if isinstance(node, ast.Call) else node
    return (
        isinstance(target, ast.Attribute)
        and target.attr == "pg"
        and isinstance(target.value, ast.Attribute)
        and target.value.attr == "mark"
    )


def _params(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = (
        list(func.args.posonlyargs) + list(func.args.args) + list(func.args.kwonlyargs)
    )
    return {a.arg for a in args if a.arg != "self"}


def _fixtures(tree: ast.Module) -> dict[str, set[str]]:
    """文件里定义的夹具：名字 → 它的参数名（含类里的）。"""
    out: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            _is_pytest_fixture(d) for d in node.decorator_list
        ):
            out[node.name] = _params(node)
    return out


def _reaches_pg(
    name: str,
    fixtures: dict[str, set[str]],
    *,
    seen: set[str] | None = None,
) -> bool:
    """夹具 `name` 的闭包能不能追到 `pg_cfg`（含多层夹具链）。"""
    if name == PG_FIXTURE:
        return True
    visited = seen or set()
    if name in visited or name not in fixtures:
        return False
    visited.add(name)
    return any(_reaches_pg(p, fixtures, seen=visited) for p in fixtures[name])


def _computed_pg_tests(path: Path, conftest_fixtures: dict[str, set[str]]) -> set[str]:
    """这个文件里**触达 `pg_cfg`** 的测试函数名（静态闭包，不看文件名）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    # 本文件定义的夹具优先；conftest 的同名夹具被覆盖（与 pytest 的作用域一致）
    fixtures = {**conftest_fixtures, **_fixtures(tree)}

    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test_"):
            continue
        if any(_reaches_pg(p, fixtures) for p in _params(node)):
            found.add(node.name)
    return found


def _marked_tests(path: Path) -> tuple[bool, set[str]]:
    """`(文件级是否有 pytestmark = pytest.mark.pg, 有 @pytest.mark.pg 的测试名)`。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))

    file_level = False
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "pytestmark"
            for target in node.targets
        ):
            continue
        values = (
            node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else []
        )
        if _is_pg_mark(node.value) or any(_is_pg_mark(v) for v in values):
            file_level = True

    per_test: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            _is_pg_mark(d) for d in node.decorator_list
        ):
            per_test.add(node.name)
    return file_level, per_test


def audit(tests_dir: Path = TESTS) -> list[str]:
    """双向差集。返回问题列表（空 = 合规）。

    conftest 从**被扫目录**里读（`tests_dir / "conftest.py"`），不是写死仓库根那
    一份：自检用例在 tmp 目录里造一套假夹具，必须让扫描器看假的那一份，否则
    「多层夹具链」这条判据根本没有被验到。
    """
    conftest_path = tests_dir / CONFTEST.name
    conftest_source = conftest_path if conftest_path.is_file() else CONFTEST
    conftest_fixtures = _fixtures(
        ast.parse(conftest_source.read_text(encoding="utf-8"))
    )

    problems: list[str] = []
    scanned_pg = 0
    for path in sorted(tests_dir.glob("test_*.py")):
        source_tree = ast.parse(path.read_text(encoding="utf-8"))
        touches = _computed_pg_tests(path, conftest_fixtures)
        file_level, per_test = _marked_tests(path)
        try:
            rel = path.relative_to(ROOT).as_posix()
        except ValueError:  # 自检用的 tmp 目录
            rel = path.as_posix()
        scanned_pg += len(touches)

        all_tests = {
            node.name
            for node in ast.walk(source_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        }
        marked = all_tests if file_level else per_test

        # 差集 A：触达真库却没标记
        for name in sorted(touches):
            if name not in marked:
                problems.append(f"漏标：{rel}::{name} 触达 {PG_FIXTURE} 却没有 pg 标记")

        # 差集 B：打了标记却不触达
        for name in sorted(marked - touches):
            key = f"{rel}::{name}"
            reason = PG_MARK_JUSTIFIED.get(key, "")
            if len(reason) < 8:
                problems.append(
                    f"乱标：{key} 打了 pg 标记但不触达 {PG_FIXTURE}"
                    f"（未登记或理由不足 8 字：{reason!r}）"
                )

    if scanned_pg == 0:
        problems.append(
            "规则空转：没有扫到任何触达 pg_cfg 的用例——扫描器写坏了，"
            "此时「双向差集为空」不代表合规（照 arch.py:259 的样板）"
        )
    return problems


# ── 三条用例 ──────────────────────────────────────────────────


def test_每个触达真库的用例都打了pg标记() -> None:
    """差集 A。这是 F-05 本体：漏标让真库用例永远不在 `-m pg` 视野内。"""
    missing = [p for p in audit() if p.startswith("漏标")]
    assert missing == [], "\n".join(missing)


def test_有pg标记但不触达真库的用例必须登记() -> None:
    """差集 B。「给静态用例乱打标记」会让 `-m pg` 条数同样涨，看起来像验过了。"""
    misplaced = [p for p in audit() if p.startswith("乱标")]
    assert misplaced == [], "\n".join(misplaced)


def test_审计自身能发现问题(tmp_path: Path) -> None:
    """**反向自检**：造三个假文件（漏标 / 乱标 / 合规），审计必须分别报红、报红、放行。

    没有这一条，把 `audit()` 改成 `return []` 之后上面两条仍然全绿。
    同时验证「空集判据」：只放一个没有任何真库用例的目录，必须报「规则空转」。
    """
    fake_tests = tmp_path / "tests"
    fake_tests.mkdir()
    (fake_tests / "conftest.py").write_text(
        "import pytest\n"
        "@pytest.fixture(scope='session')\n"
        "def pg_cfg():\n    return object()\n"
        "@pytest.fixture\n"
        "def conn(pg_cfg):\n    return pg_cfg\n",
        encoding="utf-8",
    )
    # 漏标：参数直接是 pg_cfg
    (fake_tests / "test_missing.py").write_text(
        "def test_真库(pg_cfg):\n    assert pg_cfg\n", encoding="utf-8"
    )
    # 乱标：静态用例，但文件级打了 pg
    (fake_tests / "test_wrong.py").write_text(
        "import pytest\npytestmark = pytest.mark.pg\n\n"
        "def test_静态():\n    assert 1\n",
        encoding="utf-8",
    )
    # 合规：多层夹具链（conn → pg_cfg）+ 文件级标记
    (fake_tests / "test_ok.py").write_text(
        "import pytest\npytestmark = pytest.mark.pg\n\n"
        "def test_真库(conn):\n    assert conn\n",
        encoding="utf-8",
    )

    problems = audit(fake_tests)
    assert any(p.startswith("漏标") and "test_missing.py" in p for p in problems), (
        problems
    )
    assert any(p.startswith("乱标") and "test_wrong.py" in p for p in problems), (
        problems
    )
    assert not any("test_ok.py" in p for p in problems), f"合规用例被误报：{problems}"

    # 空集判据：目录里只放一个完全没有真库用例的文件
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "conftest.py").write_text("", encoding="utf-8")
    (empty / "test_none.py").write_text(
        "def test_x():\n    assert 1\n", encoding="utf-8"
    )
    assert any("规则空转" in p for p in audit(empty))


def test_收集钩子依赖的pytest内部字段还在(request: pytest.FixtureRequest) -> None:
    """`_fixtureinfo.names_closure` 是 pytest 内部字段。

    大版本升级若把它改名，`pytest_collection_modifyitems` 会静默扫到 0 个 pg
    用例（`_pg_stats` 于是把 `pgPassed` 记成 0——正是本轮修掉的那个「说反话」）。
    这条让字段改名**立刻红**，而不是等下一次真库全绿时才发现。
    """
    item = request.node
    assert hasattr(item, "_fixtureinfo"), (
        "pytest 把 item._fixtureinfo 改名了：conftest 的收集钩子需要跟着改，"
        "否则 pgPassed 恒 0"
    )
    info = getattr(item, "_fixtureinfo")
    assert hasattr(info, "names_closure"), (
        "pytest 把 _fixtureinfo.names_closure 改名了：conftest 的 pg 闭包判据失效"
    )
