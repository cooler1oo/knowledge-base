"""两个 CLI 入口的接线（报告 §7.5：`__main__.py` ×2 覆盖率 0%）。

## 为什么接线也要测

`--all` 少调一项检查不会有任何报错——它只是**漏查了**。而 `__main__.py` 零测试
意味着「漏调」这个错误在测试侧完全不可见。对照：`arch.py:259` 的 `scanned == 0`
专门防「规则空转」，而 `__main__.py` 自己就在空转的边缘。

这组用例只做三件事：

1. **`--all` 必须调用全部六项**（少一项就红）；
2. **审计函数本身有效**：拿一个只调五项的假 `main` 去跑，必须报出缺的那一项；
3. 子命令的**退出码**口径（0 = 通过，1 = 有问题；空暂存区 = 0 且打印「跳过」）。

第 2 条是关键：没有它，第 1 条可以被「审计函数恒返回空列表」骗过去。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import tools.doc_checks.__main__ as doc_cli
import tools.eng_checks.__main__ as eng_cli
from tools.eng_checks import arch, git_rules, task_table

#: `--all` 必须触达的六项检查。名字与 `eng_checks/__main__.py` 的 `--all` 分支一致。
REQUIRED_CHECKS: tuple[str, ...] = (
    "arch.scan",
    "task_table.check",
    "check_worktree_clean",
    "check_git_proxy",
    "check_pushed",
    "check_last_green",
)


def _instrument(
    monkeypatch: pytest.MonkeyPatch, *, skip: str | None = None
) -> list[str]:
    """把六项检查都换成「记一笔并返回空列表」。`skip` 用来模拟漏接线。"""
    calls: list[str] = []

    def recorder(name: str):
        def _record(*_args: object, **_kwargs: object) -> list[object]:
            calls.append(name)
            return []

        return _record

    targets = {
        "arch.scan": arch,
        "task_table.check": task_table,
        "check_worktree_clean": git_rules,
        "check_git_proxy": git_rules,
        "check_pushed": git_rules,
        "check_last_green": git_rules,
    }
    for name, module in targets.items():
        if name == skip:
            continue
        monkeypatch.setattr(module, name.split(".")[-1], recorder(name))

    # `--all` 还会取内容哈希与打印 pg 提示：前者别真去跑 git，后者别读真凭证
    monkeypatch.setattr(git_rules, "working_tree_hash", lambda *_a, **_k: "tree")
    monkeypatch.setattr(
        git_rules, "pg_coverage_note", lambda *_a, **_k: "pg 覆盖：测试替身"
    )
    return calls


def _audit(
    main_func, monkeypatch: pytest.MonkeyPatch, *, skip: str | None = None
) -> list[str]:
    """跑一遍 `--all`，返回**没有被调用**的必需检查名。"""
    calls = _instrument(monkeypatch, skip=skip)
    main_func(["--all"])
    return [name for name in REQUIRED_CHECKS if name not in calls]


# ── 1. `--all` 六项全调 ──────────────────────────────────────


def test_all_调用全部六项检查(monkeypatch: pytest.MonkeyPatch) -> None:
    missing = _audit(eng_cli.main, monkeypatch)
    assert missing == [], f"--all 漏掉了这些检查：{missing}"


# ── 2. 审计函数有效：漏一项必须被发现 ────────────────────────


def test_漏接线会被发现(monkeypatch: pytest.MonkeyPatch) -> None:
    """**反向自检**：假 `main` 少调 `check_pushed`（历史上最容易被忘的一项：
    `prepush-clean` 钩子只查干净、不查是否已推送，见报告 §4.4）。"""

    def fake_main(_argv: list[str]) -> int:
        # 五项都调，独独漏掉 `check_pushed`。注意这里调的是 `_audit` 已经打好桩的
        # 模块属性（不是自己再打一套桩），否则记录的是另一个列表。
        arch.scan(eng_cli.ROOT)
        task_table.check(eng_cli.ROOT)
        git_rules.check_worktree_clean()
        git_rules.check_git_proxy()
        git_rules.check_last_green(eng_cli.ROOT, "tree")
        return 0

    missing = _audit(fake_main, monkeypatch)
    assert missing == ["check_pushed"], missing


# ── 3. 子命令的退出码 ────────────────────────────────────────


@pytest.mark.parametrize(("problems", "expected"), [([], 0), (["一条违规"], 1)])
def test_arch子命令退出码(
    monkeypatch: pytest.MonkeyPatch, problems: list[str], expected: int
) -> None:
    monkeypatch.setattr(arch, "scan", lambda _root: list(problems))
    assert eng_cli.main(["--arch"]) == expected


@pytest.mark.parametrize(("problems", "expected"), [([], 0), (["一条不合规"], 1)])
def test_task_table子命令退出码(
    monkeypatch: pytest.MonkeyPatch, problems: list[str], expected: int
) -> None:
    monkeypatch.setattr(task_table, "check", lambda _root: list(problems))
    assert eng_cli.main(["--task-table"]) == expected


def test_next_task子命令总是0(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_table, "next_task", lambda _root: [])
    monkeypatch.setattr(task_table, "load", lambda _path: [])
    assert eng_cli.main(["--next-task"]) == 0


def test_next_task列出被阻塞任务(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """被外部条件阻塞的任务不降优先级，但要**显式列出**（静默跳过会让人以为它做完了）。"""
    row = SimpleNamespace(
        code="M3-05", task="OCR", note="⏸ 等模型", state=task_table.STATE_TODO
    )
    todo = SimpleNamespace(
        code="M1-01", task="下一项", note="", state=task_table.STATE_TODO
    )
    monkeypatch.setattr(task_table, "next_task", lambda _root: [todo])
    monkeypatch.setattr(task_table, "load", lambda _path: [row])

    assert eng_cli.main(["--next-task"]) == 0
    out = capsys.readouterr().out
    assert "M3-05" in out and "已跳过" in out
    assert "M1-01" in out


def test_commit_msg子命令读文件(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--commit-msg` 走的是「读文件 → 校验」这条线，不是直接吃字符串。"""
    good = tmp_path / "msg.txt"
    good.write_text(
        "feat(x): 加个东西\n\n做了什么：加\n为什么：要\n\n验证：python -m pytest -q → 1 passed\n",
        encoding="utf-8",
    )
    assert eng_cli.main(["--commit-msg", str(good)]) == 0

    bad = tmp_path / "bad.txt"
    bad.write_text("改了点东西\n", encoding="utf-8")
    assert eng_cli.main(["--commit-msg", str(bad)]) == 1


def test_doc_checks暂存区为空时跳过(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(doc_cli, "staged_files", lambda: [])
    assert doc_cli.main(["--staged"]) == 0
    assert "跳过" in capsys.readouterr().out


def test_doc_checks有违规时退出码1(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.doc_checks import Violation

    monkeypatch.setattr(doc_cli, "docs_files", lambda: [])
    monkeypatch.setattr(
        doc_cli, "run_checks", lambda *_a, **_k: [Violation("a.md", 1, "禁用词", "x")]
    )
    assert doc_cli.main(["--all"]) == 1


def test_doc_checks全绿时退出码0(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doc_cli, "docs_files", lambda: [])
    monkeypatch.setattr(doc_cli, "run_checks", lambda *_a, **_k: [])
    assert doc_cli.main(["--all"]) == 0
