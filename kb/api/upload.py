"""`POST /api/items/upload`：图片与文件上传（原始 body，`Content-Type` 只作提示）。

请求形态（图片与文件**同一个端点、同一种请求形态**）：

```
POST /api/items/upload?filename=%E6%8A%A5%E5%91%8A.pdf
Content-Type: application/pdf
<PDF 字节>
```

响应：

```
201 {"id": 53, "kind": "file", "primaryMedia": null,
     "mediaKey": "ab/cdef….pdf", "duplicate": false}
201 {"id": 41, "kind": "image", "primaryMedia": 88,
     "mediaKey": "ab/cdef….png", "duplicate": false}
200 {"id": 52, "kind": "file", "primaryMedia": null, "duplicate": true}
400 {"error": "这个文件打不开，可能没传完，重新传一次"}
413 {"error": "文件太大：上限 64 MB，这个至少 65.5 MB"}
415 {"error": "这个文件存不了：只收 PDF、Word（.doc/.docx）、Excel（.xls/.xlsx）和 zip 压缩包"}
507 {"error": "平板空间不够了（剩余 0.8 GB），先清理一下"}
500 {"error": "保存失败，请重试"}
401 {"error": "未登录"}          ← 中间件给，本 handler 不写
```

## 为什么同一条路径分派，而不是新开一条 `/upload/file`

分派依据是**字节**（`filetype.head_family`），不是前端 `accept`、不是
`Content-Type`。理由是「判断的归属」：这个产品的主要入口之一是拖拽，而
`drop` 事件里什么文件都能进来（`accept` 属性对拖拽**不生效**）。让前端判
「这是不是图片」必然出现「拖进来的 PDF 走了图片分支」，它得到的是
「不支持这种图片格式」——一句错话。

而族决定三件事（要不要重编码、上限 16 还是 64 MiB、写进库的 `kind`），
把这三件事交给一个**可伪造的输入**，代价是「同一份文件走两条路得到两种结果，
且没有任何测试会跨路径比对」。

## 十二步，第 3 步起分族

```
 1. 鉴权              中间件；未登录 401，**发生在读 body 之前**
 2. Content-Length    存在且 > 64 MiB → 413（声明 image/* 时再按 16 MiB 判一次）
 3. 相 A 判族         攒 ≤64 KiB 或流结束 → 空体 400 → head_family
                      判不出 → 415（**只读了 64 KiB**）
 4. 相 B 收体         图片：续攒进内存，累计 >16 MiB → 413
                      文件：磁盘闸门 → Spool.create → 边写边限 64 MiB → 413 时 discard
 5. 族内校验          图片：磁盘闸门 → encode_bytes(profile='upload') → 剥 EXIF
                      文件：mime_of_file(path) → 六选一 / 415 / 400
 6. 标题清洗          图片剥扩展名；文件保留扩展名
 7. 幂等查询          find_by_sha256(role=族.role, kind=族.kind) → 命中 200
 8. 预留 id           reserve_ids：nextval(items.id) / nextval(attachments.id)
 9. 派生 key          layout.storage_key(item_id, sha256, ext)
10. 落盘              图片 write_bytes(media_root, key, payload)
                      文件 spool.place(media_root, key)（零拷贝，字节早在盘上）
11. 一条语句写三表    insert_uploaded_attachment → 成功
12. 201
```

**第 3 步为什么在「读完 body」之前**：族决定上限（16 / 64 MiB），而上限必须在
**读的过程中**生效——否则一个 60 MiB 的误传文件会被完整收下再拒。判族只需要
前 8 字节（六种文件魔数最长 8 字节，五种图片魔数最长 12 字节），所以相 A 攒
`UPLOAD_SNIFF_BYTES`（64 KiB）就够，余量是给「客户端把 8 字节拆成两次发」的。

**第 4 步与第 5 步为什么分开在两个族里**：图片的第 5 步要解码（3200×3200 的
位图约 41 MB），文件的是读 8 字节 + 一次中央目录。合成一个函数就得在内部再判
一次族——那是把第 3 步的分派做两遍。

## 为什么用原始 body 而不是 multipart

`python-multipart` **没有**装（本机 `.venv` 与平板 `/opt/kb-venv` 实测都是
`ModuleNotFoundError`），`pyproject.toml` 也没声明。走 `Request.form(...)` 等于在
上线前补装一个当前无人声明的依赖，装不上就是「本机全绿、真机 500」——`httpx`
与 Pillow 都踩过同一个坑（都是别人的传递依赖，后来才被显式声明）。

第二层理由与依赖无关：`Request.form(max_part_size=…)` 默认把**单个 part** 卡在
1 MiB，超了抛 `MultiPartException`，被框架转成 **400 + 英文文案**，而这里要
413 + 中文。用它就得先绕过框架自己的错误路径再改判状态码。

代价只有一个：不能在一次请求里夹带表单字段。要夹带的只有文件名一个，
走 query 参数足够，且**文件名永远不参与路径**（`storage_key` 由内容哈希派生）。

## 这一层不做的事

- **不判 mime、不判大小**：媒体层抛 `UnsupportedImageError` / `BrokenImageError`
  / `UnsupportedFileError` / `BrokenFileError` / `OSError`，这里只做**状态码映射**
  （415 / 400 / 507）。
- **不写 SQL**：`eng_checks --arch` 会在提交时拦住 api 层的写库语句。
- **不拼 `storage_key`**：只调 `layout.storage_key`，格式由它保证，
  写盘前再过 `layout.is_valid_key`（`/api/media` 的路径穿越防线靠同一条正则）。
"""

from __future__ import annotations

import logging
import time
import unicodedata
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kb.media import config, filetype, layout, persist, sniff
from kb.media.encode import (
    EncodeError,
    ImageEncoder,
    UnsupportedImageError,
)
from kb.store import attachments as attachments_store
from kb.store import items as items_store
from kb.store import uploads as uploads_store
from kb.store.db import Pool

Handler = Callable[[Request], Awaitable[Response]]

#: 请求体的迭代器。`request.stream()` 的返回类型；单独起名只为让内部函数的
#: 签名读起来不像一坨 `AsyncGenerator`。
BodyStream = AsyncGenerator[bytes, None]

log = logging.getLogger(__name__)

#: 写进 `items.title` 的字符上限。**与 `items_store.TITLE_LIMIT` 同一个数**，
#: 直接引用它而不是再写一遍 120：两处各写一次必然漂移，而漂移后的表现是
#: 「点选文件存进来的标题比粘贴的长一截」，没人会想到是常量不一致。
TITLE_LIMIT = items_store.TITLE_LIMIT

#: query 里 `filename` 的字符上限。超过就截断而不报错——文件名不是功能，
#: 而 512 字符已经远超任何真实文件名（URL 总长也在这个量级）。
FILENAME_MAX_CHARS = 512

#: 入队的步骤。**只有 `index`**（M1-03 设计 §4.4）：`fetch` 会让条目带上
#: 「抓取失败」（它没有 URL）、`summarize` 会在没配 AI 时把它推后 30 分钟、
#: `ocr` 会导致 `mark_failed("步骤 ocr 尚未实现")` 并在 3 次后显示「处理失败」。
UPLOAD_STEP = "index"


@dataclass(frozen=True)
class Family:
    """一个族的全部差异，集中一处。

    为什么做成表而不是散在分支里的 `if`：族的差异有五个（上限、role、kind、
    落盘方式、文案里的名词），散开之后「加一族」要改五处，而漏改的表现是
    「文件的 413 说『图片太大』」——一个不会报错、只会让用户困惑的错。
    """

    #: `"image"` / `"file"`。与 `filetype.head_family` 的返回值同值。
    name: str
    #: 写进 `attachments.role`。图片是 `image`，文件是 `doc`。
    role: str
    #: 写进 `items.kind`。图片是 `image`，文件是 `file`。
    kind: str
    #: 原始请求体上限。
    max_bytes: int
    #: 文案里的名词（「图片」/「文件」）。
    noun: str


#: 两个族。**只有这两个**——族的判定只由字节给出（设计 §12）。
IMAGE = Family(
    name="image",
    role="image",
    kind="image",
    max_bytes=config.UPLOAD_MAX_BYTES,
    noun="图片",
)
FILE = Family(
    name="file",
    role="doc",
    kind="file",
    max_bytes=config.UPLOAD_FILE_MAX_BYTES,
    noun="文件",
)

#: 413 文案里的量词。图片用「这张」、文件用「这个」：两族各一套文案正是为了
#: 防止串（串了的表现是「文件的 413 说『这张』」——用户读起来像机器不认识他
#: 要传的东西）。
_COUNTER = {"image": "这张", "file": "这个"}

#: 家族无关的 400：请求体一个字节都没有。不写成「没有收到图片」——
#: 这时族还没判出来，说「图片」可能是一句错话。
_MSG_EMPTY = "没有收到内容，请重试一次"

#: 415 三句。**按「收什么」分句而不是按技术分类**：
#:
#: - 图片族（M1-03 原文，一个字没改）
#: - 文件族（M1-04）：PNG 等图片不在这一句里，因为这一族的判定已经确定
#:   内容是 PDF/Office/zip，用户不需要看到图片格式
#: - 两族都不是：内容既不是图片也不是文件，所以两句都要列——否则一个上传
#:   BMP 的用户会读到「只收 PDF、Word…」，以为这个库不支持图片
_MSG_UNSUPPORTED_IMAGE = "不支持这种图片格式（只收 PNG/JPEG/GIF/WebP/AVIF）"
_MSG_UNSUPPORTED_FILE = (
    "这个文件存不了：只收 PDF、Word（.doc/.docx）、Excel（.xls/.xlsx）和 zip 压缩包"
)
_MSG_UNSUPPORTED_ANY = (
    "这个文件存不了：只收图片（PNG/JPEG/GIF/WebP/AVIF）、"
    "PDF、Word（.doc/.docx）、Excel（.xls/.xlsx）和 zip 压缩包"
)

#: 400 两句。**给用户的下一步动作不同**：图片是「换一张」，文件是「重传一次」。
_MSG_BROKEN_IMAGE = "这张图打不开（可能已损坏），换一张试试"
_MSG_BROKEN_FILE = "这个文件打不开，可能没传完，重新传一次"

_MSG_SAVE_FAILED = "保存失败，请重试"


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _mb(size_bytes: int) -> str:
    """字节 → `23.4 MB`。文案里带具体数字：只说「文件太大」用户不知道该压到多小。"""
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _too_large(family: Family, seen_bytes: int, *, at_least: bool) -> JSONResponse:
    """413。`at_least=True` 用于「边读边累计」判定：我们没读完，所以只能说下限。

    上限数字从 `family.max_bytes` 算出来而不是写死 16 / 64：改口径时文案跟着变，
    不会出现「提示 16 MB 但实际只收 8 MB」。
    """
    limit_mb = family.max_bytes // (1024 * 1024)
    measure = _COUNTER.get(family.name, "这个")
    prefix = f"{measure}至少" if at_least else measure
    return _error(
        f"{family.noun}太大：上限 {limit_mb} MB，{prefix} {_mb(seen_bytes)}", 413
    )


def _disk_full(free_bytes: int | None, detail: str = "") -> JSONResponse:
    """507。`free_bytes=None` 表示判不出剩余量（只可能来自写盘失败那条路径）。"""
    if free_bytes is None:
        tail = f"（写不进去：{detail}）" if detail else ""
        return _error(f"平板空间不够了{tail}，先清理一下", 507)
    return _error(
        f"平板空间不够了（剩余 {free_bytes / (1024**3):.1f} GB），先清理一下", 507
    )


class _TooLarge(Exception):
    """内部信号：请求体累计超过族的 `max_bytes`。**保留下来供调用方按族映射 413。**

    **不能只看 `Content-Length`**：服务端可以声明 100 字节然后吐 1 GB
    （`kb/ai/transport.py` 的 `max_response_bytes` 是同一个教训）。
    边读边累计是唯一可信的判据，`Content-Length` 只是省一次上行流量的预判。

    本轮它不再被 `raise` 出来（两个收体函数都直接返回 `JSONResponse`），但
    **异常类留着**：`tests/test_api_upload.py` 里既有的用例与「超限即停止读取」
    这条契约都以它为准，删掉会让「为什么不是 `await request.body()`」失去载体。
    """

    def __init__(self, seen_bytes: int) -> None:
        super().__init__(f"请求体已读 {seen_bytes} 字节，超过上限")
        self.seen_bytes = seen_bytes


def _declared_length(raw: str | None) -> int | None:
    """解析 `Content-Length`。缺失、空串、非法值一律 `None`（交给逐块累计）。

    **不用它作为唯一判据**，只用来「明显超限时省掉一次上传」。非法值不返回错误：
    那是客户端的问题，而逐块累计本来就能兜住。
    """
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def _declares_image(declared_mime: str) -> bool:
    """声明头是不是 `image/*`。**只用来选 413 的那一句文案与预判上限**，
    不做族的分派（族只由字节给出）。
    """
    base = declared_mime.split(";", 1)[0].strip().lower()
    return base.startswith("image/")


def _classify(head: bytes) -> Family | None:
    """把 `filetype.head_family` 的字符串映射成 `Family`。

    这一层存在的理由只有一个：「字符串 → 表对象」的映射不该散在 handler 里，
    否则 `if name == "file"` 会长出第二处。
    """
    name = filetype.head_family(head)
    if name == "image":
        return IMAGE
    if name == "file":
        return FILE
    return None


async def _read_head(stream: BodyStream) -> bytes:
    """相 A：攒到 `UPLOAD_SNIFF_BYTES` 或流结束，返回已读的字节。

    **不能在这里关闭迭代器**：相 B 要接着读同一个流。`async for` 的 `break`
    只是停止拉取，生成器仍然活着，后面的 `async for` 会从上次的位置继续。

    返回空 bytes 表示「请求体是空的」——调用方给 400。这一步不判族，
    因为「0 字节」与「字节不像任何白名单格式」要分两句文案。
    """
    head = b""
    async for chunk in stream:
        head += chunk
        if len(head) >= config.UPLOAD_SNIFF_BYTES:
            break
    return head


async def _stop(stream: BodyStream) -> None:
    """提前停止读取请求体（超限 / 提前拒绝时）。

    显式 `aclose()` 而不是「交给 GC」：Starlette 的 `stream()` 是异步生成器，
    不关闭的话它在事件循环关停时会报 `async generator ignored GeneratorExit`，
    而那行警告出现在别的请求的日志里——排障时最容易误判成本次请求的问题。
    """
    try:
        await stream.aclose()
    except RuntimeError:  # 已经结束（StopAsyncIteration 之后 aclose 是安全的）
        pass


async def _receive_image(
    stream: BodyStream, head: bytes, *, limit: int
) -> bytes | JSONResponse:
    """相 B（图片）：继续攒进内存，累计超 `limit` 立即停读并返回 413。

    图片必须整份在内存里——它要被解码、重编码，字节本来就得在那儿。
    峰值内存约 80 MB（16 MiB 请求体 + 3200×3200 RGBA 位图 41 MB），
    已在 M1-03 的平板真机跑通。
    """
    chunks = [head]
    seen = len(head)
    if seen > limit:
        await _stop(stream)
        return _too_large(IMAGE, seen, at_least=True)

    async for chunk in stream:
        seen += len(chunk)
        if seen > limit:
            await _stop(stream)
            return _too_large(IMAGE, seen, at_least=True)
        chunks.append(chunk)
    return b"".join(chunks)


async def _receive_file(
    stream: BodyStream, head: bytes, *, media_root: Path
) -> persist.Spool | JSONResponse:
    """相 B（文件）：磁盘闸门 → `Spool.create` → 边写边限 64 MiB。

    ## 闸门为什么在建 Spool 之前

    原则是「**第一个字节落到 `media_root` 之前**」。图片族的闸门仍在「读完体、
    解码前」（M1-03 的位置不动）：图片在收体阶段不写盘，所以两个位置都满足
    原则，而保持图片原位能让 M1-03 的真机行为一个字都不变。

    ## 超限时为什么先 `discard`

    `Spool` 的上下文管理器能兜住这条路径（调用方拿到 413 就直接返回，
    `with` 没进去），但那时临时文件已经存在而没人负责——把清理写成
    「调用方记得」正是本类要消掉的东西。所以这里自己收尾。

    ## 为什么按「本块落下去会不会超」判，而不是「写下去再判」

    一块可能是几 MiB（客户端不分块时就是一整块），先写再判会让磁盘上多出
    「超限后又被删掉」的字节，且在磁盘紧张时正是要避免的那一次写入。
    """
    free = persist.free_bytes(media_root)
    if free is not None and free < config.MIN_FREE_BYTES:
        await _stop(stream)
        return _disk_full(free)

    try:
        spool = persist.Spool.create(media_root)
    except OSError as exc:
        # 磁盘满 / 只读 / 权限。**不是 500**：用户就站在那儿等结果，
        # 必须告诉他「空间不够，先清理一下」。
        await _stop(stream)
        log.warning("上传建临时文件失败：%s", exc)
        return _disk_full(None, detail=str(exc)[:120])

    limit = FILE.max_bytes
    try:
        for chunk in [head]:
            if spool.size_bytes + len(chunk) > limit:
                await _stop(stream)
                spool.discard()
                return _too_large(FILE, spool.size_bytes + len(chunk), at_least=True)
            spool.write(chunk)
        async for chunk in stream:
            if spool.size_bytes + len(chunk) > limit:
                await _stop(stream)
                spool.discard()
                return _too_large(FILE, spool.size_bytes + len(chunk), at_least=True)
            spool.write(chunk)
    except OSError as exc:
        spool.discard()
        log.warning("上传写临时文件失败：%s", exc)
        return _disk_full(None, detail=str(exc)[:120])
    return spool


def clean_filename(raw: str, *, keep_ext: bool) -> str:
    """把客户端给的文件名洗成能写进 `items.title` 的标题。六步（M1-03 §6.5）：

    1. 取前 `FILENAME_MAX_CHARS` 字符（超了截断而不是报错——文件名不是功能）
    2. 反斜杠换成正斜杠，取最后一段（basename）
    3. 去掉所有非可打印字符（控制字符、零宽字符、双向覆盖字符）
    4. 连续空白压成一个空格，去首尾空白
    5. 去掉最后一个扩展名（`截图.png` → `截图`）——**按 `keep_ext` 决定**：
       图片传 `keep_ext=False`（行为与 M1-03 一致），文件传 `keep_ext=True`
       （`季度报告.pdf` → `季度报告.pdf`）
    6. 截到 `TITLE_LIMIT`

    ## 文件为什么保留扩展名

    图片的扩展名不携带信息（都是「图」）；文件的扩展名携带**类型**，而它是
    用户在列表里唯一能看见的类型线索——`items.kind` 对文件恒为 `file`，
    `attachments.mime` 不在列表响应里。剥掉之后「报告.pdf」与「报告.docx」
    会变成两条一模一样的「报告」。

    ## 它**不**参与路径拼接（这是关键）

    `storage_key` 只由 `item_id + 内容 sha256 + 扩展名（由 mime 映射）` 派生，
    文件名、URL 后缀、客户端给的 ext 三者一个都不进路径。所以
    `?filename=../../etc/passwd.pdf` 不可能造成路径穿越——它最多变成一个
    难看的标题。

    ## 本轮它多了一个用途：OLE2 的标签二选一

    `filetype.mime_of_file` 在「声明 mime 判不出 doc/xls」时会看文件名扩展名。
    安全边界：取值限定在两个 mime 之间，不进路径、不进 HTML、不进渲染
    （文件族一律 `Content-Disposition: attachment`）。最坏结果是用户自己的一份
    OLE2 文件被标成另一个 OLE2 类型。

    `str.isprintable()` 已经排除了 `Cc`（控制）、`Cf`（零宽与双向覆盖）、
    `Cs`、`Co`、`Cn` 与换行类字符，所以第 3 步只靠它就够；`unicodedata`
    的类别判断显式写出来只是为了让「为什么要剔这些」在代码里可读。
    """
    text = raw[:FILENAME_MAX_CHARS]
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(
        ch
        for ch in text
        if ch.isprintable() and unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
    )
    text = " ".join(text.split())
    if keep_ext:
        return text[:TITLE_LIMIT]
    # 「去掉最后一个扩展名」而不是 splitext：`.bashrc` 这种以点开头的名字
    # 没有扩展名，splitext 会把整个名字吃掉变成空串。
    dot = text.rindex(".") if "." in text else -1
    stem = text[:dot] if dot > 0 else text
    return stem.strip()[:TITLE_LIMIT]


@dataclass(frozen=True)
class _Prepared:
    """族分支做完、交给 `_finish` 的那一组值。

    ## 为什么打成一个对象

    六个标量（mime / ext / sha256 / size / width / height）加一个数据来源
    （图片是内存里的 `payload`，文件是盘上的 `spool`）一起走。散成七个关键字
    参数时，调用行会变成两行且「哪个是宽哪个是高」靠位置——而写反的表现是
    「库里记成 480×640」，没有任何一层会报错。

    `payload` 与 `spool` 恰好有一个非 `None`：族只有两个，这比用
    `Union[bytes, Spool]` 让每个使用点 `isinstance` 更容易读。
    """

    title: str
    mime: str
    ext: str
    sha256: str
    size_bytes: int
    width: int | None
    height: int | None
    #: 图片族：重编码后的字节（要 `write_bytes`）。
    payload: bytes | None = None
    #: 文件族：已经落盘的流式临时文件（要 `place`）。
    spool: persist.Spool | None = None


def _finish(
    family: Family, *, pool: Pool, media_root: Path, prepared: _Prepared
) -> Response:
    """查重 → 预留 id → 派生 key → 落盘 → 一条语句写三表 → 201 / 200。

    这是两个族**唯一共用**的那一段，所以差异只有三个值从 `family` 里取
    （`role` / `kind` / `primary_media` 的填法）。

    ## 顺序里的两个硬约束（顺序一条都不许挪）

    1. **查重在落盘之前**：命中就一个字节都不该落盘。文件族的临时文件由
       `Spool.__exit__` 带走（调用方用 `with` 包着）。
    2. **落盘在写库之前**：`storage_key` 里含 `item_id`，而 `item_id` 由
       `reserve_ids` 提前给出（M1-03 §3.5）。失败时留下的是**孤儿文件**
       （不可见、R9 清理），而不是一条用户看得见的空卡片。
    """
    with pool.connection() as conn:
        existing = attachments_store.find_by_sha256(
            conn, prepared.sha256, role=family.role, kind=family.kind
        )
        if existing is not None:
            primary = attachments_store.primary_media_id(conn, existing)
            log.info(
                "上传命中已有条目 item=%s %s %d 字节",
                existing,
                family.name,
                prepared.size_bytes,
            )
            return JSONResponse(
                {
                    "id": existing,
                    "kind": family.kind,
                    "primaryMedia": primary,
                    "duplicate": True,
                },
                status_code=200,
            )
        item_id, attachment_id = uploads_store.reserve_ids(conn)

    # 派生 key + 落盘。key 只由 `layout.storage_key` 派生——任何「拼一个 key」
    # 的写法都是错的。`is_valid_key` 在写盘前再判一次：它是 `/api/media` 的
    # 路径穿越防线，超出来说明两层漂移了（编程错误）。
    key = layout.storage_key(item_id, prepared.sha256, prepared.ext)
    if not layout.is_valid_key(key):
        raise RuntimeError(f"派生出的 storage_key 不合法：{key}")
    try:
        if prepared.spool is not None:
            prepared.spool.place(media_root, key)
        else:
            persist.write_bytes(media_root, key, prepared.payload or b"")
    except OSError as exc:
        log.warning("上传写盘失败 item=%s：%s", item_id, exc)
        return _disk_full(None, detail=str(exc)[:120])

    # 展示图只有图片族有：`items.primary_media` 的语义是「用来做展示图的那张
    # 附件」，而 `primary_media_id()` 只查 cover/image —— 给文件填附件 id 会让
    # 「写入时写 att_id、读出时得到 None」，两处不一致而都不报错。
    primary_media = attachment_id if family.name == "image" else None

    # 一条语句写三表。失败时磁盘上留一个孤儿文件（不可见、R9 清理），
    # 而 `items` 里**不会**出现一条「标题空、没有文件、状态却显示已完成」的卡片。
    try:
        with pool.connection() as conn:
            uploads_store.insert_uploaded_attachment(
                conn,
                item_id=item_id,
                attachment_id=attachment_id,
                storage_key=key,
                mime=prepared.mime,
                size_bytes=prepared.size_bytes,
                width=prepared.width,
                height=prepared.height,
                sha256=prepared.sha256,
                title=prepared.title,
                kind=family.kind,
                role=family.role,
                primary_media=primary_media,
                step=UPLOAD_STEP,
            )
    except Exception:  # noqa: BLE001 写库失败要回 500 并留日志，不能谎报成功
        log.exception("上传落库失败 item=%s key=%s（孤儿文件待 R9 清理）", item_id, key)
        return _error(_MSG_SAVE_FAILED, 500)

    log.info(
        "上传完成 item=%s att=%s 族=%s mime=%s %d 字节（文件名 %d 字符）",
        item_id,
        attachment_id,
        family.name,
        prepared.mime,
        prepared.size_bytes,
        len(prepared.title),
    )
    return JSONResponse(
        {
            "id": item_id,
            "kind": family.kind,
            "primaryMedia": primary_media,
            "mediaKey": key,
            "duplicate": False,
        },
        status_code=201,
    )


def upload(pool: Pool, media_root: Path, encoder: ImageEncoder) -> Handler:
    """`POST /api/items/upload`。原始 body，族由**内容**判。

    ## 三个注入点

    `pool` / `media_root` / `encoder` 都是构造参数（与 `store_media` 同风格），
    真实编码器只在 `persist.production_encoder()` 装配一次。测试注入假编码器就
    不必装 Pillow，也不必构造真图片；`pool` 与 `media_root` 由 `app.create_app`
    注入，闭包捕获（与既有 handler 一致）。

    ## `filename` 的角色（M1-03 → M1-04 变了，必须知道）

    M1-03 里它只用来做标题，所以「不可信」不影响任何判定。本轮它多了一个用途：
    OLE2 家族（doc 与 xls 魔数相同）在声明 mime 缺失时用它选标签。
    安全含义见 `filetype.mime_of_file`：取值限定在两个 mime 之间，
    不进路径、不进渲染，最坏结果是用户自己的文件被标成另一个 OLE2 类型。
    """

    async def handler(request: Request) -> Response:
        started = time.monotonic()

        # ② Content-Length 预判：明显超限就不必让客户端上传完。
        #    声明 image/* 时先按图片上限判一次——那只省流量，不作判据。
        declared_mime = request.headers.get("content-type", "")
        declared = _declared_length(request.headers.get("content-length"))
        if declared is not None:
            if _declares_image(declared_mime) and declared > config.UPLOAD_MAX_BYTES:
                return _too_large(IMAGE, declared, at_least=False)
            if declared > config.UPLOAD_FILE_MAX_BYTES:
                return _too_large(FILE, declared, at_least=False)

        stream = request.stream()

        # ③ 相 A 判族。空体在这里给 400：0 字节既不像图片也不像文件，
        #    但它与「格式不认识」是两句不同的话（前者是「重试一次」，
        #    后者是「换个文件」）。
        head = await _read_head(stream)
        if not head:
            return _error(_MSG_EMPTY, 400)
        family = _classify(head)
        if family is None:
            # 走到这里只读了 ≤64 KiB + 一块。这是本轮最主要的收益：
            # 一个 60 MiB 的误传文件不会再「传完才被拒」。
            await _stop(stream)
            log.info("上传被拒（判不出族）：已读 %d 字节", len(head))
            return _error(_MSG_UNSUPPORTED_ANY, 415)

        filename = request.query_params.get("filename", "")

        if family.name == "image":
            received = await _receive_image(stream, head, limit=family.max_bytes)
            if isinstance(received, JSONResponse):
                return received

            # ⑤ 磁盘闸门：在**解码之前**。解码要占几十 MB 内存，而磁盘满时我们
            #    本来就要拒。`None`（判不出）按「继续尝试」处理——判不出不等于
            #    没空间，让写盘去撞真实的 OSError，错误信息更具体。
            free = persist.free_bytes(media_root)
            if free is not None and free < config.MIN_FREE_BYTES:
                return _disk_full(free)

            try:
                payload, mime, ext, sha256, width, height = persist.encode_bytes(
                    received,
                    role=family.role,
                    declared_mime=declared_mime,
                    encoder=encoder,
                    profile="upload",
                )
            except UnsupportedImageError as exc:
                log.info("上传被拒（图片格式）：%s", exc)
                return _error(_MSG_UNSUPPORTED_IMAGE, 415)
            except EncodeError as exc:
                # 含 `BrokenImageError`。两者分开的理由只有一个：**给用户的
                # 下一步动作不同**——415 是「换一张图」，400 是「这张图坏了」。
                log.info("上传被拒（图片内容）：%s", exc)
                return _error(_MSG_BROKEN_IMAGE, 400)

            prepared = _Prepared(
                title=clean_filename(filename, keep_ext=False),
                mime=mime,
                ext=ext,
                sha256=sha256,
                size_bytes=len(payload),
                width=width,
                height=height,
                payload=payload,
            )
            return _finish(family, pool=pool, media_root=media_root, prepared=prepared)

        # 文件族。**`with` 在这里、不在 `_receive_file` 里**：`place` 发生在
        # `_finish` 内部，而四条提前返回（413/415/400/200 幂等）都必须让
        # 临时文件消失——上下文管理器是唯一需要记住的机制。
        received_file = await _receive_file(stream, head, media_root=media_root)
        if isinstance(received_file, JSONResponse):
            return received_file

        spool = received_file
        with spool:
            size_bytes, sha256 = spool.finish()
            try:
                mime = filetype.mime_of_file(
                    spool.path, declared_mime=declared_mime, filename=filename
                )
            except filetype.UnsupportedFileError as exc:
                log.info("上传被拒（文件格式）：%s", exc)
                return _error(_MSG_UNSUPPORTED_FILE, 415)
            except filetype.BrokenFileError as exc:
                log.info("上传被拒（文件内容）：%s", exc)
                return _error(_MSG_BROKEN_FILE, 400)

            # 交叉检查（§7.1）：文件族没有解码器当第二道闸门，所以「mime 与
            # 角色的耦合」要在白名单之外再验一次。将来有人往 `FILE_MIMES` 里
            # 加了 `text/plain`，这条会立刻拦下——而 `attachments_role_allowed`
            # 只校验 role 字符串，拦不住 mime。
            if not sniff.mime_matches_role(mime, family.role):
                log.warning("上传被拒（mime 与角色不符）：%s / %s", mime, family.role)
                return _error(_MSG_UNSUPPORTED_FILE, 415)
            file_ext = layout.ext_for_mime(mime)
            if file_ext is None:
                # 到不了：六个 mime 全部有扩展名映射。真发生说明两张表漂移了。
                log.warning("上传被拒（mime 没有扩展名映射）：%s", mime)
                return _error(_MSG_UNSUPPORTED_FILE, 415)

            prepared_file = _Prepared(
                title=clean_filename(filename, keep_ext=True),
                mime=mime,
                ext=file_ext,
                sha256=sha256,
                size_bytes=size_bytes,
                width=None,
                height=None,
                spool=spool,
            )
            response = _finish(
                family, pool=pool, media_root=media_root, prepared=prepared_file
            )
            log.debug("上传耗时 %.0f ms", (time.monotonic() - started) * 1000)
            return response

    return handler
