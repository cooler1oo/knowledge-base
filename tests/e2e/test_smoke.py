"""自动生成：`python scripts/e2e_smoke.py` 写入，**请勿手改**。

主链五步：
1. GET /api/health 返回 200 且 dbOk 为真
2. POST /api/auth/login 返回 200 并下发 Cookie
3. POST /api/items 存一条文字条目，返回 id
4. GET /api/items/{id} 能取到刚存的那条
5. GET /api/items 列表里能看到它

`KB_E2E_BASE_URL` 没设时整组 skip：全量 `python -m pytest -q` 不该因为它变红，
也不该因为它变绿而假装「整台服务验过了」。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

import pytest

BASE_URL = os.environ.get("KB_E2E_BASE_URL", "").rstrip("/")
USER = os.environ.get("KB_E2E_USER", "")
PASSWORD = os.environ.get("KB_E2E_PASSWORD", "")

pytestmark = pytest.mark.skipif(
    not BASE_URL,
    reason="E2E：设置 KB_E2E_BASE_URL 指向一个已在跑的服务才会执行"
    "（见 scripts/e2e_smoke.py）",
)

#: 第 3 步存下的条目 id，第 4/5 步用。放模块级而不是 `pytest.item_id`：
#: 后者是往 pytest 自己的模块上挂属性，语义与命名都不该这么用。
_IDS: list[int] = []


class _Session:
    """最小 Cookie 容器：只记 `name=value`，够走登录 → 后续请求。"""

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}

    def _cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())

    def request(
        self, method: str, path: str, body: object = None
    ) -> tuple[int, object]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            BASE_URL + path,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Cookie": self._cookie_header(),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                self._absorb(response.headers.get_all("Set-Cookie") or [])
                raw = response.read().decode("utf-8", "replace")
                return response.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            self._absorb(exc.headers.get_all("Set-Cookie") or [])
            raw = exc.read().decode("utf-8", "replace")
            return exc.code, (json.loads(raw) if raw else {})

    def _absorb(self, headers: list[str]) -> None:
        for header in headers:
            pair = header.split(";", 1)[0]
            name, _, value = pair.partition("=")
            if name.strip():
                self.cookies[name.strip()] = value.strip()


@pytest.fixture(scope="module")
def session() -> _Session:
    """登录一次，后面几步共用（主链是「登录之后才看得见」）。"""
    client = _Session()
    if not USER or not PASSWORD:
        pytest.skip("E2E：设置 KB_E2E_USER / KB_E2E_PASSWORD 才会走登录链路")
    status, _body = client.request(
        "POST", "/api/auth/login", {"username": USER, "password": PASSWORD}
    )
    assert status == 200, f"登录失败：状态码 {status}"
    assert client.cookies, "登录成功但没下发 Cookie：会话建立不起来"
    return client


def test_1_服务在线(session: _Session) -> None:
    """第 1 步只要求「服务能应答且数据库通」。

    ## 为什么判 `dbOk` 而不是聚合的 `ok`

    `/api/health` 的 `ok` 是三项的与：`dbOk`（库）+ `meiliOk`（搜索）+ `workerOk`
    （抓取进程）。这条主链的五步**一次都不碰** Meilisearch 与 worker——它们分别
    影响「搜索能不能用」与「后台任务有没有人跑」，与「登录、存一条、列表看到」
    无关。

    判 `ok` 的后果是：在没有 Meili/worker 的环境里（本地库 + 本机起服务做冒烟，
    正是本脚本的用法）第 1 步必红，而后面四步其实全绿——信号是假的，红的是
    「这台机器没装全家桶」，不是「服务用不了」。真实部署（平板）三项都真，
    `ok` 自然为真；那种环境用 `--check` 另有一条整体健康断言兜着。
    """
    status, body = session.request("GET", "/api/health")
    assert status == 200
    assert isinstance(body, dict), body
    assert body.get("dbOk") is True, body


def test_2_登录成功(session: _Session) -> None:
    assert session.cookies, "没有 Cookie，后续请求都是未登录状态"


def test_3_存一条文字条目(session: _Session) -> None:
    status, body = session.request(
        "POST", "/api/items", {"text": "E2E 冒烟：这条是脚本写的，可以删"}
    )
    assert status in (200, 202), body
    assert isinstance(body, dict) and body.get("id"), body
    _IDS.append(int(str(body["id"])))


def test_4_详情能取到(session: _Session) -> None:
    if not _IDS:
        pytest.skip("上一步没拿到 id（存条目失败时只在 test_3 报错，这里不重复报）")
    item_id = _IDS[0]
    status, body = session.request("GET", f"/api/items/{item_id}")
    assert status == 200, body
    assert isinstance(body, dict) and body.get("id") == item_id, body


def test_5_列表里能看到它(session: _Session) -> None:
    status, body = session.request("GET", "/api/items?limit=20")
    assert status == 200
    assert isinstance(body, dict) and isinstance(body.get("items"), list)
    if not _IDS:
        pytest.skip("第 3 步没存成，这里没有可比对的 id")
    ids = [row.get("id") for row in body["items"] if isinstance(row, dict)]
    assert _IDS[0] in ids, "刚存的条目没出现在列表里"
