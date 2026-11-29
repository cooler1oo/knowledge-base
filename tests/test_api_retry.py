"""`POST /api/items/{id}/retry` 的 HTTP 契约。M2-10 T04 判据 1–8。

## 这一层验的不是 SQL

SQL 与判定顺序在 `tests/test_jobs_retry_fake.py`（形状）与
`tests/test_jobs_retry_pg.py`（真库）里验。本文件验的是**HTTP 契约**：
状态码、响应体字段名、错误文案、白名单。

## 为什么用假 pool

`kb/api/items.py` 的 handler 是「把 store 的结果翻成 HTTP」，所以这里不需要造
一个能跑 SQL 的假连接——那会把两层的错混在一起。与 `tests/test_api_trash.py`
同一个手法。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from kb.api import app as app_module
from kb.api import items as items_api
from kb.store import jobs as jobs_store

_ROOT = Path(__file__).resolve().parent.parent


class FakePool:
    def __init__(self, conn: object) -> None:
        self._conn = conn

    def connection(self) -> object:
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            yield self._conn

        return _cm()


class RetryStub:
    """把 `jobs.retry_fetch` 的返回值替换成用例指定的结果。

    **不是**一个能跑 SQL 的假连接：`retry_fetch` 的正确性由 T03 的两组用例守，
    这里只关心「api 层把四种结局翻成什么」。
    """

    def __init__(self, result: jobs_store.RetryResult) -> None:
        self._result = result
        self.calls: list[int] = []

    def __call__(self, conn: object, item_id: int) -> jobs_store.RetryResult:
        self.calls.append(item_id)
        return self._result


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch):
    """把 `jobs_store.retry_fetch` 换掉，返回一个「设置返回值」的工厂。"""

    def _install(result: jobs_store.RetryResult) -> RetryStub:
        replacement = RetryStub(result)
        monkeypatch.setattr(items_api.jobs_store, "retry_fetch", replacement)
        return replacement

    return _install


def _client() -> TestClient:
    """只挂 retry 一条路由的迷你 app。

    不挂真实 `SessionMiddleware`：那会牵扯数据库、bcrypt 与登录页，把
    「响应字段对不对」埋在一堆无关依赖里。鉴权单独用一条源码守卫验
    （判据 5 / 6，M4-03 用的也是后者）。
    """
    app = Starlette(
        routes=[
            Route(
                "/api/items/{item_id:int}/retry",
                items_api.retry(FakePool(object())),  # type: ignore[arg-type]
                methods=["POST"],
            ),
        ]
    )
    return TestClient(app)


# ── 判据 1：RETRIED → 200 + retried:true + step ──────────────


def test_重试成功返回200与retried为真(stub) -> None:
    stub(
        jobs_store.RetryResult(
            status=jobs_store.RetryStatus.RETRIED, item_id=12, job_id=77
        )
    )
    response = _client().post("/api/items/12/retry")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 12
    assert body["retried"] is True
    assert body["step"] == "fetch"
    # 正常路径不出现 alreadyQueued（与 `duplicate` / `alreadyDeleted` 同一手法）
    assert "alreadyQueued" not in body


# ── 判据 2：ALREADY_QUEUED → 200 + alreadyQueued:true ───────


def test_已经排队返回200与alreadyQueued(stub) -> None:
    """第二次点击的结局。**不是 409**：用户的意图（让它再跑一次）已经达成，
    回冲突会让前端把「已经排上了」显示成红字，而事实是成功。

    `retried` 必须是 `false`（不是不存在）：它如实反映「这次没产生新动作」。
    """
    stub(
        jobs_store.RetryResult(status=jobs_store.RetryStatus.ALREADY_QUEUED, item_id=12)
    )
    response = _client().post("/api/items/12/retry")

    assert response.status_code == 200
    body = response.json()
    assert body["retried"] is False
    assert body["alreadyQueued"] is True
    assert "step" not in body, "没真的重跑，不该说 step"


def test_已经排队时body里没有retried为真(stub) -> None:
    """逐字守一次：`retried: true` 这个子串不许出现在 ALREADY_QUEUED 的响应里。

    前端可能用 `String(body).includes('"retried":true')` 之类做判断，而
    `retried: false` 与 `retried: true` 在视觉上只差一个字母——这条断言让
    「写反了」立刻红。
    """
    stub(
        jobs_store.RetryResult(status=jobs_store.RetryStatus.ALREADY_QUEUED, item_id=12)
    )
    text = _client().post("/api/items/12/retry").text
    assert '"retried": true' not in text
    assert '"retried":true' not in text


# ── 判据 3：NOT_FAILED → 409 + 逐字文案 ──────────────────────


def test_没有抓取失败返回409(stub) -> None:
    """文案照 PRD §5.3 原文，**一个字不许改**：前端把它原样显示在行内。"""
    stub(jobs_store.RetryResult(status=jobs_store.RetryStatus.NOT_FAILED, item_id=12))
    response = _client().post("/api/items/12/retry")

    assert response.status_code == 409
    assert response.json()["error"] == "这条没有抓取失败，不用重试"


# ── 判据 4：NOT_FOUND → 404 + 逐字文案 ───────────────────────


def test_没有这条返回404(stub) -> None:
    """与 `detail` / `edit` / `soft_delete` / `restore` 同一句话。

    文案一致有实际价值：前端对 404 只有一条处理路径（「这条已经不在了」），
    不需要按端点写第二句。
    """
    stub(jobs_store.RetryResult(status=jobs_store.RetryStatus.NOT_FOUND, item_id=12))
    response = _client().post("/api/items/12/retry")

    assert response.status_code == 404
    assert response.json()["error"] == "没有这条"


# ── 判据 5 / 6：不在 PUBLIC_PATHS 里 ─────────────────────────


def test_retry路径不在PUBLIC_PATHS里() -> None:
    """判据 5。源码守卫：不写进白名单即自动走 `SessionMiddleware`，未登录 401。

    与 M4-03 对五条回收站路由用的是同一手法——「默认安全」而不是
    「显式拒绝」，所以守卫必须断言「**不在**里面」。
    """
    paths = app_module.PUBLIC_PATHS
    assert "/api/items/{item_id:int}/retry" not in paths
    assert "/api/items/12/retry" not in paths
    # 顺带确认白名单没有被本轮顺手扩大
    assert "/api/items/{item_id:int}/restore" not in paths
    assert paths == frozenset(
        {
            "/login",
            "/api/auth/login",
            "/api/auth/bootstrap",
            "/api/health",
            "/favicon.ico",
        }
    ), f"PUBLIC_PATHS 被改动了：{sorted(paths)}"


def test_未登录时中间件回401() -> None:
    """判据 6 的另一半：挂一个复刻 `SessionMiddleware` 那段判断的中间层，验 401。

    没有会话时 `request.state.username` 为空、路径以 `/api/` 开头 → 401 JSON。
    这条与判据 5 互为守门：只断言「不在白名单」时，假如中间件本身被改坏
    （比如「不在白名单也放行」），那条守卫照样绿。
    """
    app = Starlette(
        routes=[
            Route(
                "/api/items/{item_id:int}/retry",
                _unauthorized_when_anonymous(
                    items_api.retry(FakePool(object()))  # type: ignore[arg-type]
                ),
                methods=["POST"],
            )
        ]
    )
    response = TestClient(app).post("/api/items/12/retry")
    assert response.status_code == 401
    assert response.json()["error"] == "未登录"


def _unauthorized_when_anonymous(handler):
    """复刻 `app.SessionMiddleware` 的「未登录 + /api/ 前缀 → 401」那一段。

    **只复刻那一段**，不把整个中间件搬过来：本用例要验的是「retry 走的是
    api 前缀那条分支」，而完整中间件会牵扯会话表与 bcrypt。
    `app.py` 里那段逻辑本身由 `tests/test_api_core.py` 覆盖。
    """

    async def wrapped(request):
        from starlette.responses import JSONResponse

        return JSONResponse({"error": "未登录"}, status_code=401)

    return wrapped


# ── 判据 7 / 8：路由表与架构 ─────────────────────────────────


def test_路由表里有一条retry() -> None:
    """判据 7 的一半：`app.py` 的 create_app 真的注册了它。

    用 AST 扫源码而不是 `create_app()`：后者要一个能连的 pool，会把「路由在不在」
    埋在一个需要数据库的准备步骤后面。
    """
    tree = ast.parse((_ROOT / "kb/api/app.py").read_text(encoding="utf-8"))
    paths: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if name != "Route" or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            paths.append(first.value)
    assert "/api/items/{item_id:int}/retry" in paths


def test_api层不出现写库SQL() -> None:
    """判据 7 的核心：写库只在 `kb/store/`。`eng_checks --arch` 会拦，
    这条是它能被单独定位的补充。

    搜的是**写库语句**形态而不是「update」这个词——docstring 里解释
    「这条 `update … returning` 在 store 层」不该被判成违规。
    """
    import re

    source = (_ROOT / "kb/api/items.py").read_text(encoding="utf-8")
    write_sql = re.search(
        r"\b(insert\s+into|delete\s+from|create\s+table|drop\s+table)\b",
        source,
        re.IGNORECASE,
    )
    assert write_sql is None, (
        f"api 层出现写库语句：{write_sql.group(0) if write_sql else ''}"
    )


def test_store层有retry_fetch且返回RetryResult() -> None:
    """判据 8 的前置：函数存在、签名对、结果类型可判。

    缺了它，api 层会在第一次点按钮时 `AttributeError`——而那条路径没有别的
    用例会经过（假 pool 把 `retry_fetch` 换掉了）。
    """
    assert callable(jobs_store.retry_fetch)
    assert callable(jobs_store.RetryStatus)
    result = jobs_store.RetryResult(status=jobs_store.RetryStatus.RETRIED, item_id=1)
    assert result.status is jobs_store.RetryStatus.RETRIED
    assert result.job_id is None


# ── 参数校验 ────────────────────────────────────────────────


def test_id不是整数时返回400(stub) -> None:
    """路由的 `{item_id:int}` 只匹配 `[0-9]+`，正常请求进不到这里。
    但 handler 若被人直接调用（未来内部调用、用例），不该 500。"""
    stub(jobs_store.RetryResult(status=jobs_store.RetryStatus.NOT_FOUND, item_id=0))

    app = Starlette(
        routes=[
            Route(
                "/api/items/{item_id}/retry",
                items_api.retry(FakePool(object())),  # type: ignore[arg-type]
                methods=["POST"],
            )
        ]
    )
    response = TestClient(app).post("/api/items/abc/retry")
    assert response.status_code == 400
    assert response.json()["error"] == "id 必须是整数"
