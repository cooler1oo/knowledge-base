"""Starlette 应用：路由 + 鉴权中间件 + 告警节拍线程装配（E-23 T04）。

已实现（§8.1 端点表的 1/2/3/4/5/6/28/31 号）：bootstrap / login / logout /
items 三个 / health / alerts，加登录页与首页两个页面。
其余端点在后续轮次，这里不占位、不留 `pass`——没实现的路径就该 404。

鉴权口径：除了白名单，一律要求有效 Cookie 会话。
`/api/*` 未登录返回 401 JSON，页面路径未登录 303 跳登录页。

## 告警节拍为什么装在 api 而不是 worker

「worker 挂了」这条告警必须由 worker 之外的进程发现——检查者和被检查者是
同一进程时，那条告警永远报不出来。api 是唯一不需要被自己监控的进程：
它挂了的表观是「网页打不开」，比任何推送都直接（设计 §1.5）。
装配细节见 `_start_alert_loop`。
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from kb.store import accounts
from kb.store import alerts as alerts_store
from kb.store import items as items_store
from kb.store.db import Pool

from ..alerts import checks as alert_checks
from ..alerts import config as alert_config
from ..alerts import loop as alert_loop_mod
from ..alerts import notify as alert_notify
from ..backup import state as backup_state
from ..media import persist as media_persist
from . import ai as ai_api
from . import alerts as alerts_api
from . import auth, health, pages
from . import items as items_api
from . import media as media_api
from . import search as search_api
from . import snapshot as snapshot_api
from . import trash as trash_api
from . import upload as upload_api

PUBLIC_PATHS = frozenset(
    {"/login", "/api/auth/login", "/api/auth/bootstrap", "/api/health", "/favicon.ico"}
)

MIN_PASSWORD_LEN = 8
MAX_USERNAME_LEN = 64


class AppConfig:
    def __init__(
        self,
        meili_url: str,
        media_root: Path,
        cookie_secure: bool = False,
        meili_key: str = "",
    ) -> None:
        self.meili_url = meili_url
        self.media_root = media_root
        self.cookie_secure = cookie_secure
        # 检索密钥与 worker 读同一个环境变量名（设计 §10「环境变量」）。
        # 传给 `/api/search` 的 handler 而不是留在全局：搜索路径要带
        # `Authorization` 头，而 `/api/health` 的探针不需要（它只读 /health）。
        self.meili_key = meili_key

    @classmethod
    def from_env(cls) -> AppConfig:
        return cls(
            meili_url=os.environ.get("KB_MEILI_URL", "http://127.0.0.1:7700"),
            media_root=Path(
                os.environ.get("KB_MEDIA_ROOT", str(Path.home() / "media"))
            ),
            # 本机 http://127.0.0.1 调试时带 Secure 的 Cookie 不会被回传，故默认关
            cookie_secure=os.environ.get("KB_COOKIE_SECURE", "").lower()
            in {"1", "true", "yes"},
            meili_key=os.environ.get("KB_MEILI_KEY", ""),
        )


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _json_body(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 启动清理/登录页/会话查找按降级处理，见各分支注释
        raise ValueError("请求体必须是 JSON")
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return payload


def _validate_credentials(payload: dict) -> tuple[str, str]:
    username = payload.get("username")
    password = payload.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        raise ValueError("username 与 password 都必须是字符串")
    username = username.strip()
    if not username or len(username) > MAX_USERNAME_LEN:
        raise ValueError(f"账号长度需在 1–{MAX_USERNAME_LEN} 之间")
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 位")
    if auth.password_too_long(password):
        raise ValueError(f"密码超过 {auth.MAX_PASSWORD_BYTES} 字节")
    return username, password


log = logging.getLogger(__name__)

#: 备份状态文件。与 `kb/backup/config.py::state_file_default()` 同一默认值；
#: 这里不 import 那个函数是为了让「告警能不能装配」不依赖 `kb.backup.config`
#: 的导入成功（它 import 了 `kb.media.config`，链路更长）。
_BACKUP_STATE_FILE = "/backups/.backup-state.json"


class PooledAlertStore:
    """`kb.alerts.loop.AlertStore` 的 PG 实现：每条语句借一次池连接。

    ## 为什么放在 api 层而不是 `kb/alerts/`

    `layer_rules.toml` 把 `kb/alerts/` 登记为「不得 import `kb.store`」，
    而写 `alerts` 表只能经 `kb/store/alerts.py`。两条规定合起来的结果就是：
    **适配器必须住在这两层之外**，api 层是唯一既允许拿 `Pool` 又允许调
    `alerts_store` 的地方（`write_sql_allowed_prefixes` 管的是 SQL 字面量，
    `import_deny` 管的是 import，两者都满足）。

    ## 每条语句一次 `with pool.connection()`

    不持有长连接：节拍线程 5 分钟才动一次，持有一条连接等于白占池里的位置，
    而 `Pool` 只有 5 条。每条语句借还的代价是一次 `queue.get_nowait`，
    可以忽略。

    ## 不在这里 try/except

    失败要往上抛给 `kb.alerts.loop._record_one` / `_resolve_one` 处理——
    它们决定了「落库失败时这一轮还能做什么」（继续发信、继续写状态文件）。
    在这里吞掉会让那个决策点消失，而 `db_down` 正是需要它的时候。
    """

    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    def record(
        self,
        *,
        kind: str,
        level: str,
        message: str,
        detail: dict[str, object],
        first_seen_at: datetime,
        notified: bool,
    ) -> int:
        with self._pool.connection() as conn:
            return alerts_store.record(
                conn,
                kind=kind,
                level=level,
                message=message,
                detail=detail,
                first_seen_at=first_seen_at,
                notified=notified,
            )

    def mark_notified(self, *, alert_id: int) -> int:
        with self._pool.connection() as conn:
            return alerts_store.mark_notified(conn, alert_id=alert_id)

    def resolve(self, *, kind: str, at: datetime) -> int:
        with self._pool.connection() as conn:
            return alerts_store.resolve(conn, kind=kind, at=at)


def _build_probes(pool: Pool, cfg: AppConfig) -> alert_checks.Probes:
    """把外部能力绑成 `Probes`。**`kb/alerts/` 因此不需要 import `kb.store`**。

    三个探针的取舍：

    - `db_ok` / `worker_heartbeat_at`：直接复用 `health` 的同名函数。两处口径
      必须一致，抄一份的话「网页说活着、告警说死了」只是时间问题。
    - `disk_free_gb`：传 `cfg.media_root`。媒体目录是磁盘增长的主要来源，
      量它的分区才有意义（`health.disk_free_gb` 会对不存在的路径往上找祖先）。
    - `backup_state`：读 E-24 的状态文件并**投影成窄结构**
      `BackupSnapshot`。不复用 `BackupState` 的理由写在 `checks.py`：它带
      `attempts_date` 等调度专用字段，告警层不该依赖它们。

    `backup_state` 读不到文件时由 `kb.backup.state.load_state` 退回空状态
    （`consecutive_failures=0`、`last_success=None`），于是
    `backup_failed` 不报、`backup_stale` 报 crit——「从未成功备份过」
    正是「状态文件不见了」的正确解读。
    """
    backup_state_path = Path(
        os.environ.get("KB_BACKUP_STATE_FILE", "").strip() or _BACKUP_STATE_FILE
    )

    def _snapshot() -> alert_checks.BackupSnapshot:
        raw = backup_state.load_state(backup_state_path)
        return alert_checks.BackupSnapshot(
            last_success=raw.success_at(),
            consecutive_failures=raw.consecutive_failures,
            last_error=raw.last_error,
            last_snapshot=raw.last_snapshot,
        )

    return alert_checks.Probes(
        db_ok=lambda: health.db_ok(pool),
        meili_ok=lambda: health.meili_ok(cfg.meili_url),
        disk_free_gb=lambda: health.disk_free_gb(cfg.media_root),
        worker_heartbeat_at=lambda: health.worker_heartbeat_at(pool),
        backup_state=_snapshot,
        now=lambda: datetime.now(timezone.utc),
    )


def _start_alert_loop(
    pool: Pool, cfg: AppConfig, stop: threading.Event
) -> threading.Thread | None:
    """按配置启动告警节拍线程，返回线程（未启用时 `None`）。

    ## 三层「不阻止 api 起来」

    1. `KB_ALERT_ENABLED=0` → 不启动（临时检修时不想被邮件打扰）。
    2. `smtp_config()` 返回 `None` → 仍然启动，`NullNotifier` 顶上。
       **这是主路径之一，不是异常分支**：没有渠道时告警照样落库、进日志、
       在首页亮红条（设计 §1.3）。
    3. 装配本身抛异常 → 记 ERROR 并继续起服务。告警是附加能力，
       它坏掉不该让用户连网页都打不开。

    `daemon=True`：api 退出时线程跟着走，不需要一个「等线程结束」的握手。
    硬停一个正在 `stop.wait()` 的线程是安全的——`wait` 是唯一的阻塞点，
    而 `run_once` 的每一步都已 try/except 兜底。
    """
    if not alert_config.alert_enabled():
        log.info("告警节拍未启动：KB_ALERT_ENABLED=0")
        return None
    try:
        notifier = alert_notify.build_notifier(alert_config.smtp_config())
        probes = _build_probes(pool, cfg)
        thread = threading.Thread(
            target=alert_loop_mod.alert_loop,
            args=(PooledAlertStore(pool), probes, notifier, stop),
            name="kb-alert-loop",
            daemon=True,
        )
        thread.start()
        if alert_notify.is_null(notifier):
            log.info(
                "告警节拍已启动（降级模式：未配置 SMTP，"
                "告警仍写库 + 日志 + 首页红条 + GET /api/alerts）"
            )
        return thread
    except Exception:  # noqa: BLE001 告警装配失败不该阻止 api 提供网页
        log.exception("告警节拍装配失败，api 继续运行（告警功能不可用）")
        return None


def create_app(pool: Pool, config: AppConfig | None = None) -> Starlette:
    cfg = config or AppConfig.from_env()

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        # 启动时清一次过期会话：单用户不会有回收压力，顺手做掉
        try:
            with pool.connection() as conn:
                accounts.purge_expired(conn)
        except Exception:  # noqa: BLE001 启动清理/登录页/会话查找按降级处理，见各分支注释
            pass  # 库还没就绪时不该阻止服务起来，健康检查会如实反映
        # 清 `.incoming/` 里上次被 kill 时留下的 `.part`：它们与正式文件同目录，
        # `stats()` 看不到，会悄悄吃掉磁盘。清理失败不阻止服务起来。
        try:
            media_persist.clean_incoming(cfg.media_root)
        except Exception:  # noqa: BLE001 启动清理失败不影响服务可用性
            pass
        # 告警节拍（E-23）。**在 lifespan 启动而不是模块顶层**：模块顶层启动时
        # 测试里每一次 `create_app` 都会起一个线程，跑到用例结束后还在
        # `stop.wait()`，而 `pool` 已经被 `close_all()` 关掉——那些线程会在下一次
        # tick 上抛「连接已关闭」，测试输出里全是噪声。
        alert_stop = threading.Event()
        _start_alert_loop(pool, cfg, alert_stop)
        yield
        # 先让节拍停下再关池：反过来的话那一轮 tick 可能正在 `pool.connection()`。
        alert_stop.set()
        pool.close_all()

    async def login_page(request: Request) -> Response:
        if getattr(request.state, "username", None):
            return RedirectResponse("/", status_code=303)
        try:
            with pool.connection() as conn:
                needs_bootstrap = accounts.count_users(conn) == 0
        except Exception:  # noqa: BLE001 启动清理/登录页/会话查找按降级处理，见各分支注释
            # 库暂时不可用时仍要能打开登录页，让用户看到界面而不是 500
            needs_bootstrap = False
        return HTMLResponse(pages.login_page(bootstrap=needs_bootstrap))

    async def home(request: Request) -> Response:
        username = getattr(request.state, "username", "")
        report = health.check(pool, cfg.meili_url, cfg.media_root)
        try:
            with pool.connection() as conn:
                recent = items_store.list_items(conn, limit=20, before_id=None)
        except Exception:  # noqa: BLE001 库没起来时页面仍要能打开，问题由健康检查如实反映
            recent = []
        return HTMLResponse(pages.home_page(username, report, recent))

    async def api_health(_request: Request) -> Response:
        return JSONResponse(health.check(pool, cfg.meili_url, cfg.media_root))

    async def api_bootstrap(request: Request) -> Response:
        try:
            payload = await _json_body(request)
            username, password = _validate_credentials(payload)
        except ValueError as exc:
            return _error(str(exc))
        with pool.connection() as conn:
            if accounts.count_users(conn) > 0:
                return _error("已有账号，bootstrap 已永久关闭", 410)
            accounts.create_user(conn, username, auth.hash_password(password))
        return JSONResponse({"ok": True, "username": username}, status_code=201)

    async def api_login(request: Request) -> Response:
        try:
            payload = await _json_body(request)
            username, password = _validate_credentials(payload)
        except ValueError as exc:
            return _error(str(exc))
        with pool.connection() as conn:
            user = accounts.find_user(conn, username)
            # 账号不存在也走一次哈希比对，避免用响应时间探测账号是否存在
            stored = user[2] if user else auth.hash_password("不存在的账号占位")
            if not auth.verify_password(password, stored) or user is None:
                return _error("账号或密码不对", 401)
            raw, hashed = auth.new_session_token()
            accounts.create_session(conn, hashed)
        response = JSONResponse({"ok": True, "username": user[1]})
        response.headers["Set-Cookie"] = auth.build_set_cookie(raw, cfg.cookie_secure)
        return response

    async def api_logout(request: Request) -> Response:
        raw = auth.token_from_cookie_header(request.headers.get("cookie"))
        if raw:
            with pool.connection() as conn:
                accounts.delete_session(conn, auth.hash_token(raw))
        response = JSONResponse({"ok": True})
        response.headers["Set-Cookie"] = auth.build_clear_cookie(cfg.cookie_secure)
        return response

    class SessionMiddleware(BaseHTTPMiddleware):
        async def dispatch(
            self, request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            request.state.username = None
            if request.url.path in PUBLIC_PATHS:
                return await call_next(request)
            raw = auth.token_from_cookie_header(request.headers.get("cookie"))
            if raw:
                try:
                    with pool.connection() as conn:
                        session = accounts.find_session(conn, auth.hash_token(raw))
                        if session:
                            accounts.touch_session(conn, session[0], session[1])
                            request.state.username = accounts.first_username(conn)
                except Exception:  # noqa: BLE001 启动清理/登录页/会话查找按降级处理，见各分支注释
                    pass  # 库出问题时按未登录处理，由健康检查暴露
            if request.state.username:
                return await call_next(request)
            if request.url.path.startswith("/api/"):
                return _error("未登录", 401)
            return RedirectResponse("/login", status_code=303)

    routes = [
        Route("/", home),
        Route("/login", login_page),
        Route("/api/health", api_health),
        # 告警历史（E-23）。**刻意不加入 PUBLIC_PATHS**：`message` 里写着
        # 「数据库连不上」「磁盘剩 12.4 GB」这类基础设施细节，未登录不该看到。
        # 不在白名单里即自动走会话中间件，未登录 401（T04 判据 4）。
        Route("/api/alerts", alerts_api.list_recent(pool)),
        # AI 用量（D15/D18）。**刻意不加入 PUBLIC_PATHS**：不在白名单里即自动
        # 走会话中间件，未登录返回 401 而不是 200 空对象——用量属敏感信息。
        Route("/api/ai/usage", ai_api.usage(pool)),
        Route("/api/items", items_api.create_or_list(pool), methods=["POST", "GET"]),
        Route("/api/items/{item_id:int}", items_api.detail(pool)),
        # M3-08 T04：修正类型并记住。**PATCH 单独注册一条路由**而不是给
        # detail 那条加 methods：`detail` 是纯读、不读 body，把写混进去
        # 会让「GET 与 PATCH 的行为差异」藏在一个 handler 的两个分支里。
        # 本轮只支持改 kind（完整编辑界面留给 M5-07）。
        Route(
            "/api/items/{item_id:int}",
            items_api.edit(pool),
            methods=["PATCH"],
        ),
        # ── 回收站（M4-03）─────────────────────────────────
        #
        # 五条路由、四条不同路径。**同一路径的 GET 与 DELETE 各写一条**
        # 而不是 `methods=["GET","DELETE"]`：与上面 PATCH 那条同一个理由——
        # `list_trash` 与 `purge_all` 是两个完全不同的动作，塞进一个 handler
        # 会让「一次误发的 DELETE 走了读分支」这种事故无法从代码结构上看出来。
        #
        # `/api/items/{item_id:int}` 与既有 detail / edit 三条 Route 并存：
        # Starlette 的 `:int` 只匹配 `[0-9]+`，`/api/items/12/restore` 不会被
        # 它吃掉；三条同路径不同方法由 Starlette 合成 405。
        #
        # **五条都不进 `PUBLIC_PATHS`**：回收站里躺着已删内容的标题，
        # 未登录不该看到（设计 §3.6）。
        Route("/api/trash", trash_api.list_trash(pool), methods=["GET"]),
        Route("/api/trash", trash_api.purge_all(pool), methods=["DELETE"]),
        Route(
            "/api/items/{item_id:int}",
            trash_api.soft_delete(pool),
            methods=["DELETE"],
        ),
        Route(
            "/api/items/{item_id:int}/restore",
            trash_api.restore(pool),
            methods=["POST"],
        ),
        Route(
            "/api/items/{item_id:int}/purge",
            trash_api.purge_one(pool),
            methods=["DELETE"],
        ),
        # ── 手动重试抓取（M2-10 T04）────────────────────────
        #
        # **不加进 `PUBLIC_PATHS`**：这是写入口，与其余全部写端点同一口径。
        # 不在白名单里即自动走 `SessionMiddleware`，未登录 401。
        #
        # `{item_id:int}` 的正则是 `[0-9]+`，`/api/items/12/retry` 不会被
        # `/api/items/{item_id:int}` 吃掉——与 `restore` / `purge` 同一条机制
        # （M4-03 记着这个坑）。
        Route(
            "/api/items/{item_id:int}/retry",
            items_api.retry(pool),
            methods=["POST"],
        ),
        # ── 整页快照下载（M2-08 T04）────────────────────────
        #
        # **不加进 `PUBLIC_PATHS`**：快照是这条内容的原件，未登录不该拿到。
        # 不在白名单里即自动走 `SessionMiddleware`，未登录 401 JSON。
        #
        # `{item_id:int}` 的正则是 `[0-9]+`，`/api/items/12/snapshot` 不会被
        # `/api/items/{item_id:int}` 吃掉——与 `restore` / `purge` / `retry`
        # 同一条机制（M4-03 记着这个坑）。
        #
        # 端点自己派生 `.html` 文件名并强制下载（`kb/api/snapshot.py`）；
        # 磁盘上那个文件是 gzip、库里 mime 是 `application/octet-stream`，
        # 两者都不直接暴露给用户。
        Route(
            "/api/items/{item_id:int}/snapshot",
            snapshot_api.download(pool, cfg.media_root),
        ),
        # 检索（E-18 / E-20 / M6-01…M6-03、M6-05）。
        # **刻意不加入 PUBLIC_PATHS**：搜索会返回库里的标题、摘要与标签，
        # 未登录请求不该看到这些内容——不在白名单里即自动走会话中间件，401。
        #
        # `meili_url` / `meili_key` 从 `cfg` 传进去，不让 handler 自己读环境变量：
        # 那样 `AppConfig.from_env` 会变成「读了一份但没人用」，
        # 「部署时没配 KB_MEILI_KEY」就只能在真机上以 401 的形式暴露
        # （2026-11-28 真机踩过：api 进程没有 key，搜索全部降级成 fallback）。
        Route(
            "/api/search",
            search_api.search(pool, meili_url=cfg.meili_url, meili_key=cfg.meili_key),
        ),
        # 媒体读取（M2-03 / M7-01）。**路由必须写 `{key:path}`**：`storage_key`
        # 按定义带一个 `/`（`ab/cdef….jpg`），写成 `{key}` 的正则是
        # `^/api/media/(?P<key>[^/]+)$`，永远匹配不上——现象是「所有媒体都 404」，
        # 容易误判成数据库没数据（Starlette 1.10.0 实测）。
        # **刻意不加入 PUBLIC_PATHS**：同源 `<img>` 会自动带 Cookie，未登录 401。
        Route("/api/media/{key:path}", media_api.file_response(pool, cfg.media_root)),
        # 图片上传（M1-03）。**必须排在 `/api/items` 之后、`{item_id:int}` 之前
        # 都能匹配**——`upload` 不是整数，`{item_id:int}` 的正则 `[0-9]+` 吃不掉它，
        # 三条同前缀路由不会互相遮蔽（与 `/api/items/{id}/restore` 同一机制）。
        #
        # **刻意不加入 `PUBLIC_PATHS`**：加了等于把写入口暴露给未登录请求。
        # 不在白名单里即自动走 `SessionMiddleware`，未登录 401 JSON——
        # 这与 `/api/media/{key}` 同一个机制，不需要写任何新代码。
        #
        # 编码器从 `media_persist.production_encoder()` 注入，不让 handler 自己
        # import Pillow：与 `production_stage()` 同一口径，真实实现只装配一处。
        Route(
            "/api/items/upload",
            upload_api.upload(pool, cfg.media_root, media_persist.production_encoder()),
            methods=["POST"],
        ),
        Route("/api/auth/bootstrap", api_bootstrap, methods=["POST"]),
        Route("/api/auth/login", api_login, methods=["POST"]),
        Route("/api/auth/logout", api_logout, methods=["POST"]),
    ]
    return Starlette(
        routes=routes, middleware=[Middleware(SessionMiddleware)], lifespan=lifespan
    )
