"""`scripts/related_tests.py` 自己的测试（报告 F-06 / F-07 的回归点）。

## 为什么选测器必须有测试

它是 ②（PR）唯一决定「跑什么」的代码。旧实现有三处「不报错的失效」：

| 失效 | 症状 | 后果 |
|---|---|---|
| 非 `.py` 改动不进 `by_path`/`affected` | 打印「没有相关测试」+ `return 0` | 改迁移零测试，PR 绿灯无意义（F-06） |
| 退出码 5 被 `return 0 if code == 5 else code` 吞掉 | 「选出的文件里 0 条用例可跑」也算过 | 同上，而且更隐蔽 |
| 子进程用 `-m "not slow"` | **覆盖** addopts 的 `-m "not external"`，3 个 external 文件从 deselected 变 collected | PR 去连真实外网（F-07 实测） |

三处都不会抛异常、不会让 CI 红——所以只能靠这组用例。它们的共同点是
「断言某个旧行为不再出现」，而不是「断言新函数存在」。
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_pg_marker_audit as audit_mod  # 同目录的 AST 闭包演算，用于交叉核对

import scripts.related_tests as related
from tools.eng_checks import pg_index

ROOT = Path(__file__).resolve().parents[1]


# ── 1. 非 .py 改动能选出测试（F-06 本体）───────────────────


def test_sql改动能选出真库测试文件() -> None:
    """旧实现在这里选出 0 个、退出码 0。现在至少要选出 10 个真库文件。"""
    targets, hits = related.select_targets(["kb/store/migrations/0099_probe.sql"])
    assert len(targets) >= 10, f"只选出 {len(targets)} 个：{targets}"
    assert all(t.startswith("tests/") for t in targets)
    assert any(".sql" in hit for hit in hits), hits


def test_非py映射表写在模块级常量里() -> None:
    """映射表是数据不是分支：加一类非 py 改动不改控制流。"""
    assert related.PATH_RULES == {".sql": "pg"}


# ── 2. 空集不再是成功 ────────────────────────────────────────


def test_只改文档选出文档规则那两组() -> None:
    """文档不是「没有测试可跑」：它本身就是被断言检查的输入。

    这条原来断言 `targets == []`，把「只改文档选出 0 个」写成了规格。但 CI 把
    「选出 0 个」判成失败（防 F-06 那种「改迁移却零测试还绿灯」），于是两条
    规格互相打架——**只改文档的 PR 永远红**。2026-12-02 实测撞上：PR #2 的
    fast 检查死在「改动命中 0 类规则、选出 0 个测试」。

    文档里被检查的东西是实打实的：`test_doc_rules` 读 `docs/**` 判禁用词与复用
    调研表，`test_no_harness_binding` 扫 `AGENTS.md` / `HANDOFF.md`。改了它们
    就该跑这两组。
    """
    targets, hits = related.select_targets(["docs/prd/2026-01-01-新需求.md"])
    assert sorted(targets) == sorted(related.DOC_TARGETS)
    assert "tests/test_doc_rules.py" in targets
    assert hits, "命中规则说明不能为空——否则 CI 日志里看不出为什么跑这些"


def test_空集退出码是2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`return 0` 是旧行为；现在是 2，并打印「选出 0 个」。

    输入必须真的是「命中不了任何规则」的那一类：`.md` 现在映射到文档规则那两组，
    不再是空集（2026-12-02 改）。这里用一个既不是 `.py`、也不是 `.sql` / 文档、
    也不在 `RUN_ALL_FILES` 里的后缀。
    """
    monkeypatch.setattr(related, "git", lambda *a: "notes/2026-01-01-draft.txt\0")
    assert related.main([]) == related.EXIT_EMPTY == 2
    out = capsys.readouterr().out
    assert "选出 0 个测试" in out
    assert "不算成功" in out


# ── 3. 退出码 5 → 3，且 -m 的值同时排除 external 与 slow ─────


@pytest.mark.parametrize(
    ("pytest_code", "expected"), [(0, 0), (1, 1), (5, 3), (2, 2), (4, 4)]
)
def test_退出码映射(pytest_code: int, expected: int) -> None:
    assert related.exit_code(pytest_code) == expected


def test_子进程标记表达式同时排除external与slow() -> None:
    """F-07 的回归点：`-m` 是**覆盖**而不是追加。只写 `not slow` 会放开 external。"""
    command = related.pytest_command(["tests/test_x.py"])
    assert command[:3] == [related.sys.executable, "-m", "pytest"]
    assert command[3:5] == ["-m", "not external and not slow"]


def test_跑测试时把退出码5翻成3(monkeypatch: pytest.MonkeyPatch) -> None:
    """端到端：git 说有 `.sql` 改动，子进程返回 5 → 选测器返回 3。"""
    monkeypatch.setattr(
        related, "git", lambda *a: "kb/store/migrations/0099_probe.sql\0"
    )
    captured: dict[str, list[str]] = {}

    def fake_run(command: list[str], cwd: object = None) -> SimpleNamespace:
        captured["command"] = command
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(related, "subprocess", SimpleNamespace(run=fake_run))

    assert related.main([]) == 3
    assert captured["command"][3:5] == ["-m", "not external and not slow"]
    assert len(captured["command"]) > 5, "没有把选中的文件传给 pytest"


# ── 4. pg_index 与审计的闭包演算必须一致（两处实现不许漂移）──


def test_pg文件索引与AST闭包演算完全一致() -> None:
    """`tools/eng_checks/pg_index.py` 用标识符判据，审计用闭包演算。

    两处各写一份实现，漂移是迟早的事：漂了之后「改迁移跑哪些文件」与
    「哪些算真库用例」会不一致，而两边都不会报错。这条把它们钉在一起。
    """
    conftest_fixtures = audit_mod._fixtures(
        ast.parse((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    )
    closure = {
        path.relative_to(ROOT).as_posix()
        for path in sorted((ROOT / "tests").glob("test_*.py"))
        if audit_mod._computed_pg_tests(path, conftest_fixtures)
    }
    indexed = set(pg_index.pg_test_files(ROOT))

    assert closure == indexed, (
        f"仅在闭包演算里：{sorted(closure - indexed)}\n"
        f"仅在 pg_index 里：{sorted(indexed - closure)}"
    )


def test_提到pg_cfg的注释不算真库用例(tmp_path: Path) -> None:
    """纯文本判据的误报实测：docstring 里写 `pg_cfg` 的文件不该被选中。

    这不是假想——本仓 `tests/test_credential_fields.py` 的 docstring 里就写了
    `pg_cfg`，纯文本判据会让「改一个 .sql」顺带跑它一遍。
    """
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_doc_only.py").write_text(
        '"""这里提到 pg_cfg 只是说明，不是夹具。"""\ndef test_x():\n    assert 1\n',
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_real.py").write_text(
        "def test_y(pg_cfg):\n    assert pg_cfg\n", encoding="utf-8"
    )

    assert pg_index.pg_test_files(tmp_path) == ["tests/test_real.py"]


# ── 5. 不变的部分：慢测试一律不选 ────────────────────────────


def test_慢测试文件不进选测结果() -> None:
    """`.sql` 映射走的是「快测试」口径，`pytestmark = pytest.mark.slow` 的文件排除。"""
    slow = [p for p in related.py_files() if p.name.startswith("test_")]
    assert any(related.only_slow(p) for p in slow), (
        "本仓没有慢测试文件，这条判据失去意义"
    )
    targets, _hits = related.select_targets(["kb/store/migrations/0099_probe.sql"])
    assert not any(related.only_slow(ROOT / t) for t in targets)


def test_git调用带z参数避免中文路径转义() -> None:
    """中文路径被转成八进制转义时，按路径找文件会全部落空（历史事故）。"""
    captured: dict[str, tuple[str, ...]] = {}

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        captured["command"] = tuple(command)
        return SimpleNamespace(stdout="", returncode=0)

    original = related.subprocess

    class _Fake:
        run = staticmethod(fake_run)

    related.subprocess = _Fake  # type: ignore[assignment]
    try:
        related.git("diff", "--name-only", "-z", "main...HEAD")
    finally:
        related.subprocess = original  # type: ignore[assignment]

    assert "-z" in captured["command"]
    assert captured["command"][:3] == ("git", "diff", "--name-only")
