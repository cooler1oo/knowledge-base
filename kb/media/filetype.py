"""文件族（PDF / Word / Excel / zip）的格式判定。**纯标准库，不碰数据库不下载。**

## 为什么不塞进 `sniff.py`

`sniff.sniff_mime` 的契约是「响应头**可采信**」（下载路径用：CDN 给了
`image/jpeg` 我们就信它）；而上传路径的契约是「声明**一律不采信**」。
两种语义混在一个模块里，下一个改的人必然用错——最坏的用错方向是让上传路径
采信 `Content-Type`，那等于把「要不要重编码」交给一个可伪造的输入。

另外两条结构性理由：

1. 文件族有两个自己的异常（415 / 400 各一个），而 `sniff.py` 一个都不抛
   ——它返回 `None` 让调用方决定。
2. 文件族要**读磁盘尾部**（zip 中央目录在文件末尾），而 `sniff.py` 的
   docstring 写着「纯函数，不碰磁盘」。

## 为什么只读字节与中央目录，不解压

六个白名单格式的判据都在前 8 字节内（`%PDF-` 5 字节、OLE2 8 字节、
`PK\\x03\\x04` 4 字节），唯一需要更多信息的是「这个 zip 装的是 docx、xlsx
还是普通压缩包」——而 zip 的**中央目录**就是一张「包里有哪些文件」的清单，
它本身不含任何文件内容。`zipfile.ZipFile(path)` 在构造时只解析这张清单，
`namelist()` 只回名字。

**`read()` / `extract()` / `extractall()` 一次都不调**。这不是风格要求，
是 zip 炸弹的唯一防线：42 KB 的压缩包可以解出 4.5 PB，而它在不解压时
完全无害。这条约束由 `tests/test_media_filetype.py` 的 monkeypatch 用例钉住
（把 `ZipFile.read` 改成抛 `AssertionError`，docx 仍必须判定成功）。
"""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path
from typing import Final

from . import config

#: OLE2 复合文档魔数。Word 97 的 `.doc` 与 Excel 97 的 `.xls` 用的是**同一个**
#: 容器，这个字节串完全相同——两者只能靠容器内的流名区分，而 stdlib 没有
#: CFB 解析器（见 `mime_of_file` 的 OLE2 分支）。
_OLE2_MAGIC: Final[bytes] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

#: PDF 头。规范允许 `%PDF-` 之前有少量垃圾字节，但白名单只需要认「正常的 PDF」
#: ——浏览器与所有 PDF 生成器产出的文件都以这 5 个字节开头。
_PDF_MAGIC: Final[bytes] = b"%PDF-"

#: zip 的三种开头。**三个都要认**：
#:
#: - `PK\x03\x04` 常规 zip（有条目）
#: - `PK\x05\x06` 零条目的空 zip（用户把空文件夹压成包）——它只有 22 字节的
#:   EOCD，没有本地文件头
#: - `PK\x07\x08` 分卷 zip 的后续卷
#:
#: 只认第一种的后果是「一个结构完整、只是没内容的 zip 拿到 415」，
#: 而用户完全无法理解为什么空压缩包「格式不支持」。
_ZIP_MAGICS: Final[tuple[bytes, ...]] = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
)

#: OOXML 包的标记文件。ISO/IEC 29500 Part 2 要求它必须在包根。
_OOXML_MARKER: Final[str] = "[Content_Types].xml"

#: EOCD（End Of Central Directory）签名与固定部分长度。固定部分 22 字节，
#: 后面可以跟一个最长 65535 字节的注释（这就是「要往尾部多读 64 KiB」的依据）。
_EOCD_SIG: Final[bytes] = b"PK\x05\x06"
_EOCD_MIN: Final[int] = 22
_EOCD_MAX_TOTAL: Final[int] = _EOCD_MIN + 0xFFFF

#: 压缩包内条目名的前缀 → OOXML 的子类型。**顺序有意义**：`[Content_Types].xml`
#: 是必要条件，前缀决定是哪一个。
_OOXML_PREFIX: Final[tuple[tuple[str, str], ...]] = (
    (
        "word/",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    (
        "xl/",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
)


class UnsupportedFileError(Exception):
    """内容不在白名单。API 映射成 **415**。

    与 `BrokenFileError` 分开的理由与 M1-03 的 415/400 同一条：
    **用户的下一步动作不同**。415 是「换个文件」，400 是「这个文件没传完，
    重传一次」。合并之后用户在两个完全不同的处境里看到同一句话。
    """


class BrokenFileError(Exception):
    """认得魔数但结构读不出来（zip 中央目录坏、截断）。API 映射成 **400**。"""


#: 允许入库的六个 mime。**精确枚举，不是前缀**——`text/*` 在
#: `attachments_mime_allowed` 的前缀白名单里，但上传入口一律不收：
#: 一个 `text/html` 存进去再被 `/api/media` 同源返回就是一个 XSS 入口，
#: 而文件路径**没有解码器**当第二道闸门（图片有 Pillow）。
FILE_MIMES: Final[tuple[str, ...]] = (
    "application/pdf",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/zip",
)

#: 判族只需要前 8 字节（最长的判据是 OLE2 的 8 字节）。留 16 是给
#: 「将来有一个判据落在偏移 8–15」的余量，且 16 字节的读放大可忽略。
_HEAD_BYTES: Final[int] = 16


def head_family(head: bytes) -> str | None:
    """只看开头这段字节：`'image'` / `'file'` / `None`（两者都不是）。

    **不收 `declared_mime`**：这一步只回答「要不要继续收这个请求体」，
    收下之后由族分支各自做精确判定。图片族交 `persist.encode_bytes`
    （最终 mime 来自 Pillow 解码出的格式），文件族交 `mime_of_file`
    （最终 mime 来自魔数 + zip 中央目录）。

    | 字节头 | 族 |
    |---|---|
    | `%PDF-` | file |
    | `\\xd0\\xcf\\x11\\xe0\\xa1\\xb1\\x1a\\xe1`（OLE2） | file |
    | `PK\\x03\\x04` / `PK\\x05\\x06` / `PK\\x07\\x08` | file |
    | jpeg / png / gif / webp（偏移 8）/ avif（偏移 4） | image |
    | 其余 | None → 415 |

    判据全部落在前 8 字节内（avif 的 brand 在偏移 8–12），所以调用方的判族
    缓冲 `config.UPLOAD_SNIFF_BYTES`（64 KiB）足够，且**误传的文件只需上传
    64 KiB 就被拒**——这是本轮相对「读完整请求体再判」的主要收益。
    """
    if head.startswith(_PDF_MAGIC):
        return "file"
    if head.startswith(_OLE2_MAGIC):
        return "file"
    if head[:4] in _ZIP_MAGICS:
        return "file"
    if _looks_like_image(head):
        return "image"
    return None


def _looks_like_image(head: bytes) -> bool:
    """图片魔数。**只是判族用**，最终 mime 由 Pillow 解码结果决定。

    与 `sniff._sniff_magic` 有两处刻意的不同：

    1. 这里认 AVIF（`ftyp` + `avif`/`avis` 品牌）。`sniff._sniff_magic` 不认它，
       因为下载路径靠响应头认 avif——若这里也漏掉，一张**声明正确**的 avif
       会在判族那一步拿到族 `None`，于是 M1-03 能收的图变成 415。
    2. 这里**只认 avif 的 ftyp 品牌**，不认任意 `ftyp`。任意 ftyp 会把 mp4
       视频归到图片族（然后被 415），而 415 的文案会说「这种图片格式存不了」
       ——对一段视频说「图片格式」是一句错话。
    """
    if head.startswith(b"\xff\xd8\xff"):  # jpeg
        return True
    if head.startswith(b"\x89PNG\r\n\x1a\n"):  # png
        return True
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):  # gif
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return True
    return False


def mime_of_file(path: Path, *, declared_mime: str, filename: str) -> str:
    """文件族的确切 mime。返回 `FILE_MIMES` 之一；不在白名单抛
    `UnsupportedFileError`，结构损坏抛 `BrokenFileError`。

    收**路径**而不是字节：zip 的判据在文件尾部（中央目录），拿 `bytes`
    等于要求调用方把 64 MiB 留在内存里——那正是本轮要消掉的东西。

    ## 四个分支的顺序

    | 顺序 | 内容判据 | 结论 | 声明/文件名参与吗 |
    |---|---|---|---|
    | ① | 前 5 字节 `%PDF-` | `application/pdf` | 不参与 |
    | ② | OLE2 魔数 | 声明 → 文件名扩展名 → 415 | **是**（唯一一处，见 `_ole2_mime`） |
    | ③ | `PK` 三种开头 | 中央目录闸门 → docx / xlsx / zip / 415 / 400 | 不参与 |
    | ④ | 其余 | `UnsupportedFileError` | 不参与 |

    ## `declared_mime` / `filename` 的安全边界

    它们只影响 ② 里「doc 还是 xls」这一个二选一，取值限定在两个固定 mime
    之间，**不可能产出白名单外的类型**（不是 OLE2 的字节根本走不到这里）。
    而这个值不进路径（`storage_key` 的扩展名来自 `layout.MIME_EXT`）、
    不进 HTML（`pages.py` 全过 `html.escape`）、不进渲染（文件族一律
    `Content-Disposition: attachment`）。最坏结果是用户自己的一份 OLE2 文件
    被标成另一个 OLE2 类型，即默认打开程序不对。
    """
    head = _read_head(path)

    if head.startswith(_PDF_MAGIC):
        return _checked("application/pdf")
    if head.startswith(_OLE2_MAGIC):
        return _checked(_ole2_mime(declared_mime=declared_mime, filename=filename))
    if head[:4] in _ZIP_MAGICS:
        return _checked(_zip_mime(path))
    raise UnsupportedFileError("内容不在白名单（魔数既不认识 PDF、OLE2，也不认识 zip）")


def _checked(mime: str) -> str:
    """白名单自检。每个分支的返回值都要过这一道。

    `mime_of_file` 的返回值是**落库的 mime**，而文件族没有解码器当第二道闸门
    （图片族的第二道是「Pillow 解码成功」）。所以「返回值必须在白名单内」
    要在这里判一次：将来有人给 `_zip_mime` 加一个 `application/vnd.ms-powerpoint`
    分支（PPT 今天明确不收），这条会立刻拦下，而不是让一个白名单外的 mime
    一路走到 `attachments_mime_allowed` 的 CHECK。
    """
    if mime not in FILE_MIMES:
        raise UnsupportedFileError(f"判定出的类型不在白名单内（{mime}）")
    return mime


def _read_head(path: Path) -> bytes:
    """读文件头 `_HEAD_BYTES` 字节。

    读不出来（文件在判定的这几毫秒里被删、权限变化）按「不在白名单」处理：
    调用方的下一步永远是给用户一句话，而 415 的文案（换个文件）比 500
    （保存失败）更贴近「这份文件没能存下来」。
    """
    try:
        with path.open("rb") as handle:
            return handle.read(_HEAD_BYTES)
    except OSError as exc:
        raise UnsupportedFileError(f"文件读不出来（{exc}）") from exc


def _ole2_mime(*, declared_mime: str, filename: str) -> str:
    """OLE2 容器 → `application/msword` 或 `application/vnd.ms-excel`。

    ## 为什么这里允许客户端输入参与

    `.doc` 与 `.xls` 的魔数**完全相同**（同一个 CFB 容器，只有内部的流名不同：
    `WordDocument` vs `Workbook`）。stdlib 没有 CFB 解析器，唯一能解析的
    `olefile` 是第三个外部依赖，而本轮一个都不许加（见设计 §10 的逐条理由）。

    ## 为什么不用「在字节里搜 `WordDocument` 字符串」这条捷径

    一个 Word 文档可以内嵌一个 Excel 对象，两个字符串会同时出现，谁先命中
    纯看字节顺序——那是掷骰子，而掷错的表现是「有的 .doc 存成 .xls，有的不」。
    可解释的规则胜过碰巧能跑的经验规则。

    ## 判据顺序：声明 mime → 文件名扩展名 → 抛

    先看声明是因为浏览器对新格式的扩展名映射通常是对的；文件名是兜底
    （`Content-Type` 常常是空串或 `application/octet-stream`）。
    两者都判不出才 415，且文案告诉用户「改个名再传就能过」——这是真的。
    """
    declared = declared_mime.split(";", 1)[0].strip().lower()
    if declared == "application/msword":
        return "application/msword"
    if declared == "application/vnd.ms-excel":
        return "application/vnd.ms-excel"

    # 只看 basename 的最后一段扩展名，大小写不敏感。`..\..\evil.doc` 这类
    # 名字在这里无害：它不参与任何路径拼接（`storage_key` 的扩展名来自 mime）。
    base = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base.endswith(".doc"):
        return "application/msword"
    if base.endswith(".xls"):
        return "application/vnd.ms-excel"

    raise UnsupportedFileError(
        "这是一份老版 Office 文件（doc 或 xls），但看不出是 Word 还是 Excel；"
        "把文件名改成 .doc 或 .xls 再传一次"
    )


def _zip_mime(path: Path) -> str:
    """zip 容器 → docx / xlsx / zip，或抛。

    三步，顺序固定：

    1. **中央目录体积闸门**（`ZIP_MAX_CD_BYTES`）。这是文件路径唯一的内存风险：
       `zipfile` 按 46 字节一条建 `ZipInfo`（约 300 字节/条），一个 8 MiB 的
       中央目录能占约 26 MB 内存。**必须在构造 `ZipFile` 之前判**
       （`tests/test_media_filetype.py` 用 monkeypatch `ZipFile.__init__` 计数钉住）。
    2. `zipfile.ZipFile(path).namelist()`——**只读目录**。
    3. 按条目名分类：有 `[Content_Types].xml` 且含 `word/` → docx；
       含 `xl/` → xlsx；有标记但没有这两者（`ppt/`、odt 等）→ 415；
       没有标记 → 普通 zip。

    `BadZipFile` → `BrokenFileError`（400：「可能没传完，重新传一次」）：
    魔数说它是 zip，结构却读不出，最可能的原因是上传被截断——那是可重试的，
    与「格式不支持」是两件事。
    """
    cd_size = _zip_central_dir_size(path)
    if cd_size > config.ZIP_MAX_CD_BYTES:
        raise UnsupportedFileError(
            f"压缩包的条目表太大（{cd_size} 字节，上限 {config.ZIP_MAX_CD_BYTES}）"
        )

    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise BrokenFileError(f"压缩包结构读不出来（{exc}）") from exc
    except OSError as exc:
        raise BrokenFileError(f"压缩包读不出来（{exc}）") from exc

    if _OOXML_MARKER not in names:
        # 没有 OOXML 标记就是普通的 zip（含 .jar / .apk / .pages —— 它们也是
        # zip 容器）。**刻意不按包内特征拒掉它们**：那会让用户手里这份文件的
        # 内容丢失，比扩展名变成 .zip 更糟。
        return "application/zip"

    for prefix, mime in _OOXML_PREFIX:
        if any(name.startswith(prefix) for name in names):
            return mime

    # 有 OOXML 标记但既没有 word/ 也没有 xl/：pptx / potx / odt 之类。
    # 本轮的 PRD 只列了 PDF / Word / Excel / 压缩包，它们的 mime 也都在
    # `attachments_mime_allowed` 内（`application/vnd.` 前缀），技术上能收；
    # 按 PRD 原文不收，415 的文案直接列出收什么。
    raise UnsupportedFileError("这是一份我们不收的 Office 文件（比如 PPT）")


def _zip_central_dir_size(path: Path) -> int:
    """从 EOCD 里读出中央目录的字节数。读不到 EOCD 返回 0。

    ## 为什么自己读 EOCD

    `zipfile` 也读它，但那是在 `ZipFile.__init__` 里——而我们要在**构造之前**
    就决定「这个中央目录大到不该解析」。闸门必须在消费内存的那一步之前。

    ## 为什么从尾部找

    EOCD 是 zip 的最后一个结构，后面只可能跟一个 ≤65535 字节的注释。
    所以从尾部读 `22 + 65535` 字节就够，且必须取**最后一个**签名
    （注释里可以出现 `PK\\x05\\x06` 的字节，但那只会出现在签名之后
    ——取最后一个才可能取到真正的 EOCD……注释里含该签名的极端情况下
    两者都会命中，此时 zipfile 自己也会这样判，我们与它的结论保持一致即可）。

    ## 读不到 EOCD 为什么返回 0 而不是抛

    返回 0 让闸门放行，交给 `zipfile` 报 `BadZipFile` → 400「可能没传完」。
    在这里抛 415 会把「上传被截断」说成「格式不支持」，用户会去换文件
    而不是重传。判据的分界是**给用户的下一步动作**，不是技术分类。
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            window = min(size, _EOCD_MAX_TOTAL)
            handle.seek(size - window)
            tail = handle.read(window)
    except OSError:
        return 0

    index = tail.rfind(_EOCD_SIG)
    if index < 0 or len(tail) - index < _EOCD_MIN:
        return 0
    # EOCD 布局（固定部分）：
    #   0..3 签名 | 4..5 磁盘号 | 6..7 中央目录起始磁盘 | 8..9 本盘条目数
    #   10..11 总条目数 | 12..15 中央目录字节数 | 16..19 中央目录偏移 | 20..21 注释长度
    (size_cd,) = struct.unpack("<I", tail[index + 12 : index + 16])
    return int(size_cd)
