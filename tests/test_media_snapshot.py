"""T02 / M2-08：压缩、落盘与附件行的**纯单测**（不碰库、不联网）。

判据编号与设计 §15.2 的 T02 一致。本文件负责 1–6（纯单测）与 10 的 SQL 形状版；
7 / 8 / 9 / 10 的真库版在 `tests/test_store_attachments_pg.py`，11 是
`python -m tools.eng_checks --arch`。

## 为什么第 6 条（`REPLACEABLE_ROLES`）必须是纯单测

那条性质的真库用例（`tests/test_store_attachments_pg.py` 里「只替换 cover 与
image 不动其他 role」）在**本机全部跳过**——没有 Postgres。一条只在平板上跑的
用例挡不住开发机上的一行改动，而那一行改动的后果是「重试一次永久失去快照」，
且**没有任何东西会报错**（`_REPLACE_SQL` 用 `role = any(:roles)` 过滤，多一个
值只是过滤范围变大）。所以这条要有本机就能跑的红线。
"""

from __future__ import annotations

import gzip
import json
import os
import re

import pytest

from kb.media import layout, snapshot
from kb.store import attachments as attachments_store
from kb.store import items as items_store

#: 一段「像网页」的字节。用它而不是随机字节：压缩要真的有效，`size_bytes`
#: 才有意义（随机字节压不动，2 MiB 闸门的用例另有用例专门造）。
PAGE = (
    "<html><body>" + "<p>正文段落，重复很多次。</p>" * 200 + "</body></html>"
).encode()

ITEM_ID = 7


# ── 判据 1：`mtime=0` 让压缩成为输入的纯函数 ──────────────────


def test_pack两次调用得到相同的key与sha():
    """判据 1。同一份字节压两次 → `storage_key` 与 `sha256` 完全相同。

    `gzip.compress()` 默认把**当前时间**写进 gzip 头，于是同一份 HTML 在两次
    不同的秒数里压缩得到不同字节：sha256 不同 → storage_key 不同 →
    `write_bytes` 的「已存在就跳过」永不命中 → 重跑一次多一个没人引用的孤儿文件。

    这条红了只有两种可能：`mtime=0` 被删了，或者压缩级别被改成不确定的实现。
    """
    first = snapshot.pack(PAGE, item_id=ITEM_ID)
    second = snapshot.pack(PAGE, item_id=ITEM_ID)

    assert first.blob is not None and second.blob is not None
    assert first.blob.storage_key == second.blob.storage_key
    assert first.blob.sha256 == second.blob.sha256
    assert first.blob.data == second.blob.data, "两次压缩的字节必须完全相同"


def test_不同item的同一份字节得到不同的key():
    """`layout.storage_key` 混入 `item_id` 的理由（`attachments_key_uniq` 是
    **全局**唯一索引）：两个条目抓到一模一样的页面时，不能撞同一个 key。

    反过来说，如果这里相等，第二条内容的快照会永远写不进去（唯一索引冲突），
    而那条内容看起来就是「抓完了但没有快照」。
    """
    a = snapshot.pack(PAGE, item_id=1)
    b = snapshot.pack(PAGE, item_id=2)

    assert a.blob is not None and b.blob is not None
    assert a.blob.storage_key != b.blob.storage_key
    assert a.blob.sha256 == b.blob.sha256, "内容相同 → 指纹相同（这是对的性质）"


# ── 判据 2：size_bytes 记压缩后，且解压回来逐字节相同（A1 的纯单测版）──


def test_size_bytes等于gzip压缩后的长度():
    """判据 2（前半）。`size_bytes` 是**压缩后**字节——磁盘占用与备份体积的
    唯一口径。记原始大小会让磁盘告警与备份增量两件事同时高估。
    """
    expected = len(gzip.compress(PAGE, compresslevel=snapshot.GZIP_LEVEL, mtime=0))

    result = snapshot.pack(PAGE, item_id=ITEM_ID)

    assert result.size_bytes == expected
    assert result.blob is not None
    assert result.blob.size_bytes == expected
    assert result.size_bytes != len(PAGE), "夹具要能区分压缩前后的大小"


def test_落盘后的文件解压回来与原始字节逐字节相同(tmp_path):
    """判据 2（后半）。**这是验收 A1 的纯单测版**：写进磁盘的那份 gzip 解开之后
    与抓取到的字节逐字节相同（不做任何编码转换）。
    """
    packed = snapshot.pack(PAGE, item_id=ITEM_ID)
    assert packed.blob is not None

    snapshot.write(tmp_path, packed.blob)

    on_disk = (tmp_path / packed.blob.storage_key).read_bytes()
    assert on_disk == packed.blob.data, "磁盘上的字节与 blob 里的字节不一致"
    assert gzip.decompress(on_disk) == PAGE
    assert len(on_disk) == packed.blob.size_bytes, (
        "size_bytes 与磁盘上的文件大小必须一致"
    )


# ── 判据 3：key 的形状 ────────────────────────────────────────


def test_storage_key匹配既有的key正则且后缀是gz():
    """判据 3。`storage_key` 必须过 `layout.KEY_RE`。

    后缀只能是 `gz`（1–5 个 `[a-z0-9]`），不能是 `html.gz`——那个点不在正则里，
    而那个正则就是 `/api/media/{key}` 路径穿越的唯一防线。
    """
    result = snapshot.pack(PAGE, item_id=ITEM_ID)

    assert result.blob is not None
    key = result.blob.storage_key
    assert layout.KEY_RE.fullmatch(key) is not None
    assert layout.is_valid_key(key) is True
    assert key.endswith(".gz")
    assert "html" not in key, "后缀不能是 html.gz：那会让 KEY_RE 失配"


def test_mime是octet_stream():
    """落库的 mime 只有这一个合法取值（§3.2）：`application/gzip` 不在 CHECK 里，
    而加它需要一次不满足迁移规则第 3 条的迁移。
    """
    result = snapshot.pack(PAGE, item_id=ITEM_ID)

    assert result.blob is not None
    assert result.blob.mime == "application/octet-stream"
    assert snapshot.MIME == "application/octet-stream"


# ── 判据 4：2 MiB 闸门 ───────────────────────────────────────


def test_压不动的三MiB字节超闸门且不产出blob():
    """判据 4。`os.urandom` 压不动（高熵），3 MiB 压完仍 > 2 MiB → `blob is None`。

    闸门判在**压缩之后**：压缩前判原始大小没有意义（8 MiB 的原始 HTML 压完常常
    只有 100 KiB）。`size_bytes` 仍要有值——它就是写进 `props.snapshotError` 的
    那个具体数字。
    """
    payload = os.urandom(3 * 1024 * 1024)

    result = snapshot.pack(payload, item_id=ITEM_ID)

    assert result.blob is None
    assert result.size_bytes > snapshot.MAX_GZ_BYTES
    assert snapshot.MAX_GZ_BYTES == 2 * 1024 * 1024


def test_闸门是大于而不是大于等于(monkeypatch: pytest.MonkeyPatch):
    """判据 4 的边界方向。上限本身**允许**通过，超一个字节才拦。

    用 `monkeypatch` 把上限调成「这份输入压缩后的精确长度」来验边界：等于上限
    → 有 blob；上限比它小 1 → `blob is None`。写成 `>=` 会让恰好 2 MiB 的页面
    永远存不下来，而那种页面正是最需要快照的长文。

    顺带钉住三个实现细节（同一处代码）：`size > MAX_GZ_BYTES`、`mtime=0`、
    `compresslevel=GZIP_LEVEL`。改任何一个都会让「同输入同 key」这条性质失效。
    """
    import inspect

    packed = snapshot.pack(PAGE, item_id=ITEM_ID)
    assert packed.blob is not None
    exact = packed.size_bytes

    monkeypatch.setattr(snapshot, "MAX_GZ_BYTES", exact)
    assert snapshot.pack(PAGE, item_id=ITEM_ID).blob is not None, "等于上限被拦了"

    monkeypatch.setattr(snapshot, "MAX_GZ_BYTES", exact - 1)
    over = snapshot.pack(PAGE, item_id=ITEM_ID)
    assert over.blob is None, "超一个字节没被拦"
    assert over.size_bytes == exact, "超闸门时 size_bytes 仍要有值（它进 props）"

    source = inspect.getsource(snapshot.pack)
    assert "size > MAX_GZ_BYTES" in source, "比较符号被改成了 >= 或 <，方向不明"
    assert "mtime=0" in source, "mtime 不是 0，压缩不再是纯函数"
    assert "compresslevel=GZIP_LEVEL" in source


def test_空字节不产出blob():
    """没有字节 = 这条没有可存的页面。写一份 20 字节的空 gzip 进去，只会让
    列表里多一个点了没内容的链接。"""
    result = snapshot.pack(b"", item_id=ITEM_ID)

    assert result.blob is None
    assert result.size_bytes == 0


# ── 判据 5：不许走 `store_bytes`（那条路按 mime 查扩展名）──────


def test_MIME_EXT里没有octet_stream的映射():
    """判据 5。`layout.MIME_EXT` 里**没有** `application/octet-stream`。

    这是「快照不许走 `encode_bytes` / `store_bytes`」的机器证据：那条通用落盘
    路径会经 `ext_for_mime` 查表，查不到就拒——而快照的 mime 恰好查不到，所以
    它只能走 `snapshot.write` 这条自己派生 key 的路。
    """
    assert "application/octet-stream" not in layout.MIME_EXT
    assert layout.ext_for_mime("application/octet-stream") is None


# ── 判据 6：`REPLACEABLE_ROLES` 逐字不变（本机可跑的红线）─────


def test_可替换角色元组逐字等于cover与image():
    """判据 6。**逐字断言**，不是 `'snapshot' not in REPLACEABLE_ROLES`。

    为什么写死两个字符串而不是只查 `not in`：只查 `not in` 时，把元组改成
    `('cover', 'image', 'doc')` 照样绿，而 `doc`（上传的文件）被 fetch 重跑删掉
    是另一条同等严重的退化。这条要钉的是「只有这两种 role 会被整体替换」。
    """
    assert attachments_store.REPLACEABLE_ROLES == ("cover", "image")


def test_snapshot不在可替换角色里():
    """判据 6 的第二半，单独一条是为了让失败信息直接说出后果。

    如果 `'snapshot'` 进了这个元组：任何一次 fetch 重跑都会
    `_download_media` → `replace_for_item` → **删掉已有的快照行**；而快照写入在
    媒体阶段之**前**，于是同一次 fetch 里先写快照、再被删掉——条目重试一次就
    永久失去「最初那一版」。
    """
    assert snapshot.ROLE not in attachments_store.REPLACEABLE_ROLES
    assert "snapshot" not in attachments_store.REPLACEABLE_ROLES


# ── 判据 10 的纯单测版：`set_snapshot_error` 的三态 SQL ────────


class _Conn:
    """只记录 SQL 与参数的假连接。"""

    def __init__(self) -> None:
        self.seen: list[tuple[str, dict[str, object]]] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        self.seen.append((" ".join(sql.split()), params))
        return []


def test_非空原因走写入_空串走删键():
    """判据 10 的 SQL 形状版（真库版在 `tests/test_store_attachments_pg.py`）。

    三态形态与 `set_media_props` 完全一致：`case when :err = ''` 时**删键**，
    否则 `||` 写入。`||` 只覆盖同名键、不删旧键，所以成功路径必须显式
    `props - 'snapshotError'`——不删的话修好一次之后库里永远留着上一次的原因。
    """
    conn = _Conn()

    items_store.set_snapshot_error(conn, 7, "快照写盘失败：OSError")
    items_store.set_snapshot_error(conn, 7, "")

    assert len(conn.seen) == 2
    write_sql, write_params = conn.seen[0]
    clear_sql, clear_params = conn.seen[1]

    # 两次调用用的是同一条 SQL（一个 `case` 管三态），参数不同。
    assert write_sql == clear_sql
    assert "props - 'snapshotError'" in write_sql, "空串分支没有删键"
    assert "cast(:e as jsonb)" in write_sql
    assert write_params["err"] == "快照写盘失败：OSError"
    assert json.loads(str(write_params["e"])) == {
        "snapshotError": "快照写盘失败：OSError"
    }
    assert clear_params["err"] == ""
    assert write_params["i"] == 7


def test_原因串按json序列化不是拼字符串():
    """原因里可能出现引号、反斜杠（异常文本里有 Windows 路径）。走 `json.dumps`
    让它们变成转义序列，而不是把 jsonb 弄坏。"""
    conn = _Conn()

    items_store.set_snapshot_error(conn, 7, '路径 C:\\x "引号" 结尾')

    _sql, params = conn.seen[0]
    payload = json.loads(str(params["e"]))
    assert payload["snapshotError"] == '路径 C:\\x "引号" 结尾'


# ── 条件插入的 SQL 形状（真库版是同文件的 7 / 8 条）─────────────


class _InsertConn:
    """`add_snapshot` 的假连接：按 `returning` 的结果模拟「插进去了 / 已有一份」。"""

    def __init__(self, *, inserted: bool) -> None:
        self._inserted = inserted
        self.seen: list[tuple[str, dict[str, object]]] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        self.seen.append((" ".join(sql.split()), params))
        return [[1]] if self._inserted else []


def _blob():
    packed = snapshot.pack(PAGE, item_id=ITEM_ID)
    assert packed.blob is not None
    return packed.blob


def test_条件插入是一条语句里查与插():
    """判据 7 的形状版。SQL 里必须同时有 `insert into attachments` 与
    `where not exists`——分成两条语句就有一个时间窗，而窗口的后果是**第二条
    快照行**（表里没有「同 item 同 role 唯一」的约束能拦住它）。
    """
    conn = _InsertConn(inserted=True)

    ok = attachments_store.add_snapshot(conn, ITEM_ID, blob=_blob())

    assert ok is True
    sql, params = conn.seen[0]
    assert sql.lower().startswith("insert into attachments")
    assert "where not exists" in sql
    assert "role = 'snapshot'" in sql
    assert "returning id" in sql
    assert params["i"] == ITEM_ID
    assert params["m"] == "application/octet-stream"
    assert params["sha"] == _blob().sha256


def test_returning没有行说明已有一份():
    """判据 7 的形状版（后半）。无行 = 已经有一份，什么都没发生。"""
    conn = _InsertConn(inserted=False)

    ok = attachments_store.add_snapshot(conn, ITEM_ID, blob=_blob())

    assert ok is False


def test_has_snapshot只看有没有行():
    """`has_snapshot` 的用途只有一个：写盘之前判「已经有一份」，避免孤儿文件。"""
    empty = _InsertConn(inserted=False)
    one = _InsertConn(inserted=True)

    assert attachments_store.has_snapshot(empty, ITEM_ID) is False
    assert attachments_store.has_snapshot(one, ITEM_ID) is True
    sql, params = one.seen[0]
    assert "role = 'snapshot'" in sql
    assert "limit 1" in sql
    assert params["i"] == ITEM_ID


def test_snapshot_for_item的SQL带软删守卫():
    """判据 8 的形状版。`join items` 且 `deleted_at is null` 必须在 SQL 里：
    软删条目的快照不该还能下载（回收站恢复之后又能了）。
    """
    conn = _InsertConn(inserted=False)

    assert attachments_store.snapshot_for_item(conn, ITEM_ID) is None

    sql, params = conn.seen[0]
    assert "join items i on i.id = a.item_id" in sql
    assert "i.deleted_at is null" in sql
    assert "order by a.id desc" in sql
    assert "limit 1" in sql
    assert params["i"] == ITEM_ID


# ── 收口 ①：`pack()` 的契约是「对 bytes 输入不抛」，非 bytes 抛 TypeError ──
#
# 这一组替代原来那句一刀切的「**不抛异常**」。QA 在
# `tests/test_qa_m208_snapshot_adversarial.py` 里也有 `str` 输入抛 TypeError 的
# 一条（那条是「如实记录实现边界」）；这里不重复它，补的是另两件：
# ① `int` 也一样（不是只有 `str` 特殊）；② docstring 与实现同向（旧说法必须消失）。


def test_pack对str与int都抛TypeError():
    """契约的后半：非 `bytes` 的真值输入**抛** `TypeError`，这是故意的。

    为什么故意（而不是吞成 `PackResult(None, 0)`）：本项目一贯立场是「宽容只会
    把 bug 藏起来」（`kb/store/attachments.py` 拒绝 `on conflict do nothing`、
    `layout.storage_key` 不校验 sha 长度）。静默吞掉的话，「有人把字符串传到本该
    传字节的地方」表现为**这条内容静悄悄没有快照**——没有日志、没有
    `props.snapshotError`、界面上就是一条普通条目。

    生产路径到不了这里：`steps._take_html` 先用 `isinstance(raw, bytes)` 过滤。
    """
    for bad in ("字符串", 123, 3.5, object()):
        with pytest.raises(TypeError):
            snapshot.pack(bad, item_id=ITEM_ID)  # type: ignore[arg-type]


def test_pack对bytes输入永不抛():
    """契约的前半：只要是 `bytes`（含缓冲协议对象），四种结果里必有一种，不抛。

    这条与上一条配对才完整：只写「抛 TypeError」会让「给 `bytes` 也抛」的实现
    照样绿（那就把契约收得比设计还窄，`_write_snapshot` 会开始丢快照）。
    """
    for good in (b"", b"x", PAGE, bytearray(PAGE), os.urandom(2 * 1024 * 1024)):
        result = snapshot.pack(good, item_id=ITEM_ID)  # type: ignore[arg-type]
        assert isinstance(result, snapshot.PackResult)


def test_pack的docstring不再声称对什么都安全():
    """docstring 必须与实现同向：旧版那句「**不抛异常**」是错的（实测 `str` 抛）。

    这条是**文档即判据**：一个写着「不用包 try」的 docstring 会让调用方真的不包，
    而失败现场会出现在别处。所以断言三件事：新契约那句话在、旧的一刀切说法不在、
    `TypeError` 这个名字出现（写明它是故意的）。
    """
    doc = snapshot.pack.__doc__ or ""

    assert "对 `bytes` 输入不抛异常" in doc
    assert "闸门。**不抛异常" not in doc, "旧的一刀切说法还在"
    assert "TypeError" in doc
    assert "故意的" in doc


# ── 真库抓到的 sort_order bug 的本机防线 ─────────────────────
#
# ## 那个 bug 长什么样
#
# `_ADD_SNAPSHOT_SQL` 原来把 `sort_order` 写死成字面量 `0`，而详情清单的排序是
# `order by sort_order, id`。快照行在 `run_fetch` 里写在媒体阶段**之前**
# （`steps._write_snapshot` 早于 `_download_media`），所以它的 `id` 比封面小：
# 两个 `sort_order` 都是 0 时，第二键 `id` 把快照排到封面**前面**，详情清单变成
# `['snapshot', 'cover', 'image']`。
#
# ## 为什么本机必须有防线
#
# 只有真库会红（`tests/test_store_attachments_pg.py::test_list_for_item按
# sort_order输出且不含storage_key`），而本机没有 Postgres——那条永远 skip。
# 下面四条都是**纯单测**：它们不验 PG 的排序语义，验的是「那一行 SQL 的参数来自
# 常量、且常量不是 0」这个**根因**。改回字面量 0 时本机就红。


def test_快照的sort_order是显式大值而不是0():
    """`SNAPSHOT_SORT_ORDER` 必须是一个**明显大于配图序号**的值。

    门槛写 `> 1000` 而不是 `!= 0`：`1` 也「不是 0」，但它会让「20 张配图」那种
    内容里的快照排到第 2 位——而快照不是展示用媒体，它该排在所有附件之后。
    """
    assert attachments_store.SNAPSHOT_SORT_ORDER > 1000
    assert attachments_store.SNAPSHOT_SORT_ORDER == 32767


def test_条件插入SQL里sort_order走参数而不是字面量0():
    """根因判据：SQL 文本里 `sort_order` 那一列的值必须是 `:ord`。

    这条同时钉住两件事：
    1. `":ord"` 出现（值来自参数 → 唯一来源是常量）；
    2. **不存在** `, 0)` 这种把最后一列写成 0 的形状（也就是那个 bug 的写法）。

    第 2 条不能写成「`0` 不出现」：`select 1 from attachments` 里有 1，别的列里
    也可能有数字。所以只针对 `sort_order` 那一列的**位置**：`select` 列表的末位。
    """
    sql = attachments_store._ADD_SNAPSHOT_SQL  # noqa: SLF001
    collapsed = " ".join(sql.split())

    assert ":ord" in collapsed
    assert "sort_order)" in collapsed
    # bug 的形状：`..., :sha, 0`（最后一列是字面量 0）
    assert ", 0)" not in collapsed, "sort_order 又被写成字面量 0 了"
    assert not re.search(r",\s*0\s*\n?\s*where", collapsed), "sort_order 是字面量 0"
    # `select` 行的最后一个值必须是 `:ord`
    select_line = next(
        line for line in collapsed.split(" where ") if "select :i, 'snapshot'" in line
    )
    assert select_line.strip().endswith(":ord")


def test_add_snapshot传给SQL的sort_order就是常量():
    """把 SQL 与常量接起来：`add_snapshot` 实际传的 `:ord` 必须等于常量。

    上一条只验 SQL 文本，这一条验调用点——两处只要有一处漂了（SQL 改成 `:ord`
    但调用方传 0，或反之），本条就红。
    """
    conn = _InsertConn(inserted=True)

    attachments_store.add_snapshot(conn, ITEM_ID, blob=_blob())

    _sql, params = conn.seen[0]
    assert params["ord"] == attachments_store.SNAPSHOT_SORT_ORDER


def test_primary_media_id的SQL把快照排除在外():
    """`SNAPSHOT_SORT_ORDER` 的大值不会污染封面选取——**因为它根本进不了候选**。

    `primary_media_id` 的 where 是 `role in ('cover','image')`：快照的 role 是
    `'snapshot'`，再大的 `sort_order` 也进不来。这条钉住那个过滤条件，免得哪天
    有人为了「顺便支持快照缩略图」把它放宽成 `role in ('cover','image','snapshot')`
    ——那时 `primary_media` 会指向一份 gzip 字节，卡片显示成破图。
    """
    conn = _InsertConn(inserted=False)

    attachments_store.primary_media_id(conn, ITEM_ID)

    sql, _params = conn.seen[0]
    assert "role in ('cover', 'image')" in sql
    assert "snapshot" not in sql
