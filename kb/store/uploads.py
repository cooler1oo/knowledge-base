"""上传路径的全部 SQL。**唯一落点**（`write_sql_allowed_prefixes = ["kb/store/"]`）。

## 为什么上传要「先预留 id、最后一条语句写三表」

`storage_key` 里含 `item_id`（R8 §4.1，`attachments_key_uniq` 是全局唯一索引，
纯内容哈希会让两个条目撞键）。而上传的顺序必须是「先算 key、再写盘」——
否则磁盘上会先出现一个之后没人引用的文件，然后才是条目。

如果 `item_id` 只能由 `insert ... returning id` 给出，那么顺序被迫变成
「先插条目 → 再写盘 → 再插附件」，中间任何一步失败都留下一条**用户看得见的
空卡片**（标题空、没有图、状态还可能因为入了 `index` 而显示「已完成」）。
而「不允许为此引入物理删除」这条约束（`items.py` 现有三处 `delete from items`
都在 `deleted_at is not null` 守卫后面，见 `purge_item`）让那条空卡片只能靠
手工清理。

`nextval` 把「编号」与「行」拆开：先要编号 → 算 key → 写盘 → 最后插行。
失败时留下的是**孤儿文件**（不可见、由 R9 清理），不是空卡片。

## 代价，如实记录

失败会烧掉编号，`items.id` 出现空洞。无害：`id` 只用于排序与游标，
从不用于计数（`saved_at` 才是时间口径）。

## 为什么明确拒绝「先建条目、失败再 soft_delete + purge_item 清理」

`kb/store/` 没有事务（`pg8000.native` 这条路径里 `begin`/`commit`/`rollback`/
`autocommit` 一次都没出现，见 `kb/store/usage.py` 的模块注释）。`soft_delete`
与 `purge_item` 是两次独立往返，两者之间失败就停在中间态——**回收站里出现一条
用户从没删过的记录**。用户看到回收站里多出一条自己没删的东西，第一反应是
「有人动过我的库」；而一张「保存失败，请重试」的提示至少和「我刚才那次没存上」
对得上。给用户一个能理解的失败，比给一个看起来像被入侵的状态重要。
完整论证见 M1-03 设计 §3.5.1。
"""

from __future__ import annotations

import logging

import pg8000.native

log = logging.getLogger(__name__)

#: 一次往返取两个编号。**不插行**。
#:
#: 两个 `nextval` 写在同一句里而不是分两次往返：一次往返，且两条一定成功或
#: 一定失败在同一个响应里。分成两次只多一个网络抖动窗口，收益是零。
#:
#: `pg_get_serial_sequence` 而不是硬编码序列名：`items.id` / `attachments.id`
#: 都是 `bigserial`，序列名是 `<表>_<列>_seq`，但那是**当前**的默认命名，
#: 将来有人把它改成 identity 列，硬编码的名字就查不到了。
_RESERVE_SQL = (
    "select nextval(pg_get_serial_sequence('items', 'id')), "
    "       nextval(pg_get_serial_sequence('attachments', 'id'))"
)

#: 一条语句写 `items` + `attachments` + `jobs`。三者要么全在，要么全不在。
#:
#: ## 为什么能是一条
#:
#: `items.primary_media` 是**裸 bigint 没有外键**（`0001_schema.sql`），
#: 所以可以在插入 `items` 时就把 `primary_media` 写成那个还没插进去的
#: `attachments.id`。而 `attachments.item_id` 的外键由 PG 的 RI 触发器在
#: **语句结束时**校验，触发器用新快照，所以它能看到同一条语句里刚插入的
#: `items` 行（R8 §6.4 已引 PG 源码说明这一点）。
#:
#: ⚠️ **这一条必须真库验**（`tests/test_store_uploads_pg.py` 的判据 1）。
#: 若 PG 上 FK 拒绝，说明对触发器时序的判断不成立，退化方案是三条语句 +
#: `props.uploadPending` 标记 + 用户重粘（M1-03 设计 §3.5.1 的方案 C）。
#: **不用 `soft_delete` + `purge` 兜底**，依据见模块 docstring。
#:
#: ## 为什么 `queued` 不会被优化掉
#:
#: `queued` 显式 `select id from new_item`，依赖已建立，不需要
#: `attachments._REPLACE_SQL` 里那种恒真锚点（那里两个 CTE 是兄弟节点，
#: 谁先跑由计划器定）。这里 `new_item` 是 `queued` 的唯一数据来源。
#:
#: ## `url` / `url_norm` 为什么是 null
#:
#: 图片条目没有来源网址，因此也永远不会触发 `items_url_norm_uniq`
#: （那条索引是 `where url_norm is not null` 的部分索引）。
#:
#: ## `:primary_media` 为什么是参数而不是 `:att_id`
#:
#: 图片条目的展示图就是那张 `role='image'` 的附件（`primary_media = att_id`），
#: 而文件条目**没有展示图**（一份 PDF 不是图）。M1-03 时这里写死 `:att_id`，
#: M1-04 要传 `None` —— pg8000 的 `None` 会写成 SQL `NULL`。
#:
#: 写成附件 id 的后果是「写入时写 att_id、读出时 `primary_media_id()` 查不到它」
#: ——两处不一致而都不报错（`primary_media_id` 只查 `cover`/`image` 两个 role）。
_INSERT_SQL = """
with new_item as (
  insert into items
    (id, kind, url, url_norm, title, source_domain, content_text, primary_media)
  values (:item_id, :kind, null, null, :title, '', null, :primary_media)
  returning id
), new_att as (
  insert into attachments
    (id, item_id, role, storage_key, mime, size_bytes, width, height,
     duration_sec, sha256, sort_order)
  values (:att_id, :item_id, :role, :key, :mime, :size, :w, :h, null, :sha, 0)
  returning id
), queued as (
  insert into jobs (item_id, step)
  select id, :step from new_item
  on conflict (item_id, step) where state in ('pending','running') do nothing
  returning item_id
)
select (select id from new_item) as item_id, (select id from new_att) as att_id
"""


def reserve_ids(conn: pg8000.native.Connection) -> tuple[int, int]:
    """取两个**还没用过**的编号：`(items.id, attachments.id)`。不插行。

    存在的理由与代价见模块 docstring。调用方拿到 `item_id` 之后立刻就能
    `layout.storage_key(item_id, sha256, ext)`，于是「写盘」可以排在「插行」之前。

    返回的编号会被**烧掉**（失败也不回收）：`nextval` 本来就不回滚，
    而回收编号需要一条新的清理逻辑，收益为零（`id` 只用于排序与游标）。
    """
    rows = conn.run(_RESERVE_SQL)
    if not rows:
        # 到不了：`select nextval(...)` 恒返回一行。真发生说明连接被换掉了。
        raise RuntimeError("预留 id 的语句没有返回任何行")
    row = rows[0]
    return int(str(row[0])), int(str(row[1]))


def insert_uploaded_attachment(
    conn: pg8000.native.Connection,
    *,
    item_id: int,
    attachment_id: int,
    storage_key: str,
    mime: str,
    size_bytes: int,
    width: int | None,
    height: int | None,
    sha256: str,
    title: str,
    kind: str,
    role: str,
    primary_media: int | None,
    step: str,
) -> None:
    """一条语句写 `items` + `attachments` + `jobs`。三者要么全在，要么全不在。

    与 M1-03 的 `insert_uploaded_image` 是**同一个函数改了名与形参**，
    不是新写一份：SQL 一个字都没变，变的是原先写死的三个字面量
    （`kind='image'`、`role='image'`、`primary_media=:att_id`）变成了参数。

    | 族 | kind | role | primary_media | width/height |
    |---|---|---|---|---|
    | 图片 | `image` | `image` | `attachment_id` | 编码器给的真实尺寸 |
    | 文件 | `file` | `doc` | `null` | `null` |

    ## 文件族的 `primary_media` 为什么是 null

    `items.primary_media` 的语义是「**这条内容用来做展示图的那张附件**」
    （`primary_media_id` 的 docstring 写着，并且只查 `cover`/`image`）。
    一份 PDF 不是展示图。写成附件 id 会让 `primary_media_id()` 查不到它，
    于是「写入时写 att_id、读出时得到 None」——两处不一致而都不报错。

    ## 为什么 `width/height` 要允许 null

    `attachments.width/height` 本来就可空。传 0 会让「没有尺寸」与
    「尺寸是 0」两个不同事实变成同一个值，而将来做详情页时 0 会被
    当成真实尺寸显示成一个 0×0 的图。

    `step` 由调用方传 `'index'`：上传只入队 `index`（不做 OCR、不摘要、不抓取），
    理由见 M1-03 设计 §4.4。做成参数而不是写死 `'index'`，是为了让「入队什么」
    这个决定留在调用方——它是业务流程，不是 SQL 细节。

    参数全是标量（不 import `kb.media` 的类型）：与 `attachments.replace_for_item`
    收 `BlobLike` 同一手法——两侧只靠「一行记录的字段」这个朴素契约耦合。

    ## 失败时抛

    PG 的异常原样上抛（`pg8000.exceptions.DatabaseError`）。调用方（api 层）把
    它映射成 500「保存失败，请重试」，而磁盘上可能留下一个孤儿文件
    ——不可见，由 R9 清理。**不在这里 try**：吞掉异常等于谎报成功。
    """
    rows = conn.run(
        _INSERT_SQL,
        item_id=item_id,
        att_id=attachment_id,
        kind=kind,
        title=title,
        role=role,
        key=storage_key,
        mime=mime,
        size=size_bytes,
        w=width,
        h=height,
        sha=sha256,
        step=step,
        primary_media=primary_media,
    )
    # 完整性自检：这条语句的返回恒为一行，且 `item_id` 必须是我们预留的那个。
    # 空返回或 id 不符说明「预留的编号被别的东西用掉了」或语句被改坏了——
    # 而这两种情况的表现都会是「接口回 201，但库里没有这条」，最难查。
    if not rows or int(str(rows[0][0])) != item_id:
        raise RuntimeError(
            f"写库没有返回预留的 item_id（期望 {item_id}，实际 {rows!r}）"
        )
    log.debug(
        "上传落库 item=%s att=%s key=%s mime=%s %d 字节",
        item_id,
        attachment_id,
        storage_key,
        mime,
        size_bytes,
    )
