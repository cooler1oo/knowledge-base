"""`pg` 用例文件的索引（给 `scripts/related_tests.py` 用，**不依赖 pytest**）。

## 为什么需要它

`scripts/related_tests.py` 在 PR 上做「只跑和这次改动相关的测试」。改了
`kb/store/migrations/*.sql` 时，纯 Python 的 import 图推不出该跑什么（`.sql` 不是
模块），旧实现于是打印「没有相关测试」并 `return 0`——迁移改动零测试、PR 绿灯
无意义（报告 F-06）。

正确映射是：**改迁移 → 跑全部「夹具链触达 `pg_cfg`」的测试文件**。那张表必须
放在 `tests/` 之外（`scripts` 只 import 它，不 import pytest），所以落在这里。

## 判据与守卫

这里用「**代码里**出现 `pg_cfg` 这个名字」做判定（`ast` 只看 `Name` 与 `arg`，
不看注释与 docstring），而不是重复 `tests/test_pg_marker_audit.py` 里的闭包演算：

* 闭包演算已经在**审计**里做了一遍，两处各写一份必然漂移；
* 本函数只需要「文件级」粒度（选测器按文件跑），文本判据足够——每个真库测试
  文件都在自己的 `fresh_db`/`conn` 夹具里写过 `pg_cfg`。

代价是文本判据可能误判（比如某天有人只写注释提到 `pg_cfg`）。所以
`tests/test_related_tests.py` 有一条守卫：**本函数的结果必须与 AST 闭包演算出的
文件集合完全相等**，两边任何一边漂移都会红。
"""

from __future__ import annotations

import ast
from pathlib import Path

#: 真库开关夹具的名字（与 `tests/conftest.py` 一致）。
PG_FIXTURE = "pg_cfg"


def _mentions_fixture_in_code(source: str) -> bool:
    """`pg_cfg` 是否作为**标识符**出现。

    只认 `ast.Name` / `ast.arg`：注释、docstring、字符串常量里提到 `pg_cfg`
    都不算。实测过纯文本判据的误报——`tests/test_credential_fields.py` 的
    docstring 里写了 `pg_cfg`，于是「改一个 `.sql`」会顺带跑它一遍。
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:  # pragma: no cover - 语法错的测试文件本来也跑不了
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == PG_FIXTURE:
            return True
        if isinstance(node, ast.arg) and node.arg == PG_FIXTURE:
            return True
    return False


def pg_test_files(root: Path) -> list[str]:
    """返回「夹具链触达 `pg_cfg`」的测试文件（相对仓库根，正斜杠，已排序）。"""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():  # pragma: no cover - 目录不在时选测器也没意义
        return []
    found: list[str] = []
    for path in sorted(tests_dir.glob("test_*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover - 读不出来的文件不当成真库用例
            continue
        if _mentions_fixture_in_code(source):
            found.append(path.relative_to(root).as_posix())
    return found
