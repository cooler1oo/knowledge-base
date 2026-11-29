"""`POST /api/items/upload`：图片上传（原始 body，`Content-Type` 只作提示）。

请求形态：

```
POST /api/items/upload?filename=%E6%88%AA%E5%9B%BE.png
Content-Type: image/png
<PNG 字节>
```

响应：

```
201 {"id": 41, "kind": "image", "primaryMedia": 88,
     "mediaKey": "ab/cdef….png", "duplicate": false}
200 {"id": 37, "kind": "image", "primaryMedia": 62, "duplicate": true}   ← 同一张图二次上传
400 {"error": "这张图打不开（可能已损坏），换一张试试"}
413 {"error": "图片太大：上限 16 MB，这张至少 17.0 MB"}
415 {"error": "不支持这种图片格式（只收 PNG/JPEG/GIF/WebP/AVIF）"}
507 {"error": "平板空间不够了（剩余 0.8 GB），先清理一下"}
500 {"error": "保存失败，请重试"}
401 {"error": "未登录"}         ← 中间件给，本 handler 不写
```

## 为什么用原始 body 而不是 multipart

`python-multipart` **没有**装（本机 `.venv` 与平板 `/opt/kb-venv` 实测都是
`ModuleNotFoundError`），`pyproject.toml` 也没声明。走 `Request.form(...)` 等于在
上线前补装一个当前无人声明的依赖，装不上就是「本机全绿、真机 500」——`httpx`
与 Pillow 都踩过同一个坑（都是别人的传递依赖，后来才被显式声明）。

第二层理由与依赖无关：`Request.form(max_part_size=…)` 默认把**单个 part** 卡在
1 MiB，超了抛 `MultiPartException`，被框架转成 **400 + 英文文案**，而这里要
413 + 中文。用它就得先绕过框架自己的错误路径再改判状态码。

代价只有一个：不能在一次请求里夹带表单字段。本轮要夹带的只有文件名一个，
走 query 参数足够，且**文件名永远不参与路径**（`storage_key` 由内容哈希派生）。

## 十二步，顺序有意义

```
 1. 鉴权              中间件；未登录 401，**发生在读 body 之前**
 2. Content-Length    存在且 > 上限 → 直接 413（省一次上传；但不作为唯一判据）
 3. 读 body           边读边累计，累计超上限 → 停止读、413
 4. 空体判定          0 字节 → 400
 5. sniff 早退        声明头/魔数都不像图 → 415（省一次解码）
 6. 磁盘闸门          free_bytes < MIN_FREE_BYTES → 507（解码前，省内存）
 7-8. 重编码 + sha256 rewrite 剥元数据 → 对**重编码后**的字节算指纹
 9. 幂等查询          命中活着的图片条目 → 200 duplicate，**不写盘不插行**
10. 预留 id           nextval(items.id) / nextval(attachments.id)
11. storage_key + 写盘
12. 一条 SQL 写三表   成功 → 201
```

**第 7 步为什么在幂等查询之前**：指纹必须对「最终落盘的字节」算，否则同一张
原图因为客户端压缩参数不同（或不同 JPEG 编码器）会算出不同指纹，幂等就失效。

**第 11 步为什么能先于第 12 步**：`item_id` 在第 10 步已经拿到，`storage_key`
不依赖任何一行数据。这是 `store.uploads.reserve_ids` 存在的全部理由——
写盘排在插行之前，失败时留下的是**孤儿文件**（不可见）而不是用户看得见的空卡片。

## 为什么这里「编码」与「写盘」分两次调

设计写的是 `api/upload.py → persist.store_bytes`。而 `store_bytes` 的最后一步
就是写盘，**第 9 步的查重却必须在写盘之前**（命中就一个字节都不该落盘），
两者不可能塞进一次调用。所以本模块用同一段实现的两个入口：

```
persist.encode_bytes(...)   # sniff → rewrite → ext → sha256（不写盘）
persist.write_bytes(...)    # .incoming/ → os.replace（不编码）
```

两者与 `store_bytes` 共用**同一份** `encode_bytes` + `write_bytes`，所以
「上传的 mime 规则」与「下载的 mime 规则」不会各自漂移——那类问题的表现是
「有的图能存有的不能」，且两边都不报错。

## 这一层不做的事

- **不判 mime、不判大小**：媒体层抛 `UnsupportedImageError` / `BrokenImageError`
  / `OSError`，这里只做**状态码映射**（415 / 400 / 507）。
- **不写 SQL**：`eng_checks --arch` 会在提交时拦住 api 层的写库语句。
- **不拼 `storage_key`**：只调 `layout.storage_key`，格式由它保证，
  写盘前再过 `layout.is_valid_key`（`/api/media` 的路径穿越防线靠同一条正则）。
"""

from __future__ import annotations

import logging
import time
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kb.media import config, layout, persist, sniff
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

#: 上传的附件角色与条目类型。M1-04 的 PDF/Office 才需要 `role='doc'` + `kind='file'`。
UPLOAD_ROLE = "image"
UPLOAD_KIND = "image"

_MSG_EMPTY = "没有收到图片内容，请重试一次"
_MSG_UNSUPPORTED = "不支持这种图片格式（只收 PNG/JPEG/GIF/WebP/AVIF）"
_MSG_BROKEN = "这张图打不开（可能已损坏），换一张试试"
_MSG_SAVE_FAILED = "保存失败，请重试"


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _mb(size_bytes: int) -> str:
    """字节 → `23.4 MB`。文案里带具体数字：只说「文件太大」用户不知道该压到多小。"""
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _too_large(seen_bytes: int, *, at_least: bool) -> JSONResponse:
    """413。`at_least=True` 用于「边读边累计」判定：我们没读完，所以只能说下限。

    上限数字从 `config.UPLOAD_MAX_BYTES` 算出来而不是写死 16：改口径时文案
    跟着变，不会出现「提示 16 MB 但实际只收 8 MB」。
    """
    limit_mb = config.UPLOAD_MAX_BYTES // (1024 * 1024)
    prefix = "这张至少" if at_least else "这张"
    return _error(f"图片太大：上限 {limit_mb} MB，{prefix} {_mb(seen_bytes)}", 413)


def _disk_full(free_bytes: int | None, detail: str = "") -> JSONResponse:
    """507。`free_bytes=None` 表示判不出剩余量（只可能来自写盘失败那条路径）。"""
    if free_bytes is None:
        tail = f"（写不进去：{detail}）" if detail else ""
        return _error(f"平板空间不够了{tail}，先清理一下", 507)
    return _error(
        f"平板空间不够了（剩余 {free_bytes / (1024**3):.1f} GB），先清理一下", 507
    )


class _TooLarge(Exception):
    """内部信号：请求体累计超过 `UPLOAD_MAX_BYTES`。

    **不能只看 `Content-Length`**：服务端可以声明 100 字节然后吐 1 GB
    （`kb/ai/transport.py` 的 `max_response_bytes` 是同一个教训）。
    边读边累计是唯一可信的判据，`Content-Length` 只是省一次上行流量的预判。
    """

    def __init__(self, seen_bytes: int) -> None:
        super().__init__(f"请求体已读 {seen_bytes} 字节，超过上限")
        self.seen_bytes = seen_bytes


async def _read_body(request: Request) -> bytes:
    """逐块读请求体并在累计超限时**停止读取**。

    `request.stream()` 而不是 `await request.body()`：后者会先把整个请求体收进
    内存再交给我们判大小，于是「拒绝一个 1 GB 的请求」这一步自己先吃掉 1 GB。
    这在 8 GB 平板上不是理论问题。
    """
    limit = config.UPLOAD_MAX_BYTES
    chunks: list[bytes] = []
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > limit:
            raise _TooLarge(seen)
        chunks.append(chunk)
    return b"".join(chunks)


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


def clean_filename(raw: str) -> str:
    """把客户端给的文件名洗成能写进 `items.title` 的标题。六步（设计 §6.5）：

    1. 取前 `FILENAME_MAX_CHARS` 字符（超了截断而不是报错——文件名不是功能）
    2. 反斜杠换成正斜杠，取最后一段（basename）
    3. 去掉所有非可打印字符（控制字符、零宽字符、双向覆盖字符）
    4. 连续空白压成一个空格，去首尾空白
    5. 去掉最后一个扩展名（`截图.png` → `截图`）
    6. 截到 `TITLE_LIMIT`

    ## 它**不**参与路径拼接（这是关键）

    `storage_key` 只由 `item_id + 内容 sha256 + 扩展名（由 mime 映射）` 派生，
    文件名、URL 后缀、客户端给的 ext 三者一个都不进路径。所以
    `?filename=../../etc/passwd.png` 不可能造成路径穿越——它最多变成一个
    难看的标题。

    ## 为什么还要洗

    因为它会写进 `items.title` 并显示在首页列表里。扩展名在第 5 步去掉，
    所以 `evil.html` 也不会作为标题留在库里；即便留着，`pages.py` 的全部输出
    都过 `html.escape`。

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
    # 「去掉最后一个扩展名」而不是 splitext：`.bashrc` 这种以点开头的名字
    # 没有扩展名，splitext 会把整个名字吃掉变成空串。
    dot = text.rindex(".") if "." in text else -1
    stem = text[:dot] if dot > 0 else text
    return stem.strip()[:TITLE_LIMIT]


def upload(pool: Pool, media_root: Path, encoder: ImageEncoder) -> Handler:
    """handler 工厂。三个注入点都是构造参数（与 `persist.store_media` 同风格）。

    `encoder` 收参数而不是自己 import Pillow：与 `store_media` 同一口径——
    真实实现只在 `persist.production_encoder()` 装配一次。测试注入假编码器就
    不必装 Pillow，也不必构造真图片。

    `pool` 与 `media_root` 由 `app.create_app` 注入，闭包捕获（与既有 handler 一致）。
    """

    async def handler(request: Request) -> Response:
        started = time.monotonic()

        # ② Content-Length 预判：明显超限就不必让客户端上传完
        declared = _declared_length(request.headers.get("content-length"))
        if declared is not None and declared > config.UPLOAD_MAX_BYTES:
            return _too_large(declared, at_least=False)

        # ③ 边读边累计（唯一可信的判据）
        try:
            body = await _read_body(request)
        except _TooLarge as exc:
            return _too_large(exc.seen_bytes, at_least=True)

        # ④ 空体：0 字节不可能是图，但也不能走到「解码失败」那边去——
        #    否则用户看到的是「这张图打不开」，而真实原因是请求根本没带内容。
        if not body:
            return _error(_MSG_EMPTY, 400)

        declared_mime = request.headers.get("content-type", "")

        # ⑤ sniff 早退：声明头与魔数都不像图 → 415，省一次解码。
        #    注意这一步**不产出落库的 mime**，它只决定「要不要继续」。
        if sniff.sniff_mime(body, declared_mime) is None:
            return _error(_MSG_UNSUPPORTED, 415)

        # ⑥ 磁盘闸门：在**解码之前**。解码要占几十 MB 内存，而磁盘满时我们
        #    本来就要拒。`None`（判不出）按「继续尝试」处理——判不出不等于没空间，
        #    让写盘去撞真实的 OSError，错误信息更具体。
        free = persist.free_bytes(media_root)
        if free is not None and free < config.MIN_FREE_BYTES:
            return _disk_full(free)

        # ⑦⑧ 重编码（剥 EXIF）+ 对重编码后的字节算指纹
        try:
            payload, mime, ext, sha256, width, height = persist.encode_bytes(
                body,
                role=UPLOAD_ROLE,
                declared_mime=declared_mime,
                encoder=encoder,
                profile="upload",
            )
        except UnsupportedImageError as exc:
            log.info("上传被拒（格式）：%s", exc)
            return _error(_MSG_UNSUPPORTED, 415)
        except EncodeError as exc:
            # 含 `BrokenImageError`。两者分开的理由只有一个：**给用户的下一步
            # 动作不同**——415 是「换一张图」，400 是「这张图坏了，重存一次试试」。
            log.info("上传被拒（内容）：%s", exc)
            return _error(_MSG_BROKEN, 400)

        title = clean_filename(request.query_params.get("filename", ""))

        # ⑨ 幂等查询：命中活着的图片条目就**不写盘、不插行**
        with pool.connection() as conn:
            existing = attachments_store.find_image_by_sha256(conn, sha256)
            if existing is not None:
                primary = attachments_store.primary_media_id(conn, existing)
                log.info(
                    "上传命中已有条目 item=%s %d 字节 耗时 %.0f ms",
                    existing,
                    len(payload),
                    (time.monotonic() - started) * 1000,
                )
                return JSONResponse(
                    {
                        "id": existing,
                        "kind": UPLOAD_KIND,
                        "primaryMedia": primary,
                        "duplicate": True,
                    },
                    status_code=200,
                )
            # ⑩ 预留 id（不插行）
            item_id, attachment_id = uploads_store.reserve_ids(conn)

        # ⑪ 派生 key + 写盘。key 只由 `layout.storage_key` 派生——任何「拼一个
        #    key」的写法都是错的。`is_valid_key` 在写盘前再判一次：它是
        #    `/api/media` 的路径穿越防线，超出来说明两层漂移了（编程错误）。
        key = layout.storage_key(item_id, sha256, ext)
        if not layout.is_valid_key(key):
            raise RuntimeError(f"派生出的 storage_key 不合法：{key}")
        try:
            persist.write_bytes(media_root, key, payload)
        except OSError as exc:
            # 磁盘满 / 只读 / 权限。**不是 500**：用户就站在那儿等结果，
            # 必须告诉他「空间不够，先清理一下」，而不是「服务器出错了」。
            log.warning("上传写盘失败 item=%s：%s", item_id, exc)
            return _disk_full(None, detail=str(exc)[:120])

        # ⑫ 一条语句写三表。失败时磁盘上留一个孤儿文件（不可见、R9 清理），
        #    而 `items` 里**不会**出现一条「标题空、没有图、状态却显示已完成」的卡片。
        try:
            with pool.connection() as conn:
                uploads_store.insert_uploaded_image(
                    conn,
                    item_id=item_id,
                    attachment_id=attachment_id,
                    storage_key=key,
                    mime=mime,
                    size_bytes=len(payload),
                    width=width or 0,
                    height=height or 0,
                    sha256=sha256,
                    title=title,
                    step=UPLOAD_STEP,
                )
        except Exception:  # noqa: BLE001 写库失败要回 500 并留日志，不能谎报成功
            log.exception(
                "上传落库失败 item=%s key=%s（孤儿文件待 R9 清理）", item_id, key
            )
            return _error(_MSG_SAVE_FAILED, 500)

        # 日志**不记文件名原文**（可能含用户隐私），只记长度。
        log.info(
            "上传完成 item=%s att=%s mime=%s %d 字节 耗时 %.0f ms（文件名 %d 字符）",
            item_id,
            attachment_id,
            mime,
            len(payload),
            (time.monotonic() - started) * 1000,
            len(title),
        )
        return JSONResponse(
            {
                "id": item_id,
                "kind": UPLOAD_KIND,
                "primaryMedia": attachment_id,
                "mediaKey": key,
                "duplicate": False,
            },
            status_code=201,
        )

    return handler
