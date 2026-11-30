"""`attachments` 表的读写。**全项目唯一允许出现「写 attachments」SQL 的地方。**

## 三条边界

1. 只有本层能写库（`layer_rules.toml` 的 `write_sql_allowed_prefixes`）。
2. 本层不认识 `kb.media` 的类型。收的是「与 `attachments` 列一一对应的一个对象」
   ——`StoredBlob` 恰好是这个形状，但本层只用 `getattr`，不做 `isinstance`。
   这样换掉媒体的值对象时 store 一行都不用改（与 `items.apply_extract` 收
   `list[dict]` 同一个口径）。
3. `role` 限定在 `('cover','image')`：将来 `snapshot` / `video` 的附件不会被
   fetch 重跑误删。

## 为什么「先删后插」必须在同一条语句里

分成两条语句就有一个窗口：旧的删了、新的没进去 → 条目没有封面，而
`attachments` 表里一行都不剩。用一个 `WITH` CTE 把它变成单条语句 → 单事务 →
要么「旧的全在」，要么「新的全在」，没有中间态。

## 为什么不写 `on conflict do nothing`

唯一索引冲突只可能来自两种情况：① 同 item 同内容重复插——被「先删后插」消掉；
② 128 bit 哈希碰撞——概率可忽略。所以冲突**不该发生**，若发生按编程错误处理。
写了 `do nothing` 等于把一次真实的数据完整性异常伪装成正常运行，而
「第二个 item 悄悄没有封面」这种故障排查起来极慢。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol, Sequence

import pg8000.native

#: 允许被 `replace_for_item` 整体替换的 role。**只有这两个**：
#: `snapshot`（整页快照）/ `video`（将来按需下载）/ `doc` / `audio` 不能被
#: 「fetch 重跑」误删——那些附件的产出代价比封面高得多。
#:
#: ⚠️ **绝对不许把 `'snapshot'` 加进这个元组。** 看 `replace_for_item` 干的事：
#: 它是「删掉这个 item 的所有 `role in (...)` 行，再插入新的一批」。加进去之后
#: 任何一次 fetch 重跑都会 `_download_media` → `replace_for_item` → **删掉已有的
#: 快照行**；而快照写入在媒体阶段之**前**，于是同一次 fetch 里先写快照、再被删掉，
#: 条目重试一次就永久失去「最初那一版」。最难查的地方是 `_REPLACE_SQL` 用
#: `role = any(:roles)` 过滤，加一个值只改一行常量，**没有任何东西会报错**。
#: 防线三层：本行、`tests/test_store_attachments_pg.py` 的真库用例、
#: `tests/test_media_snapshot.py` 的纯单测（逐字断言本元组）。
REPLACEABLE_ROLES = ("cover", "image")


class BlobLike(Protocol):
    """`replace_for_item` 需要的字段。`kb.media.StoredBlob` 结构上满足它。

    用 Protocol 而不是 import `kb.media`：store 层不该依赖媒体层的类型存在，
    两侧只靠「一行记录的字段」这个朴素契约耦合。
    """

    role: str
    storage_key: str
    mime: str
    size_bytes: int
    width: int | None
    height: int | None
    duration_sec: int | None
    sha256: str
    sort_order: int


@dataclass(frozen=True)
class SnapshotRef:
    """取快照文件需要的四样东西：门牌号、类型、大小、条目标题。

    ## 为什么带 `title`

    它不参与取文件，**只参与下载文件名**（`/api/items/{id}/snapshot` 的
    `filename*=` 由标题派生）。放在这里而不是让端点自己再查一次 `items`：
    `snapshot_for_item` 已经 join 了 `items`（要判 `deleted_at is null`），
    多带一列不增加往返；拆成两次查询则多一个「查到了快照、标题却查不到」的
    中间态需要处理。

    ## 为什么 `size_bytes` 是压缩后字节

    与写入侧同一口径（`media_snapshot.SnapshotBlob.size_bytes`）。端点不用它
    算 `Content-Length`——那个必须等于**解压后**的长度，由 `Response` 自动算。
    留着它是给排障与将来的「快照有多大」用的。
    """

    storage_key: str
    mime: str
    size_bytes: int
    title: str


@dataclass(frozen=True)
class AttachmentInfo:
    """`GET /api/items/{id}` 里 `attachments` 数组的一项（M2-08-12）。

    **刻意不含 `storage_key`**：那是一个能直接取文件的句柄（`/api/media/{key}`
    认它）。把它放进 JSON 等于把「枚举文件」从「库里查」变成「读一个响应」。
    导出（M4-05）要打包文件本体时自己按需查，那时再决定要不要露它。
    """

    id: int
    role: str
    mime: str
    size_bytes: int
    created_at: datetime


#: 单条语句完成「删旧的 cover/image + 插新的」。`unnest` 让一次往返写多行。
#:
#: 参数用 PG 数组（`:roles_arr` / `:keys_arr` …），pg8000 的 `run` 会把 Python
#: list 转成数组字面量。**不用逐行 insert**：20 张图 = 20 次往返，在平板上是
#: 可见的延迟。
#:
#: ## `where (select count(*) from gone) >= 0` 这一行不能删
#:
#: 它是**执行顺序的强制依赖**，不是「恒真条件」的废话。PG 文档 §7.8.2：
#:
#: > The sub-statements in WITH are executed concurrently with each other and
#: > with the main query. Therefore, **the order in which the specified updates
#: > actually happen is unpredictable.** All the statements are executed with
#: > the same snapshot, so they cannot see one another's effects on the target
#: > tables.
#:
#: 也就是说 `gone`（DELETE）与 `ins`（INSERT）是**兄弟节点**，谁先跑由计划器定。
#: 而这里必须 DELETE 先跑：重跑同一条内容时新旧 `storage_key` 完全相同，
#: 旧行不退场就撞 `attachments_key_uniq` → `UniqueViolation`。
#:
#: 删掉这一行后，外层 `select count(*) from ins` 只读 `ins`、不读 `gone`，
#: 「未被外层引用的 CTE 结果会在主查询之后才算数」这条规则会让 DELETE 排在
#: INSERT 后面——重跑必撞。这是 PG 的实测行为（pgsql-bugs 上 Tom Lane 的回复：
#: 「In your first example, the INSERT happens first and so it fails」）。
#:
#: ## 为什么是 `>= 0` 不是 `> 0`
#:
#: 首次 fetch 时 `gone` 一行都没删（表里本来没有旧附件），`count(*)` 为 0。
#: 写成 `> 0` 会让**第一次**写入一条都插不进去——把「重跑会撞」换成
#: 「首次全丢」，更糟。
#:
#: ## 为什么不改成两条语句（delete + 逐条 insert）
#:
#: `kb/store/` 走 `pg8000.native`，**这条路径不做事务管理**（见
#: `kb/store/usage.py` 的 docstring：`begin`/`commit`/`rollback`/`autocommit`
#: 在 pg8000 1.31.6 的 `native.py` 与 `core.py` 里一次都没出现，每条语句
#: 执行后立即生效）。拆成两条就有一个窗口：DELETE 生效了、INSERT 失败
#: → **条目的封面与配图全丢**，而库里连一条记录都没有，界面只能显示空白。
#: 单条语句是这里唯一的原子性来源。
#:
#: 注意：`where (select count(*) from gone) >= 0` 已经解决了执行顺序问题，
#: 所以「拆两条」不是为了绕开顺序问题——它换来的是「无窗口」这一条，
#: 而代价是失去原子性。两者不可兼得时选原子性。
_REPLACE_SQL = """
with gone as (
  delete from attachments
   where item_id = :item_id and role = any(:roles)
  returning id
), ins as (
  insert into attachments
    (item_id, role, storage_key, mime, size_bytes, width, height,
     duration_sec, sha256, sort_order)
  select :item_id, v.role, v.storage_key, v.mime, v.size_bytes, v.width,
         v.height, v.duration_sec, v.sha256, v.sort_order
    from unnest(
           :roles_arr::text[], :keys_arr::text[], :mimes_arr::text[],
           :sizes_arr::bigint[], :widths_arr::int[], :heights_arr::int[],
           :durations_arr::int[], :shas_arr::text[], :orders_arr::int[]
         ) as v(role, storage_key, mime, size_bytes, width, height,
                duration_sec, sha256, sort_order)
   -- ⚠️ 下面这一行**不是冗余恒真式，是求值依赖锚点。不许当「可以删的多余条件」删掉。**
   --
   -- 它语义上恒真（count 永远 >= 0），但作用是让 `ins` 引用 `gone`：
   -- PG 必须先算出 `gone`（那条 DELETE）才能判断这个条件，于是 DELETE 必然
   -- 排在 INSERT 之前。
   --
   -- 删掉它 → 外层 `select count(*) from ins` 只引用 `ins`、不引用 `gone`
   -- → PG 认为两者无依赖，**INSERT 会抢在 DELETE 之前执行** → 旧行还在
   -- → 同一个 `storage_key`（`sha256(item_id+内容)`，重跑时必然相同）
   -- → 撞 `attachments_key_uniq` → `UniqueViolation`。
   -- 也就是说：每次覆盖写都会失败，而**首次写入永远正常**（表里没有旧行），
   -- 所以这个 bug 只在「重跑」时暴露，最难在生产中发现。
   --
   -- 依据：平板真 PG 上的 A/B 对照实验（见 R8 交付记录）——
   --   保留此行 → count=1 成功；去掉此行 → `duplicate key value violates
   --   unique constraint`。理论依据是 PG 文档 §7.8.2「WITH 子语句以同一
   --   快照并发执行，实际顺序不可预测」，以及 pgsql-bugs 上 Tom Lane 的
   --   回复：「if they are not [read by the outer query], that happens AFTER
   --   completion of the outer query. In your first example, the INSERT
   --   happens first and so it fails.」
   --
   -- `>= 0` 不是 `> 0`：首次 fetch 时 `gone` 一行都没删（表里本来没有旧附件），
   -- count 为 0。写成 `> 0` 会让**第一次**写入一条都插不进去。
   where (select count(*) from gone) >= 0
  returning id
)
select count(*) from ins
"""

_MIME_SQL = "select mime from attachments where storage_key = :k"

#: 上传幂等查询（M1-03 起，M1-04 泛化）。**按 `(role, kind)` 双限定**，
#: 并排除已软删的条目——三条理由都在 `find_by_sha256` 的 docstring 里。
#:
#: `role` / `kind` 走 bind 参数而不是字面量：M1-03 时这里写死 `'image'`，
#: M1-04 要给文件族加 `('doc', 'file')`。参数化之后**两条查询共用这一份 SQL**
#: ——复制一份的后果不是多 20 行，是「哪天把 `deleted_at is null` 那条守卫
#: 改了一处」，而那类漂移不会报错，只会在某一天表现成「删掉的条目又被当成存过」。
_FIND_BY_SHA_SQL = """
select a.item_id
  from attachments a
  join items i on i.id = a.item_id
 where a.sha256 = :sha and a.role = :role and i.kind = :kind
   and i.deleted_at is null
 order by a.id desc
 limit 1
"""


_STATS_SQL = """
select role, count(*) as n, coalesce(sum(size_bytes), 0) as total
from attachments where item_id = :i group by role order by role
"""


def replace_for_item(
    conn: pg8000.native.Connection, item_id: int, blobs: Sequence[BlobLike]
) -> int:
    """整体替换某 item 的 `cover` / `image` 附件，返回写入行数。

    `blobs` 为空时**仍然执行删除**——语义是「这条内容现在没有任何封面与图片」，
    而「上次有一张、这次为零」必须让旧行消失。返回 0。

    ## 为什么空列表也要删

    若空列表直接返回 0 而不删，上游内容被改成纯文字后，库里那张旧封面会永远
    挂着——用户看到的是一张与内容无关的图，且没有任何逻辑会再碰它。

    ## 为什么 role 不在白名单时跳过而不是抛

    调用方（worker）只会传 `cover` / `image`。若传了别的，说明有人改了 plan
    却没改这里。跳过比抛好：抛会让整条 fetch 失败（`mark_failed`），
    而正确的结果是「那一条不落库、其余照常」。所以跳过并让行数如实反映。
    """
    usable = [b for b in blobs if b.role in REPLACEABLE_ROLES]
    rows = conn.run(
        _REPLACE_SQL,
        item_id=item_id,
        roles=list(REPLACEABLE_ROLES),
        roles_arr=[b.role for b in usable],
        keys_arr=[b.storage_key for b in usable],
        mimes_arr=[b.mime for b in usable],
        sizes_arr=[int(b.size_bytes) for b in usable],
        widths_arr=[b.width for b in usable],
        heights_arr=[b.height for b in usable],
        durations_arr=[b.duration_sec for b in usable],
        shas_arr=[b.sha256 for b in usable],
        orders_arr=[int(b.sort_order) for b in usable],
    )
    if not rows:
        return 0
    written = rows[0][0]
    return 0 if written is None else int(str(written))


def find_by_sha256(
    conn: pg8000.native.Connection, sha256: str, *, role: str, kind: str
) -> int | None:
    """按内容指纹找一条**活着的、同族的**条目。返回 `items.id` 或 `None`。

    ## 为什么 `storage_key` 不能干这件事

    `storage_key = sha256(item_id + 内容)`，同一个内容在不同条目上算出不同 key。
    「这份内容是不是存过」只有 `sha256` 列能回答。这也是 M1-03 要补一条
    `attachments_sha256` 索引的原因（原表有列没索引，每次上传全表扫）。

    ## 为什么要 join `items` 并排除已软删

    软删（M4-03）只 `update items set deleted_at = now()`，`attachments` 行原样
    保留（回收站恢复要能恢复出完整内容，包括图与文件）。所以命中一条**已删**
    条目的可能性是常态，不是边界情况。

    它的处理是「**不命中**，存成新条目」：软删的语义是「我不想看到它」，
    把它当成「已存在」会让一次粘贴变成静默失败——界面回「已存过（id=37）」，
    可列表里没有 37，它在回收站里、标题是空的，用户认不出是哪张。
    代价是磁盘上多一份字节，与「用户以为文件丢了」相比不值一提。

    ## 为什么泛化而不是加一个 `find_file_by_sha256`

    SQL 完全相同，只有两个字面量不同（`a.role='image'`、`i.kind='image'`）。
    复制一份的后果不是多 20 行，是上面那条 `deleted_at is null` 守卫与
    `order by a.id desc` 会在两个函数里各自演化。参数化之后 `role` / `kind`
    走 bind 参数，注入面不变。

    ## 以后再加视频/音频会不会第三次复制

    不会。函数已经接受任意 `(role, kind)`，新增形态只在调用点传新值。
    判断标准写在这里：**当这个函数的形参表出现第 3 个「形态专用」参数时，
    说明它又在长第二份实现**，那时该拆的是抽象而不是再复制一份。

    ## 为什么必须限定 role 与 kind

    字节相同不代表语义相同。两条具体后果：

    | 不加限定时的误命中 | 用户看到 |
    |---|---|
    | 一条视频的封面（`role='cover'`）与上传的图字节相同 | 粘一张图 →「已存过，id=37」→ 点进去是一段视频 |
    | 一份 PDF 与一张字节相同的图互相命中 | 传一份 PDF →「已存过，id=37」→ 点进去是一张图 |

    文件族与图片族的 `(role, kind)` 分别是 `('doc','file')` 与
    `('image','image')`，所以两条路径永不互相命中。

    ## 为什么 `order by a.id desc limit 1`

    同一份内容可能出现在多条条目上（跨条目不合并，见 M1-03 设计 §5.2）。
    取最新的那条：用户最可能刚存过它，而「旧的还在」这件事对他没有意义。
    """
    rows = conn.run(_FIND_BY_SHA_SQL, sha=sha256, role=role, kind=kind)
    if not rows:
        return None
    value: Any = rows[0][0]
    return None if value is None else int(str(value))


def mime_for_key(conn: pg8000.native.Connection, key: str) -> str | None:
    """按 `storage_key` 取 mime。查不到返回 `None`。

    `None` 而不是空串：`/api/media/{key}` 要据此给 **404**，而空串会让
    `FileResponse` 拿不到 media_type、由 Starlette 按扩展名猜——那时
    「库里没有这条记录」就被伪装成「有记录但类型不明」了。
    """
    rows = conn.run(_MIME_SQL, k=key)
    if not rows:
        return None
    value = rows[0][0]
    return None if value is None else str(value)


def stats(conn: pg8000.native.Connection, item_id: int) -> dict[str, int]:
    """按 role 分组的**字节总数**。供健康检查与将来的清理逻辑用。

    只返回字节数、不返回条数：两个数各自都有用，但返回值形状固定成
    `dict[str, int]` 才能在协议里表达清楚。条数可用 `count_for_item`。

    为什么需要它：孤儿文件的清理（R9）要判断「这个 key 是否还被任何行引用」，
    而「这条内容占了多少字节」也是磁盘告警的输入。
    """
    rows = conn.run(_STATS_SQL, i=item_id)
    return {str(row[0]): int(str(row[2])) for row in rows}


def count_for_item(conn: pg8000.native.Connection, item_id: int) -> dict[str, int]:
    """按 role 分组的**条数**。与 `stats` 分开是为了让两者的返回值语义单纯。

    合成一个 `dict[str, tuple[int, int]]` 会让每个调用点都要记住元组里
    哪个是条数哪个是字节——而这两件事在排障时的用途完全不同
    （条数看「有没有下到」，字节看「磁盘涨了多少」）。
    """
    rows = conn.run(_STATS_SQL, i=item_id)
    return {str(row[0]): int(str(row[1])) for row in rows}


def primary_media_id(conn: pg8000.native.Connection, item_id: int) -> int | None:
    """这条内容的**展示图**附件 id，供写 `items.primary_media`。

    ## 为什么叫 `primary_media` 不叫 `primary_cover`

    `items.primary_media` 的语义是「**这条内容用来做展示图的那张附件**」，
    不是「`role='cover'` 的那张」。两种内容形态的答案不同：

    | 内容 | 展示图来自 |
    |---|---|
    | 视频 | `role='cover'`（`thumb_url` 与 mp4 是两个不同字节） |
    | 图文 | **第一张 `role='image'`**（根本没有 cover 行） |

    函数名带 `cover` 会诱使调用方以为「图文应该也有 cover 行」，
    而那正是会撞 `attachments_key_uniq` 的错误设计。

    ## 为什么回落做在 SQL 里，而不是让调用方传 `role`

    让调用方传 `role` 的写法是
    `primary_media_id(conn, item_id, role="cover" if has_cover else "image")`。
    它有两个问题：

    1. **真值源分裂（这是本质理由）。** 库里写进什么由本文件附近的 SQL 决定，
       让调用方在外面重新推一遍，等于同一件事算两次。两处只要有一处改了，
       另一处不会跟着改，而报错是没有的。
    2. **`has_cover` 与库里实际写入的行可能不一致（这是防御，当前不触发）。**
       它通常取自 `result.stored`，而 `replace_for_item` 会过滤掉 `role` 不在
       `REPLACEABLE_ROLES` 里的 blob。**当前两边完全重合**（白名单是
       `('cover','image')`，`plan.py` 只产这两个），所以今天不会触发。
       但只要将来有人给 `plan.py` 加一个新 role 却忘了同步白名单，传了
       `'cover'` 就会查到 `None` —— 卡片空白且没有报错。所以这个方向要守住。

    所以排序写死在这里：`cover` 优先，没有就取 `sort_order` 最小的 image。
    第三个键 `id` 兜底，保证「同 sort_order 的两行」也有确定结果。

    ## 为什么要 `sort_order, id` 两个次要键

    一张内容最多一个封面，但「万一有多条」时结果必须确定——否则两次查询
    返回不同的 id，`items.primary_media` 会在两次 fetch 之间来回跳。
    """
    rows = conn.run(
        "select id from attachments where item_id = :i and role in ('cover', 'image') "
        "order by (role = 'cover') desc, sort_order, id limit 1",
        i=item_id,
    )
    if not rows:
        return None
    value: Any = rows[0][0]
    return None if value is None else int(str(value))


# ── 整页快照（M2-08）────────────────────────────────────────
#
# 快照的四个函数各自守一条性质，写在一起是因为它们共用「一条内容一份」这一个
# 语义。`REPLACEABLE_ROLES` 不含 `'snapshot'` 是这四行的前提，见它的注释。


#: 写盘**之前**判「已经有一份」。存在的唯一目的是不产生孤儿文件：
#: 重抓时字节不同 → key 不同 → 写盘会写出一个没有任何行引用的新文件。
_HAS_SNAPSHOT_SQL = """
select 1 from attachments
 where item_id = :i and role = 'snapshot'
 limit 1
"""


#: 快照在详情清单里的排序位。**必须是显式的大值，不能是 0**：
#:
#: 快照行在 `run_fetch` 里写在媒体阶段之前（`steps._write_snapshot` 早于
#: `_download_media`），所以它的 `id` 比封面小；`sort_order` 再是 0 的话，
#: `order by sort_order, id` 会把快照排到封面**前面**，与 `_LIST_FOR_ITEM_SQL`
#: 的模型（封面 0、配图跟在后面）矛盾。真库上实测过这个错位：同 `sort_order`
#: 时详情清单变成 `['cover', 'snapshot', 'image']`，而生产路径（快照先插、
#: id 更小）会变成 `['snapshot', 'cover', 'image']`——快照排到了封面之前。
#:
#: 快照不是展示用媒体，固定排在所有附件之后。
#:
#: ## 为什么这个值不会污染封面选取
#:
#: `primary_media_id` 的排序是
#: `order by (role = 'cover') desc, sort_order, id limit 1`，**第一键是 role**，
#: 而快照的 role 是 `'snapshot'`——不管 `sort_order` 是 0 还是 32767，它都排在
#: 任何 `cover` 之后。第二个键只是用来在「没有 cover」时挑最小 `sort_order` 的
#: `image`，而快照不是 `image`（`role in ('cover','image')` 的 where 条件也把它
#: 排除在外）。所以大值既不影响封面选取，也不会让快照被误选成展示图。
#:
#: 取 `32767`（`smallint` 的正上限）：比任何现实中的配图序号大，又不会溢出。
#: 表里这一列是 `int`，所以真撞上 32768 张配图也不会报错，只是会排在快照之后
#: ——那种情况下「快照排最后」本来就是对的。
SNAPSHOT_SORT_ORDER: Final[int] = 32767


#: 条件插入：查与插在**同一条语句**里完成，中间没有时间窗。
#:
#: ## 为什么不是「先查后插」两条语句
#:
#: 本层走 `pg8000.native`，**不做事务管理**（每条语句执行后立即生效，见
#: `kb/store/usage.py` 的 docstring）。两条语句之间有一个窗口，而那个窗口的
#: 后果是一条**第二条快照行**——表里没有「同 item 同 role 唯一」的约束
#: （`0001_schema.sql` 只有 `attachments_item` 与 `attachments_key_uniq`，
#: 后者约束的是 `storage_key`），所以不会有任何东西拦住它。
#:
#: ## 为什么不是 `on conflict do update`
#:
#: 那是**替换**语义（新版盖旧版），而快照要的是首次写下后只读。
#:
#: ## `returning id` 的两种结果
#:
#: 有行 = 真的插进去了（`True`）；无行 = 已经有一份，什么都没发生（`False`）。
#: 调用方据返回值决定要不要清 `props.snapshotError`。
#:
#: ## `sort_order` 为什么是 `:ord` 而不是字面量
#:
#: 写成字面量 `0` 时它和封面的 `sort_order` 同级，而 `order by sort_order, id`
#: 的第二键（`id`）会把「先插入的快照」排到封面之前——真库上就是这么红的。
#: 走参数让这个值有**唯一来源**（`SNAPSHOT_SORT_ORDER`），也让
#: `tests/test_media_snapshot.py` 能在本机断言「SQL 里不许再出现写死的 0」。
_ADD_SNAPSHOT_SQL = """
insert into attachments
  (item_id, role, storage_key, mime, size_bytes, sha256, sort_order)
select :i, 'snapshot', :k, :m, :s, :sha, :ord
 where not exists (
   select 1 from attachments where item_id = :i and role = 'snapshot'
 )
returning id
"""


#: 取快照文件的那一行。**join `items` 且带 `deleted_at is null`**：软删的条目
#: 它的快照不该还能下载（回收站恢复之后又能了，因为 `deleted_at` 被清空）。
#:
#: `order by a.id desc limit 1`：表里没有唯一约束，万一有多行（并发写入的残余
#: 风险，见 `_ADD_SNAPSHOT_SQL`）时取最新那份，而不是让端点随机挑一份。
_SNAPSHOT_FOR_ITEM_SQL = """
select a.storage_key, a.mime, a.size_bytes, i.title
  from attachments a
  join items i on i.id = a.item_id
 where a.item_id = :i and a.role = 'snapshot' and i.deleted_at is null
 order by a.id desc
 limit 1
"""


#: 详情端点的附件清单。`order by sort_order, id`：封面是 `sort_order=0` 的
#: `cover`，配图按顺序跟在后面（与 `primary_media_id` 的口径一致），快照的
#: `sort_order` 是 `SNAPSHOT_SORT_ORDER`（大值）所以固定排在最后。
#:
#: **`id` 这个第二键不能单独承担「谁是第一」**：快照行在 `run_fetch` 里写在媒体
#: 阶段之前，`id` 比封面小，所以两个 `sort_order` 相等时它会排到封面**前面**
#: （真库上实测过）。顺序由 `sort_order` 决定，`id` 只用于兜平局。
_LIST_FOR_ITEM_SQL = """
select id, role, mime, size_bytes, created_at
  from attachments
 where item_id = :i
 order by sort_order, id
"""


def has_snapshot(conn: pg8000.native.Connection, item_id: int) -> bool:
    """这条内容是否已经有一份快照。

    **用途只有一个：写盘之前判一次。** 顺序是「查 → 压缩 → 写盘 → 条件插入」，
    查在最前面的唯一目的是不产生孤儿文件（重抓时字节可能不同 → key 不同 →
    写盘会写出一个没有任何行引用的新文件）。

    代价是一次额外往返；收益是重抓路径上零孤儿。并发安全由
    `kb/worker/loop.py` 的单线程串行保证（一次只跑一个 job），条件插入是第二道
    防线而不是第一道。
    """
    rows = conn.run(_HAS_SNAPSHOT_SQL, i=item_id)
    return bool(rows)


def add_snapshot(conn: pg8000.native.Connection, item_id: int, *, blob: Any) -> bool:
    """条件插入一行 `role='snapshot'`。`True` = 真的插进去了，`False` = 已有一份。

    `blob` 用 `Any` + `getattr` 而不是 `import kb.media.snapshot.SnapshotBlob`：
    与本文件其余部分同一条边界——store 层不认识媒体层的类型，两侧只靠
    「一行记录的字段」这个朴素契约耦合（`BlobLike` 的 docstring 记着这条）。
    """
    rows = conn.run(
        _ADD_SNAPSHOT_SQL,
        i=item_id,
        k=str(getattr(blob, "storage_key")),
        m=str(getattr(blob, "mime")),
        s=int(getattr(blob, "size_bytes")),
        sha=str(getattr(blob, "sha256")),
        # 排序位从常量来，不在 SQL 里写字面量：详情的顺序是产品行为，
        # 而写死的 `0` 会让快照与封面同级、再被 `id` 决定谁在前面（真库上红过）。
        ord=SNAPSHOT_SORT_ORDER,
    )
    if not rows:
        return False
    # 有行说明插入成功。值本身（新行的 id）调用方用不到，但不去读它会让
    # 「insert 成功了却返回 False」这种反常无法在测试里表达。
    return rows[0][0] is not None


def snapshot_for_item(
    conn: pg8000.native.Connection, item_id: int
) -> SnapshotRef | None:
    """取这条内容的快照引用（供下载端点）。查不到返回 `None`。

    `None` 覆盖四种情形，端点为它们返回同形的 404：没有快照行、条目已软删、
    条目根本不存在、有行但 join 不上（外键决定了第四种不可能，但 SQL 的形状
    决定了它不需要特判）。
    """
    rows = conn.run(_SNAPSHOT_FOR_ITEM_SQL, i=item_id)
    if not rows:
        return None
    row = rows[0]
    return SnapshotRef(
        storage_key=str(row[0]),
        mime=str(row[1]),
        size_bytes=int(str(row[2])),
        title="" if row[3] is None else str(row[3]),
    )


def list_for_item(conn: pg8000.native.Connection, item_id: int) -> list[AttachmentInfo]:
    """这条内容的全部附件（供 `GET /api/items/{id}` 的 `attachments` 键）。

    **永远返回列表**，没有附件时是 `[]`：详情端点的响应里这个键永远存在。
    省略键会逼前端写 `data.attachments || []`，而「永远给数组」让「有没有附件」
    变成 `length > 0` 一件事。

    不筛 role：封面、配图、快照、将来的文档都在这一个数组里，各自带 `role`。
    端点是「这条内容有哪些附件」这个问题的完整答案，筛是调用方的事。
    """
    rows = conn.run(_LIST_FOR_ITEM_SQL, i=item_id)
    out: list[AttachmentInfo] = []
    for row in rows:
        created = row[4]
        if not isinstance(created, datetime):
            # 理论上不会发生（`created_at` 是 `timestamptz not null default now()`）。
            # 假连接给了怪值时抛而不是塞一个假时间：一个错误的时间戳会让
            # 「按时间排序」这件事在界面上错得毫无线索。
            raise TypeError(f"期望 datetime，实际 {type(created).__name__}")
        out.append(
            AttachmentInfo(
                id=int(str(row[0])),
                role=str(row[1]),
                mime=str(row[2]),
                size_bytes=int(str(row[3])),
                created_at=created,
            )
        )
    return out
