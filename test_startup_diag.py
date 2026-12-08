#!/usr/bin/env python3
"""启动诊断离线回归：不联网、不读真实 profile/凭证、不启动浏览器或监控。

覆盖退出分类、模型分层判定、浏览器 DOM/归属、冲突保留、非交互不恢复。
"""
import json
import os
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch, Mock

import startup_diag as diag


def _fake_core(auth_error=None, runner=None):
    core = types.SimpleNamespace()
    core.LarkAuthError = auth_error or type("LarkAuthError", (RuntimeError,), {"reason": "x"})
    core.LarkRunner = Mock(return_value=runner or Mock())
    core.find_lark_clis = Mock(return_value=["/usr/local/bin/lark-cli"])
    core.CHAT_ID = "oc_fake"
    return core


class ConfigDepsTests(unittest.TestCase):
    def test_config_failure_classifies_exit1(self):
        with patch.object(diag.project_config, "check_config", side_effect=ValueError("缺 chat_id")):
            r = diag.check_config()
        self.assertEqual(r.exit_code, diag.EXIT_CONFIG)
        self.assertEqual(r.status, "fail")
        self.assertIn("config.local.json", r.next_step)

    def test_deps_missing_chrome_is_exit1(self):
        fake_core = _fake_core()
        with patch.dict("sys.modules", {"read_oncall_chat": fake_core}), \
             patch.object(diag.cdp_client, "CHROME_BIN", "/no/such/chrome"), \
             patch.object(diag.shutil, "which", return_value=None):
            r = diag.check_deps()
        self.assertEqual(r.exit_code, diag.EXIT_CONFIG)
        self.assertEqual(r.status, "fail")


class LarkIdentityTests(unittest.TestCase):
    def test_auth_error_classifies_exit2(self):
        class AuthErr(RuntimeError):
            reason = "令牌已过期"
        runner = Mock()
        runner.call.side_effect = AuthErr()
        core = _fake_core(auth_error=AuthErr, runner=runner)
        with patch.dict("sys.modules", {"read_oncall_chat": core}):
            r = diag.check_lark_identity()
        self.assertEqual(r.exit_code, diag.EXIT_LARK)
        self.assertIn("令牌已过期", r.detail)

    def test_identity_mismatch_classifies_exit2(self):
        runner = Mock()
        runner.call.return_value = {"data": {"users": [
            {"open_id": "ou_other", "localized_name": "别人"}]}}
        core = _fake_core(runner=runner)
        with patch.dict("sys.modules", {"read_oncall_chat": core}), \
             patch.object(diag.project_config, "get_setting", side_effect=lambda k, d="": {
                 "target_user_id": "ou_me", "target_user_name": "本人"}.get(k, d)):
            r = diag.check_lark_identity()
        self.assertEqual(r.exit_code, diag.EXIT_LARK)


class ModelTests(unittest.TestCase):
    def setUp(self):
        model = patch.object(diag.project_config, 'get_ai_model', return_value=diag.DEFAULT_MODEL)
        model.start(); self.addCleanup(model.stop)

    def _run(self, stdout="", rc=0):
        return subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")

    def test_auth_failure_classifies_exit3(self):
        with patch.object(diag, "_doubao_bin", return_value="doubao"), \
             patch.object(diag.os.path, "isfile", return_value=True), \
             patch.object(diag, "_run", return_value=self._run(rc=1)), \
             patch.object(diag, "_last_ai_failures", return_value=[]):
            r = diag.check_doubao_model()
        self.assertEqual(r.exit_code, diag.EXIT_MODEL)

    def test_catalog_missing_model_classifies_exit3(self):
        with patch.object(diag, "_doubao_bin", return_value="doubao"), \
             patch.object(diag.os.path, "isfile", return_value=True), \
             patch.object(diag, "_run", side_effect=[
                 self._run(stdout="登录成功"),
                 self._run(stdout="seed-lite-7b\n")]), \
             patch.object(diag, "_last_ai_failures", return_value=[]):
            r = diag.check_doubao_model()
        self.assertEqual(r.exit_code, diag.EXIT_MODEL)
        self.assertIn("不在可用列表", r.detail)

    def test_empty_catalog_stdout_still_exit3(self):
        # 模型目录空 stdout（即便 returncode 0）不能视为模型可用。
        with patch.object(diag, "_doubao_bin", return_value="doubao"), \
             patch.object(diag.os.path, "isfile", return_value=True), \
             patch.object(diag, "_run", side_effect=[
                 self._run(stdout="登录成功"),
                 self._run(stdout="")]), \
             patch.object(diag, "_last_ai_failures", return_value=[]):
            r = diag.check_doubao_model()
        self.assertEqual(r.exit_code, diag.EXIT_MODEL)
        self.assertIn("输出为空", r.detail)

    def test_catalog_ok_inference_not_probed_is_warn_ok(self):
        with patch.object(diag, "_doubao_bin", return_value="doubao"), \
             patch.object(diag.os.path, "isfile", return_value=True), \
             patch.object(diag, "_run", side_effect=[
                 self._run(stdout="登录成功"),
                 self._run(stdout=diag.DEFAULT_MODEL + "  Flash\n")]), \
             patch.object(diag, "INFERENCE_HEALTH", False), \
             patch.object(diag, "_last_ai_failures", return_value=["2026-11-24 14:07:42 giveup"]):
            r = diag.check_doubao_model()
        self.assertEqual(r.exit_code, diag.EXIT_OK)
        self.assertEqual(r.status, "warn")
        self.assertIn("推理健康本轮未探测", r.detail)
        self.assertIn("14:07:42", r.detail)

    def test_opt_in_inference_failure_still_exit3(self):
        with patch.object(diag, "_doubao_bin", return_value="doubao"), \
             patch.object(diag.os.path, "isfile", return_value=True), \
             patch.object(diag, "_run", side_effect=[
                 self._run(stdout="登录成功"),
                 self._run(stdout=diag.DEFAULT_MODEL + "\n")]), \
             patch.object(diag, "INFERENCE_HEALTH", True), \
             patch.object(diag, "_inference_probe", return_value=(False, "隔离推理调用 20s 超时")), \
             patch.object(diag, "_last_ai_failures", return_value=[]):
            r = diag.check_doubao_model()
        self.assertEqual(r.exit_code, diag.EXIT_MODEL)
        self.assertIn("隔离推理调用", r.detail)

    def test_last_failures_reads_local_state(self):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, ".ai_sessions.json"), "w") as f:
            json.dump({"ai_x": {"session_id": "s", "timed_out_at": 1795499262.0}}, f)
        with open(os.path.join(tmp, ".watch_state.json"), "w") as f:
            json.dump({"tasks": {"ai_x": {"status": "giveup"}}}, f)
        with patch.object(diag, "ONCALL_DIR", tmp):
            out = diag._last_ai_failures()
        self.assertTrue(out and "giveup" in out[0])


class BrowserTests(unittest.TestCase):
    def test_cdp_down_classifies_exit4(self):
        with patch.object(diag.cdp_client, "is_alive", return_value=False):
            r = diag.check_browser_session()
        self.assertEqual(r.exit_code, diag.EXIT_BROWSER)

    def test_unknown_port_profile_classifies_exit6(self):
        with patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_ps_browser_lines",
                           return_value=["1234 /Other/Chrome --remote-debugging-port=9222"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=False):
            r = diag.check_browser_session()
        self.assertEqual(r.exit_code, diag.EXIT_CONFLICT)

    def test_login_dom_classifies_exit4(self):
        page = {"webSocketDebuggerUrl": "ws://x", "url": "https://glata.bytedance.com/ens/login"}
        conn = Mock()
        conn.ev.side_effect = ["Feishu - Log in", "Log In With QR Code\nScan this QR code"]
        with patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_ps_browser_lines",
                           return_value=["1234 /Chrome --remote-debugging-port=9222"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=True), \
             patch.object(diag.cdp_client, "_pages", return_value=[page]), \
             patch.object(diag.cdp_client, "_Conn", return_value=conn):
            r = diag.check_browser_session()
        self.assertEqual(r.exit_code, diag.EXIT_BROWSER)
        self.assertIn("扫码登录态", r.detail)

    def test_reception_dom_is_ok(self):
        page = {"webSocketDebuggerUrl": "ws://x", "url": "https://glata.bytedance.com/ens/reception"}
        conn = Mock()
        conn.ev.side_effect = ["Glata", "Service Desk\nAll Tickets\nAI Insights\nChat"]
        with patch.object(diag.cdp_client, "is_alive", return_value=True), \
             patch.object(diag, "_ps_browser_lines",
                           return_value=["1234 /Chrome --remote-debugging-port=9222"]), \
             patch.object(diag.cdp_client, "_matches_browser_command", return_value=True), \
             patch.object(diag.cdp_client, "_pages", return_value=[page]), \
             patch.object(diag.cdp_client, "_Conn", return_value=conn), \
             patch.object(diag.cdp_client, "running_browser_mode", return_value="headless"):
            r = diag.check_browser_session()
        self.assertEqual(r.exit_code, diag.EXIT_OK)
        self.assertEqual(r.status, "ok")


class NotifyTests(unittest.TestCase):
    def test_off_skips_notify(self):
        r = diag.check_notify("off")
        self.assertEqual(r.status, "skip")
        self.assertEqual(r.exit_code, diag.EXIT_OK)

    def test_notify_error_classifies_exit5(self):
        class NotifyError(Exception):
            pass
        ticket = types.SimpleNamespace(NotifyError=NotifyError,
                                        create_manager=Mock(side_effect=NotifyError("缺通知会话")))
        with patch.dict("sys.modules", {"ticket_notify": ticket,
                                        "read_oncall_chat": _fake_core()}):
            r = diag.check_notify("human")
        self.assertEqual(r.exit_code, diag.EXIT_NOTIFY)


class OrchestrationTests(unittest.TestCase):
    def test_config_failure_short_circuits(self):
        with patch.object(diag, "check_config",
                          return_value=diag.Check("本机配置", "fail", "x", diag.EXIT_CONFIG)), \
             patch.object(diag, "check_deps") as deps:
            code, checks = diag.run_preflight()
        self.assertEqual(code, diag.EXIT_CONFIG)
        deps.assert_not_called()

    def test_existing_monitor_plain_start_exit0(self):
        with patch.object(diag, "check_config", return_value=diag.Check("本机配置", "ok", "")), \
             patch.object(diag, "check_deps", return_value=diag.Check("关键依赖", "ok", "")), \
             patch.object(diag, "check_lark_identity", return_value=diag.Check("身份", "ok", "")), \
             patch.object(diag, "check_doubao_model", return_value=diag.Check("模型", "ok", "")), \
             patch.object(diag, "existing_process",
                          return_value={"monitor": [{"pid": 123, "cmd": "watch_and_run.py"}],
                                         "ai_jobs": [], "browser_lines": []}):
            code, checks = diag.run_preflight()
        self.assertEqual(code, diag.EXIT_CONFLICT)
        self.assertTrue(any("不重复启动" in c.detail for c in checks))

    def test_diagnose_does_not_short_circuit_on_monitor(self):
        with patch.object(diag, "check_config", return_value=diag.Check("本机配置", "ok", "")), \
             patch.object(diag, "check_deps", return_value=diag.Check("关键依赖", "ok", "")), \
             patch.object(diag, "check_lark_identity", return_value=diag.Check("身份", "ok", "")), \
             patch.object(diag, "check_doubao_model", return_value=diag.Check("模型", "ok", "")), \
             patch.object(diag, "existing_process",
                          return_value={"monitor": [{"pid": 123, "cmd": "watch_and_run.py"}],
                                         "ai_jobs": [], "browser_lines": []}), \
             patch.object(diag, "check_browser_session", return_value=diag.Check("Glata 会话 DOM", "ok", "")), \
             patch.object(diag, "check_notify", return_value=diag.Check("提醒", "skip", "", 0)):
            code, checks = diag.run_preflight(diagnose=True)
        self.assertEqual(code, diag.EXIT_OK)
        self.assertTrue(any(c.name == "Glata 会话 DOM" for c in checks))

    def test_non_interactive_recovery_refused(self):
        with patch.object(diag.sys.stdin, "isatty", return_value=False):
            self.assertEqual(diag.recover_headed_login().exit_code, diag.EXIT_BROWSER)


if __name__ == "__main__":
    unittest.main()
