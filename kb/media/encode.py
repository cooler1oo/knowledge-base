"""图片归一化压缩。`PIL` 在方法体内 import，纯逻辑单测不需要装它。

## 为什么必须真解码再编码

PRD §5.5 要求「封面存储｜统一压缩，单张 ≤ 200KB」。这是**产品要求**，不是优化，
所以必须真解码。Pillow 同时给出宽高，省掉手写 5 种格式的头部解析
（`kb/vision/grab.py` 走 cv2 是因为那里本来就要解码视频帧；这里是纯图片，
Pillow 是唯一同时能做「解码 + 重编码 + 宽高」的选择）。

## 五条口径，每条都有代价

| 项 | 决定 | 代价 |
|---|---|---|
| 只缩不放 | 640×360 的封面不放到 1600 | 放大只会让文件大 10 倍而不多出信息 |
| 不裁剪 | 保留原始比例 | 裁剪会破坏 M7-01 的「不裁切」要求 |
| alpha 铺白底 | 有非透明 alpha 时铺白 | JPEG 不支持 alpha，直接转会把透明区变黑 |
| 动图只取第一帧 | 卡片只需要一张静图 | 保留 GIF 会让单文件体积失控 |
| **不需要处理就原样返回** | 已是 JPEG 且 ≤ 目标字节 且长边 ≤ 1600 → 一个字节都不动 | 见下 |

## 最后一条是幂等的前提，不是省事

如果每次下载都无条件重编码，同一张图两次跑出的字节可能因编码器版本差异而不同，
`sha256` 就变了、`storage_key` 也变了，「重试幂等」这条性质立刻失效——重跑一次
fetch 会多出一份文件、多一行附件。**所以「原样返回」是正确性要求。**

同理，重编码参数必须完全确定（固定质量序列、固定缩放比例、不写时间戳），
不能有任何「按当前时间/随机」的成分。

## 上传路径（M1-03）为什么要另开一个方法

`rewrite` 与 `normalize` 的差别不是参数不同，而是**目标不同**：

| 项 | `normalize`（下载第三方封面） | `rewrite`（用户上传自己的图） |
|---|---|---|
| 输出格式 | 恒定 JPEG（体积优先） | 保族（像素保真优先） |
| 「合格就原样返回」 | **有**——这是幂等前提 | **没有**——原样返回会把 EXIF/GPS 留在磁盘上 |
| 像素闸门 | 无（URL 来源单一） | 有（客户端可上传任意字节） |
| 体积目标 | 硬要求（PRD「单张 ≤ 200KB」） | 软目标（压不到就多占点磁盘，不丢图） |

把两者合并成一个方法就得用四个开关参数区分四条行为，而「哪天有人给上传传了
`normalize` 的参数」这类错误在运行时不会报错，只会表现为「用户的手机定位出现在
备份里」。分开之后，上传路径多了一个 `max_pixels` 必填参数——漏传在第一次调用
就炸开。
"""

from __future__ import annotations

from io import BytesIO
from typing import Any, Final, Mapping, Protocol

from . import config, sniff

#: 输出格式。JPEG 是唯一能在「≤200 KiB + 照片类内容」两者间同时成立的格式：
#: PNG 无损存照片会到 2–5 MB。
OUTPUT_FORMAT: Final[str] = "JPEG"

#: 上传路径的**输出族**：输入 `Image.format` → 输出格式。**保族**，两个例外：
#:
#: | 输入 | 输出 | 为什么 |
#: |---|---|---|
#: | JPEG | JPEG | 原族。JPEG 重编一次会掉一点质量（q88），但只有它能同时满足「剥 EXIF」与「体积可控」 |
#: | PNG | PNG | 截图与图表就该无损。压到 JPEG 会把字体边缘糊掉 |
#: | WEBP | WEBP | 原族。它同时支持有损与无损，重编一次不会引入新的损失类别 |
#: | GIF | **PNG** | ①我们只取第一帧，留着 `.gif` 会让 `/api/media` 以 `image/gif` 返回一张「动不起来的动图」，浏览器与用户都会以为图坏了；②GIF 只有 256 色，截图里的文字掉色明显，PNG 无损 |
#: | AVIF | **JPEG** | AVIF 的**编码**依赖 Pillow 编译了 libavif（本机 `features.check('avif')` 为 True，但那是环境事实，不是 `pyproject.toml` 保证的）。输入能 `open()` 成功已经证明解码可用；把**输出**绑到 AVIF 上等于让「这张图能不能存」取决于别人的编译选项。出口选最稳的那条路 |
#:
#: 键集合必须与 `sniff._FORMAT_MIME` 完全相同（`tests/test_media_sniff_upload.py`
#: 静态钉住）：两张表一旦漂移，表现是「某种格式能解码但被判为不支持」，
#: 而两边的报错都不指出是表不一致。
UPLOAD_OUTPUT_FORMAT: Final[Mapping[str, str]] = {
    "JPEG": "JPEG",
    "PNG": "PNG",
    "WEBP": "WEBP",
    "GIF": "PNG",
    "AVIF": "JPEG",
}

#: 输出格式 → 保存时要传的质量参数。**不含 PNG**：PNG 是无损格式，`quality`
#: 对它无意义，传了只会让「为什么改 quality 体积没变」多一个疑点。
_QUALITY_FORMATS: Final[frozenset[str]] = frozenset({"JPEG", "WEBP"})


class EncodeError(Exception):
    """这张图处理不了（解码失败、编码失败、压缩 3 轮仍超目标）。

    调用方收成 `SkippedMedia`，**不抛到 worker**：一张解不开的图不该让另外
    19 张一起丢。
    """


class UnsupportedImageError(EncodeError):
    """格式不支持。API 映射成 **415**。

    与 `BrokenImageError` 分开的理由只有一个：**给用户的下一步动作不同**。
    415 是「换一张图」，400 是「这张图坏了，重存一次试试」。混成一个 400 会让
    用户对着一张本来就没法存的格式反复重试。

    「图片太大（像素超闸门）」也归这一类：它在拒绝时不需要用户重试，
    而 `BrokenImageError` 的文案是「重存一次试试」，对解压炸弹没有意义。
    """


class BrokenImageError(EncodeError):
    """声称是图但解不开（截断、损坏、伪装成图的非图片字节）。API 映射成 **400**。"""


class ImageEncoder(Protocol):
    """两个方法。下载用 `normalize`，上传用 `rewrite`——**故意不合并**。

    `normalize` 返回 `(可能被重编码的字节, 宽, 高)`；
    不需要处理时原样返回入参，这是 R8 幂等的前提（见模块 docstring）。
    宽高在「不需要处理」路径上也必须返回真实值：调用方靠它们写
    `attachments.width/height`，返回 `None` 会让详情页拿不到尺寸。

    `rewrite` 是上传专用，见它自己的 docstring。
    """

    def normalize(
        self, data: bytes, *, long_side: int, max_bytes: int
    ) -> tuple[bytes, int | None, int | None]: ...

    def rewrite(
        self, data: bytes, *, long_side: int, max_bytes: int, max_pixels: int
    ) -> tuple[bytes, str, int, int]: ...


def _has_visible_alpha(image: Any) -> bool:
    """有没有「真的能被看见」的透明像素。

    只看 `mode in ('RGBA','LA')` 会误判——一张「声明了 alpha 但全不透明」的 PNG
    会被当成需要铺底，于是多做一次无意义的重编码（并且破坏幂等：解码再编码的
    字节与原始字节不同）。所以读 alpha 通道的极值：`(255, 255)` 表示全不透明。

    判不出（异常、模式不支持、`getextrema` 形状不符）时**保守返回 `True`**：
    宁可多做一次铺底，也不要让一张真透明的图变成黑底。
    """
    try:
        extrema = image.getextrema()
    except Exception:  # noqa: BLE001 判不出透明度按「有透明」处理，见 docstring
        return True
    if not isinstance(extrema, tuple) or not extrema:
        return True
    last = extrema[-1]
    if not isinstance(last, tuple) or len(last) != 2:
        return True
    low = last[0]
    return isinstance(low, int) and low < 255


def _carries_alpha(image: Any) -> bool:
    """这张图有没有 alpha 通道（**不管它是不是全不透明**）。

    与 `_has_visible_alpha` 的区别是**用途不同**，不能合并：那个决定「下载路径
    要不要多做一次铺底」，判据是「看得见透明吗」——全不透明的 RGBA 不必铺底，
    多做一次会改变字节、破坏 R8 的幂等前提。这个决定「目标格式不支持 alpha 时
    要不要铺白」，判据是「有没有这条通道」：RGBA 直接 `convert("RGB")` 只丢通道、
    留着透明像素底下的原始 RGB（通常是全黑），观感是一个黑框。

    `P` 模式的透明信息不在通道里，而在 `info['transparency']`（GIF/PNG 都是）。
    不看 `info` 会把一张带透明背景的 GIF 输出成黑底。
    """
    if image.mode in {"RGBA", "LA", "PA", "La", "RGBa"}:
        return True
    if image.mode == "P":
        return "transparency" in image.info
    return False


def _is_decompression_bomb(exc: BaseException, Image: Any) -> bool:
    """Pillow 自己的解压炸弹异常。**归 415 不归 400。**

    Pillow 在 `open()` 时就会对**声明尺寸**做一次检查（`Image.MAX_IMAGE_PIXELS`，
    默认 1.79 亿像素），阈值比我们的 `UPLOAD_MAX_PIXELS`（5 千万）宽得多，
    所以它只接住「连 Pillow 都觉得离谱」的那一档。映射成 415 而不是 400 的
    理由：400 的文案是「这张图打不开，重存一次试试」，而重存一次一张 9 亿像素
    的图还是同一张炸弹——那个按钮按一百次也不会成功。
    """
    bomb = getattr(Image, "DecompressionBombError", None)
    return bomb is not None and isinstance(exc, bomb)


class PillowEncoder:
    """Pillow 的装配。`PIL` 在方法内 import，纯逻辑单测不需要装它。

    无状态，不缓存任何图像对象——`BytesIO` 与 `Image` 都只活在一次调用里。
    缓存会让「同一个 encoder 实例处理 20 张图」时占住 20 张图的内存，
    而 8 GB 平板已经因为并发解码崩过一次（`kb/vision/grab.py` 的 docstring）。
    """

    def normalize(
        self, data: bytes, *, long_side: int, max_bytes: int
    ) -> tuple[bytes, int | None, int | None]:
        """把字节压到「长边 ≤ `long_side` 且 ≤ `max_bytes`」。

        顺序：

        1. 空字节 → `EncodeError`。空响应不可能是图，但公开方法不假设入参。
        2. 解码一次拿尺寸、格式、要不要铺底。
        3. **已是合格 JPEG 且无需铺底** → 原样返回（一个字节都不动）。
        4. 其余解码 → （必要时）铺白底 → 缩到长边上限 → 按质量降档重编。
        """
        if long_side <= 0:
            raise ValueError("long_side 必须是正数")
        if max_bytes <= 0:
            raise ValueError("max_bytes 必须是正数")
        if not data:
            raise EncodeError("空字节，无法编码")

        from PIL import Image

        width, height, fmt, has_alpha = self._probe(data, Image=Image)
        if width <= 0 or height <= 0:
            raise EncodeError(f"图片尺寸不合法（{width}x{height}）")

        if (
            fmt == OUTPUT_FORMAT
            and len(data) <= max_bytes
            and max(width, height) <= long_side
            and not has_alpha
        ):
            return data, width, height

        frame = self._render(data, long_side=long_side, flatten=has_alpha, Image=Image)
        return self._encode(frame, max_bytes=max_bytes)

    # ── 上传专用（M1-03）──────────────────────────────────────

    def rewrite(
        self, data: bytes, *, long_side: int, max_bytes: int, max_pixels: int
    ) -> tuple[bytes, str, int, int]:
        """**上传专用**：解码 → 剥元数据 → 必要时缩放 → 按族重编码。

        返回 `(字节, mime, 宽, 高)`。**mime 由这里决定**，因为输出族可能与输入
        不同（GIF 取第一帧后输出 PNG）。落库的 mime 只有这一个来源。

        与 `normalize` 的三处差别，每一处都有理由：

        | 项 | `normalize`（下载） | `rewrite`（上传） |
        |---|---|---|
        | 输出格式 | 恒定 JPEG | 保族，见 `UPLOAD_OUTPUT_FORMAT` |
        | 「合格就原样返回」 | 有（幂等前提） | **没有，一律重编**（剥 EXIF） |
        | 像素闸门 | 无（URL 来源单一） | 有（客户端可上传任意字节） |

        ## 为什么不复用 `normalize`

        它的「合格 JPEG 原样返回」是 R8 刻意的幂等设计，照搬到上传路径会把用户
        手机照片里的 GPS 坐标原样留在磁盘上。隐私与「不重编码」在 JPEG 上不可
        兼得，选隐私。这条由 `tests/test_media_encode_upload.py` 的 EXIF 用例
        钉住——它是唯一能防住「有人为了性能把 rewrite 改回原样返回」的东西。

        ## 六步，一步不许挪

        1. 空字节 → `BrokenImageError`
        2. `Image.open().size` 取**声明尺寸**（只读文件头、不解码像素）→
           超过 `max_pixels` → `UnsupportedImageError`。**必须在解码之前**：
           平板解码一张 9 亿像素的图会先 OOM 再谈异常
        3. 格式不在 `UPLOAD_OUTPUT_FORMAT` → `UnsupportedImageError`
        4. `image.load()`（真正解码，损坏在这里暴露）→ `BrokenImageError`
        5. `seek(0)` 取第一帧；目标输出不支持 alpha 时铺白底
        6. `thumbnail((long_side, long_side))`（只缩不放）→ 按族编码

        ## `max_bytes` 是**软目标**

        超过就降质量/缩尺寸再编（`UPLOAD_QUALITIES` 三轮），**三轮仍超就把最后
        一轮的字节照原样返回，不报错**。理由：硬上限是请求体的 16 MiB，已经在
        读 body 时把关；一张合法解码、像素合规的图若因为「压不到 2 MiB」而被拒，
        用户看到的是「这个格式存不了」——错误信息与真实原因（体积）完全不符，
        而他手里的图本来没有任何问题。多占 1 MiB 磁盘比丢一张图便宜。
        """
        if long_side <= 0:
            raise ValueError("long_side 必须是正数")
        if max_bytes <= 0:
            raise ValueError("max_bytes 必须是正数")
        if max_pixels <= 0:
            raise ValueError("max_pixels 必须是正数")
        if not data:
            raise BrokenImageError("空字节，不是图片")

        from PIL import Image

        # ① 只读文件头：拿声明尺寸与格式，不解码像素
        width, height, fmt = self._probe_header(
            data, Image=Image, max_pixels=max_pixels
        )
        out_format = UPLOAD_OUTPUT_FORMAT.get(fmt)
        if out_format is None:
            raise UnsupportedImageError(f"不支持的图片格式（{fmt or '未知'}）")
        mime = sniff.mime_for_format(out_format)
        if mime is None:
            # 到不了：`UPLOAD_OUTPUT_FORMAT` 的值与 `_FORMAT_MIME` 的键一一对应，
            # 且由用例静态钉住。真发生说明两张表漂移了，这是编程错误。
            raise RuntimeError(f"输出格式 {out_format} 在 sniff 里没有对应 mime")

        frame = self._render_upload(
            data, long_side=long_side, out_format=out_format, Image=Image
        )
        payload, out_width, out_height = self._encode_upload(
            frame, out_format=out_format, max_bytes=max_bytes
        )
        return payload, mime, out_width, out_height

    def _probe_header(
        self, data: bytes, *, Image: Any, max_pixels: int
    ) -> tuple[int, int, str]:
        """只读文件头：尺寸 + 格式。**不调 `load()`**。

        `Image.open` 对 PNG/JPEG/GIF/WebP/AVIF 都只解析到文件头（IHDR / SOF /
        logical screen descriptor / VP8X），尺寸与格式在这时已经可用。所以在
        这里就能拒掉解压炸弹，代价是一次 `open`（微秒级）而不是一次全图解码。

        宽高 <= 0 归 `BrokenImageError`：文件头里写 0 的图没有任何解码器能画出
        东西，它既不是「格式不支持」也不是「太大」，而是「这张图是坏的」。

        Pillow 自己的 `DecompressionBombError`（声明尺寸超 1.79 亿像素）归
        `UnsupportedImageError`：它比本层的 50 MP 闸门宽，只会接住更离谱的那一档，
        而那一档同样不该让用户「重存一次试试」。
        """
        try:
            with Image.open(BytesIO(data)) as image:
                width, height = int(image.width), int(image.height)
                fmt = str(image.format or "").upper()
        except Exception as exc:  # noqa: BLE001 打不开就是「这张图是坏的」
            if _is_decompression_bomb(exc, Image):
                raise UnsupportedImageError(
                    "图片太大（超过了单张图片的像素上限）"
                ) from exc
            raise BrokenImageError(
                f"图片解码失败：{type(exc).__name__}: {exc}"
            ) from exc
        if width <= 0 or height <= 0:
            raise BrokenImageError(f"图片尺寸不合法（{width}x{height}）")
        if width * height > max_pixels:
            raise UnsupportedImageError(
                f"图片太大（{width}x{height} = {width * height} 像素，"
                f"上限 {max_pixels}）"
            )
        return width, height, fmt

    def _render_upload(
        self, data: bytes, *, long_side: int, out_format: str, Image: Any
    ) -> Any:
        """④ 真解码 ⑤ 取第一帧 + 必要时铺白底 ⑥ 缩到长边上限。

        `image.load()` 必须调：Pillow 是惰性的，损坏的中段要到 `load()` 才暴露。
        没调就是把一张截断的图当好图存下来，而 `/api/media` 会把它正常返回
        （浏览器显示为半个灰块，比 404 更难查）。
        """
        try:
            image = Image.open(BytesIO(data))
            image.load()
            image.seek(0)  # 动图只取第一帧；对非动图是空操作
            image = self._to_output_mode(image, out_format=out_format, Image=Image)
            image.thumbnail((long_side, long_side), _resampling(Image))
        except EncodeError:
            raise
        except Exception as exc:  # noqa: BLE001 解码或缩放失败都归为「这张图是坏的」
            if _is_decompression_bomb(exc, Image):
                raise UnsupportedImageError(
                    "图片太大（超过了单张图片的像素上限）"
                ) from exc
            raise BrokenImageError(
                f"图片预处理失败：{type(exc).__name__}: {exc}"
            ) from exc
        return image

    def _to_output_mode(self, image: Any, *, out_format: str, Image: Any) -> Any:
        """把像素模式调成目标格式能保存的样子。**只在必要时动它。**

        - 目标 PNG 支持 Pillow 能产出的全部模式（P/RGB/RGBA/L/LA…），原样返回：
          调色板图重编成 RGBA 会变大，而 GIF 的透明信息靠 `info['transparency']`
          带到 PNG 的 `tRNS`，动模式会把这条信息丢掉。
        - 目标 WEBP 支持 RGB/RGBA/L/LA。其余模式（P 带透明、CMYK 等）按
          「有 alpha 就 RGBA，没有就 RGB」收口。
        - 目标 JPEG **没有 alpha 通道**。有 alpha 必须铺白底：直接 `convert("RGB")`
          只丢通道、留着透明像素底下的原始 RGB（通常是全黑），观感是一个黑框。
        """
        if out_format == "PNG":
            return image
        if out_format == "JPEG":
            if image.mode == "RGB":
                return image
            if _carries_alpha(image):
                return self._flatten(image, Image=Image)
            return image.convert("RGB")
        # WEBP
        if image.mode in {"RGB", "RGBA", "L", "LA"}:
            return image
        return image.convert("RGBA" if _carries_alpha(image) else "RGB")

    def _encode_upload(
        self, image: Any, *, out_format: str, max_bytes: int
    ) -> tuple[bytes, int, int]:
        """按 `UPLOAD_QUALITIES` 逐档重编，超目标就缩长边再来一轮。

        固定序列而不是自适应搜索，与 `_encode` 同一条理由：**字节可复现**。
        上传的幂等靠 `sha256(重编后的字节)`，自适应会引入「这一次跑用了几轮」
        这种不可见状态，同一张原图两次上传就会算出两个指纹、存成两条。
        """
        current = image
        payload = b""
        rounds = len(config.UPLOAD_QUALITIES)
        for round_index in range(rounds):
            quality = config.UPLOAD_QUALITIES[round_index]
            payload = self._save_as(current, out_format=out_format, quality=quality)
            if len(payload) <= max_bytes:
                return payload, int(current.width), int(current.height)
            if round_index == rounds - 1:
                break
            target = max(
                int(max(current.width, current.height) * config.SHRINK_FACTOR), 1
            )
            if target >= max(current.width, current.height):
                # 已缩到 1 像素仍超目标，再缩没有意义
                break
            resized = current.copy()
            resized.thumbnail((target, target), _resampling(_pil_image()))
            current = resized
        # 三轮仍超软目标：返回最后一轮的字节，不报错（见 `rewrite` 的 docstring）
        return payload, int(current.width), int(current.height)

    def _save_as(self, image: Any, *, out_format: str, quality: int) -> bytes:
        """按族保存。不传 `exif` / `comment` / `icc_profile` / `pnginfo`。

        不传元数据是**隐私要求**，不是优化：手机照片的 EXIF 里有 GPS 坐标，
        而这个库会经 restic 备份到云盘。Pillow 的 `save` 不收到这些参数就一个
        字节都不写，所以「剥 EXIF」= 「重编一次」这件事本身。
        """
        buf = BytesIO()
        kwargs: dict[str, Any] = {"format": out_format}
        if out_format in _QUALITY_FORMATS:
            kwargs["quality"] = quality
        if out_format in {"JPEG", "PNG"}:
            kwargs["optimize"] = True
        try:
            image.save(buf, **kwargs)
        except Exception as exc:  # noqa: BLE001 编码失败一律当作「这张图用不了」
            raise EncodeError(
                f"{out_format} 编码失败：{type(exc).__name__}: {exc}"
            ) from exc
        return buf.getvalue()

    def _probe(self, data: bytes, *, Image: Any) -> tuple[int, int, str, bool]:
        """解码一次，取尺寸 / 格式 / 是否要铺底。

        `load()` 必须调：Pillow 是惰性的，`Image.open` 只读文件头，
        损坏的中段要到 `load()` 才暴露——不调就会把一张坏图当成好图放过去。
        """
        try:
            with Image.open(BytesIO(data)) as image:
                image.load()
                width, height = int(image.width), int(image.height)
                fmt = str(image.format or "").upper()
                has_alpha = image.mode in {"RGBA", "LA", "PA"} and _has_visible_alpha(
                    image
                )
        except Exception as exc:  # noqa: BLE001 任何解码失败都是「这张图用不了」
            raise EncodeError(f"图片解码失败：{type(exc).__name__}: {exc}") from exc
        return width, height, fmt, has_alpha

    def _render(self, data: bytes, *, long_side: int, flatten: bool, Image: Any) -> Any:
        """解码 → （必要时）铺白底 → 缩到长边上限。**只缩不放、不裁剪。**

        `thumbnail` 而不是 `resize`：前者只在超限时缩，且保留原始比例
        ——「只缩不放」与「不裁剪」两条口径由这一个方法同时满足。
        """
        try:
            image = Image.open(BytesIO(data))
            image.load()
            image.seek(0)  # 动图只取第一帧；对非动图是空操作
            if flatten:
                image = self._flatten(image, Image=Image)
            image.thumbnail((long_side, long_side), _resampling(Image))
        except EncodeError:
            raise
        except Exception as exc:  # noqa: BLE001 解码或缩放失败都归为「这张图用不了」
            raise EncodeError(f"图片预处理失败：{type(exc).__name__}: {exc}") from exc
        return image

    def _flatten(self, image: Any, *, Image: Any) -> Any:
        """铺白底再转 RGB。

        为什么铺**白**不铺黑：卡片是白底（M7-01），透明区铺白等于「这块没有内容」，
        与卡片背景一致；铺黑会出现一个突兀的黑框。
        """
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        return background

    def _encode(self, image: Any, *, max_bytes: int) -> tuple[bytes, int, int]:
        """按质量降档重编，仍超目标则缩长边再来一轮，最多 3 轮。

        3 轮的依据（设计 §5.5）：q82 一次、q70 一次、q70 + 长边 ×0.75 一次。
        固定序列而不是自适应搜索，是为了**字节可复现**——自适应会引入
        「上一次跑用了几轮」这种不可见状态，而幂等要求同样的输入必然同样的输出。
        """
        current = image
        for round_index in range(config.MAX_ENCODE_ROUNDS):
            quality = config.JPEG_QUALITIES[
                min(round_index, len(config.JPEG_QUALITIES) - 1)
            ]
            payload = self._save(current, quality=quality)
            if len(payload) <= max_bytes:
                return payload, int(current.width), int(current.height)

            # 最后一轮不再缩：缩完还得再编一次，那就是第 4 轮了
            if round_index == config.MAX_ENCODE_ROUNDS - 1:
                break
            target = max(
                int(max(current.width, current.height) * config.SHRINK_FACTOR), 1
            )
            if target >= max(current.width, current.height):
                # 已缩到 1 像素仍超目标（max_bytes 极小），再缩没有意义
                break
            resized = current.copy()
            resized.thumbnail((target, target), _resampling(_pil_image()))
            current = resized

        raise EncodeError(
            f"压缩 {config.MAX_ENCODE_ROUNDS} 轮后仍超过 {max_bytes} 字节"
            f"（最后 {int(current.width)}x{int(current.height)}）"
        )

    def _save(self, image: Any, *, quality: int) -> bytes:
        """编成 JPEG 字节。

        `optimize=True` 会让 Pillow 多试几组霍夫曼表，体积小 5–10%，
        代价是编码稍慢（200 KB 的图在 ARM 上是毫秒级）。这一项**不引入不确定性**：
        同样的输入与同样的 quality 得到同样的字节，幂等仍然成立。

        不传 `exif` / `comment`：把上游的元数据带进来既增加体积（EXIF 缩略图
        可能比图本身还大），又把第三方可控的字节写进了我们的文件。
        """
        buf = BytesIO()
        try:
            image.save(buf, format=OUTPUT_FORMAT, quality=quality, optimize=True)
        except Exception as exc:  # noqa: BLE001 编码失败一律当作「这张图用不了」
            raise EncodeError(f"JPEG 编码失败：{type(exc).__name__}: {exc}") from exc
        return buf.getvalue()


def _pil_image() -> Any:
    from PIL import Image

    return Image


def _resampling(Image: Any) -> Any:
    """`Image.Resampling.LANCZOS`，Pillow < 9.1 上回落到顶层 `Image.LANCZOS`。

    `LANCZOS` 是缩小的正确插值：`NEAREST` 缩照片会产生锯齿，`BILINEAR`
    会糊掉文字——而封面上常有标题文字。
    """
    resampling = getattr(Image, "Resampling", Image)
    return getattr(resampling, "LANCZOS")
