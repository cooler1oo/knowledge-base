"""`GET /api/media/{key}`：把磁盘上的附件字节读回来。

## 四步，顺序一条不许挪

1. `layout.is_valid_key(key)` 不通过 → **404**（不是 400，避免成为存在性探针）
2. `attachments.mime_for_key` 查不到 → 404
3. 拼路径并确认仍在 `media_root` 之内 → 不在则 404
4. `FileResponse(path, media_type=mime)` + 三个响应头：
   `Cache-Control`（全部）、`X-Content-Type-Options: nosniff`（全部，含 404）、
   `Content-Disposition: attachment`（只给不可预览族）

## 为什么格式校验要先于查库

先查库会让「格式对但库里没有」与「格式就不对」都能通过时序差异被区分出来，
端点就成了一个存在性探针。先判格式则两种拒绝完全同形（同样 404、同样耗时）。

## 路由必须写 `{key:path}`，不能写 `{key}`

实测 Starlette 1.10.0 两条路由的正则：

```
Route("/api/media/{key}")       → ^/api/media/(?P<key>[^/]+)$    # key 里的 / 永远匹配不上
Route("/api/media/{key:path}")  → ^/api/media/(?P<key>.*)$
```

而 `storage_key` 按定义带一个 `/`。写成 `{key}` 的现象是「所有媒体都 404」，
排查时容易误判成数据库没数据。

## 鉴权不需要写新代码

`<img src>` 发不出自定义请求头，但**同源的 `<img>` 会带 Cookie**。`kb/api/auth.py` 的
`build_set_cookie` 是 `HttpOnly; SameSite=Lax; Path=/`，`SameSite=Lax` 对同源 GET
图片请求正常发送。`PUBLIC_PATHS` 里没有 `/api/media`，所以请求会进入
`SessionMiddleware`，未登录走到 `startswith("/api/")` 分支返回 401。
**只要不把这条路径加进白名单，鉴权就是已经具备的。**

## Cache-Control 为什么是 `immutable`

`storage_key` 由内容哈希派生，同一 key 的字节永不改变（内容变了 key 就变了）。
所以可以放心给一年 + `immutable`，浏览器连条件请求都不用发。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from starlette.requests import Request
from starlette.responses import FileResponse, Response

from kb.store import attachments as attachments_store
from kb.store.db import Pool

from ..media import layout

Handler = Callable[[Request], Awaitable[Response]]

#: 内容不可变（key 由内容哈希派生），所以给一年。
CACHE_CONTROL = "private, max-age=31536000, immutable"

#: 响应头的字面名。写成常量是因为它出现在两个地方（404 与 200），
#: 而拼错一个字母的表现是「防护头只在一个分支上存在」——没有任何东西会报错。
_NOSNIFF_HEADER = "X-Content-Type-Options"

#: 关闭类型嗅探。**对本轮的直接意义**：一个内容是 HTML 的文件即使在某一层
#: 被错标成 `application/pdf`，老浏览器也不会按内容把它当网页执行。
#: 加在**所有**媒体响应（含 404）上——它是我们唯一能防「某一层错标 mime
#: 被浏览器当真」的地方，而 404 也是同一个源站返回的字节。
NOSNIFF = "nosniff"

#: 不可预览族的下载头。文件名用 `storage_key` 的 basename
#: （`<32 位 hex>.pdf`）——原始文件名在 `items.title` 里，而 `/api/media`
#: 只有一个 key。要给「报告.pdf」这样的下载名就得 join `items` 再拼一个头，
#: 那是详情页的事（M10），本轮给哈希：不好看，但**正确**。
_DISPOSITION_TEMPLATE = 'attachment; filename="{name}"'


def _not_found() -> Response:
    """404 的**唯一**出口。三种拒绝共用它，保证响应形状不泄露拒绝原因。

    不用 `JSONResponse`：`<img>` 拿到 JSON 会在控制台报解析错误，
    而一个空的 404 与「图片不存在」的语义完全一致。

    仍然带上 `nosniff`：三种拒绝里就有「格式不合法的 key」，那是一个
    攻击者可控的输入，给它一个不带防护头的响应没有道理。
    """
    return Response(status_code=404, headers={_NOSNIFF_HEADER: NOSNIFF})


def _disposition_for(mime: str, key: str) -> str | None:
    """不可预览的类型 → `Content-Disposition: attachment`；图片 → `None`。

    ## 为什么图片不加

    加了之后 `<img src>` 仍然能显示（`Content-Disposition` 只影响顶层导航），
    但「把图片地址直接在新标签页打开」会变成下载。M7-01 的大图预览与
    M10-08 的看图都要那个行为，而本轮没有任何理由提前把它关掉。

    ## 为什么文件族全加

    PDF 在现代浏览器里是**内联渲染**的（内置查看器）。虽然 PDF 查看器是
    沙箱化的、且我们已经验过 `%PDF-` 魔数，但「浏览器永不解析我们存的文件」
    是一条更强的性质，代价只是用户多点一次「下载」。而 M10-08 的阅读与标注
    才会需要内联，那是另一个轮次、会有它自己的开关。

    ## 为什么按 `layout.is_previewable` 而不是在这里列六个文件 mime

    判据只有一处，且它的默认方向是安全的那一侧：将来加新文件格式时，
    漏登记的表现是「新格式默认按附件下载」，而不是「默认内联打开」。
    """
    if layout.is_previewable(mime):
        return None
    name = key.rsplit("/", 1)[-1]
    return _DISPOSITION_TEMPLATE.format(name=name)


def _headers_for(mime: str, key: str) -> dict[str, str]:
    """`/api/media` 的全部响应头。两件事集中一处，免得有人只加一个。"""
    headers = {
        "Cache-Control": CACHE_CONTROL,
        _NOSNIFF_HEADER: NOSNIFF,
    }
    disposition = _disposition_for(mime, key)
    if disposition is not None:
        headers["Content-Disposition"] = disposition
    return headers


def file_response(pool: Pool, media_root: Path) -> Handler:
    """handler 工厂。与 `kb/api/items.py` 同构（闭包捕获 `pool` 与 `media_root`）。"""

    async def handler(request: Request) -> Response:
        key = str(request.path_params.get("key") or "")

        # ① 格式白名单。正则本身就是路径穿越的充分防线（`..` 里的点不属于
        #    `[0-9a-f]`，`/` 只能出现在第 3 个字符位）。
        if not layout.is_valid_key(key):
            return _not_found()

        with pool.connection() as conn:
            mime = attachments_store.mime_for_key(conn, key)
        # ② 查不到 → 404。**这里必须用数据库的 mime 而不是按后缀猜**：
        #    后缀只由 mime 映射得出，但「按后缀猜」会让一条被人手工塞进来的
        #    `x.html` 以 text/html 返回。
        if not mime:
            return _not_found()

        # ③ 文件系统兜底。即使将来有人放宽了正则，这一层仍然拦得住。
        root = media_root.resolve()
        path = (media_root / key).resolve()
        if not path.is_relative_to(root):
            return _not_found()
        if not path.is_file():
            # 有记录但文件没了（孤儿记录：磁盘被清、备份恢复不完整）。
            # 返回 404 而不是 500：对浏览器来说两者都是「这张图没了」，
            # 而 500 会让前端以为服务端故障并触发整体错误页。
            return _not_found()

        return FileResponse(
            path,
            media_type=mime,
            # ④ 一年的 immutable + nosniff（全部）+ `Content-Disposition`
            #    （只给不可预览族）。三件事见 `_headers_for` 与
            #    `_disposition_for` 的 docstring。
            headers=_headers_for(mime, key),
        )

    return handler
