"""`scripts/kb_alert.py` 的四个动作与退出码（E-23 T03）。

## 判据 3 是这组用例的核心

**无 SMTP 配置时 `--test-notify` 必须 exit 0。**

这条是反向判据：没有通知渠道**不能算失败**。把降级写成一失败就报错的后果是
用户以为功能坏了，而去排查一个不存在的故障。「没有渠道不等于不告警」
是这个设计的一条硬约束，不是可选项。

## 判据 5 的另一半

故意写错密码时 exit 1，输出含 `SMTPAuthenticationError`，**且不打印密码原文**。
密码泄漏这类排障输出，事后改比事前防难十倍。
"""

from __future__ import annotations

import importlib.util
import smtplib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "kb_alert.py"


def _module():  # type: ignore[no-untyped-def]
    """按路径加载 `scripts/kb_alert.py`（它不是包的一部分）。"""
    spec = importlib.util.spec_from_file_location("kb_alert_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def script():  # type: ignore[no-untyped-def]
    return _module()


def _clean_smtp_env(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    for name in (
        "KB_ALERT_SMTP_HOST",
        "KB_ALERT_SMTP_PORT",
        "KB_ALERT_SMTP_USER",
        "KB_ALERT_SMTP_TO",
        "KB_ALERT_SMTP_PASS",
        "KB_ALERT_SMTP_SSL",
        "KB_ALERT_SMTP_PASSFILE",
        "KB_ALERT_CHANNEL",
    ):
        monkeypatch.delenv(name, raising=False)


# ══ 判据 3：无渠道时 exit 0 ═════════════════════════════════════


def test_无SMTP配置时test_notify_exit_0(script, monkeypatch, capsys) -> None:
    """**本轮的反向判据。**

    输出必须含「降级：未配置 SMTP，只写本地与接口」——这行字是给用户看的
    说明，不只是日志。没有它，用户会以为功能坏了。
    """
    _clean_smtp_env(monkeypatch)
    code = script.main(["--test-notify"])
    out = capsys.readouterr().out

    assert code == 0, "无渠道不能算失败"
    assert "降级：未配置 SMTP，只写本地与接口" in out
    assert "落 alerts 表" in out or "alerts 表" in out
    assert "首页" in out


def test_KB_ALERT_CHANNEL为none时test_notify也exit_0(
    script, monkeypatch, capsys
) -> None:
    """用户明确说「不要邮件」时同样是降级，不是失败。"""
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_CHANNEL", "none")
    assert script.main(["--test-notify"]) == 0
    assert "降级" in capsys.readouterr().out


def test_test_notify会打印配哪里才收得到邮件(script, monkeypatch, capsys) -> None:
    """「没配」这条信息必须自带下一步动作，否则用户知道有问题但不知道做什么。"""
    _clean_smtp_env(monkeypatch)
    script.main(["--test-notify"])
    out = capsys.readouterr().out
    assert "KB_ALERT_SMTP_HOST" in out
    assert "PASSFILE" in out


# ══ 判据 4：配好后 exit 0 且输出 SMTP_ACCEPTED ══════════════════


def test_配好SMTP后test_notify输出SMTP_ACCEPTED(script, monkeypatch, capsys) -> None:
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "a@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "b@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", "授权码")

    class _FakeSmtp:
        def __init__(self, *a, **k):  # type: ignore[no-untyped-def]
            pass

        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *e):  # type: ignore[no-untyped-def]
            return False

        def ehlo(self):  # type: ignore[no-untyped-def]
            return None

        def starttls(self, *, context=None):  # type: ignore[no-untyped-def]
            return None

        def login(self, user, password):  # type: ignore[no-untyped-def]
            return None

        def send_message(self, message):  # type: ignore[no-untyped-def]
            return None

    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    code = script.main(["--test-notify"])
    out = capsys.readouterr().out
    assert code == 0
    assert "SMTP_ACCEPTED" in out


# ══ 判据 5：错密码 exit 1，且不打印密码 ═════════════════════════


def test_故意写错密码时exit_1且输出含异常类型名(script, monkeypatch, capsys) -> None:
    """判据 5 的前半：exit 1 + 异常类型名。

    用户需要看到 `SMTPAuthenticationError` 才知道该去查授权码，
    而不是看到一个笼统的「发送失败」。
    """
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "a@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "b@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", "wrong")

    class _BadSmtp:
        def __init__(self, *a, **k):  # type: ignore[no-untyped-def]
            pass

        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *e):  # type: ignore[no-untyped-def]
            return False

        def ehlo(self):  # type: ignore[no-untyped-def]
            return None

        def starttls(self, *, context=None):  # type: ignore[no-untyped-def]
            return None

        def login(self, user, password):  # type: ignore[no-untyped-def]
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

        def send_message(self, message):  # type: ignore[no-untyped-def]
            return None

    monkeypatch.setattr(smtplib, "SMTP", _BadSmtp)
    code = script.main(["--test-notify"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert code == 1
    assert "SMTPAuthenticationError" in combined


def test_故意写错密码时输出不含密码原文(script, monkeypatch, capsys) -> None:
    """**判据 5 的后半，也是这一轮最值得单独守的一条。**

    `SmtpConfig.__repr__` 含密码；任何一处 `print(cfg)` 或
    `log.warning("%s", cfg)` 都会泄漏它。密码出现在排障输出里之后，
    它会被贴进 issue、粘进聊天窗口——事后改比事前防难十倍。
    """
    _clean_smtp_env(monkeypatch)
    secret = "极其 secret 的授权码-9f3a"
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "a@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "b@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", secret)

    class _BadSmtp:
        def __init__(self, *a, **k):  # type: ignore[no-untyped-def]
            pass

        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *e):  # type: ignore[no-untyped-def]
            return False

        def ehlo(self):  # type: ignore[no-untyped-def]
            return None

        def starttls(self, *, context=None):  # type: ignore[no-untyped-def]
            return None

        def login(self, user, password):  # type: ignore[no-untyped-def]
            raise smtplib.SMTPAuthenticationError(535, b"bad")

        def send_message(self, message):  # type: ignore[no-untyped-def]
            return None

    monkeypatch.setattr(smtplib, "SMTP", _BadSmtp)
    script.main(["--test-notify"])
    captured = capsys.readouterr()

    assert secret not in captured.out
    assert secret not in captured.err


def test_失败时提示587与465的区别(script, monkeypatch, capsys) -> None:
    """SMTP 不通时最常见的原因就是端口与加密方式不配套。
    提示里必须写清这一点，否则用户会以为是密码错了。
    """
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_USER", "a@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_TO", "b@example.com")
    monkeypatch.setenv("KB_ALERT_SMTP_PASS", "p")

    class _BadSmtp:
        def __init__(self, *a, **k):  # type: ignore[no-untyped-def]
            raise TimeoutError("timed out")

    monkeypatch.setattr(smtplib, "SMTP", _BadSmtp)
    script.main(["--test-notify"])
    err = capsys.readouterr().err
    assert "587" in err
    assert "465" in err


# ══ 判据 7：参数矛盾 exit 2 ═════════════════════════════════════


def test_同时给两个动作exit_2(script, capsys) -> None:
    """四个动作互斥。`--init` 是设计文档里举例的「另一个动作」，
    这里用实际存在的 `--status` 构造同样的矛盾。
    """
    code = script.main(["--status", "--check-once"])
    assert code == 2


def test_没有任何动作exit_2(script, capsys) -> None:
    assert script.main([]) == 2


def test_simulate给不认识的项exit_2(script, capsys) -> None:
    code = script.main(["--simulate", "db_dwon"])
    err = capsys.readouterr().err
    assert code == 2
    assert "不认识的项" in err
    assert "db_down" in err, "报错要给出可选值，否则用户只能去读源码"


# ══ 判据 8：测试发信不该进 supervisor 配置 ══════════════════════


def test_supervisor配置里没有test_notify() -> None:
    """`--test-notify` 是手工动作。进 supervisor 配置意味着每次重启都发一封
    测试信，而重启是最频繁的操作。
    """
    root = Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for path in sorted((root / "deploy" / "supervisor").glob("*.conf")):
        text = path.read_text(encoding="utf-8")
        if "test-notify" in text or "--test-notify" in text:
            offenders.append(path.name)
    assert offenders == []


def test_supervisor配置里没有SMTP密码() -> None:
    """`deploy/supervisor/*.conf` 是 644，密码进那里等于公开。

    与 E-24 的 restic 密码同一立场：配置里只有 `KB_ALERT_SMTP_PASSFILE`
    （一个路径），密码本身在 600 的文件里。
    """
    root = Path(__file__).resolve().parent.parent
    for path in sorted((root / "deploy" / "supervisor").glob("*.conf")):
        text = path.read_text(encoding="utf-8")
        assert "KB_ALERT_SMTP_PASS=" not in text, (
            f"{path.name} 里出现了 SMTP 密码——那是 644 的文件，等于公开。"
            "应当只配 KB_ALERT_SMTP_PASSFILE。"
        )


# ══ --status 的口径告知 ═════════════════════════════════════════


def test_status同时打印两个worker阈值(script, monkeypatch, capsys) -> None:
    """**设计 §4.4 的判据：只打印一个会让读的人以为另一个写错了。**

    90 秒（显示用）与 15 分钟（通知用）相差一个数量级是刻意的。
    `--status` 必须把两个口径与各自用途一起打出来。
    """
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", "/tmp/nonexistent-alerts-state.json")
    script.main(["--status"])
    out = capsys.readouterr().out

    assert "90 秒" in out
    assert "15 分钟" in out
    assert "显示" in out
    assert "通知" in out


def test_status打印当前渠道与周期(script, monkeypatch, capsys) -> None:
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", "/tmp/nonexistent-alerts-state.json")
    script.main(["--status"])
    out = capsys.readouterr().out
    assert "300 秒" in out
    assert "降级" in out


def test_status列出六项(script, monkeypatch, capsys) -> None:
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", "/tmp/nonexistent-alerts-state.json")
    script.main(["--status"])
    out = capsys.readouterr().out
    for kind in (
        "db_down",
        "worker_down",
        "backup_failed",
        "backup_stale",
        "disk_low",
        "meili_down",
    ):
        assert kind in out


def test_status库不可达时如实报告而不是崩(script, monkeypatch, capsys) -> None:
    """库挂了正是 db_down 这条告警的场景——`--status` 必须能在库挂时
    仍然打印抑制状态（它在本地区 JSON 里），并说明「库查不到」。
    """
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", "/tmp/nonexistent-alerts-state.json")
    code = script.main(["--status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "库不可达" in out or "0 条" in out


# ══ --simulate 走真实链路 ═══════════════════════════════════════


def test_simulate走produce门控_db_down只报一项(script, monkeypatch, capsys) -> None:
    """**`--simulate` 造的是探针，不是 `Finding`。**

    造 `Finding` 会绕过 `produce()` 的跨项门控与 `decide()` 的抑制判断，
    于是「模拟通了」并不能证明真链路通。造探针后走的是与生产完全相同的
    代码路径——包括「db_down 触发时只报一项」这个行为。
    """
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", "/tmp/nonexistent-alerts-state.json")
    script.main(["--simulate", "db_down", "meili_down"])
    out = capsys.readouterr().out

    assert "produce 产出 1 项" in out
    assert "db_down" in out
    assert "跨项门控" in out


def test_simulate幂等_第二次被抑制(script, monkeypatch, capsys, tmp_path) -> None:
    """**判据 4 的快速版本（30 秒内可重复跑）。**

    第一次「待通知 1 条」，第二次「待通知 0 条」——抑制生效的正面证据。
    用临时状态文件，不污染生产。
    """
    _clean_smtp_env(monkeypatch)
    state = tmp_path / "alerts-state.json"
    monkeypatch.setenv("KB_ALERT_STATE_FILE", str(state))

    script.main(["--simulate", "meili_down"])
    first = capsys.readouterr().out
    script.main(["--simulate", "meili_down"])
    second = capsys.readouterr().out

    assert "待通知 1 条" in first
    assert "待通知 0 条" in second
    assert "被抑制" in second


def test_simulate的disk_low默认是warn(script, monkeypatch, capsys, tmp_path) -> None:
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.delenv("KB_ALERT_SIMULATE_DISK_CRIT", raising=False)
    script.main(["--simulate", "disk_low"])
    out = capsys.readouterr().out
    assert "磁盘剩余 14.5 GB" in out
    assert "[warn] disk_low" in out


def test_simulate的disk_low可以模拟crit(script, monkeypatch, capsys, tmp_path) -> None:
    """`KB_ALERT_SIMULATE_DISK_CRIT=1` 把模拟磁盘压到严重线以下，
    用于验 warn → crit 的升级路径。
    """
    _clean_smtp_env(monkeypatch)
    monkeypatch.setenv("KB_ALERT_STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.setenv("KB_ALERT_SIMULATE_DISK_CRIT", "1")
    script.main(["--simulate", "disk_low"])
    out = capsys.readouterr().out
    # crit 时 message 会多一句「且已低于 5 GB 严重线」
    assert "[crit] disk_low" in out
    assert "严重线" in out


# ══ 参数解析的其它分支 ══════════════════════════════════════════


def test_simulate不能为空列表(script, capsys) -> None:
    """`--simulate` 后不给项时 argparse 会拒（nargs="+"），exit 2。

    `main` 把 argparse 的 `SystemExit` 收成返回值（而不是让它穿出去）：
    这样 `main()` 的调用方——测试与将来的嵌入调用——拿到的是一致的一个整数，
    而子进程里 `raise SystemExit(main())` 仍然给出正确的进程退出码。
    """
    code = script.main(["--simulate"])
    assert code == 2
    assert "expected at least one argument" in capsys.readouterr().err


def test_module有main且可import() -> None:
    """`scripts/` 下的入口要能被 `importlib` 加载（判据里的
    `python scripts/kb_alert.py` 是子进程调用，但测试要 import 它）。"""
    module = _module()
    assert callable(module.main)
    assert callable(module._cmd_status)  # noqa: SLF001
    assert callable(module._cmd_test_notify)  # noqa: SLF001


def test_时区用UTC取now(script) -> None:
    """`_simulated_probes` 与 `--status` 都取 `datetime.now(timezone.utc)`。

    容器内系统时区是 UTC，但显式带 `timezone.utc` 才能保证 naive 与 aware
    相减不抛 `TypeError`（那是「检查抛异常」→ 告警静默失效）。
    """
    source = SCRIPT.read_text(encoding="utf-8")
    assert "datetime.now(timezone.utc)" in source
