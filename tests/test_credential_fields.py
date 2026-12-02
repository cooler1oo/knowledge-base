"""凭证的九个字段与真库覆盖统计（`git_rules.write_last_green` / `conftest._pg_stats`）。

## 为什么要有这组用例（报告 §七 5.1b）

凭证是本项目**自制的**那一层：`pytest_sessionfinish` / `_pg_stats` /
`pg_coverage_note` 三个函数在 2026-11-30 的审查里是**零测试覆盖**，而它们恰好
决定「这份内容跑过测试」这句话能不能信。归档结论是：`pg_coverage_note` 在真库
全绿时输出「本次没有 pg 用例」——一句反话，藏了整整五轮真库验证。

所以这组用例守两件事：

1. **九键齐全**：`tree/at/collected/passed/skipped/failed/deselected/pgPassed/pgSkipped`。
   少任何一个，「跑 1 条」与「跑 2657 条」写出的文件就又能混为一谈。
2. **真库覆盖的分子分母都真的数了**：`pgPassed` 只数 fixture 闭包触达 `pg_cfg`
   且 `when == "call"` 通过的；`pgSkipped` 只数 setup 阶段、跳过原因含
   `KB_PG_*` / `Postgres 不可达` 的。两个阶段各一条用例——只判 `call` 会把
   所有 skip 漏掉（2026-11-28 踩过），只判 `setup` 会把通过的漏掉（本轮之前的 bug）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import conftest
import pytest

from tools.eng_checks import git_rules

REQUIRED_KEYS = {
    "at",
    "collected",
    "deselected",
    "failed",
    "passed",
    "pgPassed",
    "pgSkipped",
    "skipped",
    "tree",
}


def _report(
    nodeid: str,
    *,
    when: str = "call",
    passed: bool = False,
    skipped: bool = False,
    failed: bool = False,
    longrepr: object = None,
) -> SimpleNamespace:
    """一条 `pytest.TestReport` 的最小形状。"""
    return SimpleNamespace(
        nodeid=nodeid,
        when=when,
        passed=passed,
        skipped=skipped,
        failed=failed,
        longrepr=longrepr,
    )


# ── 九键 ──────────────────────────────────────────────────────


def test_凭证九个键齐全(tmp_path: Path) -> None:
    """设计 §2.5 的九个键，一个都不能少。"""
    marker = tmp_path / "kb-last-green.json"
    git_rules.write_last_green(
        marker,
        "tree-hash",
        datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
        counts={
            "collected": 2954,
            "passed": 2656,
            "skipped": 298,
            "failed": 0,
            "deselected": 14,
        },
        pg={"passed": 0, "skipped": 298},
    )

    data = git_rules.read_last_green(marker)
    assert data is not None
    assert set(data) == REQUIRED_KEYS, f"缺/多字段：{sorted(set(data) ^ REQUIRED_KEYS)}"


def test_collected与传入值一致(tmp_path: Path) -> None:
    """条数要**如实**写进去：它是「1 条 vs 2657 条」唯一的区分手段。"""
    marker = tmp_path / "m.json"
    git_rules.write_last_green(
        marker,
        "t",
        datetime.now(timezone.utc),
        counts={
            "collected": 2954,
            "passed": 2656,
            "skipped": 298,
            "failed": 0,
            "deselected": 14,
        },
        pg={"passed": 0, "skipped": 298},
    )
    data = git_rules.read_last_green(marker) or {}
    assert data["collected"] == 2954
    assert data["deselected"] == 14
    assert data["failed"] == 0


# ── 真库覆盖：两个阶段各一条 ──────────────────────────────────


def test_pgPassed只数触达pg_cfg且在call阶段通过的() -> None:
    """通过的 pg 用例没有 skip reason，必须靠**收集期拿到的 nodeid 集合**数。

    旧实现的注释说「反推不出来，于是只统计 skip」——那个结论是错的，也正是
    「真库全绿却说本次没有 pg 用例」的根因。
    """
    reports = [
        _report("tests/test_store_pg.py::a", passed=True),
        _report("tests/test_store_pg.py::b", passed=True),
        # 触达 pg_cfg 但不在 pg 集合里 → 不算 pgPassed
        _report("tests/test_tags_store_pg.py::static", passed=True),
        # setup 阶段的 passed=True 不算通过（那不是断言通过，是准备工作顺利）
        _report("tests/test_store_pg.py::c", when="setup", passed=True),
    ]
    stats = conftest._pg_stats(
        reports,
        {
            "tests/test_store_pg.py::a",
            "tests/test_store_pg.py::b",
            "tests/test_store_pg.py::c",
        },
    )
    assert stats["pgPassed"] == 2
    assert stats["passed"] == 3, "普通 passed 按 call 阶段数，含静态断言那条"


def test_pgSkipped只数setup阶段且原因含真库字样() -> None:
    """skip 发生在 setup 阶段（fixture 抛 skip）。只判 `call` 会让它恒为 0。"""
    reports = [
        _report(
            "tests/test_store_pg.py::a",
            when="setup",
            skipped=True,
            longrepr="未设置 KB_PG_*，按「本机无库」跳过。",
        ),
        _report(
            "tests/test_items_pg.py::b",
            when="setup",
            skipped=True,
            longrepr="Postgres 不可达（127.0.0.1:5432）",
        ),
        # 与真库无关的 skip：例如平台不支持建符号链接
        _report(
            "tests/test_qa_m208_snapshot_adversarial.py::c",
            when="setup",
            skipped=True,
            longrepr="本机不能建目录软链接（OSError）",
        ),
    ]
    stats = conftest._pg_stats(reports, set())
    assert stats["pgSkipped"] == 2
    assert stats["skipped"] == 3, "skipped 记全部 setup 跳过，不只真库那批"


def test_passed_skipped_failed三态各自统计且不互相污染() -> None:
    """同一个 nodeid 只该落进一态：passed 的 call 报告不能同时被算成 skipped。"""
    reports = [
        _report("t::pass", passed=True),
        _report("t::skip", when="setup", skipped=True, longrepr="KB_PG_* 未配置"),
        _report("t::fail", failed=True),
        # 同一条用例的 setup 报告：不该把 t::pass 再算一遍
        _report("t::pass", when="setup", passed=True),
    ]
    stats = conftest._pg_stats(reports, set())
    assert (stats["passed"], stats["skipped"], stats["failed"]) == (1, 1, 1)


# ── 子集运行不许覆盖全量凭证 ──────────────────────────────────


def test_子集运行不写凭证(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`--collect-only` 场景：即便 exitstatus == 0，也**一个字都不写**。

    在 tmp 目录里跑，所以万一实现写盘了，断言能看见；也不会污染真实的
    `.pytest_cache/kb-last-green.json`。
    """
    monkeypatch.chdir(tmp_path)
    config = SimpleNamespace(
        option=SimpleNamespace(
            collectonly=True,
            markexpr="not external",
            keyword="",
            deselect=None,
            maxfail=0,
            ignore=None,
            lf=False,
            ff=False,
            nf=False,
        ),
        getini=lambda name: "-ra -m 'not external'",
    )
    session = SimpleNamespace(config=config, testscollected=2954)

    conftest.pytest_sessionfinish(session, 0)  # type: ignore[arg-type]

    assert not (tmp_path / git_rules.MARKER_REL).exists(), "子集运行写了凭证"
