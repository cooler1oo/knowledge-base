"""`GET /api/alerts` 的 handler 工厂（E-23 T04）。

## 为什么不在 `PUBLIC_PATHS` 里

告警的 `message` 会写出「数据库连不上」、「备份已连续失败 3 次」这类
**基础设施细节**，以及磁盘剩余空间。未登录的人不该看到这些——
它是给主人看的排障入口，不是状态页。

「不在白名单里」= 自动走会话中间件 = 未登录 401。这是「默认安全」而不是
「显式拒绝」，所以 T04 判据 4 用 `curl` 断言 401 而不是 200。

## 两个查询参数

| 参数 | 默认 | 约束 |
|---|---|---|
| `limit` | 30 | 1–100。**超出直接 400，不夹到边界**（见下） |
| `before` | 无 | 正整数 id，只取 id 小于它的（游标翻页，与 `/api/items` 同形） |
| `kind` | 无 | 精确匹配某项（`db_down` 等）。拼错不报错——它是过滤条件，不是枚举校验 |

### `limit > 100` 为什么是 400 而不是夹到 100

`/api/items` 的口径也是 400（技术方案 §8.2「1–100，超出夹到边界」写的是
`/api/items`）。这里**刻意与它不同**：告警表一天最多几行，「要 1000 条」
要么是拼错了参数、要么是在写脚本扫全表。夹到边界会让那个脚本静默地只拿到
100 条，然后在「上周三为什么没备份」的排查里得出错误结论。
400 让调用方立刻知道自己的意图没有被满足。

## 为什么这一层不出现任何 SQL

写库与读库都在 `kb/store/alerts.py`（`layer_rules.toml` 的架构检查会在提交时
拦住写在 api 层的写库语句）。本层只做三件事：解析参数、校验、把 store 返回的
dict 序列化成 JSON 响应。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from kb.store import alerts as alerts_store
from kb.store.db import Pool

Handler = Callable[[Request], Awaitable[Response]]

#: 每页条数默认。比 `/api/items` 的 30 一致：翻页手感统一。
DEFAULT_LIMIT = 30
#: 上限。与 `/api/items` 同口径的 100，但越界行为是 400（见模块 docstring）。
MAX_LIMIT = 100


def _error(message: str, status: int = 400) -> JSONResponse:
    """错误响应。形状与 `kb/api/items.py::_error` 一致（`{"error": msg}`）。"""
    return JSONResponse({"error": message}, status_code=status)


def _int_param(raw: str | None, name: str, default: int | None) -> int | None:
    """解析整数查询参数。

    `raw is None` 返回默认值；空串（`?limit=`）也按未给处理——那是浏览器表单
    的空字段，用户没有表达「要 0 条」的意思。非整数抛 `ValueError` 由调用方
    转 400：让 `ValueError` 自己冒成 500 是最差的响应。
    """
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc


def list_recent(pool: Pool) -> Handler:
    """`GET /api/alerts`。返回 `{"items": [...], "nextBefore": int|null}`。

    响应形状与 `/api/items` 一致（`items` + `nextBefore`），让前端一套翻页逻辑
    能用两处。`nextBefore` 是本页最后一行的 id：为 `None` 表示没有下一页了
    （本页条数 < `limit`）。
    """

    async def handler(request: Request) -> Response:
        query = request.query_params
        try:
            limit = _int_param(query.get("limit"), "limit", DEFAULT_LIMIT)
            before = _int_param(query.get("before"), "before", None)
        except ValueError as exc:
            return _error(str(exc))
        if limit is None or limit < 1:
            return _error(f"limit 必须在 1–{MAX_LIMIT} 之间")
        if limit > MAX_LIMIT:
            return _error(f"limit 上限是 {MAX_LIMIT}（要更早的用 before 翻页）")
        if before is not None and before < 1:
            return _error("before 必须是正整数 id")

        kind = (query.get("kind") or "").strip() or None

        try:
            with pool.connection() as conn:
                rows = alerts_store.list_recent(
                    conn, limit=limit, before_id=before, kind=kind
                )
        except Exception as exc:  # noqa: BLE001 库挂了要如实报 503，不是 500 空壳
            # 503 而不是 500：这是「依赖不可用」，不是「本端点有 bug」。
            # 用户看到 503 会去看首页红条；看到 500 会以为告警功能坏了。
            return JSONResponse(
                {"error": f"查不到告警历史：{type(exc).__name__}"},
                status_code=503,
            )

        next_before = rows[-1]["id"] if len(rows) == limit else None
        return JSONResponse({"items": rows, "nextBefore": next_before})

    return handler


__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "list_recent"]
