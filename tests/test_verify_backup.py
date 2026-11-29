"""恢复演练的纯逻辑单测（E-25）。

## 为什么只测「决策」，不测「演练能不能跑通」

`run_verify()` 要起 `restic` 与 `pg_restore`、要建真库、要连生产库。这些在 CI
与开发机上都没有。它的验证方式是**真机跑一遍**，记录在
`docs/tech/2026-11-29-E-24备份设计.md` 的「恢复演练（E-25）」一节。

**但这个文件盖的是最该盖的部分**：`compare_table()` 是这套脚本的判据核心。
一个永远返回「一致」的比对函数，会让整个演练变成一场表演——比没有演练更糟，
因为它给出的是「已验证」的错觉。

所以下面三条覆盖了比对函数的全部三态：一致 / 不一致 / 表缺失。另外把
「行数相同但内容不同」单独拎出来测，因为那是最隐蔽的一类，而它恰好是
`item_kinds` 这种种子数据唯一会坏的方式。

## 样本不是编的

`_SNAPSHOTS_JSON` 是平板实测抓下来的 `restic snapshots --json` 原文（两条
快照，含 `summary` 与 `parent` 字段）。`item_kinds` 的行文本也是实测从
`psql` 拿到的 `json_build_array` 输出。用真样本测解析，等于测「真输出能不能
解对」——比构造一个理想化的假样本更接近真相。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kb.backup import config
from kb.backup.runner import BackupError
from kb.backup.verify import (
    COMPARED_TABLES,
    CONTENT_TABLES,
    VERIFY_DB_PREFIX,
    CleanupPlan,
    SnapshotInfo,
    TableVerdict,
    VerifyOptions,
    VerifyReport,
    assert_verify_db_name,
    cleanup_plan,
    compare_table,
    content_query,
    count_query,
    display_width,
    find_dump_file,
    latest_snapshot,
    make_verify_db_name,
    parse_snapshots,
    pick_snapshot,
    quote_ident,
    render_verdicts,
    run_cleanup,
)

# ── 实测样本 ─────────────────────────────────────────────────

#: 平板实测的 `restic snapshots --tag kb-daily --json` 原文（2026-11-29）。
#: 保留原始缩进与全部字段：包括本项目不用的 `tree` / `summary` / `parent`，
#: 因为「多一个字段会不会让它解析失败」正是要测的东西。
_SNAPSHOTS_JSON = """
[{"time":"2026-11-29T02:48:34.889278679Z","tree":"a58efee2c8b546dd","paths":["/backups/dump"],"hostname":"localhost","username":"root","tags":["kb-daily"],"program_version":"restic 0.18.0","summary":{"files_new":1,"data_added":33560},"id":"82c825ad37caae718776a482a127697fd35451d47a5ad675a3ce0f56bba3fb2c","short_id":"82c825ad"},
 {"time":"2026-11-29T03:12:32.85170688Z","parent":"4b4a230ea2d3f9c3","tree":"99d56317d2f79889","paths":["/backups/dump"],"hostname":"localhost","username":"root","tags":["kb-daily"],"program_version":"restic 0.18.0","summary":{"files_new":0,"data_added":33578},"id":"ff4eb717efae72cc479d4bade8a6e0d9b410f78a54fb319635d35f515fe65200","short_id":"ff4eb717"}]
"""

#: 实测的 `item_kinds` 逐行文本（`json_build_array` 输出，5 列）。
_ITEM_KINDS_ROWS = (
    '["article", "文章", "true", "1", "2026-11-26T13:56:47.422350"]',
    '["file", "文件", "true", "5", "2026-11-26T13:56:47.422350"]',
    '["image", "图片", "true", "4", "2026-11-26T13:56:47.422350"]',
    '["image_text", "图文", "true", "2", "2026-11-26T13:56:47.422350"]',
    '["link", "链接", "true", "8", "2026-11-26T13:56:47.422350"]',
    '["project", "项目", "true", "7", "2026-11-26T13:56:47.422350"]',
    '["text", "纯文字", "true", "6", "2026-11-26T13:56:47.422350"]',
    '["video", "视频", "true", "3", "2026-11-26T13:56:47.422350"]',
)

_NOW = datetime(2026, 11, 29, 3, 51, 40, tzinfo=timezone.utc)


# ── 表清单 ───────────────────────────────────────────────────


def test_比对表清单就是判据要求的八张() -> None:
    """八张表，一个不多一个不少。

    这条断言的作用不是「怕写错名字」，是**防止清单被悄悄改短**：少一张表，
    演练照样通过、照样打印「8 张表全部一致」——只要 `COMPARED_TABLES` 和
    报告里的数字来自同一个常量，改短了不会有任何报错。所以在这里钉死名单。
    """
    assert COMPARED_TABLES == (
        "items",
        "attachments",
        "tags",
        "item_kinds",
        "settings",
        "jobs",
        "domain_type_rules",
        "queries",
    )
    assert len(COMPARED_TABLES) == len(set(COMPARED_TABLES)), "表名有重复"


def test_种子表必须逐行比内容而不是只比行数() -> None:
    """`item_kinds` 在内容比对清单里。

    它是种子数据，8 行几乎不会变——行数比对对它的保护等于零。实测造过一个
    「行数不变、`video` 的 `sort_order` 从 3 改成 99」的不一致，只有内容比对
    抓得到。
    """
    assert "item_kinds" in CONTENT_TABLES
    # 内容比对的表必须是比对表清单的子集，否则跑完 8 张表也不会碰它
    assert set(CONTENT_TABLES) <= set(COMPARED_TABLES)


# ── 比对函数：三种情形 ──────────────────────────────────────


def test_行数一致时判为一致() -> None:
    verdict = compare_table("items", production_count=1, restored_count=1)
    assert verdict.ok is True
    assert verdict.table == "items"
    assert verdict.production == 1
    assert verdict.restored == 1
    assert verdict.detail == ""


def test_行数不一致时判为不一致且说清差多少() -> None:
    """`detail` 必须带两边的数字和差值。

    只说「不一致」等于让人自己去数——而本脚本的用户非技术背景，
    还得知道差的是「多了」还是「少了」，因为这两种情况的解读完全不同。
    """
    verdict = compare_table("items", production_count=2, restored_count=1)
    assert verdict.ok is False
    assert "2" in verdict.detail and "1" in verdict.detail
    assert "少 1 行" in verdict.detail


def test_恢复库多出数据时也报不一致且方向说得对() -> None:
    """恢复库**多**于生产库同样是不一致。

    这不是理论情形：往临时库里导入两次（上一次演练的残库没删掉，撞名重试
    绕开了它——但那一次演练验的是它）就会出现。
    """
    verdict = compare_table("tags", production_count=0, restored_count=2)
    assert verdict.ok is False
    assert "多 2 行" in verdict.detail


def test_表在恢复库里缺失时判为不一致并指出备份不完整() -> None:
    """`restored_count=None` 意味着这张表读不到（通常是不存在）。

    结论要说「备份不完整」而不是「行数不同」：前者指向「dump 太旧/损坏」，
    后者指向「备份与现在的时间差」。处置完全不同。
    """
    verdict = compare_table("jobs", production_count=1, restored_count=None)
    assert verdict.ok is False
    assert "没有这张表" in verdict.detail


def test_生产库读不到时判为不一致但归因为环境问题() -> None:
    """生产库读不到不是备份的错，`detail` 必须这么说。

    若把它写成「备份有问题」，人会去查仓库——而真正该查的是 PG 连不连得上。
    """
    verdict = compare_table("settings", production_count=None, restored_count=1)
    assert verdict.ok is False
    assert "环境问题" in verdict.detail


def test_两边都读不到时判为不一致() -> None:
    """两边都缺同一张表 → 这个库根本不是本项目的库，绝不能算通过。"""
    verdict = compare_table("queries", production_count=None, restored_count=None)
    assert verdict.ok is False


# ── 比对函数：行数相同但内容不同（最关键一类） ──────────────


def test_内容完全一致时判为一致且标记为逐行内容() -> None:
    verdict = compare_table(
        "item_kinds",
        production_count=8,
        restored_count=8,
        production_rows=_ITEM_KINDS_ROWS,
        restored_rows=_ITEM_KINDS_ROWS,
    )
    assert verdict.ok is True
    assert verdict.mode == "逐行内容"


def test_行数相同但内容不同必须报不一致() -> None:
    """**本文件最重要的一条。**

    行数都是 8，只有 `video` 的 `sort_order` 从 3 变成 99。任何只看行数的
    检查都会放行。这条用例锁的是「`item_kinds` 是真比内容，不是走个形式」。
    """
    tampered = tuple(
        row.replace('"video", "视频", "true", "3"', '"video", "视频", "true", "99"')
        for row in _ITEM_KINDS_ROWS
    )
    assert tampered != _ITEM_KINDS_ROWS  # 确认真的改到了

    verdict = compare_table(
        "item_kinds",
        production_count=8,
        restored_count=8,
        production_rows=tampered,
        restored_rows=_ITEM_KINDS_ROWS,
    )
    assert verdict.ok is False
    # 行数两边都是 8——这正是「行数指标看不出差别」的含义
    assert verdict.production == 8
    assert verdict.restored == 8
    assert "行数相同" in verdict.detail
    # 差异必须能被定位到具体那一行，否则人得手工 diff 八行 JSON
    assert "99" in verdict.detail or "video" in verdict.detail


def test_内容比对的行顺序不影响结论() -> None:
    """SQL 的 `order by` 只保证这一次的顺序，比对的是结果**集合**。

    生产库与恢复库在同一条 SQL 下也可能给出不同物理顺序（VACUUM 之后就有
    差别）。不做集合语义处理的话，这会变成一个每天都在报的假警报——而假警报
    会训练人忽略红色，比不检查更糟。
    """
    verdict = compare_table(
        "item_kinds",
        production_count=8,
        restored_count=8,
        production_rows=tuple(reversed(_ITEM_KINDS_ROWS)),
        restored_rows=_ITEM_KINDS_ROWS,
    )
    assert verdict.ok is True


def test_内容比对时行数不同直接判不一致不再拉内容() -> None:
    """调用方在行数已不同时传空 rows，结论必须来自行数而不是「内容看起来一样」。"""
    verdict = compare_table(
        "item_kinds",
        production_count=9,
        restored_count=8,
        production_rows=(),
        restored_rows=(),
    )
    assert verdict.ok is False
    assert verdict.production == 9 and verdict.restored == 8


# ── 临时库命名 ───────────────────────────────────────────────


def test_临时库名带北京时间戳() -> None:
    """容器时区是 UTC，而人按北京时间读日志。

    `2026-11-29T03:51:40Z` 是北京时间 11:51:40。名字里必须是 `115140`，
    否则「凌晨 3 点跑的那次」在名字里写成前一天的 19 点。
    """
    name = make_verify_db_name(_NOW)
    assert name == f"{VERIFY_DB_PREFIX}20261129_115140"


def test_临时库名以约定前缀开头() -> None:
    """前缀是防呆的一半：`assert_verify_db_name` 只认它。"""
    assert make_verify_db_name(_NOW).startswith(VERIFY_DB_PREFIX)


def test_同一时刻两次调用名字相同因此需要撞名重试() -> None:
    """同名前缀 + `attempt` 后缀构成「不重复」的机制，两条都要成立。"""
    assert make_verify_db_name(_NOW) == make_verify_db_name(_NOW, attempt=0)
    assert (
        make_verify_db_name(_NOW, attempt=1) == f"{VERIFY_DB_PREFIX}20261129_115140_2"
    )


def test_撞名重试号从2开始而不是1() -> None:
    """第 1 次成功的名字没有后缀；重试若也用 `_1`，看日志的人会以为那是第一次。

    「编号与第几次尝试差一」是个廉价但真实的误导，所以单独钉住。
    """
    first = make_verify_db_name(_NOW)
    assert first == f"{VERIFY_DB_PREFIX}20261129_115140"
    assert make_verify_db_name(_NOW, attempt=1) == first + "_2"
    assert make_verify_db_name(_NOW, attempt=2) == first + "_3"


def test_不同时刻得到的名字不同() -> None:
    """并发演练靠时间戳区分。秒级足够：一次演练 4~5 秒，真正撞上时还有重试。"""
    later = _NOW + timedelta(seconds=61)
    assert make_verify_db_name(_NOW) != make_verify_db_name(later)


def test_全部重试号都合法() -> None:
    """重试到第 10 次也必须过得了 `assert_verify_db_name` 的格式校验。

    漏了这条的话，撞名重试会在一半的时候被自己的防呆拦住——而那时人正好在
    处理「临时库堆积」这件更麻烦的事。
    """
    for attempt in range(10):
        assert_verify_db_name(make_verify_db_name(_NOW, attempt=attempt))


# ── 防呆断言 ────────────────────────────────────────────────


def test_传入生产库名要抛异常() -> None:
    """**判据 1 的核心防线。**

    `pg_restore -d kb` 会用昨天的数据覆盖今天，撞主键报一半、改掉一半，
    而覆盖之后没有任何备份能救回来。所以这一条必须是硬失败。
    """
    with pytest.raises(BackupError) as excinfo:
        assert_verify_db_name("kb", production="kb")
    assert "生产库" in excinfo.value.detail
    # 错误信息要带上「改成什么才对」，否则看到报错的人不知道下一步
    assert VERIFY_DB_PREFIX in excinfo.value.detail


def test_生产库名大小写不同也要拦() -> None:
    """PG 的库名大小写敏感，但人的手滑不敏感：`KB` 与 `kb` 在报错文本里
    看起来是同一个东西，而一个手滑的大写会绕过检查。"""
    with pytest.raises(BackupError):
        assert_verify_db_name("KB", production="kb")


def test_不以约定前缀开头的名字要抛异常() -> None:
    """防的是 `postgres` / `template1` / 随手一个库名。"""
    for bad in ("postgres", "template1", "kb_restore_test", "kbtest"):
        with pytest.raises(BackupError):
            assert_verify_db_name(bad, production="kb")


def test_缺时间戳的名字要抛异常() -> None:
    """没有时间戳的名字会被下一次演练复用，于是比对到上一次残留的库。"""
    with pytest.raises(BackupError):
        assert_verify_db_name(f"{VERIFY_DB_PREFIX}foo", production="kb")


def test_合法临时库名不抛异常() -> None:
    for ok in (
        f"{VERIFY_DB_PREFIX}20261129_115140",
        f"{VERIFY_DB_PREFIX}20261129_115140_2",
        f"{VERIFY_DB_PREFIX}20261231_235959_10",
    ):
        assert_verify_db_name(ok, production="kb")


def test_默认生产库名与config口径一致() -> None:
    """`assert_verify_db_name` 的默认生产库名必须来自 config。

    硬编码 "kb" 会在库改名后失效，而那时防线是静默失效的——它照样通过，
    只是拦的是旧名字。
    """
    with pytest.raises(BackupError):
        assert_verify_db_name(config.DATABASE)


# ── SQL 拼接 ────────────────────────────────────────────────


def test_表名与列名会被加引号() -> None:
    assert quote_ident("items") == '"items"'


def test_非法标识符拒绝拼进SQL() -> None:
    """`CONTENT_TABLES` 是可编辑的字典，将来列名可能来自配置——那就是外部输入。"""
    for bad in ("items; drop table x", "items--", "1abc", "items)"):
        with pytest.raises(BackupError):
            quote_ident(bad)


def test_行数查询只读不写() -> None:
    """备份层不认识表结构，也不该改数据（`layer_rules.toml` 的延伸）。"""
    sql = count_query("items")
    assert sql == 'select count(*) from "items"'
    for banned in ("insert", "update", "delete", "drop", "alter"):
        assert banned not in sql.lower()


def test_内容查询用JSON数组而不是字符串拼接() -> None:
    """`display_name` 里出现制表符或换行时，拼接会把它拆成两行，
    比对结果就变成「行数不同」——一个错得离谱但看起来很像真的结论。
    """
    sql = content_query("item_kinds")
    assert "json_build_array" in sql
    assert '"display_name"' in sql
    # 时间列必须按 UTC 固定格式取，否则会话时区一变就天天报不一致
    assert "at time zone 'UTC'" in sql
    assert "'YYYY-MM-DD\"T\"HH24:MI:SS.US'" in sql
    for banned in ("insert", "update", "delete", "drop", "alter"):
        assert banned not in sql.lower()


def test_内容查询不含写语句() -> None:
    """`item_kinds` 的查询里一条写语句都没有。"""
    assert "select" in content_query("item_kinds").lower()


# ── 快照解析与选择 ──────────────────────────────────────────


def test_解析实测快照JSON() -> None:
    """真样本：含 `summary` / `parent` / `tree` 等本模块不用的字段。"""
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    assert len(snapshots) == 2
    assert snapshots[0].id.startswith("82c825ad")
    assert snapshots[0].short_id == "82c825ad"
    assert snapshots[0].paths == ("/backups/dump",)
    assert snapshots[1].short_id == "ff4eb717"


def test_解析纳秒精度的时间不抛异常() -> None:
    """restic 输出 9 位纳秒，`datetime.fromisoformat` 只认 6 位。

    不截断就会抛 `ValueError`，而「解析不了时间」会让 `latest` 退回按 id 排序
    ——于是演练可能验到的不是最新那条。
    """
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    assert snapshots[0].time is not None
    assert snapshots[0].time.year == 2026
    assert snapshots[0].time.tzinfo is not None


def test_空仓库返回空元组而不是抛异常() -> None:
    """空仓库是正常状态（新部署还没备过），不是错误。"""
    assert parse_snapshots("[]") == ()


def test_坏JSON返回空元组() -> None:
    """restic 版本变了、输出被截断——不该让演练崩在一个解析异常上。"""
    assert parse_snapshots("not json") == ()
    assert parse_snapshots("") == ()
    assert parse_snapshots('{"a": 1}') == ()


def test_跳过没有id的条目而不是整段失败() -> None:
    """restic 的 JSON 里多一个「不是快照」的对象时，跳过它比整段丢弃好。"""
    text = (
        '[{"id":"aaa111","short_id":"aaa111","paths":[]},'
        '{"short_id":"bbb222"},'
        '{"id":"ccc333","short_id":"ccc333","paths":[]}]'
    )
    snapshots = parse_snapshots(text)
    assert [s.short_id for s in snapshots] == ["aaa111", "ccc333"]


def test_latest选时间最新的那条() -> None:
    """`ff4eb717`（03:12）比 `82c825ad`（02:48）新。"""
    assert latest_snapshot(parse_snapshots(_SNAPSHOTS_JSON)).short_id == "ff4eb717"


def test_latest在空仓库上抛异常() -> None:
    with pytest.raises(BackupError):
        latest_snapshot(())


def test_按完整id选() -> None:
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    full = snapshots[0].id
    assert pick_snapshot(snapshots, full).short_id == "82c825ad"


def test_按短id选() -> None:
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    assert pick_snapshot(snapshots, "82c825ad").short_id == "82c825ad"


def test_按id前缀选() -> None:
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    assert pick_snapshot(snapshots, "82c8").short_id == "82c825ad"


def test_latest关键字与空字符串等价() -> None:
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    assert pick_snapshot(snapshots, "latest").short_id == "ff4eb717"
    assert pick_snapshot(snapshots, "").short_id == "ff4eb717"


def test_前缀歧义必须报错而不是随便选一条() -> None:
    """`ff` 同时匹配两条时，选哪一条都可能是用户没想选的那条，
    而演练结果会因此不同。让人补几位字符的成本远低于「验错了快照」。"""
    snapshots = (
        SnapshotInfo(id="ffaa1111", short_id="ffaa1111", time=None),
        SnapshotInfo(id="ffbb2222", short_id="ffbb2222", time=None),
    )
    with pytest.raises(BackupError) as excinfo:
        pick_snapshot(snapshots, "ff")
    assert "2 条" in excinfo.value.detail


def test_找不到的快照id要报错并列出可选项() -> None:
    snapshots = parse_snapshots(_SNAPSHOTS_JSON)
    with pytest.raises(BackupError) as excinfo:
        pick_snapshot(snapshots, "deadbeef")
    assert "82c825ad" in excinfo.value.detail
    assert "ff4eb717" in excinfo.value.detail


def test_在空仓库上选快照抛异常() -> None:
    with pytest.raises(BackupError):
        pick_snapshot((), "latest")


# ── 清理分支（--keep 与默认） ───────────────────────────────


def test_默认清理两项都清() -> None:
    plan = cleanup_plan(keep=False)
    assert plan == CleanupPlan(drop_database=True, remove_directory=True)


def test_keep时两项都保留() -> None:
    """`--keep` 的真实用途是「失败了想进去看看」：那时临时目录里躺着 dump，
    临时库里有导入到一半的数据，删掉就什么都没了。"""
    plan = cleanup_plan(keep=True)
    assert plan == CleanupPlan(drop_database=False, remove_directory=False)


def test_默认清理真的删了临时目录(tmp_path: Path) -> None:
    """`run_cleanup` 的实际行为，不只是计划对象。"""
    temp = tmp_path / "verify-20261129_115140"
    temp.mkdir()
    (temp / "x.dump").write_text("stub", encoding="utf-8")

    problems = run_cleanup(
        cleanup_plan(keep=False),
        db="kb_verify_20261129_115140",
        temp_dir=temp,
        drop_db=lambda _name: None,
    )
    assert problems == ()
    assert not temp.exists()


def test_keep时临时目录还在(tmp_path: Path) -> None:
    temp = tmp_path / "verify-20261129_115140"
    temp.mkdir()
    (temp / "x.dump").write_text("stub", encoding="utf-8")

    dropped: list[str] = []
    problems = run_cleanup(
        cleanup_plan(keep=True),
        db="kb_verify_20261129_115140",
        temp_dir=temp,
        drop_db=dropped.append,
    )
    assert problems == ()
    assert temp.exists(), "--keep 必须保留临时目录以便排查"
    assert dropped == [], "--keep 时不许删临时库"


def test_清理阶段不许抛异常只能记问题(tmp_path: Path) -> None:
    """`run_cleanup` 跑在 `finally` 里。在 `finally` 里抛异常会**吞掉原始错误**
    （Python 用新异常替换正在传播的那个），于是「导入失败」变成「删库失败」
    ——真正的信息没了。所以清理失败只能记为问题。
    """

    def boom(_name: str) -> None:
        raise BackupError("cleanup", "database is being accessed by other users")

    problems = run_cleanup(
        cleanup_plan(keep=False),
        db="kb_verify_20261129_115140",
        temp_dir=tmp_path / "nope",
        drop_db=boom,
    )
    assert len(problems) == 1
    assert "没删掉" in problems[0]


def test_清理删不存在的目录不报错(tmp_path: Path) -> None:
    problems = run_cleanup(
        cleanup_plan(keep=False),
        db=None,
        temp_dir=tmp_path / "已经不存在",
        drop_db=lambda _n: None,
    )
    assert problems == ()


# ── 报告渲染 ────────────────────────────────────────────────


def test_对比表有表头与八行() -> None:
    verdicts = tuple(
        compare_table(table, production_count=0, restored_count=0)
        for table in COMPARED_TABLES
    )
    text = render_verdicts(verdicts)
    lines = text.splitlines()
    assert "表名" in lines[0] and "生产库" in lines[0]
    assert "恢复库" in lines[0] and "一致?" in lines[0]
    assert len(lines) == 2 + len(COMPARED_TABLES)  # 表头 + 分隔线 + 8 行
    for table in COMPARED_TABLES:
        assert table in text


def test_对比表里一致与不一致分别显示() -> None:
    verdicts = (
        compare_table("items", production_count=1, restored_count=1),
        compare_table("tags", production_count=0, restored_count=2),
    )
    text = render_verdicts(verdicts)
    assert "一致" in text
    assert "不一致" in text


def test_中文按两列宽计算否则表格是歪的() -> None:
    """`items` 5 列宽，`item_kinds` 10 列宽，但「生产库」是 6 列宽而「表名」
    只有 4 列——按 `len()` 补空格，中日韩那一列永远对不齐。"""
    assert display_width("items") == 5
    assert display_width("生产库") == 6
    assert display_width("表名") == 4


def _display_columns(line: str) -> list[tuple[int, int, str]]:
    """把一行拆成 `(起列, 止列, 文本)`，列号按**显示宽度**算。

    直接按字符下标取子串是不行的：`表名` 占 2 个字符但 4 个显示列，两者不等。
    """
    out: list[tuple[int, int, str]] = []
    col = 0
    for char in line:
        width = display_width(char)
        out.append((col, col + width, char))
        col += width
    return out


def test_对比表每列起始位置对齐() -> None:
    """表格的判据是「每列从第几个显示列开始」，不是「每行总宽相等」。

    末列左对齐且行尾空格被 `rstrip` 掉，所以「一致」（4 宽）与「不一致」
    （6 宽）会让两行的总宽差 2——那是对齐正确的表现，不是错。

    真正的判据：从**分隔线**的连续 `-` 段取出四个列带，然后要求**每一行的
    所有非空白字符都落在某个列带之内**。若用 `len()` 补空格，中文表头
    `表名`（2 字符 4 显示列）会把「生产库」推到列带之外，这条断言立刻失败。
    """
    verdicts = (
        compare_table("items", production_count=1, restored_count=1),
        compare_table("item_kinds", production_count=8, restored_count=8),
        compare_table("tags", production_count=0, restored_count=2),
    )
    lines = render_verdicts(verdicts).splitlines()
    separator = lines[1]
    bands = [m.span() for m in re.finditer(r"-+", separator)]
    assert len(bands) == 4, f"分隔线应有 4 个列带，实际 {bands}"

    def in_band(start: int) -> bool:
        return any(low <= start < high for low, high in bands)

    for line in lines:
        for start, _end, char in _display_columns(line):
            if char.strip():
                assert in_band(start), (
                    f"字符 {char!r} 在第 {start} 显示列，不在任何列带 {bands} 内：{line!r}"
                )


def test_读不到的行数显示成人话而不是None() -> None:
    verdict = compare_table("jobs", production_count=1, restored_count=None)
    assert verdict.restored_cell() == "读不到"
    assert "None" not in render_verdicts((verdict,))


# ── 结论行 ──────────────────────────────────────────────────


def _report(
    verdicts: tuple[TableVerdict, ...], *, cleanup: tuple[str, ...] = ()
) -> VerifyReport:
    return VerifyReport(
        snapshot=SnapshotInfo(id="ff4eb717" + "0" * 56, short_id="ff4eb717", time=None),
        dump_path=Path("/tmp/x/kb-2026-11-29.dump"),
        toc_entries=89,
        temp_dir=Path("/tmp/verify-x"),
        verdicts=verdicts,
        cleanup_errors=cleanup,
    )


def test_全部一致时结论行的格式是规定的() -> None:
    """`✅ 恢复演练通过：8 张表全部一致，快照 ff4eb717`——格式固定，
    为的是能 `grep '✅'` 一行抓到结论。"""
    verdicts = tuple(
        compare_table(table, production_count=0, restored_count=0)
        for table in COMPARED_TABLES
    )
    report = _report(verdicts)
    assert report.ok is True
    assert report.summary_line() == "✅ 恢复演练通过：8 张表全部一致，快照 ff4eb717"


def test_任一不一致时结论行报失败并点名表() -> None:
    verdicts = tuple(
        compare_table(
            table,
            production_count=1,
            restored_count=1 if table != "items" else 2,
        )
        for table in COMPARED_TABLES
    )
    report = _report(verdicts)
    assert report.ok is False
    assert "❌" in report.summary_line()
    assert "items" in report.summary_line()
    assert report.failed_tables == ("items",)


def test_空比对结果不算通过() -> None:
    """一张表都没比就报「通过」是最坏的一种绿灯。

    这条防的是「循环因为某个原因没跑起来」——那时 `verdicts` 是空的，
    `all([])` 为 True，`ok` 就会是 True。
    """
    report = _report(())
    assert report.ok is False


def test_清理问题不影响数据结论但会出现在结论行里() -> None:
    """数据一致性已经验完了；残留的临时库是另一件事，但必须被说出来。"""
    verdicts = tuple(
        compare_table(table, production_count=0, restored_count=0)
        for table in COMPARED_TABLES
    )
    report = _report(verdicts, cleanup=("临时库 kb_verify_x 没删掉",))
    assert report.ok is True
    assert "没清干净" in report.summary_line()


def test_生产库自检行说清前后行数() -> None:
    verdicts = (compare_table("items", production_count=1, restored_count=1),)
    report = VerifyReport(
        snapshot=SnapshotInfo(id="a" * 64, short_id="aaaaaaaa", time=None),
        dump_path=Path("/tmp/kb.dump"),
        toc_entries=1,
        temp_dir=Path("/tmp/v"),
        verdicts=verdicts,
        production_guard=(1, 1),
    )
    line = report.guard_line()
    assert line is not None
    assert "1" in line and "未被改动" in line


def test_生产库行数变化时不说成演练动了生产库() -> None:
    """演练跑 5 秒，worker 完全可能在这期间处理一条条目。

    行数变了要说「可能是 worker」，不能诬告自己动了生产库——那会让人去查
    脚本，而真相是并发的业务写入。
    """
    verdicts = (compare_table("items", production_count=1, restored_count=1),)
    report = VerifyReport(
        snapshot=SnapshotInfo(id="a" * 64, short_id="aaaaaaaa", time=None),
        dump_path=Path("/tmp/kb.dump"),
        toc_entries=1,
        temp_dir=Path("/tmp/v"),
        verdicts=verdicts,
        production_guard=(1, 2),
    )
    line = report.guard_line()
    assert line is not None
    assert "worker" in line


# ── 找 dump 文件 ────────────────────────────────────────────


def test_在恢复目录里找到dump文件(tmp_path: Path) -> None:
    target = tmp_path / "backups" / "dump"
    target.mkdir(parents=True)
    dump = target / "kb-2026-11-29.dump"
    dump.write_bytes(b"x")
    assert find_dump_file(tmp_path) == dump


def test_排除tmp中间态文件(tmp_path: Path) -> None:
    """`.dump.tmp` 是 pg_dump 写到一半的中间态。拿它去比对会得到「读不出 TOC」，
    而真正的问题是「找错了文件」。"""
    target = tmp_path / "dump"
    target.mkdir()
    (target / "kb-2026-11-29.dump.tmp").write_bytes(b"half")
    (target / "kb-2026-11-29.dump").write_bytes(b"ok")
    assert find_dump_file(tmp_path).name == "kb-2026-11-29.dump"


def test_不误认别的工具的dump文件(tmp_path: Path) -> None:
    """只认 `kb-*.dump`：dump 目录可能被别的工具用过。"""
    target = tmp_path / "dump"
    target.mkdir()
    (target / "meili-2026-11-29.dump").write_bytes(b"other")
    with pytest.raises(BackupError):
        find_dump_file(tmp_path)


def test_多条候选时取最新的(tmp_path: Path) -> None:
    """文件名带日期，倒序 = 最新。出现多条说明本地清理没生效，那件事本身值得知道。"""
    target = tmp_path / "dump"
    target.mkdir()
    (target / "kb-2026-11-27.dump").write_bytes(b"old")
    (target / "kb-2026-11-29.dump").write_bytes(b"new")
    assert find_dump_file(tmp_path).name == "kb-2026-11-29.dump"


def test_目录里没有dump时抛出能定位的错误(tmp_path: Path) -> None:
    with pytest.raises(BackupError) as excinfo:
        find_dump_file(tmp_path)
    assert "没有" in excinfo.value.detail


# ── 选项装配 ────────────────────────────────────────────────


def test_演练选项默认与备份选项同一口径() -> None:
    """仓库路径、密码文件的默认值必须与备份**逐字相同**——演练验的正是备份
    产出的那个仓库。两套默认值迟早漂移成「备份写 A、演练读 B」。"""
    opts = VerifyOptions()
    assert opts.repo == config.restic_repo_default()
    assert opts.passfile == config.passfile_default()
    assert opts.database == config.DATABASE
    assert opts.snapshot == "latest"
    assert opts.keep is False


def test_转成备份选项时是dry_run() -> None:
    """演练脚本自己不发备份，它只读仓库。`dry_run=True` 让这个对象在任何
    路径下都不会触发写操作。"""
    backup_opts = VerifyOptions().as_backup_options()
    assert backup_opts.dry_run is True
    assert backup_opts.repo == config.restic_repo_default()
