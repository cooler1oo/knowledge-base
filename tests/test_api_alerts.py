"""`GET /api/alerts`、health 两个新字段、首页横幅（E-23 T04）。

不连库、不起服务：`_FakePool` 与 `_FakeStore` 都是内存替身。
真机契约（401、登录后 200、limit 上限）由 curl 判据在平板上验。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.routing import Route

from kb.api import alerts as alerts_api
from kb.api import health, pages
from kb.api.app import PUBLIC_PATHS, AppConfig, create_app

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


# ── 假连接池 ──────────────────────────────────────────────────


class _ScriptConn:
    """按 `script` 顺序返回预置行；弹完返回空。"""

    def __init__(self, script: list[list[list[object]]] | None = None) -> None:
        self.seen: list[str] = []
        self.params: list[dict[str, object]] = []
        self._script = list(script or [])

    def run(self, sql: str, **params: object) -> list[list[object]]:
        self.seen.append(" ".join(sql.split()))
        self.params.append(params)
        return self._script.pop(0) if self._script else []


class _FakePool:
    def __init__(self, conn: _ScriptConn | None = None) -> None:
        self._conn = conn or _ScriptConn()

    def connection(self):  # type: ignore[no-untyped-def]
        pool = self

        class _Ctx:
            def __enter__(self) -> _ScriptConn:
                return pool._conn

            def __exit__(self, *exc: object) -> bool:
                return False

        return _Ctx()

    def close_all(self) -> None:
        return None


def _call(app, path: str, query: str = "", cookie: str | None = None):  # type: ignore[no-untyped-def]
    """直接投 ASGI scope，不经过 uvicorn。"""

    async def go():  # type: ignore[no-untyped-def]
        headers = [(b"cookie", cookie.encode())] if cookie else []
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": headers,
            "client": ("t", 1),
            "server": ("t", 80),
        }
        state = {"sent": False}

        async def receive():  # type: ignore[no-untyped-def]
            if state["sent"]:
                return {"type": "http.disconnect"}
            state["sent"] = True
            return {"type": "http.request", "body": b"", "more_body": False}

        out = {"status": 0, "body": b""}

        async def send(message):  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                out["status"] = message["status"]
            elif message["type"] == "http.response.body":
                out["body"] += message.get("body", b"")

        await app(scope, receive, send)
        return out

    return asyncio.run(go())


# ══ /api/alerts 的路由与鉴权 ═════════════════════════════════════


def test_api_alerts不在PUBLIC_PATHS里() -> None:
    """**默认安全**：不在白名单里即自动走会话中间件，未登录 401。

    为什么不放行：`message` 里写着「数据库连不上」「磁盘剩 12.4 GB」
    这类基础设施细节，未登录的人不该看到。
    """
    assert "/api/alerts" not in PUBLIC_PATHS


def test_路由里有api_alerts() -> None:
    app = create_app(_FakePool(), AppConfig("http://127.0.0.1:7700", Path(".")))
    paths = {
        r.path
        for r in app.routes
        if isinstance(r, Route)  # type: ignore[arg-type]
    }
    assert "/api/alerts" in paths


def test_未登录访问api_alerts返回401() -> None:
    """T04 判据 4 的单元版本。"""
    app = create_app(_FakePool(), AppConfig("http://127.0.0.1:7700", Path(".")))
    response = _call(app, "/api/alerts")
    assert response["status"] == 401


def test_health仍然不需要登录() -> None:
    """E-23 只加两个输出键，不改鉴权口径。**既有用例依赖这一条。**"""
    app = create_app(_FakePool(), AppConfig("http://127.0.0.1:7700", Path(".")))
    assert _call(app, "/api/health")["status"] == 200


# ══ handler 的参数校验（直接调 handler，绕过中间件）══════════════


def _handler(pool=None):  # type: ignore[no-untyped-def]
    return alerts_api.list_recent(pool or _FakePool())


def _request(query: str) -> object:
    """造一个只有 `query_params` 的最小 request 替身。"""

    class _Q(dict):  # type: ignore[type-arg]
        def get(self, key, default=None):  # type: ignore[no-untyped-def]
            return super().get(key, default)

    class _R:
        query_params = _Q()

    from urllib.parse import parse_qsl

    request = _R()
    request.query_params = _Q(parse_qsl(query))
    return request


def test_limit超过100返回400不夹到边界() -> None:
    """**与 `/api/items` 刻意不同。**

    「要 1000 条」要么是拼错参数、要么是在写脚本扫全表。夹到边界会让那个
    脚本静默地只拿到 100 条，然后在「上周三为什么没备份」的排查里得出
    错误结论。400 让调用方立刻知道自己的意图没有被满足。
    """
    response = asyncio.run(_handler()(_request("limit=1000")))  # type: ignore[arg-type]
    assert response.status_code == 400
    assert "100" in json.loads(response.body)["error"]


def test_limit非整数返回400() -> None:
    response = asyncio.run(_handler()(_request("limit=abc")))  # type: ignore[arg-type]
    assert response.status_code == 400


def test_limit为0返回400() -> None:
    response = asyncio.run(_handler()(_request("limit=0")))  # type: ignore[arg-type]
    assert response.status_code == 400


def test_before非正整数返回400() -> None:
    response = asyncio.run(_handler()(_request("before=-1")))  # type: ignore[arg-type]
    assert response.status_code == 400


def test_limit空串按未给处理() -> None:
    """`?limit=` 是浏览器表单的空字段，用户没有表达「要 0 条」的意思。"""
    pool = _FakePool(_ScriptConn([[]]))
    response = asyncio.run(_handler(pool)(_request("limit=")))  # type: ignore[arg-type]
    assert response.status_code == 200


def test_limit默认30() -> None:
    conn = _ScriptConn([[]])
    pool = _FakePool(conn)
    asyncio.run(_handler(pool)(_request("")))  # type: ignore[arg-type]
    assert conn.params[0]["limit"] == alerts_api.DEFAULT_LIMIT


# ══ handler 的响应形状 ══════════════════════════════════════════


def test_响应含items与nextBefore() -> None:
    """与 `/api/items` 同形，让前端一套翻页逻辑能用两处。"""
    rows = [
        [
            2,
            "meili_down",
            "warn",
            "搜索服务不可用",
            "{}",
            NOW,
            NOW,
            None,
            False,
        ]
    ]
    pool = _FakePool(_ScriptConn([rows]))
    response = asyncio.run(_handler(pool)(_request("limit=1")))  # type: ignore[arg-type]
    body = json.loads(response.body)
    assert set(body) == {"items", "nextBefore"}
    assert body["items"][0]["kind"] == "meili_down"
    assert body["nextBefore"] == 2, "满页时给游标"


def test_未满页时nextBefore为None() -> None:
    pool = _FakePool(_ScriptConn([[]]))
    response = asyncio.run(_handler(pool)(_request("limit=30")))  # type: ignore[arg-type]
    assert json.loads(response.body)["nextBefore"] is None


def test_库挂了返回503不是500() -> None:
    """503 是「依赖不可用」，500 是「本端点有 bug」。

    用户看到 503 会去看首页红条；看到 500 会以为告警功能坏了。
    """

    class _BrokenPool:
        def connection(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("库挂了")

    response = asyncio.run(_handler(_BrokenPool())(_request("")))  # type: ignore[arg-type]
    assert response.status_code == 503
    assert "RuntimeError" in json.loads(response.body)["error"]


# ══ health 的两个新字段（T04 判据 3、10）═════════════════════════


def _health_pool(heartbeat: str | None = None, alerts_rows=None):  # type: ignore[no-untyped-def]
    """一个 pool：`select 1` 成功、settings 给心跳、alerts 给摘要行。"""

    class _Conn:
        def run(self, sql: str, **params: object):  # type: ignore[no-untyped-def]
            low = sql.lower()
            if "select 1" in low:
                return [[1]]
            if "from settings" in low:
                return [[json.dumps(heartbeat)]] if heartbeat else []
            if "count(*)" in low and "alerts" in low:
                return [alerts_rows or [0, None]]
            return []

    class _P:
        def connection(self):  # type: ignore[no-untyped-def]
            conn = _Conn()

            class _Ctx:
                def __enter__(self) -> _Conn:
                    return conn

                def __exit__(self, *exc: object) -> bool:
                    return False

            return _Ctx()

    return _P()


def test_health多出alertsOpen与alertsWorst两个键(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(health, "meili_ok", lambda *_a, **_k: True)
    report = health.check(
        _health_pool(alerts_rows=[1, "warn"]), "http://127.0.0.1:7700", tmp_path
    )
    assert report["alertsOpen"] == 1
    assert report["alertsWorst"] == "warn"


def test_health全绿时alertsOpen为0且alertsWorst为None(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(health, "meili_ok", lambda *_a, **_k: True)
    report = health.check(_health_pool(), "http://127.0.0.1:7700", tmp_path)
    assert report["alertsOpen"] == 0
    assert report["alertsWorst"] is None


def test_health的ok语义不变_有告警也不影响ok(monkeypatch, tmp_path) -> None:
    """**设计 §8 共享知识第 11 条：`ok` 仍是 `dbOk and meiliOk`。**

    把「有未恢复告警」塞进 `ok` 会让「网页能打开但有一条 meili 警告」变成
    整体红——那是把「可用性」与「有告警」两件事混成一件，
    而 `pages.home_page` 与既有用例都依赖 `ok` 的现状。
    """
    monkeypatch.setattr(health, "meili_ok", lambda *_a, **_k: True)
    report = health.check(
        _health_pool(
            heartbeat=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
            alerts_rows=[3, "crit"],
        ),
        "http://127.0.0.1:7700",
        tmp_path,
    )
    assert report["alertsOpen"] == 3
    assert report["ok"] is True, "有告警不等于整体不可用"
    assert report["dbOk"] is True
    assert report["meiliOk"] is True


def test_health库挂了时alerts摘要退回0和None不抛(monkeypatch, tmp_path) -> None:
    """`/api/health` 是 `PUBLIC_PATHS` 里唯一的 API（无需登录）。
    它挂了会让「网页能打开但里面全是 500」变成新的故障模式。

    库挂这件事本身已经由 `dbOk: false` 如实反映，摘要只需要不添乱。
    """

    class _BrokenPool:
        def connection(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("库挂了")

    monkeypatch.setattr(health, "meili_ok", lambda *_a, **_k: True)
    report = health.check(_BrokenPool(), "http://127.0.0.1:7700", tmp_path)
    assert report["alertsOpen"] == 0
    assert report["alertsWorst"] is None
    assert report["dbOk"] is False
    assert report["ok"] is False


# ══ 首页红色横幅（T04 判据 9）══════════════════════════════════


def test_横幅_有未恢复告警时渲染红条() -> None:
    """**无渠道降级方案唯一对人可见的入口。**

    非技术用户不会去 `curl` 一个接口。所以红条必须在首页，
    而且类名 `kb-alert-banner` 被判据 9 的 `grep -c` 依赖。
    """
    html_text = pages.home_page(
        "u",
        {
            "ok": True,
            "dbOk": True,
            "meiliOk": True,
            "workerOk": False,
            "diskFreeGb": 12.4,
            "workerHeartbeatAt": None,
            "alertsOpen": 2,
            "alertsWorst": "crit",
        },
    )
    assert 'class="kb-alert-banner"' in html_text
    assert "2 条未恢复的告警" in html_text
    assert "严重" in html_text, "crit 必须映射成中文：用户非技术背景"


def test_横幅_没有未恢复告警时不渲染() -> None:
    html_text = pages.home_page(
        "u", {"ok": True, "dbOk": True, "meiliOk": True, "alertsOpen": 0}
    )
    # 样式表里始终有 `.kb-alert-banner` 这条规则，所以断言要针对**元素**：
    # `grep -c kb-alert-banner` 这个判据（T04 判据 9）本身分不清
    # 「有规则」与「有元素」，这里比它更严。
    assert 'class="kb-alert-banner"' not in html_text


def test_横幅_在h1之前() -> None:
    """横幅是这一页最重要的信息，用户不必滚动就看到。
    放进 `<details>` 折叠区等于没有。
    """
    html_text = pages.home_page("u", {"alertsOpen": 1, "alertsWorst": "warn"})
    assert html_text.index('class="kb-alert-banner"') < html_text.index("<h1>")


def test_横幅_内容被HTML转义() -> None:
    """`alertsWorst` 来自数据库；被人手改成 `<script>` 时不该注入。"""
    out = pages.alert_banner({"alertsOpen": 1, "alertsWorst": "<script>x</script>"})
    assert "<script>x" not in out
    assert "&lt;script&gt;" in out


def test_横幅_公开函数存在() -> None:
    """`alert_banner` 是 T04 判据 9 的渲染入口，单独可测比只测
    `home_page` 的字符串包含更精确。
    """
    assert callable(pages.alert_banner)


def test_首页健康表里含两个新字段() -> None:
    """与 `/api/health` 的字段同名，方便对照。"""
    html_text = pages.home_page(
        "u", {"alertsOpen": 1, "alertsWorst": "warn", "ok": True}
    )
    assert "未恢复告警" in html_text
    assert "最严重级别" in html_text


# ══ 装配：告警节拍不阻止 api 起来 ════════════════════════════════


def test_KB_ALERT_ENABLED为0时不启动节拍(monkeypatch) -> None:
    """临时检修时不想被邮件打扰。"""
    import kb.api.app as app_mod

    monkeypatch.setenv("KB_ALERT_ENABLED", "0")
    started: list[int] = []
    monkeypatch.setattr(
        app_mod.alert_loop_mod, "alert_loop", lambda *a, **k: started.append(1)
    )

    result = app_mod._start_alert_loop(  # noqa: SLF001
        _FakePool(),
        AppConfig("http://127.0.0.1:7700", Path(".")),
        __import__("threading").Event(),
    )
    assert result is None
    assert started == []


def test_无SMTP配置时仍然启动节拍_用NullNotifier(monkeypatch) -> None:
    """**降级是主路径之一，不是异常分支。**

    `smtp_config()` 返回 `None` 时仍要启动线程——告警照样落库、进日志、
    在首页亮红条。若这里返回 `None` 不启动，「没配渠道 = 不告警」，
    功能等于不存在。
    """
    import threading

    import kb.api.app as app_mod

    monkeypatch.delenv("KB_ALERT_ENABLED", raising=False)
    for name in (
        "KB_ALERT_SMTP_HOST",
        "KB_ALERT_SMTP_USER",
        "KB_ALERT_SMTP_TO",
        "KB_ALERT_SMTP_PASS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", "/tmp/never-written-alerts-state.json")

    captured: list[object] = []

    def _fake_loop(store, probes, notifier, stop):  # type: ignore[no-untyped-def]
        captured.append(notifier)

    monkeypatch.setattr(app_mod.alert_loop_mod, "alert_loop", _fake_loop)
    thread = app_mod._start_alert_loop(  # noqa: SLF001
        _FakePool(),
        AppConfig("http://127.0.0.1:7700", Path(".")),
        threading.Event(),
    )
    assert thread is not None
    thread.join(timeout=2.0)
    import kb.alerts.notify as notify_mod

    assert len(captured) == 1
    assert isinstance(captured[0], notify_mod.NullNotifier)


def test_装配失败时返回None不抛(monkeypatch) -> None:
    """告警是附加能力，它坏掉不该让用户连网页都打不开。"""
    import threading

    import kb.api.app as app_mod

    monkeypatch.delenv("KB_ALERT_ENABLED", raising=False)

    def _boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise RuntimeError("装配炸了")

    monkeypatch.setattr(app_mod.alert_notify, "build_notifier", _boom)
    result = app_mod._start_alert_loop(  # noqa: SLF001
        _FakePool(),
        AppConfig("http://127.0.0.1:7700", Path(".")),
        threading.Event(),
    )
    assert result is None


def test_PooledAlertStore把pool转给store(monkeypatch) -> None:
    """适配器住 api 层的原因：`kb/alerts/` 不得 import `kb.store`，
    而写 `alerts` 表只能经 `kb/store/alerts.py`。"""
    import kb.api.app as app_mod
    from kb.store import alerts as store_mod

    calls: list[tuple[str, dict[str, object]]] = []

    def _record(conn, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(("record", kwargs))
        return 7

    monkeypatch.setattr(store_mod, "record", _record)
    adapter = app_mod.PooledAlertStore(_FakePool())
    new_id = adapter.record(
        kind="meili_down",
        level="warn",
        message="x",
        detail={},
        first_seen_at=NOW,
        notified=False,
    )
    assert new_id == 7
    assert calls[0][1]["kind"] == "meili_down"


def test_PooledAlertStore不吞异常(monkeypatch) -> None:
    """失败要往上抛给 `_record_one` 处理——它决定「落库失败时这一轮还能
    做什么」（继续发信、继续写状态文件）。在这里吞掉会让那个决策点消失，
    而 `db_down` 正是需要它的时候。
    """
    import kb.api.app as app_mod
    from kb.store import alerts as store_mod

    def _boom(conn, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("库挂了")

    monkeypatch.setattr(store_mod, "resolve", _boom)
    adapter = app_mod.PooledAlertStore(_FakePool())
    with pytest.raises(RuntimeError):
        adapter.resolve(kind="meili_down", at=NOW)
