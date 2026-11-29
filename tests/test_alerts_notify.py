"""`kb/alerts/notify.py` 与 `kb/alerts/loop.py`（E-23 T03）。

## 三条要害

1. **`NullNotifier` 是一等实现**：无配置时它返回 `False` 但**不抛**，
   且日志里必须写清「告警已落库、首页可见」——否则读日志的人会去排查一个
   不存在的故障。
2. **发送失败返回 `False` 不抛**：一次 DNS 抖动不该让节拍线程停摆。
3. **`run_once` 的九步顺序**：`record` 在 `send` 之前，`save_state` 只一次。

`smtplib.SMTP` 全部 monkeypatch 掉，**零真实发信**。
"""

from __future__ import annotations

import smtplib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kb.alerts import config as alert_config
from kb.alerts.checks import (
    BackupSnapshot,
    Finding,
    Kind,
    Level,
    Probes,
)
from kb.alerts.notify import (
    SMTP_TIMEOUT_SECONDS,
    NullNotifier,
    SmtpNotifier,
    build_notifier,
    is_null,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

HEALTHY_BACKUP = BackupSnapshot(last_success=NOW - timedelta(hours=1))


def _probes(
    *,
    db_ok: bool = True,
    meili_ok: bool = True,
    disk_free_gb: float = 100.0,
    heartbeat: datetime | None = None,
    backup: BackupSnapshot | None = None,
    now: datetime = NOW,
) -> Probes:
    beat = NOW - timedelta(minutes=2) if heartbeat is None else heartbeat
    return Probes(
        db_ok=lambda: db_ok,
        meili_ok=lambda: meili_ok,
        disk_free_gb=lambda: disk_free_gb,
        worker_heartbeat_at=lambda: beat,
        backup_state=lambda: backup or HEALTHY_BACKUP,
        now=lambda: now,
    )


class FakeStore:
    """`AlertStore` Protocol 的内存实现。

    **刻意不继承任何东西**：Protocol 是结构化匹配，这正是选 Protocol
    而不是 ABC 的理由之一（测试不用 import 生产实现，也就不会因为生产
    实现加了个抽象方法而全体报错）。
    """

    def __init__(self, *, fail_record: bool = False, fail_resolve: bool = False):
        self.records: list[dict[str, object]] = []
        self.resolved: list[tuple[str, datetime]] = []
        self.notified_ids: list[int] = []
        self.fail_record = fail_record
        self.fail_resolve = fail_resolve
        self._next_id = 1

    def record(
        self,
        *,
        kind: str,
        level: str,
        message: str,
        detail: dict[str, object],
        first_seen_at: datetime,
        notified: bool,
    ) -> int:
        if self.fail_record:
            raise RuntimeError("库挂了")
        new_id = self._next_id
        self._next_id += 1
        self.records.append(
            {
                "id": new_id,
                "kind": kind,
                "level": level,
                "message": message,
                "detail": detail,
                "first_seen_at": first_seen_at,
                "notified": notified,
            }
        )
        return new_id

    def mark_notified(self, *, alert_id: int) -> int:
        self.notified_ids.append(alert_id)
        for row in self.records:
            if row["id"] == alert_id:
                row["notified"] = True
        return 1

    def resolve(self, *, kind: str, at: datetime) -> int:
        if self.fail_resolve:
            raise RuntimeError("库挂了")
        self.resolved.append((kind, at))
        return 1


class RecordingNotifier:
    """记下发了什么，返回固定值。`ok=False` 模拟「配了但发不出去」。"""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.sent: list[Finding] = []

    def send(self, finding: Finding, *, now: datetime) -> bool:
        self.sent.append(finding)
        return self.ok


# ══ NullNotifier ═══════════════════════════════════════════════


def test_NullNotifier发送返回False但不抛() -> None:
    """**降级路径的契约**：返回 `False` 是正常返回，不是异常。

    `alerts.notified` 这一列的全部用处就是记这个 `False`
    ——事后能查「这条告警当时到底有没有推出去」。
    """
    notifier = NullNotifier()
    ok = notifier.send(Finding(Kind.MEILI_DOWN, Level.WARN, "x"), now=NOW)
    assert ok is False


def test_NullNotifier日志里写清告警仍然落库且首页可见(caplog) -> None:
    """**这条守的是日志措辞。**

    只写一句 `return False` 的后果：运维读到日志会以为告警系统完全没工作，
    从而去排查一个不存在的故障。必须同时说「已落库、首页可见、配什么才会发信」。
    """
    import logging

    with caplog.at_level(logging.WARNING):
        NullNotifier().send(Finding(Kind.DISK_LOW, Level.WARN, "磁盘 12.4 GB"), now=NOW)

    text = caplog.text
    assert "未配置通知渠道" in text
    assert "落库" in text
    assert "首页" in text
    assert "KB_ALERT_SMTP" in text


def test_build_notifier_配置为None时返回NullNotifier() -> None:
    """装配层只调这一个函数，不在别处写 `if cfg is None`：
    那种写法一旦有第二处，两处判断就可能不一致（一处问 `smtp_config()`、
    一处问 `KB_ALERT_SMTP_HOST`），症状是「配了却收不到」。
    """
    notifier = build_notifier(None)
    assert isinstance(notifier, NullNotifier)
    assert is_null(notifier) is True


def test_build_notifier_有配置时返回SmtpNotifier() -> None:
    cfg = alert_config.SmtpConfig(
        host="smtp.example.com",
        port=587,
        user="a@example.com",
        password="secret",
        to="b@example.com",
    )
    notifier = build_notifier(cfg)
    assert isinstance(notifier, SmtpNotifier)
    assert is_null(notifier) is False


# ══ 无配置时 test-notify 的语义（判据 3）═══════════════════════════


def test_无SMTP配置时smtp_config返回None() -> None:
    """`None` 是正常返回，不是错误。反向判据是
    「无配置时 `--test-notify` 必须 exit 0」（见 `test_kb_alert_script.py`）。
    """
    assert alert_config.smtp_config() is None


def test_有SMTP配置时smtp_config给出完整参数(monkeypatch) -> None:
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", "授权码")
    cfg = alert_config.smtp_config()
    assert cfg is not None
    assert cfg.host == "smtp.qq.com"
    assert cfg.port == alert_config.SMTP_PORT_DEFAULT
    assert cfg.use_ssl is False


def test_SMTP_SSL置1时默认端口变465(monkeypatch) -> None:
    """465 是一开始就加密，587 是 STARTTLS。端口与开关必须配套——
    465 上试 587 的表现是超时，排查方向会跑偏。
    """
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", "p")
    monkeypatch.setenv("KB_ALERT_SMTP_SSL", "1")
    cfg = alert_config.smtp_config()
    assert cfg is not None
    assert cfg.use_ssl is True
    assert cfg.port == alert_config.SMTP_SSL_PORT


def test_channel为none时即使参数齐备也返回None(monkeypatch) -> None:
    """`KB_ALERT_CHANNEL=none` 是用户明确说「不要邮件」。
    参数齐备也不该违抗——否则「临时关掉邮件」没法做到。
    """
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", "p")
    monkeypatch.setenv("KB_ALERT_CHANNEL", "none")
    assert alert_config.smtp_config() is None


def test_密码文件末尾换行被strip(monkeypatch, tmp_path: Path) -> None:
    """`echo xxx > file` 会留一个换行，带着换行去认证必然失败，
    而报错只说「认证失败」——没人会想到是换行。
    """
    passfile = tmp_path / "pass"
    passfile.write_text("授权码\n", encoding="utf-8")
    monkeypatch.delenv("KB_ALERT_SMTP_PASS", raising=False)
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "me@qq.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASSFILE", str(passfile))
    cfg = alert_config.smtp_config()
    assert cfg is not None
    assert cfg.password == "授权码"


# ══ SmtpNotifier 的失败路径 ══════════════════════════════════════


class _FakeSmtp:
    """最小 SMTP 替身。`behaviour` 决定 `login` 抛什么。"""

    last_instance: _FakeSmtp | None = None

    def __init__(self, host, port, timeout=None, context=None):  # type: ignore[no-untyped-def]
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sent: list[object] = []
        _FakeSmtp.last_instance = self

    def __enter__(self):  # type: ignore[no-untyped-def]
        return self

    def __exit__(self, *exc):  # type: ignore[no-untyped-def]
        return False

    def ehlo(self):  # type: ignore[no-untyped-def]
        return None

    def starttls(self, *, context=None):  # type: ignore[no-untyped-def]
        return None

    def login(self, user, password):  # type: ignore[no-untyped-def]
        if _FAIL_WITH is not None:
            raise _FAIL_WITH

    def send_message(self, message):  # type: ignore[no-untyped-def]
        self.sent.append(message)


#: 模块级开关，避免把 `_FAIL_WITH` 传进 `_FakeSmtp` 的构造签名。
_FAIL_WITH: Exception | None = None


def _cfg() -> alert_config.SmtpConfig:
    return alert_config.SmtpConfig(
        host="smtp.example.com",
        port=587,
        user="a@example.com",
        password="极其秘密的授权码",
        to="b@example.com",
    )


def test_SmtpNotifier成功时返回True并发送(monkeypatch) -> None:
    global _FAIL_WITH
    _FAIL_WITH = None
    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    ok = SmtpNotifier(_cfg()).send(Finding(Kind.MEILI_DOWN, Level.WARN, "x"), now=NOW)
    assert ok is True
    instance = _FakeSmtp.last_instance
    assert instance is not None
    assert len(instance.sent) == 1


def test_SmtpNotifier认证失败返回False不抛(monkeypatch) -> None:
    """**发送失败返回 `False` 不抛异常**：一次 DNS 抖动或密码过期
    不该让节拍线程停摆（`alert_loop` 外面虽有兜底，但那样这一轮剩下的
    恢复通知也发不出去了）。
    """
    global _FAIL_WITH
    _FAIL_WITH = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    try:
        monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
        ok = SmtpNotifier(_cfg()).send(
            Finding(Kind.MEILI_DOWN, Level.WARN, "x"), now=NOW
        )
    finally:
        _FAIL_WITH = None
    assert ok is False


def test_SmtpNotifier网络错误也返回False不抛(monkeypatch) -> None:
    """`socket.timeout` / `OSError` / `ssl.SSLError` 都不是
    `SMTPException` 的子类。只 catch `SMTPException` 就是让一次 DNS 抖动
    崩掉节拍线程。
    """

    class _TimeoutSmtp(_FakeSmtp):
        def login(self, user, password):  # type: ignore[no-untyped-def]
            raise TimeoutError("timed out")

    monkeypatch.setattr(smtplib, "SMTP", _TimeoutSmtp)
    ok = SmtpNotifier(_cfg()).send(Finding(Kind.MEILI_DOWN, Level.WARN, "x"), now=NOW)
    assert ok is False


def test_SmtpNotifier失败日志里不含密码(monkeypatch, caplog) -> None:
    """**判据 5 的日志侧断言。**

    `SmtpConfig.__repr__` 含密码；`send()` 只打 `cfg.describe()`
    （明确不含密码）与异常类型名。密码泄漏这类排障输出，事后改比事前防难十倍。
    """
    import logging

    global _FAIL_WITH
    _FAIL_WITH = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    try:
        monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
        with caplog.at_level(logging.WARNING):
            SmtpNotifier(_cfg()).send(
                Finding(Kind.MEILI_DOWN, Level.WARN, "x"), now=NOW
            )
    finally:
        _FAIL_WITH = None
    assert "极其秘密的授权码" not in caplog.text
    assert "SMTPAuthenticationError" in caplog.text


def test_SmtpNotifier有超时上限() -> None:
    """没有超时的 `smtplib` 会无限等，节拍线程就此卡死，
    此后所有告警都不再产生——比发不出去更糟。
    """
    assert SMTP_TIMEOUT_SECONDS > 0
    assert SMTP_TIMEOUT_SECONDS <= 60


def test_SmtpNotifier_SSL模式走SMTP_SSL(monkeypatch) -> None:
    global _FAIL_WITH
    _FAIL_WITH = None
    cfg = alert_config.SmtpConfig(
        host="smtp.example.com",
        port=465,
        user="a@example.com",
        password="p",
        to="b@example.com",
        use_ssl=True,
    )

    class _FakeSsl(_FakeSmtp):
        pass

    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSsl)
    ok = SmtpNotifier(cfg).send(Finding(Kind.MEILI_DOWN, Level.WARN, "x"), now=NOW)
    assert ok is True


def test_邮件正文与alerts_message是同一句话(monkeypatch) -> None:
    """设计 §8 共享知识第 12 条：**不写两套措辞**。

    两套必然漂移，而用户对照邮件与网页看到不同的话会怀疑系统。
    """
    global _FAIL_WITH
    _FAIL_WITH = None
    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    message_text = "磁盘剩余 12.4 GB，低于 15 GB 警戒线"
    SmtpNotifier(_cfg()).send(Finding(Kind.DISK_LOW, Level.WARN, message_text), now=NOW)
    instance = _FakeSmtp.last_instance
    assert instance is not None
    message = instance.sent[0]
    # 多部分邮件在 `str()` 里是 base64；要断言正文必须走 `get_body`。
    plain = message.get_body(preferencelist=("plain",))  # type: ignore[attr-defined]
    assert plain is not None
    body = plain.get_content()
    assert message_text in body
    html = message.get_body(preferencelist=("html",))  # type: ignore[attr-defined]
    assert html is not None
    assert message_text in html.get_content()


def test_邮件主题含中文级别标签(monkeypatch) -> None:
    """用户非技术背景（AGENTS.md §2），`crit` 对他不是一个词。"""
    global _FAIL_WITH
    _FAIL_WITH = None
    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    SmtpNotifier(_cfg()).send(Finding(Kind.DB_DOWN, Level.CRIT, "x"), now=NOW)
    instance = _FakeSmtp.last_instance
    assert instance is not None
    subject = instance.sent[0]["Subject"]  # type: ignore[index]
    assert "严重" in subject
    assert "db_down" in subject


def test_send_test成功返回SMTP_ACCEPTED(monkeypatch) -> None:
    """判据 4 的输出标识。"""
    global _FAIL_WITH
    _FAIL_WITH = None
    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    assert SmtpNotifier(_cfg()).send_test(now=NOW) == "SMTP_ACCEPTED"


def test_send_test失败时抛异常让脚本转exit1(monkeypatch) -> None:
    """与 `send()` 刻意不同：`--test-notify` 的用户需要看到**为什么**失败。

    判据 5 要求输出含 `SMTPAuthenticationError` 且不含密码原文。
    """
    global _FAIL_WITH
    _FAIL_WITH = smtplib.SMTPAuthenticationError(535, b"bad")
    try:
        monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
        with pytest.raises(smtplib.SMTPAuthenticationError):
            SmtpNotifier(_cfg()).send_test(now=NOW)
    finally:
        _FAIL_WITH = None


# ══ run_once 与 alert_loop 的用例在 test_alerts_loop.py ══════════
