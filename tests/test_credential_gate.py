"""「这次是不是全量」的七条谓词（`tests/conftest.py::_gate_reasons`）。

## 为什么这组用例是本轮的命门

凭证（`.pytest_cache/kb-last-green.json`）是「这份内容跑过测试」的唯一证据，
而旧判据只看退出码与位置参数——pytest 会把已识别的选项从 `config.args` 里摘掉，
于是三条伪造路线都不改位置参数、都以 0 退出（报告 §二 F-03 实测）：

```
python -m pytest -m pg                 ← config.args 仍是 ['tests']
python -m pytest tests --deselect …    ← 同上
python -m pytest --collect-only        ← 同上，且一条用例都没跑
```

## 每条谓词都要有一条「会红」的用例（不只一条「会绿」的）

只测「全量通过」挡不住「谓词写坏了恒真」；只测「被拦」挡不住「谓词恒假」
（那样所有运行都不写凭证，`--all` 永远红，人会去删检查）。所以七条各有一条
触发用例，另有一条「干净配置零原因」作为正例。
"""

from __future__ import annotations

from types import SimpleNamespace

import conftest  # 与 pytest 实际加载的**同一个**模块对象
import pytest

# 注意：`from tests import conftest` 会得到**另一个**模块对象（实测：pytest 用
# prepend 导入模式把 tests/ 放进 sys.path，模块名就叫 `conftest`；`tests` 则是
# namespace package）。那样读到的 `_DESELECTED` 永远是另一份空列表，
# 用例会「过但验的不是生产那份」——所以只认 `import conftest`。

#: 与 `pyproject.toml` 的 `addopts` 同形。谓词里的期望值从 ini 解析，
#: 这一份只用于喂假 `getini`。
ADDOPTS = "-ra -m 'not external'"


def _config(**overrides: object) -> SimpleNamespace:
    """假 config：`option` 的默认值是「一次干净的全量运行」。"""
    base: dict[str, object] = {
        "collectonly": False,
        "markexpr": "not external",
        "keyword": "",
        "deselect": None,
        "maxfail": 0,
        "ignore": None,
        "lf": False,
        "ff": False,
        "nf": False,
    }
    base.update(overrides)

    def getini(name: str) -> str:
        return ADDOPTS if name == "addopts" else ""

    return SimpleNamespace(option=SimpleNamespace(**base), getini=getini)


def _external(nodeid: str = "tests/test_x.py::t") -> SimpleNamespace:
    """被 addopts 的 `-m 'not external'` 排除的条目（有 external 标记）。"""
    return SimpleNamespace(nodeid=nodeid, keywords={"external"})


def _plain(nodeid: str = "tests/test_x.py::t") -> SimpleNamespace:
    """没有任何标记的普通条目：它被过滤掉就说明有人偷偷去掉了用例。"""
    return SimpleNamespace(nodeid=nodeid, keywords=set())


# ── 正例 ──────────────────────────────────────────────────────


def test_干净的全量运行零原因() -> None:
    """七条全部满足 → 空列表。没有这条，谓词改成恒假也能让下面的用例全绿。"""
    assert conftest._gate_reasons(_config(), 2954, [_external()]) == []


def test_全量运行判为真且原因串为空(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_is_full_run` 的返回形状：`(bool, 原因串)`，不是裸 bool。

    必须把模块级的 `_DESELECTED` 换成「只有 external 那一批」：它是**本次会话**
    真实收集到的被过滤条目，跑子集时里面会有别的东西，直接用会让这条用例
    随「怎么跑它」而红绿不定（实测：`pytest tests --deselect …` 下它红）。
    """
    monkeypatch.setattr(conftest, "_DESELECTED", [_external()])
    session = SimpleNamespace(config=_config(), testscollected=2954)
    ok, reason = conftest._is_full_run(session)  # type: ignore[arg-type]
    assert ok is True
    assert reason == ""


# ── 七条谓词各一条触发用例 ────────────────────────────────────


def test_条件1_collect_only_被拦() -> None:
    """`--collect-only` 的语义是「列出将要跑什么」，**一条都没执行**。"""
    reasons = conftest._gate_reasons(_config(collectonly=True), 2954, [_external()])
    assert any(reason.startswith("collectonly") for reason in reasons)


@pytest.mark.parametrize("markexpr", ["pg", "not external and not slow", ""])
def test_条件2_标记表达式被改写即被拦(markexpr: str) -> None:
    """`-m pg` / `-m "not external and not slow"` / 不带 `-m` 都不是全量。"""
    reasons = conftest._gate_reasons(_config(markexpr=markexpr), 2954, [])
    assert any("markexpr" in reason for reason in reasons), reasons


def test_条件3_关键字过滤被拦() -> None:
    reasons = conftest._gate_reasons(_config(keyword="test_仅一条"), 2954, [])
    assert any("keyword" in reason for reason in reasons)


def test_条件4_deselect_被拦() -> None:
    reasons = conftest._gate_reasons(
        _config(deselect=["tests/test_api_ai_usage.py"]), 2954, []
    )
    assert any("deselect" in reason for reason in reasons)


def test_条件5_maxfail_被拦() -> None:
    reasons = conftest._gate_reasons(_config(maxfail=1), 2954, [])
    assert any("maxfail" in reason for reason in reasons)


def test_条件6_ignore_被拦() -> None:
    reasons = conftest._gate_reasons(
        _config(ignore=["tests/test_api_ai_usage.py"]), 2954, []
    )
    assert any("ignore" in reason for reason in reasons)


@pytest.mark.parametrize("flag", ["lf", "ff", "nf"])
def test_条件6_只跑上次失败等开关被拦(flag: str) -> None:
    reasons = conftest._gate_reasons(_config(**{flag: True}), 2954, [])
    assert any(f"--{flag}" in reason for reason in reasons), reasons


def test_条件7_收集条数低于下界被拦() -> None:
    """「全量跑但只剩 3 条」这类隐式缩水。"""
    reasons = conftest._gate_reasons(_config(), 3, [])
    assert any("collected=3" in reason for reason in reasons), reasons


def test_条件7_external被过滤不算缩水() -> None:
    """addopts 自己就排除 `external`（本仓实测 14 条），这些不算「偷偷缩水」。"""
    assert conftest._gate_reasons(_config(), 2954, [_external(), _external("b")]) == []


def test_条件7_非external被过滤算缩水() -> None:
    """一旦有条目**不是** addopts 该排除的却被过滤掉了，条件 7 必须报。"""
    reasons = conftest._gate_reasons(_config(), 2954, [_external(), _plain()])
    assert any("deselected=1" in reason for reason in reasons), reasons


# ── 「原因串」本身要有用：三条伪造路线给出**不同**的原因 ──────


def test_三条伪造路线各自给出不同的原因串() -> None:
    """人看到那一行输出就知道自己漏了哪一条，而不是只看到「不是全量」。"""
    collect = conftest._gate_reasons(_config(collectonly=True), 2954, [])
    mark = conftest._gate_reasons(_config(markexpr="pg"), 2954, [])
    deselect = conftest._gate_reasons(_config(deselect=["tests/x.py"]), 2954, [])

    assert collect and mark and deselect
    assert collect[0] != mark[0] != deselect[0]
    assert "pg" in mark[0]


def test_原因串都不为空() -> None:
    """一条原因串是空字符串的话，打印出来就是「跳过写凭证：」——等于没说。"""
    for config in (
        _config(collectonly=True),
        _config(markexpr="pg"),
        _config(keyword="x"),
        _config(deselect=["a"]),
        _config(maxfail=1),
        _config(ignore=["a"]),
        _config(lf=True),
    ):
        reasons = conftest._gate_reasons(config, 2954, [])
        assert reasons, "这一条谓词没有报出原因"
        assert all(reason.strip() for reason in reasons)


# ── addopts 的解析：值只有一处真相源 ─────────────────────────


@pytest.mark.parametrize(
    ("addopts", "expected"),
    [
        ("-ra -m 'not external'", "not external"),
        ('-ra -m "not external"', "not external"),
        ("-m 'not external and not slow'", "not external and not slow"),
        ("", ""),
        ("-ra", ""),
    ],
)
def test_从addopts解析标记表达式(addopts: str, expected: str) -> None:
    """不在 conftest 里复制一份 `"not external"`——两份必然漂移。"""
    config = SimpleNamespace(
        option=SimpleNamespace(),
        getini=lambda name: addopts if name == "addopts" else "",
    )
    assert conftest._addopts_markexpr(config) == expected  # type: ignore[arg-type]


# ── 收尾：`_DESELECTED` 空集时不许判成全量 ────────────────────


def test_没有收集到任何条目时不写凭证(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--collect-only` 场景下 `_DESELECTED` 是空的，但 collected=0 会兜住。"""
    monkeypatch.setattr(conftest, "_DESELECTED", [])
    session = SimpleNamespace(config=_config(), testscollected=0)
    ok, reason = conftest._is_full_run(session)  # type: ignore[arg-type]
    assert ok is False
    assert "collected=0" in reason
