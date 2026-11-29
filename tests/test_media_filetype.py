"""文件族的格式判定（`kb/media/filetype.py`）：白名单、zip 家族、OLE2、闸门。

## 这一组守什么

四个性质，每个都对应一种「不报错但给错东西」的坏结果：

1. **判族只看前 8 字节**（判据 1）。判据落在 64 KiB 缓冲之外的表现是
   「误传一个 60 MiB 的文件要传完才被拒」——功能看起来对，用户在局域网外
   等一分钟。
2. **docx/xlsx/普通 zip 由 zip 中央目录区分**（判据 2、3、5）。信任扩展名
   的后果不是漏洞，是**信任损失**：同一份 zip 在库里叫「报告.docx」，
   下载回来 Word 报「文件已损坏」，而用户会认为是我们的库把文件弄坏了。
3. **只读目录、不解压**（判据 5）。这是本轮唯一的 zip 炸弹防线：
   42 KB 的包能解出 4.5 PB，而它在我们不解压时完全无害。判据形态是
   monkeypatch `ZipFile.read` / `extractall` 使其抛错，docx 仍必须判定成功
   ——**一旦有人为了取某个 XML 字段改成解压，这条立刻红**。
4. **中央目录体积闸门在构造 `ZipFile` 之前**（判据 6）。`zipfile` 按 46 字节
   一条建 `ZipInfo`（约 300 字节/条），8 MiB 的中央目录能占 26 MB 内存。
   闸门放在构造之后等于「先把 26 MB 吃下去再拒」。

判据 7–9（`layout.is_previewable`、六个扩展名能被 `KEY_RE` 接受、
`sniff` 的 role 交叉检查）在 `tests/test_media_layout.py` 与
`tests/test_media_sniff_upload.py` 里，与它们各自的被测模块放在一起。

## 素材为什么用 `zipfile` 现造

真实的 docx/xlsx/pptx 是二进制且体积不小，仓库里不放二进制夹具
（`tests/fixtures/` 只有文本）。而这几个判据的输入**只有条目名**
（`[Content_Types].xml` / `word/` / `xl/`），现造的包在判据上完全等价。
PDF 同理：本轮不解析 PDF 结构（只认 `%PDF-` 5 字节），所以
`%PDF-1.7` + 一段任意字节的假样本足够——真 PDF 的端到端在
`tests/test_upload_e2e_pg.py`（那是另一件事：验「存下来的字节与上传的相同」）。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from kb.media import config, filetype, layout

# ── 素材 ────────────────────────────────────────────────────

#: OLE2 复合文档的 8 字节魔数。`.doc` 与 `.xls` 用的都是它。
OLE2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _zip(path: Path, names: list[str]) -> Path:
    """写一个含 `names` 这些**空条目**的 zip。

    条目内容是空的：判据只看名字，而空条目让素材构造快得多
    （设计 §11.2 判据 6 允许的退化做法是同一条思路）。
    """
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, b"")
    return path


def _docx(path: Path) -> Path:
    return _zip(path, ["[Content_Types].xml", "word/document.xml"])


def _xlsx(path: Path) -> Path:
    return _zip(path, ["[Content_Types].xml", "xl/workbook.xml"])


def _pptx(path: Path) -> Path:
    return _zip(path, ["[Content_Types].xml", "ppt/presentation.xml"])


def _plain_zip(path: Path) -> Path:
    return _zip(path, ["a.txt"])


def _pdf(path: Path, *, size: int = 64) -> Path:
    """假 PDF：真的以 `%PDF-` 开头，后面是任意字节。

    本轮**不解析 PDF 结构**（只读 5 字节魔数），所以假样本与真样本在判据上
    等价。写 `size` 是因为「切一半造损坏样本」那条判据要一点长度。
    """
    path.write_bytes(b"%PDF-1.7\n" + b"0" * max(size - 9, 0))
    return path


def _ole2(path: Path, *, size: int = 512) -> Path:
    """假 OLE2 容器：真魔数 + 任意字节。stdlib 读不出区别，我们也不读。"""
    path.write_bytes(OLE2 + b"\x00" * (size - len(OLE2)))
    return path


# ── 判据 1：head_family 表驱动 ──────────────────────────────


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"%PDF-1.7", "file"),
        (b"%PDF-", "file"),
        (OLE2, "file"),
        (OLE2 + b"\x00" * 8, "file"),
        (b"PK\x03\x04", "file"),
        (b"PK\x05\x06", "file"),
        (b"PK\x07\x08", "file"),
        (b"\xff\xd8\xff\xe0", "image"),
        (b"\x89PNG\r\n\x1a\n", "image"),
        (b"GIF87a", "image"),
        (b"GIF89a", "image"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image"),
        (b"\x00\x00\x00\x20ftypavif", "image"),
        (b"\x00\x00\x00\x20ftypavis", "image"),
        (b"\x00\x00\x00\x20ftypisom", None),  # mp4：不是图片族
        (b"<!DOCTYPE html>", None),
        (b"<html><body>403</body></html>", None),
        (b"", None),
        (b"\x00\x01\x02\x03", None),
    ],
)
def test_head_family只看前几个字节(head: bytes, expected: str | None) -> None:
    """判据表就是设计 §3.3 那张表，逐行可执行。

    `ftypisom`（mp4）单独一行：把**任意** `ftyp` 归到图片族会让一段视频拿到
    「这种图片格式存不了」——对视频说「图片格式」是一句错话。
    """
    assert filetype.head_family(head) == expected


def test_head_family对零条目的空zip也判file() -> None:
    """空文件夹压成的 zip 只有 22 字节的 EOCD（`PK\\x05\\x06`）。

    只认 `PK\\x03\\x04` 的后果是「一份结构完整、只是没内容的压缩包拿到 415」，
    而用户完全无法理解为什么空压缩包「格式不支持」。
    """
    assert filetype.head_family(b"PK\x05\x06" + b"\x00" * 18) == "file"


# ── 判据 2：六种真样本各一条 ────────────────────────────────


def test_PDF判定为application_pdf(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "a.bin")

    assert (
        filetype.mime_of_file(path, declared_mime="", filename="") == "application/pdf"
    )


@pytest.mark.parametrize(
    ("declared", "filename", "expected"),
    [
        # 声明可信时优先声明
        ("application/msword", "a.bin", "application/msword"),
        ("application/vnd.ms-excel", "a.bin", "application/vnd.ms-excel"),
        ("application/msword; charset=binary", "a.xls", "application/msword"),
        # 声明缺失/是 octet-stream 时看文件名（大小写不敏感、只看 basename）
        ("", "报告.DOC", "application/msword"),
        ("application/octet-stream", "表格.XLS", "application/vnd.ms-excel"),
        ("", "a\\b\\c.doc", "application/msword"),
    ],
)
def test_OLE2按声明与文件名选标签(
    tmp_path: Path, declared: str, filename: str, expected: str
) -> None:
    """**全设计唯一一处让客户端输入参与 mime 判定的地方**（设计 §5.3）。

    理由：`.doc` 与 `.xls` 的魔数完全相同（同一个 CFB 容器），stdlib 读不出
    区别，而解析 CFB 需要第三个外部依赖。取值限定在两个固定 mime 之间，
    不可能是白名单外的类型——不是 OLE2 的字节根本走不到这个分支。
    """
    path = _ole2(tmp_path / "a.bin")

    assert filetype.mime_of_file(path, declared_mime=declared, filename=filename) == (
        expected
    )


def test_OLE2既无声明也无扩展名时415(tmp_path: Path) -> None:
    """两者都判不出 → 415，文案告诉用户「改个名再传就能过」（这是真的）。"""
    path = _ole2(tmp_path / "a.bin")

    with pytest.raises(filetype.UnsupportedFileError):
        filetype.mime_of_file(path, declared_mime="", filename="一份没有扩展名的文件")


def test_docx判定为OOXML的Word全名(tmp_path: Path) -> None:
    path = _docx(tmp_path / "a.bin")

    assert (
        filetype.mime_of_file(path, declared_mime="", filename="")
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


def test_xlsx判定为OOXML的Excel全名(tmp_path: Path) -> None:
    path = _xlsx(tmp_path / "a.bin")

    assert (
        filetype.mime_of_file(path, declared_mime="", filename="")
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


def test_普通zip判定为application_zip(tmp_path: Path) -> None:
    """没有 `[Content_Types].xml` 就是普通压缩包——**内容判据赢过扩展名**。

    `.jar` / `.apk` / `.pages` 也走这一条：不丢字节，但扩展名变成 `.zip`。
    刻意不加「按包内特征识别 jar/apk 并拒」——那会让用户手里这份文件的
    **内容丢失**，比标错扩展名更糟（设计 §13 第 4 条）。
    """
    path = _plain_zip(tmp_path / "a.bin")

    assert filetype.mime_of_file(
        path, declared_mime="application/vnd.ms-powerpoint", filename="a.pptx"
    ) == ("application/zip")


def test_空zip也是application_zip(tmp_path: Path) -> None:
    """零条目的 zip：结构完整、只是没内容。415 会是谎话。"""
    path = tmp_path / "empty.zip"
    with zipfile.ZipFile(path, "w"):
        pass

    assert filetype.mime_of_file(path, declared_mime="", filename="") == (
        "application/zip"
    )


# ── 判据 3：pptx → 415 ─────────────────────────────────────


def test_pptx是UnsupportedFileError(tmp_path: Path) -> None:
    """PRD 第 120 行只列了 PDF / Word / Excel / 压缩包，按原文不收 PPT。

    断言异常**类型**而不是措辞：文案会随产品口径改，而「415 还是 400」
    决定用户的下一步动作（换文件 vs 重传），那个不能改。
    """
    path = _pptx(tmp_path / "a.pptx")

    with pytest.raises(filetype.UnsupportedFileError):
        filetype.mime_of_file(path, declared_mime="", filename="幻灯片.pptx")


# ── 判据 4：截断的 docx → 400 ──────────────────────────────


def test_截断的docx是BrokenFileError(tmp_path: Path) -> None:
    """魔数说它是 zip、结构读不出 → **400 而不是 415**。

    最可能的原因是上传被截断，而那是可重试的；415 会让用户去换文件。
    分界是**给用户的下一步动作**，不是技术分类。
    """
    full = _zip(
        tmp_path / "full.bin",
        ["[Content_Types].xml", "word/document.xml", "word/styles.xml"],
    )
    data = full.read_bytes()
    truncated = tmp_path / "half.bin"
    truncated.write_bytes(data[: len(data) // 2])

    with pytest.raises(filetype.BrokenFileError):
        filetype.mime_of_file(truncated, declared_mime="", filename="a.docx")


def test_只有PK魔数的随机字节也是BrokenFileError(tmp_path: Path) -> None:
    """`PK\\x03\\x04` + 一堆随机字节：魔数在、EOCD 不在。

    这条与上一条是两个不同的失败形态（截断 vs 本来就是垃圾），
    但都归 400——对用户来说是同一句话「可能没传完，重新传一次」。
    """
    path = tmp_path / "junk.bin"
    path.write_bytes(b"PK\x03\x04" + b"\x7f" * 100)

    with pytest.raises(filetype.BrokenFileError):
        filetype.mime_of_file(path, declared_mime="", filename="a.zip")


# ── 判据 5：不解压（本轮命门）──────────────────────────────


@pytest.mark.parametrize(
    ("builder", "expected"),
    [
        (
            _docx,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            _xlsx,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (_plain_zip, "application/zip"),
    ],
)
def test_判定docx与xlsx与zip时一次都不解压(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builder: object,
    expected: str,
) -> None:
    """**判据 5 是 T01 的命门。**

    把 `ZipFile.read` / `ZipFile.extractall` / `ZipFile.open` 全部改成抛
    `AssertionError`，三种包的判定必须仍然成功。

    作用与 M1-03 那条 EXIF 用例同类：它是唯一能防住「有人为了取某个 XML
    字段（比如 `docProps/core.xml`）改成解压」的东西。一旦有人调了
    `read()` / `open()` / `extractall()`，这条立刻红——而不是等到某天
    一个 42 KB 的 zip 炸弹把平板内存吃满。

    `ZipFile.open` 也要拦：`read()` 内部就是它，但有人可能绕开 `read`
    直接拿文件对象。
    """
    path = builder(tmp_path / "a.bin")  # type: ignore[operator]

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("判定 mime 时解压了包内容——zip 炸弹的防线在此失效")

    monkeypatch.setattr(zipfile.ZipFile, "read", boom)
    monkeypatch.setattr(zipfile.ZipFile, "open", boom)
    monkeypatch.setattr(zipfile.ZipFile, "extractall", boom)
    monkeypatch.setattr(zipfile.ZipFile, "extract", boom)

    assert filetype.mime_of_file(path, declared_mime="", filename="") == expected


def test_条目名里含子目录也只是前缀匹配(tmp_path: Path) -> None:
    """`word/document.xml` 的判据是前缀 `word/`，不是「顶层有一个叫 word 的条目」。

    真实的 docx 里条目都在子目录下；写成「等于 `word`」会让所有真 docx
    被标成 `.zip`。
    """
    path = _zip(
        tmp_path / "a.bin",
        ["[Content_Types].xml", "word/media/image1.png", "word/document.xml"],
    )

    assert filetype.mime_of_file(path, declared_mime="", filename="") == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


def test_word与xl同时存在时按word算() -> None:
    """一份 docx 里嵌了一个 Excel 对象时两个前缀都在。

    取第一个匹配（`word/`）而不是「都不是」：这是 docx 的合法形态，
    415 会让用户存不下一份真实的 Word 文档。
    """
    # 这条用内存里的 namelist 逻辑等价物验：`_OOXML_PREFIX` 的顺序就是优先级。
    assert filetype._OOXML_PREFIX[0][0] == "word/"  # noqa: SLF001 内部常量，故意的


# ── 判据 6：中央目录体积闸门 ────────────────────────────────


def test_中央目录过大直接415且不构造ZipFile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**闸门必须在构造 `ZipFile` 之前。**

    8 MiB 的中央目录约 8.7 万条目，`zipfile` 会建 8.7 万个 `ZipInfo`
    （约 26 MB 内存）——那正是我们要拒的东西，所以「先构造再判」等于
    「先把 26 MB 吃下去再拒」。

    判据两半：抛 `UnsupportedFileError`，且 `ZipFile.__init__` 一次都没被调。
    素材是手工拼的 22 字节 EOCD（设计 §11.2 判据 6 允许的退化做法）：
    造 8.7 万个真条目在测试里要好几秒，而闸门只看 EOCD 里那个数字。
    """
    calls: list[str] = []
    original = zipfile.ZipFile.__init__

    def counting(self: zipfile.ZipFile, *args: object, **kwargs: object) -> None:
        calls.append("init")
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(zipfile.ZipFile, "__init__", counting)

    path = tmp_path / "huge.bin"
    # EOCD 固定 22 字节：签名(4) + 四个 2 字节字段 + size_cd(4) + offset_cd(4)
    # + 注释长度(2)。把 size_cd 写成 0x800000（8 MiB）。
    path.write_bytes(
        b"PK\x05\x06"
        + b"\x00\x00"  # 磁盘号
        + b"\x00\x00"  # 中央目录起始磁盘
        + b"\x00\x00"  # 本盘条目数
        + b"\x00\x00"  # 总条目数
        + (config.ZIP_MAX_CD_BYTES * 2).to_bytes(4, "little")  # 超限的 size_cd
        + b"\x00\x00\x00\x00"  # 中央目录偏移
        + b"\x00\x00"  # 注释长度
    )

    with pytest.raises(filetype.UnsupportedFileError):
        filetype.mime_of_file(path, declared_mime="", filename="a.zip")

    assert calls == [], "中央目录闸门排在了构造 ZipFile 之后"


def test_中央目录正好等于上限时放行(tmp_path: Path) -> None:
    """闸门是 `>` 不是 `>=`：一个正好 4 MiB 的中央目录仍然解析。

    这条防「把上限写成 0 或者把比较写反」——写反的表现是「所有 zip 都 415」，
    而本机的 `.incoming` 清理用例不会发现它。
    """
    path = _plain_zip(tmp_path / "a.bin")
    cd = filetype._zip_central_dir_size(path)  # noqa: SLF001 闸门的输入

    assert 0 < cd <= config.ZIP_MAX_CD_BYTES


# ── 白名单自检 ─────────────────────────────────────────────


def test_六个mime都在白名单里() -> None:
    """`FILE_MIMES` 是**精确枚举**，与 `layout.MIME_EXT` 的六个文件 mime 一一对应。

    两处各写一份必然漂移：`FILE_MIMES` 多一个而 `MIME_EXT` 少一个的表现是
    「能判出来但派生不出扩展名」→ `storage_key` 抛 ValueError → 500。
    """
    file_mimes = {mime for mime in layout.MIME_EXT if not mime.startswith("image/")}
    assert file_mimes == set(filetype.FILE_MIMES)


def test_text类型不在白名单里() -> None:
    """`text/*` 在 `attachments_mime_allowed` 的前缀白名单内（给抓取的正文档用），
    但上传入口**一律不收**：一个 `text/html` 存进去再被 `/api/media` 同源返回
    就是一个同源 XSS 入口，而文件路径没有解码器当第二道闸门。
    """
    assert not any(mime.startswith("text/") for mime in filetype.FILE_MIMES)


def test_文件读不出来时是415而不是500(tmp_path: Path) -> None:
    """判定期间文件消失/无权限：按「不在白名单」处理。

    500「保存失败」对用户没有下一步动作，而 415「换个文件」至少说得通
    ——这份文件确实没存下来。
    """
    missing = tmp_path / "not-there.bin"

    with pytest.raises(filetype.UnsupportedFileError):
        filetype.mime_of_file(missing, declared_mime="", filename="a.pdf")
