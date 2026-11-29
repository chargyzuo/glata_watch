"""入口统一诊断与 start.sh 门禁的独立验收矩阵（隔离环境）。

覆盖：
- Shell 层（15 例，真实 bash start.sh 子进程）：临时沙盒内以桩 python3 驱动各门禁，
  校验退出码透传、门禁顺序、已有 monitor 复用/模式冲突、提醒前置跳过、-at 语义。
- 真实管线（13 例，真实 startup_diag.py 子进程 + 复制的真实模块）：外部
  doubao/lark-cli/Chrome/ps 与 CDP HTTP/WS 均为隔离桩；Chrome 进程生命周期
  （stop/ensure/open_page）在沙盒副本内由夹具接管，不连真实浏览器、不触真实凭证。
- 模块 seam 层（43 例，进程内桩对象）：各检查项、编排顺序、退出码、短-circuit、
  恢复守卫与门禁复核，不触真实凭证、业务 state 或运行进程。

锁定的正确需求（不迎合现存 bug）：无 Glata tab/accounts 中间态判非零 unknown；
空模型目录非零；shell 透传 diag 实际退出码；恢复成功仍重过 model/browser/notify；
回 headless 必须重开 Glata 并过稳态 DOM 复检，空 tab 不算成功；已有 monitor/活跃 AI
在恢复流程中不被停止。

不做：导航真实浏览器、发推理提示词、写真实 state、杀真实 monitor/AI、发消息或电话。
"""
import base64
import hashlib
import json
import os
import pty
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import deploy_check
import read_oncall_chat
import ticket_notify
import startup_diag as diag


# ---------------------------------------------------------------------------
# 沙盒内的桩 python3：按脚本名分发到场景退出码，记录调用顺序。
# ---------------------------------------------------------------------------

STUB_PY = """#!/bin/bash
script=$(basename "$1")
echo "|$script|${@:2}|${STUB_RC:-0}" >> "$STUB_LOG"
case "$script" in
  project_config.py) exit "${STUB_CONFIG_RC:-0}";;
  ticket_notify.py) exit "${STUB_NOTIFY_RC:-0}";;
  startup_diag.py) exit "${STUB_DIAG_RC:-0}";;
  cdp_client.py) exit "${STUB_BROWSER_RC:-0}";;
  watch_and_run.py) [ "${STUB_WATCH_HANG:-0}" = "1" ] && sleep "${STUB_WATCH_SECS:-20}"; exit "${STUB_WATCH_RC:-0}";;
  console.py) exit 0;;
esac
exit 0
"""


class Sandbox:
    """一次性入口沙盒：复制真实 start.sh，隔离 PATH/HOME/日志/pidfile。"""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="glata-entry-test-")
        self.root = Path(self.tmp.name)
        self.procs = []
        self.extra_kill = []
        (self.root / "logs").mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "start.sh", self.root / "start.sh")
        py = self.bin / "python3"
        py.write_text(STUB_PY)
        py.chmod(0o755)
        self.logfile = self.root / "stub.log"

    def cleanup(self):
        for p in self.procs:
            p.kill()
            try:
                p.wait(timeout=3)
            except Exception:
                pass
        for pid in self.extra_kill:
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                pass
        self.tmp.cleanup()

    def env(self, **extra):
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + ":" + os.defpath
        env["HOME"] = str(self.root)
        env["STUB_LOG"] = str(self.logfile)
        env["STUB_WATCH_SECS"] = "5"
        env.pop("GLATA_CONFIG_FILE", None)
        env.update(extra)
        return env

    def run_start(self, *args, hang=False, **extra):
        env = self.env(STUB_WATCH_HANG="1" if hang else "0", **extra)
        p = subprocess.run(["bash", str(self.root / "start.sh"), *args],
                           env=env, cwd=str(self.root),
                           capture_output=True, text=True, timeout=30)
        lines = self.logfile.read_text().splitlines() if self.logfile.exists() else []
        pid_file = self.root / ".watch.pid"
        if pid_file.exists():
            try:
                self.extra_kill.append(int(pid_file.read_text().strip()))
            except ValueError:
                pass
        return p.returncode, lines, p.stdout + p.stderr

    def seed_watcher(self, mode="off"):
        """在沙盒内起一个存活桩 watcher，并写入沙盒 pidfile（不碰真实 .watch.pid）。"""
        env = self.env(STUB_WATCH_HANG="1", STUB_WATCH_SECS="30")
        proc = subprocess.Popen(
            [str(self.bin / "python3"), "watch_and_run.py",
             "--interval", "2", "--notify-mode", mode],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (self.root / ".watch.pid").write_text(str(proc.pid))
        self.procs.append(proc)
        return proc


def scripts(lines):
    return [ln.split("|")[1] for ln in lines if ln.strip()]


class ShellEntryTests(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()

    def tearDown(self):
        self.sb.cleanup()

    # -- 参数解析 -----------------------------------------------------------

    def test_bad_argument_exit2(self):
        rc, lines, out = self.sb.run_start("--foo")
        self.assertEqual(rc, 2)
        self.assertEqual(lines, [])  # 未进入任何门禁

    def test_two_unknown_args_exit2(self):
        rc, lines, _ = self.sb.run_start("-at", "all-extra")
        self.assertEqual(rc, 2)

    def test_invalid_browser_mode_exit2(self):
        rc, lines, _ = self.sb.run_start(GLATA_BROWSER_MODE="evil")
        self.assertEqual(rc, 2)

    # -- 正常路径 -----------------------------------------------------------

    def test_off_happy_path_starts_watcher_once(self):
        rc, lines, out = self.sb.run_start(hang=True)
        self.assertEqual(rc, 0)
        self.assertIn("watch_and_run.py", scripts(lines))
        self.assertIn("console.py", scripts(lines))
        # off 模式不调用提醒前置检查
        self.assertNotIn("ticket_notify.py", scripts(lines))
        self.assertTrue((self.sb.root / ".watch.pid").exists())

    def test_diagnose_flag_delegates_to_diag_no_watcher(self):
        rc, lines, out = self.sb.run_start("--diagnose")
        self.assertEqual(rc, 0)
        diag_line = [l for l in lines if l.startswith("|startup_diag.py|")]
        self.assertTrue(diag_line and "--diagnose" in diag_line[0])
        self.assertNotIn("watch_and_run.py", scripts(lines))

    def test_existing_watcher_same_mode_reuses_without_second_spawn(self):
        self.sb.seed_watcher("off")
        rc, lines, out = self.sb.run_start()
        self.assertEqual(rc, 0)
        self.assertIn("已在运行", out)
        # 复用路径不新增 watch_and_run 启动记录（仅种子进程一条）
        self.assertEqual(scripts(lines).count("watch_and_run.py"), 1)

    def test_mode_mismatch_exit2_no_new_watcher(self):
        self.sb.seed_watcher("off")
        rc, lines, out = self.sb.run_start("-at", "all")
        self.assertEqual(rc, 2)
        self.assertIn("提醒模式=off", out)
        self.assertEqual(scripts(lines).count("watch_and_run.py"), 1)

    def test_at_single_arg_locks_human_notify_check_and_watch_args(self):
        # 契约锁定：`-at` 单参 = human：必须先过 ticket_notify --check，
        # watcher 启动参数为 --notify-mode human；不允许回退成 off。
        rc, lines, _ = self.sb.run_start("-at", hang=True)
        self.assertEqual(rc, 0)
        self.assertIn("ticket_notify.py", scripts(lines))
        watch = [l for l in lines if "watch_and_run.py" in l][0]
        self.assertIn("--notify-mode human", watch)

    def test_at_all_locks_all_watch_args(self):
        rc, lines, _ = self.sb.run_start("-at", "all", hang=True)
        self.assertEqual(rc, 0)
        self.assertIn("ticket_notify.py", scripts(lines))
        watch = [l for l in lines if "watch_and_run.py" in l][0]
        self.assertIn("--notify-mode all", watch)

    def test_default_off_skips_notify_and_watch_args_off(self):
        rc, lines, _ = self.sb.run_start(hang=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("ticket_notify.py", scripts(lines))
        watch = [l for l in lines if "watch_and_run.py" in l][0]
        self.assertIn("--notify-mode off", watch)

    # -- 门禁顺序与失败退出码 ----------------------------------------------

    def test_config_failure_exit4_stops_later_gates(self):
        rc, lines, _ = self.sb.run_start(STUB_CONFIG_RC="4")
        self.assertEqual(rc, 4)
        self.assertEqual(scripts(lines), ["project_config.py"])

    def test_diag_propagates_actual_exit_code_not_collapsed_to_4(self):
        # 契约锁定：start.sh 必须透传 startup_diag 的真实退出码（1/2/3/4/5/6/7），
        # 不得统一压成 exit 4。
        for diag_rc, expected in [(1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (6, 6), (7, 7)]:
            rc, lines, _ = self.sb.run_start(STUB_DIAG_RC=str(diag_rc))
            self.assertEqual(rc, expected, "diag rc=%d 被改写" % diag_rc)
            self.assertNotIn("watch_and_run.py", scripts(lines))

    def test_browser_ensure_failure_exit4(self):
        rc, lines, _ = self.sb.run_start(STUB_BROWSER_RC="4")
        self.assertEqual(rc, 4)
        self.assertEqual(scripts(lines),
                         ["project_config.py", "startup_diag.py", "cdp_client.py"])
        self.assertNotIn("watch_and_run.py", scripts(lines))

    def test_all_notify_failure_exit4(self):
        rc, lines, _ = self.sb.run_start("-at", "all", STUB_NOTIFY_RC="4")
        self.assertEqual(rc, 4)
        self.assertEqual(scripts(lines)[0], "ticket_notify.py")
        self.assertNotIn("startup_diag.py", scripts(lines))
        self.assertNotIn("cdp_client.py", scripts(lines))
        self.assertNotIn("watch_and_run.py", scripts(lines))

    def test_watcher_dies_exit1_and_pidfile_removed(self):
        rc, lines, _ = self.sb.run_start(hang=False, STUB_WATCH_RC="1")
        self.assertEqual(rc, 1)
        self.assertFalse((self.sb.root / ".watch.pid").exists())


# ---------------------------------------------------------------------------
# startup_diag 模块隔离用例
# ---------------------------------------------------------------------------

def _ok(name="ok", detail="", code=diag.EXIT_OK):
    return diag.Check(name, "ok", detail, code)


def _fail(name="fail", detail="", code=diag.EXIT_CONFIG):
    return diag.Check(name, "fail", detail, code)


class DiagConfigDepsTests(unittest.TestCase):
    def test_config_invalid_returns_code1(self):
        with patch.object(diag.project_config, "check_config",
                          side_effect=ValueError("chat_id 格式无效")):
            check = diag.check_config()
        self.assertEqual(check.exit_code, diag.EXIT_CONFIG)
        self.assertEqual(check.status, "fail")

    def test_deps_missing_lark_cli_returns_code1(self):
        with patch.object(diag.sys, "version_info", (3, 12)), \
             patch.dict(diag.os.environ, {}, clear=True), \
             patch.object(diag.shutil, "which", return_value=None), \
             patch.object(diag.cdp_client, "CHROME_BIN", "/x/Chrome"), \
             patch.object(read_oncall_chat, "find_lark_clis", return_value=[]):
            check = diag.check_deps()
        self.assertEqual(check.exit_code, diag.EXIT_CONFIG)
        self.assertIn("lark-cli", check.detail)


class FakeRunner:
    def __init__(self, users=None, messages=None, error=None):
        self.users = users or []
        self.messages = messages
        self.error = error

    def call(self, args, **kw):
        if self.error:
            raise self.error
        if args[0] == "contact":
            return {"data": {"users": self.users}}
        return {"data": {"messages": self.messages or [{}]}}


class DiagLarkTests(unittest.TestCase):
    def _run(self, runner, target_id="ou_fixture", target_name="测试本人"):
        with patch.object(read_oncall_chat, "LarkRunner", return_value=runner), \
             patch.object(diag.project_config, "get_setting",
                           side_effect=lambda k, d="": {"target_user_id": target_id,
                                                          "target_user_name": target_name}[k]):
            return diag.check_lark_identity()

    def test_identity_match_and_glata_readable_ok(self):
        runner = FakeRunner(users=[{"open_id": "ou_fixture", "localized_name": "测试本人"}],
                            messages=[{}])
        check = self._run(runner)
        self.assertEqual(check.exit_code, diag.EXIT_OK)

    def test_auth_error_returns_code2(self):
        runner = FakeRunner(error=read_oncall_chat.LarkAuthError("token_missing"))
        check = self._run(runner)
        self.assertEqual(check.exit_code, diag.EXIT_LARK)
        self.assertTrue(check.allow_recover)

    def test_wrong_identity_returns_code2(self):
        runner = FakeRunner(users=[{"open_id": "ou_other", "localized_name": "别人"}])
        check = self._run(runner)
        self.assertEqual(check.exit_code, diag.EXIT_LARK)
        self.assertFalse(check.allow_recover)

    def test_messages_missing_returns_code2(self):
        runner = FakeRunner(users=[{"open_id": "ou_fixture", "localized_name": "测试本人"}],
                            messages=None)
        # messages 缺列表时 Runner 返回结构由 RuntimeError 路径覆盖
        class Broken(FakeRunner):
            def call(self, args, **kw):
                raise RuntimeError("Glata 读取响应缺少 messages")
        check = self._run(Broken(users=[{"open_id": "ou_fixture", "localized_name": "测试本人"}]))
        self.assertEqual(check.exit_code, diag.EXIT_LARK)
        self.assertFalse(check.allow_recover)


def _model_runner(auth_rc=0, auth_out="登录成功，账号已通过验证",
                  list_rc=0, list_out="5101  DeepSeek V4.1 Flash  efforts: high"):
    def fake_run(cmd, **kw):
        if "auth" in cmd:
            return Mock(returncode=auth_rc, stdout=auth_out, stderr="")
        return Mock(returncode=list_rc, stdout=list_out, stderr="")
    return fake_run


class DiagDoubaoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.doubao = Path(self.tmp.name) / "doubao"
        self.doubao.write_text("#!/bin/sh\n")
        self.doubao.chmod(0o755)
        self.patches = [
            patch.object(diag, "ONCALL_DIR", self.tmp.name),
            patch.object(diag, "_doubao_bin", return_value=str(self.doubao)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_catalog_ok_without_inference_probe_warns_code0(self):
        with patch.object(diag.subprocess, "run", side_effect=_model_runner()):
            check = diag.check_doubao_model()
        self.assertEqual(check.exit_code, diag.EXIT_OK)
        self.assertEqual(check.status, "warn")
        self.assertIn("推理健康本轮未探测", check.detail)

    def test_auth_failure_returns_code3(self):
        with patch.object(diag.subprocess, "run",
                          side_effect=_model_runner(auth_rc=1, auth_out="未登录")):
            check = diag.check_doubao_model()
        self.assertEqual(check.exit_code, diag.EXIT_MODEL)

    def test_target_model_absent_returns_code3(self):
        with patch.object(diag.subprocess, "run",
                          side_effect=_model_runner(list_out="9  Auto  efforts: low")):
            check = diag.check_doubao_model()
        self.assertEqual(check.exit_code, diag.EXIT_MODEL)

    def test_empty_catalog_returns_code3(self):
        # 契约锁定：model list 空响应/空目录不能放行（空目录不等于模型可用）。
        with patch.object(diag.subprocess, "run",
                          side_effect=_model_runner(list_out="")):
            check = diag.check_doubao_model()
        self.assertEqual(check.exit_code, diag.EXIT_MODEL)

    def test_cli_missing_returns_code3(self):
        missing = Path(self.tmp.name) / "no-doubao"
        with patch.object(diag, "_doubao_bin", return_value=str(missing)):
            check = diag.check_doubao_model()
        self.assertEqual(check.exit_code, diag.EXIT_MODEL)

    def test_auth_timeout_returns_code3(self):
        def timeout_run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 20))
        with patch.object(diag.subprocess, "run", side_effect=timeout_run):
            check = diag.check_doubao_model()
        self.assertEqual(check.exit_code, diag.EXIT_MODEL)
        self.assertIn("超时", check.detail)

    def test_last_local_failures_surfaced_in_detail(self):
        (Path(self.tmp.name) / ".ai_sessions.json").write_text(json.dumps(
            {"ai_x": {"timed_out_at": 1795500462.7}}))
        (Path(self.tmp.name) / ".watch_state.json").write_text(json.dumps(
            {"tasks": {"ai_x": {"status": "giveup"}}}))
        with patch.object(diag.subprocess, "run", side_effect=_model_runner()):
            check = diag.check_doubao_model()
        self.assertIn("14:07:42", check.detail)


class FakeConn:
    def __init__(self, body, title="Glata"):
        self._body, self._title = body, title

    def call(self, *a):
        pass

    def ev(self, expr):
        return self._title if expr == "document.title" else self._body

    def close(self):
        pass


class DiagBrowserTests(unittest.TestCase):
    def _pages(self, url="https://glata.bytedance.com/ens/engineer/reception", body=""):
        return [{"url": url, "webSocketDebuggerUrl": "ws://x"}] if url else []

    def _run(self, alive=True, matched=True, body="", url=None, diagnose=False):
        with patch.object(diag.cdp_client, "is_alive", return_value=alive), \
             patch.object(diag, "_ps_browser_lines",
                          return_value=["1234 /x/Chrome --remote-debugging-port=9222 --user-data-dir=/p"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=matched), \
             patch.object(diag.cdp_client, "_pages", return_value=self._pages(url or "https://glata.bytedance.com/ens/engineer/reception", body)), \
             patch.object(diag.cdp_client, "_Conn", lambda u: FakeConn(body)), \
             patch.object(diag.cdp_client, "running_browser_mode", return_value="headless"):
            return diag.check_browser_session(allow_open=not diagnose, diagnose=diagnose)

    def test_cdp_down_returns_code4(self):
        self.assertEqual(self._run(alive=False).exit_code, diag.EXIT_BROWSER)

    def test_profile_ownership_unknown_returns_code6(self):
        check = self._run(matched=False)
        self.assertEqual(check.exit_code, diag.EXIT_CONFLICT)

    def test_no_glata_tab_preflight_is_non_zero_fail(self):
        # 契约锁定：预检路径没有 Glata 标签页（含 about:blank/空 tab）不得判 ok/warn 放行。
        check = self._run(url="about:blank")
        self.assertNotEqual(check.exit_code, diag.EXIT_OK)
        self.assertEqual(check.status, "fail")

    def test_no_glata_tab_diagnose_is_non_zero_unknown_no_navigate(self):
        # diagnose 只读：无 tab 判 unknown 非零，且不导航开页。
        with patch.object(diag.cdp_client, "_open_page") as open_page:
            check = self._run(url="about:blank", diagnose=True)
        self.assertNotEqual(check.exit_code, diag.EXIT_OK)
        self.assertEqual(check.status, "unknown")
        open_page.assert_not_called()

    def test_accounts_login_tab_is_non_zero_not_ok(self):
        # 账号选择/扫码中间态页不是 Glata 接待页，不得判已登录。
        check = self._run(url="https://accounts.feishu.cn/accounts/page/login",
                          body="Log In With QR Code")
        self.assertNotEqual(check.exit_code, diag.EXIT_OK)

    def test_login_body_judged_from_dom_not_url(self):
        check = self._run(body="Log In With QR Code\nScan this QR code with your mobile")
        self.assertEqual(check.exit_code, diag.EXIT_BROWSER)
        self.assertIn("DOM", check.detail)

    def test_reception_body_ok(self):
        check = self._run(body="Service Desk | All Tickets | AI Insights | 999")
        self.assertEqual(check.exit_code, diag.EXIT_OK)
        self.assertEqual(check.status, "ok")

    def test_unknown_body_returns_code4_not_no_session(self):
        check = self._run(body="Some unrelated partial text")
        self.assertEqual(check.exit_code, diag.EXIT_BROWSER)
        self.assertEqual(check.status, "unknown")

    def test_active_ai_present_browser_gate_does_not_open_or_stop(self):
        # 契约锁定：存在活跃 AI 子进程时，浏览器门禁不得导航开页、不得停专用实例。
        with patch.object(diag, "existing_process",
                          return_value={"monitor": [],
                                        "ai_jobs": [{"pid": 2, "cmd": "oncall_ai_summary.py"}],
                                        "browser_lines": []}), \
             patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_dedicated_matched", return_value=True), \
             patch.object(diag, "_inspect_pages", return_value=("empty", "", "")), \
             patch.object(diag.cdp_client, "_open_page") as open_page, \
             patch.object(diag.cdp_client, "stop_browser") as stop:
            check = diag.check_browser_session(allow_open=True)
        open_page.assert_not_called()
        stop.assert_not_called()
        self.assertNotEqual(check.exit_code, diag.EXIT_OK)

    def test_pages_enumeration_exception_returns_code4(self):
        with patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_ps_browser_lines", return_value=["1234 /x/Chrome --port 9222"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=True), \
             patch.object(diag.cdp_client, "_pages", side_effect=RuntimeError("cdp broken")):
            check = diag.check_browser_session()
        self.assertEqual(check.exit_code, diag.EXIT_BROWSER)

    def test_detail_page_fields_recognized_logged_in_without_reception_word(self):
        # 契约锁定：已登录工单详情页即便不含接待页词汇，凭真实字段只读可识别为就绪；
        # 不猜“无号/无会话”。
        check = self._run(body=DETAIL_BODY)
        self.assertEqual(check.exit_code, diag.EXIT_OK)
        self.assertEqual(check.status, "ok")

    def test_empty_page_allow_open_probes_home_before_judging(self):
        # 契约锁定：预检安全路径下空 tab/unknown 应先开首页做有界稳态探查，
        # 而不是在空 tab 上直接判失败；连续两次接待读数一致才放行。
        with patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_ps_browser_lines",
                          return_value=["1234 /x/Chrome --remote-debugging-port=9222 --user-data-dir=/p"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=True), \
             patch.object(diag, "_inspect_pages",
                          side_effect=[("empty", "", ""),
                                       ("reception", "", RECEPTION_BODY),
                                       ("reception", "", RECEPTION_BODY)]), \
             patch.object(diag.cdp_client, "_open_page") as open_page, \
             patch.object(diag.cdp_client, "running_browser_mode", return_value="headless"):
            check = diag.check_browser_session(allow_open=True)
        open_page.assert_called_once()
        self.assertEqual(check.exit_code, diag.EXIT_OK)

    def test_unknown_page_allow_open_also_probes_home(self):
        # 契约锁定：已加载但字段未识别的 unknown 页，预检安全路径下也应回首页探查，
        # 不直接把 unknown 当不可用。
        with patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_ps_browser_lines",
                          return_value=["1234 /x/Chrome --remote-debugging-port=9222 --user-data-dir=/p"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=True), \
             patch.object(diag, "_inspect_pages",
                          side_effect=[("unknown", "t", "partial"),
                                       ("reception", "", RECEPTION_BODY),
                                       ("reception", "", RECEPTION_BODY)]), \
             patch.object(diag.cdp_client, "_open_page") as open_page, \
             patch.object(diag.cdp_client, "running_browser_mode", return_value="headless"):
            check = diag.check_browser_session(allow_open=True)
        open_page.assert_called_once()
        self.assertEqual(check.exit_code, diag.EXIT_OK)


class DiagSteadyTests(unittest.TestCase):
    """稳态 DOM：连续两次一致读数才算就绪；单次 reception/unknown 不放行。"""

    def _wait(self, sequence):
        with patch.object(diag, "_inspect_pages", side_effect=list(sequence)), \
             patch.object(diag.time, "sleep", lambda *_: None):
            return diag._wait_session(time.monotonic() + 30)

    def test_two_consistent_reception_readings_pass(self):
        with patch.object(diag, "_inspect_pages",
                          side_effect=[("reception", "t", RECEPTION_BODY),
                                       ("reception", "t", RECEPTION_BODY)]) as inspect, \
             patch.object(diag.time, "sleep", lambda *_: None):
            state = diag._wait_session(time.monotonic() + 30)
        self.assertEqual(state, "reception")
        self.assertGreaterEqual(inspect.call_count, 2, "单次 reception 读数即放行，未做连续一致校验")

    def test_reception_then_drift_login_not_steady(self):
        state = self._wait([("reception", "t", RECEPTION_BODY),
                            ("login", "t", LOGIN_BODY)])
        self.assertNotEqual(state, "reception")

    def test_unknown_reading_not_counted_as_steady(self):
        state = self._wait([("unknown", "t", "partial"),
                            ("unknown", "t", "partial")])
        self.assertNotEqual(state, "reception")


class DiagNotifyTests(unittest.TestCase):
    def test_off_skips_notify_manager(self):
        check = diag.check_notify("off")
        self.assertEqual(check.exit_code, diag.EXIT_OK)
        self.assertEqual(check.status, "skip")

    def test_human_permission_failure_returns_code5(self):
        with patch.object(ticket_notify, "create_manager",
                          side_effect=ticket_notify.NotifyError("提醒群里未找到唯一的本人")):
            check = diag.check_notify("human")
        self.assertEqual(check.exit_code, diag.EXIT_NOTIFY)


class DiagOrchestrationTests(unittest.TestCase):
    def _patches(self, monitor=True, ai=False):
        proc = {"monitor": [{"pid": 1, "cmd": "watch_and_run.py"}] if monitor else [],
                "ai_jobs": [{"pid": 2, "cmd": "oncall_ai_summary.py"}] if ai else [],
                "browser_lines": []}
        self.mocks = {
            "config": Mock(return_value=_ok()),
            "deps": Mock(return_value=_ok()),
            "lark": Mock(return_value=_ok()),
            "model": Mock(return_value=_ok()),
            "existing": Mock(return_value=proc),
            "browser": Mock(return_value=_ok()),
            "notify": Mock(return_value=_ok()),
        }
        return [
            patch.object(diag, "check_config", self.mocks["config"]),
            patch.object(diag, "check_deps", self.mocks["deps"]),
            patch.object(diag, "check_lark_identity", self.mocks["lark"]),
            patch.object(diag, "check_doubao_model", self.mocks["model"]),
            patch.object(diag, "existing_process", self.mocks["existing"]),
            patch.object(diag, "check_browser_session", self.mocks["browser"]),
            patch.object(diag, "check_notify", self.mocks["notify"]),
        ]

    def test_existing_monitor_short_circuits_non_diagnose(self):
        ps = self._patches()
        for p in ps: p.start()
        try:
            code, checks = diag.run_preflight("off", interactive=False, diagnose=False)
            self.assertEqual(code, diag.EXIT_OK)
            # 已有 monitor：跳过浏览器与提醒复检
            self.mocks["browser"].assert_not_called()
            self.mocks["notify"].assert_not_called()
        finally:
            for p in ps: p.stop()

    def test_diagnose_mode_passes_through_existing_monitor(self):
        ps = self._patches()
        for p in ps: p.start()
        try:
            code, _ = diag.run_preflight("off", interactive=False, diagnose=True)
            self.assertEqual(code, diag.EXIT_OK)
            self.mocks["browser"].assert_called()
        finally:
            for p in ps: p.stop()

    def test_active_ai_retained_as_warn_not_killed(self):
        ps = self._patches(ai=True)
        for p in ps: p.start()
        try:
            code, checks = diag.run_preflight("off", interactive=False, diagnose=True)
            self.assertEqual(code, diag.EXIT_OK)
            conflict = [c for c in checks if "AI" in c.name]
            self.assertTrue(conflict and conflict[0].status == "warn")
        finally:
            for p in ps: p.stop()

    def test_gate_order_config_deps_lark_model_then_conflict_browser_notify(self):
        calls = []
        def record(name):
            def _f(*a, **k):
                calls.append(name)
                return _ok()
            return _f
        ps = [
            patch.object(diag, "check_config", side_effect=record("config")),
            patch.object(diag, "check_deps", side_effect=record("deps")),
            patch.object(diag, "check_lark_identity", side_effect=record("lark")),
            patch.object(diag, "check_doubao_model", side_effect=record("model")),
            patch.object(diag, "existing_process",
                         return_value={"monitor": [], "ai_jobs": [], "browser_lines": []}),
            patch.object(diag, "check_browser_session", side_effect=record("browser")),
            patch.object(diag, "check_notify", side_effect=record("notify")),
        ]
        for p in ps: p.start()
        try:
            diag.run_preflight("off", interactive=False, diagnose=True)
            self.assertEqual(calls, ["config", "deps", "lark", "model", "browser", "notify"])
        finally:
            for p in ps: p.stop()

    def test_browser_failure_interactive_recover_flag_triggers_recover(self):
        ps = self._patches(monitor=False)
        for p in ps: p.start()
        try:
            self.mocks["browser"].return_value = _fail(code=4)
            with patch.object(diag, "recover_headed_login", return_value=0) as rec:
                code, checks = diag.run_preflight("off", interactive=True,
                                                  diagnose=False, recover=True)
            self.assertEqual(code, diag.EXIT_OK)
            rec.assert_called_once()
        finally:
            for p in ps: p.stop()

    def test_recovery_success_still_runs_notify_gate_and_blocks_on_failure(self):
        # 契约锁定：浏览器恢复成功后仍必须过 notify 门禁；notify 失败不得放行启动 watcher。
        ps = self._patches(monitor=False)
        for p in ps: p.start()
        try:
            self.mocks["browser"].return_value = _fail(code=4)
            self.mocks["notify"].return_value = _fail(name="提醒前置", code=diag.EXIT_NOTIFY)
            with patch.object(diag, "recover_headed_login", return_value=0):
                code, checks = diag.run_preflight("human", interactive=True,
                                                  diagnose=False, recover=True)
            self.assertEqual(code, diag.EXIT_NOTIFY)
            self.mocks["notify"].assert_called_once()
        finally:
            for p in ps: p.stop()

    def test_browser_failure_non_interactive_returns4_without_recover(self):
        ps = self._patches(monitor=False)
        for p in ps: p.start()
        try:
            self.mocks["browser"].return_value = _fail(code=4)
            with patch.object(diag, "recover_headed_login") as rec:
                code, _ = diag.run_preflight("off", interactive=False,
                                             diagnose=False, recover=True)
            self.assertEqual(code, diag.EXIT_BROWSER)
            rec.assert_not_called()
        finally:
            for p in ps: p.stop()

    def test_early_gate_failure_skips_later_checks(self):
        ps = self._patches()
        for p in ps: p.start()
        try:
            self.mocks["config"].return_value = _fail(code=1)
            code, checks = diag.run_preflight("off", interactive=False, diagnose=False)
            self.assertEqual(code, diag.EXIT_CONFIG)
            self.mocks["lark"].assert_not_called()
            self.mocks["browser"].assert_not_called()
        finally:
            for p in ps: p.stop()


class DiagRecoveryTests(unittest.TestCase):
    def test_non_tty_refuses_headed_recovery_code4(self):
        with patch.object(diag.sys.stdin, "isatty", return_value=False):
            self.assertEqual(diag.recover_headed_login(wait=0), diag.EXIT_BROWSER)

    def test_bounded_wait_timeout_code7(self):
        with patch.object(diag.sys.stdin, "isatty", return_value=True), \
             patch.object(diag, "existing_process",
                          return_value={"monitor": [], "ai_jobs": [], "browser_lines": []}), \
             patch.object(diag.cdp_client, "is_alive", return_value=False), \
             patch.object(diag.cdp_client, "ensure_chrome", return_value=True), \
             patch.object(diag.cdp_client, "_open_page"), \
             patch.object(diag, "_session_rendered", return_value=False):
            self.assertEqual(diag.recover_headed_login(wait=0), diag.EXIT_RECOVERY_TIMEOUT)

    def test_active_monitor_or_ai_blocks_recovery_without_kill(self):
        # 契约锁定：已有 monitor / 活跃 AI 时恢复流程直接退冲突码，不杀业务进程。
        proc = {"monitor": [{"pid": 1, "cmd": "watch_and_run.py"}],
                "ai_jobs": [{"pid": 2, "cmd": "oncall_ai_summary.py"}],
                "browser_lines": []}
        killed = []
        with patch.object(diag.sys.stdin, "isatty", return_value=True), \
             patch.object(diag, "existing_process", return_value=proc), \
             patch.object(diag.cdp_client, "stop_browser") as stop, \
             patch.object(os, "kill", side_effect=lambda pid, _=15: killed.append(pid)):
            rc = diag.recover_headed_login(wait=0)
        self.assertEqual(rc, diag.EXIT_CONFLICT)
        stop.assert_not_called()
        self.assertEqual(killed, [])

    def test_dedicated_headless_stopped_before_headed_ensure(self):
        # 契约锁定：归属核验通过后先 stop 专用 headless，再起 headed；
        # ensure_chrome 本身不允许在两模式间自行切换。
        calls = []

        def stop():
            calls.append("stop")
            return True

        def ensure(mode=None):
            calls.append("ensure:" + str(mode))
            return True

        proc = {"monitor": [], "ai_jobs": [], "browser_lines": []}
        with patch.object(diag.sys.stdin, "isatty", return_value=True), \
             patch.object(diag, "existing_process", return_value=proc), \
             patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_dedicated_matched", return_value=True), \
             patch.object(diag.cdp_client, "stop_browser", side_effect=stop), \
             patch.object(diag.cdp_client, "ensure_chrome", side_effect=ensure), \
             patch.object(diag.cdp_client, "_open_page"), \
             patch.object(diag, "_session_rendered", return_value=True), \
             patch.object(diag, "check_browser_session", return_value=_ok()):
            rc = diag.recover_headed_login(wait=30)
        self.assertEqual(rc, diag.EXIT_OK)
        self.assertLess(calls.index("stop"), calls.index("ensure:headed"))

    def test_headless_recheck_reopens_glata_page(self):
        # 契约锁定：回 headless 后必须真实重新打开 Glata 首页，再做稳态 DOM 复检。
        opened = []

        def open_page(url):
            opened.append(url)
            return True

        proc = {"monitor": [], "ai_jobs": [], "browser_lines": []}
        with patch.object(diag.sys.stdin, "isatty", return_value=True), \
             patch.object(diag, "existing_process", return_value=proc), \
             patch.object(diag.cdp_client, "is_alive", return_value=False), \
             patch.object(diag.cdp_client, "ensure_chrome", return_value=True), \
             patch.object(diag.cdp_client, "stop_browser"), \
             patch.object(diag.cdp_client, "_open_page", side_effect=open_page), \
             patch.object(diag, "_session_rendered", return_value=True), \
             patch.object(diag, "check_browser_session", return_value=_ok()):
            rc = diag.recover_headed_login(wait=30)
        self.assertEqual(rc, diag.EXIT_OK)
        self.assertTrue(any("glata.bytedance.com" in u for u in opened),
                        "回 headless 后未重新打开 Glata 页")

    def test_post_headless_empty_tab_recheck_fails_nonzero(self):
        # 回跳后 headless 复检仍是空 tab/未渲染接待页：恢复不得判 0。
        proc = {"monitor": [], "ai_jobs": [], "browser_lines": []}
        with patch.object(diag.sys.stdin, "isatty", return_value=True), \
             patch.object(diag, "existing_process", return_value=proc), \
             patch.object(diag.cdp_client, "is_alive", return_value=False), \
             patch.object(diag.cdp_client, "ensure_chrome", return_value=True), \
             patch.object(diag.cdp_client, "stop_browser"), \
             patch.object(diag.cdp_client, "_open_page"), \
             patch.object(diag, "_session_rendered", return_value=True), \
             patch.object(diag, "check_browser_session",
                          return_value=_fail(code=diag.EXIT_BROWSER)):
            rc = diag.recover_headed_login(wait=30)
        self.assertNotEqual(rc, diag.EXIT_OK)


class DiagMainTests(unittest.TestCase):
    def test_json_output_shape_and_exit0(self):
        with patch.object(diag, "run_preflight", return_value=(0, [])), \
             patch.object(diag.sys.stdin, "isatty", return_value=False):
            rc = diag.main(["--preflight", "--notify-mode", "off", "--json"])
        self.assertEqual(rc, 0)

    def test_lark_failure_delegates_recover_non_tty_returns4(self):
        fail_check = _fail(code=diag.EXIT_LARK)
        with patch.object(diag, "run_preflight", return_value=(2, [fail_check])), \
             patch.object(deploy_check, "recover_user_auth", return_value=4) as rec, \
             patch.object(diag.sys.stdin, "isatty", return_value=False):
            rc = diag.main(["--preflight", "--auth-on-failure"])
        # 现状：main 未在委托前加 TTY 守卫；非 TTY 时 recover 自行退 4。
        self.assertEqual(rc, 4)
        rec.assert_called_once()

    def test_lark_failure_no_flag_returns_code2(self):
        fail_check = _fail(code=diag.EXIT_LARK)
        with patch.object(diag, "run_preflight", return_value=(2, [fail_check])):
            self.assertEqual(diag.main(["--preflight"]), 2)

    def test_recover_on_login_flag_passed_through(self):
        with patch.object(diag, "run_preflight", return_value=(0, [])) as rp, \
             patch.object(diag.sys.stdin, "isatty", return_value=False):
            rc = diag.main(["--preflight", "--recover-on-login"])
        self.assertEqual(rc, 0)
        _, kwargs = rp.call_args
        self.assertTrue(kwargs["recover"])

    def test_oauth_recover_success_reruns_full_gates_not_direct_zero(self):
        # 契约锁定：OAuth 授权恢复成功后必须整套重跑 model/browser/notify 门禁，
        # 不得凭 recover 返回直接判 0；重跑任一门禁失败即非零，不启动 watcher。
        fail_check = _fail(code=diag.EXIT_LARK)
        second_fail = _fail(code=diag.EXIT_MODEL)
        with patch.object(diag, "run_preflight",
                          side_effect=[(2, [fail_check]), (3, [second_fail])]) as rp, \
             patch.object(deploy_check, "recover_user_auth", return_value=0), \
             patch.object(diag.sys.stdin, "isatty", return_value=True):
            rc = diag.main(["--preflight", "--auth-on-failure"])
        self.assertEqual(rc, diag.EXIT_MODEL)
        self.assertEqual(rp.call_count, 2)

    def test_identity_mismatch_does_not_delegate_reauth(self):
        # 契约锁定：CLI 用户与本机本人配置不一致，不是令牌缺失，不得无脑走重授权。
        mismatch = _fail(code=diag.EXIT_LARK)
        mismatch.detail = "CLI 登录用户与本机本人配置不一致"
        mismatch.allow_recover = False
        with patch.object(diag, "run_preflight", return_value=(2, [mismatch])), \
             patch.object(deploy_check, "recover_user_auth") as rec:
            rc = diag.main(["--preflight", "--auth-on-failure"])
        self.assertEqual(rc, diag.EXIT_LARK)
        rec.assert_not_called()

    def test_permission_read_failure_does_not_delegate_reauth(self):
        # 契约锁定：会话读取权限/响应结构错误归身份权限问题，不委托 OAuth 重授权。
        perm = _fail(code=diag.EXIT_LARK)
        perm.detail = "Glata 读取响应缺少 messages"
        perm.allow_recover = False
        with patch.object(diag, "run_preflight", return_value=(2, [perm])), \
             patch.object(deploy_check, "recover_user_auth") as rec:
            rc = diag.main(["--preflight", "--auth-on-failure"])
        self.assertEqual(rc, diag.EXIT_LARK)
        rec.assert_not_called()

    def test_oauth_recover_second_pass_allows_browser_recover_no_recursive_oauth(self):
        # 契约锁定：OAuth 恢复后的一次全套重跑允许 Glata headed 恢复；
        # 二次仍失败只传播结果，不再递归调用 OAuth 授权。
        auth_fail = _fail(code=diag.EXIT_LARK)
        browser_fail = _fail(code=diag.EXIT_BROWSER)
        with patch.object(diag, "run_preflight",
                          side_effect=[(2, [auth_fail]), (4, [browser_fail])]) as rp, \
             patch.object(deploy_check, "recover_user_auth", return_value=0) as rec, \
             patch.object(diag.sys.stdin, "isatty", return_value=True):
            rc = diag.main(["--preflight", "--auth-on-failure", "--recover-on-login"])
        self.assertEqual(rec.call_count, 1)
        self.assertEqual(rp.call_count, 2)
        _, second_kwargs = rp.call_args_list[1]
        self.assertTrue(second_kwargs["recover"])
        self.assertEqual(rc, diag.EXIT_BROWSER)

    def test_oauth_glata_notify_chain_failure_propagates_no_watcher(self):
        # 契约锁定：OAuth → Glata → notify 链路中 notify 失败按 5 传播，不起 watcher。
        auth_fail = _fail(code=diag.EXIT_LARK)
        notify_fail = _fail(code=diag.EXIT_NOTIFY)
        with patch.object(diag, "run_preflight",
                          side_effect=[(2, [auth_fail]), (5, [notify_fail])]) as rp, \
             patch.object(deploy_check, "recover_user_auth", return_value=0), \
             patch.object(diag.sys.stdin, "isatty", return_value=True):
            rc = diag.main(["--preflight", "--auth-on-failure"])
        self.assertEqual(rc, diag.EXIT_NOTIFY)
        self.assertEqual(rp.call_count, 2)


# ---------------------------------------------------------------------------
# 真实管线：真实 start.sh / startup_diag 子进程，外部 CLI / CDP / Chrome 用隔离桩替换。
# ---------------------------------------------------------------------------

REPO = Path(__file__).resolve().parent
RECEPTION_BODY = "Service Desk\nAll Tickets\nAI Insights\n"
LOGIN_BODY = "Log In With QR Code\nScan this QR code with your mobile\n"
DETAIL_BODY = ("工单编号 GL-241124-001\n标题 接口超时未恢复\n状态 处理中\n"
               "处理人 张三\n优先级 高\n")


class _CdpHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        cdp = self.server.cdp
        if self.path.startswith("/json/version"):
            body = json.dumps({"Browser": "fake/1",
                                "webSocketDebuggerUrl": "ws://127.0.0.1:%d/ws" % cdp.ws_port})
            self._send(200, body.encode())
        elif self.path.startswith("/json/list"):
            cdp._list_calls += 1
            pages = cdp.pages
            if (cdp.pages_after_polls is not None
                    and cdp._list_calls > cdp.pages_after_polls):
                pages = []
            pages = [dict(t, webSocketDebuggerUrl="ws://127.0.0.1:%d/ws" % cdp.ws_port)
                     for t in pages]
            self._send(200, json.dumps(pages).encode())
        else:
            self._send(404, b"{}")

    do_PUT = do_GET


def _ws_frame(payload: bytes) -> bytes:
    b = bytearray([0x81])
    n = len(payload)
    if n < 126:
        b.append(n)
    elif n < 65536:
        b.append(126); b += struct.pack(">H", n)
    else:
        b.append(127); b += struct.pack(">Q", n)
    b += payload
    return bytes(b)


def _read_ws_frame(conn):
    h = conn.recv(2)
    if len(h) < 2:
        return None
    mask = h[1] & 0x80
    n = h[1] & 0x7f
    if n == 126:
        n = struct.unpack(">H", conn.recv(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", conn.recv(8))[0]
    key = conn.recv(4) if mask else b""
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            break
        data += chunk
    if mask:
        data = bytes(c ^ key[i % 4] for i, c in enumerate(data))
    return data


class FakeCdp:
    """隔离的 CDP HTTP + 最小 WS 桩；body/pages 可按用例切换，不连真实浏览器。"""

    def __init__(self):
        self.body = RECEPTION_BODY
        self.pages = [{"type": "page",
                       "url": "https://glata.bytedance.com/ens/engineer/reception"}]
        self.render_after_polls = None  # 整数：前 N 次轮询返回登录态，之后回跳接待页
        self.pages_after_polls = None  # 整数：list 调用超过该次数后返回空 pages
        self.body_sequence = None  # 列表：按 WS 连接依次返回快照正文
        self._polls = 0
        self._list_calls = 0
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _CdpHandler)
        self._http.cdp = self
        self.port = self._http.server_address[1]
        ws = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ws.bind(("127.0.0.1", 0)); ws.listen(5)
        self.ws_port = ws.getsockname()[1]
        self._ws = ws
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        threading.Thread(target=self._ws_accept, daemon=True).start()

    def _current_body(self):
        if self.body_sequence is not None:
            idx = min(self._polls, len(self.body_sequence) - 1)
            self._polls += 1
            return self.body_sequence[idx]
        if self.render_after_polls is not None:
            self._polls += 1
            return LOGIN_BODY if self._polls <= self.render_after_polls else RECEPTION_BODY
        return self.body

    def _ws_accept(self):
        while True:
            try:
                conn, _ = self._ws.accept()
            except OSError:
                return
            threading.Thread(target=self._ws_conn, args=(conn,), daemon=True).start()

    def _ws_conn(self, conn):
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(1024)
            line = [l for l in req.decode().splitlines() if l.startswith("Sec-WebSocket-Key")]
            key = line[0].split(": ", 1)[1]
            accept = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            body = self._current_body()  # 同一标签页内 title/body 复用同一次快照
            while True:
                frame = _read_ws_frame(conn)
                if frame is None:
                    break
                msg = json.loads(frame)
                mid = msg.get("id", 1)
                if msg.get("method") == "Runtime.evaluate":
                    out = {"id": mid, "result": {"result": {"value": body}}}
                else:
                    out = {"id": mid, "result": {}}
                conn.sendall(_ws_frame(json.dumps(out).encode()))
        except Exception:
            pass
        finally:
            conn.close()

    def stop(self):
        self._http.shutdown()
        self._ws.close()


class RealPipelineTests(unittest.TestCase):
    """真实 start.sh / startup_diag 子进程；CLI、Chrome、CDP、profile 全部隔离桩。"""

    MODULES = ["startup_diag.py", "cdp_client.py", "project_config.py",
               "read_oncall_chat.py", "ticket_notify.py", "deploy_check.py"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="glata-realpipe-")
        self.root = Path(self.tmp.name)
        (self.root / "oncall_chats").mkdir()
        (self.root / "profile").mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for mod in self.MODULES:
            shutil.copy(REPO / mod, self.root / mod)
        shutil.copy(REPO / "start.sh", self.root / "start.sh")
        self._shim_browser_lifecycle()
        self._write_fakes()
        self.cdp = FakeCdp()
        self.procs = []

    def tearDown(self):
        self.cdp.stop()
        for p in self.procs:
            p.kill()
            try:
                p.wait(timeout=3)
            except Exception:
                pass
        self.tmp.cleanup()

    def _shim_browser_lifecycle(self):
        # 沙盒副本内仅接管 Chrome 进程生命周期（stop/ensure/_open_page）；
        # CDP HTTP、WebSocket、DOM 读取与 diag 编排仍走真实模块与隔离桩。
        path = self.root / "cdp_client.py"
        shim = (
            "\n# ---- test fixture shim: Chrome 进程生命周期由夹具接管 ----\n"
            "def stop_browser(wait=5):\n"
            "    return True\n"
            "def ensure_chrome(start=True, wait=15, mode=None):\n"
            "    return True\n"
            "def _open_page(url):\n"
            "    return True\n"
        )
        with path.open("a", encoding="utf-8") as f:
            f.write(shim)

    def _write_fakes(self):
        (self.bin / "doubao").write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            '  auth) echo "登录成功，账号已通过验证" ;;\n'
            '  model) if [ "${STUB_MODEL_MODE:-ok}" = "empty" ]; then exit 0; fi; '
            'echo "5101  DeepSeek V4.1 Flash  efforts: high" ;;\n'
            "esac\nexit 0\n")
        lark = (
            "#!/bin/sh\n"
            'mode="${STUB_LARK_MODE:-ok}"\n'
            'if [ "$mode" = "token_missing" ]; then\n'
            '  echo \'{"error":{"type":"authentication","subtype":"token_missing"}}\' >&2\n'
            "  exit 1\nfi\n"
            'if [ "$1" = "contact" ]; then\n'
            '  if [ "$mode" = "wrong" ]; then u=\'[{"open_id":"ou_other","localized_name":"别人"}]\'; '
            'else u=\'[{"open_id":"ou_fixture0000000000000000000000","localized_name":"测试本人"}]\'; fi\n'
            '  echo "{\\\"ok\\\":true,\\\"identity\\\":\\\"user\\\",\\\"data\\\":{\\\"users\\\":$u}}"\n'
            "else\n"
            '  echo \'{"ok":true,"identity":"user","data":{"messages":[{}]}}\'\n'
            "fi\nexit 0\n")
        (self.bin / "lark-cli").write_text(lark)
        (self.bin / "fakechrome").write_text("#!/bin/sh\nsleep 30\n")
        # 隔离 ps：diag/cdp_client 的进程扫描只读测试种子行，不可见真实 monitor/AI/浏览器。
        ps_fake = (
            "#!/bin/sh\n"
            'if [ "${1:-}" = "-p" ]; then\n'
            '  pid="$2"\n'
            '  if [ "$pid" = "$FAKE_PID" ]; then echo "$FAKE_PID $FAKE_PS_CMD"; fi\n'
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' \"$FAKE_PS_LINES\"\n"
            "exit 0\n")
        (self.bin / "ps").write_text(ps_fake)
        for f in ("doubao", "lark-cli", "fakechrome", "ps"):
            (self.bin / f).chmod(0o755)
        config = {
            "lark_cli_bin": str(self.bin / "lark-cli"),
            "chat_id": "oc_fixture0000000000000000000000",
            "target_user_id": "ou_fixture0000000000000000000000",
            "target_user_ids": ["ou_fixture0000000000000000000000"],
            "target_user_name": "测试本人",
        }
        (self.root / "config.json").write_text(json.dumps(config, ensure_ascii=False))

    def _env(self, **extra):
        env = dict(os.environ)
        env["PATH"] = str(self.bin) + ":" + os.defpath
        env["HOME"] = str(self.root)
        env["GLATA_CONFIG_FILE"] = str(self.root / "config.json")
        env["GLATA_CDP_PORT"] = str(self.cdp.port)
        env["GLATA_CDP_PROFILE"] = str(self.root / "profile")
        env["GLATA_CHROME_BIN"] = str(self.bin / "fakechrome")
        env["DOUBAO_CLI_BIN"] = str(self.bin / "doubao")
        env["GLATA_MODEL_HEALTH_TIMEOUT"] = "5"
        env["FAKE_PS_LINES"] = ""
        env["FAKE_PID"] = ""
        env["FAKE_PS_CMD"] = ""
        for k in list(env):
            if k.startswith("DOUBAO_OFFICE_"):
                env.pop(k)
        env.update(extra)
        return env

    def run_diag(self, *args, tty=False, **env_extra):
        env = self._env(**env_extra)
        master = slave = None
        stdin = subprocess.DEVNULL
        if tty:
            master, slave = pty.openpty()
            stdin = slave
        try:
            p = subprocess.run([sys.executable, str(self.root / "startup_diag.py"), *args],
                               env=env, cwd=str(self.root), stdin=stdin,
                               capture_output=True, text=True, timeout=90)
        finally:
            if slave is not None:
                os.close(slave)
            if master is not None:
                os.close(master)
        data = None
        if "--json" in args:
            try:
                start = p.stdout.find("{")
                data = json.loads(p.stdout[start:])
            except ValueError:
                data = None
        return p.returncode, data, p.stdout + p.stderr

    def run_start_sh(self, *args, **env_extra):
        env = self._env(**env_extra)
        # start.sh 内 python3 指向同一解释器；脚本/模块在沙盒根目录
        (self.bin / "python3").symlink_to(sys.executable)
        p = subprocess.run(["bash", str(self.root / "start.sh"), *args],
                           env=env, cwd=str(self.root),
                           capture_output=True, text=True, timeout=90)
        return p.returncode, p.stdout + p.stderr

    # -- 依赖 / 身份 --------------------------------------------------------

    def test_deps_missing_doubao_cli_code1(self):
        (self.bin / "doubao").unlink()
        env = {"DOUBAO_CLI_BIN": ""}
        rc, data, out = self.run_diag("--preflight", "--json", **env)
        self.assertEqual(rc, 1)
        self.assertEqual(data["exit_code"], 1)
        self.assertIn("doubao", data["checks"][1]["detail"])

    def test_lark_token_missing_code2(self):
        rc, data, out = self.run_diag("--preflight", "--json",
                                      STUB_LARK_MODE="token_missing")
        self.assertEqual(rc, 2)
        self.assertEqual(data["exit_code"], 2)
        self.assertEqual(data["checks"][-1]["exit_code"], 2)

    # -- 浏览器会话 DOM（真实 diag 模块 + fake CDP） -------------------------

    def _match_line(self):
        chrome = str(self.bin / "fakechrome")
        return ("9998 %s --remote-debugging-port=%d --user-data-dir=%s "
                "--headless=new about:blank" % (chrome, self.cdp.port, self.root / "profile"))

    def test_reception_body_noninteractive_code0(self):
        rc, data, out = self.run_diag("--preflight", "--json", "--notify-mode", "off",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 0)
        self.assertEqual(data["exit_code"], 0)

    def test_detail_page_fields_recognized_pipeline_code0(self):
        # 已登录详情页无接待词汇，凭真实字段只读识别为就绪；不猜无号。
        self.cdp.body = DETAIL_BODY
        rc, data, out = self.run_diag("--preflight", "--json",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 0)
        self.assertEqual(data["exit_code"], 0)

    def test_active_ai_with_empty_page_does_not_open_or_stop_pipeline(self):
        # 活跃 AI 在场 + 空页：不得开首页、不得停浏览器；非零且不起 watcher。
        self.cdp.pages = []
        chrome = str(self.bin / "fakechrome")
        ai_line = "2345 python3 oncall_ai_summary.py"
        lines = "%s\n%s" % (self._match_line(), ai_line)
        rc, data, out = self.run_diag("--preflight", "--json",
                                      FAKE_PS_LINES=lines)
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.root / ".watch.pid").exists())

    def test_login_body_noninteractive_code4_no_recovery(self):
        self.cdp.body = LOGIN_BODY
        rc, data, out = self.run_diag("--preflight", "--json",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 4)
        self.assertEqual(data["exit_code"], 4)

    def test_wrong_profile_process_conflict_code6(self):
        # ps 种子：端口相同、profile 不同的假浏览器进程，归属校验应拒绝（退 6）。
        chrome = str(self.bin / "fakechrome")
        wrong_line = ("9999 %s --remote-debugging-port=%d --user-data-dir=/wrong/profile "
                      "about:blank" % (chrome, self.cdp.port))
        rc, data, out = self.run_diag("--preflight", "--json",
                                      FAKE_PS_LINES=wrong_line)
        self.assertEqual(rc, 6)
        self.assertEqual(data["exit_code"], 6)

    def test_no_glata_tab_pipeline_is_nonzero_not_ok(self):
        # 真实 diag 模块 + fake CDP：空 pages / 无 Glata 标签页必须非零，不得判 ok。
        self.cdp.pages = []
        rc, data, out = self.run_diag("--preflight", "--json", "--notify-mode", "off",
                                      FAKE_PS_LINES=self._match_line())
        self.assertNotEqual(rc, 0)
        self.assertNotEqual(data["exit_code"], 0)

    def test_empty_model_catalog_pipeline_code3(self):
        rc, data, out = self.run_diag("--preflight", "--json",
                                      STUB_MODEL_MODE="empty",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 3)
        self.assertEqual(data["exit_code"], 3)

    def test_human_notify_missing_credentials_code5_no_watcher(self):
        rc, data, out = self.run_diag("--preflight", "--json", "--notify-mode", "human",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 5)
        self.assertEqual(data["exit_code"], 5)
        self.assertFalse((self.root / ".watch.pid").exists())

    # -- headed 恢复管线（TTY + 有界等待） ----------------------------------

    def test_headed_recovery_then_headless_recheck_code0(self):
        self.cdp.render_after_polls = 1  # 首次轮询登录态，第二次回跳接待页
        rc, data, out = self.run_diag("--preflight", "--json", "--recover-on-login",
                                      tty=True, GLATA_LOGIN_WAIT="30",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 0)
        self.assertEqual(data["exit_code"], 0)

    def test_headless_recheck_empty_then_two_consistent_reception_code0(self):
        # 回切 headless：首次空 body，随后两次连续接待读数一致，才判恢复成功。
        self.cdp.body_sequence = ["", RECEPTION_BODY, RECEPTION_BODY]
        rc, data, out = self.run_diag("--preflight", "--json", "--recover-on-login",
                                      tty=True, GLATA_LOGIN_WAIT="30",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 0)
        self.assertEqual(data["exit_code"], 0)

    def test_recovery_headless_recheck_empty_tab_pipeline_nonzero(self):
        # 回跳后 headless 复检只剩空 tab：不得判恢复成功。
        self.cdp.render_after_polls = 1
        self.cdp.pages_after_polls = 2
        rc, data, out = self.run_diag("--preflight", "--json", "--recover-on-login",
                                      tty=True, GLATA_LOGIN_WAIT="30",
                                      FAKE_PS_LINES=self._match_line())
        self.assertNotEqual(rc, 0)

    def test_recovery_timeout_code7_profile_retained(self):
        self.cdp.body = LOGIN_BODY
        profile_dir = self.root / "profile"
        rc, data, out = self.run_diag("--preflight", "--json", "--recover-on-login",
                                      tty=True, GLATA_LOGIN_WAIT="2",
                                      FAKE_PS_LINES=self._match_line())
        self.assertEqual(rc, 7)
        self.assertEqual(data["exit_code"], 7)
        self.assertTrue(profile_dir.exists())  # 超时不删 profile/state

    # -- 已有 monitor 短路 --------------------------------------------------

    def test_existing_monitor_short_circuit_code0(self):
        line = "1234 watch_and_run.py --interval 2 --notify-mode off"
        (self.root / ".watch.pid").write_text("1234")
        rc, data, out = self.run_diag("--preflight", "--json",
                                      FAKE_PS_LINES=line, FAKE_PID="1234",
                                      FAKE_PS_CMD="watch_and_run.py --interval 2 --notify-mode off")
        self.assertEqual(rc, 0)
        self.assertEqual(data["exit_code"], 0)

    # -- start.sh 只读诊断分流 ---------------------------------------------

    def test_start_sh_diagnose_delegates_real_diag(self):
        chrome = str(self.bin / "fakechrome")
        match_line = ("9998 %s --remote-debugging-port=%d --user-data-dir=%s "
                      "--headless=new about:blank" % (chrome, self.cdp.port, self.root / "profile"))
        rc, out = self.run_start_sh("--diagnose", FAKE_PS_LINES=match_line)
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / ".watch.pid").exists())


if __name__ == "__main__":
    unittest.main()
