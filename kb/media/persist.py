"""媒体落盘编排：下载 → 校验 → 压缩 → 写盘。**不碰数据库。**

## 为什么这一层不 import `kb.store`

输入是 `list[MediaSpec]`（字符串与整数），输出是 `MediaResult`（字符串与整数）。
落库由 worker 经 `kb.store.attachments` 做。这样本模块能脱离数据库单测，
而「下载失败」与「抓取失败」也不会共用一套降级口径——两者该分开：
抓取失败要标 `fetchError` 让用户重试，封面下载失败不该（设计 §5.2）。

## 失败口径：一条失败不影响其余

一张图 404 不该让另外 19 张一起丢。所以单条失败记进 `skipped` 并继续。
**不抛异常**，只有「编程错误」（`media_root` 建不出来）才抛。

## 阶段闸门为什么必须有

单条上限 20 秒 × 20 张 = 400 秒，而一次 fetch 任务把队列占住 400 秒是不可接受的
（用户会以为 worker 死了）。90 秒闸门到点后剩余条目记 `skipped` 并**正常返回**
——部分成功比「全有或全无」有用得多。

## 写盘为什么走 `.incoming/` 再 `os.replace`

`os.replace` 在同分区内是原子的，所以正式路径上出现的文件必然是完整的。
直接往正式路径写，worker 被 kill 会留下半张图，而 `/api/media` 会把它当正常图
返回（浏览器显示为截断的灰块，比 404 更难查）。

临时目录必须与正式文件**同分区**：跨文件系统的 `os.replace` 会退化成
「复制 + 删除」，既慢又不是原子的。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable, Literal

from . import config, layout, plan, sniff
from .encode import EncodeError, ImageEncoder, PillowEncoder, UnsupportedImageError
from .fetch import Downloader, DownloadError, HttpxDownloader, content_type_of
from .guard import Resolver, check_url, system_resolver
from .models import MediaResult, MediaSpec, SkippedMedia, StoredBlob

log = logging.getLogger(__name__)

#: `skipped` 里给人看的原因前缀。汇总成一句 `props.mediaError` 时按这个顺序取前几条。
_REASON_MAX = 3

#: 两条路径（下载 / 上传）用的那一组数值口径，见 `encode_bytes`。
Profile = Literal["download", "upload"]


@dataclass(frozen=True)
class MediaStage:
    """媒体阶段的三个注入点 + 落盘目录，打成一个包。

    ## 为什么打包而不是四个关键字参数

    `run_fetch` 只需要知道「有这么个东西，把它交给 `store_media`」，
    不该知道 `Downloader` / `ImageEncoder` / `Resolver` 三个 Protocol 存在
    ——那会把媒体层的类型泄漏到 worker 的签名里。打包之后
    `run_fetch(..., media_stage=stage)` 与 `run_fetch(..., media_stage=None)`
    两种形态就够用了，而 `None` 让 11 处现有 `run_once(pool, extractor)`
    的调用**一行都不用改**（也不会突然开始联网下载）。

    ## `frozen=True` 与默认值

    全部字段必填（除 `stage_budget_sec`），没有「用真实现」的默认值：
    给默认值会让「忘了注入」在生产里默默生效、在单测里默默联网。
    生产装配走 `production_stage()`，那是唯一出现真实实现的地方。
    """

    media_root: Path
    downloader: Downloader
    encoder: ImageEncoder
    resolver: Resolver
    stage_budget_sec: float = config.STAGE_BUDGET_SEC

    def run(self, specs: list[MediaSpec], *, item_id: int) -> MediaResult:
        """把五个字段原样转给 `store_media`。

        留着这一层而不是让 worker 直接调 `store_media(..., downloader=stage.downloader, ...)`：
        worker 里那行会变成五个关键字参数的展开，将来 `store_media` 加一个参数
        就要改 worker。这里加一行就够。
        """
        return store_media(
            specs,
            item_id=item_id,
            media_root=self.media_root,
            downloader=self.downloader,
            encoder=self.encoder,
            resolver=self.resolver,
            stage_budget_sec=self.stage_budget_sec,
        )


def production_stage(media_root: Path) -> MediaStage:
    """生产装配：httpx 下载 + Pillow 压缩 + 系统解析器。

    三个构造都不 import 外部库（`HttpxDownloader` 的 httpx 在 `get` 里、
    `PillowEncoder` 的 PIL 在 `normalize` 里），所以本函数在干净环境也能调
    ——缺包的失败会落在**真正下载那一刻**，带明确的错误进 `props.mediaError`，
    而不是让 worker 起不来。
    """
    return MediaStage(
        media_root=media_root,
        downloader=HttpxDownloader(),
        encoder=PillowEncoder(),
        resolver=system_resolver,
    )


def production_encoder() -> ImageEncoder:
    """真实编码器。**api 与 worker 共用的唯一装配点。**

    存在的理由：上传端点只需要编码器，不需要下载器与解析器。让它自己写
    `PillowEncoder()` 会让「真实实现在哪里装配」出现第二处——而 `production_stage`
    的 docstring 已经把「唯一出现真实实现的地方」写成了本层的口径。
    两处装配的代价不是重复两行，是「哪天换编码器只改了一处」，
    表现是「worker 存的图和上传存的图不一样」。

    与 `production_stage` 同一性质：构造不 import PIL（`PillowEncoder` 的 PIL 在
    方法体内），所以本函数在干净环境也能调，缺包会落在真正编码那一刻。
    """
    return PillowEncoder()


def store_media(
    specs: list[MediaSpec],
    *,
    item_id: int,
    media_root: Path,
    downloader: Downloader,
    encoder: ImageEncoder,
    resolver: Resolver,
    clock: Callable[[], float] | None = None,
    stage_budget_sec: float = config.STAGE_BUDGET_SEC,
) -> MediaResult:
    """下载 → 校验 → 压缩 → 写盘，返回待落库的 `StoredBlob`。

    参数全部显式传入，没有默认的真实实现：`downloader` / `encoder` / `resolver`
    都是必填。给默认值会让「忘了注入」变成在生产里默默用真实现（然后单测联网），
    而必填会让漏传在第一次调用时就炸开。

    `clock` 是可选的（默认 `time.monotonic`）：只有阶段闸门用它，而闸门在
    「没有 clock 就按真实时间」这个默认下行为仍然正确。

    ## 磁盘闸门

    低于 `MIN_FREE_BYTES` 时**整段跳过**并返回全 skipped。判据用
    `shutil.disk_usage`（与 `kb/api/health.py` 的 `disk_free_gb` 同一做法）。
    这一步在 `media_root` 创建之前做——建目录本身也可能因磁盘满失败。
    """
    if stage_budget_sec <= 0:
        raise ValueError("stage_budget_sec 必须是正数")
    now = clock or _monotonic
    started = now()

    if not specs:
        return MediaResult(stored=(), skipped=())

    free = free_bytes(media_root)
    if free is not None and free < config.MIN_FREE_BYTES:
        reason = f"磁盘剩余不足（{free // (1024 * 1024)} MB），未保存图片"
        log.warning("媒体阶段跳过 item=%s：%s", item_id, reason)
        return MediaResult(
            stored=(),
            skipped=tuple(
                SkippedMedia(role=s.role, url=s.url, reason=reason) for s in specs
            ),
        )

    _ensure_root(media_root)

    stored: list[StoredBlob] = []
    skipped: list[SkippedMedia] = []
    for spec in specs:
        if now() - started > stage_budget_sec:
            skipped.append(
                SkippedMedia(
                    role=spec.role,
                    url=spec.url,
                    reason=f"媒体阶段超时（超过 {stage_budget_sec:.0f} 秒）",
                )
            )
            continue
        try:
            blob = _one(
                spec,
                item_id=item_id,
                media_root=media_root,
                downloader=downloader,
                encoder=encoder,
                resolver=resolver,
                clock=now,
            )
        except EncodeError as exc:
            skipped.append(SkippedMedia(role=spec.role, url=spec.url, reason=str(exc)))
            continue
        except _Skip as exc:
            skipped.append(
                SkippedMedia(role=spec.role, url=spec.url, reason=exc.reason)
            )
            continue
        except Exception as exc:  # noqa: BLE001 单条媒体的任何异常都不能让其余丢
            # **为什么这一条不能省**：`check_url` 的契约是永不抛，但
            # `downloader.get` / `encoder.normalize` 是注入的实现，任何一个
            # 都可能抛没被包成 `_Skip` 的异常。少了这条兜底，一次意外异常会
            # 跳出整个 for 循环——`stored` 是局部变量，异常退出时前几张已下载
            # 的字节全丢。那正好违背本模块「一条失败不影响其余」的核心口径。
            #
            # 与 `kb/worker/loop.py` 的「单条坏数据不打死亡整个 worker」
            # 同一个理由，只是粒度更细（一条媒体 vs 一条任务）。
            log.exception(
                "媒体处理未预期异常 item=%s role=%s url=%s",
                item_id,
                spec.role,
                spec.url,
            )
            skipped.append(
                SkippedMedia(
                    role=spec.role,
                    url=spec.url,
                    reason=f"未预期异常（{type(exc).__name__}: {exc}）",
                )
            )
            continue
        stored.append(blob)

    return MediaResult(stored=tuple(stored), skipped=tuple(skipped))


def summarize_skipped(skipped: tuple[SkippedMedia, ...]) -> str:
    """把 skipped 收成一句写进 `props.mediaError` 的短串。

    为什么写这句：**静默忽略不可接受**——用户会看到卡片没有封面却不知道为什么。
    为什么**不写 `jobs.error`**：`derive_status` 只要看到任意 job 是 `failed`
    就把条目显示成「处理失败」，而封面没下下来不影响这条内容可读。

    取前 3 条而不是全部：20 条失败塞进 jsonb 是一段没人读的日志，而「第一条
    原因」通常就是根因（CDN 域名封了、磁盘满了）。
    """
    if not skipped:
        return ""
    head = skipped[:_REASON_MAX]
    parts = [f"{item.role}：{item.reason}" for item in head]
    tail = (
        ""
        if len(skipped) <= _REASON_MAX
        else f"（另有 {len(skipped) - _REASON_MAX} 条）"
    )
    return "；".join(parts) + tail


# ── 下载与上传共用的落盘口径（M1-03）──────────────────────────
#
# 为什么这几个函数在 `persist` 而不是各自一份：
#
#   下载路径（worker）：store_media → _one → store_bytes（= encode_bytes + write_bytes）
#   上传路径（api）    ：api/upload.py → encode_bytes + write_bytes
#
# **两条路径共用的是 `encode_bytes`（sniff → role 对齐 → 编码 → 扩展名 → sha256）
# 与 `write_bytes`（`.incoming/` → `os.replace`），不是 `store_bytes`。**
# 共用这一段是刻意的：「上传的 mime 规则」与「下载的 mime 规则」各自写一份必然
# 漂移，而漂移的表现是「有的图能存有的不能」，两边都不报错。
#
# 为什么上传端点不走 `store_bytes`：它的最后一步是写盘，而上传的顺序必须是
# 「编码 → 算 sha256 → **查有没有存过** → 预留 id → 写盘」——查重必须发生在
# 写盘之前（命中就一个字节都不该落盘）。所以上传端点用拆分形态，在编码与写盘
# 之间插一次数据库往返。`store_bytes` 因此只剩下载一个调用者（`_one`），
# 按设计 §8.3「不为没有人调用的东西留实现」，它不再有 `profile` 参数。


def _encode_upload(
    data: bytes, *, encoder: ImageEncoder
) -> tuple[bytes, str, int, int]:
    """调 `rewrite`，把注入实现的未预期异常收成 `EncodeError`。

    **不收成 `_Skip`**：`EncodeError` 是媒体层的错误口径（上传端点据此映射
    400/415），`_Skip` 是 worker 的（一条跳过、其余继续）。同一个失败在两层的
    收口不同，正是这两个函数存在的原因。

    收成**基类** `EncodeError` 而不是两个子类：未预期异常不是「格式不支持」
    （415 让用户换图）也不是确定的「这张图坏了」（400 让他重存），把它硬塞进
    任一个子类都会给出一个可能不准的下一步动作。
    """
    try:
        return encoder.rewrite(
            data,
            long_side=config.UPLOAD_LONG_SIDE,
            max_bytes=config.UPLOAD_TARGET_BYTES,
            max_pixels=config.UPLOAD_MAX_PIXELS,
        )
    except EncodeError:
        raise
    except Exception as exc:  # noqa: BLE001 编码器实现抛非预期异常也要有明确收口
        raise EncodeError(f"图片处理失败（{type(exc).__name__}: {exc}）") from exc


def _encode_download(
    data: bytes, *, encoder: ImageEncoder
) -> tuple[bytes, int | None, int | None]:
    """调 `normalize`。与 `_encode_upload` 同构，口径不同（见 `store_bytes`）。"""
    try:
        return encoder.normalize(
            data, long_side=config.LONG_SIDE, max_bytes=config.TARGET_BYTES
        )
    except EncodeError:
        raise
    except Exception as exc:  # noqa: BLE001 同上
        raise EncodeError(f"图片处理失败（{type(exc).__name__}: {exc}）") from exc


def encode_bytes(
    data: bytes,
    *,
    role: str,
    declared_mime: str,
    encoder: ImageEncoder,
    profile: Profile = "download",
) -> tuple[bytes, str, str, str, int | None, int | None]:
    """`bytes` → `(payload, mime, ext, sha256, 宽, 高)`。**不含写盘。**

    `declared_mime` 是声明的那一层（下载时是响应头、上传时是请求头），
    **只用于早退**：`sniff.sniff_mime` 拿它和字节头魔数一起判「这像不像图」，
    判不像就抛 `UnsupportedImageError`，省掉一次真正的解码。

    落库的 `mime` 不来自它：

    - `profile="download"`：来自 `sniff` 的判定结果（响应头可采信时用响应头）
    - `profile="upload"`：来自 **Pillow 解码出的格式**（`encode.rewrite` 返回），
      请求头与魔数只影响「要不要早退」。客户端撒不出一个 Pillow 能解码成 PNG
      的 HTML 文件

    ## 异常契约（`_one` 与 `api/upload.py` 都依赖它）

    - `UnsupportedImageError`：格式不支持 / mime 判不出 / 像素超闸门 → API 415
    - `BrokenImageError`：声称是图但解不开 → API 400
    - `EncodeError`（基类）：编码器的未预期异常，收口后仍归 400
    - 本函数**不抛 `OSError`**（它不写盘）；`store_bytes` 会
    """
    if profile == "upload":
        # 上传路径的早退：魔数与请求头都不像图就直接 415，不进解码。
        # 没有这一步的话，一段 HTML 会走到 rewrite 里被 Pillow 拒，变成 400
        # 「这张图打不开」——而它的真实原因是「这根本不是图」。
        if sniff.sniff_mime(data, declared_mime) is None:
            raise UnsupportedImageError("mime 无法判定")
        payload, mime, up_width, up_height = _encode_upload(data, encoder=encoder)
        # role 对齐两条路径都要做。上传的输出族只有五种 `image/*`，所以正常调用
        # 永远不会不符——但「角色与 mime 不符」这件事的代价是库里出现一条
        # 「role='video' 却是 PNG」的附件，而那时没有任何一层会报错。
        if not sniff.mime_matches_role(mime, role):
            raise UnsupportedImageError(f"mime 与角色不符（{mime} 不能当 {role}）")
        ext = layout.ext_for_mime(mime)
        if ext is None:
            raise UnsupportedImageError(f"不支持的图片格式（{mime}）")
        return (
            payload,
            mime,
            ext,
            hashlib.sha256(payload).hexdigest(),
            up_width,
            up_height,
        )

    sniffed = sniff.sniff_mime(data, declared_mime)
    if sniffed is None:
        raise UnsupportedImageError("mime 无法判定")
    mime, _basis = sniffed
    if not sniff.mime_matches_role(mime, role):
        raise UnsupportedImageError(f"mime 与角色不符（{mime} 不能当 {role}）")
    # 扩展名先查再编码：判不出扩展名的格式没必要花一次解码
    ext = layout.ext_for_mime(mime)
    if ext is None:
        raise UnsupportedImageError(f"不支持的图片格式（{mime}）")
    payload, width, height = _encode_download(data, encoder=encoder)
    return payload, mime, ext, hashlib.sha256(payload).hexdigest(), width, height


def store_bytes(
    data: bytes,
    *,
    role: str,
    item_id: int,
    declared_mime: str,
    media_root: Path,
    encoder: ImageEncoder,
    sort_order: int = 0,
) -> StoredBlob:
    """已有字节 → 写盘 → `StoredBlob`。**下载路径的一条龙**（`encode_bytes` + 写盘）。

    ## 为什么新开这个函数，而不是改 `store_media` 的签名

    `store_media` 的入口是 `list[MediaSpec]`，**每条 `MediaSpec` 必带 url 且必经
    downloader**。上传手里直接是字节、没有 url，硬塞进去只有两条路，两条都错：

    | 塞法 | 后果 |
    |---|---|
    | 伪造一个 url（`f"upload:{sha}"`） | `SkippedMedia.url` 与日志里会出现一个不存在的地址，排障时最容易被当成「下载失败」 |
    | 注入一个「什么都不下」的假 downloader | 测试用的假实现进入生产装配，`production_stage()`「唯一出现真实实现的地方」这条口径当场失效 |

    改 `store_media` 的签名同样不可行：它是 worker 的契约，`MediaStage.run` 与
    `tests/test_media_persist.py` 的一批用例都依赖它。

    ## 为什么没有 `profile` 参数

    `profile` 只在 `encode_bytes` 上（那里确实要区分 `rewrite` / `normalize`）。
    本函数固定走下载口径：它的唯一调用者是 `_one`，上传端点走
    `encode_bytes` + `write_bytes` 的拆分形态（因为查重必须插在编码与写盘之间，
    见模块注释）。**`store_bytes(profile="upload")` 曾经存在过，但没有调用者**
    ——设计 §8.3 的「不为没有人调用的东西留实现」对这里同样成立。

    之前有 `profile` 时它还带一个副作用：`profile="upload"` 的 `sort_order`
    从来不是调用点给的（上传的附件永远是 `sort_order=0`），留着就等于开了
    一个「传了也没人看」的参数。

    异常契约：`UnsupportedImageError` / `BrokenImageError` / `EncodeError`（都是
    编码类，API 映射 415/400）与 `OSError`（写盘失败）。
    """
    payload, mime, ext, digest, width, height = encode_bytes(
        data,
        role=role,
        declared_mime=declared_mime,
        encoder=encoder,
        profile="download",
    )
    key = layout.storage_key(item_id, digest, ext)
    if not layout.is_valid_key(key):
        # 到不了：key 由本层的纯函数算出，格式必然合法。若真发生说明
        # `layout.storage_key` 与 `layout.KEY_RE` 漂移了，这是编程错误，要抛。
        raise RuntimeError(f"派生出的 storage_key 不合法：{key}")
    write_bytes(media_root, key, payload)

    return StoredBlob(
        role=role,
        storage_key=key,
        mime=mime,
        size_bytes=len(payload),
        width=width,
        height=height,
        duration_sec=None,
        sha256=digest,
        sort_order=sort_order,
    )


def write_bytes(media_root: Path, key: str, data: bytes) -> None:
    """把 `data` 写到 `media_root/key`。已存在则跳过。`.incoming/` → `os.replace`。

    **已存在就跳过写入**：key 由内容哈希派生，同 key 必然同内容，重写一遍只是
    多一次 IO 与一次改 mtime。这条也让「重跑」在文件层完全幂等。

    写盘用 `open(path, "wb")` 而不是任何外部库：`kb/vision/grab.py` 记录了
    `cv2.imwrite` 对中文路径返回 `False` 且不抛异常的实测，本项目目录本身就带
    中文（`C:/Users/.../知识库`）。

    失败抛 `OSError`（磁盘满 / 只读 / 权限）。**与 `_Skip` 的区别是有意的**：
    worker 要把写盘失败降级成「这条跳过」，所以 `_one` 把它收成 `_Skip`；
    上传路径必须分辨「写盘失败 → 507」，所以这里原样抛。
    同一个实现，两种收口。

    `media_root` 与 key 的父目录在这里一并建出来：上传路径没有 `store_media`
    的 `_ensure_root` 那一步（那是批处理入口的事），而「目录不存在」对上传来说
    是可恢复的（第一次上传就该把目录建出来），不该变成 500。
    """
    final_path = media_root / key
    if final_path.exists():
        return

    incoming = media_root / config.INCOMING_DIR
    temp_path = _incoming_temp_path(media_root)
    try:
        incoming.mkdir(parents=True, exist_ok=True)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        with open(temp_path, "wb") as handle:
            handle.write(data)
        os.replace(temp_path, final_path)
    except OSError:
        # 磁盘满、只读、权限不足。清掉临时文件避免 `.incoming/` 堆积。
        _unlink_quietly(temp_path)
        raise


def _incoming_temp_path(media_root: Path) -> Path:
    """`.incoming/<uuid>.part` 的完整路径。**两条落盘路径共用这一个命名。**

    `write_bytes`（内存里的完整字节）与 `Spool`（流式）都先落这里再
    `os.replace` 过去。两处各自拼一次 `f"{uuid4().hex}.part"` 的后果不是重复
    一行，是「哪天有人给临时文件名加个前缀标出族，只改了一处」——而那时
    `clean_incoming` 仍然扫整个目录，所以**不会有任何东西报错**，
    只是磁盘上多出一类没人认识的残留。
    """
    return media_root / config.INCOMING_DIR / f"{uuid.uuid4().hex}.part"


def free_bytes(media_root: Path) -> int | None:
    """取 `media_root` 所在分区的剩余字节。判不出返回 `None`。

    目录不存在就往上找第一个存在的祖先（与 `kb/api/health.disk_free_gb` 同一做法）。
    全都不存在、或无权限时返回 `None`：**判不出不等于没空间**，此时按「继续尝试」
    处理——让写盘去撞真实的 `OSError`，错误信息更具体。

    上传路径在**解码之前**调它：解码要占几十 MB 内存，而磁盘满时我们本来就要拒。
    """
    target = media_root
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        return shutil.disk_usage(target).free
    except OSError:
        return None


class Spool:
    """文件路径的流式落盘：`.incoming/<uuid>.part` → 原子改名到正式路径。

    ## 为什么不用 `write_bytes`

    `write_bytes` 收的是已经完整的 `bytes`，而文件路径的整个意义是**不把
    64 MiB 攒在内存里**。两者共用的是「同分区 `.incoming/` + `os.replace`」
    这个做法（R8 已落地并真机验过），不是同一段代码——硬合并会让
    `write_bytes` 多出一个「数据从哪来」的参数，而它的两个现有调用点
    都不需要那个参数。

    ## 上下文管理器：没 `place` 就自动删

    ```
    with persist.Spool.create(media_root) as spool:
        ...
        spool.place(media_root, key)     # 唯一「不删」的出口
    ```

    为什么做成上下文而不是让调用方记得删：文件路径上有四条提前返回
    （413 超限、415 格式、400 损坏、200 幂等命中）与三个异常出口，
    每一处都要手写清理——漏一处的表现是 `.incoming/` 被慢慢吃掉，
    而 `clean_incoming()` 只在进程启动时跑（平板连续开机几天，
    这段时间里没人回收）。

    ## 为什么增量算 sha256

    文件不重编码，所以「落盘字节」==「上传字节」，增量哈希就是最终哈希。
    图片路径做不到这一点（哈希对象是重编码后的字节），所以两条路径的
    sha256 来源本来就不同，这不构成不一致。

    ## 阻塞口径

    `write()` 在事件循环里同步写盘。与今日一致——图片路径的 `rewrite` 已经在
    循环里阻塞 100–300 ms。不引入 `run_in_threadpool`：那会让「写入顺序」与
    「`os.replace` 的时机」跨线程，而单用户场景下多出的复杂度没有对应的收益。
    """

    #: 临时文件的绝对路径。`place` 之后这个路径就不存在了。
    path: Path
    #: 已写入的字节数。`finish()` 之前是「当前值」。
    size_bytes: int
    #: `finish()` 之后的十六进制 sha256；之前是空串。
    sha256: str

    def __init__(self, path: Path) -> None:
        self.path = path
        self.size_bytes = 0
        self.sha256 = ""
        self._hasher = hashlib.sha256()
        self._handle: IO[bytes] | None = open(path, "wb")  # noqa: SIM115 由本类负责关闭
        self._placed = False

    @classmethod
    def create(cls, media_root: Path) -> Spool:
        """建 `.incoming/` 并打开一个全新的临时文件。

        磁盘满 / 只读 / 权限不足在这里就抛 `OSError`（建目录或 `open` 失败），
        调用方映射成 507——**在第一个字节落盘之前**，这是磁盘闸门的唯一原则。
        """
        (media_root / config.INCOMING_DIR).mkdir(parents=True, exist_ok=True)
        return cls(_incoming_temp_path(media_root))

    def write(self, chunk: bytes) -> None:
        """追加一块字节并计入 sha256。

        空块直接返回：`request.stream()` 在 `more_body` 之后会吐出空块，
        而 `hashlib.update(b"")` 是无操作——多一次分支只为可读性。
        """
        if self._handle is None:
            # 编程错误：`finish()`/`place()` 之后再写。抛而不是静默丢弃，
            # 静默丢弃的表现是「文件少了一段而 sha256 恰好与它自洽」。
            raise RuntimeError("Spool 已收尾，不能再写入")
        if not chunk:
            return
        self._handle.write(chunk)
        self._hasher.update(chunk)
        self.size_bytes += len(chunk)

    def finish(self) -> tuple[int, str]:
        """收尾：flush 并关闭句柄，返回 `(size_bytes, sha256)`。

        不 fsync：与 `write_bytes` 同一口径（R8 决定不做 fsync——`.part` 残留
        由启动清理回收，而 fsync 在平板的闪存上会让每次上传多 10–30 ms）。

        **必须关闭句柄**：`place` 的 `os.replace` 在 Windows 上对仍打开的源
        文件会失败（共享冲突）。而本项目就在 Windows 上开发、在 Linux 上跑，
        两条路都得成立。
        """
        if self._handle is not None:
            self._handle.flush()
            self._handle.close()
            self._handle = None
            self.sha256 = self._hasher.hexdigest()
        return self.size_bytes, self.sha256

    def place(self, media_root: Path, key: str) -> None:
        """临时文件 → `media_root/key`。目标已存在时只删临时文件。

        key 里含内容 sha256，所以「目标已存在」必然是同内容（重传同一个
        烧掉的编号是不可能的：每次上传都新预留一个 id）。这时把临时文件删掉
        就够——重写一遍只是多一次 IO。

        失败抛 `OSError`（磁盘满 / 只读 / 权限）→ API 层 507。**抛之前先删
        临时文件**：磁盘满时把 `.part` 留成垃圾是最坏的一种失败形态
        （用户清理了空间，垃圾还在，而且它长得像正式文件）。
        """
        self.finish()
        final_path = media_root / key
        self._placed = True
        if final_path.exists():
            self.discard()
            return
        try:
            final_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.path, final_path)
        except OSError:
            self.discard()
            raise

    def discard(self) -> None:
        """删临时文件。失败只记 debug（与 `persist._unlink_quietly` 同口径）。

        幂等：已经删过、已经 `place` 过，再调一次都不抛。
        """
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:  # noqa: BLE001 关不掉也不影响删除，下面照样 unlink
                log.debug("临时文件句柄关闭失败：%s", self.path)
            self._handle = None
        _unlink_quietly(self.path)

    def __enter__(self) -> Spool:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        """没 `place` 就带走临时文件。**这是上下文管理器的全部意义。**"""
        if not self._placed:
            self.discard()


class _Skip(Exception):
    """内部信号：这一条不存，原因在 `reason` 里。

    用它而不是给 `_one` 加一个「成功/失败」的联合返回值：`_one` 的成功分支要
    返回 `StoredBlob`，失败分支要带原因，混成一个返回值就得在每处调用点解包。
    异常让成功路径保持直线，而这条异常从不出本模块（在 `store_media` 里收掉）。
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _one(
    spec: MediaSpec,
    *,
    item_id: int,
    media_root: Path,
    downloader: Downloader,
    encoder: ImageEncoder,
    resolver: Resolver,
    clock: Callable[[], float],
) -> StoredBlob:
    """处理一条媒体。失败抛 `_Skip`，成功返回 `StoredBlob`。

    四步，顺序固定：**URL 校验 → 下载 → 状态码判定 → `store_bytes`**。
    前三步失败都带**具体原因**（`HTTP 403` / `重定向不跟随` / `响应体为空`），
    因为这一句会出现在 `props.mediaError` 里给人看。

    ## 第四步为什么交给 `store_bytes`

    「sniff → role 对齐 → 扩展名 → 编码 → sha256 → key → 写盘 → StoredBlob」
    这一整段与上传路径共用（M1-03）。搬出去之后本函数只剩「拿到字节」这件事，
    而两条路径的 mime 规则与写盘方式就不会各自漂移。

    两处错误收口仍然是本函数的职责，因为上传端点要的收口不同：

    | 底层抛出 | worker 要的（本函数） | 上传端点要的 |
    |---|---|---|
    | `EncodeError` 子类 | 交给 `store_media` 收成 `SkippedMedia` | 415 / 400 |
    | `OSError`（写盘） | 收成 `_Skip`（这条跳过、其余继续） | 507 |
    """
    target = check_url(spec.url, resolver=resolver)
    if isinstance(target, str):
        raise _Skip(f"地址不可用（{target}）")

    deadline = clock() + config.REQUEST_TOTAL_SEC
    try:
        status, headers, data = downloader.get(
            target, max_bytes=config.MAX_SOURCE_BYTES, deadline=deadline
        )
    except DownloadError as exc:
        raise _Skip(f"下载失败（{exc}）") from exc

    if 300 <= status < 400:
        # 不跟随重定向：一个 302 → 127.0.0.1 能绕过 SSRF 判定的全部三层
        raise _Skip(f"重定向不跟随（HTTP {status}）")
    if not 200 <= status < 300:
        raise _Skip(f"HTTP {status}")
    if not data:
        raise _Skip("响应体为空")

    try:
        blob = store_bytes(
            data,
            role=spec.role,
            item_id=item_id,
            declared_mime=content_type_of(headers),
            media_root=media_root,
            encoder=encoder,
            sort_order=spec.sort_order,
        )
    except OSError as exc:
        # 磁盘满/只读是**可预期的运行期结果**：一张图存不下不该让另外 19 张
        # 一起丢，所以走 skipped 通道，而不是抛到 worker 那里让整条 fetch 失败。
        raise _Skip(f"写盘失败（{exc}）") from exc

    log.debug(
        "媒体落盘 item=%s role=%s key=%s mime=%s %d 字节",
        item_id,
        spec.role,
        blob.storage_key,
        blob.mime,
        blob.size_bytes,
    )
    return blob


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:  # noqa: BLE001 清理失败不影响结论，残留由启动清理回收
        log.debug("临时文件清理失败：%s", path)


def _ensure_root(media_root: Path) -> None:
    """建 `<media_root>` 与它的 `.incoming/`。

    建不出来是**编程错误**（配置写错、挂载点不存在），所以直接抛——
    把它降级成 skipped 会让整批媒体静默丢失。
    """
    try:
        media_root.mkdir(parents=True, exist_ok=True)
        (media_root / config.INCOMING_DIR).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"媒体目录建不出来（{media_root}）：{exc}") from exc


def clean_incoming(media_root: Path) -> int:
    """清空 `.incoming/`，返回删掉的条目数。

    由进程启动时调用（与 `kb/api/app.py` 的 lifespan 里清过期会话同一个思路）：
    上一次被 kill 时留下的 `.part` 文件不会被任何逻辑回收，而它们与正式文件
    同目录，`stats()` 也看不到——会悄悄吃掉磁盘。

    失败不抛：启动清理失败不该阻止服务/worker 起来。
    """
    incoming = media_root / config.INCOMING_DIR
    if not incoming.is_dir():
        return 0
    removed = 0
    try:
        for entry in incoming.iterdir():
            try:
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                removed += 1
            except OSError:  # noqa: BLE001 单个残留删不掉就留着，下一次再试
                continue
    except OSError:
        return removed
    return removed


def _monotonic() -> float:
    import time

    return time.monotonic()


#: 让 worker 用同一个默认上限，不必自己 import `config`。
DEFAULT_STAGE_BUDGET_SEC = config.STAGE_BUDGET_SEC

#: 导出给 worker：它要判断「有没有被截断」。
MAX_IMAGES_PER_ITEM = plan.MAX_IMAGES_PER_ITEM

__all__ = [
    "DEFAULT_STAGE_BUDGET_SEC",
    "MAX_IMAGES_PER_ITEM",
    "MediaStage",
    "Spool",
    "clean_incoming",
    # 上传路径（M1-03）用的四个入口。`store_bytes` 是「一条龙」，另外三个
    # 是它的两半——上传端点需要在「编码」与「写盘」之间插一次查重。
    "encode_bytes",
    "free_bytes",
    "production_encoder",
    "production_stage",
    "store_bytes",
    "store_media",
    "summarize_skipped",
    "write_bytes",
]
