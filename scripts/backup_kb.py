#!/usr/bin/env python3
"""手工执行一次知识库备份（E-24 T02 的入口）。

## 为什么要有这个脚本，而不只有节拍线程

节拍线程只在 worker 里面跑。而排查「备份到底行不行」的时候，第一步一定是
**手工跑一次**：

1. 装了 restic 之后要先 `--init` 建仓库。
2. 怀疑备份坏了时要能立刻重跑一次，而不是等到 22:30。
3. 异机恢复演练要在恢复机器上跑 `restore`，那台机器上没有 worker。

所以 `kb/backup/` 里的是库，这里是壳：只负责解析参数、装配 `BackupOptions`、
把退出码翻译成人话。

## 退出码

| 码 | 含义 | 谁该做什么 |
|---|---|---|
| 0 | 成功（`--dry-run` 时是「导出并校验成功」） | 无 |
| 1 | 某一步失败，日志里已有 `[step]` 前缀指出是哪一步 | 按日志提示处理 |
| 2 | 用法错误（参数互相矛盾） | 看 `--help` |

**必须准确**：`kb/backup/scheduler.py` 靠 `run_backup()` 抛不抛异常判断成败，
而这个脚本的退出码是它给 CI / 人手判断的唯一信号。把失败吞成 0 会让
「定时任务跑了但什么都没备」永远不被发现。

## 用法

```bash
# 1. 首次：建仓库（会生成随机密码并打印一次，请抄下来）
python scripts/backup_kb.py --init

# 2. 手工跑一次完整备份
python scripts/backup_kb.py

# 3. 只验证「能不能导出来」，不写仓库
python scripts/backup_kb.py --dry-run

# 4. 看看保留策略会删哪些快照（不真删）
python scripts/backup_kb.py --forget-dry-run

# 5. 指定另一个仓库（将来指向 sftp 异地副本）
python scripts/backup_kb.py --repo sftp:windows-pc:/backups/kb
```
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# 允许 `python scripts/backup_kb.py` 直接跑：把仓库根加进 sys.path，
# 与 `pyproject.toml` 的 `pythonpath = ["."]` 同一口径。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kb.backup import config  # noqa: E402
from kb.backup.runner import (  # noqa: E402
    BackupError,
    BackupOptions,
    init_repo,
    list_removed_snapshots,
    run_backup,
    snapshot_count,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行。`argv=None` 交给 argparse（不要在调用处填 `[]`）。

    `kb/api/__main__.py` 踩过这个坑：填 `[]` 会把 supervisor 传的参数整个吞掉。
    """
    parser = argparse.ArgumentParser(
        prog="python scripts/backup_kb.py",
        description="知识库数据备份（pg_dump + restic）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "不跑任何动作、只看当前状态：\n"
            "    python scripts/backup_kb.py --status\n\n"
            "退出码：0 成功 / 1 某一步失败 / 2 用法错误"
        ),
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="初始化备份仓库（幂等：已存在时什么都不做）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只做预检与数据库导出并校验，不写仓库、不清理任何东西",
    )
    parser.add_argument(
        "--forget-dry-run",
        action="store_true",
        help="打印保留策略会删掉几个快照，不真删",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="打印仓库快照数与上次成功备份时间，不做任何改动",
    )
    parser.add_argument(
        "--skip-forget",
        action="store_true",
        help="本次跳过保留策略清理（排查用：prune 期间不能有别的 restic 在写）",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help=f"restic 仓库路径（默认 {config.RESTIC_REPO_DEFAULT}；"
        "将来可指向 sftp: 异地副本）",
    )
    parser.add_argument(
        "--dump-dir",
        default=None,
        help=f"数据库导出文件目录（默认 {config.DUMP_DIR}）",
    )
    parser.add_argument(
        "--media-root",
        default=None,
        help="媒体文件根目录（默认与 worker 同一入口：KB_MEDIA_ROOT 或 ~/media）",
    )
    parser.add_argument(
        "--database",
        default=config.DATABASE,
        help=f"要备份的库名（默认 {config.DATABASE}）",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="日志级别（默认 info）",
    )
    return parser.parse_args(argv)


def build_options(args: argparse.Namespace) -> BackupOptions:
    """把命令行参数装配成 `BackupOptions`。没给的项走 config 的默认值。"""
    return BackupOptions(
        repo=Path(args.repo) if args.repo else config.restic_repo_default(),
        dump_dir=(Path(args.dump_dir) if args.dump_dir else config.dump_dir_default()),
        media_root=(Path(args.media_root) if args.media_root else config.media_root()),
        passfile=config.passfile_default(),
        state_file=config.state_file_default(),
        database=args.database,
        dry_run=False,
        skip_forget=args.skip_forget,
    )


def print_status(options: BackupOptions) -> int:
    """打印当前状态。**只读**：任何失败都是「状态读不到」，不是备份失败。"""
    from kb.backup.runner import repo_size
    from kb.backup.state import load_state

    state = load_state(options.state_file)
    print(f"备份仓库：{config.expand_repo(options.repo)}")
    print(f"导出目录：{options.dump_dir}")
    print(f"媒体目录：{options.media_root}")
    print(f"上次成功：{state.last_success or '（从未成功）'}")
    print(f"上次尝试：{state.last_attempt or '（从未尝试）'}")
    if state.last_error:
        print(f"上次错误：{state.last_error}")
    print(f"连续失败：{state.consecutive_failures} 次")
    print(f"上次快照：{state.last_snapshot or '（无）'}")
    size = repo_size(config.expand_repo(options.repo))
    print(f"仓库占用：{config.human_bytes(size) if size is not None else '（读不到）'}")

    # 快照数需要密码；没有密码时只提示，不当成失败
    import os

    if not os.environ.get("RESTIC_PASSWORD") and not options.passfile.exists():
        print("快照数：读不到（没有 restic 密码；先跑一次 --init）")
        return 0
    try:
        from kb.backup.runner import require_restic_and_password

        restic, password = require_restic_and_password(options)
        count = snapshot_count(restic, password, options)
        print(f"快照数：{count} 个（标签 {config.SNAPSHOT_TAG}）")
    except BackupError as exc:
        print(f"快照数：读不到（{exc.detail.splitlines()[0]}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    modes = [bool(args.init), bool(args.forget_dry_run), bool(args.status)]
    if sum(modes) > 1 or (any(modes) and args.dry_run):
        print(
            "参数互相矛盾：--init / --dry-run / --forget-dry-run / --status "
            "只能选一个。",
            file=sys.stderr,
        )
        return 2

    options = build_options(args)

    try:
        if args.status:
            return print_status(options)

        if args.init:
            repo = init_repo(options)
            print(f"仓库就绪：{repo}")
            return 0

        if args.forget_dry_run:
            from kb.backup.runner import require_restic_and_password

            restic, password = require_restic_and_password(options)
            removed = list_removed_snapshots(restic, password, options)
            print(
                f"按保留策略（日 {config.KEEP_DAILY} / 周 {config.KEEP_WEEKLY} / "
                f"月 {config.KEEP_MONTHLY}）会删掉 {removed} 个快照。"
            )
            return 0

        if args.dry_run:
            options.dry_run = True

        result = run_backup(options)
        print()
        print("=" * 60)
        for line in result.summary_lines():
            print("  " + line)
        if result.repo_bytes is not None:
            print(f"  仓库占用：{config.human_bytes(result.repo_bytes)}")
        print("=" * 60)
        if options.dry_run:
            print("这是 --dry-run，没有写入备份仓库。")
        return 0

    except BackupError as exc:
        print()
        print(f"备份失败，卡在「{exc.step}」这一步：", file=sys.stderr)
        for line in exc.detail.splitlines():
            print("  " + line, file=sys.stderr)
        print(
            "\n已完成步骤的成果没有丢：失败的步骤之前产出的文件与快照都还在。",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
