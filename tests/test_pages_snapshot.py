"""T05 / M2-08：列表入口（「保存时的原样」）的渲染与空态。

判据编号与设计 §15.2 的 T05 一致（本文件负责 1–6；第 7 条在
`tests/test_api_items_attachments.py`，第 8 条是平板真机 R1–R8，第 9 / 10 条是
全量 pytest 与 doc_checks）。

## 这一组真正守的是什么

「有快照」是一条**新增**的界面元素，而它最容易出的错不是样式，是**空态**：
无快照的行如果多出一个空 `div`、一个灰字占位、或者一个灰色的链接，
列表就会在存量条目与视频平台条目上变得比今天更吵——而那些行**本来就没有**
快照（PRD §3.4：上线前的文章条目永远没有快照）。

所以本文件里最重要的一条是 `test_无快照的行与改动前逐字相同`。
"""

from __future__ import annotations

from datetime import datetime, timezone

from kb.api import pages
from kb.store import items as items_store
from kb.store.items import ItemSummary


def _summary(**kwargs: object) -> ItemSummary:
    """造一条 `ItemSummary`。`has_snapshot` 有默认值，所以这里的 base 不用写它
    ——那正是「新字段带默认值」的意义（既有 `_summary()` 辅助函数零改动）。"""
    base: dict[str, object] = {
        "id": 7,
        "kind": "article",
        "url": "https://mp.weixin.qq.com/s/abc",
        "title": "一条公众号",
        "source_domain": "mp.weixin.qq.com",
        "saved_at": datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
        "status": "done",
        "read_status": "unread",
    }
    base.update(kwargs)
    return ItemSummary(**base)  # type: ignore[arg-type]


# ── 判据 1：有快照的行出现链接 ──────────────────────────────


def test_有快照时出现保存时的原样链接() -> None:
    """判据 1。三个要素都要在：类名、`href`、文案。

    只断言文案不够——文案在、`href` 写错的话链接点了会 404；只断言 `href` 也不够
    ——那样样式与点击区都可能是 0。
    """
    row = pages._item_row(_summary(has_snapshot=True))  # noqa: SLF001

    assert 'class="kb-snap"' in row
    assert 'href="/api/items/7/snapshot"' in row
    assert "保存时的原样" in row


def test_链接的href用条目id而不是storage_key() -> None:
    """`href` 是 `/api/items/{id}/snapshot`，**不含 `storage_key`**。

    这是「列表只取布尔、不取 key」的直接目的之一：`storage_key` 是一个能直接取
    文件的句柄（`/api/media/{key}` 认它），让它出现在 HTML 源码里等于把「枚举
    文件」变成「读一下页面源码」。
    """
    row = pages._item_row(_summary(has_snapshot=True))  # noqa: SLF001

    assert "/api/media/" not in row
    assert "ab/" not in row


# ── 判据 2：无快照的行与改动前逐字相同 ──────────────────────


def test_无快照的行与改动前逐字相同() -> None:
    """判据 2。**逐字比对**改动前的输出（这里写成字面量）。

    字面量的来源：`_item_row` 在加 `snap` 之前的模板（title → meta → 失败块 →
    徽标）。若有人给空态加了「暂无快照」灰字、或者留了一个空 `div`，这条红。
    """
    row = pages._item_row(_summary(has_snapshot=False))  # noqa: SLF001

    expected = (
        '<div class="row item">'
        '<div class="item-main"><div class="item-title">一条公众号</div>'
        '<div class="item-meta muted">mp.weixin.qq.com</div>'
        "</div>"
        '<span class="badge done">已完成</span></div>'
    )
    assert row == expected


def test_无快照时不出现任何与快照有关的痕迹() -> None:
    """判据 2 的反面清单：类名、文案、`href` 一个都不能出现。

    「不留占位」这条在 PRD 里写成「不出现任何占位文字」。所以这条不是挑字眼：
    占位文字会让存量条目看起来像「坏了」。
    """
    row = pages._item_row(_summary(has_snapshot=False))  # noqa: SLF001

    assert "kb-snap" not in row
    assert "快照" not in row
    assert "/snapshot" not in row
    assert "保存时的原样" not in row


def test_默认构造的条目没有快照链接() -> None:
    """`has_snapshot` 的默认值是 `False`：任何忘了传它的构造点都退化成「没有
    快照」，而不是抛异常或默认显示链接。

    方向选「不显示」而不是「显示」：显示一条指向不存在端点的链接，用户点了得到
    404，而那种 404 会被当成「系统坏了」。
    """
    assert _summary().has_snapshot is False
    assert "kb-snap" not in pages._item_row(_summary())  # noqa: SLF001


# ── 判据 3：不用禁用类名、不加 role、不加 JS ────────────────


def test_整页里没有禁用类名也没有role属性() -> None:
    """判据 3（照 `tests/test_pages_failure.py` 的手法）。

    `kb-alert-banner` 与 `role="alert"` 是 E-23 判据 9 的 grep 依赖：一条链接
    的 404 让首页亮红条，用户会以为系统坏了。本轮的纯 `<a href>` 既不需要
    `role`，也不需要任何 JS。
    """
    html = pages.home_page(
        "主人",
        {"ok": True, "checks": []},
        [_summary(has_snapshot=True), _summary(has_snapshot=False)],
    )

    # **计数**而不是「存在」：CSS 里本来就有 4 处 + 样式引用 1 处 = 5 处
    # （`tests/test_pages_failure.py` 的同一口径）。多一处与少一处都要红。
    assert html.count("kb-alert-banner") == 5, "首页红条的 grep 依赖被改动了"
    assert html.count('role="alert"') == 0, "无告警时不该出现无障碍告警角色"


def test_快照链接本身既不用禁用类名也不带role() -> None:
    """判据 3：**新元素本身**不许出现那两个名字（PRD §1.2 的明文）。

    与上一条互补：上一条看整页计数（防「不小心多亮一个红条」），这一条看我们自己
    拼出来的那一段（防「新元素自己带了个 role」）。
    """
    row = pages._item_row(_summary(has_snapshot=True))  # noqa: SLF001

    assert "kb-alert-banner" not in row
    assert 'role="alert"' not in row
    assert "role=" not in row


def test_快照链接不需要任何JS() -> None:
    """判据 3（后半）。链接是纯 `<a href>`：全页不出现针对 `kb-snap` 的绑定。

    为什么钉这一条：M2-10 立下的纪律是「零内联 onclick、事件委托」。给一个纯
    导航链接加 JS 的唯一后果是多一处可能失效的代码。
    """
    html = pages.home_page(
        "主人", {"ok": True, "checks": []}, [_summary(has_snapshot=True)]
    )

    assert "kb-snap" in html
    # `<script>` 块里（`const form` 之后的部分）不该提到这个类名。
    script = html.rsplit("<script>", 1)[-1]
    assert "kb-snap" not in script


# ── 判据 4：样式 ────────────────────────────────────────────


def test_样式块里有kb_snap且点击区44px与深色模式() -> None:
    """判据 4。`.kb-snap {` 在 `<style>` 里、含 `min-height: 44px`、
    深色模式块里有它的颜色。

    `44px` 与既有 `.kb-fail-btn` 的 32px 不同，是按 PRD 写的**数字**取：
    44px 是安卓与 WCAG 建议的最小触摸目标，而 PRD 原文是「不小于 44 px 级」。
    两者冲突时按用户手指的需求取大的那个。
    """
    style = pages._BASE_STYLE  # noqa: SLF001

    assert ".kb-snap {" in style
    assert "min-height: 44px" in style
    assert "prefers-color-scheme: dark" in style
    dark_block = style.split("prefers-color-scheme: dark", 1)[1]
    assert ".kb-snap { color: #7aa2f7; }" in dark_block, "深色模式没有快照链接的颜色"


# ── 判据 5：`_LIST_SQL` 的形状与第 15 列 ────────────────────


def test_LIST_SQL里有snapshot的lateral且取布尔不取key() -> None:
    """判据 5（前半）。SQL 里有 `role = 'snapshot'`，且**只选 `true as has_snapshot`**
    ——不选 `storage_key`（理由见 `test_链接的href用条目id而不是storage_key`）。
    """
    sql = items_store._LIST_SQL  # noqa: SLF001

    assert "role = 'snapshot'" in sql
    assert "select true as has_snapshot" in sql
    assert "storage_key" not in sql, "列表 SQL 不该取 storage_key"
    assert sql.count("left join lateral") == 2, "第二个 lateral 没加上"


def test_第15列是has_snapshot且读的是row14() -> None:
    """判据 5（后半）。用一个 15 元素的假行验位置下标。

    假行里每一列都给**互不相同**的值，所以「读错列」不会得到 False 而蒙过去：
    `has_snapshot` 读的是 `row[14]`，那里是 `True`；若它读成 `row[12]`
    （`fetch_failed`，这里给 `False`）也会红。
    """
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    row: list[object] = [
        7,  # 0 id
        "article",  # 1 kind
        "https://x.invalid/a",  # 2 url
        "标题",  # 3 title
        "x.invalid",  # 4 source_domain
        now,  # 5 saved_at
        "unread",  # 6 read_status
        "摘要",  # 7 summary
        1,  # 8 jobs total
        0,  # 9 pending
        0,  # 10 running
        0,  # 11 failed
        False,  # 12 fetch_failed（故意与 has_snapshot 相反）
        None,  # 13 fetch_error
        True,  # 14 has_snapshot
    ]

    summary = items_store._summary_from_row(row)  # noqa: SLF001

    assert summary.has_snapshot is True
    assert summary.fetch_failed is False
    assert summary.id == 7
    assert summary.title == "标题"


def test_第15列为None时退化成False() -> None:
    """`coalesce` 已经在 SQL 里兜过，但假连接可能给 `None`：`bool(None)` 是
    `False`，方向正确（没有快照就不显示链接）。"""
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    row: list[object] = [
        7,
        "article",
        None,
        "标题",
        "x.invalid",
        now,
        "unread",
        None,
        0,
        0,
        0,
        0,
        False,
        None,
        None,
    ]

    assert items_store._summary_from_row(row).has_snapshot is False  # noqa: SLF001


# ── 判据 6：`summaries_by_ids` 不被打破 ────────────────────


class _IdsConn:
    """回答 `summaries_by_ids` 那一条查询：按传入的 ids 造 15 列的行。

    这里**不**模拟 `_LIST_SQL` 本身（那是真库的事，见
    `tests/test_store_items_failure_pg.py`）；它验的是「`_LIST_SQL` 被掏空尾巴再
    包一层之后，15 列的行仍能构造出 `ItemSummary`」。
    """

    def __init__(self) -> None:
        self.seen: list[str] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        low = " ".join(sql.split()).lower()
        self.seen.append(low)
        ids = [int(i) for i in (params.get("ids") or [])]  # type: ignore[union-attr]
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        return [
            [
                item_id,
                "article",
                None,
                f"标题{item_id}",
                "x.invalid",
                now,
                "unread",
                None,
                1,
                0,
                0,
                0,
                False,
                None,
                item_id == 8,  # 8 号有快照，其余没有
            ]
            for item_id in ids
        ]


def test_summaries_by_ids接受15列的行() -> None:
    """判据 6。给它 15 列的假行 → 仍能构造出 `ItemSummary`。

    这条挡的是「新列插错位置」：插在中间会让外层 `select * from (…) sub` 的列序
    跟着变，`_summary_from_row` 的每个下标都会错位——而那种错**不报错**，只让
    `fetch_error` 读到 `saved_at`。
    """
    conn = _IdsConn()

    rows = items_store.summaries_by_ids(conn, [7, 8])  # type: ignore[arg-type]

    assert [row.id for row in rows] == [7, 8]
    assert [row.has_snapshot for row in rows] == [False, True]
    # `summaries_by_ids` 里那两次字符串替换仍在（改了 `_LIST_SQL` 的尾巴就会红）。
    assert "select * from (" in conn.seen[0]
    assert "order by i.id desc" not in conn.seen[0]
    assert "limit :limit" not in conn.seen[0]
