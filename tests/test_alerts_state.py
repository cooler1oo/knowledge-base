"""`kb/alerts/state.py` 的抑制状态文件（E-23 T01）。

## 这组用例守的是「原子写」与「绝不抛」

两者的共同后果都是**多发邮件**，而多发邮件的最终结果是用户把发件人加进
黑名单——于是下一次真正的新故障也收不到。

| 缺陷 | 表现 |
|---|---|
| 非原子写（读到空文件） | 状态退回「从未通知过」→ 立刻重发 |
| 损坏时抛异常 | 节拍线程每 5 分钟崩一次（`alert_loop` 有兜底，但那一轮的恢复通知也发不出去） |
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kb.alerts.checks import Level
from kb.alerts.state import (
    STATE_VERSION,
    AlertState,
    ItemState,
    load_state,
    save_state,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _state(**items: ItemState) -> AlertState:
    return AlertState(items=dict(items))


# ── roundtrip ────────────────────────────────────────────────


def test_存取往返保留三个字段(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    original = _state(
        meili_down=ItemState(
            notified_at=NOW,
            first_seen_at=NOW - timedelta(hours=3),
            last_level=Level.WARN,
        )
    )
    save_state(original, path)
    loaded = load_state(path)

    item = loaded.item("meili_down")
    assert item.notified_at == NOW
    assert item.first_seen_at == NOW - timedelta(hours=3)
    assert item.last_level is Level.WARN


def test_文件里有version字段(tmp_path: Path) -> None:
    """`version` 是「结构变更时读不懂就退回空状态」的唯一依据。"""
    path = tmp_path / "s.json"
    save_state(_state(), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == STATE_VERSION


def test_不认识的版本按空状态处理(tmp_path: Path) -> None:
    """**最坏后果是多发一条通知，比「读不懂就崩」好**（与
    `kb/backup/state.py` 同一立场）。
    """
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps({"version": 99, "items": {"meili_down": {"notified_at": "x"}}}),
        encoding="utf-8",
    )
    assert load_state(path).items == {}


def test_未知顶层键原样保留(tmp_path: Path) -> None:
    """旧版本代码读到新版本写的文件时不丢信息。"""
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps({"version": STATE_VERSION, "items": {}, "futureKey": {"a": 1}}),
        encoding="utf-8",
    )
    loaded = load_state(path)
    assert loaded.extra == {"futureKey": {"a": 1}}

    # 再写回时那条未知键还在
    save_state(loaded, path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["futureKey"] == {"a": 1}


# ── 原子写（判据 9）───────────────────────────────────────────


def test_原子_写到一半被中断时load读到的是旧值而不是空值(
    tmp_path: Path, monkeypatch
) -> None:
    """**判据 9 的核心断言。**

    做法：先写一份「旧的」状态；然后让 `os.replace` 抛异常（模拟写到一半被
    kill / 磁盘满）；再 `load_state` —— 必须读到旧值。

    若实现是 `target.write_text(...)`（非原子），此时文件已被截断成空，
    `load_state` 会退回空状态 = 「从未通知过」= 立刻重发一封邮件。
    这不是理论风险：一次检查要查 4 次库 + 1 次 HTTP，窗口足够撞上。
    """
    path = tmp_path / "s.json"
    old = _state(meili_down=ItemState(notified_at=NOW - timedelta(hours=1)))
    save_state(old, path)

    def _boom(src, dst):  # type: ignore[no-untyped-def]
        raise OSError("模拟写到一半被中断")

    # `kb.alerts.state` 用 `os.replace`，patch 模块级的 `os` 就是 patch 它。
    monkeypatch.setattr("kb.alerts.state.os.replace", _boom)

    new = _state(meili_down=ItemState(notified_at=NOW))
    try:
        save_state(new, path)
    except OSError:
        pass  # 写失败本身是可以接受的：下一轮会重写

    loaded = load_state(path)
    assert loaded.item("meili_down").notified_at == NOW - timedelta(hours=1), (
        "写到一半中断后必须读到旧值；读到 None 说明写是非原子的，"
        "那会让「上次通知时刻」丢失 → 立刻重发一封邮件"
    )


def test_原子_写完不留tmp文件(tmp_path: Path) -> None:
    """`.tmp` 残留会让「目录里有什么」变得不可解释，
    也会让下一次 `save_state` 复用一个陌生内容的中转文件。
    """
    path = tmp_path / "s.json"
    save_state(_state(), path)
    assert not (tmp_path / "s.json.tmp").exists()


def test_父目录不存在时自动创建(tmp_path: Path) -> None:
    """`/backups/` 由 E-24 建，但 `KB_ALERT_STATE_FILE` 覆盖时可能指向
    一个还不存在的临时路径。让它抛会让节拍线程每 5 分钟崩一次。
    """
    path = tmp_path / "deep" / "nested" / "s.json"
    save_state(_state(disk_low=ItemState(notified_at=NOW)), path)
    assert load_state(path).item("disk_low").notified_at == NOW


# ── 绝不抛（损坏或缺失）───────────────────────────────────────


def test_文件不存在返回空状态(tmp_path: Path) -> None:
    assert load_state(tmp_path / "nope.json").items == {}


def test_文件是坏JSON返回空状态(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text("{ 这不是 json", encoding="utf-8")
    assert load_state(path).items == {}


def test_文件是数组而不是对象返回空状态(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert load_state(path).items == {}


def test_items不是对象时忽略(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps({"version": STATE_VERSION, "items": ["坏"]}), encoding="utf-8"
    )
    assert load_state(path).items == {}


def test_单个item损坏只影响那一项(tmp_path: Path) -> None:
    """某项的值是字符串而不是对象时，只有那一项退回空值。
    整份文件退回空状态会让其余五项的历史通知时刻一起丢掉。
    """
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "version": STATE_VERSION,
                "items": {
                    "meili_down": "坏",
                    "disk_low": {"notified_at": NOW.isoformat()},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = load_state(path)
    assert loaded.item("meili_down").notified_at is None
    assert loaded.item("disk_low").notified_at == NOW


def test_时间戳不是ISO字符串时按None处理(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "version": STATE_VERSION,
                "items": {"meili_down": {"notified_at": "昨天下午"}},
            }
        ),
        encoding="utf-8",
    )
    assert load_state(path).item("meili_down").notified_at is None


def test_不带时区的时间戳按UTC解释(tmp_path: Path) -> None:
    """人工编辑文件时漏了时区。按本地时间解释会把「4 小时前」算成
    「8 小时前」或「刚刚」——抑制窗口就错了。按 UTC 是唯一不随部署环境
    变化的解释（设计 §8 共享知识第 4 条）。
    """
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "version": STATE_VERSION,
                "items": {"meili_down": {"notified_at": "2026-11-29T12:00:00"}},
            }
        ),
        encoding="utf-8",
    )
    loaded = load_state(path).item("meili_down").notified_at
    assert loaded is not None
    assert loaded.tzinfo is timezone.utc


def test_Z结尾的时间戳能解析(tmp_path: Path) -> None:
    """某些工具写 `2026-11-29T12:00:00Z`，`fromisoformat` 在 3.10 之前
    不认 `Z`。这里做了 `.replace("Z", "+00:00")`。
    """
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "version": STATE_VERSION,
                "items": {"meili_down": {"notified_at": "2026-11-29T12:00:00Z"}},
            }
        ),
        encoding="utf-8",
    )
    assert load_state(path).item("meili_down").notified_at == NOW


def test_不认识的级别按None处理(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "version": STATE_VERSION,
                "items": {"meili_down": {"last_level": "critical"}},
            }
        ),
        encoding="utf-8",
    )
    assert load_state(path).item("meili_down").last_level is None


# ── AlertState 的两个方法 ─────────────────────────────────────


def test_item对不存在的kind返回全空值() -> None:
    """返回空值而不是 `None`：调用方（`policy`）对「不存在」与
    「存在但全空」的处理完全一样，多一个 `None` 分支只是多一处
    `if x is None`。
    """
    assert AlertState().item("meili_down") == ItemState()


def test_with_item与without_item不改原对象() -> None:
    """`AlertState` 不可变：每一步产出新对象。
    `run_once` 的九步里状态要能对比「改动前」与「改动后」。
    """
    base = _state(meili_down=ItemState(notified_at=NOW))
    added = base.with_item("disk_low", ItemState(notified_at=NOW))
    removed = base.without_item("meili_down")

    assert set(base.items) == {"meili_down"}
    assert set(added.items) == {"meili_down", "disk_low"}
    assert removed.items == {}


# ── 判据 9 的 grep 版本：原子写的实现方式 ─────────────────────


def test_源码里有os_replace而不是write_text直接写目标() -> None:
    """静态守卫：`save_state` 必须经 `os.replace`。

    上面的用例用 monkeypatch 验证了行为，这条验证**实现路径**——
    两者都要：行为用例只能覆盖它构造的那一种中断，而静态断言能拦住
    「有人图省事改成 `target.write_text`」这个动作本身。
    """
    source = (
        Path(__file__).resolve().parent.parent / "kb" / "alerts" / "state.py"
    ).read_text(encoding="utf-8")
    assert "os.replace(tmp, target)" in source
    # `target.write_text` 出现即违规；`tmp.write_text` 是正确写法。
    assert "target.write_text" not in source
