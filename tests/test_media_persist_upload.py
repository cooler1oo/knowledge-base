"""`persist.store_bytes` / `encode_bytes` / `write_bytes` / `free_bytes`（M1-03 T02）。

## 这些用例守什么

`store_bytes` 是**下载与上传共用的唯一尾部**：sniff → role 对齐 → 编码 → 扩展名
→ sha256 → key → 写盘 → `StoredBlob`。抽出它的直接收益是「上传的 mime 规则」与
「下载的 mime 规则」不会各自漂移（漂移的表现是「有的图能存有的不能」，两边都不报错），
代价是**同一段代码要为两种错误口径服务**：

| 底层抛出 | worker（`store_media` → `_one`） | 上传端点（`api/upload.py`） |
|---|---|---|
| `UnsupportedImageError` | `SkippedMedia`（这条跳过） | **415** |
| `BrokenImageError` | `SkippedMedia` | **400** |
| `OSError`（写盘） | `SkippedMedia('写盘失败…')` | **507** |

所以本文件两类用例都写：一类验「异常按契约抛出、不是四不像」，
一类验「`_one` 仍能把它收成 skipped」——后者是 R8 的回归。

**全部用构造参数注入的假实现，不 monkeypatch**（与 `test_media_persist.py` 同一口径）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from kb.media import config, layout
from kb.media.encode import BrokenImageError, EncodeError, UnsupportedImageError
from kb.media.fetch import DownloadError
from kb.media.models import MediaSpec, PinnedTarget, StoredBlob
from kb.media.persist import (
    encode_bytes,
    free_bytes,
    production_encoder,
    store_bytes,
    store_media,
    write_bytes,
)

# 1x1 PNG 的真字节（含正确魔数，`sniff` 能认）
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00"
    b"\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


# ── 假实现（构造参数注入）────────────────────────────────────


class RecordingEncoder:
    """两个方法都记调用，行为可脚本化。上传/下载两条分支的**唯一**区分手段。"""

    def __init__(
        self,
        *,
        download_result: tuple[bytes, int | None, int | None] | None = None,
        upload_result: tuple[bytes, str, int, int] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.normalize_calls: list[tuple[int, int]] = []
        self.rewrite_calls: list[tuple[int, int, int]] = []
        self._download = download_result or (PNG, 640, 480)
        self._upload = upload_result or (PNG, "image/png", 640, 480)
        self._error = error

    def normalize(
        self, data: bytes, *, long_side: int, max_bytes: int
    ) -> tuple[bytes, int | None, int | None]:
        self.normalize_calls.append((long_side, max_bytes))
        if self._error is not None:
            raise self._error
        return self._download

    def rewrite(
        self, data: bytes, *, long_side: int, max_bytes: int, max_pixels: int
    ) -> tuple[bytes, str, int, int]:
        self.rewrite_calls.append((long_side, max_bytes, max_pixels))
        if self._error is not None:
            raise self._error
        return self._upload


class FakeDownloader:
    def __init__(self, value: object) -> None:
        self._value = value
        self.calls = 0

    def get(
        self, target: PinnedTarget, *, max_bytes: int, deadline: float
    ) -> tuple[int, dict[str, str], bytes]:
        self.calls += 1
        if isinstance(self._value, Exception):
            raise self._value
        status, headers, data = self._value  # type: ignore[misc]
        return int(status), dict(headers), bytes(data)


class FixedResolver:
    def __call__(self, host: str, port: int) -> list[str]:
        return ["8.8.8.8"]


def _spec(url: str = "https://cdn.example/a.jpg") -> MediaSpec:
    return MediaSpec(role="cover", url=url, sort_order=0)


def _store(media_root: Path, *, encoder: object, **kwargs: object) -> StoredBlob:
    """走 `store_bytes`（**下载口径**，它没有 `profile` 参数了）。"""
    params: dict[str, object] = {
        "role": "image",
        "item_id": 7,
        "declared_mime": "image/png",
        "media_root": media_root,
        "encoder": encoder,
    }
    params.update(kwargs)
    return store_bytes(PNG, **params)  # type: ignore[arg-type]


def _encode(
    *, encoder: object, profile: str = "download", **kwargs: object
) -> tuple[bytes, str, str, str, int | None, int | None]:
    """走 `encode_bytes`（不写盘）。`profile` 只存在于这一层。"""
    params: dict[str, object] = {
        "role": "image",
        "declared_mime": "image/png",
        "encoder": encoder,
        "profile": profile,
    }
    params.update(kwargs)
    return encode_bytes(PNG, **params)  # type: ignore[arg-type]


# ── 判据 1：profile 决定走哪一组口径 ────────────────────────


def test_upload_profile走rewrite() -> None:
    encoder = RecordingEncoder()

    _, mime, _, _, _, _ = _encode(encoder=encoder, profile="upload")

    assert len(encoder.rewrite_calls) == 1, "上传口径必须调 rewrite"
    assert encoder.normalize_calls == [], (
        "上传口径不许调 normalize（它会原样返回，把 EXIF 留在盘上）"
    )
    assert mime == "image/png"


def test_store_bytes走normalize(tmp_path: Path) -> None:
    """`store_bytes` 固定走下载口径——它没有 `profile` 参数（设计 §8.3）。"""
    encoder = RecordingEncoder()

    blob = _store(tmp_path, encoder=encoder)

    assert len(encoder.normalize_calls) == 1
    assert encoder.rewrite_calls == []
    assert blob.mime == "image/png"


def test_upload_profile传的是上传那一组常量() -> None:
    """三个参数一个都不能串：串了的表现是「截图被压到 200 KiB」（字迹糊）
    或「上传的图不被像素闸门保护」（平板 OOM）。
    """
    encoder = RecordingEncoder()

    _encode(encoder=encoder, profile="upload")

    assert encoder.rewrite_calls == [
        (config.UPLOAD_LONG_SIDE, config.UPLOAD_TARGET_BYTES, config.UPLOAD_MAX_PIXELS)
    ]


def test_download_profile传的是下载那一组常量(tmp_path: Path) -> None:
    encoder = RecordingEncoder()

    _store(tmp_path, encoder=encoder)

    assert encoder.normalize_calls == [(config.LONG_SIDE, config.TARGET_BYTES)]


def test_upload_profile的mime来自编码器而不是请求头() -> None:
    """上传的 mime 只来自 Pillow 解码出的格式。

    这条用「声明 jpeg、编码器却说是 png」的构造把它钉住：谁要图省事拿
    `declared_mime` 当落库值，这条立刻红。
    """
    encoder = RecordingEncoder(upload_result=(PNG, "image/png", 10, 10))

    _, mime, _, _, _, _ = _encode(
        encoder=encoder, profile="upload", declared_mime="image/jpeg"
    )

    assert mime == "image/png", "mime 被请求头污染了"


def test_store_bytes不再接受profile参数(tmp_path: Path) -> None:
    """**规格断言**：设计 §8.3「不为没有人调用的东西留实现」。

    `store_bytes(profile="upload")` 曾经存在过，但生产里没有任何调用者
    （上传端点走 `encode_bytes` + `write_bytes`，因为查重必须插在编码与写盘之间）。
    这条用例让「有人为了对称把参数加回来」变成红灯，而不是让它安静地变成死代码。
    """
    with pytest.raises(TypeError):
        store_bytes(  # type: ignore[call-arg]
            PNG,
            role="image",
            item_id=7,
            declared_mime="image/png",
            media_root=tmp_path,
            encoder=RecordingEncoder(),
            profile="upload",
        )


# ── 判据 2：三类异常按契约抛出 ──────────────────────────────


def test_格式不支持时抛UnsupportedImageError(tmp_path: Path) -> None:
    """`UPLOAD_OUTPUT_FORMAT` 里没有的格式 → 415。用声明头 + 真实字节构造：
    字节是 PNG（魔数过），但编码器说它是 `image/bmp`（不在 layout 里）。
    """
    encoder = RecordingEncoder(upload_result=(PNG, "image/bmp", 10, 10))

    with pytest.raises(UnsupportedImageError):
        _encode(encoder=encoder, profile="upload")


def test_mime判不出时抛UnsupportedImageError(tmp_path: Path) -> None:
    """一段 HTML：魔数不是图、头也不是可信的 `image/*` → 不进去解码。"""
    with pytest.raises(UnsupportedImageError) as info:
        encode_bytes(
            b"<html>403</html>",
            role="image",
            declared_mime="text/html",
            encoder=RecordingEncoder(),
            profile="upload",
        )
    assert "mime" in str(info.value)


def test_role与mime不符时也拒绝(tmp_path: Path) -> None:
    """两条路径都做 role 对齐（设计 §3.4 的「sniff → role 对齐」）。

    上传的输出族只有五种 `image/*`，所以正常调用不会触发；这条守的是
    「有人拿上传路径去存视频封面」——那时库里会出现一条 `role='video'`
    却是 PNG 的附件，而没有任何一层会报错。
    """
    with pytest.raises(UnsupportedImageError) as info:
        _encode(encoder=RecordingEncoder(), profile="upload", role="video")
    assert "不符" in str(info.value)


def test_编码器抛BrokenImageError原样穿透(tmp_path: Path) -> None:
    """不许被包装成别的类。上传端点靠异常类型决定 415 / 400，
    包装成基类会让「这张图坏了」变成「这个格式存不了」，用户去换一张同样的图。
    """
    encoder = RecordingEncoder(error=BrokenImageError("这张图坏了"))

    with pytest.raises(BrokenImageError):
        _encode(encoder=encoder, profile="upload")


def test_写盘失败抛OSError而不是Skip(tmp_path: Path) -> None:
    """上传路径要分辨「写盘失败 → 507」，所以 `write_bytes` 原样抛 `OSError`。

    构造手法：把 `media_root` 做成一个**文件**，于是建目录就失败（ENOTDIR）。
    """
    broken = tmp_path / "not-a-dir"
    broken.write_text("x", encoding="utf-8")

    with pytest.raises(OSError):
        _store(broken, encoder=RecordingEncoder())


# ── 判据 2 的回归面：worker 仍把它收成 skipped ──────────────


def _run_media(tmp_path: Path, *, encoder: object) -> object:
    return store_media(
        [_spec()],
        item_id=7,
        media_root=tmp_path,
        downloader=FakeDownloader((200, {"content-type": "image/png"}, PNG)),  # type: ignore[arg-type]
        encoder=encoder,  # type: ignore[arg-type]
        resolver=FixedResolver(),  # type: ignore[arg-type]
    )


def test_worker把UnsupportedImageError收成skipped(tmp_path: Path) -> None:
    result = _run_media(
        tmp_path, encoder=RecordingEncoder(error=UnsupportedImageError("格式不支持"))
    )

    assert result.stored == ()  # type: ignore[attr-defined]
    assert "格式不支持" in result.skipped[0].reason  # type: ignore[attr-defined]


def test_worker把写盘失败收成skipped而不是抛(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一张图存不下不该让另外 19 张一起丢——写盘失败在 worker 里是 skipped。

    上传端点对同一个 `OSError` 回 507（用户就站在那儿等结果，必须告诉他原因）。

    ## 为什么这里用 monkeypatch

    写盘失败没有可注入的接缝：`media_root` 是构造参数，但「磁盘满 / 只读」
    是一个**环境事实**，不是依赖。把 `media_root` 做成文件只能验到
    `_ensure_root`（那是 `RuntimeError`，另一种错误），碰不到写盘那一刻。
    所以让 `os.replace` 抛 `OSError` —— 与 `test_磁盘不足时整段跳过` 改
    `shutil.disk_usage` 同一手法、同一理由。
    """
    import kb.media.persist as persist_module

    def boom(_src: object, _dst: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(persist_module.os, "replace", boom)

    result = _run_media(tmp_path, encoder=RecordingEncoder())

    assert result.stored == ()  # type: ignore[attr-defined]
    assert "写盘失败" in result.skipped[0].reason  # type: ignore[attr-defined]


def test_worker把编码器未预期异常收成skipped(tmp_path: Path) -> None:
    """注入的编码器可能抛任何东西。收成**基类** `EncodeError`（不是两个子类）：
    未预期异常既不确定是「格式问题」也不确定是「内容问题」。
    """
    result = _run_media(
        tmp_path, encoder=RecordingEncoder(error=RuntimeError("Pillow 炸了"))
    )

    assert result.stored == ()  # type: ignore[attr-defined]
    assert "图片处理失败" in result.skipped[0].reason  # type: ignore[attr-defined]


# ── 判据 3：写盘幂等 ───────────────────────────────────────


def test_同样的字节写两次不重写文件(tmp_path: Path) -> None:
    """key 由内容哈希派生，同 key 必然同内容。

    比对 `mtime_ns` 而不是「文件还在」：重写一遍也能让文件还在，只是多一次 IO
    与一次改 mtime。这条也让「重跑 fetch」在文件层完全幂等。
    """
    encoder = RecordingEncoder()

    first = _store(tmp_path, encoder=encoder)
    path = tmp_path / first.storage_key
    mtime_before = path.stat().st_mtime_ns

    second = _store(tmp_path, encoder=encoder)

    assert second.storage_key == first.storage_key
    assert path.stat().st_mtime_ns == mtime_before, "文件被重写了"


def test_不同item同一份字节得到不同key(tmp_path: Path) -> None:
    """`attachments_key_uniq` 是 `storage_key` 上的全局唯一索引，
    而 key 里混了 `item_id`（R8 §0.3）。磁盘上会存两份同样的字节，这是接受的代价。
    """
    encoder = RecordingEncoder()

    first = _store(tmp_path, encoder=encoder, item_id=1)
    second = _store(tmp_path, encoder=encoder, item_id=2)

    assert first.storage_key != second.storage_key
    assert len(list(tmp_path.rglob("*.png"))) == 2


# ── StoredBlob 的字段口径 ──────────────────────────────────


def test_sha256是落盘字节的哈希(tmp_path: Path) -> None:
    """`attachments.sha256` 存的就是磁盘上那份字节的指纹——上传幂等按它查重。
    对「重编码后」的字节算，而不是原始请求体，否则同一张图换个客户端就会算出
    两个指纹、存成两条。
    """
    encoder = RecordingEncoder(download_result=(PNG + b"\x00", 10, 10))

    blob = _store(tmp_path, encoder=encoder)

    on_disk = (tmp_path / blob.storage_key).read_bytes()
    assert blob.sha256 == hashlib.sha256(on_disk).hexdigest()


def test_size_bytes是落盘字节长度而不是原始长度(tmp_path: Path) -> None:
    payload = PNG + b"\x00" * 100
    encoder = RecordingEncoder(download_result=(payload, 10, 10))

    blob = _store(tmp_path, encoder=encoder)

    assert blob.size_bytes == len(payload)
    assert blob.size_bytes != len(PNG)


def test_storage_key落在item目录规则上(tmp_path: Path) -> None:
    """`layout.storage_key(item_id, sha256, ext)` 是唯一派生方式，
    且必须过 `is_valid_key`（`/api/media` 靠它拦路径穿越）。
    """
    blob = _store(
        tmp_path, encoder=RecordingEncoder(), item_id=42, declared_mime="image/webp"
    )

    expected = layout.storage_key(42, hashlib.sha256(PNG).hexdigest(), "webp")
    assert blob.storage_key == expected
    assert layout.is_valid_key(blob.storage_key)
    assert blob.role == "image"


def test_upload的duration_sec恒为None(tmp_path: Path) -> None:
    """本轮只收图片。字段留着是为了将来视频落盘时 `replace_for_item` 签名不用改。"""
    blob = _store(tmp_path, encoder=RecordingEncoder())
    assert blob.duration_sec is None


def test_返回类型是StoredBlob(tmp_path: Path) -> None:
    """**不新增类型**：`StoredBlob` 的字段已覆盖上传需要的一切（设计 §9）。

    加一个 `UploadBlob` 只会让 `replace_for_item` 的 `BlobLike` 契约多一个双胞胎。
    """
    blob = _store(tmp_path, encoder=RecordingEncoder())
    assert isinstance(blob, StoredBlob)


# ── encode_bytes：不写盘的前半段 ────────────────────────────


def test_encode_bytes不写盘(tmp_path: Path) -> None:
    """上传端点必须在「编码」与「写盘」之间插一次查重（命中就一个字节都不落盘），
    所以这两步必须能分开调用。
    """
    payload, mime, ext, sha, width, height = encode_bytes(
        PNG,
        role="image",
        declared_mime="image/png",
        encoder=RecordingEncoder(),
        profile="upload",
    )

    assert (payload, mime, ext) == (PNG, "image/png", "png")
    assert sha == hashlib.sha256(PNG).hexdigest()
    assert (width, height) == (640, 480)
    assert list(tmp_path.iterdir()) == [], "encode_bytes 不该产生任何文件"


# ── write_bytes / free_bytes 的公开口径 ────────────────────


def test_write_bytes会建出media_root与incoming目录(tmp_path: Path) -> None:
    """上传路径没有 `store_media` 的 `_ensure_root` 那一步（那是批处理入口的事）。

    目录不存在是可恢复的（第一次上传就该把它建出来），不该变成 500——
    所以建目录放在 `write_bytes` 里，失败时是 `OSError`（→ 507）。
    """
    root = tmp_path / "media-not-yet-created"
    key = "ab/" + "c" * 32 + ".png"

    write_bytes(root, key, PNG)

    assert (root / key).read_bytes() == PNG
    assert (root / config.INCOMING_DIR).is_dir(), ".incoming/ 没建出来"


def test_write_bytes已存在时不重写(tmp_path: Path) -> None:
    key = "ab/" + "d" * 32 + ".png"
    write_bytes(tmp_path, key, PNG)
    mtime_before = (tmp_path / key).stat().st_mtime_ns

    write_bytes(tmp_path, key, PNG)

    assert (tmp_path / key).stat().st_mtime_ns == mtime_before


def test_write_bytes失败不留下part文件(tmp_path: Path) -> None:
    """写到一半失败（磁盘满/只读）时 `.incoming/` 里不能留垃圾：
    它们与正式文件同目录，`stats()` 看不到，会悄悄吃掉磁盘。
    """
    broken = tmp_path / "file-in-the-way"
    broken.write_text("x", encoding="utf-8")

    with pytest.raises(OSError):
        write_bytes(broken, "ab/" + "e" * 32 + ".png", PNG)

    incoming = broken / config.INCOMING_DIR
    assert not incoming.exists() or list(incoming.iterdir()) == []


def test_free_bytes返回正整数(tmp_path: Path) -> None:
    free = free_bytes(tmp_path)

    assert free is not None
    assert free > 0


def test_free_bytes对不存在的路径往上找祖先(tmp_path: Path) -> None:
    """`media_root` 可能还没建（第一次上传之前）。

    往上找第一个存在的祖先，与 `kb/api/health.disk_free_gb` 同一做法——
    直接对不存在的路径调 `disk_usage` 会抛 `FileNotFoundError`。
    """
    assert free_bytes(tmp_path / "nope" / "deeper") is not None


def test_production_encoder能产出PillowEncoder() -> None:
    """真实实现的**唯一装配点**。让 api 自己写 `PillowEncoder()` 会让「真实实现
    在哪装配」出现第二处，代价是「哪天换了编码器只改了一处」。
    """
    from kb.media.encode import PillowEncoder

    assert isinstance(production_encoder(), PillowEncoder)


# ── 下载失败的原因仍带具体信息（回归）──────────────────────


def test_下载失败不影响store_bytes的契约(tmp_path: Path) -> None:
    """`_one` 仍然自己管下载失败，`store_bytes` 只管字节之后的事。"""
    result = store_media(
        [_spec()],
        item_id=7,
        media_root=tmp_path,
        downloader=FakeDownloader(DownloadError("连接超时")),  # type: ignore[arg-type]
        encoder=RecordingEncoder(),  # type: ignore[arg-type]
        resolver=FixedResolver(),  # type: ignore[arg-type]
    )

    assert result.stored == ()
    assert "连接超时" in result.skipped[0].reason


def test_EncodeError的继承关系保证worker不用改代码() -> None:
    """两个新异常都继承 `EncodeError`，所以 `store_media` 里那条**既有**的
    `except EncodeError` 一行都不用改就能接住它们。
    """
    assert issubclass(UnsupportedImageError, EncodeError)
    assert issubclass(BrokenImageError, EncodeError)
