"""共享 fixture 与「这次是不是全量跑」的判据。

集成测试的开关是「有没有显式配置数据库」：

- 配了 `KB_PG_*` 就等于承诺能连上，连不上是**失败**，不是跳过。
  原因：2026-11-26 21:54:48 出现过一次「16 个用例在 70ms 内全跳过、
  `pytest -q` 退出码 0、看起来全绿」的事故，真实故障被 `skip` 吞掉了。
- 没配就是「本机没装库」，跳过并在 `-ra` 里显示原因。

## 「一次全量」是七条同时成立的谓词，不是命令行长相

旧判据只看两件事：`exitstatus == 0` 与「位置参数集合 == `testpaths` 集合」。
pytest 会把**已识别的选项与其值从 `config.args` 里摘掉**（本轮实测：`-m pg`
之后 `config.args == ['tests']`），于是三条伪造路线都不改位置参数、都以 0 退出：

| 路线 | 为什么旧判据看不见 | 新判据里由哪条挡 |
|---|---|---|
| `pytest -m pg` | `config.args` 仍是 `['tests']` | 条件 2（`markexpr` 与 ini `addopts` 解析值比对） |
| `pytest tests --deselect …` | 同上 | 条件 4（`config.option.deselect`） |
| `pytest --collect-only` | 同上，且**一条用例都没跑** | 条件 1（`collectonly`） |

七条谓词见 `_gate_reasons`。任一条不满足 → **不写凭证**，并打印
`[kb-credential] 跳过写凭证：<原因>`；写成功时也打印一行。

## 为什么 `addopts` 里的 `-m` 值要从 ini 解析，而不是在这里复制一份

`pyproject.toml` 的 `addopts = "-ra -m 'not external'"` 是唯一真相源。在 conftest
里再写一份 `"not external"` 必然漂移（改了 ini 忘了改这里，条件 2 就永远假绿）
——AGENTS.md §八 已把「规则不写第二份」定成硬约束。
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

import pytest

from kb.store.config import TEST_DATABASE, PgConfig
from kb.store.db import connect

# 出现任意一个就视为「显式承诺能连库」
_EXPLICIT_ENV = ("KB_PG_HOST", "KB_PG_PORT", "KB_PG_USER", "KB_PG_DATABASE")

#: 一次全量至少应该收集到多少条用例。**棘轮：只许升，不许为了让红灯变绿而下调。**
#:
#: 2026-12-02 实测全量 `2954 collected`（另有 14 条 `external` 被 addopts 的
#: `-m 'not external'` 排除）。下界取 2620 = 略低于当轮的 passed 数，挡的是
#: 「全量跑但只剩 3 条」这类隐式缩水，而不是精确计数（用例会增删，精确值每次都要改）。
FULL_SUITE_MIN_COLLECTED = 2620


def explicit_env() -> list[str]:
    return [name for name in _EXPLICIT_ENV if os.environ.get(name)]


def pg_test_config_or_skip() -> PgConfig:
    """返回指向 kb_test 的配置；未显式配置且连不上时跳过。"""
    cfg = PgConfig.from_env(TEST_DATABASE)
    explicit = explicit_env()
    try:
        conn = connect(cfg.with_database("postgres"))
    except Exception as exc:  # noqa: BLE001 任何连接异常转成跳过或失败
        detail = f"Postgres 不可达（{cfg.host}:{cfg.port}，用户 {cfg.user}）：{exc}"
        if explicit:
            pytest.fail(f"已显式设置 {'/'.join(explicit)}，视为承诺连库；{detail}")
        pytest.skip(f"未设置 KB_PG_*，按「本机无库」跳过。{detail}")
    conn.close()
    return cfg


@pytest.fixture(scope="session")
def pg_cfg() -> PgConfig:
    return pg_test_config_or_skip()


# ══════════════════════════════════════════════════════════════════════
# 收集期记录：哪些用例真的触达真库、本次收了多少条、被过滤掉多少条
# ══════════════════════════════════════════════════════════════════════

#: fixture 闭包触达 `pg_cfg` 的 nodeid。**判据是闭包，不是文件名**：
#: `test_tags_store_pg.py` 里有 12 条只查源码字符串的静态断言，按文件名判会把
#: 它们算成「真库验过了」（报告 §二 F-05 实测的误报）。
_COLLECTED_PG: list[str] = []

#: 本次收集到的全部 nodeid（供「扫到 0 个对象 = 规则空转」判据）。
_COLLECTED_ALL: list[str] = []

#: 被 `-m` / `-k` / `--deselect` 过滤掉的条目。全量运行时这里应该**只有**
#: addopts 的 `-m 'not external'` 排除的那批（本条仓库实测 14 条）。
_DESELECTED: list[pytest.Item] = []

#: 每条用例的 report。挂在模块上而不是 session 上：`pytest.TestReport` **没有**
#: `session` 属性（实测 getattr 返回 None），原写法因此一条都没收集到。
_REPORTS: list[pytest.TestReport] = []


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """记录 nodeid、以及 fixture 闭包是否触达 `pg_cfg`。

    `item._fixtureinfo.names_closure` 是 pytest 内部字段（当前版本可用）。
    它改名时不能静默空转，所以 `tests/test_pg_marker_audit.py` 里有一条
    `hasattr` 断言——字段消失时那条先红。
    """
    for item in items:
        _COLLECTED_ALL.append(item.nodeid)
        info = getattr(item, "_fixtureinfo", None)
        closure = set(getattr(info, "names_closure", []) or [])
        closure |= set(getattr(item, "fixturenames", []) or [])
        if "pg_cfg" in closure:
            _COLLECTED_PG.append(item.nodeid)


def pytest_deselected(items: list[pytest.Item]) -> None:
    """记录被过滤掉的条目，供条件 7 判「缩水是不是 addopts 解释得掉」。"""
    _DESELECTED.extend(items)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """记下每条 report，供 `pytest_sessionfinish` 统计条数与真库覆盖。"""
    _REPORTS.append(report)


# ══════════════════════════════════════════════════════════════════════
# 全量判据
# ══════════════════════════════════════════════════════════════════════


def _addopts_markexpr(config: pytest.Config) -> str:
    """从 ini 的 `addopts` 里解析出 `-m` 的值（唯一真相源，不复制第二份）。"""
    try:
        raw = config.getini("addopts")
    except (ValueError, KeyError):  # pragma: no cover - ini 没这项时
        return ""
    tokens = shlex.split(raw) if isinstance(raw, str) else [str(t) for t in raw]
    for index, token in enumerate(tokens):
        if token == "-m" and index + 1 < len(tokens):
            return tokens[index + 1]
        if token.startswith("-m") and len(token) > 2:  # 写成 -m"not external"
            return token[2:]
    return ""


def _is_external(item: object) -> bool:
    """这个被过滤掉的条目，是 addopts 的 `-m 'not external'` 本来就要排除的吗。"""
    marker = getattr(item, "get_closest_marker", None)
    if callable(marker):
        return marker("external") is not None
    return "external" in set(getattr(item, "keywords", ()) or ())


def _gate_reasons(
    config: pytest.Config,
    collected: int,
    deselected: list[pytest.Item] | list[object],
) -> list[str]:
    """七条谓词，返回不满足的原因（空列表 = 这是一次全量）。

    返回**原因串列表**而不是裸 bool：「没写凭证」与「写失败」必须能区分，
    而人看到一行「跳过写凭证：collectonly」就知道自己漏了哪一条。
    """
    options = config.option
    reasons: list[str] = []

    if bool(getattr(options, "collectonly", False)):
        reasons.append("collectonly（--collect-only 一条用例都没跑）")

    expected_mark = _addopts_markexpr(config)
    actual_mark = str(getattr(options, "markexpr", "") or "")
    if actual_mark != expected_mark:
        reasons.append(
            f"markexpr={actual_mark or '(空)'}"
            f"（addopts 的值为 {expected_mark or '(空)'}，改了标记表达式就不是全量）"
        )

    keyword = str(getattr(options, "keyword", "") or "")
    if keyword:
        reasons.append(f"keyword={keyword}（-k 只跑了子集）")

    if getattr(options, "deselect", None):
        reasons.append("deselect（--deselect 去掉了一部分用例）")

    maxfail = int(getattr(options, "maxfail", 0) or 0)
    if maxfail:
        reasons.append(f"maxfail={maxfail}（-x 提前停，条数变少）")

    if getattr(options, "ignore", None):
        reasons.append("ignore（--ignore 跳过了一部分目录）")

    for flag in ("lf", "ff", "nf"):
        if bool(getattr(options, flag, False)):
            reasons.append(f"--{flag}（只跑上次失败/首次失败/未跑过的）")

    if collected < FULL_SUITE_MIN_COLLECTED:
        reasons.append(
            f"collected={collected} < {FULL_SUITE_MIN_COLLECTED}"
            "（收集条数低于下界：跑的不是全量，或全量真的缩水了）"
        )

    unexplained = [item for item in deselected if not _is_external(item)]
    if unexplained:
        reasons.append(
            f"deselected={len(unexplained)} 条不是 addopts 的 external 造成的"
        )
    return reasons


def _is_full_run(session: pytest.Session) -> tuple[bool, str]:
    """`(是不是全量, 原因串)`。原因串为空表示全量。"""
    reasons = _gate_reasons(session.config, session.testscollected, _DESELECTED)
    if reasons:
        return False, "；".join(reasons)
    return True, ""


# ══════════════════════════════════════════════════════════════════════
# 真库覆盖与条数统计
# ══════════════════════════════════════════════════════════════════════


def _pg_stats(
    reports: list[pytest.TestReport] | list[object],
    pg_nodeids: set[str] | None = None,
) -> dict[str, int]:
    """这次会话的条数统计，其中 `pgPassed` / `pgSkipped` 是真库覆盖。

    ## 判据是「谁触达了 pg_cfg」+「为什么跳过」，不是文件名

    按文件名 `_pg` 判会错两次（2026-11-28 两次都踩了）：

    1. `test_tags_store_pg.py` 里有 12 条**静态断言**（查源码字符串确认没有
       `insert into tags`），根本不碰数据库，却被算成「真库用例通过」。
    2. **跳过发生在 setup 阶段**（fixture 抛 skip），只判 `when == "call"`
       会把所有 skip 漏掉，`pgSkipped` 恒为 0——正是「看不出有没有验真库」
       的那个毛病。

    所以：`pgPassed` 只数「nodeid 在收集期触达 `pg_cfg` 的集合里」且
    `when == "call"` 且通过的；`pgSkipped` 数 setup 阶段跳过、且跳过原因含
    `KB_PG_*` / `Postgres 不可达` 的（见 `pg_test_config_or_skip`）。

    ## 为什么旧实现里 `passed` 恒为 0

    旧注释写「通过的用例没有 reason，反推不出来」，于是只统计 skip。那个结论是
    错的：**收集期已经拿到了 pg nodeid 集合**（`_COLLECTED_PG`），通过的那部分
    完全可以按 nodeid 交集数出来。少算这一半，让 `pg_coverage_note` 在真库全绿
    时输出「本次没有 pg 用例」——报告 §三 的「说反话」就是这么来的。
    """
    pg_ids = pg_nodeids or set()
    passed_ids: set[str] = set()
    failed_ids: set[str] = set()
    skipped_ids: set[str] = set()
    pg_passed: set[str] = set()
    pg_skipped: set[str] = set()

    for report in reports:
        nodeid = str(getattr(report, "nodeid", "") or "")
        when = str(getattr(report, "when", "") or "")
        if bool(getattr(report, "passed", False)) and when == "call":
            passed_ids.add(nodeid)
            if nodeid in pg_ids:
                pg_passed.add(nodeid)
        elif bool(getattr(report, "failed", False)):
            failed_ids.add(nodeid)
        elif bool(getattr(report, "skipped", False)) and when == "setup":
            skipped_ids.add(nodeid)
            reason = str(getattr(report, "longrepr", "") or "")
            if "KB_PG_*" in reason or "Postgres 不可达" in reason:
                pg_skipped.add(nodeid)

    return {
        "passed": len(passed_ids),
        "skipped": len(skipped_ids),
        "failed": len(failed_ids),
        "pgPassed": len(pg_passed),
        "pgSkipped": len(pg_skipped),
    }


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """全绿的**全量**会话留一条痕迹，供 `tools.eng_checks --all` 判断
    「这份内容跑过测试」。

    记内容哈希而不是 commit：测试几乎总在提交前跑，提交后 HEAD 变了、内容没变。

    写失败不影响测试结果：留痕是附加信息，不该让绿灯变红。
    """
    if exitstatus != 0:
        return
    ok, reason = _is_full_run(session)
    if not ok:
        print(f"[kb-credential] 跳过写凭证：{reason}")  # noqa: T201
        return
    try:
        from datetime import datetime, timezone

        from tools.eng_checks import git_rules

        tree = git_rules.working_tree_hash()
        if not tree:
            print("[kb-credential] 跳过写凭证：取不到工作区内容哈希")  # noqa: T201
            return
        stats = _pg_stats(_REPORTS, set(_COLLECTED_PG))
        git_rules.write_last_green(
            Path(git_rules.MARKER_REL),
            tree,
            datetime.now(timezone.utc),
            counts={
                "collected": int(session.testscollected),
                "passed": stats["passed"],
                "skipped": stats["skipped"],
                "failed": stats["failed"],
                "deselected": len(_DESELECTED),
            },
            pg={"passed": stats["pgPassed"], "skipped": stats["pgSkipped"]},
        )
        print(  # noqa: T201
            f"[kb-credential] 已写：collected={session.testscollected} "
            f"passed={stats['passed']} skipped={stats['skipped']} "
            f"pgPassed={stats['pgPassed']} pgSkipped={stats['pgSkipped']}"
        )
    except Exception as exc:  # noqa: BLE001 留痕失败不该让绿灯变红
        print(f"[kb-credential] 写凭证失败（不影响测试结果）：{exc}")  # noqa: T201
