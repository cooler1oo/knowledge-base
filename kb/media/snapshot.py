"""整页快照的压缩与落盘：HTML 字节 → gzip → storage_key。

## 它只做两件事

`pack()` 把字节压成 `SnapshotBlob`（含 storage_key），`write()` 把它写进
`media_root`。**不碰数据库**（`layer_rules.toml` 规定 `kb/media/` 不得
import `kb.store`），落库由 worker 经 `kb.store.attachments` 做。

## 为什么 mtime 必须是 0

`gzip.compress()` 默认把当前时间写进 gzip 头。同一份 HTML 两次压缩得到不同字节
→ 不同 sha256 → 不同 storage_key → `write_bytes` 的「已存在就跳过」永不命中
→ 重跑一次多一个没人引用的孤儿文件。`mtime=0` 让压缩成为输入的纯函数
（本机实测 Python 3.13：同输入两次输出字节完全相同、sha256 相同）。

## 为什么不在这里判「已经有一份」

那需要读库。「一条一份」的判据在 worker 侧（先 `has_snapshot()` 再 pack）与
store 侧（条件插入）。本模块对「这是第几次抓取」一无所知，也不该知道。

## 为什么 mime 是 `application/octet-stream` 而不是 `application/gzip`

`attachments_mime_allowed` 的 CHECK 里没有 `application/gzip`，而
`application/octet-stream` 在。要加前者就得 `drop constraint` + `add constraint`，
而迁移规则第 3 条要求「所有 DDL 带 `if not exists`」——`add constraint` 没有这个
写法，会破坏「版本表丢失后可原地重建」这条性质。`application/octet-stream` 的
语义是「一段二进制字节，我不告诉你具体是什么」；具体是什么由 `role='snapshot'`
与 `/api/items/{id}/snapshot` 端点回答。

## 为什么后缀是 `gz` 而不是 `html.gz`

`layout.KEY_RE` 的扩展名段只接受 `[a-z0-9]{1,5}`，`html.gz` 里的点不匹配，而
那个正则就是 `/api/media/{key}` 路径穿越的唯一防线——不为「文件名好看一点」
去放宽它。用户看到的 `.html` 文件名由下载端点自己派生（磁盘上叫 `.gz` 是对的：
它确实是 gzip）。
"""

from __future__ import annotations

import gzip
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from . import layout, persist

#: 与 `attachments_role_allowed` 的 CHECK 取值一致（`0001_schema.sql`）。
ROLE: Final[str] = "snapshot"

#: 落库时记的 mime。理由见模块 docstring。
MIME: Final[str] = "application/octet-stream"

#: 磁盘后缀。满足 `KEY_RE` 的 `[a-z0-9]{1,5}`。
EXT: Final[str] = "gz"

#: 压缩后字节上限（2 MiB = 2097152）。源自 PRD：原始上限 8 MiB × 0.25。
#: 它是保险丝不是策略——PRD 实测中位 22 KiB、最大 54 KiB。
MAX_GZ_BYTES: Final[int] = 2 * 1024 * 1024

#: 压缩级别。与 PRD 的成本实测同口径（中位压缩比 0.17–0.18）。
GZIP_LEVEL: Final[int] = 6


@dataclass(frozen=True)
class SnapshotBlob:
    """一份已压好的快照。前四个字段与 `attachments` 的列一一对应。

    `size_bytes` 是**压缩后**字节：磁盘占用与备份体积的唯一口径。记原始大小会
    让磁盘告警（E-23）与备份增量两件事同时高估，而「原始多大」需要时可以从
    解压结果得到，不需要多存一列。

    ## 为什么它带着字节（`data`）

    `write(media_root, blob)` 要把**那一份字节**写进磁盘，而 `pack()` 与
    `write()` 之间没有第三个去处。让 `write` 多收一个 `data` 参数会让
    「blob 与字节可能对不上」成为一种合法调用（传错一次就是「库里的 size 是
    A、磁盘上是 B」，且不报错），所以字节跟着 blob 走。

    代价写明：≤2 MiB 的压缩字节在 `pack()` 到 `write()` 之间被这个对象持有
    （worker 里那段代码只有几行，见 `steps._write_snapshot`）。它**从不进
    jsonb**：`_outcome_to_kwargs` 逐键枚举，`data` 不在那七个键里。
    """

    storage_key: str
    mime: str
    size_bytes: int
    sha256: str
    #: gzip 压缩后的字节。默认空字节只为让「构造一个只读的记录」这件事成立
    #: （用例里比对 key 时不必造一份真字节）。
    data: bytes = b""


@dataclass(frozen=True)
class PackResult:
    """`pack()` 的返回值。`blob is None` = 压缩后超闸门，**不该写盘也不该写行**。

    `size_bytes` 无论是否超闸门都有值：超闸门时它就是写进
    `props.snapshotError` 的那个具体数字（「3145728 字节超过 2097152 上限」）。
    """

    blob: SnapshotBlob | None
    size_bytes: int


def pack(html: bytes, *, item_id: int) -> PackResult:
    """把 HTML 字节压成 `SnapshotBlob`，顺带判 2 MiB 闸门。

    ## 契约：**对 `bytes` 输入不抛异常**

    这是精确版的承诺，不是「对什么都安全」：

    | 输入 | 行为 |
    |---|---|
    | 假值（`b""` / `None` / `0`） | 走空输入分支，返回 `blob=None, size_bytes=0`，**不抛** |
    | 非空 `bytes`（含缓冲协议对象如 `bytearray`） | 压缩 → 有 blob / 超闸门，**不抛** |
    | 真值但非缓冲协议（`str` / 非零 `int` / 任意对象） | **抛 `TypeError`** |

    闸门判在**压缩之后**：压缩前判原始大小没有意义（8 MiB 的原始 HTML 压完常常
    只有 100 KiB）。超闸门不写盘、不写行，由调用方记一句带具体数字的原因。

    压缩一份真正的 `bytes` 不会失败（`gzip.compress` 对合法输入是纯函数性质的
    操作），所以本函数没有 `except` 分支——调用方拿到 `bytes` 时**不用包 try**。

    ## 为什么非 `bytes` 抛 `TypeError` 而不吞成 `PackResult(None, 0)`

    这是**故意的**，而且与本项目的一贯立场同向：`kb/store/attachments.py` 拒绝
    写 `on conflict do nothing`（「把一次真实的数据完整性异常伪装成正常运行」）、
    `layout.storage_key` 不校验 sha 长度（「在这里宽容只会把一个 bug 藏起来」）。

    具体后果对比：静默吞掉的话，「有人把字符串传到了本该传字节的地方」的表现是
    **这条内容静悄悄没有快照**——没有日志、没有 `props.snapshotError`、界面上就是
    一条普通条目，排查时要从头读一遍调用链。抛 `TypeError` 则当场指出是哪一行。

    ## 生产路径到不了那个 `TypeError`

    `steps._take_html` 是类型闸门：`if not isinstance(raw, bytes) or not raw:
    return b"", outcome`，非 `bytes` 一律当「没有可存的页面」，而 `b""` 在
    `_write_snapshot` 的第一个 `if not html: return` 就被挡住了。所以这个异常
    只会由直接调用本函数的代码（用例、将来的新调用点）触发——那正是它该响的地方。

    空字节输入按「没有可存的页面」处理，直接返回 `blob=None, size_bytes=0`：
    写一份 20 字节的空 gzip 进去只会让列表上多一个点了没内容的链接。
    """
    if not html:
        return PackResult(blob=None, size_bytes=0)
    gz = gzip.compress(html, compresslevel=GZIP_LEVEL, mtime=0)
    size = len(gz)
    if size > MAX_GZ_BYTES:
        return PackResult(blob=None, size_bytes=size)
    sha = hashlib.sha256(gz).hexdigest()
    return PackResult(
        blob=SnapshotBlob(
            storage_key=layout.storage_key(item_id, sha, EXT),
            mime=MIME,
            size_bytes=size,
            sha256=sha,
            data=gz,
        ),
        size_bytes=size,
    )


def write(media_root: Path, blob: SnapshotBlob) -> None:
    """把快照写进 `media_root`。**失败抛 `OSError`**（磁盘满 / 只读 / 权限）。

    ## 为什么走 `persist.write_bytes`

    它走 `.incoming/` → `os.replace`，所以正式路径上出现的文件必然是完整的
    （worker 被 kill 不会留下半份 HTML）；它还自带「已存在就跳过」——同 key
    必然同内容，重写一遍只是多一次 IO。

    ## 为什么不在这里吞 `OSError`

    吞掉之后「文件没写进去」与「写进去了」在调用方看来一样，于是附件行照样落库
    ——那条行永远指向一个不存在的文件，下载端点会 404，而库里写着「有快照」。
    所以由调用方（`steps._write_snapshot`）收它，并写 `props.snapshotError`。
    """
    persist.write_bytes(media_root, blob.storage_key, blob.data)
