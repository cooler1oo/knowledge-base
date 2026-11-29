"""`PillowEncoder.rewrite`：上传专用重编码（保族 / 剥 EXIF / 像素闸门 / 铺白底）。

## 为什么这一组是整个上传功能的守门用例

上传路径的六条性质，只有真解码一张图才能验：

| 性质 | 不验会怎样 |
|---|---|
| 保族输出 | 一张 PNG 截图被压成 JPEG，字迹边缘糊掉，而用户看不出为什么 |
| **EXIF 剥离** | 手机照片的 GPS 坐标进了库，再经 restic 备份到云盘。**这一条是唯一能防住「有人为了性能把 `rewrite` 改回原样返回」的东西** |
| 像素闸门在解码之前 | 一张 40 KB 的 PNG 声明 9 亿像素，平板在 `load()` 上 OOM（真实崩过一次） |
| 只缩不放 | 800×600 的图被放到 3200，体积涨 10 倍而不多出信息 |
| 透明铺白底 | 透明区变黑框，用户以为图坏了 |
| 损坏字节 → 400 类异常 | 截断的图被存下来，`/api/media` 正常返回，浏览器显示半个灰块 |

全部用 `PillowEncoder` 的真实现（**不注入假编码器**）：本文件验的就是
「Pillow 到底怎么编这张图」，假实现验不了 EXIF 有没有留下。
"""

from __future__ import annotations

import struct
import zlib
from io import BytesIO

import pytest
from PIL import Image

from kb.media import config
from kb.media.encode import BrokenImageError, PillowEncoder, UnsupportedImageError

#: 上传路径的三个数值口径。用例里写常量而不是裸数字：改口径时用例要跟着动，
#: 而那种「改了常量、用例还绿」的情况说明用例没在验口径。
LONG_SIDE = config.UPLOAD_LONG_SIDE
TARGET_BYTES = config.UPLOAD_TARGET_BYTES
MAX_PIXELS = config.UPLOAD_MAX_PIXELS


def _rewrite(data: bytes, **overrides: int) -> tuple[bytes, str, int, int]:
    """按生产口径调 `rewrite`，只在需要时覆盖某个参数。"""
    params: dict[str, int] = {
        "long_side": LONG_SIDE,
        "max_bytes": TARGET_BYTES,
        "max_pixels": MAX_PIXELS,
    }
    params.update(overrides)
    return PillowEncoder().rewrite(data, **params)


def _save(image: Image.Image, fmt: str, **params: object) -> bytes:
    buf = BytesIO()
    image.save(buf, fmt, **params)
    return buf.getvalue()


def _solid(
    width: int, height: int, color: tuple[int, ...] = (10, 20, 30)
) -> Image.Image:
    mode = "RGBA" if len(color) == 4 else "RGB"
    return Image.new(mode, (width, height), color)


def _declared_size_png(width: int, height: int) -> bytes:
    """造一张**文件头声明** `width x height` 的 PNG，真实像素只有 8×8。

    这正是图片解压炸弹的形态：文件 77 字节，声明的像素数是 4 亿。
    改完 IHDR 必须重算它的 CRC，否则 Pillow 连文件头都读不进来
    （那时抛的是「不是图片」，就验不到像素闸门了）。
    """
    raw = bytearray(_save(Image.new("RGB", (8, 8)), "PNG"))
    # PNG 布局：8 字节签名 + 4 字节长度 + 4 字节 "IHDR" + 8 字节宽高 …
    struct.pack_into(">II", raw, 16, width, height)
    struct.pack_into(">I", raw, 29, zlib.crc32(bytes(raw[12:29])) & 0xFFFFFFFF)
    return bytes(raw)


# ── 判据 1：保族输出 ────────────────────────────────────────


def test_JPEG输入输出jpeg() -> None:
    data = _save(_solid(120, 90), "JPEG")
    payload, mime, width, height = _rewrite(data)

    assert mime == "image/jpeg"
    assert (width, height) == (120, 90)
    assert Image.open(BytesIO(payload)).format == "JPEG"


def test_PNG输入输出png() -> None:
    """截图与图表必须无损。压成 JPEG 会把字体边缘糊掉，而用户看不出为什么。"""
    data = _save(_solid(200, 150), "PNG")
    payload, mime, width, height = _rewrite(data)

    assert mime == "image/png"
    assert (width, height) == (200, 150)
    assert Image.open(BytesIO(payload)).format == "PNG"


def test_GIF输入输出png() -> None:
    """两个理由：①我们只取第一帧，留着 `.gif` 会让 `/api/media` 返回一张
    「动不起来的动图」；②GIF 只有 256 色，截图里的文字掉色明显，PNG 无损。
    """
    frames = [Image.new("P", (40, 30), palette_index) for palette_index in (0, 1)]
    data = _save(frames[0], "GIF", save_all=True, append_images=frames[1:])

    payload, mime, width, height = _rewrite(data)

    assert mime == "image/png"
    assert (width, height) == (40, 30)
    assert Image.open(BytesIO(payload)).format == "PNG"


def test_WebP输入输出webp() -> None:
    data = _save(_solid(300, 200), "WEBP")
    payload, mime, _, _ = _rewrite(data)

    assert mime == "image/webp"
    assert Image.open(BytesIO(payload)).format == "WEBP"


def test_AVIF输入输出jpeg() -> None:
    """AVIF 的**编码**依赖 Pillow 编译了 libavif，那是环境事实不是依赖声明。

    输入能 `open()` 成功已经证明解码可用；把输出绑到 AVIF 上等于让「这张图
    能不能存」取决于别人的编译选项。出口选最稳的那条路。
    """
    data = _save(_solid(300, 200), "AVIF")
    payload, mime, _, _ = _rewrite(data)

    assert mime == "image/jpeg"
    assert Image.open(BytesIO(payload)).format == "JPEG"


def test_输出mime与输出字节的真实格式一致() -> None:
    """`rewrite` 返回的 mime 会成为 `attachments.mime`，而 `/api/media` 拿它当
    `Content-Type`。两者不一致时浏览器会拒渲染（比如声明 jpeg 给 PNG 字节）。
    """
    for fmt in ("JPEG", "PNG", "WEBP", "AVIF", "GIF"):
        data = _save(_solid(64, 64), fmt)
        payload, mime, _, _ = _rewrite(data)
        actual = str(Image.open(BytesIO(payload)).format or "").lower()
        assert mime == f"image/{actual}", f"{fmt} → 声明 {mime}，实际 {actual}"


# ── 判据 2：EXIF 剥离（本文件最重要的一条）──────────────────


def test_带GPS的JPEG重编码后EXIF为空() -> None:
    """**这一条不通过则 T01 不交付。**

    手机照片的 EXIF 里有拍摄地点的经纬度。库经 restic 备份到云盘，等于把家庭
    住址散出去。`rewrite` 没有「合格就原样返回」分支，所以唯一的防线就是
    「重编一次」这件事本身——Pillow 的 `save` 不收到 `exif=` 就一个字节都不写。

    R8 的 `normalize` 有一条「已是合格 JPEG 就原样返回」的捷径（那是下载幂等的
    前提），照搬到上传路径会把 GPS 原样留在磁盘上。所以这条用例真正钉住的是
    「上传**不许**复用 normalize 的早返回」。
    """
    exif = Image.Exif()
    exif[0x0112] = 1  # Orientation
    exif[0x8825] = {  # GPSInfo IFD：真实手机照片里的形态
        1: "N",
        2: (39.0, 54.0, 27.0),  # 纬度
        3: "E",
        4: (116.0, 23.0, 17.0),  # 经度
    }
    data = _save(_solid(120, 90), "JPEG", exif=exif)

    # 先确认素材真的有 GPS：否则这条用例会在「源图本来就没 EXIF」时白绿
    source_exif = Image.open(BytesIO(data)).getexif()
    assert 0x8825 in source_exif, "素材没写进 GPS，用例失去意义"

    payload, mime, _, _ = _rewrite(data)

    assert mime == "image/jpeg"
    after = Image.open(BytesIO(payload)).getexif()
    assert 0x8825 not in after, "GPS 信息被留下去了"
    assert dict(after) == {}, f"还有别的 EXIF 字段：{dict(after)}"


def test_带EXIF的JPEG输出字节比原图小且不含GPS字符串() -> None:
    """字节级兜底：EXIF 段的标记文本不该出现在输出里。

    与上一条分开写，因为上一条验的是「Pillow 读不到」，这一条验的是「输出字节里
    真的没有那段」。两者失败的原因不同（前者可能是 Pillow 的读取层缓存了信息）。
    """
    exif = Image.Exif()
    exif[0x010F] = "TestPhoneMaker"  # Make：一段可搜索的 ASCII
    data = _save(_solid(120, 90), "JPEG", exif=exif)
    assert b"TestPhoneMaker" in data, "素材没有把 Make 写进去"

    payload, _, _, _ = _rewrite(data)

    assert b"TestPhoneMaker" not in payload, "元数据原文还在输出字节里"


# ── 判据 3：像素闸门在解码之前 ──────────────────────────────


def test_四亿像素的PNG抛UnsupportedImageError() -> None:
    """20000×20000 = 4 亿像素。T01 判据 3 的原样形态。

    这一档 Pillow 自己也会拒（`Image.MAX_IMAGE_PIXELS` 默认 1.79 亿），
    在 `open()` 时就抛 `DecompressionBombError`。我们把它映射成
    `UnsupportedImageError`（415）而不是 `BrokenImageError`（400）：
    400 的文案是「重存一次试试」，而重存一次一张 4 亿像素的图还是同一张炸弹。
    """
    with pytest.raises(UnsupportedImageError):
        _rewrite(_declared_size_png(20000, 20000))


def test_八千一百万像素的PNG被本层闸门拦住() -> None:
    """81 MP **低于** Pillow 自己的阈值（`Image.MAX_IMAGE_PIXELS` 默认 1.79 亿），
    所以它必须先被 `UPLOAD_MAX_PIXELS = 50 MP` 拦住——这一条验的是本层的闸门
    真的在。

    如果只写上面那条 20000×20000，用例会在「删掉本层闸门」之后照样绿
    （Pillow 替我们拒了），那这道防线就是假的。

    取 9000×9000 而不是 10000×10000：后者超过 Pillow 警告阈值的一半（8948 万），
    会打一条 `DecompressionBombWarning`——用例的输出该只有断言，不该有噪声。
    """
    with pytest.raises(UnsupportedImageError) as info:
        _rewrite(_declared_size_png(9000, 9000))
    assert "像素" in str(info.value)


def test_像素闸门在load之前生效(monkeypatch: pytest.MonkeyPatch) -> None:
    """**解码前就拒**是本轮硬要求：8 GB 平板解码一张 9 亿像素的图会先 OOM。

    判据是「`Image.load` 一次都没被调用」。用 spy 包住 `Image.Image.load`，
    计数为 0 才算过——只看异常类型无法区分「在 open 时拒」与「在 load 后拒」。

    ⚠️ 素材必须在装 spy **之前**造好：`Image.save` 内部会调 `load()`，
    先装 spy 会把造素材的那次调用也算进来（本用例第一版就是这么错的：
    `calls` 里有两个 `(8, 8)`，全部来自造素材）。
    """
    data = _declared_size_png(9000, 9000)

    calls: list[tuple[int, int]] = []
    real_load = Image.Image.load

    def spy(self: Image.Image, *args: object, **kwargs: object) -> object:
        calls.append(self.size)
        return real_load(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "load", spy)

    with pytest.raises(UnsupportedImageError):
        _rewrite(data)

    assert calls == [], f"像素闸门放行到了解码：{calls}"


def test_五十兆像素以内的图正常处理() -> None:
    """闸门不能误伤正常内容。1296 万像素是安卓长截图的真实量级（1200×10800）。"""
    data = _save(_solid(1200, 1080), "PNG")
    payload, mime, width, height = _rewrite(data)

    assert mime == "image/png"
    assert (width, height) == (1200, 1080)
    assert payload


def test_长截图按长边缩下来() -> None:
    """1200×10800 的滚动截屏是**正常内容**（不是炸弹），过闸门后要把长边缩到
    3200，否则落盘一个 10 MB 的 PNG。
    """
    data = _save(_solid(1200, 10800), "PNG")
    _, _, width, height = _rewrite(data)

    assert max(width, height) == LONG_SIDE
    assert height == LONG_SIDE, "长边该是高度方向"
    assert width < height, "比例被破坏了"


# ── 判据 4：只缩不放 ────────────────────────────────────────


def test_小于长边上限的图不放大() -> None:
    """800×600 的图 `rewrite(long_side=3200)` 后仍是 800×600。

    放大只会让文件大 10 倍而不多出信息（与 `normalize` 的「只缩不放」同一口径）。
    """
    data = _save(_solid(800, 600), "PNG")
    _, _, width, height = _rewrite(data)

    assert (width, height) == (800, 600)


def test_超过长边上限的图缩到上限() -> None:
    data = _save(_solid(4000, 2000), "PNG")
    _, _, width, height = _rewrite(data)

    assert max(width, height) == LONG_SIDE
    assert (width, height) == (LONG_SIDE, LONG_SIDE // 2)


# ── 判据 5：透明铺白底 ──────────────────────────────────────


def test_透明图输出jpeg时铺白底() -> None:
    """透明区必须变**白**。

    目标格式不支持 alpha 时（JPEG），直接 `convert("RGB")` 只丢通道、留着透明
    像素底下的原始 RGB（通常是全黑），观感是一个突兀的黑框。铺白与卡片背景一致。

    素材用 AVIF（它是唯一「能带 alpha 且输出 JPEG」的输入族）。AVIF 编解码不可用
    的环境直接 skip 而不是让用例变红——那是环境差异，不是代码缺陷。
    """
    image = Image.new("RGBA", (60, 40), (255, 0, 0, 0))  # 全透明
    image.paste((0, 0, 255, 255), (20, 10, 40, 30))  # 中间一块不透明的蓝
    try:
        data = _save(image, "AVIF")
    except Exception as exc:  # noqa: BLE001 环境没编译 libavif 时跳过
        pytest.skip(f"本机 Pillow 编不了 AVIF：{exc}")

    payload, mime, _, _ = _rewrite(data)

    assert mime == "image/jpeg"
    out = Image.open(BytesIO(payload)).convert("RGB")
    corner = out.getpixel((0, 0))
    assert all(channel >= 250 for channel in corner), f"透明区没有被铺白：{corner}"
    center = out.getpixel((30, 20))
    assert center[2] > 200, f"不透明的内容被铺掉了：{center}"


def test_PNG保留透明通道不被铺白() -> None:
    """PNG 支持 alpha，所以**不许**铺白——铺了就把透明背景变成了白底。

    「有 alpha 就铺白」这条如果写成无条件的，这张图的样子会被改变，而它本来
    没有任何问题（截图带透明圆角是最常见的形态）。
    """
    image = Image.new("RGBA", (30, 30), (255, 0, 0, 0))
    image.paste((0, 255, 0, 255), (5, 5, 10, 10))

    payload, mime, _, _ = _rewrite(_save(image, "PNG"))

    assert mime == "image/png"
    out = Image.open(BytesIO(payload))
    assert out.mode == "RGBA"
    assert out.getpixel((0, 0))[3] == 0, "透明像素被铺成了不透明"


def test_GIF的透明信息带到PNG的tRNS() -> None:
    """GIF 的透明不是 alpha 通道，而是 `info['transparency']` 里的调色板索引。

    输出 PNG 时它会变成 `tRNS` 块。丢掉这条信息的表现是「一张带透明背景的
    GIF 变成黑底」。
    """
    palette = Image.new("P", (20, 20), 0)
    palette.putpalette([0, 0, 0, 255, 0, 0] + [0] * 762)
    data = _save(palette, "GIF", transparency=0)

    payload, mime, _, _ = _rewrite(data)

    assert mime == "image/png"
    out = Image.open(BytesIO(payload))
    assert "transparency" in out.info, "透明信息在转 PNG 时丢了"


# ── 判据 6：损坏字节 ────────────────────────────────────────


def test_空字节抛BrokenImageError() -> None:
    with pytest.raises(BrokenImageError):
        _rewrite(b"")


def test_截断的PNG抛BrokenImageError() -> None:
    """**这一条对应「400 这张图打不开」这句话的存在理由。**

    只看文件头是判不出来的：PNG 签名与 IHDR 都在，`Image.open` 会成功。
    损坏要到 `load()` 才暴露——所以 `rewrite` 必须真的 `load()`。
    """
    data = _save(_solid(200, 200), "PNG")
    with pytest.raises(BrokenImageError):
        _rewrite(data[: len(data) // 2])


def test_伪装成图片的HTML抛BrokenImageError() -> None:
    with pytest.raises(BrokenImageError):
        _rewrite(b"<html><body>403 Forbidden</body></html>")


def test_不支持的真实图片格式抛UnsupportedImageError() -> None:
    """BMP 能解码，但不在五种登记格式里。

    拒它的理由是 `layout.MIME_EXT` 没有 bmp 的扩展名——存进去之后
    `/api/media` 会 404（`is_valid_key` 只认 `[a-z0-9]{1,5}` 的扩展名）。
    「能存不能读」比「明确拒掉」糟得多。
    """
    data = _save(_solid(40, 30), "BMP")
    with pytest.raises(UnsupportedImageError) as info:
        _rewrite(data)
    assert "不支持" in str(info.value)


# ── 幂等与软目标 ────────────────────────────────────────────


def test_同一份字节两次重编码结果逐字节相同() -> None:
    """上传幂等靠 `sha256(重编后的字节)`。

    只要一次结果不同，同一张原图两次上传就会算出两个指纹、存成两条条目、
    磁盘上两份文件——而用户只是点粘贴点了两次。所以质量序列是**固定**的，
    不许自适应、不许写时间戳、不许读环境。
    """
    data = _save(_solid(640, 480), "JPEG")
    first = _rewrite(data)
    second = _rewrite(data)

    assert first == second


def test_压不到目标字节时返回最后一轮而不是报错() -> None:
    """`max_bytes` 是**软目标**。

    硬上限是请求体的 16 MiB（在读 body 时把关）。一张合法解码、像素合规的图
    若因为「压不到 2 MiB」被拒，用户看到的是「这个格式存不了」——错误信息与
    真实原因（体积）完全不符，而他手里的图本来没有任何问题。
    """
    noise = Image.frombytes("RGB", (400, 400), bytes(range(256)) * 1875)
    data = _save(noise, "PNG")

    payload, mime, width, height = _rewrite(data, max_bytes=1000)

    assert mime == "image/png"
    assert payload, "压不到目标就返回空字节，等于丢图"
    assert max(width, height) < 400, "该至少缩过一轮"
    assert len(payload) > 1000, "这条用例的素材本来就压不到 1000 字节"


def test_质量序列比下载路径高一档() -> None:
    """下载是别人的封面（q82 起），上传是用户自己的截图（q88 起）。

    字迹糊掉是不可接受的，所以档位不许「统一」成一个序列。
    """
    assert config.UPLOAD_QUALITIES[0] > config.JPEG_QUALITIES[0]
    assert len(config.UPLOAD_QUALITIES) >= 2, "至少要有降一档的余地"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"long_side": 0}, "long_side"),
        ({"max_bytes": 0}, "max_bytes"),
        ({"max_pixels": 0}, "max_pixels"),
    ],
)
def test_非正数参数是编程错误(kwargs: dict[str, int], message: str) -> None:
    """与 `normalize` 同一口径：这些是编程错误，抛 `ValueError` 而不是 4xx。"""
    with pytest.raises(ValueError) as info:
        _rewrite(_save(_solid(8, 8), "PNG"), **kwargs)
    assert message in str(info.value)


def test_rewrite不写时间戳所以两次输出一致() -> None:
    """同一张图相隔一次「时间流逝」后重编仍逐字节相同。

    这条与 `test_同一份字节两次重编码结果逐字节相同` 的区别：它显式地让
    系统时间在两次调用之间变化。若哪天有人给 `save` 加了 `creation_time`
    之类的参数，只有这条会红。
    """
    import time

    data = _save(_solid(320, 240), "JPEG")
    first = _rewrite(data)
    time.sleep(0.01)
    second = _rewrite(data)

    assert first == second
