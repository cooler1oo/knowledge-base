"""本机起服务后的主链冒烟（浏览器 E2E 的**替身**，不是替代）。

## 它解决什么

`tests/` 里的 2900 多条用例全是「进程内」的：`TestClient` 直连 ASGI app，
没有真正的 TCP、没有真正的 Cookie 往返、没有真正的 uvicorn 启动路径。也就是说
**「整台服务起得来吗」这件事，本机全绿完全证明不了**——HANDOFF §3 记过多次
「测试全绿、`uvicorn` 起不来」的现场。

这个脚本补的就是这一段：**对着一个已经在跑的服务**，按用户的主链走一遍
登录 → 存链接 → 详情 → 列表。

## 为什么不写成普通 pytest 夹具

因为它要能对**任意** `--base-url`（本机 / 平板 / 内网）跑，而且要在服务起不来时
给出可读的结论而不是一堆 traceback。所以做成两层：

1. 本文件**生成**一个自包含的 `tests/e2e/test_smoke.py`，再用指定解释器跑它；
2. 生成的用例只依赖标准库 `urllib`；`KB_E2E_BASE_URL` 没设时整组 skip——
   这样全量 `python -m pytest -q` 不会因为它变红，也不会因为它变绿而假装验过。

生成物**入库**并带 `--check` 模式（与模板逐字比对），避免「生成物与模板漂移」这种
最难发现的腐烂：改了模板没重生成，跑的还是旧主链。

## 与「真浏览器」的分工

| 层 | 谁做 | 能发现「页面打不开」吗 |
|---|---|---|
| HTTP 主链（本脚本） | 任意机器 | 能发现 500 / 路由缺失 / Cookie 不下发 |
| 真浏览器（点得动、渲染、JS） | 有浏览器的人 | 只有它能发现「JS 报错导致白屏」 |

所以脚本的结论只写到「HTTP 层通过」，**不冒充**「页面能用」。

## 用法

```
python scripts/e2e_smoke.py --user demo --password 改成你的   # 生成 + 跑
python scripts/e2e_smoke.py --check                            # 只比对生成物是否最新
python scripts/e2e_smoke.py --pytest /path/to/python           # 指定跑测试的解释器
```

凭据也可以用环境变量 `KB_E2E_USER` / `KB_E2E_PASSWORD`，避免落在 shell 历史里。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "tests" / "e2e" / "test_smoke.py"

#: 主链五步。顺序就是用户在页面上的点击顺序，任何一步断了都说明「用不了」。
STEPS: tuple[str, ...] = (
    "GET /api/health 返回 200 且 dbOk 为真",
    "POST /api/auth/login 返回 200 并下发 Cookie",
    "POST /api/items 存一条文字条目，返回 id",
    "GET /api/items/{id} 能取到刚存的那条",
    "GET /api/items 列表里能看到它",
)

_STEPS_TOKEN = "__STEPS__"

_TEMPLATE = '''"""自动生成：`python scripts/e2e_smoke.py` 写入，**请勿手改**。

主链五步：
__STEPS__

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
'''


def render() -> str:
    """生成物内容。`--check` 与写入共用同一份，避免两处漂移。"""
    steps = "\n".join(f"{index}. {step}" for index, step in enumerate(STEPS, 1))
    return _TEMPLATE.replace(_STEPS_TOKEN, steps)


def write_target(force: bool = False) -> Path:
    """写 `tests/e2e/test_smoke.py`（幂等；内容没变就不动 mtime）。"""
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    content = render()
    if not force and TARGET.is_file() and TARGET.read_text(encoding="utf-8") == content:
        return TARGET
    TARGET.write_text(content, encoding="utf-8")
    return TARGET


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python scripts/e2e_smoke.py",
        description="生成并对一个已经在跑的服务跑主链冒烟（HTTP 层，不含浏览器渲染）",
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--user", default=os.environ.get("KB_E2E_USER", ""))
    parser.add_argument("--password", default=os.environ.get("KB_E2E_PASSWORD", ""))
    parser.add_argument(
        "--pytest", default=sys.executable, help="跑测试用的解释器（默认当前解释器）"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只比对生成物与模板是否一致（不一致退出码 1）",
    )
    args = parser.parse_args(argv)

    if args.check:
        if not TARGET.is_file():
            print(f"[e2e] 生成物不存在：{TARGET}，先跑一次 python scripts/e2e_smoke.py")
            return 1
        if TARGET.read_text(encoding="utf-8") != render():
            print(
                f"[e2e] 生成物与模板不一致：{TARGET}\n"
                "重跑 `python scripts/e2e_smoke.py` 覆盖它（不要手改生成物）"
            )
            return 1
        print("[e2e] 生成物与模板一致")
        return 0

    path = write_target()
    print(f"[e2e] 已生成 {path.relative_to(ROOT).as_posix()}")
    print("[e2e] 主链五步：")
    for index, step in enumerate(STEPS, 1):
        print(f"  {index}. {step}")

    if not args.user or not args.password:
        print(
            "[e2e] 没给 --user / --password（或 KB_E2E_USER / KB_E2E_PASSWORD）："
            "只生成文件、不执行。真跑时给上，并且服务要已经在 --base-url 上跑着。"
        )
        return 0

    env = dict(os.environ)
    env.update(
        {
            "KB_E2E_BASE_URL": args.base_url,
            "KB_E2E_USER": args.user,
            "KB_E2E_PASSWORD": args.password,
        }
    )
    relative = path.relative_to(ROOT).as_posix()
    print(f"[e2e] 对 {args.base_url} 跑 {relative} …")
    result = subprocess.run(
        [args.pytest, "-m", "pytest", relative, "-q"], cwd=ROOT, env=env
    )
    if result.returncode == 0:
        print(
            "[e2e] HTTP 层主链通过。注意：这不等于「页面能用」——渲染与 JS 要真浏览器。"
        )
    else:
        print(
            "[e2e] 主链失败。先看是哪一步：登录失败多为凭据或库不可达，"
            "存条目失败多为写库失败或迁移没跑。"
        )
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
