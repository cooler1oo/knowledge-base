"""T03 / M2-08：`run_fetch` 的快照接线（纯单测，不碰库、不联网、不碰真磁盘）。

判据编号与设计 §15.2 的 T03 一致：本文件负责 1–9；第 10 / 11 条是既有文件
（`tests/test_media_worker.py`、`tests/test_worker_persist.py`、
`tests/test_failure_sources.py`）零改动仍全绿。

## 这个文件守的四条性质

| # | 性质 | 破了会怎样 |
|---|---|---|
| 1 | 快照写在媒体阶段**之前** | 一份 ≤8 MiB 的字节在内存里常驻 90 秒（媒体阶段的结构性上界） |
| 2 | 字节**不进** `kwargs` | 8 MiB 二进制进 jsonb，GIN 索引膨胀，而报错发生在 store 层（看起来像 store 的 bug） |
| 3 | 快照的任何失败都**不影响** `done` 与入队 | 「抓取成功了但条目一直显示处理中」或「一堆本来能读的条目被标成处理失败」 |
| 4 | `ok=False` 与 parsehub 路线**零动作** | 在不该存的时候存一张空壳快照 |

## 为什么用假连接而不是真库

本机没有 Postgres（`tests/conftest.py`），而这些性质全都与 SQL 的**执行顺序**
有关——顺序用一个记录 SQL 序列的假连接验得比真库更直接（真库只能验「最终状态」，
验不了「哪条语句先跑」）。
"""

from __future__ import annotations

import gzip
import inspect
import json
import sys
from datetime import datetime

import pytest

from kb.extract.normalize import ExtractResult, MediaItem
from kb.extract.router import ExtractOutcome
from kb.media import snapshot as snapshot_mod
from kb.worker import steps

ITEM_ID = 7
JOB_ID = 55
URL = "https://mp.weixin.qq.com/s/abc"
HTML = (
    "<html><head><title>一篇公众号文章</title></head><body>"
    + "<p>正文段落，重复很多次。</p>" * 120
    + "</body></html>"
).encode()

#: `mark_done` 的 SQL 片段。用它定位「这条 job 被标成功了」。
_MARK_DONE = "set state = 'done'"
#: `enqueue` 的 SQL 片段。
_ENQUEUE = "insert into jobs (item_id, step)"
#: 条件插入快照行的 SQL 片段。
_ADD_SNAPSHOT = "insert into attachments"
#: `set_snapshot_error` 的 SQL 片段。
_SET_ERROR = "props - 'snapshotError'"


class _Conn:
    """记录 `(sql, params)` 序列的假连接。按 SQL 内容返回答复。

    `calls` 与 `_Stage.calls` 共用同一个列表，所以「哪条 SQL 先跑、媒体阶段插在
    哪一步」可以按顺序断言（判据 1 需要）。
    """

    def __init__(
        self,
        calls: list[str],
        *,
        item_url: str | None = URL,
        has_snapshot: bool = False,
    ) -> None:
        self.calls = calls
        self._item_url = item_url
        self._has_snapshot = has_snapshot
        self.seen: list[tuple[str, dict[str, object]]] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        text = " ".join(sql.split())
        low = text.lower()
        self.seen.append((text, params))
        self.calls.append(f"sql:{low}")

        # jobs.counts（get_item 内部算处理状态）
        if low.startswith("select count(*)") and "from jobs" in low:
            return [[1, 0, 0, 0]]
        # items 详情（`_DETAIL_SQL`）：12 列
        if "from items i" in low and "i.id = :i" in low:
            if self._item_url is None:
                return []
            return [
                [
                    ITEM_ID,
                    "link",
                    self._item_url,
                    "标题",
                    None,
                    "mp.weixin.qq.com",
                    None,
                    None,
                    "unread",
                    datetime(2026, 11, 30),
                    None,
                    "{}",
                ]
            ]
        # domain_type_rules：查不到规则（绝大多数域名都是这个结果）
        if "from domain_type_rules" in low:
            return []
        # attachments.has_snapshot
        if "role = 'snapshot'" in low and low.startswith("select 1"):
            return [[1]] if self._has_snapshot else []
        # attachments.add_snapshot：`returning id`
        if low.startswith("insert into attachments"):
            return [[1]]
        return []

    # ── 断言用的查询接口 ────────────────────────────────────

    def snapshot_errors(self) -> list[str]:
        """写进 `props.snapshotError` 的所有非空原因。"""
        out: list[str] = []
        for sql, params in self.seen:
            if _SET_ERROR in sql:
                err = str(params.get("err", ""))
                if err:
                    out.append(err)
        return out

    def snapshot_cleared(self) -> bool:
        """有没有用空串清过 `props.snapshotError`（成功与「已有一份」都该清）。"""
        return any(
            _SET_ERROR in sql and str(params.get("err", "x")) == ""
            for sql, params in self.seen
        )


class _Extractor:
    """假抓取器。返回**真实契约类型** `ExtractOutcome`，不连网。"""

    def __init__(self, outcome: ExtractOutcome) -> None:
        self._outcome = outcome
        self.calls: list[str] = []

    async def __call__(self, url: str) -> ExtractOutcome:
        self.calls.append(url)
        return self._outcome


class _Stage:
    """假媒体阶段。`run` 把自己的位置记进共享的调用序列（判据 1 靠它）。"""

    def __init__(self, calls: list[str], *, item_id: int = ITEM_ID) -> None:
        self.calls = calls
        self.item_id = item_id
        self.runs = 0

    def run(self, specs: list[object], *, item_id: int) -> object:
        self.runs += 1
        self.calls.append("media_stage.run")
        from kb.media.models import MediaResult

        return MediaResult(stored=(), skipped=())


def _outcome(
    html: bytes = HTML,
    *,
    route: str = "article",
    ok: bool = True,
    media: list[MediaItem] | None = None,
):
    """造一条抓取结果。`ok=False` 时**没有** `data`（与真实现同构）。

    `media` 默认给一张图：没有 media 时 `_download_media` 会在
    `plan_attachments` 返回空之后直接 return，**`media_stage.run` 一次都不会被调**
    ——那样「快照写在媒体阶段之前」这条顺序判据就变成了空断言。
    """
    if not ok:
        return ExtractOutcome(ok=False, route=route, kind="link", error="抓取失败")
    if media is None:
        media = [MediaItem(role="image", url="https://x.invalid/a.jpg", ext="jpg")]
    return ExtractOutcome(
        ok=True,
        route=route,
        kind="article",
        data=ExtractResult(
            kind="article",
            title="一篇公众号文章",
            content_text="正文段落，重复很多次。",
            raw_url=URL,
            platform="微信公众号",
            media=media,
            html=html,
        ),
    )


def _run(
    conn: _Conn,
    *,
    outcome: ExtractOutcome,
    media_stage: object = None,
    media_root: object = None,
) -> _Extractor:
    extractor = _Extractor(outcome)
    steps.run_fetch(
        conn,
        ITEM_ID,
        JOB_ID,
        extractor=extractor,
        media_stage=media_stage,
        media_root=media_root,  # type: ignore[arg-type]
    )
    return extractor


# ── 判据 1：顺序（insert 快照 → 媒体阶段 → mark_done）──────────


def test_快照行写在媒体阶段之前且两者都在mark_done之前(tmp_path):
    """判据 1。用共享调用序列断言三条语句/动作的相对顺序。

    **为什么这个顺序不能反**：媒体阶段的结构性上界是 90 秒
    （`kb/media/persist.py` 的阶段闸门：单条 20 秒 × 20 张不可接受）。写在它
    之后等于让一份 ≤8 MiB 的原始字节 + 一份 ≤8 MiB 的压缩结果在内存里常驻
    整个阶段——字节在 `apply_extract` 之后就没有任何用处了。
    """
    calls: list[str] = []
    conn = _Conn(calls)
    stage = _Stage(calls)

    _run(conn, outcome=_outcome(), media_stage=stage, media_root=tmp_path)

    add_at = next(i for i, c in enumerate(calls) if _ADD_SNAPSHOT in c)
    media_at = calls.index("media_stage.run")
    done_at = next(i for i, c in enumerate(calls) if _MARK_DONE in c)

    assert add_at < media_at, "快照写在了媒体阶段之后（字节常驻 90 秒）"
    assert media_at < done_at, "媒体阶段不该跑到 mark_done 之后"
    assert stage.runs == 1
    # 磁盘上真的有一份能解开的 gzip（不是只写了库）
    written = [p for p in tmp_path.rglob("*.gz")]
    assert len(written) == 1
    assert gzip.decompress(written[0].read_bytes()) == HTML


def test_apply_extract先于快照写入(tmp_path):
    """顺序的另一半：条目先落库、快照后写。

    反过来（抓取刚返回就写快照）的话，`apply_extract` 抛异常时会留下
    「有快照行、条目还是空壳」，而那条 job 会被 `run_once` 记成 failed——
    快照成了失败任务留下的垃圾。
    """
    calls: list[str] = []
    conn = _Conn(calls)

    _run(conn, outcome=_outcome(), media_stage=None, media_root=tmp_path)

    apply_at = next(
        i
        for i, (sql, _p) in enumerate(conn.seen)
        if sql.lower().startswith("update items set title = :t")
    )
    add_at = next(
        i
        for i, (sql, _p) in enumerate(conn.seen)
        if sql.lower().startswith(_ADD_SNAPSHOT)
    )
    assert apply_at < add_at


# ── 判据 2：字节不进 kwargs ──────────────────────────────────


def test_字节不进kwargs也没有html键():
    """判据 2。`_outcome_to_kwargs` 逐键枚举，`html` 不在那七个键里。

    `props` 是 jsonb，混进一个 `bytes` 会在 `apply_extract` 内部的 `json.dumps`
    抛 `TypeError`——那是**运行期**才发生的事，且报错信息指向 store 层，看起来
    像 store 的 bug。所以这条要有机器判据而不是靠自觉。
    """
    kwargs = steps._outcome_to_kwargs(URL, _outcome())

    assert "html" not in kwargs
    assert not any(isinstance(v, (bytes, bytearray)) for v in kwargs.values())
    # 走一遍真实的序列化：这是 `apply_extract` 内部会做的事。
    dumped = json.dumps(kwargs, ensure_ascii=False)
    assert "html" not in dumped
    assert "正文段落" in dumped


def test_apply_extract收到的参数里没有字节日志(tmp_path):
    """判据 2 的行为版：真的跑一遍 `run_fetch`，检查喂给 `apply_extract` 的
    jsonb 参数（SQL 里的 `:p`）不是 bytes 且不含 html。"""
    calls: list[str] = []
    conn = _Conn(calls)

    _run(conn, outcome=_outcome(), media_root=tmp_path)

    apply_params = next(
        params
        for sql, params in conn.seen
        if sql.lower().startswith("update items set title = :t")
    )
    payload = json.loads(str(apply_params["p"]))
    assert isinstance(payload, dict)
    assert "html" not in payload
    assert all(not isinstance(v, (bytes, bytearray)) for v in payload.values())


# ── 判据 3：失败隔离（写盘 OSError）─────────────────────────


def test_写盘失败不影响done与入队(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """判据 3。假 `snapshot.write` 抛 `OSError("No space left on device")`：
    `run_fetch` 不抛、`mark_done` 与 `enqueue` 照常、媒体阶段照常，
    原因进 `props.snapshotError` 且带原始短语。

    这条钉的是「一个附件存不下不该让条目失败」（PRD M2-08-07，与 R8 媒体口径
    同一条）。若把 `except` 写在 `run_fetch` 体内直接 `return`，症状是
    「抓取成功了但条目一直显示处理中」——媒体阶段与 `mark_done` 全被跳过。
    """

    def boom(media_root: object, blob: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(steps.snapshot, "write", boom)
    calls: list[str] = []
    conn = _Conn(calls)
    stage = _Stage(calls)

    _run(conn, outcome=_outcome(), media_stage=stage, media_root=tmp_path)

    assert stage.runs == 1, "媒体阶段被快照的异常跳过了"
    assert any(_MARK_DONE in sql.lower() for sql, _p in conn.seen), "mark_done 没被调用"
    assert any(sql.lower().startswith(_ENQUEUE) for sql, _p in conn.seen), (
        "summarize 没入队"
    )
    errors = conn.snapshot_errors()
    assert len(errors) == 1
    assert "No space left on device" in errors[0]
    assert "快照写盘失败" in errors[0]
    # 没有写行：磁盘上没文件，库里的那一行也不该有
    assert not any(sql.lower().startswith(_ADD_SNAPSHOT) for sql, _p in conn.seen)


def test_落库失败也只看props(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """写盘成功但写行抛异常：原因记 `props.snapshotError`，任务照常 done。

    代价写清：磁盘上留一个孤儿文件（几十 KiB，由 R9 孤儿清理回收）。这是
    「不写行」的必然结果，而替代方案（把写盘也撤掉）会让「文件删了、行没了、
    原因也说不清」更糟。
    """

    def boom(conn: object, item_id: int, *, blob: object) -> bool:
        raise RuntimeError("DatabaseError: 连接断了")

    monkeypatch.setattr(steps.attachments_store, "add_snapshot", boom)
    calls: list[str] = []
    conn = _Conn(calls)

    _run(conn, outcome=_outcome(), media_root=tmp_path)

    errors = conn.snapshot_errors()
    assert errors and "快照落库失败" in errors[0]
    assert "DatabaseError" in errors[0]
    assert any(_MARK_DONE in sql.lower() for sql, _p in conn.seen)


# ── 判据 4：超 2 MiB 闸门 ───────────────────────────────────


def test_超闸门不写盘不写行但记具体数字(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """判据 4。`pack` 返回 `blob=None, size_bytes=3145728` →
    不写盘、不写行，`props.snapshotError` 同时带**实际大小**与**上限**。

    两个数字都要有：只说「太大了」用户无法判断该不该清理，只说大小则不知道
    标准在哪。条目状态仍然是 done——它是保险丝，不是失败。
    """
    monkeypatch.setattr(
        steps.snapshot,
        "pack",
        lambda html, *, item_id: snapshot_mod.PackResult(blob=None, size_bytes=3145728),
    )
    writes: list[object] = []
    monkeypatch.setattr(steps.snapshot, "write", lambda root, blob: writes.append(blob))
    calls: list[str] = []
    conn = _Conn(calls)

    _run(conn, outcome=_outcome(), media_root=tmp_path)

    assert writes == [], "超闸门还写盘了"
    assert not any(sql.lower().startswith(_ADD_SNAPSHOT) for sql, _p in conn.seen)
    errors = conn.snapshot_errors()
    assert len(errors) == 1
    assert "3145728" in errors[0]
    assert "2097152" in errors[0]
    assert any(_MARK_DONE in sql.lower() for sql, _p in conn.seen)


# ── 判据 5：字节释放（源码守卫 + 行为版）────────────────────


def test_源码里html置空早于download_media():
    """判据 5（主判据，源码守卫）。`html = b""` 必须在 `_download_media(` 之前。

    这是本设计的**内存契约**，不是风格问题：`_download_media` 最多跑 90 秒，
    而字节在那之后没有任何用处。行为版的 `gc.get_referrers` 依赖 CPython 引用
    计数细节（不作为必过判据），这条源码守卫才是。
    """
    source = inspect.getsource(steps.run_fetch)

    release = source.index('html = b""')
    download = source.index("_download_media(")
    snapshot_at = source.index("_write_snapshot(")

    assert snapshot_at < release < download, (
        "顺序必须是 _write_snapshot → html = b'' → _download_media"
    )


def test_媒体阶段被调用时快照字节已放手(tmp_path):
    """判据 5 的行为版：`media_stage.run` 真的跑起来的那一刻，`run_fetch` 的局部
    变量 `html` 已经是 `b""`。

    ## 为什么这条要用 `sys._getframe()` 读栈帧

    断言「`media_stage` 被调用时字节已放手」只有一个可靠的观察点：调用发生的那
    一瞬间 `run_fetch` 里的 `html` 是什么。写成「收集一个列表、事后断言它为空」
    是**死断言**——那个列表如果没人 append，断言永远通过；如果有人 append 了别的
    东西，它验的又不是字节。上一版就是这样（`assert seen == []`，而 `seen` 全文
    从未被写过）。所以这里从假 `media_stage.run` 里向上找 `run_fetch` 的帧，直接
    读它的局部变量。

    这个手法不依赖 GC/引用计数实现（`gc.get_referrers` 那种判据在 PyPy 上无效），
    也不依赖注释与 docstring 的自觉。
    """
    observed: list[object] = []
    calls: list[str] = []
    conn = _Conn(calls)

    class _PeekStage:
        """假媒体阶段：真的会被调用（`_outcome()` 默认带一张图，`specs` 非空），
        并在调用的**那一刻**把 `run_fetch` 的局部 `html` 记下来。"""

        media_root = tmp_path

        def run(self, specs: list[object], *, item_id: int) -> object:
            calls.append("media_stage.run")
            frame = sys._getframe()
            while frame is not None and frame.f_code.co_name != "run_fetch":
                frame = frame.f_back
            assert frame is not None, "调用栈里没有 run_fetch，这条用例的前提不成立"
            # `<缺失>` 是一个**故意写出来的第三种取值**：若 `html` 被改了名，
            # 这条会红而不是静默通过。
            observed.append(frame.f_locals.get("html", "<缺失>"))
            from kb.media.models import MediaResult

            return MediaResult(stored=(), skipped=())

    steps.run_fetch(
        conn,
        ITEM_ID,
        JOB_ID,
        extractor=_Extractor(_outcome()),
        media_stage=_PeekStage(),
        media_root=tmp_path,
    )

    # `calls` 与假连接共用（记 SQL），所以按计数判「媒体阶段真的跑了」。
    assert calls.count("media_stage.run") == 1, "媒体阶段没被调用，这条用例什么都没验"
    assert observed == [b""], f"媒体阶段跑的时候 run_fetch 里还留着字节：{observed!r}"
    # 磁盘上那份仍是真的、能解开的快照（字节放手不等于没存下来）。
    written = list(tmp_path.rglob("*.gz"))
    assert len(written) == 1
    assert gzip.decompress(written[0].read_bytes()) == HTML


def test_take_html对非dataclass的假实现原样返回():
    """`_take_html` 的兜底：用例里的假实现可能不是 dataclass，`replace()` 对它
    会抛 `TypeError`，而 `run_once` 会把它收成 job 失败——那是一条与快照无关
    的任务被快照拖红。
    """

    class _FakeData:
        html = b"raw-bytes"

    class _FakeOutcome:
        data = _FakeData()

    html, returned = steps._take_html(_FakeOutcome())

    assert html == b"raw-bytes"
    assert returned is not None
    assert returned.data.html == b"raw-bytes", "非 dataclass 时原样返回，不抛"


def test_take_html对空字节返回空且不造新对象():
    """没有字节时连 `replace` 都不做（省一次对象构造，也让「没有快照」这条
    路径完全没有快照相关的副作用）。"""
    outcome = _outcome(b"")

    html, returned = steps._take_html(outcome)

    assert html == b""
    assert returned is outcome


# ── 判据 6：parsehub 成功零快照 ────────────────────────────


def test_parsehub路线成功时零快照(tmp_path):
    """判据 6 / 验收 A3。`ExtractOutcome(ok=True, route="parsehub", ...)` 且
    `html=b""` → 没有任何 `attachments` insert、`props.snapshotError` 未被写。

    **判据是字节非空，不是 route 名**：`run_fetch` 里不出现 `ROUTE_ARTICLE`。
    若哪天有人给 `normalize_payload()` 也填 `html`，parsehub 条目会开始存快照，
    而这条用例会当场红——它把「要不要给平台条目存快照」这个决定挡在门外。
    """
    calls: list[str] = []
    conn = _Conn(calls)
    outcome = ExtractOutcome(
        ok=True,
        route="parsehub",
        kind="video",
        data=ExtractResult(
            kind="video",
            title="一条抖音",
            content_text="",
            raw_url="https://v.douyin.com/abc/",
            platform="douyin",
            html=b"",
        ),
    )

    _run(conn, outcome=outcome, media_root=tmp_path)

    assert not any(sql.lower().startswith(_ADD_SNAPSHOT) for sql, _p in conn.seen)
    assert conn.snapshot_errors() == [], "parsehub 路线不该写快照原因"
    assert not conn.snapshot_cleared(), "连清空都不该做（这条路径没参与快照）"
    assert list(tmp_path.rglob("*.gz")) == []


# ── 判据 7：已有一份时不写盘、清掉旧原因 ────────────────────


def test_已有一份时跳过写盘并清掉上次的原因(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """判据 7。「一条一份、首次写入后只读」：`has_snapshot` 为真 →
    `snapshot.write` 一次都不调（避免孤儿文件），并清掉上次的 `snapshotError`。

    为什么要清：上一次可能是「写盘失败」，这一次发现已经有一份了（比如另一次
    抓取补上了），那条旧原因留在库里就是假信息，而它会随 `/api/items/{id}` 出去。
    """
    writes: list[object] = []
    monkeypatch.setattr(steps.snapshot, "write", lambda root, blob: writes.append(blob))
    packs: list[int] = []
    real_pack = steps.snapshot.pack
    monkeypatch.setattr(
        steps.snapshot,
        "pack",
        lambda html, *, item_id: (
            packs.append(item_id),
            real_pack(html, item_id=item_id),
        )[1],
    )
    calls: list[str] = []
    conn = _Conn(calls, has_snapshot=True)

    _run(conn, outcome=_outcome(), media_root=tmp_path)

    assert writes == [], "已有一份时不该写盘（会留下孤儿文件）"
    assert packs == [], "已有一份时连压缩都不必做"
    assert conn.snapshot_cleared(), "没有清掉上次的错误键"
    assert conn.snapshot_errors() == []


# ── 判据 8：没有媒体目录 ────────────────────────────────────


def test_没有媒体目录时只记原因不写快照():
    """判据 8。`media_root=None` 且 `media_stage=None` → 不写快照，
    `props.snapshotError` 含「没有媒体目录」，`mark_done` 照常。

    生产路径必然有 `media_stage`（`kb/worker/__main__.py` 无条件构造），所以
    这条只在**用例**与**手工脚本**里出现。为了让它不静默，设计要求留一句话
    ——那句话会随 `/api/items/{id}` 一起暴露出去，排障的人能看到。
    """
    calls: list[str] = []
    conn = _Conn(calls)

    _run(conn, outcome=_outcome(), media_stage=None, media_root=None)

    errors = conn.snapshot_errors()
    assert len(errors) == 1
    assert "没有媒体目录" in errors[0]
    assert any(_MARK_DONE in sql.lower() for sql, _p in conn.seen), "mark_done 也要照常"


def test_media_root从media_stage上取(tmp_path):
    """`run_fetch(media_root=None)` 时从 `media_stage.media_root` 取。

    这是「生产不用传新参数、`run_once` 那一行不用改」的机制：`MediaStage` 是
    frozen dataclass 且 `media_root` 是公开字段。
    """
    calls: list[str] = []
    conn = _Conn(calls)
    stage = _Stage(calls)
    stage.media_root = tmp_path  # type: ignore[attr-defined]

    _run(conn, outcome=_outcome(), media_stage=stage, media_root=None)

    written = list(tmp_path.rglob("*.gz"))
    assert len(written) == 1, "没有从 media_stage 上取到 media_root"


# ── 判据 9：`ok=False` 零动作 ───────────────────────────────


def test_抓取失败时快照三个动作一次都不发生(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """判据 9 / 判据 3 的另一半。`ok=False` 时 `has_snapshot` / `pack` / `write`
    三个调用计数全为 0。

    为什么它天然成立而不是靠 `if`：`if not outcome.ok: return` 就在快照那段之前
    两行。这条用例钉住那个位置关系——若有人把快照那段挪到失败分支之前，这里红。
    """
    touched: list[str] = []
    monkeypatch.setattr(
        steps.attachments_store,
        "has_snapshot",
        lambda conn, item_id: touched.append("has_snapshot") or False,
    )
    monkeypatch.setattr(
        steps.snapshot,
        "pack",
        lambda html, *, item_id: touched.append("pack"),
    )
    monkeypatch.setattr(
        steps.snapshot, "write", lambda root, blob: touched.append("write")
    )
    calls: list[str] = []
    conn = _Conn(calls)

    _run(conn, outcome=_outcome(ok=False), media_root=tmp_path)

    assert touched == [], f"失败路径碰了快照：{touched}"
    assert conn.snapshot_errors() == []
    assert any("state = 'failed'" in sql.lower() for sql, _p in conn.seen)


def test_纯文字条目不入快照(tmp_path):
    """没有 URL 的条目在取 URL 那一步就 return 了（`run_fetch` 的第一段）。"""
    calls: list[str] = []
    conn = _Conn(calls, item_url=None)

    _run(conn, outcome=_outcome(), media_root=tmp_path)

    assert not any(sql.lower().startswith(_ADD_SNAPSHOT) for sql, _p in conn.seen)
    assert list(tmp_path.rglob("*.gz")) == []
