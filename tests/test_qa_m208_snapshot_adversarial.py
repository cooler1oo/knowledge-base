"""QA 独立复验（M2-08 整页快照）：**不复用工程师的任何夹具，只复验结论**。

本文件由 QA 单独编写，目的不是「再跑一遍工程师的用例」，而是**逐条证伪**他声称
的六件事，并补上他没覆盖的对抗面。所以：

* 不 import `tests/test_*.py` 里的辅助函数（那些是**他的**夹具，可能照着实现抄）；
* 「无快照行与改动前逐字相同」这条取**真正的旧实现**在进程里执行，与新实现
  逐字节比对——不用他抄的字面量。旧实现来自**仓库里的冻结快照**
  （`tests/baseline/pages_a367d07.py.txt`，由 `git show a367d07:kb/api/pages.py`
  生成一次、带 sha256 常量冻结），不依赖 `.git` 是否存在。
  **基线是钉死的提交号，不是 `HEAD`**：`HEAD` 会随本功能合并而移动，那样比对就
  退化成「自己比自己」（见 `_BASELINE_COMMIT` 的注释）；
* 对抗用例（解压炸弹 / 路径穿越 / 非 bytes 输入 / 闸门边界）全部构造**真实**
  输入，不 monkeypatch 被测常量（闸门边界那一组除外，见其 docstring 说明）。

## 与工程师用例的分工

他验「实现符合设计」，本文件验「设计的承诺在**边界**上是否真的成立」。两边都绿
才算过；任何一边红都要先判「是实现错了还是断言错了」。
"""

from __future__ import annotations

import ast
import gzip
import inspect
import json
import re
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from kb.api import items as items_api
from kb.api import pages
from kb.api import snapshot as snapshot_api
from kb.extract.normalize import ExtractResult
from kb.extract.router import ExtractOutcome
from kb.media import snapshot as media_snapshot
from kb.store import attachments as attachments_store
from kb.store import items as items_store
from kb.store.items import ItemDetail, ItemSummary
from kb.worker import steps

REPO_ROOT = Path(__file__).resolve().parents[1]

ITEM_ID = 7
JOB_ID = 55
URL = "https://mp.weixin.qq.com/s/qa-adv"

#: 唯一标记。它只出现在「原始 HTML 字节」里——如果它出现在任何 jsonb 参数中，
#: 说明字节泄进了 props。
MARKER = "QA-MARKER-2f8c1d-NOT-IN-PROPS"

HTML = (
    f"<html><head><meta charset=gbk><title>标题</title></head>"
    f"<body><!--{MARKER}-->" + "<p>正文段落，重复很多次。</p>" * 60 + "</body></html>"
).encode()

KEY = "ab/" + "c" * 32 + ".gz"


# ══════════════════════════════════════════════════════════════════════
# 公用夹具：假池 / 假连接（全部由 QA 自己写，不复用工程师的）
# ══════════════════════════════════════════════════════════════════════


class _RecConn:
    """记录 `(sql, params)` 的假连接。默认一律返回 `[]`（= 查不到 / 无返回行）。

    只对三件事给出非空答复（都是**生产实现真实依赖的返回形状**）：

    * `insert into attachments … returning id` → 插入成功时 `[[1]]`；
    * `select 1 … role = 'snapshot'` → `has_snapshot` 为真时 `[[1]]`；
    * 其它一律 `[]`。
    """

    def __init__(self, *, has_snapshot: bool = False, insert_ok: bool = True) -> None:
        self.has_snapshot = has_snapshot
        self.insert_ok = insert_ok
        self.seen: list[tuple[str, dict[str, object]]] = []

    def run(self, sql: str, **params: object) -> list[list[object]]:
        text = " ".join(sql.split())
        low = text.lower()
        self.seen.append((text, params))
        if low.startswith("insert into attachments"):
            return [[1]] if self.insert_ok else []
        if "delete from attachments" in low:
            # `replace_for_item` 那条 CTE 的收尾是 `select count(*) from ins`，
            # 假连接回一行「写入了 1 行」。
            return [[1]]
        if low.startswith("select 1") and "role = 'snapshot'" in low:
            return [[1]] if self.has_snapshot else []
        return []

    # ── 断言接口 ────────────────────────────────────────────────
    def reset(self) -> None:
        self.seen.clear()

    def find(self, needle: str) -> list[tuple[str, dict[str, object]]]:
        return [(s, p) for s, p in self.seen if needle in s]

    def has(self, needle: str) -> bool:
        return bool(self.find(needle))

    def enqueued_steps(self) -> list[str]:
        return [
            str(p.get("s"))
            for s, p in self.seen
            if s.lower().startswith("insert into jobs (item_id, step)")
        ]

    def snapshot_errors(self) -> list[str]:
        out: list[str] = []
        for sql, params in self.seen:
            if "props - 'snapshotError'" in sql:
                err = str(params.get("err", ""))
                if err:
                    out.append(err)
        return out


class _Pool:
    def __init__(self, conn: object) -> None:
        self._conn = conn

    def connection(self) -> object:
        @contextmanager
        def _cm() -> Iterator[object]:
            yield self._conn

        return _cm()


def _detail(url: str | None = URL) -> ItemDetail:
    return ItemDetail(
        id=ITEM_ID,
        kind="link",
        url=url,
        title="标题",
        author=None,
        source_domain="mp.weixin.qq.com",
        summary=None,
        content_text=None,
        read_status="unread",
        status="pending",
        saved_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
        published_at=None,
        props={},
    )


def _outcome(
    html: bytes = HTML, *, media: list[object] | None = None
) -> ExtractOutcome:
    return ExtractOutcome(
        ok=True,
        route="article",
        kind="article",
        data=ExtractResult(
            kind="article",
            title="标题",
            content_text="正文",
            raw_url=URL,
            platform="微信公众号",
            media=list(media or []),  # type: ignore[arg-type]
            html=html,
        ),
    )


def _one_image() -> object:
    from kb.extract.normalize import MediaItem

    return MediaItem(role="image", url="https://x.invalid/a.jpg", ext="jpg")


class _Extractor:
    def __init__(self, outcome: ExtractOutcome) -> None:
        self._outcome = outcome

    async def __call__(self, url: str) -> ExtractOutcome:
        return self._outcome


def _outcome_with_error() -> ExtractOutcome:
    """抓取失败的结果形状（`ok=False` 时 `data is None`，与真实现同构）。"""
    return ExtractOutcome(ok=False, route="article", kind="link", error="抓取失败")


def _run_fetch(
    monkeypatch: pytest.MonkeyPatch,
    conn: _RecConn,
    *,
    outcome: ExtractOutcome | None = None,
    media_root: Path | None,
) -> None:
    """跑一遍 `run_fetch`。只替换 `get_item`（避免耦合 12 列详情 SQL），其余走真实现。"""
    monkeypatch.setattr(steps.items_store, "get_item", lambda _c, _i: _detail())
    steps.run_fetch(
        conn,  # type: ignore[arg-type]
        ITEM_ID,
        JOB_ID,
        extractor=_Extractor(outcome or _outcome()),
        media_stage=None,
        media_root=media_root,
    )


def _write_key(media_root: Path) -> str:
    """取 `media_root` 下唯一那份 `.gz` 的 `storage_key`（相对路径，正斜杠）。"""
    files = sorted(p for p in media_root.rglob("*.gz"))
    assert len(files) == 1, f"期望恰好一份快照，实际 {files}"
    return files[0].relative_to(media_root).as_posix()


def _snapshot_client(media_root: Path, *, title: str = "标题", key: str = KEY):
    """挂一条只含本端点的迷你 app。返回 `(client, conn)`。"""

    class _RowConn(_RecConn):
        """只对 `snapshot_for_item` 那一条给出「查到一行」的答复。"""

        ROW: list[object] = [key, "application/octet-stream", 123, title]

        def run(self, sql: str, **params: object) -> list[list[object]]:
            super().run(sql, **params)
            if "role = 'snapshot'" in sql and "join items" in sql:
                return [self.ROW]
            return []

    conn = _RowConn()
    handler = snapshot_api.download(_Pool(conn), media_root)  # type: ignore[arg-type]
    app = Starlette(routes=[Route("/api/items/{item_id:int}/snapshot", handler)])
    return TestClient(app), conn


def _put_gzip(media_root: Path, payload: bytes, key: str = KEY) -> None:
    path = media_root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(payload, compresslevel=6, mtime=0))


# ══════════════════════════════════════════════════════════════════════
# 声称 1：「无快照的列表行输出与改动前逐字相同」
#   独立做法：从**基线提交**取出真正的旧实现在进程里执行，逐字节比对。
#   基线是固定的提交号（`_BASELINE_COMMIT`），不是 `HEAD`——理由见下一个常量。
# ══════════════════════════════════════════════════════════════════════

#: M2-08 之前的最后一个提交。**不要把这里改成 HEAD，也不要跟着功能提交去更新它。**
#:
#: 这组用例要的是「**改动前**那份实现」，而 HEAD 会随本功能合并而移动。用 HEAD
#: 会让比对退化成「自己比自己」——2026-11-30 首次提交（`c100928` / `9cca3d0` /
#: `36c6809`）之后，本文件三条用例当场变红，根因就是基线是移动的。
#:
#: 这个哈希只在「仓库历史被重写 / 这个提交被 gc 掉」时才会失效。**但它已经不是
#: 取源码的手段**：源码来自 `tests/baseline/pages_a367d07.py.txt`（冻结快照，
#: 不依赖 `.git`——浅克隆、`git archive` 导出、历史重写三种场景都照常可读）。
#: 这里保留常量只用于失败信息与 `module.__file__` 的标注。
_BASELINE_COMMIT = "a367d07"

#: 冻结快照。守卫（sha256 常量 / 禁止出现 M2-08 标识 / 行数下界）在
#: `tests/test_baseline_source.py`。
_BASELINE_SNAPSHOT = REPO_ROOT / "tests" / "baseline" / "pages_a367d07.py.txt"

_PAGES_BASELINE_MODULE = "kb.api._pages_at_baseline_qa"


def _pages_source_at_baseline() -> str:
    """取基线快照里的 `kb/api/pages.py` 源码。取不到就 **fail**，不 skip。

    skip 等于静默失效：这条守卫的全部价值都在「真的拿到了旧实现」。拿不到时
    安静的绿灯比红灯更危险。

    ## 为什么读文件而不是 `git show a367d07:kb/api/pages.py`

    `git show` 在三种场景里拿不到对象，而三种都会发生：浅克隆（CI 默认
    `fetch-depth: 1`）、`git archive` 导出（没有 `.git`）、历史重写。读随仓库
    走的快照在三种场景里都成立，所以它是**唯一真相源**；CI 里的
    `fetch-depth: 0` 只是给「依赖历史的步骤」兜底，不是这条的前提。
    """
    if not _BASELINE_SNAPSHOT.is_file():
        pytest.fail(
            "取不到基线快照 "
            f"{_BASELINE_SNAPSHOT.relative_to(REPO_ROOT)}，"
            "无法独立复验「逐字相同」。"
            "快照必须随仓库走（git archive / 浅克隆 / 历史重写三种场景都靠它）。"
        )
    return _BASELINE_SNAPSHOT.read_text(encoding="utf-8")


def _load_pages_at_baseline() -> types.ModuleType:
    """把**基线提交**的 `kb/api/pages.py` 当模块执行，返回改动前的实现。

    不用字面量：字面量可能是照着新输出抄的（那正是「用同一份真相源自己验自己」）。
    也不用 `git stash`：那会动工作区。

    为什么钉死 `_BASELINE_COMMIT` 而不是 `HEAD`：见那个常量的注释。用 HEAD 时，
    本功能一提交，`old` 与 `new` 就是同一份代码，比对与反向自证会一起错。
    """
    source = _pages_source_at_baseline()
    module = types.ModuleType(_PAGES_BASELINE_MODULE)
    module.__package__ = "kb.api"  # 让 `from ..media import config` 解析到 kb.media
    # `__file__` 也写 baseline：失败信息里出现 HEAD 会误导下一个人。
    module.__file__ = f"<git:{_BASELINE_COMMIT}:kb/api/pages.py>"
    sys.modules[_PAGES_BASELINE_MODULE] = module
    exec(compile(source, module.__file__, "exec"), module.__dict__)
    return module


def _row_variants() -> list[ItemSummary]:
    """同一组输入：覆盖 `_item_row` 会走到的每一条分支。"""
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    base: dict[str, object] = {
        "id": 7,
        "kind": "article",
        "url": URL,
        "title": "一条公众号",
        "source_domain": "mp.weixin.qq.com",
        "saved_at": now,
        "status": "done",
        "read_status": "unread",
    }
    variants: list[dict[str, object]] = [
        {},
        {"title": ""},  # → 「未命名」
        {"title": '<b>"标题"</b>&'},  # 转义
        {"source_domain": "", "kind": "file"},  # → 「文件」
        {"source_domain": "", "kind": "image"},  # → 「图片」
        {"source_domain": "", "kind": "link"},  # → 「纯文字」
        {"source_domain": "", "kind": "note"},
        {"status": "pending"},
        {"status": "running"},
        {"status": "failed"},
        {"status": "none"},
        {"status": "unknown-status"},  # → 兜底 (—, idle)
        {"read_status": "read"},
        # 抓取失败块：可重试类（DNS）
        {"fetch_failed": True, "fetch_error": "gaierror: [Errno -2] Name or service"},
        # 抓取失败块：不可重试类（404）
        {"fetch_failed": True, "fetch_error": "HTTP 404"},
        # 有 error 但不判失败（`fetch_failed=False`）——不该出现任何失败块
        {"fetch_failed": False, "fetch_error": "HTTP 500"},
        {"fetch_failed": True, "fetch_error": None},
    ]
    out: list[ItemSummary] = []
    for delta in variants:
        merged = dict(base)
        merged.update(delta)
        out.append(ItemSummary(**merged))  # type: ignore[arg-type]
    return out


def test_声称1_无快照行与基线版本逐字节相同():
    """声称 1。旧实现取**基线提交**（`_BASELINE_COMMIT`），新实现取当前模块，
    **逐字节**比对。"""
    baseline = _load_pages_at_baseline()

    # 先自证「取到的确实是改前的实现」：旧版不可能含快照链接的任何痕迹。
    sample = baseline._item_row(_row_variants()[0])
    assert "kb-snap" not in sample, "取到的『旧实现』里已经有快照链接，比对无意义"
    assert "has_snapshot" not in str(baseline._item_row.__code__.co_names)

    for item in _row_variants():
        old = baseline._item_row(item)
        new = pages._item_row(item)
        assert new == old, (
            f"无快照的行输出与基线 {_BASELINE_COMMIT} 不一致（item={item!r}）\n"
            f"旧：{old!r}\n新：{new!r}"
        )
        assert new.encode() == old.encode(), "字节级也不一致"


def test_声称1_旧实现本身不含快照分支而新实现有():
    """反向自证：同一组输入下，`has_snapshot=True` 时新旧**必须不同**。

    如果两者都相同，说明比对的是同一个实现（基线取错了，取成了含本轮改动的
    提交），上面那条用例就是空断言。这正是 2026-11-30 提交后真实发生过的事。
    """
    baseline = _load_pages_at_baseline()
    item = _row_variants()[0]
    with_snap = ItemSummary(
        id=item.id,
        kind=item.kind,
        url=item.url,
        title=item.title,
        source_domain=item.source_domain,
        saved_at=item.saved_at,
        status=item.status,
        read_status=item.read_status,
        has_snapshot=True,
    )

    assert pages._item_row(with_snap) != baseline._item_row(with_snap)
    assert 'class="kb-snap"' in pages._item_row(with_snap)
    assert "kb-snap" not in baseline._item_row(with_snap)


def test_声称1_旧实现里没有快照链接的那一行代码():
    """源码级复核：基线 `_item_row` 函数体里不出现 `kb-snap` / `has_snapshot`。

    新实现那一侧用 `inspect.getsource(pages._item_row)` 取**已导入模块**的源码，
    而不是再读一遍磁盘文件：读文件会在「工作区改过但没重新导入」时给出与运行中
    的代码不一致的结论。
    """
    source = _pages_source_at_baseline()
    tree = ast.parse(source)
    func = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_item_row"
    )
    segment = ast.get_source_segment(source, func) or ""
    assert segment, f"抠不出基线 {_BASELINE_COMMIT} 版 _item_row 的源码段"
    assert "kb-snap" not in segment
    assert "has_snapshot" not in segment
    # 新版同一段必须真的有它 —— 两侧都不是空断言。
    new_segment = inspect.getsource(pages._item_row)
    assert "kb-snap" in new_segment
    assert "has_snapshot" in new_segment


# ══════════════════════════════════════════════════════════════════════
# 声称 2：「字节不进 props / 不进任何 jsonb」
# ══════════════════════════════════════════════════════════════════════


def test_声称2_apply_extract的jsonb参数里没有字节也没有html键(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """声称 2。真跑 `run_fetch`，抓出喂给 `apply_extract` 的 `:p`（jsonb）。

    断言四件事：
    1. 反序列化后是 dict；
    2. 没有 `html` 键；
    3. 没有任何 bytes 值；
    4. **任何一个字符串值里都不含 HTML 里的唯一标记**（比「没有超长字符串」更精确：
       长度阈值可以被一次编码绕过，标记不会）。
    """
    conn = _RecConn()
    _run_fetch(monkeypatch, conn, media_root=tmp_path)

    apply_calls = conn.find("cast(:p as jsonb)")
    assert len(apply_calls) == 1, f"apply_extract 被调了 {len(apply_calls)} 次"
    _sql, params = apply_calls[0]

    raw = params["p"]
    assert isinstance(raw, str), (
        "props 参数必须是已序列化的字符串（pg8000 的 bind 形状）"
    )
    payload = json.loads(raw)
    assert isinstance(payload, dict)
    assert "html" not in payload
    assert not any(isinstance(v, (bytes, bytearray)) for v in payload.values())

    dumped = json.dumps(payload, ensure_ascii=False)
    assert MARKER not in dumped, "HTML 字节（或其标记）进了 props"
    assert "<html" not in dumped
    # 所有字符串值都短（props 只该有 platform / mediaUrls / duration_sec 这类小值）
    for value in payload.values():
        if isinstance(value, str):
            assert len(value) < 2048, f"props 里出现超长字符串（{len(value)} 字符）"
    # 也检查原始字符串（万一 json 里塞了转义后的东西）
    assert MARKER not in raw

    # 快照字节确实**存在过**（否则上面全是空断言）
    assert len(HTML) > 1024
    assert _write_key(tmp_path) == _write_key(tmp_path)


def test_声称2_kwargs里没有html键且可序列化():
    """声称 2 的单元版：`_outcome_to_kwargs` 的键集合是写死的七个。"""
    kwargs = steps._outcome_to_kwargs(URL, _outcome())

    assert "html" not in kwargs
    assert set(kwargs) == {
        "ok",
        "kind",
        "title",
        "content_text",
        "platform",
        "media",
        "error",
    }
    json.dumps(kwargs, ensure_ascii=False)  # 不抛 = 无 bytes


# ══════════════════════════════════════════════════════════════════════
# 声称 3：「快照失败不影响 done 与 summarize 入队」（三种失败各跑一次）
# ══════════════════════════════════════════════════════════════════════


def _assert_task_survived(conn: _RecConn) -> None:
    """三条共同判据：mark_done 有、enqueue(summarize) 有、mark_failed 无。"""
    assert conn.has("set state = 'done'"), "mark_done 没被调用"
    assert "summarize" in conn.enqueued_steps(), "summarize 没入队"
    assert not conn.has("attempts = attempts + 1"), "快照失败把 job 标成 failed 了"


def test_声称3a_写盘抛OSError时任务照常(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """3a：`snapshot.write` 抛 `OSError`。"""

    def boom(_root: object, _blob: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(media_snapshot, "write", boom)
    conn = _RecConn()

    _run_fetch(monkeypatch, conn, media_root=tmp_path)

    _assert_task_survived(conn)
    errors = conn.snapshot_errors()
    assert len(errors) == 1, errors
    assert "No space left on device" in errors[0]
    assert not conn.has("insert into attachments"), "写盘失败还写了行"
    assert list(tmp_path.rglob("*.gz")) == [], "写盘失败还留下了文件"


def test_声称3b_超闸门时任务照常(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """3b：`pack` 返回 `blob=None`（压缩后超 2 MiB）。用**真实的高熵载荷**过闸门。"""
    payload = _make_gzip_of_size(media_snapshot.MAX_GZ_BYTES + 1)[0]
    assert len(gzip.compress(payload, compresslevel=6, mtime=0)) == (
        media_snapshot.MAX_GZ_BYTES + 1
    )
    conn = _RecConn()

    _run_fetch(monkeypatch, conn, outcome=_outcome(html=payload), media_root=tmp_path)

    _assert_task_survived(conn)
    errors = conn.snapshot_errors()
    assert len(errors) == 1, errors
    over = re.search(r"快照压缩后 (\d+) 字节超过 (\d+) 上限", errors[0])
    assert over is not None, errors[0]
    assert int(over.group(1)) == media_snapshot.MAX_GZ_BYTES + 1
    assert int(over.group(2)) == media_snapshot.MAX_GZ_BYTES
    assert not conn.has("insert into attachments")
    assert list(tmp_path.rglob("*.gz")) == []


def test_声称3c_没有媒体目录时任务照常(monkeypatch: pytest.MonkeyPatch):
    """3c：`media_root=None` 且 `media_stage=None`。"""
    conn = _RecConn()

    _run_fetch(monkeypatch, conn, media_root=None)

    _assert_task_survived(conn)
    errors = conn.snapshot_errors()
    assert len(errors) == 1, errors
    assert "没有媒体目录" in errors[0]
    assert not conn.has("insert into attachments")


def test_声称3d_落库抛异常时任务照常(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """补充：`add_snapshot` 抛异常（数据库断）——任务仍 done，只留孤儿文件。"""

    def boom(*_a: object, **_k: object) -> bool:
        raise RuntimeError("connection reset by peer")

    monkeypatch.setattr(steps.attachments_store, "add_snapshot", boom)
    conn = _RecConn()

    _run_fetch(monkeypatch, conn, media_root=tmp_path)

    _assert_task_survived(conn)
    errors = conn.snapshot_errors()
    assert len(errors) == 1, errors
    assert "快照落库失败" in errors[0]
    assert "connection reset by peer" in errors[0]


# ══════════════════════════════════════════════════════════════════════
# 声称 4：「一条一份、重抓不替换」
# ══════════════════════════════════════════════════════════════════════


def test_声称4_连续两次run_fetch只写一份且key不变(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """声称 4。第一次写入，第二次 `has_snapshot=True`：不写盘、不 insert、key 不变。

    第二次的 HTML **故意不同**（模拟「页面改版了」）：只有这样「key 不变」才有
    信息量——若实现是「重抓就覆盖」，key 必然变。
    """
    conn = _RecConn(has_snapshot=False)

    _run_fetch(monkeypatch, conn, media_root=tmp_path)
    first_key = _write_key(tmp_path)
    first_bytes = (tmp_path / first_key).read_bytes()
    assert conn.has("insert into attachments"), "第一次没写行"

    conn.reset()
    conn.has_snapshot = True
    changed = HTML.replace(b"<p>", "<p>(改版了) ".encode())

    _run_fetch(monkeypatch, conn, outcome=_outcome(html=changed), media_root=tmp_path)

    assert not conn.has("insert into attachments"), "第二次又插了一行"
    assert not conn.has("insert into attachments"), "第二次又插了一行"
    assert _write_key(tmp_path) == first_key, "storage_key 变了（快照被替换）"
    assert (tmp_path / first_key).read_bytes() == first_bytes, "磁盘上的字节被改写"
    assert gzip.decompress(first_bytes) == HTML, "留下的不是最初那一版"
    # 第二次仍然要清掉可能残留的错误原因（三态：空串 = 删键）
    assert conn.has("props - 'snapshotError'"), "第二次没有清 snapshotError"
    assert conn.snapshot_errors() == []
    _assert_task_survived(conn)


def test_声称4_可替换角色逐字等于cover与image():
    """声称 4 的第二半（纯单测，不依赖真库）。**逐字元组相等**，不是 `in`/`not in`。"""
    assert attachments_store.REPLACEABLE_ROLES == ("cover", "image")
    assert media_snapshot.ROLE == "snapshot"
    assert "snapshot" not in attachments_store.REPLACEABLE_ROLES


def test_声称4_重抓不会经由replace_for_item删掉快照行():
    """声称 4 的结构性复核：`replace_for_item` 真正传给 SQL 的 `:roles` 里没有
    `snapshot`，且 `snapshot` 角色的 blob 会被过滤掉（不写行）。

    只断言 `REPLACEABLE_ROLES` 这个元组还不够——它还得真的被用在两处：
    ① `:roles`（DELETE 的过滤条件）；② `usable` 的取舍（INSERT 的输入）。
    """
    cover = types.SimpleNamespace(
        role="cover",
        storage_key="cd/" + "e" * 32 + ".jpg",
        mime="image/jpeg",
        size_bytes=10,
        width=1,
        height=1,
        duration_sec=None,
        sha256="e" * 64,
        sort_order=0,
    )
    snap = types.SimpleNamespace(
        role="snapshot",
        storage_key="ab/" + "c" * 32 + ".gz",
        mime="application/octet-stream",
        size_bytes=99,
        width=None,
        height=None,
        duration_sec=None,
        sha256="c" * 64,
        sort_order=0,
    )

    conn = _RecConn(insert_ok=True)
    written = attachments_store.replace_for_item(conn, ITEM_ID, [cover, snap])

    replace_calls = conn.find("delete from attachments")
    assert len(replace_calls) == 1, "replace_for_item 没走那条 CTE"
    _sql, params = replace_calls[0]
    assert list(params["roles"]) == ["cover", "image"]  # type: ignore[call-overload]
    assert "snapshot" not in list(params["roles"])  # type: ignore[call-overload]
    assert list(params["roles_arr"]) == ["cover"]  # type: ignore[call-overload]
    assert list(params["keys_arr"]) == [cover.storage_key]  # type: ignore[call-overload]
    assert written == 1


def test_声称3e_反面自证_mark_failed检测器有鉴别力(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """**反面自证**：`ok=False` 那条路径上 `mark_failed` 真的会出现。

    如果它不是「永远不出现」（比如我把检测串写错了），那上面四条 3a–3d 里
    「没有 mark_failed」的断言就是空断言。
    """
    conn = _RecConn()

    _run_fetch(monkeypatch, conn, outcome=_outcome_with_error(), media_root=tmp_path)
    assert conn.has("attempts = attempts + 1"), "检测串写错了：失败路径上都不出现"
    assert not conn.has("set state = 'done'")


def test_声称4e_反面自证_没有has_snapshot时第二次会重新写(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """**反面自证**：把第二次的 `has_snapshot` 置回 False，就**会**再写一份。

    这条证明上面那条「第二次不写盘、不 insert、key 不变」不是空断言——
    拦住第二次的确实是 `has_snapshot` 这道闸门，不是别的东西碰巧让它没跑。
    """
    conn = _RecConn(has_snapshot=False)
    _run_fetch(monkeypatch, conn, media_root=tmp_path)
    first_key = _write_key(tmp_path)

    conn.reset()
    changed = HTML.replace(b"<p>", "<p>(第二版) ".encode())
    _run_fetch(monkeypatch, conn, outcome=_outcome(html=changed), media_root=tmp_path)

    assert conn.has("insert into attachments"), (
        "闸门关掉之后仍然没写行，说明第二次根本没跑"
    )
    keys = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.gz"))
    assert first_key in keys
    assert len(keys) == 2, f"期望两份（这正是 has_snapshot 要避免的孤儿文件）：{keys}"


def test_对抗_媒体阶段跑的时候run_fetch里的html已是空字节(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """补 `tests/test_worker_snapshot.py::test_媒体阶段被调用时快照字节已放手` 的空洞。

    那条用例里的 `assert seen == []`（第 458 行）断言的是一个**从未被写过**的
    局部列表——它永远通过，等于什么都没验。这里用 `sys._getframe()` 直接读
    `run_fetch` 在那个时刻的局部变量 `html`：它必须是 `b""`。

    这比 GC/referrer 判据可靠（不依赖引用计数实现），也真的能红。
    """
    from kb.media.models import MediaResult

    observed: list[object] = []

    class _PeekStage:
        def run(self, specs: object, *, item_id: int) -> MediaResult:
            frame = sys._getframe()
            while frame is not None and frame.f_code.co_name != "run_fetch":
                frame = frame.f_back
            assert frame is not None, "调用栈里没有 run_fetch"
            observed.append(frame.f_locals.get("html", "<缺失>"))
            return MediaResult(stored=(), skipped=())

    # 必须带一条 media：没有 specs 时 `_download_media` 会在 `media_stage.run`
    # 之前就 return，「媒体阶段跑的时候」这个前提根本不成立（空断言）。
    conn = _RecConn()
    monkeypatch.setattr(steps.items_store, "get_item", lambda _c, _i: _detail())
    steps.run_fetch(
        conn,  # type: ignore[arg-type]
        ITEM_ID,
        JOB_ID,
        extractor=_Extractor(_outcome(media=[_one_image()])),
        media_stage=_PeekStage(),
        media_root=tmp_path,
    )

    assert observed == [b""], f"媒体阶段跑的时候 run_fetch 里还留着字节：{observed!r}"
    assert gzip.decompress((tmp_path / _write_key(tmp_path)).read_bytes()) == HTML


# ══════════════════════════════════════════════════════════════════════
# 声称 5：「响应头五个字面值正确且不含 charset」
# ══════════════════════════════════════════════════════════════════════


def test_声称5_五个响应头逐字相等(tmp_path: Path):
    """声称 5。五个头**逐字 `==`**（不是 `in`），并显式断言 `charset` 不出现。"""
    _put_gzip(tmp_path, HTML)
    client, _conn = _snapshot_client(tmp_path)

    response = client.get("/api/items/7/snapshot")

    assert response.status_code == 200
    assert response.content == HTML
    assert response.headers["content-type"] == "text/html"
    assert response.headers["content-type"].lower() == "text/html"
    assert "charset" not in response.headers["content-type"].lower()
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"] == (
        'attachment; filename="snapshot-7.html"; '
        "filename*=UTF-8''%E6%A0%87%E9%A2%98.html"
    )
    assert response.headers["content-length"] == str(len(HTML))


def test_声称5_media_type不是starlette自动补charset那条路(tmp_path: Path):
    """声称 5 的反面自证：Starlette 的 `Response(media_type="text/html")` 会补 charset。

    这条不测我们的实现，测的是**这条断言有没有鉴别力**——如果 Starlette 不补
    charset，那 `text/html` 的 `==` 断言就是空断言，理由链断了。
    """
    from starlette.responses import Response

    auto = Response(content=b"x", media_type="text/html")
    manual = Response(
        content=b"x", media_type=None, headers={"Content-Type": "text/html"}
    )

    assert auto.headers["content-type"] == "text/html; charset=utf-8"
    assert manual.headers["content-type"] == "text/html"


# ══════════════════════════════════════════════════════════════════════
# 声称 6：「注入串进不了头」
# ══════════════════════════════════════════════════════════════════════

_TITLE_RE = re.compile(r"[A-Za-z0-9%._~-]*")

INJECT_TITLES: tuple[str, ...] = (
    'a"; filename=evil.html\r\nX-Injected: 1',
    "line\r\nX-Injected: pwn",
    "a\rb",
    "a\nb",
    '标题"; filename="x.html',
    "标题; filename=x.html",
    "%0d%0aSet-Cookie: a=b",
    "..\\..\\..\\etc\\passwd",
    "../../etc/passwd",
    "中文标题",
    "标题\u2028换行",
    "标题\u2029分段",
    "＂全角引号＂",
    "标\x00空字节",
    "\x7fDEL",
    "🙂emoji标题",
    "",
    "标" * 200,
)


@pytest.mark.parametrize("title", INJECT_TITLES)
def test_声称6_注入串进不了响应头(tmp_path: Path, title: str):
    """声称 6。真实发一次请求，对**实际响应头**下断言（不是对纯函数）。

    四条：
    1. 任何头的值里都没有 CR / LF；
    2. 注入出来的头（`X-Injected` / `Set-Cookie`）不存在；
    3. `filename=` 段恒为 `snapshot-7.html`（逐字）；
    4. `filename*=` 的值只含 `[A-Za-z0-9%._~-]` 且以 `.html` 结尾。
    """
    _put_gzip(tmp_path, HTML)
    client, _conn = _snapshot_client(tmp_path, title=title)

    response = client.get("/api/items/7/snapshot")

    assert response.status_code == 200
    for name, value in response.headers.items():
        assert "\r" not in value, f"头 {name} 里出现 CR"
        assert "\n" not in value, f"头 {name} 里出现 LF"
    assert "x-injected" not in response.headers
    assert "set-cookie" not in response.headers

    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="snapshot-7.html"; ')
    assert 'filename="snapshot-7.html"' in disposition
    extended = disposition.split("filename*=UTF-8''", 1)[1]
    assert _TITLE_RE.fullmatch(extended), f"filename* 出现非常量字符：{extended!r}"
    assert extended.endswith(".html")


@pytest.mark.parametrize("title", INJECT_TITLES)
def test_声称6_纯函数层面的同一组断言(title: str):
    """同一组输入的纯函数版（失败信息更好定位，且能覆盖到 200 之外的路径）。"""
    disposition = snapshot_api.content_disposition(title, 12)

    assert "\r" not in disposition
    assert "\n" not in disposition
    assert "\x00" not in disposition
    assert 'filename="snapshot-12.html"' in disposition
    extended = disposition.split("filename*=UTF-8''", 1)[1]
    assert _TITLE_RE.fullmatch(extended), extended


def test_声称6_百分号不会二次解码():
    """`%0d%0a` 必须变成 `%250d%250a`（`%` 自己被编码），否则客户端二次解码得 CRLF。"""
    disposition = snapshot_api.content_disposition("%0d%0a", 12)

    assert "%250d%250a" in disposition
    assert "%0d%0a" not in disposition


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 A：gzip 炸弹 / 损坏文件
# ══════════════════════════════════════════════════════════════════════

_LEAK_SIGNS = (
    "BadGzipFile",
    "EOFError",
    "zlib",
    "Traceback",
    "OSError",
    ".gz",
    "storage_key",
)


def _assert_no_leak(text: str, media_root: Path) -> None:
    for sign in _LEAK_SIGNS:
        assert sign not in text, f"500 响应体泄露了 {sign!r}：{text!r}"
    assert str(media_root) not in text
    assert KEY not in text


def test_对抗_非gzip随机字节返回500且不泄露(tmp_path: Path):
    path = tmp_path / KEY
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\x1f not gzip at all \x8b" + bytes(range(256)))

    response = _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot")

    assert response.status_code == 500
    assert response.json() == {"error": "快照文件损坏，读不出来"}
    assert response.headers["x-content-type-options"] == "nosniff"
    _assert_no_leak(response.text, tmp_path)


def test_对抗_截断gzip返回500且不泄露(tmp_path: Path):
    path = tmp_path / KEY
    path.parent.mkdir(parents=True)
    full = gzip.compress(HTML, compresslevel=6, mtime=0)
    path.write_bytes(full[: len(full) // 3])

    response = _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot")

    assert response.status_code == 500
    assert response.json() == {"error": "快照文件损坏，读不出来"}
    _assert_no_leak(response.text, tmp_path)


def test_对抗_解压炸弹超8MiB返回500且不返回内容(tmp_path: Path):
    """9 MiB 的零字节压成几 KB（真实解压炸弹形状），解压后超 `MAX_HTML_BYTES`。

    期望 500 且**响应体只有一句中文**——绝不能把解压结果回吐（那正是炸弹的目的）。
    """
    from kb.extract import article

    bomb = b"\x00" * (article.MAX_HTML_BYTES + 1024 * 1024)
    _put_gzip(tmp_path, bomb)
    on_disk = (tmp_path / KEY).stat().st_size
    assert on_disk < 64 * 1024, "炸弹夹具没有真的「小文件解压成大文件」"

    response = _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot")

    assert response.status_code == 500
    assert response.json() == {"error": "快照文件损坏，读不出来"}
    assert len(response.content) < 512, "把解压结果回吐了"
    _assert_no_leak(response.text, tmp_path)


def test_对抗_刚好8MiB的解压结果仍然返回200(tmp_path: Path):
    """边界：解压后**恰好**等于 `MAX_HTML_BYTES` 应当放行（闸门是 `>` 不是 `>=`）。"""
    from kb.extract import article

    payload = b"a" * article.MAX_HTML_BYTES
    _put_gzip(tmp_path, payload)

    response = _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot")

    assert response.status_code == 200
    assert len(response.content) == article.MAX_HTML_BYTES


def test_对抗_8MiB上限是边解边限量而不是事后判定(tmp_path: Path):
    """解压上限必须**边解边限量**：峰值分配与解压总量无关。

    32 MiB 的零字节压成二十几 KB（远小于 2 MiB 闸门）。如果实现是
    `html = gzip.decompress(data)` 再 `if len(html) > MAX`，那 32 MiB 会
    **先全部分配出来**——deflate 的最大压缩比约 1032:1，于是「2 MiB 的 gzip
    理论上能要求 2 GiB」，一次 HTTP 请求就能把平板打崩。

    当前实现是 `gzip.GzipFile(...).read(_DECOMPRESS_LIMIT)`（`MAX + 1`，
    为了区分「正好 8 MiB」与「超过」），所以：结果仍是 500（与 `decompress`
    版本逐字一致），而**峰值分配与解压总量无关**——拿 32 MiB 的炸弹，峰值必须
    明显小于它（本机实测约 16 MiB：8 MiB 结果 + gzip 内部缓冲）。

    阈值取 `4 × MAX_HTML_BYTES` 而不是精确值：tracemalloc 的峰值含 gzip 内部
    缓冲，不同 CPython 小版本会漂移几个 MiB；而这条要挡的是「按解压总量线性
    增长」，那是数量级的事，不是几个百分比的事。
    """
    import tracemalloc

    from kb.extract import article

    payload = b"\x00" * (article.MAX_HTML_BYTES * 4)  # 32 MiB
    _put_gzip(tmp_path, payload)
    on_disk = (tmp_path / KEY).stat().st_size
    assert on_disk < media_snapshot.MAX_GZ_BYTES

    client = _snapshot_client(tmp_path)[0]
    tracemalloc.start()
    try:
        response = client.get("/api/items/7/snapshot")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert response.status_code == 500
    assert peak < len(payload), (
        f"峰值分配 {peak / 1048576:.1f} MiB 达到了解压总量 "
        f"{len(payload) / 1048576:.0f} MiB——上限是解压**之后**才判的，"
        "解压炸弹会把内存打崩；应改成 GzipFile(...).read(上限 + 1)"
    )
    assert peak < article.MAX_HTML_BYTES * 4, (
        f"峰值分配 {peak / 1048576:.1f} MiB 超过 4 倍上限，流式限量的结论不成立"
    )


def test_对抗_解压上限恰好是MAX加1而不是MAX(tmp_path: Path):
    """边界方向：`_DECOMPRESS_LIMIT == MAX + 1`，否则「正好 8 MiB」会被误判成超限。

    只读 `MAX` 个字节时 `read()` 分不清「文件正好这么多」与「还有更多」，
    所以必须多读一个字节。这条钉住那个 `+1` 没被「简化」掉。
    """
    from kb.extract import article

    assert snapshot_api._DECOMPRESS_LIMIT == article.MAX_HTML_BYTES + 1  # noqa: SLF001

    _put_gzip(tmp_path, b"a" * article.MAX_HTML_BYTES)
    assert _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot").status_code == 200

    _put_gzip(tmp_path, b"a" * (article.MAX_HTML_BYTES + 1))
    assert _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot").status_code == 500


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 B：路径穿越
# ══════════════════════════════════════════════════════════════════════

TRAVERSAL_KEYS: tuple[str, ...] = (
    "../etc/passwd",
    "../../etc/passwd",
    "ab/../../etc/passwd.gz",
    "/etc/passwd",
    "ab/../../../../../../etc/passwd.gz",
    "ab/" + "c" * 32 + ".gz/../../x",
    "ab/" + "c" * 32 + ".GZ",  # 大写后缀
    "ab/" + "c" * 32 + ".html.gz",  # 双后缀
    "ab/" + "C" * 32 + ".gz",  # 大写 hex
    "a/" + "c" * 32 + ".gz",  # 目录 1 位
    "abc/" + "c" * 32 + ".gz",  # 目录 3 位
    "ab/" + "c" * 31 + ".gz",  # 文件名 31 位
    "ab/" + "c" * 32,  # 无后缀
    "",
)


@pytest.mark.parametrize("key", TRAVERSAL_KEYS)
def test_对抗_异常storage_key一律404(key: str, tmp_path: Path):
    """库里的 `storage_key` 被手工改成穿越形状 → 404（不是 400、不是 500）。

    即使 `media_root` 外面真的有一个可读文件，响应也必须同形 404——
    三种拒绝同形是设计 §9.2 的明确要求（不泄露拒绝原因）。
    """
    outside = tmp_path.parent / "qa-outside-secret.gz"
    outside.write_bytes(gzip.compress(b"SECRET-PAYLOAD", compresslevel=6, mtime=0))
    root = tmp_path / "media"
    root.mkdir()

    client, conn = _snapshot_client(root, key=key)
    response = client.get("/api/items/7/snapshot")

    assert response.status_code == 404, f"key={key!r} 没被拒"
    assert response.content == b""
    assert response.headers["x-content-type-options"] == "nosniff"
    assert b"SECRET" not in response.content
    assert "storage_key" not in response.text
    outside.unlink()


@pytest.mark.parametrize(
    "key",
    [
        "../etc/passwd",
        "ab/../../etc/passwd.gz",
        "/etc/passwd",
        "ab/" + "c" * 32 + ".html.gz",
        "",
    ],
)
def test_对抗_is_valid_key挡住同一组穿越形状(key: str):
    """同一组形状在 `layout.is_valid_key` 这一层也必须被挡住（双重防线）。"""
    from kb.media import layout

    assert layout.is_valid_key(key) is False, f"{key!r} 通过了 KEY_RE"


def _make_dir_escape(root: Path, outside: Path) -> None:
    """让 `root/'ab'` 指向 `root` **之外**的目录（`outside`）。

    两条路各有各的平台限制，都试一遍：

    * POSIX：`os.symlink`（平板 Linux 走这条）。
    * Windows：普通用户没 `SeCreateSymbolicLinkPrivilege`（WinError 1314）；
      **目录连接点（junction）不需要特权**，用 `_winapi.CreateJunction`。

    两条都失败才 skip——skip 会出现在报告里，不会被当成通过。
    """
    link = root / "ab"
    link.parent.mkdir(parents=True, exist_ok=True)

    try:
        link.symlink_to(outside, target_is_directory=True)
        return
    except (OSError, NotImplementedError) as exc:
        first = exc

    if sys.platform == "win32":  # pragma: no cover - 平台分支
        try:
            import _winapi

            _winapi.CreateJunction(str(outside), str(link))
            return
        except Exception as exc:  # noqa: BLE001
            pytest.skip(
                f"本机既不能建符号链接（{type(first).__name__}）也不能建 junction"
                f"（{type(exc).__name__}）：目录逃逸这条兜底只能在有权限的机器上验"
            )

    pytest.skip(
        f"本机不能建目录软链接（{type(first).__name__}: {first}），"
        "目录逃逸这条兜底只能记录为『必须真机验』"
    )


def test_对抗_目录逃出media_root必须404(tmp_path: Path):
    """`resolve()` + `is_relative_to(root)` 那道兜底：key 格式合法，但路径逃出去了。

    构造：`media_root/ab` 是指向 `media_root` 之外某个目录的链接/连接点，
    外部目录里放一个真文件，文件名恰好是 32 位 hex + `.gz`。这样
    `layout.is_valid_key("ab/<32hex>.gz")` 为真、`path.is_file()` 也为真，
    只有 `resolve()` 之后的那次 `is_relative_to(root)` 能拦住它。
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    name = "c" * 32 + ".gz"
    (outside / name).write_bytes(b"SECRET-PAYLOAD-NOT-GZIP")

    root = tmp_path / "media"
    root.mkdir()
    _make_dir_escape(root, outside)

    # 夹具自检：不做那道兜底的话，这个路径**确实**指到外部文件。
    escaped = (root / "ab" / name).resolve()
    assert escaped.is_file(), "夹具没搭好：逃逸路径上没有文件"
    assert not escaped.is_relative_to(root.resolve()), "夹具没搭好：路径没逃出去"

    response = _snapshot_client(root, key=f"ab/{name}")[0].get("/api/items/7/snapshot")

    assert response.status_code == 404
    assert b"SECRET" not in response.content


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 C：软删条目
# ══════════════════════════════════════════════════════════════════════


def _strip_sql_comments(sql: str) -> str:
    return "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    )


def test_对抗_取快照的SQL带软删守卫且守卫在代码里不是注释():
    """`_SNAPSHOT_FOR_ITEM_SQL` 去掉注释行后**仍然**含 `deleted_at is null`。

    只在注释里出现是很容易发生的退化（有人在 SQL 里写「已经保证 deleted_at 非空」
    的说明，检查的人 grep 到了就当验过了）。这里剥掉注释再断言。
    """
    sql = _strip_sql_comments(attachments_store._SNAPSHOT_FOR_ITEM_SQL)  # noqa: SLF001
    flat = " ".join(sql.split())

    assert "join items i on i.id = a.item_id" in flat
    assert "i.deleted_at is null" in flat
    # 守卫必须在 WHERE 段里（而不是出现在 select 列表或 order by）
    where = flat.split("where", 1)[1].split("order by", 1)[0]
    assert "i.deleted_at is null" in where


def test_对抗_软删与未软删两行假数据各跑一次(tmp_path: Path):
    """同一份磁盘文件，假连接分别回「活着」/「软删（无行）」→ 200 / 404 同形。"""
    _put_gzip(tmp_path, HTML)

    alive = _snapshot_client(tmp_path)[0].get("/api/items/7/snapshot")
    assert alive.status_code == 200

    conn = _RecConn()
    handler = snapshot_api.download(_Pool(conn), tmp_path)  # type: ignore[arg-type]
    app = Starlette(routes=[Route("/api/items/{item_id:int}/snapshot", handler)])
    deleted = TestClient(app).get("/api/items/7/snapshot")

    assert deleted.status_code == 404
    assert deleted.content == b""
    # 软删分支真的**查了库**（而不是提前返回）：SQL 里带了软删守卫
    assert conn.seen, "软删分支没查库"
    sql = " ".join(_strip_sql_comments(conn.seen[0][0]).split())
    assert "deleted_at is null" in sql


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 D：列表 SQL 的列数（14 列必须 IndexError，不能被吞）
# ══════════════════════════════════════════════════════════════════════


def _row14() -> list[object]:
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    return [7, "article", "u", "t", "d", now, "unread", None, 0, 0, 0, 0, False, None]


def _row15(last: object = True) -> list[object]:
    return [*_row14(), last]


def test_对抗_14列假行必须IndexError而不是静默False():
    """声称「读 `row[14]`」的机器判据：**14 列必须抛 `IndexError`**。

    如果哪天有人在 `_summary_from_row` 外面包 `try/except: pass`（或者给
    `has_snapshot` 加了 `row[14] if len(row) > 14 else False` 的兜底），
    列表会静默把所有条目显示成「没有快照」——那正是最难在生产里发现的一类 bug：
    界面上什么都不缺，只是那个链接永远不出现。
    """
    with pytest.raises(IndexError):
        items_store._summary_from_row(_row14())  # noqa: SLF001

    summary = items_store._summary_from_row(_row15(True))  # noqa: SLF001
    assert summary.has_snapshot is True


def test_对抗_第15列与第13列互换时能被发现():
    """防「读错列」：把 `fetch_failed` 与 `has_snapshot` 设成相反值。

    读成 `row[12]` 会得到 False 并通过 `is False` 断言——所以这一条同时断言
    两个字段，任何一个串位都红。
    """
    rows = [
        [*_row14(), True],  # fetch_failed=False, has_snapshot=True
        [*_row14()[:12], True, None, False],  # fetch_failed=True, has_snapshot=False
    ]

    first = items_store._summary_from_row(rows[0])  # noqa: SLF001
    second = items_store._summary_from_row(rows[1])  # noqa: SLF001

    assert (first.fetch_failed, first.has_snapshot) == (False, True)
    assert (second.fetch_failed, second.has_snapshot) == (True, False)


def test_对抗_LIST_SQL的最后一次select项就是has_snapshot():
    """结构判据：`_LIST_SQL` 的 select 列表**最后一列**是 `coalesce(s.has_snapshot…)`。

    插在中间会让后面每一列的下标错位（`fetch_error` 读到 `saved_at`，不报错）。
    """
    sql = _strip_sql_comments(items_store._LIST_SQL)  # noqa: SLF001
    head = sql.split("from items i", 1)[0]
    select_list = " ".join(head.split("select", 1)[1].split())

    assert select_list.rstrip().endswith("coalesce(s.has_snapshot, false)")
    assert select_list.count(",") >= 14
    # 列表 SQL 不许取 storage_key（那是可直接取文件的句柄）
    assert "storage_key" not in sql


def test_对抗_LIST_SQL的lateral里带role过滤():
    sql = " ".join(_strip_sql_comments(items_store._LIST_SQL).split())  # noqa: SLF001
    lateral = sql.split("left join lateral (", 2)[2]

    assert "role = 'snapshot'" in lateral.split(") s on true", 1)[0]


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 E：2 MiB 闸门边界（真实高熵字节，不 monkeypatch 常量）
# ══════════════════════════════════════════════════════════════════════


def _make_gzip_of_size(target: int) -> tuple[bytes, int]:
    """构造一段高熵字节，使其 gzip 后长度**恰好**等于 `target`。

    做法：随机数据走 deflate 的 stored 块，压缩后长度与输入长度 1:1 增长（常数
    偏移）。先量一次偏移，再按差值修正——通常 1–2 次迭代收敛，比逐字节扫快几百倍。
    """
    import os

    max_bytes = media_snapshot.MAX_GZ_BYTES
    data = os.urandom(max_bytes + 4096)

    def size_of(n: int) -> int:
        return len(gzip.compress(data[:n], compresslevel=6, mtime=0))

    n = target
    for _ in range(8):
        delta = size_of(n) - target
        if delta == 0:
            return data[:n], size_of(n)
        n -= delta
        if n <= 0:
            break
    raise AssertionError(f"构造不出 gzip 长度恰为 {target} 的载荷")


@pytest.mark.parametrize(
    "target", [media_snapshot.MAX_GZ_BYTES - 1, media_snapshot.MAX_GZ_BYTES]
)
def test_对抗_闸门边界内必须放行(target: int):
    """`MAX-1` 与 `MAX` 都必须产出 blob（闸门是 `>`，不是 `>=`）。"""
    payload, actual = _make_gzip_of_size(target)
    assert actual == target

    result = media_snapshot.pack(payload, item_id=ITEM_ID)

    assert result.blob is not None, (
        f"压缩后 {actual} 字节被拦了（上限 {media_snapshot.MAX_GZ_BYTES}）"
    )
    assert result.size_bytes == target
    assert len(result.blob.data) == target
    assert result.blob.storage_key.endswith(".gz")


def test_对抗_闸门边界外必须拦下且带具体数字():
    """`MAX+1` 必须拦下，且 `size_bytes` 如实反映（它要进 `props.snapshotError`）。"""
    target = media_snapshot.MAX_GZ_BYTES + 1
    payload, actual = _make_gzip_of_size(target)
    assert actual == target

    result = media_snapshot.pack(payload, item_id=ITEM_ID)

    assert result.blob is None
    assert result.size_bytes == target


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 F：空字节 / 非 bytes
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("value", [b"", None])
def test_对抗_pack对空与None不抛且不产出blob(value: object):
    result = media_snapshot.pack(value, item_id=ITEM_ID)  # type: ignore[arg-type]

    assert result.blob is None
    assert result.size_bytes == 0


def test_对抗_pack对str输入的行为被如实记录():
    """⚠️ **这条钉的是当前实现的边界，也是一个已上报的 docstring 偏差。**

    `pack()` 的 docstring 写「**不抛异常**」，但对 `str` 输入 `gzip.compress`
    抛 `TypeError`（实测）。生产路径不受影响：`_take_html` 先用
    `isinstance(raw, bytes)` 过滤，非 bytes 一律当「没有可存的页面」。
    已在 QA 报告里要求工程师把 docstring 收窄成「对 bytes 输入不抛异常」或加守卫。
    """
    with pytest.raises(TypeError):
        media_snapshot.pack("字符串", item_id=ITEM_ID)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [b"", None, "字符串", 123, bytearray(b"")])
def test_对抗_非bytes在worker里不抛也不写行(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: object
):
    """`_take_html` 是生产路径上的类型闸门：非 bytes → 当「没有可存的页面」。

    判据：`run_fetch` 不抛、不写盘、不 insert、不写 snapshotError（那不是错误）。
    """
    outcome = _outcome()
    assert outcome.data is not None
    object.__setattr__(outcome.data, "html", value)  # frozen dataclass，绕过一次
    conn = _RecConn()

    _run_fetch(monkeypatch, conn, outcome=outcome, media_root=tmp_path)

    assert not conn.has("insert into attachments")
    assert conn.snapshot_errors() == []
    assert list(tmp_path.rglob("*.gz")) == []
    assert conn.has("set state = 'done'")


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 G：`_safe_stem` 的边界
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("...", ""),
        ("   ", ""),
        ("\t\n\r", "___"),
        ("", ""),
        (". . .", ""),
        ("🙂🙂🙂", "🙂🙂🙂"),
        ("标" * 80, "标" * 80),
        ("标" * 81, "标" * 80),
        ("标" * 400, "标" * 80),
        (" 中间 空格 ", "中间 空格"),
        ("a/b\\c", "a_b_c"),
        ("<>:|?*", "______"),
    ],
)
def test_对抗_safe_stem边界(title: str, expected: str):
    assert snapshot_api._safe_stem(title) == expected  # noqa: SLF001


def test_对抗_空标题与纯符号标题都落到常量文件名():
    for title in ("", "...", "   ", "\x00"):
        disposition = snapshot_api.content_disposition(title, 99)
        assert 'filename="snapshot-99.html"' in disposition
        extended = disposition.split("filename*=UTF-8''", 1)[1]
        assert _TITLE_RE.fullmatch(extended)


def test_对抗_80个中文字的响应头长度仍在安全区():
    """80 个中文字经 `quote` 后每字 9 字节 = 720，加常量名与其余部分 < 1 KB。"""
    disposition = snapshot_api.content_disposition("标" * 400, 12345)

    assert len(disposition.encode()) < 1024
    assert len(disposition.split("filename*=UTF-8''", 1)[1]) == 80 * 9 + len(".html")


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 H：详情端点的 attachments
# ══════════════════════════════════════════════════════════════════════


def _detail_client(monkeypatch: pytest.MonkeyPatch, rows: list[object]) -> TestClient:
    monkeypatch.setattr(items_api.items_store, "get_item", lambda _c, _i: _detail())
    monkeypatch.setattr(items_api.items_store, "item_jobs", lambda _c, _i: [])
    monkeypatch.setattr(
        items_api.attachments_store, "list_for_item", lambda _c, _i: rows
    )
    return TestClient(
        Starlette(
            routes=[
                Route("/api/items/{item_id:int}", items_api.detail(_Pool(_RecConn())))
            ]
        )  # type: ignore[arg-type]
    )


def test_对抗_没有附件时attachments是空数组(monkeypatch: pytest.MonkeyPatch):
    body = _detail_client(monkeypatch, []).get("/api/items/7").json()

    assert "attachments" in body
    assert body["attachments"] == []


def test_对抗_即便store对象带storage_key也不会漏(monkeypatch: pytest.MonkeyPatch):
    """比工程师那条更狠：给的**不是** `AttachmentInfo`，而是一个**多带
    `storage_key` 属性**的朴素对象。

    端点逐键枚举，所以就算将来 `AttachmentInfo` 加了那个字段、或者有人换了实现
    返回了带 key 的对象，它也不会被序列化出去。这是安全性质，不能只靠「今天的
    dataclass 里没有那个字段」。
    """
    row = types.SimpleNamespace(
        id=7,
        role="snapshot",
        mime="application/octet-stream",
        size_bytes=42,
        created_at=datetime(2026, 11, 30, 5, 12, 30, tzinfo=timezone.utc),
        storage_key="ab/" + "c" * 32 + ".gz",
        sha256="d" * 64,
    )

    body = _detail_client(monkeypatch, [row]).get("/api/items/7").json()

    dumped = json.dumps(body, ensure_ascii=False)
    assert "storageKey" not in dumped
    assert "storage_key" not in dumped
    assert "ab/" + "c" * 32 not in dumped
    assert "d" * 64 not in dumped
    assert set(body["attachments"][0]) == {
        "id",
        "role",
        "mime",
        "sizeBytes",
        "createdAt",
    }


def test_对抗_详情响应里attachments之外一个键都不能少(monkeypatch: pytest.MonkeyPatch):
    body = _detail_client(monkeypatch, []).get("/api/items/7").json()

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


# ══════════════════════════════════════════════════════════════════════
# 对抗用例 I：SPA 端点的 404 三态必须完全同形（不泄露拒绝原因）
# ══════════════════════════════════════════════════════════════════════


def _404_fingerprint(response: object) -> tuple[object, bytes, str]:
    headers = getattr(response, "headers")
    return (
        getattr(response, "status_code"),
        getattr(response, "content"),
        headers.get("x-content-type-options", ""),
    )


def test_对抗_四种拒绝的响应完全同形(tmp_path: Path):
    """无行 / key 不合法 / 文件不在 / 软删 —— 四种拒绝的状态码、响应体、头必须全等。

    差异化响应会把这个端点变成存在性探针（设计 §9.2）。
    """
    _put_gzip(tmp_path, HTML)

    no_row = _404_fingerprint(
        TestClient(
            Starlette(
                routes=[
                    Route(
                        "/api/items/{item_id:int}/snapshot",
                        snapshot_api.download(_Pool(_RecConn()), tmp_path),  # type: ignore[arg-type]
                    )
                ]
            )
        ).get("/api/items/7/snapshot")
    )

    bad_key = _404_fingerprint(
        _snapshot_client(tmp_path, key="../etc/passwd")[0].get("/api/items/7/snapshot")
    )

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    missing_file = _404_fingerprint(
        _snapshot_client(empty_root)[0].get("/api/items/7/snapshot")
    )

    assert no_row == bad_key == missing_file
    assert no_row == (404, b"", "nosniff")
