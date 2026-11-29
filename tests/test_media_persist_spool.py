"""`persist.Spool`：流式落盘 + 原子改名（纯单测，不碰库）。

## 这一组守什么

`Spool` 是本轮唯一新增的**有状态**对象，而它管的是一个进程外的资源
（`/media/.incoming/` 里的临时文件）。状态类 bug 的形态都很安静：

1. **sha256 与落盘字节不对应**（判据 1）。文件不重编码，所以「落盘字节」就是
   「上传字节」，增量哈希必须是最终哈希。算错的后果不是报错，是「同内容二次
   上传变成两条条目」——幂等静默失效。
2. **没 `place` 就退出时留下临时文件**（判据 3）。文件路径上有四条提前返回与
   三个异常出口，漏一处的表现是 `.incoming/` 被慢慢吃掉，而
   `clean_incoming()` 只在进程启动时跑。
3. **磁盘满时把 `.part` 留成垃圾**（判据 6）。那是失败路径里最坏的形态：
   用户清理了空间，垃圾还在，而且它长得像正式文件。
4. **`place` 的目标已存在时覆盖**（判据 5）。key 含内容哈希，同 key 必同内容，
   覆盖是多一次 IO；但更糟的是「同 key 不同内容」时静默替换掉正式文件。

## 为什么不用 `tmp_path` 以外的夹具

`Spool` 的全部契约都在文件系统上（哪个路径存在、`.incoming/` 里有没有东西），
而 `tmp_path` 就是那个文件系统。mock 掉 `open` / `os.replace` 只能验
「调用了什么」，验不出「磁盘上留下了什么」——而后者才是用户能看见的事实。
唯一的例外是判据 6：磁盘满**必须**靠 monkeypatch 制造，本机的 tmp 分区
不会因为一条用例满掉。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from kb.media import config, persist


def _incoming(media_root: Path) -> list[Path]:
    """`.incoming/` 里的条目。目录不存在时返回空列表。"""
    incoming = media_root / config.INCOMING_DIR
    return sorted(incoming.iterdir()) if incoming.is_dir() else []


# ── 判据 1：增量 sha256 与字节数 ───────────────────────────


def test_三次写入的字节数与哈希都等于完整字节(tmp_path: Path) -> None:
    """`size_bytes` = 三次之和，`sha256` = `hashlib.sha256(完整字节)`。

    这是「文件不重编码，所以增量哈希就是最终哈希」这句话的可执行形态。
    算错的后果不是异常，是幂等查询永远查不到——同一份 PDF 传两次得到两条条目。
    """
    parts = [b"%PDF-1.7\n", b"1 0 obj\n", b"<< /Type /Catalog >>\n"]
    spool = persist.Spool.create(tmp_path)
    try:
        for part in parts:
            spool.write(part)
        size, digest = spool.finish()
    finally:
        spool.discard()

    assert size == sum(len(part) for part in parts)
    assert digest == hashlib.sha256(b"".join(parts)).hexdigest()


def test_空块不影响结果(tmp_path: Path) -> None:
    """`request.stream()` 在 `more_body` 之后会吐空块。

    空块的 `len` 是 0、`update` 是无操作，所以它不该改变任何结果——
    这条防「把空块当成结束信号」或者「把空块计入长度」。
    """
    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"abc")
        spool.write(b"")
        spool.write(b"def")
        size, digest = spool.finish()
        spool.place(tmp_path, "ab/" + "c" * 32 + ".zip")

    assert size == 6
    assert digest == hashlib.sha256(b"abcdef").hexdigest()


def test_finish可以调用两次且第二次返回同样的值(tmp_path: Path) -> None:
    """`place` 内部会调 `finish`，而调用方往往在 `place` 之前已经调过一次。

    第二次调用必须返回缓存值而不是「对已经关闭的句柄再算一遍」。
    """
    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"12345")
        first = spool.finish()
        second = spool.finish()
        spool.place(tmp_path, "ab/" + "d" * 32 + ".pdf")

    assert first == second == (5, hashlib.sha256(b"12345").hexdigest())


def test_收尾之后写入是编程错误(tmp_path: Path) -> None:
    """`finish()` 之后 `write` 抛 `RuntimeError`。

    静默丢弃的后果是「文件少了一段，而 sha256 恰好与它自洽」——那份文件在
    库里是完整的，下载回来是截断的，而没有任何一层报错。
    """
    spool = persist.Spool.create(tmp_path)
    try:
        spool.write(b"abc")
        spool.finish()
        with pytest.raises(RuntimeError):
            spool.write(b"def")
    finally:
        spool.discard()


# ── 判据 2：place 之后的磁盘状态 ───────────────────────────


def test_place之后正式路径有文件且incoming为空(tmp_path: Path) -> None:
    """写完之后：正式路径存在、`.incoming/` 里一个条目都不剩。"""
    key = "ab/" + "e" * 32 + ".pdf"
    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"%PDF-1.7 payload")
        spool.place(tmp_path, key)

    assert (tmp_path / key).read_bytes() == b"%PDF-1.7 payload"
    assert _incoming(tmp_path) == [], "place 之后 `.incoming/` 里还有残留"


def test_place会建出key的父目录(tmp_path: Path) -> None:
    """`storage_key` 带 2 位目录（`ab/`），而上传路径没有 `store_media` 的
    `_ensure_root` 那一步。目录不存在对上传来说是可恢复的，不该变成 500。
    """
    key = "cd/" + "f" * 32 + ".docx"
    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"PK\x03\x04 fake")
        spool.place(tmp_path, key)

    assert (tmp_path / key).is_file()


# ── 判据 3：没 place 就退出 → 自动删 ───────────────────────


def test_没place就退出with时临时文件被删(tmp_path: Path) -> None:
    """**这条是上下文管理器的全部意义。**

    文件路径上有四条提前返回（413 超限、415 格式、400 损坏、200 幂等命中）
    与三个异常出口。手写清理漏一处的表现是 `.incoming/` 被慢慢吃掉，
    而 `clean_incoming()` 只在进程启动时跑。
    """
    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"abc")
        assert spool.path.exists()

    assert _incoming(tmp_path) == []


def test_退出with时抛异常也删(tmp_path: Path) -> None:
    """异常出口（`mime_of_file` 抛 415/400）同样会触发 `__exit__`。

    这是 `with` 相对「记得在 finally 里删」的唯一优势：异常路径不需要
    单独写一遍。
    """
    with pytest.raises(ValueError):
        with persist.Spool.create(tmp_path) as spool:
            spool.write(b"abc")
            raise ValueError("mime 不在白名单")

    assert _incoming(tmp_path) == []


def test_place之后再退出with不会删正式文件(tmp_path: Path) -> None:
    """`place` 是唯一「不删」的出口。它之后 `__exit__` 必须什么都不做。

    写成「总是 discard」的后果是「上传成功、库里有一行、磁盘上没有文件」，
    而 `/api/media` 会 404——最容易被误判成「数据库没数据」。
    """
    key = "ab/" + "1" * 32 + ".xlsx"
    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"PK\x03\x04 payload")
        spool.place(tmp_path, key)

    assert (tmp_path / key).read_bytes() == b"PK\x03\x04 payload"


# ── 判据 4：discard 幂等 ───────────────────────────────────


def test_discard幂等(tmp_path: Path) -> None:
    """对一个已经删掉的路径再调一次不抛。

    重复调用的场景是真的：异常路径上调用方可能自己 `discard` 一次，
    `__exit__` 再兜一次。抛在这里会让一个「本来只是 415」的请求变成 500。
    """
    spool = persist.Spool.create(tmp_path)
    spool.write(b"abc")
    spool.discard()
    spool.discard()

    assert _incoming(tmp_path) == []


def test_discard在place之后调用也不抛(tmp_path: Path) -> None:
    """`place` 成功后再 discard：临时文件已经不在，正式文件不该被碰。"""
    key = "ab/" + "2" * 32 + ".doc"
    spool = persist.Spool.create(tmp_path)
    spool.write(b"payload")
    spool.place(tmp_path, key)

    spool.discard()

    assert (tmp_path / key).read_bytes() == b"payload"


# ── 判据 5：目标已存在 ────────────────────────────────────


def test_place时目标已存在只删临时文件(tmp_path: Path) -> None:
    """key 由内容哈希派生，同 key 必然同内容，所以「已存在」= 重放。

    目标文件的内容必须**不变**：若这里写成无条件 `os.replace`，同 key 不同
    内容的情形（只可能来自编程错误或哈希碰撞）会静默替换掉正式文件。
    """
    key = "ab/" + "3" * 32 + ".zip"
    final = tmp_path / key
    final.parent.mkdir(parents=True)
    final.write_bytes(b"ORIGINAL")

    with persist.Spool.create(tmp_path) as spool:
        spool.write(b"NEW")
        spool.place(tmp_path, key)

    assert final.read_bytes() == b"ORIGINAL"
    assert _incoming(tmp_path) == []


# ── 判据 6：磁盘满 ────────────────────────────────────────


def test_place遇到OSError时原样抛且清掉临时文件(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """磁盘满 / 只读 → `OSError` 原样抛给调用方（API 映射 507），
    且**临时文件被清掉**。

    在磁盘满时把 `.part` 留成垃圾是最坏的失败形态：用户清理了空间，
    垃圾还在，而且它长得像正式文件。
    """
    key = "ab/" + "4" * 32 + ".pdf"

    def boom(_src: object, _dst: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(persist.os, "replace", boom)

    spool = persist.Spool.create(tmp_path)
    spool.write(b"payload")
    with pytest.raises(OSError):
        spool.place(tmp_path, key)

    assert _incoming(tmp_path) == [], "磁盘满时把 `.part` 留成了垃圾"
    assert not (tmp_path / key).exists()


def test_create在磁盘满时抛OSError并交给调用方(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建 `.incoming/` 失败也是 `OSError`：磁盘闸门的唯一原则是
    「第一个字节落到 `media_root` 之前」。

    这里 monkeypatch `Path.mkdir` 而不是 `open`：目录建不出来时 `open` 会
    抛 `FileNotFoundError`（同样是 `OSError`），但那样的报错说「文件不存在」，
    而真实原因是「磁盘满了」——错误信息指错方向最难查。
    """
    media_root = tmp_path / "media"

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "mkdir", boom)

    with pytest.raises(OSError):
        persist.Spool.create(media_root)


# ── 回归：write_bytes 的口径没被这次重构改掉 ────────────────


def test_write_bytes仍然是先写incoming再改名(tmp_path: Path) -> None:
    """`_incoming_temp_path` 抽出来之后，`write_bytes` 的行为必须一个字未变。

    这条只验两件事（其余由 `tests/test_media_persist.py` 的既有用例覆盖）：
    正式路径最终有字节、`.incoming/` 干净。写成「直接往正式路径写」的话，
    worker 被 kill 会留下半张图，而 `/api/media` 会把它当正常图返回。
    """
    key = "ab/" + "5" * 32 + ".jpg"
    persist.write_bytes(tmp_path, key, b"\xff\xd8\xff jpeg")

    assert (tmp_path / key).read_bytes() == b"\xff\xd8\xff jpeg"
    assert _incoming(tmp_path) == []


def test_write_bytes已存在就跳过(tmp_path: Path) -> None:
    """同 key 同内容，重写一遍只是多一次 IO 与一次改 mtime。"""
    key = "ab/" + "6" * 32 + ".png"
    persist.write_bytes(tmp_path, key, b"FIRST")
    persist.write_bytes(tmp_path, key, b"SECOND")

    assert (tmp_path / key).read_bytes() == b"FIRST"
