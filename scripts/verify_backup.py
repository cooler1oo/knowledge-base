#!/usr/bin/env python3
"""恢复演练的手工入口（E-25 T01）。

## 这个脚本回答的问题

「备份到底能不能救命？」——不是「备份文件在不在」，而是「拿它恢复出来的数据
跟现在的生产库是不是同一份」。

E-24 的备份已经每天在跑，快照在仓库里。可**没人验证过的备份不是备份，是心理
安慰**。这个脚本就是把那份安慰变成证据：

1. 从仓库里取一个快照，恢复到临时目录；
2. 校验 dump 读得出来（`pg_restore --list` 的 TOC 条目 > 0）；
3. 建一个 `kb_verify_<时间戳>` 临时库，把 dump 导进去；
4. 逐表比对生产库与临时库（`item_kinds` 逐行比内容）；
5. 删掉临时库与临时目录；
6. 打印一张对比表和一行结论。

## 绝不允许碰生产库

脚本里所有写操作只指向 `kb_verify_*`。每次建库/删库/导入之前都过一遍
`assert_verify_db_name()`——这不是「代码里写对了就行」，而是「写错了会被拦下」。
另外演练前后各读一次生产库 `items` 行数并打印出来，作为没碰它的证据。

## 退出码

| 码 | 含义 | 谁该做什么 |
|---|---|---|
| 0 | 演练通过：全部表一致 | 无 |
| 1 | **演练得出结论：数据不一致**（备份救不了现在的库） | 看对比表，判断是「备份太旧」还是「备份坏了」 |
| 2 | 用法错误（参数矛盾） | 看 `--help` |
| 3 | 某一步失败（restic 挂了 / PG 连不上 / dump 空壳） | 看 `[step]` 前缀指出的那一步 |

**1 与 3 必须分开**。这是本脚本最重要的一个设计决定：

- `1` 是**结论**——脚本跑通了，发现备份与生产库不是同一份数据。这通常是
  「两次备份之间有人写了东西」，是正常现象，处理方式是「再跑一次备份」。
- `3` 是**故障**——脚本没跑完，什么结论都没有。处理方式是查环境。

把两者合成一个「非 0」会让「演练失败」这四个字同时指两件完全不同的事，
而人只会看第一个字。

## 用法

```bash
# 1. 常用：验最新那条快照
python scripts/verify_backup.py

# 2. 验指定快照（完整 id 或前缀都行）
python scripts/verify_backup.py --snapshot ff4eb717

# 3. 看仓库里有哪些快照可选（不做任何操作）
python scripts/verify_backup.py --list

# 4. 失败了想进去看看：保留临时库与临时目录，脚本会打印清理命令
python scripts/verify_backup.py --keep

# 5. 验另一个仓库（异机恢复时用）
python scripts/verify_backup.py --repo sftp:windows-pc:/backups/kb
```
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# 允许 `python scripts/verify_backup.py` 直接跑：把仓库根加进 sys.path，
# 与 `pyproject.toml` 的 `pythonpath = ["."]` 同一口径。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kb.backup import config  # noqa: E402
from kb.backup.runner import (  # noqa: E402
    BackupError,
    require_restic_and_password,
)
from kb.backup.verify import (  # noqa: E402
    COMPARED_TABLES,
    VERIFY_DB_PREFIX,
    VerifyOptions,
    cleanup_hint,
    list_snapshots,
    run_verify,
)

#: 退出码常量。集中在这里而不是散在 `return` 里：`main()` 的返回值是
#: 唯一的对外契约，数字含义必须能一眼查。
EXIT_OK = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2
EXIT_BROKEN = 3


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行。`argv=None` 交给 argparse（不要在调用处填 `[]`）。"""
    parser = argparse.ArgumentParser(
        prog="python scripts/verify_backup.py",
        description="恢复演练：从备份仓库恢复一份数据，逐表比对生产库",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "退出码：\n"
            "    0  演练通过（全部表一致）\n"
            "    1  演练得出结论：数据不一致（备份救不了现在的库）\n"
            "    2  用法错误\n"
            "    3  某一步失败（restic/数据库/dump 有问题，没有结论）\n\n"
            "演练不会碰生产库：所有写操作只指向 "
            f"{VERIFY_DB_PREFIX}* 临时库。"
        ),
    )
    parser.add_argument(
        "--snapshot",
        default="latest",
        help="要演练的快照：latest（默认）或 id / id 前缀",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="只列出仓库里的快照，不做任何操作",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="保留临时库与临时目录以便排查（默认全清）",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help=f"restic 仓库路径（默认 {config.RESTIC_REPO_DEFAULT}）",
    )
    parser.add_argument(
        "--database",
        default=config.DATABASE,
        help=f"要比对的生产库名（默认 {config.DATABASE}；**只读**）",
    )
    parser.add_argument(
        "--temp-root",
        default="/tmp",
        help="临时目录的父目录（默认 /tmp）",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="日志级别（默认 info）",
    )
    return parser.parse_args(argv)


def build_options(args: argparse.Namespace) -> VerifyOptions:
    """把命令行参数装配成 `VerifyOptions`。没给的项走 config 的默认值。"""
    return VerifyOptions(
        repo=Path(args.repo) if args.repo else config.restic_repo_default(),
        passfile=config.passfile_default(),
        dump_dir=config.dump_dir_default(),
        media_root=config.media_root(),
        database=args.database,
        snapshot=args.snapshot,
        keep=bool(args.keep),
        temp_root=Path(args.temp_root),
    )


def print_snapshots(options: VerifyOptions) -> int:
    """`--list`：只列快照。**只读命令**，任何失败都是「列表读不到」。"""
    backup_opts = options.as_backup_options()
    print(f"备份仓库：{config.expand_repo(options.repo)}")
    print(f"标签：{config.SNAPSHOT_TAG}")
    try:
        restic, password = require_restic_and_password(backup_opts)
        from kb.backup.runner import _restic_env

        snapshots = list_snapshots(restic, backup_opts, _restic_env(password))
    except BackupError as exc:
        print(f"读不到快照列表：{exc.detail.splitlines()[0]}")
        return EXIT_BROKEN
    if not snapshots:
        print("（仓库里还没有这个标签的快照。先跑一次 `python scripts/backup_kb.py`）")
        return EXIT_OK
    print(f"\n共 {len(snapshots)} 条（最新在最上）：")
    for snapshot in sorted(
        snapshots, key=lambda s: s.time.timestamp() if s.time else 0, reverse=True
    ):
        print(f"    {snapshot.label()}")
    print("\n演练其中一条：python scripts/verify_backup.py --snapshot <id>")
    return EXIT_OK


def print_report(report: object) -> None:
    """打印比对表、不一致明细、生产库自检、清理状态、结论。

    **顺序有意**：表在最前（一眼看到结论），明细在后（只有不一致时才长），
    自检行在明细之后（它是证据，不是结论），结论行在最后且前面有空行——
    `grep '✅\\|❌'` 一行就能抓到。它是普通字符串而不是原始字符串，所以反斜杠
    要写成两个；只写一个在 Python 3.12+ 会报 `SyntaxWarning: invalid
    escape sequence`（实测踩到，警告会出现在用户的第一行输出里）。
    """
    from kb.backup.verify import VerifyReport

    assert isinstance(report, VerifyReport)

    print()
    print("=" * 68)
    print(
        f"  恢复演练：快照 {report.snapshot.short_id}"
        f"（{report.snapshot.label().split('  ')[1] if '  ' in report.snapshot.label() else ''}）"
    )
    print(f"  dump：{report.dump_path.name}（{report.toc_entries} 个数据库对象）")
    print("=" * 68)
    print()
    print("  数据一致性比对（生产库 vs 恢复到临时库的数据）：")
    print()
    for line in report.table_text().splitlines():
        print("    " + line)
    print()

    mismatches = report.mismatch_lines()
    if mismatches:
        print(f"  ❌ {len(mismatches)} 张表不一致，逐条说明：")
        for line in mismatches:
            print(f"    - {line}")
        print()

    guard = report.guard_line()
    if guard:
        print(f"  {guard}")
        print()

    if report.cleanup_errors:
        print("  ⚠ 临时资源没清干净：")
        for line in report.cleanup_errors:
            print(f"    - {line}")
        print()

    if report.kept:
        print(cleanup_hint(report.verify_db, report.temp_dir))
        print()

    print(f"  耗时 {report.elapsed_seconds:.0f} 秒")
    print()
    print(report.summary_line())
    print()


def main(argv: list[str] | None = None) -> int:
    """入口。返回退出码（含义见模块 docstring 的表）。"""
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    options = build_options(args)

    if args.list:
        return print_snapshots(options)

    print()
    print(f"开始恢复演练。共比对 {len(COMPARED_TABLES)} 张表：")
    print("    " + "、".join(COMPARED_TABLES))
    print(f"  不会碰生产库：所有写操作只指向 {VERIFY_DB_PREFIX}* 临时库。")
    print()

    try:
        report = run_verify(options)
    except BackupError as exc:
        print()
        print(f"演练卡在「{exc.step}」这一步：", file=sys.stderr)
        for line in exc.detail.splitlines():
            print("  " + line, file=sys.stderr)
        print(
            "\n这不是「备份不一致」的结论，而是演练没跑完。"
            "生产库与备份仓库都没有被改动。",
            file=sys.stderr,
        )
        return EXIT_BROKEN
    except KeyboardInterrupt:
        print(
            "\n已中断。临时资源可能残留，用 psql -l | grep "
            f"{VERIFY_DB_PREFIX} 查一下。",
            file=sys.stderr,
        )
        return EXIT_BROKEN

    print_report(report)
    return EXIT_OK if report.ok else EXIT_MISMATCH


if __name__ == "__main__":
    sys.exit(main())
