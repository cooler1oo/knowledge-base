"""首页 composer 的三种上传入口（粘贴 / 拖拽 / 点选）。

## 这一组守什么

**M1-01 的既有行为不能被本轮改掉。** 首页那个 composer 原来只有一个用途：
粘一条链接或一段文字。M1-03 给它加了「粘截图」之后，最危险的写法是
「不管粘的是什么，先 `preventDefault()` 再说」——那会让「粘链接」彻底失效，
而现象是「用户粘了链接，框里什么都没有」，看起来像浏览器的问题。

所以本文件第一条硬断言是：`preventDefault` 出现在 `if (files.length)` **之后**，
而且粘贴处理器不调用 `getData` / `setData` / `clearData`。

第二条硬断言是**错误文案**：五类失败各有一句中文，且都不含状态码原文。
用户非技术背景（AGENTS.md §2），「HTTP 413」对他不是一句话。

## 为什么用字符串断言

`pages.py` 是一个文件里内联 HTML 与脚本，没有构建步骤、没有前端测试框架。
把整个前端链路搭起来（Playwright 之类）才能验「粘贴真的能上传」，而这个项目
连 npm 都没有。所以能静态验的部分（入口存在、分支守卫、文案齐全）在这一层用
字符串断言钉住，真正需要浏览器的部分（判据 6：平板真机粘图）由人工验收。
"""

from __future__ import annotations

import re

import pytest

from kb.api import pages

#: 五个必须映射的错误文案键。**顺序与设计 §4.5 的表一致**。
REQUIRED_STATUS = (413, 415, 400, 507, 401)


@pytest.fixture
def html() -> str:
    return pages.home_page("u", {"ok": True})


def _script(html_text: str) -> str:
    """取出 `<script>` 里的内容（去掉上一页残留的登录脚本干扰）。"""
    start = html_text.index("<script>")
    end = html_text.index("</script>")
    return html_text[start:end]


def _code_lines(block: str) -> list[str]:
    """去掉 `//` 注释行。**这不是为了好看**：注释里写了「不 preventDefault」
    这种话，直接对整块做 `index()` 会把注释当成代码，断言就成了笑话。
    """
    return [line for line in block.splitlines() if not line.strip().startswith("//")]


# ── 判据 1：三种入口都在 ────────────────────────────────────


@pytest.mark.parametrize("token", ["paste", "dragover", "drop", 'type="file"'])
def test_三种入口的符号都在(html: str, token: str) -> None:
    assert token in html, f"首页没有 {token}"


def test_文件选择框接受图片且可多选(html: str) -> None:
    """`accept="image/*"` 让手机相册/文件选择器先筛一遍；
    `multiple` 让一次能选几张（设计 §4.5 的第三个入口）。"""
    picker = re.search(r"<input[^>]*type=\"file\"[^>]*>", html)
    assert picker is not None, "找不到 file input"
    tag = picker.group(0)
    assert 'accept="image/*"' in tag
    assert "multiple" in tag
    assert "hidden" in tag, "原生控件太丑；用「选图片」按钮触发它"


def test_点选入口有可见按钮(html: str) -> None:
    """`type="file"` 藏在 hidden 里，用户点的是这个按钮。

    `type="button"` 不能省：默认是 submit，点它会把 composer 的表单提交掉。
    """
    tag = re.search(r"<button[^>]*id=\"kb-pick\"[^>]*>", html)
    assert tag is not None, "找不到「选图片」按钮"
    assert 'type="button"' in tag.group(0), f"少了 type=button：{tag.group(0)}"


# ── 判据 1 的核心：粘贴不许抢文字 ──────────────────────────


def test_粘贴只在真的拿到图片时才preventDefault(html: str) -> None:
    """**本文件最重要的一条。**

    粘贴处理器必须写成「先取图片文件，取到了才 preventDefault」。
    反过来写（先 preventDefault 再判断）会让「粘链接」彻底失效——而现象是
    「用户粘了链接，框里什么都没有」，看起来像浏览器坏了。

    判据是**代码顺序**：在 `paste` 处理器这一块里，`if (files.length)`
    的位置必须早于 `preventDefault()` 的位置（注释行先剔掉，否则注释里那句
    「不 preventDefault」会把断言骗过去）。
    """
    block = _script(html)
    start = block.index("addEventListener('paste'")
    end = block.index("addEventListener('dragover'")
    handler = "\n".join(_code_lines(block[start:end]))

    guard = handler.index("if (files.length)")
    guard_end = handler.index("}", handler.index("preventDefault"))
    prevent = handler.index("preventDefault")
    assert guard < prevent, "先 preventDefault 再判断有没有图片：粘链接会失效"
    assert guard_end > prevent, "preventDefault 不在 if (files.length) 的分支里"


def test_粘贴处理器不读取也不改写剪贴板内容(html: str) -> None:
    """粘纯文字/链接时**一个字都不许碰** `clipboardData` 的内容。

    只读 `.items` 判断「有没有图」是必须的（没有别的途径），但 `getData`
    会读出文字、`setData`/`clearData` 会改掉用户的剪贴板——三者一个都不许出现。
    """
    code = "\n".join(_code_lines(_script(html)))
    for banned in ("getData", "setData", "clearData"):
        assert banned not in code, f"首页脚本调用了 clipboardData.{banned}"


def test_M1_01的存文字与存链接行为仍在(html: str) -> None:
    """上传不能把既有的 composer 改掉：它仍然 POST JSON 到 `/api/items`。

    这条是回归断言——本轮往同一个 `<form>` 里加了三个按钮，若谁把它改成
    `type="submit"` 或把 handler 挪走，这条会红。
    """
    script = _script(html)
    assert "fetch('/api/items'" in script
    assert "raw_text: text" in script
    assert "found ? {url: found[0], raw_text: text} : {text: text}" in script


# ── 判据 2：错误文案 ────────────────────────────────────────


@pytest.mark.parametrize("status", REQUIRED_STATUS)
def test_五类失败都有中文文案(status: int) -> None:
    message = pages.UPLOAD_ERRORS[status]
    assert message, f"{status} 没有文案"
    assert re.search(r"[\u4e00-\u9fff]", message), f"{status} 的文案不是中文：{message}"


@pytest.mark.parametrize("status", REQUIRED_STATUS)
def test_文案里不出现状态码(status: int) -> None:
    """「HTTP 413」对非技术用户不是一句话。**用户要看的是下一步做什么**。"""
    message = pages.UPLOAD_ERRORS[status]
    assert str(status) not in message, f"{status} 的文案泄露了状态码：{message}"


@pytest.mark.parametrize("status", REQUIRED_STATUS)
def test_文案里不出现技术词(status: int) -> None:
    """不带英文异常类名与 HTTP 术语（M1-03 设计 §9「文案」）。"""
    message = pages.UPLOAD_ERRORS[status]
    for banned in ("HTTP", "Error", "Exception", "mime", "null"):
        assert banned not in message, f"{status} 的文案里有技术词 {banned}：{message}"


def test_兜底文案也是中文() -> None:
    """网络错误与未列出的状态码都落到它。空串会让用户以为「什么也没发生」。"""
    assert pages.UPLOAD_ERROR_FALLBACK
    assert re.search(r"[\u4e00-\u9fff]", pages.UPLOAD_ERROR_FALLBACK)


def test_文案表真的被渲染进首页(html: str) -> None:
    """文案表在 Python 里，但**必须真的送到前端**——否则用例全绿而线上是空白。

    断言的是「每一条文案的原文都出现在 HTML 里」（`json.dumps` 之后中文不转义，
    所以可以直接找原文）。
    """
    for status in REQUIRED_STATUS:
        assert pages.UPLOAD_ERRORS[status] in html, f"{status} 的文案没进首页"


def test_五类失败的文案互不相同() -> None:
    """每类对应一个不同的下一步动作：413 压缩、415 换格式、400 重存、
    507 清回收站、401 重新登录。合并文案等于让用户无从下手。
    """
    messages = [pages.UPLOAD_ERRORS[s] for s in REQUIRED_STATUS]
    assert len(set(messages)) == len(messages), f"有重复文案：{messages}"


# ── 三个入口共用一个 uploadOne ─────────────────────────────


def test_只有一个上传函数(html: str) -> None:
    """三个入口的差别只在「怎么拿到 File」，**不许各写一份上传逻辑**。

    三份实现的后果是「粘贴能上传、拖拽不行」这类问题，而它们各自都不报错。
    """
    script = _script(html)
    assert script.count("async function uploadOne") == 1
    assert script.count("async function uploadAll") == 1
    assert script.count("fetch('/api/items/upload'") == 1


def test_三个入口都走uploadAll(html: str) -> None:
    """paste / drop / change 三处都必须调用同一个入口。"""
    script = _script(html)
    assert "paste" in script and "uploadAll(files, false)" in script
    assert "uploadAll(ev.dataTransfer" in script
    assert "uploadAll(picker.files, true)" in script


def test_粘贴不传filename_拖拽与点选传(html: str) -> None:
    """剪贴板里的 `File.name` 是 `image.png` 这类占位名，写进标题等于每条
    都叫同一个名字；拖进来与选进来的文件有真实文件名。
    """
    script = _script(html)
    assert "uploadAll(files, false)" in script, "粘贴不该传 filename"
    assert "uploadAll(ev.dataTransfer ? ev.dataTransfer.files : [], true)" in script
    assert "uploadAll(picker.files, true)" in script


# ── 前端的两个保护 ─────────────────────────────────────────


def test_前端本地预检文件大小(html: str) -> None:
    """后端回 413 时会立刻关连接，部分浏览器把那一幕报成「网络错误」，
    中文文案就丢了。本地预检让 99% 的超限在发请求之前被拦下。
    """
    script = _script(html)
    assert "file.size > KB_UPLOAD_MAX_BYTES" in script
    assert "KB_UPLOAD_ERRORS[413]" in script


def test_本地预检的上限与后端同一个数(html: str) -> None:
    """两处各写一次必然漂移，而漂移后的表现是「前端说能传、后端 413」。"""
    from kb.media import config

    assert pages.UPLOAD_MAX_BYTES == config.UPLOAD_MAX_BYTES
    assert str(config.UPLOAD_MAX_BYTES) in html, "上限数字没有渲染进页面"


def test_413的文案里的数字是从config拼出来的() -> None:
    """文案里**不许**出现一个与 `UPLOAD_MAX_BYTES` 无关的数字。

    写死「上限 16 MB」的后果不是编译错误，而是「改了口径忘了改文案」：用户看到
    「上限 16 MB」、实际只收 8 MB，他会一直压不到能传为止，而没有任何东西报错。
    所以 413 的文案由 `UPLOAD_MAX_MB` 拼出来，这条用例把它钉住。
    """
    from kb.media import config

    limit_mb = config.UPLOAD_MAX_BYTES // (1024 * 1024)
    assert pages.UPLOAD_MAX_MB == limit_mb
    assert f"上限 {limit_mb} MB" in pages.UPLOAD_ERRORS[413]


def test_提交框的占位符提到了截图入口(html: str) -> None:
    """占位符是用户唯一会读的那句提示。

    不提「能粘截图」，粘贴截图这个功能在用户眼里就不存在——而它是 M1-03 的主入口。
    （这条与 `tests/test_items_core.py::test_首页有提交框与状态徽标`
    各验一半：那边验「提交框还在」，这边验「新入口被写出来了」。）
    """
    placeholder = re.search(r'<textarea[^>]*placeholder="([^"]+)"', html)
    assert placeholder is not None
    assert "截图" in placeholder.group(1)


def test_一次最多二十张(html: str) -> None:
    """PRD 未规定这个数（设计 §10 第 4 条），本轮取 20。

    **只在前端生效**：一个请求一张图，后端不知道「这一批」有几张。
    所以这条只能验前端。
    """
    assert pages.UPLOAD_MAX_FILES == 20
    assert "一次最多" in html
    assert "KB_UPLOAD_MAX_FILES" in html


def test_上传成功才reload_失败留在原页(html: str) -> None:
    """失败时 reload 等于把错误提示一起刷掉——用户什么也没看到。

    断言范围限定在 `uploadAll` 这个函数里：`location.reload()` 在页面上还有
    另一处（M1-01 存文字成功后刷新），对整份脚本取首个下标会读到那一处。
    """
    script = _script(html)
    body = script[script.index("async function uploadAll") :]
    body = body[: body.index("\n  }")]

    assert "location.reload()" in body, "上传成功后没有刷新"
    fail_guard = body.index("if (!ok)")
    assert fail_guard < body.index("location.reload()"), (
        "reload 排在了「失败就返回」之前：失败提示会被刷掉"
    )


def test_登录过期跳登录页(html: str) -> None:
    """401 时中间件已经返回了，但用户的下一步动作是重新登录。"""
    script = _script(html)
    assert "r.status === 401" in script
    assert "location.replace('/login')" in script


def test_粘贴后有本地预览(html: str) -> None:
    """本轮**不做列表缩略图**（M7-01 卡片网格才有）。没有预览的话用户粘完
    只看到一条「未命名」，无法确认图真进去了。
    """
    script = _script(html)
    assert "URL.createObjectURL(file)" in script
    assert 'id="kb-preview"' in html


def test_拖拽有高亮反馈(html: str) -> None:
    """不给反馈用户不知道「松手会不会生效」。"""
    assert ".composer.dragging" in html
    assert "classList.add('dragging')" in _script(html)
    assert "classList.remove('dragging')" in _script(html)


# ── 首页其余行为不受影响 ───────────────────────────────────


def test_告警横幅仍在(html: str) -> None:
    """本轮改了 `home_page` 的模板，别把 E-23 的红条挤掉了。"""
    banner = pages.home_page("u", {"alertsOpen": 2, "alertsWorst": "crit"})
    assert 'class="kb-alert-banner"' in banner
    assert banner.index('class="kb-alert-banner"') < banner.index("<h1>")


def test_首页仍转义用户名(html: str) -> None:
    """上传功能加了 input 与 preview 两个容器，别顺手把 escape 弄丢。"""
    evil = pages.home_page("<script>x</script>", {"ok": True})
    assert "<script>x</script>" not in evil
    assert "&lt;script&gt;" in evil


def test_脚本里的中文是原文不是转义(html: str) -> None:
    """`json.dumps(ensure_ascii=False)`。

    用默认的 `ensure_ascii=True` 也能跑（`\\u8fd9` 在 JS 里同样是那个字），
    但**用例就没法断言文案原文了**，而文案是本轮唯一给用户的东西。
    """
    script = _script(html)
    assert "\\u" not in script.split("KB_UPLOAD_ERRORS")[1].split(";")[0]
    assert "这张图太大了" in script
