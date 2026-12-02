"""③ 全量：所有文档都得过规则检查。PR 上也会跑这条（只查改动文件）。"""

from pathlib import Path

from tools.doc_checks import check_banned_words, run_checks


def test_docs_follow_project_rules() -> None:
    violations = run_checks()
    assert not violations, "文档不合规：\n" + "\n".join(str(v) for v in violations)


# ── 2026-11-27：同一类 bug 的第二处 ──────────────────────────
#
# reuse.py 的 mode_for 修好之后，发现 check_banned_words 里藏着同一个错误：
#   if p.parent.name != "tech": return []
# 只认一层目录，docs/tech/2026/x.md 的父目录叫 2026，于是禁用词检查静默失效。
#
# 这类「按父目录名判定」的写法在项目里可能还有别处，所以测试要覆盖到
# 「多层子目录」，而不只是「直系子目录」。


def test_禁用词检查在技术方案直系目录生效():
    text = "这个问题应该这样处理\n"
    assert check_banned_words(Path("docs/tech/a.md"), text), "直系目录没查出禁用词"


def test_禁用词检查在子目录里也要生效():
    """父目录叫 2026 不是逃脱检查的理由。"""
    text = "这个问题应该这样处理\n"
    violations = check_banned_words(Path("docs/tech/2026/a.md"), text)
    assert violations, "子目录里的技术文档漏过了禁用词检查"


def test_禁用词检查在多层子目录里也要生效():
    text = "理论上这样能跑\n"
    violations = check_banned_words(Path("docs/tech/2026/11/a.md"), text)
    assert violations, "多层子目录里的技术文档漏过了禁用词检查"


def test_禁用词检查不该管非技术目录():
    """prd/specs/research 里这些词多为引用用户原话，查了会大量误报。"""
    text = "用户原话是「大概是蓝色」\n"
    assert check_banned_words(Path("docs/prd/a.md"), text) == []
    assert check_banned_words(Path("docs/specs/a.md"), text) == []


def test_引用块里的禁用词不算作者违规():
    """引用块（> 开头）是别人的话，不是作者判断。

    规则本意是「作者不要用模糊词下结论」。把「模型转写原文」或「用户原话」
    判成违规，会逼着人改写引用——那就毁掉了原文可比对的价值。
    这类误报是规则被关掉的典型起点。
    """
    text = "下面这句是原文：\n\n> 到页面渲染完成，通常只有一两百毫秒。\n\n作者自己的判断在这里。\n"
    assert check_banned_words(Path("docs/tech/a.md"), text) == []


def test_引用块之外的禁用词照样要报():
    """跳过引用不等于放过正文。"""
    text = "> 这是引用，含通常。\n\n这个方案通常能跑通。\n"
    violations = check_banned_words(Path("docs/tech/a.md"), text)
    assert len(violations) == 1, f"只该报正文那一行：{violations}"


def test_文档扫描要递归到子目录(tmp_path, monkeypatch):
    """docs_files 用 glob("*.md") 只扫一层。

    这意味着即使 mode_for / check_banned_words 都修好了，
    子目录里的文档压根不会被发现——修了三处「目录判定」，
    却漏了最上游的「文件发现」。这是同一个根因的第五处表现。

    用假 docs 目录验证，不碰真实仓库。
    """
    from tools.doc_checks import docs_files

    fake = tmp_path / "docs"
    (fake / "tech" / "2026").mkdir(parents=True)
    (fake / "tech" / "top.md").write_text("# 顶层\n", encoding="utf-8")
    (fake / "tech" / "2026" / "deep.md").write_text("# 子目录\n", encoding="utf-8")
    (fake / "tech" / "2026" / "11").mkdir(parents=True)
    (fake / "tech" / "2026" / "11" / "deeper.md").write_text(
        "# 多层\n", encoding="utf-8"
    )

    monkeypatch.setattr("tools.doc_checks.DOC_ROOT", fake)
    found = {p.name for p in docs_files()}

    assert "top.md" in found, "顶层文档没扫到"
    assert "deep.md" in found, "子目录文档没扫到"
    assert "deeper.md" in found, "多层子目录文档没扫到"


# ── 2026-12-02：8 条规则各补「会红 + 近似正例必绿」成对用例 ──────
#
# 报告 §7.3 实测：8 条规则里只有 `check_banned_words` 有直接测试，其余 7 条
# 「每天都在拦文档，但写错了没有任何测试会告诉你」。典型后果：`check_table_rows`
# 逻辑反过来会把所有合规文档判违规，而它零测试。
#
# **为什么必须成对**：只测红 →「实现改成恒红」也通过；只测绿 →「实现改成恒绿」
# 也通过。一条必红 + 一条近似正例，是同时挡住这两个方向的最小成本。

from tools.doc_checks import (  # noqa: E402 - 追加段落，放在文件尾部便于阅读
    check_code_fences,
    check_empty_sections,
    check_filename,
    check_p0_coverage,
    check_placeholders,
    check_referenced_paths,
    check_table_rows,
)

DOC = Path("docs/tech/2026-12-02-验证体系修复设计.md")


# ── check_filename ───────────────────────────────────────────


def test_文件名缺日期要报() -> None:
    problems = check_filename(Path("docs/tech/验证体系修复设计.md"))
    assert [p.rule for p in problems] == ["命名"]


def test_文件名月日各一位要报() -> None:
    """`2026-1-2` 是常见手写形态，格式规则要求两位。"""
    problems = check_filename(Path("docs/tech/2026-1-2-x.md"))
    assert [p.rule for p in problems] == ["命名"]


def test_合规文件名不报() -> None:
    assert check_filename(DOC) == []


# ── check_code_fences ────────────────────────────────────────


def test_围栏奇数要报且行号是最后一个围栏() -> None:
    text = "# 标题\n\n```python\nprint(1)\n"
    problems = check_code_fences(DOC, text)
    assert len(problems) == 1
    assert problems[0].line == 3, "应指向那个没有配对的围栏"


def test_围栏成对不报() -> None:
    text = "# 标题\n\n```python\nprint(1)\n```\n"
    assert check_code_fences(DOC, text) == []


# ── check_table_rows ─────────────────────────────────────────


def test_表格行不以竖线结尾要报() -> None:
    text = "| a | b\n"
    problems = check_table_rows(DOC, text)
    assert len(problems) == 1
    assert problems[0].line == 1


def test_围栏内的同类行不报() -> None:
    """代码块里的 `| a | b` 是示例代码，不是表格。"""
    text = "```\n| a | b\n```\n"
    assert check_table_rows(DOC, text) == []


def test_合规表格不报() -> None:
    assert check_table_rows(DOC, "| a | b |\n| --- | --- |\n") == []


# ── check_empty_sections ─────────────────────────────────────


def test_同级标题紧跟要报() -> None:
    text = "## A\n## B\n内容\n"
    problems = check_empty_sections(DOC, text)
    assert len(problems) == 1
    assert problems[0].rule == "空章节"


def test_子标题紧跟不报() -> None:
    """`## A` 下面是 `### B` 是正常结构：A 有内容（就是 B）。"""
    assert check_empty_sections(DOC, "## A\n### B\n内容\n") == []


# ── check_placeholders ───────────────────────────────────────


def test_占位符要报且行号正确() -> None:
    text = "# 标题\n\n这里待补\n\n<!-- PART 2 -->\n"
    problems = check_placeholders(DOC, text)
    assert len(problems) == 2, problems
    assert {p.line for p in problems} == {3, 5}
    assert all(p.rule == "占位符" for p in problems)


def test_没有占位符不报() -> None:
    assert check_placeholders(DOC, "# 标题\n\n写完的东西\n") == []


# ── check_p0_coverage ────────────────────────────────────────


def test_PRD的P0在技术方案里缺落点要报(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "docs"
    (fake / "prd").mkdir(parents=True)
    (fake / "tech").mkdir(parents=True)
    (fake / "prd" / "2026-12-01-prd.md").write_text(
        "| 编号 | 标题 | 优先级 |\n| --- | --- | --- |\n| M9-99 | 某需求 | P0 |\n",
        encoding="utf-8",
    )
    (fake / "tech" / "2026-12-02-设计.md").write_text("# 设计\n", encoding="utf-8")
    monkeypatch.setattr("tools.doc_checks.DOC_ROOT", fake)

    problems = check_p0_coverage()
    assert len(problems) == 1
    assert "M9-99" in problems[0].message


def test_P0有落点不报(tmp_path, monkeypatch) -> None:
    fake = tmp_path / "docs"
    (fake / "prd").mkdir(parents=True)
    (fake / "tech").mkdir(parents=True)
    (fake / "prd" / "2026-12-01-prd.md").write_text(
        "| 编号 | 标题 | 优先级 |\n| --- | --- | --- |\n| M9-99 | 某需求 | P0 |\n",
        encoding="utf-8",
    )
    (fake / "tech" / "2026-12-02-设计.md").write_text(
        "# 设计\n\nM9-99 落在第三节\n", encoding="utf-8"
    )
    monkeypatch.setattr("tools.doc_checks.DOC_ROOT", fake)
    assert check_p0_coverage() == []


def test_没有PRD时放行(tmp_path, monkeypatch) -> None:
    """新项目还没有 PRD 时不该被这条拦住（前提不存在就不报错）。"""
    fake = tmp_path / "docs"
    (fake / "tech").mkdir(parents=True)
    monkeypatch.setattr("tools.doc_checks.DOC_ROOT", fake)
    assert check_p0_coverage() == []


# ── check_referenced_paths ───────────────────────────────────


def test_引用了不存在的文档要报(tmp_path) -> None:
    doc = tmp_path / "a.md"
    target = "docs/tech/2026-12-02-不存在的文档.md"
    doc.write_text(f"见 `{target}`\n", encoding="utf-8")
    problems = check_referenced_paths([doc])
    assert len(problems) == 1
    assert target in problems[0].message


def test_引用了存在的文档不报(tmp_path) -> None:
    """用真实存在的文件做正例：`test_doc_rules.py` 自己引用了这份设计文档。"""
    doc = tmp_path / "a.md"
    doc.write_text(f"见 `{DOC.as_posix()}`\n", encoding="utf-8")
    assert check_referenced_paths([doc]) == []


# ── check_banned_words：补一条深层子目录正例 ─────────────────


def test_禁用词检查在深层子目录的正例也不误报(tmp_path) -> None:
    """正例方向：干净的深层文档不该被报。"""
    text = "这个方案的具体判断如下。\n"
    assert check_banned_words(Path("docs/tech/2026/12/02/a.md"), text) == []
