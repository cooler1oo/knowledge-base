"""基线快照的三条守卫（M2-08 逐字比对用例的真相源）。

## 为什么基线是「仓库里的文件」而不是「`git show` 一个提交」

`tests/test_qa_m208_snapshot_adversarial.py` 要比对「改动前那份实现」，旧做法的
基线是 `_BASELINE_COMMIT` + `git show`。它在三种场景里会失效，而三种都真的会
发生：

| 场景 | `git show` 的结局 | 快照文件的结局 |
|---|---|---|
| `git archive` / zip 下载 / 离线包（**没有 `.git`**） | 拿不到对象 | 照常可读 |
| 浅克隆（`fetch-depth: 1`，CI 默认） | `rc=128` | 照常可读 |
| 历史重写 / `gc` 掉不可达对象 | 拿不到对象 | 照常可读 |

CI 已经加了 `fetch-depth: 0`（`.github/workflows/main-full.yml`），但它只是
**辅助**：它让「依赖历史的步骤」（`scripts/related_tests.py` 算 `base...HEAD`、
排障时人手工 `git show`）有兜底，而不是这条用例的前提。前提只有一个——文件
在仓库里，这正是「随仓库带冻结快照」的含义。

## 三条守卫，各挡一种「看起来验过了」

| # | 判据 | 挡的是 |
|---|---|---|
| 1 | `sha256(快照) == BASELINE_SHA256` | 有人（或某次格式化）改了快照。改快照必须同时改常量，两份改动一起进 diff，review 才看得见 |
| 2 | 快照里不含 M2-08 新标识（`kb-snap` / `has_snapshot`） | **拿新实现当基线**：那样「无快照行与改动前逐字相同」就退化成「自己比自己」，全绿且毫无信息量 |
| 3 | 快照行数 ≥ `BASELINE_MIN_LINES`（800） | 有人把文件截断到只剩几个函数，比对退化成比对空壳——截断后 sha256 常量若跟着改，守卫 1 也拦不住 |

`BASELINE_SHA256` 的下界取 800 而不是「等于 863」：允许在文件头尾加注释说明
来源（那种改动仍然要改 sha256 常量），但截断到一半立刻红。

守卫函数与断言分离（`snapshot_problems` 可传入任意路径），是为了让**守卫本身
被测**：`test_守卫自身能发现问题` 用 tmp 目录造出四种快照，证明「篡改 / 混入
新标识 / 截断 / 干净」分别报红、报红、报红、放行。没有那一条，三条守卫一起
写坏也照样绿——扫描器坏了比没有扫描器更危险。
"""

from __future__ import annotations

import ast
import hashlib
import shutil
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 冻结快照的位置。`pages_a367d07.py.txt` 后缀是 `.py.txt` 而不是 `.py`：
#: ruff（只认 `.py`）与 mypy（只跑 `kb tools scripts`）都不碰它，避免一台
#: 与基线无关的格式化改动把这个文件改掉。
SNAPSHOT = REPO_ROOT / "tests" / "baseline" / "pages_a367d07.py.txt"

#: `sha256sum tests/baseline/pages_a367d07.py.txt` 的值（40,730 字节 / 863 行）。
#: 取材命令：`git show a367d07:kb/api/pages.py > tests/baseline/pages_a367d07.py.txt`。
BASELINE_SHA256 = "b278366a26b3a6564529da4c9365e803cac1ae79f6bdfa9e86bf12db945cb019"

#: 快照的原始行数。守卫 3 的下界取 800（见模块 docstring）。
BASELINE_LINES = 863
BASELINE_MIN_LINES = 800

#: M2-08 才引入的标识。出现在快照里说明基线取错了提交。
M208_MARKERS: tuple[str, ...] = ("kb-snap", "has_snapshot")


def snapshot_problems(path: Path = SNAPSHOT) -> list[str]:
    """三条守卫的**唯一判定点**。返回问题列表，空列表 = 三条都过。

    参数化 `path` 不是为了生产灵活，是为了让守卫自己能被测（见模块 docstring
    最后一段）。生产调用方（`test_qa_m208_snapshot_adversarial`）只读默认路径。
    """
    if not path.is_file():
        return [
            f"基线快照不存在：{path}。它必须随仓库走——"
            "`git archive` 导出、换 harness、历史重写三种场景都靠它，"
            "靠 `git show` 的旧做法在这三种场景里全部失效"
        ]

    raw = path.read_bytes()
    problems: list[str] = []

    digest = hashlib.sha256(raw).hexdigest()
    if digest != BASELINE_SHA256:
        problems.append(
            f"快照 sha256 不匹配：{digest} != {BASELINE_SHA256}。"
            "快照是冻结资产：确需更换基线时，必须重挑提交、重生成快照，"
            "并在同一次提交里改掉 BASELINE_SHA256 / BASELINE_LINES 两个常量"
        )

    text = raw.decode("utf-8", "replace")
    hits = [marker for marker in M208_MARKERS if marker in text]
    if hits:
        problems.append(
            f"快照里出现 M2-08 才有的标识 {hits}：它不是改动前的实现，"
            "用它做基线等于「自己比自己」"
        )

    lines = len(text.splitlines())
    if lines < BASELINE_MIN_LINES:
        problems.append(
            f"快照只有 {lines} 行，低于下界 {BASELINE_MIN_LINES}"
            f"（原始 {BASELINE_LINES} 行）：被截断后逐字比对会退化成比对空壳"
        )
    return problems


# ── 三条守卫各一条用例 ────────────────────────────────────────


def test_快照存在且sha256与常量一致() -> None:
    """守卫 1。失败时先怀疑「快照被改过」，再怀疑「常量没跟着改」。"""
    assert SNAPSHOT.is_file(), f"找不到冻结快照：{SNAPSHOT}"
    digest = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
    assert digest == BASELINE_SHA256, (
        "基线快照的 sha256 变了。\n"
        f"实际：{digest}\n常量：{BASELINE_SHA256}\n"
        "若这是有意更换基线：请重挑提交、重生成快照，并同步改掉 "
        "BASELINE_SHA256 / BASELINE_LINES。若是误改（格式化、编辑器换行），"
        "用 `git checkout -- tests/baseline/pages_a367d07.py.txt` 还原。"
    )


def test_快照不含M2_08新标识() -> None:
    """守卫 2：基线必须是**改动前**的实现。

    这条与 `test_qa_m208_snapshot_adversarial` 里的反向自证同向：那边证明
    「基线取到的确实不含快照链接」，这边证明「文件里根本没有那两个标识」。
    两条同时绿，才说明「新旧比对」不是空断言。
    """
    text = SNAPSHOT.read_text(encoding="utf-8")
    present = [marker for marker in M208_MARKERS if marker in text]
    assert present == [], f"基线快照里出现了 M2-08 的标识 {present}"


def test_快照行数不低于下界() -> None:
    """守卫 3：截断防线。截断后的文件仍然能通过语法解析，只有行数能挡住它。"""
    lines = len(SNAPSHOT.read_text(encoding="utf-8").splitlines())
    assert lines >= BASELINE_MIN_LINES, (
        f"快照只有 {lines} 行，低于下界 {BASELINE_MIN_LINES}"
        f"（原始 {BASELINE_LINES} 行）"
    )


def test_快照能被解析并含_item_row() -> None:
    """补充：防止「截断到只剩 docstring」这类既过行数又过 sha256 的改造。

    行数下界挡的是「截断到很短」，挡不住「保留 800 行注释但删掉函数」。这条
    只要求一件事：解析得动，且 `_item_row` 这个被比对的主体函数还在。
    """
    source = SNAPSHOT.read_text(encoding="utf-8")
    tree = ast.parse(source)  # 解析失败会抛 SyntaxError，直接红
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert "_item_row" in names, f"基线快照里没有 _item_row，实际函数：{sorted(names)}"


# ── 守卫自检：三条守卫各有一条会红的输入 ──────────────────────


@pytest.mark.parametrize(
    ("case", "expect_keyword"),
    [
        ("tampered", "sha256"),
        ("with_marker", "M2-08"),
        ("truncated", "低于下界"),
    ],
)
def test_守卫自身能发现问题(tmp_path: Path, case: str, expect_keyword: str) -> None:
    """**反向用例**：三条守卫各喂一个坏输入，必须各自报红。

    这条挡的是「守卫写坏了恒绿」——没有它，把 `snapshot_problems` 改成
    `return []` 之后，上面三条用例仍然全绿。
    """
    probe = tmp_path / "pages_a367d07.py.txt"
    body = SNAPSHOT.read_text(encoding="utf-8")

    if case == "tampered":
        probe.write_text(body + "\n# tamper\n", encoding="utf-8")
    elif case == "with_marker":
        probe.write_text(body + "\nKB_SNAP = 'kb-snap'\n", encoding="utf-8")
    elif case == "truncated":
        probe.write_text("\n".join(body.splitlines()[:20]) + "\n", encoding="utf-8")
    else:  # pragma: no cover - 参数表写错才会到这里
        raise AssertionError(f"未知用例：{case}")

    problems = snapshot_problems(probe)
    assert problems, f"{case} 没有被任何守卫拦住"
    assert any(expect_keyword in p for p in problems), (
        f"{case} 报了问题但没有一条提到「{expect_keyword}」：{problems}"
    )


def test_干净副本零问题(tmp_path: Path) -> None:
    """正例：原样复制的快照必须零问题。

    没有这一条，`snapshot_problems` 改成「恒返回一个问题」也能让上一条绿。
    """
    probe = tmp_path / "pages_a367d07.py.txt"
    shutil.copyfile(SNAPSHOT, probe)
    assert snapshot_problems(probe) == []
