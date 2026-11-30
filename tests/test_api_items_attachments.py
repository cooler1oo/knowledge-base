"""T05 / M2-08：`GET /api/items/{id}` 的 `attachments` 键（M2-08-12）。

判据编号与设计 §15.2 的 T05 第 7 条一致。

## 这一层验的是**响应形状**，不是 SQL

`list_for_item` 的 SQL 在 `tests/test_store_attachments_pg.py`（真库）。本文件
只关心三件事：键名对不对、`attachments` 是不是永远存在、有没有漏出
`storageKey`——后者是一条**安全**性质，不是命名口味：

`storage_key` 是能直接取文件的句柄（`/api/media/{key}` 认它）。把它放进 JSON
等于把「枚举文件」从「库里查」变成「读一个响应」。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from kb.api import items as items_api
from kb.store import attachments as attachments_store
from kb.store import items as items_store

SAVED_AT = datetime(2026, 11, 30, 5, 12, 0, tzinfo=timezone.utc)
CREATED_AT = datetime(2026, 11, 30, 5, 12, 30, tzinfo=timezone.utc)


class _Pool:
    """假池：`connection()` 返回一个什么都不做的假连接。

    真正的 SQL 全部被下面三个 stub 绕过——本层验的是「把 store 的结果翻成 HTTP」，
    造一个能跑 SQL 的假连接只会把两层的错混在一起（与 `tests/test_api_retry.py`
    同一手法）。
    """

    def connection(self) -> object:
        @contextmanager
        def _cm() -> Iterator[object]:
            yield object()

        return _cm()


def _detail() -> items_store.ItemDetail:
    return items_store.ItemDetail(
        id=12,
        kind="article",
        url="https://mp.weixin.qq.com/s/abc",
        title="一篇公众号文章",
        author=None,
        source_domain="mp.weixin.qq.com",
        summary="摘要",
        content_text="正文",
        read_status="unread",
        status="done",
        saved_at=SAVED_AT,
        published_at=None,
        props={"platform": "微信公众号"},
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """把三个 store 调用换掉，只留 `detail` handler 的序列化逻辑。"""
    monkeypatch.setattr(
        items_api.items_store, "get_item", lambda conn, item_id: _detail()
    )
    monkeypatch.setattr(items_api.items_store, "item_jobs", lambda conn, item_id: [])
    return TestClient(
        Starlette(routes=[Route("/api/items/{item_id:int}", items_api.detail(_Pool()))])  # type: ignore[arg-type]
    )


def _with_attachments(monkeypatch: pytest.MonkeyPatch, rows: list) -> None:
    monkeypatch.setattr(
        items_api.attachments_store, "list_for_item", lambda conn, item_id: rows
    )


# ── 判据 7：键形状 ──────────────────────────────────────────


def test_附件是数组且键是五个camelCase(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """判据 7。`attachments` 是数组，每项五个键：`id/role/mime/sizeBytes/createdAt`。

    `sizeBytes` 与 `createdAt` 是 camelCase：与既有响应（`sourceDomain` /
    `readStatus` / `savedAt` / `publishedAt`）同一口径。混进一个 snake_case 会让
    前端写两种读法。
    """
    _with_attachments(
        monkeypatch,
        [
            attachments_store.AttachmentInfo(
                id=7,
                role="snapshot",
                mime="application/octet-stream",
                size_bytes=22345,
                created_at=CREATED_AT,
            )
        ],
    )

    body = client.get("/api/items/12").json()

    assert isinstance(body["attachments"], list)
    assert len(body["attachments"]) == 1
    item = body["attachments"][0]
    assert set(item) == {"id", "role", "mime", "sizeBytes", "createdAt"}
    assert item == {
        "id": 7,
        "role": "snapshot",
        "mime": "application/octet-stream",
        "sizeBytes": 22345,
        "createdAt": CREATED_AT.isoformat(),
    }


def test_没有附件时是空数组不是null(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """判据 7。没有附件时是 `[]`（不是 `null`、不是省略键）。

    省略键会逼前端写 `data.attachments || []`，而「永远给数组」让「有没有附件」
    变成 `length > 0` 一件事。
    """
    _with_attachments(monkeypatch, [])

    body = client.get("/api/items/12").json()

    assert "attachments" in body
    assert body["attachments"] == []


def test_绝不返回storageKey(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**安全性质**：响应里不许出现任何形式的 `storage_key` / `storageKey`。

    即便 store 那边将来给 `AttachmentInfo` 加了 `storage_key` 字段，本层也不会
    自动把它序列化出去——本层逐键枚举。这条用例钉住那个「逐键枚举」。
    """
    _with_attachments(
        monkeypatch,
        [
            attachments_store.AttachmentInfo(
                id=7,
                role="cover",
                mime="image/jpeg",
                size_bytes=1234,
                created_at=CREATED_AT,
            ),
            attachments_store.AttachmentInfo(
                id=8,
                role="snapshot",
                mime="application/octet-stream",
                size_bytes=999,
                created_at=CREATED_AT,
            ),
        ],
    )

    body = client.get("/api/items/12").json()

    dumped = str(body)
    assert "storageKey" not in dumped
    assert "storage_key" not in dumped
    assert "ab/" not in dumped
    for item in body["attachments"]:
        assert "storageKey" not in item


def test_多附件按store给的顺序原样输出(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """顺序由 store 的 `order by sort_order, id` 决定，本层不排序、不筛 role。

    本层重排的后果是「封面跑到配图后面」这种事只在某些 id 组合下出现，
    而库里查出来的顺序才是唯一的真相源。
    """
    _with_attachments(
        monkeypatch,
        [
            attachments_store.AttachmentInfo(
                id=7,
                role="cover",
                mime="image/jpeg",
                size_bytes=10,
                created_at=CREATED_AT,
            ),
            attachments_store.AttachmentInfo(
                id=9,
                role="image",
                mime="image/png",
                size_bytes=20,
                created_at=CREATED_AT,
            ),
            attachments_store.AttachmentInfo(
                id=11,
                role="snapshot",
                mime="application/octet-stream",
                size_bytes=30,
                created_at=CREATED_AT,
            ),
        ],
    )

    body = client.get("/api/items/12").json()

    assert [row["role"] for row in body["attachments"]] == [
        "cover",
        "image",
        "snapshot",
    ]


def test_既有键一个不少(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """加 `attachments` 是**增**一个键，既有 14 个键一个都不能丢。

    这条挡的是「为了加一个新键把响应体重写了一遍」——那会让某个既有键悄悄消失，
    而前端只表现为「某个字段是 undefined」。
    """
    _with_attachments(monkeypatch, [])

    body = client.get("/api/items/12").json()

    assert set(body) == {
        "id",
        "kind",
        "url",
        "title",
        "author",
        "sourceDomain",
        "summary",
        "contentText",
        "readStatus",
        "status",
        "savedAt",
        "publishedAt",
        "props",
        "jobs",
        "attachments",
    }
