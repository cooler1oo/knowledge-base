"""`GET /api/items/{item_id}/snapshot`：把整页快照解压后交还给浏览器。

## 它和其它端点不一样的地方

`/api/media/{key}` 是「按库里 mime 返回一个文件」的通用出口；本端点**只服务于
`role='snapshot'` 这一种附件**，并且做三件通用出口不会做的事：

1. **解压**（磁盘上是 gzip，用户要的是 HTML）；
2. **强制下载**（`Content-Disposition: attachment`，不开新标签页）；
3. **只声明 `text/html`，不声明 charset**（理由见下）。

## 为什么 `Content-Type` 不写 charset

抓取层存的是**原始字节**（`kb/extract/article.py` 的模块 docstring：「中文站里
GBK 页面不少，不手工解码」），页面编码由它自己的 `<meta charset>` 声明。而 HTTP
头的 charset 优先级**高于** `<meta>`：

| 响应头 | GBK 页面打开的结果 |
|---|---|
| `text/html; charset=utf-8` | 浏览器按 utf-8 解 GBK 字节 → 一屏乱码 |
| `text/html`（本文件采用） | 浏览器回落到页面 `<meta charset=gbk>` → 正确显示 |

代价写清：某一页连 `<meta charset>` 都没有时浏览器会自己猜（现代浏览器对中文
页命中率很高）。反过来选 charset 的代价是**确定地**毁掉所有 GBK 页面。

## 为什么要 `media_type=None` 再自己写头

Starlette 1.10.0 对 `Response(media_type="text/html")` 会自动补 `; charset=utf-8`
（本机实测）。那种写法在代码上看不出任何异常，只有读响应头才发现。所以要
`media_type=None` + 自填 `content-type` 头。

## 为什么五个响应头集中在这里

与 `kb/api/media.py` 同一手法：拼错一个字母的表现是「防护头只在一个分支上
存在」，而没有任何东西会报错。
"""

from __future__ import annotations

import gzip
import io
import logging
import unicodedata
import zlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kb.extract import article
from kb.store import attachments as attachments_store
from kb.store.db import Pool

from ..media import layout

log = logging.getLogger(__name__)

Handler = Callable[[Request], Awaitable[Response]]

#: 快照解压后的上限，与抓取时同一条口径（8 MiB）。**这个上限是边解边判的**
#: （`gzip.GzipFile(...).read(_MAX_HTML_BYTES + 1)`），所以它同时是内存闸门：
#: 峰值分配 ≈ 2 × 上限（8 MiB 的结果缓冲 + `GzipFile` 内部同量缓冲，本机实测
#: 16.1 MiB），**与端点输入的解压总量无关**。写成「≈ 2 × 上限」而不是「上限 + 1
#: 字节」是实测校准过的：`BufferedReader` 会先把数据攒进自己的缓冲再交给我们，
#: 那部分也计入峰值。
#:
#: 为什么这条闸门必须存在（而不是像 v1 那样事后判）：解压走的是 **HTTP 请求
#: 路径**。deflate 的最大压缩比约 1032:1，2 MiB 的 gzip 理论上能解到 2 GiB，
#: 而平板可用内存 2.7 GB——一次请求就能把机器打崩。威胁模型不需要「攻击者能写
#: `media_root`」：一份损坏/畸形但内容合法的 gzip 就够了，而我们自己的写入路径
#: 也可能被将来的某个 bug 喂进高压缩比内容。所以闸门放在**读取时**，不放在读完
#: 之后。
#:
#: 读上限 **+1** 字节是为了区分「恰好 8 MiB 合法」与「超过」：`len(html) >
#: _MAX_HTML_BYTES` 才判超限，边界与 v1 完全一致（8 MiB 的正文照常 200）。
_MAX_HTML_BYTES = article.MAX_HTML_BYTES

#: 解压时一次读多少就够判超限了。**多读的那 1 字节是边界判据**，不是缓冲区大小：
#: 写成 `read()` 会让 `GzipFile` 一直读到流末尾（= 我们想避免的那件事），写成
#: `read(MAX)` 则无法区分「正好等于上限」与「比上限多 1 字节」。
_DECOMPRESS_LIMIT = _MAX_HTML_BYTES + 1

#: 强制下载（PRD：不开新标签页、不在本站域名下当网页打开）。
#: 万一浏览器忽略 `Content-Disposition` 而内联渲染，`sandbox` 把该文档丢进唯一源
#: （脚本、表单、外链全部失效），`default-src 'none'` 连资源都不取。这是「禁止
#: 存档页面在我们域名下执行」最便宜的那一版：两行字符串。
CSP = "sandbox; default-src 'none'"

#: 响应头里嵌着条目标题（`filename*=`），而标题可以变；`no-store` 同时避免这份
#: 私人内容被中间层留存。与 `/api/media` 的 `immutable` 恰好相反——那里的 key
#: 由内容哈希派生、同一 key 字节永不改变，这里的头部内容随标题变。
CACHE_CONTROL = "private, no-store"

#: 响应头的字面名。与 `/api/media.py` 用同一个常量名与同一个值，写成一处是为了
#: 「404 分支忘了带 nosniff」这种漏不会发生。
_NOSNIFF_HEADER = "X-Content-Type-Options"
NOSNIFF = "nosniff"

#: 文件名里**必须换掉**的字符。Windows 上这些字符让「双击打开」失败；`/` 与 `\`
#: 影响落盘路径（浏览器会清洗，但不该由它兜）。
_UNSAFE_NAME_CHARS = frozenset('<>:"/\\|?*')

#: 标题派生名的字符上限（按 Unicode 码位计，不是字节）。80 个中文字符经 `quote`
#: 后约 720 字节，加上其余头仍在 1 KB 安全区；同时它比 `items.title` 的 120 字符
#: 上限更短，所以不会出现「界面上是省略号、下载名是全文」的割裂。
_MAX_NAME_CHARS = 80

#: Unicode 类目里必须换掉的几族：`Cc` 覆盖 `\r` `\n` `\t` `\0` 与 `\x7f`，
#: `Cf` 是零宽与方向控制符，`Zl`/`Zp` 是行/段分隔符（它们在响应头里同样是换行）。
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})

#: 常量 ASCII 兜底名。**只有数字 id**，不含标题的任何字符——这是「注入面按构造
#: 消失」的一半（另一半是 `filename*=` 只放 `quote()` 的输出）。
_CONST_NAME = "snapshot-{item_id}.html"


def _not_found() -> Response:
    """404 的**唯一**出口。三种拒绝同形，不泄露拒绝原因。

    与 `kb/api/media.py::_not_found` 同形（空响应体 + `nosniff`）：本端点喂给
    浏览器的通常是「下载失败了」，一个空的 404 语义完全够。
    """
    return Response(status_code=404, headers={_NOSNIFF_HEADER: NOSNIFF})


def _error(message: str, status: int = 400) -> JSONResponse:
    """错误响应的唯一出口。带 `nosniff`：解压失败那次返回的也是我们源站的字节。"""
    return JSONResponse(
        {"error": message}, status_code=status, headers={_NOSNIFF_HEADER: NOSNIFF}
    )


def _safe_stem(title: str) -> str:
    """把标题清洗成一个能当文件名的词干（**不含扩展名**）。空结果返回空串。

    五步（顺序有意义）：

    1. 逐字符扫：成员属于 `<>:"/\\|?*` 或 Unicode 类目属于 `{Cc, Cf, Zl, Zp}`
       → 换成下划线 `_`
    2. 连续空白压成一个空格
    3. 去掉首尾的空格与点（Windows 会静默吞掉结尾的点与空格）
    4. 截到 `_MAX_NAME_CHARS` 个字符
    5. 结果为空 → 返回空串，由 `content_disposition` 用常量名兜底

    ## 这一步**不是**防注入的那一步

    真正的防线是「标题只以 `quote()` 的输出形式出现在头里」（见
    `content_disposition`）。这里清洗的目的是**用户看到的文件名可读、可落盘**：
    换行与引号即使漏到这里也会被 `quote` 变成 `%XX`，但 `?` `*` 留在 Windows
    文件名里会让「双击打开」失败，而那个失败用户无法自救。
    """
    cleaned = "".join(
        "_"
        if ch in _UNSAFE_NAME_CHARS or unicodedata.category(ch) in _UNSAFE_CATEGORIES
        else ch
        for ch in title
    )
    collapsed = " ".join(cleaned.split())
    stripped = collapsed.strip(" .")
    return stripped[:_MAX_NAME_CHARS]


def content_disposition(title: str, item_id: int) -> str:
    """两段式 `Content-Disposition`。**纯函数，可单测。**

    ```
    attachment; filename="snapshot-12.html"; filename*=UTF-8''%E4%B8%AD%E6%96%87.html
    ```

    ## 为什么这样就不可能被注入

    两个槽的性质完全不同：

    | 槽 | 值 | 可控性 |
    |---|---|---|
    | `filename=` | `snapshot-{item_id}.html` | **完全常量**（只有数字 id）。不含引号、分号、百分号、CRLF——它根本不含标题的任何字符 |
    | `filename*=` | `quote(标题派生名, safe="")` | 标题只以 `quote` 的输出形式出现。`quote` 只保留 `A-Z a-z 0-9 _ . - ~`，其余一律 `%XX`；`%` 自己也被编码成 `%25`，所以不存在二次解码逃逸 |

    推论：**注入不可能发生，不是因为黑名单全，是因为攻击者可控的字符一个都没进
    头。** 黑名单永远漏字符（`\u2028`、`\x7f`、全角引号…），而「只输出 `quote`
    的结果」不依赖清单。

    ## 为什么 ASCII 兜底不用音译

    音译要第三方库（本轮零新依赖），而且它给用户的是**第二个名字**：他下载到
    `liao-liao-ding-jia-xin-li-xue.html`，而网页上写的是「聊聊定价心理学」。
    `snapshot-12.html` 至少诚实——12 是他的条目 id，与 URL 里的数字一致。
    现代浏览器都支持 `filename*`，所以用户实际拿到的仍是中文名。
    """
    const = _CONST_NAME.format(item_id=item_id)
    stem = _safe_stem(title)
    # 标题派生名也以 `.html` 结尾（用户拿到的必须是双击就能打开的东西，
    # 文件里到底是什么由 Content-Type 与本端点的语义决定）。
    extended = f"{stem}.html" if stem else const
    return (
        f"attachment; filename=\"{const}\"; filename*=UTF-8''{quote(extended, safe='')}"
    )


def download(pool: Pool, media_root: Path) -> Handler:
    """handler 工厂。与 `kb/api/items.py` 同构（闭包捕获 `pool` 与 `media_root`）。

    ## 五步顺序（一条不许挪）

    1. `item_id` 转整数，失败 → 400
    2. `snapshot_for_item` 查行（join `items` 且带 `deleted_at is null`）→ 查不到 404
    3. `layout.is_valid_key(storage_key)` → 不通过 404
    4. 拼路径并 `resolve()`，确认仍在 `media_root` 之内；文件不存在 → 404
    5. 读字节 → **边解边限量的**解压（`GzipFile(...).read(上限 + 1)`）→ 构造
       `Response`

    ## 为什么 2 与 3 的顺序与 `/api/media` 相反

    那里先判格式再查库，理由是「不让端点变成存在性探针」。这条路径的第一段是
    一个整数 `item_id`，而条目 id 本身不是秘密（列表页每一行都带 `href`）。
    存在性探针在这里回答的问题是「第 7 条有没有快照」，而它已经被列表页的
    链接回答了。所以按「先查后判」写：查不到就不必再校验一个不存在的 key。

    ## 解压失败为什么是 500 而且不带原始异常文本

    `BadGzipFile` / `EOFError` / `OSError` / `zlib.error` 一律收成 500 + 一句人话。
    原始异常文本里有文件路径（`/root/media/ab/….gz`）——那是基础设施细节，不该
    出现在响应里。它不是 404：那条行明明在、文件也在，坏的是文件内容，属于服务端
    故障。

    ## 解压为什么是流式而不是一把解完

    见 `_MAX_HTML_BYTES` 与 `_DECOMPRESS_LIMIT` 的注释：deflate 最大压缩比约
    1032:1，一把解 2 MiB 的 gzip 理论上要 2 GiB 内存，而这是一条 HTTP 路径。
    流式之后峰值分配 = 上限 + 1 字节，与输入大小无关。
    """
    root = media_root.resolve()

    async def handler(request: Request) -> Response:
        # ① id 转整数。路由写的是 `{item_id:int}`（正则 `[0-9]+`），所以生产路径
        #    上到不了这个分支；handler 单独挂载（用例）时要能自己判。
        try:
            item_id = int(str(request.path_params.get("item_id")))
        except (TypeError, ValueError):
            return _error("id 必须是整数")

        # ② 查行。join `items` 且排除软删在这一条 SQL 里（见 store 侧注释）。
        with pool.connection() as conn:
            ref = attachments_store.snapshot_for_item(conn, item_id)
        if ref is None:
            return _not_found()

        # ③ key 格式。正常写入路径上必然合法（key 由本层的纯函数算出），
        #    这一层挡的是「有人手改了库」。
        if not layout.is_valid_key(ref.storage_key):
            return _not_found()

        # ④ 文件系统兜底 + 路径穿越兜底（即使将来有人放宽了正则）。
        path = (media_root / ref.storage_key).resolve()
        if not path.is_relative_to(root):
            return _not_found()
        if not path.is_file():
            # 有记录但文件没了（孤儿记录：磁盘被清、备份恢复不完整）。
            # 404 而不是 500：对用户来说两者都是「这个快照没了」，而 500 会让
            # 前端以为整个服务坏了。
            return _not_found()

        # ⑤ 读字节 → 解压 → 响应。
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            # ③④ 与这一行之间有窗口（另一个进程删了文件）。同形 404。
            return _not_found()
        except OSError as exc:
            log.warning(
                "快照读取失败 item=%s key=%s：%s: %s",
                item_id,
                ref.storage_key,
                type(exc).__name__,
                exc,
            )
            return _error("快照文件损坏，读不出来", 500)

        # ⑤ 解压（**边解边限量**）→ 响应。
        #
        # 用 `GzipFile(...).read(上限 + 1)` 而不是 `gzip.decompress(data)`：
        # 后者会先把整份内容解进内存再判超限。实测一条 32 MiB 的零字节压成
        # 三十几 KB 之后，`decompress` 版本的峰值分配是 **77.4 MiB**（`decompress`
        # 内部按块收集再 `join`，所以是解压总量的两倍多），而 deflate 的最大
        # 压缩比约 1032:1，2 MiB 的 gzip 理论上能要求 2 GiB——一次 HTTP 请求就能
        # 把平板（可用内存 2.7 GB）打崩。流式版本的峰值分配是 **16.1 MiB 且恒定**：
        # 8 MiB 的结果缓冲加 `GzipFile` 内部同量缓冲，与解压总量无关。
        #
        # 为什么 `.read(n)` 之后不需要别的收尾：`with` 负责。
        # 为什么还要读「+1」：为了能区分「正好 8 MiB」（合法，200）与「超过」
        # （500）——边界与 `gzip.decompress` 版本逐字节一致。
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as handle:
                html = handle.read(_DECOMPRESS_LIMIT)
        except (OSError, EOFError, zlib.error) as exc:
            # `gzip.BadGzipFile` 是 `OSError` 的子类，不必单列。
            log.warning(
                "快照解压失败 item=%s key=%s：%s: %s",
                item_id,
                ref.storage_key,
                type(exc).__name__,
                exc,
            )
            return _error("快照文件损坏，读不出来", 500)

        if len(html) > _MAX_HTML_BYTES:
            # 超限有两种来源：库里的行与磁盘上的文件不一致（正常写入路径上不可能），
            # 以及一份高压缩比的畸形 gzip。两者对用户是同一件事：这个快照打不开。
            log.warning(
                "快照解压后超过 %d 上限 item=%s key=%s（读到的前 %d 字节即达上限）",
                _MAX_HTML_BYTES,
                item_id,
                ref.storage_key,
                len(html),
            )
            return _error("快照文件损坏，读不出来", 500)

        return Response(
            content=html,
            # ⚠️ 必须是 `None`：`media_type="text/html"` 会被 Starlette 补上
            # `; charset=utf-8`，而那份 charset 会压过页面自己的 `<meta>`，
            # 让所有 GBK 页面打开是乱码（模块 docstring 有完整推理）。
            media_type=None,
            headers={
                "Content-Type": "text/html",
                "Content-Disposition": content_disposition(ref.title, item_id),
                _NOSNIFF_HEADER: NOSNIFF,
                "Content-Security-Policy": CSP,
                "Cache-Control": CACHE_CONTROL,
            },
        )

    return handler
