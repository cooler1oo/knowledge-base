"""备份层的纯逻辑单测：保留策略、路径拼接、调度判断、失败判据（E-24）。

## 为什么这些能单测，而「备份能不能跑通」不能

`run_backup()` 要起 `pg_dump` 与 `restic` 子进程、要连真库。这些在 CI 与开发机
上都没有，硬测只能塞一堆 mock，而 mock 过的 `pg_dump` 证明不了任何事。

**所以这个文件只覆盖「决策」**：给定一组输入，函数该返回什么。真机执行的部分
记录在 `docs/tech/2026-11-29-E-24备份设计.md` 的实测一节。

## 三条测试不 mock 外部命令，而是把「解析」拆出来测

`_parse_backup_json` / `_parse_forget_dry_run` / `_parse_snapshot_count` /
`_count_toc_entries` 都是纯字符串函数。它们的输入就是 restic 真实输出
（下面几处样本是平板实测抓下来的原文），所以测它们等于测「真输出能不能解对」，
比 mок 掉 subprocess 再构造假 CompletedProcess 更接近真相。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kb.backup import config
from kb.backup.proc import parse_major_version
from kb.backup.runner import (
    BackupError,
    BackupOptions,
    _count_forgotten,
    _count_toc_entries,
    _parse_backup_json,
    _parse_forget_dry_run,
    _parse_snapshot_count,
    last_success_age_hours,
    record_failure,
)
from kb.backup.scheduler import (
    is_due,
    is_stale,
    minutes_since_attempt,
    retry_allowed,
    should_run_now,
)
from kb.backup.state import BackupState, load_state, save_state

# ── 保留策略常量 ─────────────────────────────────────────────


def test_保留策略与技术方案一致() -> None:
    """7 天 / 4 周 / 6 月，与技术方案 §6.5「清理 7 天前 dump」同一口径。

    这条断言存在的理由不是「怕写错数字」，是**防止有人只改一处**：
    本地 dump 清理窗口（`DUMP_KEEP_DAYS`）与 restic 日级快照（`KEEP_DAILY`）
    必须相等，否则两边会在某一天同时清空，而各自都「工作正常」。
    """
    assert config.KEEP_DAILY == 7
    assert config.KEEP_WEEKLY == 4
    assert config.KEEP_MONTHLY == 6
    assert config.DUMP_KEEP_DAYS == config.KEEP_DAILY


def test_备份文件名只含日期所以同一天重跑会覆盖() -> None:
    """同一天不同时刻必须得到**同一个文件名**。

    若名字带时分秒，一天重启几次就有几个 dump，而它们内容几乎相同；
    7 天清理窗口内的磁盘占用不可预测，且「今天到底备没备过」看不出唯一答案。
    """
    morning = datetime(2026, 11, 29, 1, 0, tzinfo=timezone.utc)
    night = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)
    assert config.dump_filename(morning) == config.dump_filename(night)
    assert config.dump_filename(morning) == "kb-2026-11-29.dump"


def test_备份文件名按北京时间取日期而不是UTC() -> None:
    """UTC 22:30 已经是北京时间次日 06:30，用 UTC 日期会写错一天。

    容器内系统时区实测是 UTC。这个用例锁的是「22:30 本地时间跑」这条约束：
    `2026-11-29T22:30+08:00` 是 UTC 的 `14:30`，两边都是同一天，看不出差别；
    真正能区分的时刻是 UTC 的 16:00 之后——那时北京已经是第二天。
    """
    utc_night = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)  # 北京 11-30 04:00
    assert config.dump_filename(utc_night) == "kb-2026-11-30.dump"


def test_磁盘预检取下限与倍数中较大者() -> None:
    """库只有 8.6 MB 时绝对下限（2 GiB）起作用；库很大时倍数起作用。

    只用绝对值会在库变大后失效，只用相对值会在库很小时放过「磁盘只剩 100 MB」
    这种必死的局面。
    """
    tiny = 9 * 1024 * 1024  # 实测 kb 库 8662 kB
    assert config.required_free_bytes(tiny) == config.FREE_RESERVE_MIN_BYTES

    huge = 500 * 1024 * 1024
    assert config.required_free_bytes(huge) == huge * config.FREE_RESERVE_MULTIPLIER


def test_人话字节数() -> None:
    assert config.human_bytes(0) == "0 B"
    assert config.human_bytes(512) == "512 B"
    assert config.human_bytes(32123) == "31.4 KB"
    assert config.human_bytes(161 * 1024**3) == "161.0 GB"


def test_restic环境变量清掉残留的仓库路径与代理() -> None:
    """两条都不能漏，各自会导致「两个仓库都工作正常，只是数据对不上」。

    - 残留 `RESTIC_REPOSITORY`：备份写 A 而 `forget --prune` 删 B
    - 残留 `HTTP_PROXY`：sftp/s3 后端被塞进代理，表现为「连不上异地副本」

    `RESTIC_PASSWORD` 用环境变量传而不是命令行参数：`ps aux` 里命令行对
    所有进程可见，而密码文件是 600。
    """
    import os

    from kb.backup.runner import _restic_env

    saved = {}
    for key in ("RESTIC_REPOSITORY", "HTTP_PROXY", "https_proxy"):
        saved[key] = os.environ.get(key)
    os.environ["RESTIC_REPOSITORY"] = "/somewhere/else"
    os.environ["HTTP_PROXY"] = "http://127.0.0.1:7890"
    os.environ["https_proxy"] = "http://127.0.0.1:7890"
    try:
        env = _restic_env("secret")
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    assert env["RESTIC_PASSWORD"] == "secret"
    assert "RESTIC_REPOSITORY" not in env
    assert "HTTP_PROXY" not in env
    assert "https_proxy" not in env


def test_远端仓库路径不做本地目录操作() -> None:
    """`sftp:host:/path` 不能当本地路径 `mkdir`——技术方案 §6.5 的异地副本要用它。"""
    assert config.is_local_repo(Path("/backups/restic")) is True
    assert config.is_local_repo(Path("sftp:windows-pc:/backups/kb")) is False
    assert config.is_local_repo(Path("C:/backups")) is True
    assert config.expand_repo(Path("sftp:host:/x")).as_posix() == "sftp:host:/x"


# ── 本地 dump 清理 ───────────────────────────────────────────


def test_只清理超过保留期的dump_且只认kb前缀(tmp_path: Path) -> None:
    """两个条件都不能放宽：

    - 不按时间：昨天刚备的文件会被删掉，等于「先删源再备份」
    - 不按前缀：dump 目录可能被别的工具用过，`*.dump` 通配会误删别人的产物
    """
    import os

    fresh = tmp_path / "kb-2026-11-29.dump"
    fresh.write_bytes(b"x")
    stale = tmp_path / "kb-2026-11-01.dump"
    stale.write_bytes(b"x")
    other = tmp_path / "other-tool.dump"
    other.write_bytes(b"x")

    old = (datetime.now() - timedelta(days=10)).timestamp()
    os.utime(stale, (old, old))
    os.utime(other, (old, old))

    removed = config.dump_candidates(tmp_path, keep_days=7)
    assert removed == [stale], "只有超过 7 天的 kb-*.dump 该被清理"


def test_不存在的dump目录返回空列表(tmp_path: Path) -> None:
    """首次备份前 dump 目录还不存在。这里抛异常会让「第 5 步」在第一次就跑挂。"""
    assert config.dump_candidates(tmp_path / "nope") == []


# ── 版本选择 ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("pg_dump (PostgreSQL) 18.7 (Debian 17.12-0+deb13u1)", 18),
        ("pg_dump (PostgreSQL) 17.12", 17),
        ("pg_dump (PostgreSQL) 9.6.24", 9),
        ("", None),
        ("no digits here", None),
    ],
)
def test_解析客户端主版本号(text: str, expected: int | None) -> None:
    """`pg_dump` 拒绝连比自己新的服务端（实测 `server version mismatch`），
    所以要按版本挑客户端——挑的前提是能读出主版本号。"""
    assert parse_major_version(text) == expected


# ── restic 输出解析（样本是平板实测原文）────────────────────


def test_解析restic_backup的NDJSON取summary行() -> None:
    """真实输出是逐行 JSON（进度 + 摘要），必须逐行解析。

    整段当一个 JSON 会失败；失败后若退回正则匹配，就会把别处的
    `"snapshot_id"` 字样当成结果。样本来自平板实测（restic 0.18.0）。
    """
    stdout = (
        '{"message_type":"status","percent_done":1,"total_files":1,'
        '"files_done":1,"total_bytes":6,"bytes_done":6}\n'
        '{"message_type":"summary","files_new":1,"files_changed":0,'
        '"data_added":2399,"data_added_packed":1832,"total_files_processed":1,'
        '"snapshot_id":"fe1d0e4c5157239a8020e74f2e0ebaef7c6eb153eb70bd566ea1f4a7cb576a9c"}\n'
    )
    snapshot_id, added = _parse_backup_json(stdout)
    assert snapshot_id == (
        "fe1d0e4c5157239a8020e74f2e0ebaef7c6eb153eb70bd566ea1f4a7cb576a9c"
    )
    assert added == 1832, "优先取 data_added_packed（实际占用磁盘的字节）"


def test_没有summary行时返回None而不是猜() -> None:
    """只看到进度行时绝不能编一个 id 出来——那会让「快照写成功了吗」
    变成一个永远为真的判断。"""
    stdout = '{"message_type":"status","percent_done":0.5}\n'
    assert _parse_backup_json(stdout) == (None, 0)


def test_解析forget_dry_run的remove数组() -> None:
    """`forget --dry-run --json` 输出是一个顶层数组，每个元素一组 keep/remove。"""
    stdout = (
        '[{"tags":["kb-daily"],"host":"localhost","paths":["/backups/dump"],'
        '"keep":[{"id":"aaa"}],"remove":[{"id":"bbb"},{"id":"ccc"}]},'
        '{"tags":["kb-daily"],"host":"localhost","paths":["/other"],'
        '"keep":[],"remove":[{"id":"ddd"}]}]'
    )
    assert _parse_forget_dry_run(stdout) == 3


def test_空仓库的forget_dry_run输出是空数组() -> None:
    """实测：空仓库时 restic 打印 `[]`。返回 0 而不是抛。"""
    assert _parse_forget_dry_run("[]") == 0
    assert _parse_forget_dry_run("") == 0


def test_解析快照数() -> None:
    assert _parse_snapshot_count("[]") == 0
    assert _parse_snapshot_count('[{"id":"a"},{"id":"b"}]') == 2
    assert _parse_snapshot_count("not json") == 0


def test_数forget删掉的快照() -> None:
    """空仓库时 restic 打印 `no snapshots to remove`，所以只能数 `removed snapshot` 行。"""
    assert _count_forgotten("no snapshots to remove\n") == 0
    assert (
        _count_forgotten(
            "removed snapshot 11111111\nremoved snapshot 22222222\nused 0 duplicates\n"
        )
        == 2
    )


def test_TOC条目数不采用pg_dump自述的数字() -> None:
    """`pg_restore --list` 的头注释里有 `TOC Entries: 93`，那是 pg_dump **自称**的
    数字；真实条目数是 89（平板实测）。用自述数字等于信一个空壳 dump 的自我声明。

    平板上 `pg_restore --list` 的真实输出片段：
    ```
    ;
    ; Archive created at 2026-11-29 10:48:34 UTC
    ;     dbname: kb
    ;     TOC Entries: 93
    ;;
    ; Selected TOC Entries:
    ;
    216; 1259 16385 TABLE public items kb
    ```
    """
    listing = (
        ";\n"
        "; Archive created at 2026-11-29 10:48:34 UTC\n"
        ";     dbname: kb\n"
        ";     TOC Entries: 93\n"
        ";     Compression: gzip\n"
        ";\n"
        ";\n"
        "; Selected TOC Entries:\n"
        ";\n"
        "216; 1259 16385 TABLE public items kb\n"
        "217; 1259 16386 TABLE public attachments kb\n"
        "3300; 0 0 ACL - public SCHEMA public kb\n"
    )
    assert _count_toc_entries(listing) == 3


def test_空输出零条目() -> None:
    assert _count_toc_entries("") == 0
    assert _count_toc_entries(";\n; nothing\n") == 0


# ── 状态文件 ─────────────────────────────────────────────────


def test_状态文件读回来与写进去一致(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state = BackupState(
        last_success="2026-11-29T02:49:00+00:00",
        last_attempt="2026-11-29T02:49:00+00:00",
        last_snapshot="abc123",
        attempts_date="2026-11-29",
        attempts_count=2,
    )
    save_state(state, path)
    loaded = load_state(path)
    assert loaded.last_success == state.last_success
    assert loaded.last_snapshot == "abc123"
    assert loaded.attempts_count == 2


def test_状态文件损坏时退回空状态而不是抛(tmp_path: Path) -> None:
    """这个文件是辅助信息。它损坏时最坏后果是「多跑一次备份」；
    抛异常会让调度线程每次 tick 崩一次，那才是真故障。"""
    path = tmp_path / "state.json"
    path.write_text("{ this is not json", encoding="utf-8")
    state = load_state(path)
    assert state.last_success is None
    assert state.consecutive_failures == 0


def test_状态文件不存在时退回空状态(tmp_path: Path) -> None:
    assert load_state(tmp_path / "nope.json").last_success is None


def test_写状态是原子的不留半成品(tmp_path: Path) -> None:
    """必须原子：节拍线程写这个文件时 `load_state` 可能在另一个线程里读。
    非原子写会留一个「已清空但未写入」的窗口，读到的空文件会让调度以为
    「从未备份过」并立刻重跑一次备份。"""
    path = tmp_path / "state.json"
    save_state(BackupState(last_success="2026-11-29T00:00:00+00:00"), path)
    assert not (tmp_path / "state.json.tmp").exists(), "临时文件必须已被 os.replace 掉"


# ── 调度判断 ─────────────────────────────────────────────────


def _state_ok(hours_ago: float, *, now: datetime) -> BackupState:
    at = (now - timedelta(hours=hours_ago)).isoformat()
    return BackupState(last_success=at, last_attempt=at)


def test_未到2230不跑() -> None:
    """22:30 之前的 tick 一律不跑——否则早上开机就备一次，
    22:30 那次会因为「今天已成功」被跳过，实际执行时刻就漂到早上了。
    """
    now = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)  # 北京 18:00
    state = _state_ok(2, now=now)  # 2 小时前成功过，不到 26 小时，不 stale
    assert is_due(state, now) is False
    run, reason = should_run_now(state, now)
    assert run is False
    assert "还没到执行时刻" in reason or "已备份过" in reason


def test_到了2230且今天没备过就跑() -> None:
    """22:30 北京时间 = UTC 14:30。"""
    now = datetime(2026, 11, 29, 14, 40, tzinfo=timezone.utc)
    # 昨天 22:30 成功过，距今约 24 小时（不到 26），所以走「到点」这条
    yesterday = datetime(2026, 11, 28, 14, 30, tzinfo=timezone.utc)
    state = BackupState(last_success=yesterday.isoformat())
    assert is_due(state, now) is True
    run, reason = should_run_now(state, now)
    assert run is True
    assert "22:30" in reason


def test_今天已经成功过就不再跑_即使已过2230() -> None:
    now = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)  # 北京 23:00
    today = datetime(2026, 11, 29, 14, 35, tzinfo=timezone.utc)  # 北京 22:35
    state = BackupState(last_success=today.isoformat())
    assert is_due(state, now) is False


def test_超过26小时没成功就补跑_即使还没到2230() -> None:
    """这条是「停机多天」的兜底。没有它，平板关机三天再开，
    要等到当天 22:30 才开始备份——而用户可能白天就把它关了。
    """
    now = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)  # 北京 10:00
    state = _state_ok(30, now=now)  # 30 小时前成功
    assert is_stale(state, now) is True
    run, reason = should_run_now(state, now)
    assert run is True
    assert "补跑" in reason
    assert "30 小时" in reason


def test_从未成功过算stale() -> None:
    now = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)
    state = BackupState()
    assert is_stale(state, now) is True
    run, reason = should_run_now(state, now)
    assert run is True
    assert "从未成功" in reason


def test_刚过25小时不算stale_因为阈值是26() -> None:
    """26 而不是 24：给「22:30 跑、跑 20 分钟」和「平板白天离线一段」留余量。
    用 24 会让正常的「一天一次」偶尔触发补跑。
    """
    now = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)
    state = _state_ok(25, now=now)
    assert is_stale(state, now) is False


def test_失败后30分钟内不重试() -> None:
    """没有这个间隔，节拍线程会每 60 秒重试一次，一天 1440 条同样的错误日志，
    真正的问题被淹掉。
    """
    now = datetime(2026, 11, 29, 3, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(minutes=5)).isoformat()
    state = BackupState(
        last_attempt=recent,
        last_error="[precheck] 连不上数据库",
        attempts_date="2026-11-29",
        attempts_count=1,
    )
    assert retry_allowed(state, now) is False

    later = now + timedelta(minutes=40)
    assert retry_allowed(state, later) is True


def test_跳过日志能说清还要等多久() -> None:
    """`minutes_since_attempt` 存在只为这一件事。

    之前跳过日志写的是「%d 分钟内刚试过（间隔 %d 分钟）」，两个参数填的是同
    一个常量——看日志的人无法判断「下一次什么时候会再试」。真机跑出这条
    日志之后才发现的。
    """
    now = datetime(2026, 11, 29, 3, 0, tzinfo=timezone.utc)
    state = BackupState(
        last_attempt=(now - timedelta(minutes=12)).isoformat(),
        attempts_date="2026-11-29",
        attempts_count=1,
    )
    assert minutes_since_attempt(state, now) == pytest.approx(12.0, abs=0.01)
    assert minutes_since_attempt(BackupState(), now) is None


def test_跨天后重试间隔不再限制() -> None:
    """昨天的失败不该挡住今天 22:30 的备份。"""
    now = datetime(2026, 11, 29, 14, 31, tzinfo=timezone.utc)
    state = BackupState(
        last_attempt=datetime(2026, 11, 28, 14, 35, tzinfo=timezone.utc).isoformat(),
        last_error="[dump] pg_dump 失败",
        attempts_date="2026-11-28",
        attempts_count=1,
    )
    assert state.attempts_today(now) == 0
    assert retry_allowed(state, now) is True


def test_今天失败过但还没到26小时会说明原因() -> None:
    """「今天试过但没成功」与「已经备过了」要能区分——
    前者要人看一眼，后者是正常状态。
    """
    now = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)
    state = BackupState(
        last_success=None,
        last_attempt=(now - timedelta(hours=1)).isoformat(),
        last_error="[dump] pg_dump 失败（exit 1）",
        attempts_date="2026-11-29",
        attempts_count=1,
    )
    # 从未成功过 → stale 为真，所以会跑。这是对的：第一次部署时不该等。
    run, reason = should_run_now(state, now)
    assert run is True
    assert "从未成功" in reason


def test_失败记录不清掉上次成功时间() -> None:
    """昨天成功过就是成功过。清掉会让「26 小时没成功就补跑」失去参照。"""
    now = datetime(2026, 11, 29, 3, 0, tzinfo=timezone.utc)
    previous = (now - timedelta(hours=10)).isoformat()
    state = BackupState(last_success=previous, last_snapshot="abc")
    failure = BackupError("dump", "pg_dump 失败")
    updated = record_failure(
        failure, options=BackupOptions(state_file=None), state=state, now=now
    )
    assert updated.last_success == previous
    assert updated.last_snapshot == "abc"
    assert updated.consecutive_failures == 1
    assert "pg_dump 失败" in (updated.last_error or "")


def test_上次成功时长计算() -> None:
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    state = BackupState(last_success=(now - timedelta(hours=3)).isoformat())
    assert last_success_age_hours(state, now=now) == pytest.approx(3.0, abs=0.01)
    assert last_success_age_hours(BackupState(), now=now) is None


# ── 断言「不做什么」的护栏 ───────────────────────────────────


def test_dry_run不是成功备份() -> None:
    """`--dry-run` 只证明「能导出来」，没写进仓库。记成成功会让
    「26 小时没成功就补跑」被一次试跑骗过去——试跑之后的 26 小时里
    真正的备份一次都不会跑。

    这条用代码事实断言：`run_backup` 的 dry_run 分支必须在写状态之前返回。
    """
    import inspect

    from kb.backup import runner

    source = inspect.getsource(runner.run_backup)
    dry_branch = source.index("if opts.dry_run:")
    save_call = source.index("save_state(updated, state_path)")
    assert dry_branch < save_call, "dry_run 分支必须在 save_state 之前返回"
    # 该分支内必须出现 return，且位置在 save_state 之前
    assert "return BackupResult(" in source[dry_branch:save_call]


def test_预检在导出之前跑() -> None:
    """顺序不能换：预检失败时不该已经动过 dump 目录。
    技术方案的陷阱是「备份看起来跑了」，而先 dump 后预检会让
    「磁盘不够」在写完半个文件之后才被发现。"""
    import inspect

    from kb.backup import runner

    source = inspect.getsource(runner.run_backup)
    assert source.index("precheck(opts)") < source.index("dump_database(opts")
