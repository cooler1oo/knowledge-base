"""通知渠道：`Notifier` 协议 + `SmtpNotifier` + `NullNotifier`（E-23 T03）。

## `NullNotifier` 是一等实现，不是异常分支

这条是本轮最容易被写成「if 没配置: return」的一处，而那样写会让功能在没配
渠道时**等于不存在**，而用户以为它装好了——最坏的一种「看起来有其实没有」
（与 E-24 §3.1 那个 0 字节 dump 同类）。

所以两个实现并列，谁也不是谁的兜底分支：

| 配置 | 实现 | 用户怎么看到告警 |
|---|---|---|
| SMTP 参数齐备 | `SmtpNotifier` | 邮件 + `alerts` 表 + 日志 + 首页横幅 + `GET /api/alerts` |
| 未配 SMTP / `KB_ALERT_CHANNEL=none` | `NullNotifier` | **表 + 日志 + 首页横幅 + `GET /api/alerts`** |
| 配了但发送失败 | `SmtpNotifier` 返回 `False` | 同上，且 `alerts.notified=false` |

反向判据：无配置时 `python scripts/kb_alert.py --test-notify` **必须 exit 0**。
没有通知渠道不等于不告警，也不等于失败。

## 发送失败返回 `False`，不抛异常

`send()` 的契约是「尽力发，告诉我发出去没有」。抛异常的后果是节拍线程每 5 分钟
崩一次（`alert_loop` 外面虽然有兜底，但那样这一轮剩下的恢复通知也发不出去了）。
而且「发不出去」是一个**预期内的正常状况**：网络断了、SMTP 临时限流、密码过期。
它不是一个程序错误，不该用异常表达。

`alerts.notified` 这一列的全部用处就在这里：事后能查「这条告警当时到底有没有
推出去」。没有它，用户看到邮件没来会怀疑「是不是没检测到」，而其实检测到了、
只是没发出去。

## 为什么用 `smtplib` 而不是 yagmail / apprise

`smtplib` + `email.message` 是标准库，零新增依赖。本轮要发的邮件只有一种形态
——纯文本 + 一段 HTML + 无附件——`EmailMessage` 的 `set_content` 与
`add_alternative` 两个方法就够。

`yagmail` 的价值是「Gmail 专用简化 + 附件自动处理」，本轮不用 Gmail、不发附件。
`apprise` 支持 100+ 渠道，但**本轮只用 1 个**，且它的「多渠道同时发」会掩盖
「哪个渠道真的到了」——本轮要的是 `notified` 这一个明确的布尔值。
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from typing import Protocol
from zoneinfo import ZoneInfo

from .checks import Finding, Level
from .config import DISPLAY_TZ, SmtpConfig

log = logging.getLogger(__name__)

#: 单次发信的套接字超时（秒）。20 秒：
#: 手机网络下 TLS 握手 + 一次 MAIL/RCPT/DATA 通常 5 秒内完成；20 秒是「明显
#: 出了问题」与「值得再等一会」的分界。**必须有上限**——没有超时的
#: `smtplib` 会无限等，节拍线程就此卡死，此后所有告警都不再产生。
SMTP_TIMEOUT_SECONDS = 20.0

#: 邮件主题前缀。让用户在收件箱里能一眼按主题过滤出告警。
SUBJECT_PREFIX = "【知识库告警】"

#: 级别 → 主题里的中文标签。**不写 `[CRIT]` 这种英文**：
#: 用户非技术背景（AGENTS.md §2），`crit` 对他不是一个词。
_LEVEL_LABEL = {Level.INFO: "信息", Level.WARN: "警告", Level.CRIT: "严重"}


class Notifier(Protocol):
    """只一个方法。两个实现：`SmtpNotifier` / `NullNotifier`。

    返回 `True` 表示「确实推出去了」。`NullNotifier` 永远返回 `False`
    ——这是**诚实**：它确实没有把任何东西送到用户手上。`alerts.notified=false`
    因此准确反映「这条只是在网页上红了一下」。
    """

    def send(self, finding: Finding, *, now: datetime) -> bool: ...


class NullNotifier:
    """没有渠道时的实现。**一等公民，不是兜底分支**。

    `send()` 返回 `False` 并且记一条 WARNING：日志里必须有痕迹，
    因为「没配渠道」这件事一旦只体现在一个静默的 `return False` 上，
    用户永远不会知道该去配什么。

    日志里写清「告警仍然落库、仍然在首页可见」——否则读到这条 WARNING 的人
    会以为告警系统完全没工作，而去排查一个不存在的故障。
    """

    def send(self, finding: Finding, *, now: datetime) -> bool:
        log.warning(
            "告警未能推送（未配置通知渠道）：%s | %s。"
            "告警已落库，首页与 GET /api/alerts 可见；"
            "配 KB_ALERT_SMTP_* 后才会发邮件。",
            finding.kind,
            finding.message,
        )
        return False


class SmtpNotifier:
    """SMTP 发信。`smtplib` 是标准库，零新增依赖。

    587 走 STARTTLS（先明文连上、再升级加密），465 走 SSL（一开始就加密）。
    由 `SmtpConfig.use_ssl` 决定，见 `kb/alerts/config.py::smtp_config()`。
    """

    def __init__(self, cfg: SmtpConfig) -> None:
        self._cfg = cfg

    def send(self, finding: Finding, *, now: datetime) -> bool:
        """发一封。**失败返回 `False`，不抛**。

        捕获 `Exception` 而不是只有 `SMTPException`：`socket.timeout`、
        `ssl.SSLError`、`OSError`（DNS 失败、网络不可达）都不是
        `SMTPException` 的子类，漏掉它们就是让一次 DNS 抖动崩掉节拍线程。

        **日志里绝不打印密码**。`SmtpConfig.__repr__` 带密码，所以这里只打
        `cfg.describe()`（它明确不含密码）与异常类型名。
        """
        message = self._compose(finding, now=now)
        try:
            if self._cfg.use_ssl:
                context = ssl.create_default_context()
                with smtplib.SMTP_SSL(
                    self._cfg.host,
                    self._cfg.port,
                    timeout=SMTP_TIMEOUT_SECONDS,
                    context=context,
                ) as client:
                    client.login(self._cfg.user, self._cfg.password)
                    client.send_message(message)
            else:
                with smtplib.SMTP(
                    self._cfg.host,
                    self._cfg.port,
                    timeout=SMTP_TIMEOUT_SECONDS,
                ) as client:
                    client.ehlo()
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                    client.login(self._cfg.user, self._cfg.password)
                    client.send_message(message)
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
            # 只打异常类型与消息。`str(exc)` 对 SMTPAuthenticationError 是
            # 服务端的拒绝原因，安全；密码永远不会出现在这里。
            log.warning(
                "告警邮件发送失败（%s）：%s: %s",
                self._cfg.describe(),
                type(exc).__name__,
                exc,
            )
            return False
        log.info("告警邮件已发送（%s）：%s", self._cfg.describe(), finding.kind)
        return True

    def _compose(self, finding: Finding, *, now: datetime) -> EmailMessage:
        """拼一封纯文本 + 一段 HTML 的邮件。

        **正文与 `alerts.message` 是同一句话**（设计 §8 共享知识第 12 条）。
        不写两套措辞：两套必然漂移，而用户对照邮件与网页看到不同的话会怀疑
        系统。HTML 只是把同一句话加粗，不重写。
        """
        return self._compose_message(
            subject_tail=f"{_LEVEL_LABEL.get(finding.level, finding.level)}：{finding.kind}",
            kind_label=str(finding.kind),
            level_label=_LEVEL_LABEL.get(finding.level, str(finding.level)),
            body=finding.message,
            now=now,
        )

    def _compose_message(
        self,
        *,
        subject_tail: str,
        kind_label: str,
        level_label: str,
        body: str,
        now: datetime,
    ) -> EmailMessage:
        """邮件骨架。`send()` 与 `send_test()` 共用，保证两者格式与口径一致。

        单独抽出来的理由：测试信若自己拼一遍 HTML，就会出现「测试信能到、
        真告警的邮件被当成垃圾」这类只在真告警时才暴露的差异。共用骨架把
        「邮件长什么样」收到一处。

        `Date` 按 `Asia/Shanghai` 格式化（容器内系统时区是 UTC，直接用
        `now.strftime` 会把北京时间写成 UTC）。
        """
        local = now.astimezone(ZoneInfo(DISPLAY_TZ))
        message = EmailMessage()
        message["Subject"] = f"{SUBJECT_PREFIX}{subject_tail}"
        message["From"] = self._cfg.user
        message["To"] = self._cfg.to

        stamp = local.strftime("%Y-%m-%d %H:%M:%S")
        message.set_content(
            f"{body}\n"
            f"\n"
            f"项目：{kind_label}\n"
            f"级别：{level_label}\n"
            f"时间：{stamp}（{DISPLAY_TZ}）\n"
            f"\n"
            f"同一条故障在抑制窗口内不会重复打扰；恢复时会再发一封「已恢复」。\n"
            f"详情与历史见首页红条或 GET /api/alerts。\n"
        )
        message.add_alternative(
            f"<p><strong>{_html(body)}</strong></p>"
            f"<p>项目：{_html(kind_label)}<br>"
            f"级别：{_html(level_label)}<br>"
            f"时间：{_html(stamp)}（{_html(DISPLAY_TZ)}）</p>"
            f"<p style='color:#666;font-size:13px'>"
            f"同一故障在抑制窗口内不会重复打扰；恢复时会再发一封「已恢复」。</p>",
            subtype="html",
        )
        return message

    def send_test(self, *, now: datetime) -> str:
        """发一封测试信，返回结果标识。**给 `--test-notify` 用，不实现协议**。

        与 `send()` 分开的原因：`send()` 的返回类型是 `bool`（协议要求），
        而 `--test-notify` 的用户需要看到**为什么**失败——失败时这里**让异常
        上抛**，由脚本转成 exit 1 + 异常类型名（判据 5 要求「输出含
        `SMTPAuthenticationError` 且不打印密码原文」）。

        不走 `Finding`：`Kind` 枚举恰好六项（有测试锁着），测试信不属于任何
        一项，硬塞一个假 `Kind` 会让枚举的完整性契约失效。
        """
        message = self._compose_message(
            subject_tail="测试：SMTP 配置可用",
            kind_label="test",
            level_label="信息",
            body="这是一封测试邮件：SMTP 配置可用，告警会发到这个地址。",
            now=now,
        )
        if self._cfg.use_ssl:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(
                self._cfg.host,
                self._cfg.port,
                timeout=SMTP_TIMEOUT_SECONDS,
                context=context,
            ) as client:
                client.login(self._cfg.user, self._cfg.password)
                client.send_message(message)
        else:
            with smtplib.SMTP(
                self._cfg.host, self._cfg.port, timeout=SMTP_TIMEOUT_SECONDS
            ) as client:
                client.ehlo()
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
                client.login(self._cfg.user, self._cfg.password)
                client.send_message(message)
        return "SMTP_ACCEPTED"


def _html(text: str) -> str:
    """最小转义。`finding.message` 里会出现 `<`（如 "a < b"）时不能破坏 HTML。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_notifier(cfg: SmtpConfig | None) -> Notifier:
    """按配置构造实现。`None` → `NullNotifier`（正常路径，不是异常）。

    装配层只调这一个函数，不在别处写 `if cfg is None`：那种写法一旦有第二处，
    两处的判断就可能不一致（一处问 `smtp_config()`、一处问 `KB_ALERT_SMTP_HOST`），
    而症状是「配了却收不到」。
    """
    if cfg is None:
        return NullNotifier()
    return SmtpNotifier(cfg)


def is_null(notifier: Notifier) -> bool:
    """是否降级实现。`--status` 与启动日志用它决定说什么话。

    用 `isinstance` 而不是「有没有 `send_test`」这种鸭子判断：
    前者写错会立刻 `NameError`，后者写错会静默走错分支。
    """
    return isinstance(notifier, NullNotifier)


__all__ = [
    "SMTP_TIMEOUT_SECONDS",
    "SUBJECT_PREFIX",
    "NullNotifier",
    "Notifier",
    "SmtpNotifier",
    "build_notifier",
    "is_null",
]
