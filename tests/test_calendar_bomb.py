"""全仓「日历炸弹」扫描（T04 追加，见设计 §9.1）。

## 什么是日历炸弹，为什么它会静默变红

2026-12-01 真实发生过一次：11-30 时全量 2657 passed，12-02 再跑有 5 条红，
根因是 `tests/test_api_ai_usage.py` 的假连接只准备了 `ai_usage_2026-11` 这个
**具体的月份键**，而 handler 按真实时钟算月份键 → 12 月读到空 → 断言读到 0。

**产品代码一行没错、测试一个字没改**，红是日历造成的。代价不是排查时间，是
「下次真红时先怀疑是日历」——判据的可信度被磨掉了。真实时间轴上已经踩过两次
（`test_api_ai_usage.py` 5 条，本轮又扫出 `test_ai_e2e_pg.py` 的 `D3` 1 条）。

## 三条规则，每条都能解释「为什么某条不算炸弹」

| # | 规则 | 不算炸弹的情形 |
|---|---|---|
| A | **硬编码年月键 + 读真实时钟 + 没有任何注入** = 炸弹 | ① 注入过时钟的不算（`now=` / 假连接覆盖 `select now()` / `monkeypatch.setattr(..., "now")`）；② 只有年月字面量、不读真实时钟的不算——`test_usage_store.py` 里 `month_key(datetime(2026, 11, 27)) == "2026-11"` 是**纯函数的期望输出**，输入是显式 datetime |
| B | 读真实时钟的文件必须登记在 `CLOCK_READERS`（理由 ≥ 8 字） | 登记即「人说清了为什么它可以读真钟」，例如断言的是 `run_after - now` 的**时间差**而不是绝对值 |
| C | 白名单自洽：文件仍存在、理由够长、且**仍然**在读时钟 | 防「人已经改成注入时钟，白名单条目变成僵尸」 |

## 两个把误报压到零的实现细节

1. **只用 AST 认时钟调用**（`Call(func=Attribute(attr="now"/"today"))`），不在源码
   文本上跑正则：`tests/test_api_ai_usage.py` 的 docstring 里写着「默认
   `datetime.now().astimezone()`」，纯文本判据会把它当读时钟——而它恰恰是**已经
   注入时钟**的那个文件。
2. **年月键必须不是具体日期**：`20\\d\\d-\\d\\d(?![-0-9])`。本仓 `2026-11-30` 这类
   夹具日期有 40+ 处，不加这个排除会一次报出 46 个文件，判据当天就会被人加进
   ignore。同理，docstring 里的月份键不算（用 docstring 排除，与 `arch.py` 一致）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS = REPO_ROOT / "tests"

#: 年月键字面量：`2026-11`，但**不**匹配 `2026-11-30`（具体日期不是月份键）。
MONTH_KEY_RE = re.compile(r"20\d{2}-\d{2}(?![-0-9])")

#: 「注入过时钟」的三种做法。命中任意一个，规则 A 就放行。
INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bnow="),  # 入口注入：`_client(now=NOW)` / `usage(now=...)`
    re.compile(r"['\"]select now\(\)['\"]"),  # 假连接覆盖数据库时钟
    re.compile(r"setattr\([^)]*['\"]now['\"]"),  # monkeypatch 换掉 now
)

#: 允许读真实时钟的文件 → 理由（≥ 8 字）。规则 B / C 都读这张表。
#: 每一句都要回答「为什么这条断言不会随日历漂移」。
CLOCK_READERS: dict[str, str] = {
    "tests/conftest.py": "凭证的 at 字段语义就是「什么时候跑的测试」，读真时钟是它的职责",
    "tests/test_ai_e2e_pg.py": "断言 run_after - now ≥ 29 分钟这类时间差，不涉及固定年月键",
    "tests/test_api_alerts.py": "用 now-5s 造「刚刚跳过」的心跳，断言的是新鲜度而非绝对时刻",
    "tests/test_api_core.py": "用 now+delta 造会话/Cookie 的过期时间，断言的是相对过期",
    "tests/test_backup.py": "用 now-10days 造「10 天前的备份文件」再比 mtime，断言的是相对年龄",
    "tests/test_credential_fields.py": "凭证时间戳字段的语义就是写入时刻，不参与任何断言比较",
    "tests/test_eng_checks.py": "写凭证时把当前时刻填进 at 字段，断言的只有 tree 字段",
    "tests/test_items_core.py": "用 now+30days 造过期会话，断言的是「过期了就查不到」",
    "tests/test_jobs_defer.py": "断言 run_after - now 的时间差（推迟了多久），不是绝对时刻",
    "tests/test_worker_main.py": "写心跳时填当前时刻，断言的是心跳行存在与字段形状",
}


def _clock_calls(tree: ast.AST) -> list[tuple[int, str]]:
    """`datetime.now(...)` / `date.today()` / `time.time()` 的调用点。"""
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        if attr in {"now", "today"}:
            hits.append((node.lineno, attr))
        elif (
            attr == "time"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "time"
        ):
            hits.append((node.lineno, "time.time"))
    return hits


def _docstring_ids(tree: ast.AST) -> set[int]:
    """模块/类/函数级 docstring 的 `Constant` 节点 id（与 `arch.py` 同一口径）。"""
    skip: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            skip.add(id(first.value))
    return skip


def _month_key_literals(tree: ast.AST) -> list[tuple[int, str]]:
    """**代码里**（非 docstring）的年月键字面量。"""
    skip = _docstring_ids(tree)
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in skip:
            continue
        for match in MONTH_KEY_RE.findall(node.value):
            out.append((node.lineno, match))
    return out


def _has_injection(text: str) -> bool:
    return any(pattern.search(text) for pattern in INJECTION_PATTERNS)


def scan_bombs(tests_dir: Path = TESTS) -> list[str]:
    """规则 A：`硬编码年月键 + 读真时钟 + 无注入`。"""
    bombs: list[str] = []
    for path in sorted(tests_dir.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError:  # pragma: no cover - 语法错的测试文件本来也跑不了
            continue
        keys = _month_key_literals(tree)
        if not keys or not _clock_calls(tree) or _has_injection(text):
            continue
        for lineno, key in keys:
            name = f"tests/{path.name}"
            bombs.append(f"{name}:{lineno}: 硬编码月份键「{key}」但读真实时钟")
    return bombs


def unregistered_clock_readers(tests_dir: Path = TESTS) -> list[str]:
    """规则 B：读了真实时钟却没登记的文件。"""
    out: list[str] = []
    for path in sorted(tests_dir.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover
            continue
        if not _clock_calls(tree):
            continue
        key = f"tests/{path.name}"
        if key not in CLOCK_READERS:
            out.append(key)
    return out


def stale_whitelist(tests_dir: Path = TESTS) -> list[str]:
    """规则 C：白名单里的僵尸条目（文件没了 / 理由太短 / 已经不再读时钟）。"""
    out: list[str] = []
    for key, why in CLOCK_READERS.items():
        path = tests_dir.parent / key
        if not path.is_file():
            out.append(f"{key} 不存在了（白名单是僵尸）")
            continue
        if len(why) < 8:
            out.append(f"{key} 的理由太短：{why!r}")
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover
            continue
        if not _clock_calls(tree):
            out.append(f"{key} 已经不再读真实时钟，白名单条目该删了")
    return out


# ── 三条规则各一条用例 ────────────────────────────────────────


def test_没有日历炸弹() -> None:
    """规则 A。命中时必须改成「注入时钟」或「让月份键派生自被测代码用的同一个时钟」。"""
    bombs = scan_bombs()
    assert bombs == [], (
        "发现日历炸弹（硬编码年月键 + 读真实时钟 + 没有注入）：\n  "
        + "\n  ".join(bombs)
        + "\n改法：注入固定时钟（`now=`），或让月份键派生自被测代码用的同一个时钟"
        "（例如 `usage_store.month_key(conn.run('select now()')[0][0])`）。"
    )


def test_读真实时钟的文件都登记了() -> None:
    """规则 B。读真时钟不必然错，但必须有人写清「为什么这样不会随日历漂移」。"""
    missing = unregistered_clock_readers()
    assert missing == [], (
        "这些文件读了真实时钟但没登记 CLOCK_READERS：\n  "
        + "\n  ".join(missing)
        + "\n要么改成注入时钟，要么在 CLOCK_READERS 里写一句为什么必须读真钟。"
    )


def test_白名单没有僵尸条目() -> None:
    """规则 C。人改成注入时钟之后，白名单条目必须跟着删。"""
    stale = stale_whitelist()
    assert stale == [], "\n".join(stale)


# ── 规则 A 的自检：它真的能抓到炸弹、也能放行注入版 ─────────


def test_规则A能抓到炸弹且放行注入版(tmp_path: Path) -> None:
    """**反向自检**：造一个炸弹文件与一个注入版文件，扫描必须只报前者。

    没有这一条，把 `scan_bombs` 改成 `return []` 之后上面三条仍然全绿。
    """
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()

    # 炸弹：固定月份键 + 真实时钟 + 没有注入（就是 test_api_ai_usage.py 的原样）
    (tests_dir / "test_bomb.py").write_text(
        "from datetime import datetime, timezone\n"
        "\n"
        "def test_x():\n"
        "    key = f'ai_usage_{datetime.now(timezone.utc):%Y-%m}'\n"
        "    body = {'ai_usage_2026-11': 1}\n"
        "    assert key\n"
        "    assert body\n",
        encoding="utf-8",
    )
    # 注入版：同样的月份键，但入口注入了固定时钟
    (tests_dir / "test_injected.py").write_text(
        "from datetime import datetime, timezone\n"
        "\n"
        "NOW = datetime(2026, 11, 27, tzinfo=timezone.utc)\n"
        "\n"
        "def _client(now=NOW):\n"
        "    return now\n"
        "\n"
        "def test_x():\n"
        "    body = {'ai_usage_2026-11': 1}\n"
        "    assert _client()\n"
        "    assert body\n",
        encoding="utf-8",
    )
    # 只有月份键、不读时钟（纯函数的期望输出）→ 不是炸弹
    (tests_dir / "test_pure.py").write_text(
        "def month_key(y, m):\n"
        "    return f'{y}-{m}'\n"
        "\n"
        "def test_x():\n"
        "    assert month_key(2026, 11) == '2026-11'\n",
        encoding="utf-8",
    )

    bombs = scan_bombs(tests_dir)
    assert any("test_bomb.py" in bomb for bomb in bombs), f"没抓到炸弹：{bombs}"
    assert not any("test_injected.py" in bomb for bomb in bombs), f"误报注入版：{bombs}"
    assert not any("test_pure.py" in bomb for bomb in bombs), f"误报纯函数：{bombs}"


def test_扫描器自己不会被误报(tmp_path: Path) -> None:
    """本文件的 docstring 里写满了 `datetime.now()` 与 `2026-11`。

    纯文本判据会把**扫描器自己**报成炸弹——这条钉住「只看 AST 代码」的结论。
    """
    self_path = Path(__file__)
    tree = ast.parse(self_path.read_text(encoding="utf-8"))
    keys = _month_key_literals(tree)
    assert _clock_calls(tree) == [], (
        "本文件的代码部分不该有时钟调用；报出来了说明 docstring 排除失效："
        f"{_clock_calls(tree)}"
    )
    assert isinstance(keys, list)  # 字面量可以有，但不与时钟组合成炸弹
    assert "tests/test_calendar_bomb.py" not in unregistered_clock_readers()


def test_月份键正则不吞具体日期() -> None:
    """`2026-11-30` 是夹具日期，不是月份键；`2026-11` 才是。"""
    assert MONTH_KEY_RE.findall("2026-11-30") == []
    assert MONTH_KEY_RE.findall("ai_usage_2026-11") == ["2026-11"]
    assert MONTH_KEY_RE.findall("2026-11") == ["2026-11"]
