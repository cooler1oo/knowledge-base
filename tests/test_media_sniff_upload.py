"""`sniff.mime_for_format`：Pillow 的 `Image.format` → mime（纯逻辑）。

**这个函数是「落库的 mime 从哪里来」的唯一答案**（M1-03 设计 §9）：

    mime 的唯一真相 = Pillow 解码出的 Image.format → mime_for_format

请求头与字节头魔数只用于早退，都不产出 mime。所以这张表必须与
`layout.MIME_EXT` **一一对应**：多一个（比如登记了 `image/bmp`）会让
`attachments_mime_allowed` 的 `image/` 前缀放它入库，而 `layout` 没有
`bmp` 的扩展名映射，于是 `/api/media` 的 `is_valid_key` 会拒绝那个 key
——现象是「存进去了但读不出来」，两边都不报错。少一个（漏登记 WebP）会让
一张正常的 webp 被判 415。

本文件用两条静态断言钉住这两张表的一致性，再用五条映射用例钉住行为。
"""

from __future__ import annotations

import pytest

from kb.media import encode, layout, sniff

# ── 映射本身 ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("pillow_format", "expected"),
    [
        ("JPEG", "image/jpeg"),
        ("PNG", "image/png"),
        ("GIF", "image/gif"),
        ("WEBP", "image/webp"),
        ("AVIF", "image/avif"),
    ],
)
def test_五种格式都能映射(pillow_format: str, expected: str) -> None:
    assert sniff.mime_for_format(pillow_format) == expected


@pytest.mark.parametrize("pillow_format", ["BMP", "TIFF", "ICO", "PDF", ""])
def test_未登记的格式返回None(pillow_format: str) -> None:
    """返回 `None` 而不是猜一个 `image/*`：调用方据此回 415。

    猜的后果是「BMP 存进去了，但 `/api/media` 因为扩展名映射没有 bmp 而 404」。
    """
    assert sniff.mime_for_format(pillow_format) is None


def test_大小写与多余空白容错() -> None:
    """`Image.format` 在 Pillow 里恒为大写，但这是**别人的约定**。

    本函数是公开函数，不该假设调用方一定传了干净值——与 `layout.ext_for_mime`
    先剥 `;charset=` 同一个理由。
    """
    assert sniff.mime_for_format("jpeg") == "image/jpeg"
    assert sniff.mime_for_format("  Png ") == "image/png"


# ── 两张表的一致性（静态，不需要图片）──────────────────────


def test_表里每个mime都在layout里有扩展名() -> None:
    """**这条是「存进去但读不出来」的唯一防线。**

    `attachments_mime_allowed` 只做前缀白名单，`image/bmp` 能过 CHECK；
    而 `layout.MIME_EXT` 没有对应项时 `storage_key` 派生不出来，`ext_for_mime`
    返回 `None`，端点才拒绝——那时请求已经到了落库前一步，错误表现是 415
    但原因完全对不上（用户手里是一张普通 BMP）。
    """
    for pillow_format in ("JPEG", "PNG", "GIF", "WEBP", "AVIF"):
        mime = sniff.mime_for_format(pillow_format)
        assert mime is not None, f"{pillow_format} 没有登记 mime"
        assert layout.ext_for_mime(mime) is not None, f"{mime} 在 layout 里没有扩展名"


def test_输出族表的键与mime表的键完全相同() -> None:
    """`encode.UPLOAD_OUTPUT_FORMAT`（保族输出）与 `sniff._FORMAT_MIME`（mime 真相）
    的键集合必须相同。

    漂移的两种形态都很隐蔽：

    - 输出族多一个键：那种输入会被解码、被重编，然后 `mime_for_format(out)`
      查不到 → `rewrite` 抛 `RuntimeError`（编程错误，不是 415）。用户看到 500。
    - mime 表多一个键：那种格式被判为「支持」，但 `rewrite` 里查不到输出族
      → 415，而它其实本来该能存。
    """
    assert set(encode.UPLOAD_OUTPUT_FORMAT) == {
        "JPEG",
        "PNG",
        "GIF",
        "WEBP",
        "AVIF",
    }
    for out_format in encode.UPLOAD_OUTPUT_FORMAT.values():
        assert sniff.mime_for_format(out_format) is not None, (
            f"输出族里的 {out_format} 在 sniff 里没有 mime"
        )


# ── M1-04：role='doc' 的交叉检查（文件族没有解码器当第二道闸门）──────


@pytest.mark.parametrize(
    "mime",
    [
        "application/pdf",
        "application/zip",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ],
)
def test_文件族六个mime都能当doc角色(mime: str) -> None:
    """`filetype.FILE_MIMES` 的每一个值都必须过 `role='doc'` 的前缀表。

    少登记一个的表现是「这种文件能判定但存不下来」，而两处都不报错。
    """
    assert sniff.mime_matches_role(mime, "doc") is True


@pytest.mark.parametrize("mime", ["text/html", "text/plain", "image/png", ""])
def test_白名单外的mime不能当doc角色(mime: str) -> None:
    """**这条不是冗余，是文件族的第二道闸门。**

    图片族有「Pillow 解码成功」当第二道闸门——伪造不出一个 Pillow 能解码成
    PNG 的 HTML。文件族没有解码器，所以 `api/upload.py` 在拿到
    `filetype.mime_of_file` 的返回值之后要再过一遍这里。将来有人往
    `FILE_MIMES` 里加了 `text/plain`，这条会立刻拦下；而
    `attachments_role_allowed` 的 CHECK 只校验 `role` 字符串，拦不住 mime。
    """
    assert sniff.mime_matches_role(mime, "doc") is False


def test_doc角色不接受视频与音频前缀() -> None:
    """`role='doc'` 只接受四个 application 前缀，不是「任意非图片」。

    写成「非 image/ 即可」的后果是「一段 mp4 声明成文件就能入库」。
    """
    assert sniff.mime_matches_role("video/mp4", "doc") is False
    assert sniff.mime_matches_role("audio/mpeg", "doc") is False
