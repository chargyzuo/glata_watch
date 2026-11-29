"""配置收敛独立验收测试：唯一 JSON 同源、迁移并入、凭据成对、来源标签、脱敏。

边界（与既有 test_ai_model_config / test_project_config 去重）：
    - 全部使用合成值；不读 keychain、不联网、不调 AI / CLI / 电话 / 交换机；
    - 临时 config JSON 与旧凭证文件均在项目内临时目录，缓存用后清理；
    - 不触碰真实 config.local.json / app_secret.json / .app_secret.json.un~，
      不删除任何旧真实文件，不重启活跃监控；生产代码与真实迁移归中央实现代理。

优先级（以磁盘 project_config.py 为准）：显式 env > 本机 JSON > 安全默认。
标注 [RED-LOCK] 的用例锁定尚未落地的正确需求：允许当前失败，禁止 skip；
中央落地后应转绿，不得为迁就实现而改断言。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import importlib
from pathlib import Path
from unittest.mock import patch

import project_config as cfg
import startup_diag as diag
from check_release import scan_text

ROOT = cfg.ROOT

# ---- 合成身份 / 凭据（仅匹配格式规则，不对应任何真实资源）----
CHAT_ID = "oc_" + "a" * 16
USER_ID = "ou_" + "b" * 16
SECOND_ID = "ou_" + "c" * 16
APP_ID_JSON = "cli_" + "d" * 16
APP_ID_LEGACY = "cli_" + "e" * 16
APP_ID_ENV = "cli_" + "f" * 16
SECRET_A = "g" * 32
SECRET_B = "h" * 32

PRIVACY_KEYS = {"bot_app_secret", "notify_open_id", "target_user_name",
                "chat_id", "notify_chat_id", "alert_reference_chat_id",
                "target_user_id", "target_user_ids"}


class _Fixture(unittest.TestCase):
    """临时 config JSON + 旧凭证文件 + 环境隔离；每次用例独立目录。"""

    def setUp(self):
        scratch = ROOT / ".glata-consolidation-test"
        scratch.mkdir(exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="glata-consolidation-", dir=str(scratch))
        self.root = Path(self.tmp)
        self.config_path = self.root / "config.json"
        self.legacy_path = self.root / "app_secret.legacy.json"
        self.env = patch.dict(os.environ, {"GLATA_CONFIG_FILE": str(self.config_path)},
                              clear=True)
        self.env.start()
        cfg.load_local.cache_clear()

    def tearDown(self):
        cfg.load_local.cache_clear()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)
        try:
            (ROOT / ".glata-consolidation-test").rmdir()
        except OSError:
            pass

    def write_config(self, data):
        self.config_path.write_text(json.dumps(data), encoding="utf-8")
        cfg.load_local.cache_clear()

    def write_legacy(self, text):
        self.legacy_path.write_text(text, encoding="utf-8")
        os.chmod(self.legacy_path, 0o600)
        os.environ["GLATA_BOT_CREDENTIALS"] = str(self.legacy_path)

    def identity(self, **overrides):
        base = {"chat_id": CHAT_ID, "target_user_name": "测试本人",
                "target_user_id": USER_ID, "target_user_ids": [SECOND_ID]}
        base.update(overrides)
        return base

    def read_config(self):
        if not self.config_path.exists():
            return {}
        return json.loads(self.config_path.read_text(encoding="utf-8"))


class LegacyMigrationTests(_Fixture):
    """旧凭证 → 唯一 JSON 的一次性迁移；冲突双保留，成功回读才删旧。"""

    def test_migrate_standard_json_object_success(self):
        self.write_config(self.identity())
        self.write_legacy(json.dumps({"app_id": APP_ID_LEGACY, "app_secret": SECRET_A}))
        result = cfg.migrate_credentials()
        self.assertTrue(result["migrated"])
        data = self.read_config()
        self.assertEqual(data["bot_app_secret"], SECRET_A)
        self.assertEqual(data["bot_app_id"], APP_ID_LEGACY)
        self.assertTrue(self.legacy_path.exists(), "默认不删除旧文件")

    def test_migrate_preserves_unrelated_business_keys(self):
        # 迁移只并入凭据；不得用仅含 secret 的 dict 覆写业务 JSON 的无关键。
        business = self.identity(
            lark_cli_bin="/tmp/fixture/lark-cli",
            ai_model="DeepSeek V4.1 Flash",
            notify_chat_id=CHAT_ID,
            alert_reference_chat_id=CHAT_ID,
            allowed_skills=[])
        before = dict(business)
        self.write_config(business)
        self.write_legacy(json.dumps({"app_id": APP_ID_LEGACY, "app_secret": SECRET_A}))
        cfg.migrate_credentials()
        after = self.read_config()
        for key, value in before.items():
            self.assertEqual(after.get(key), value, "无关键被迁移覆写：%s" % key)
        self.assertEqual(after["bot_app_id"], APP_ID_LEGACY)
        self.assertEqual(after["bot_app_secret"], SECRET_A)

    def test_migrate_single_element_array_success(self):
        self.write_config(self.identity())
        self.write_legacy(json.dumps([{"app_id": APP_ID_LEGACY, "app_secret": SECRET_A}]))
        self.assertTrue(cfg.migrate_credentials()["migrated"])
        data = self.read_config()
        self.assertEqual(data["bot_app_id"], APP_ID_LEGACY)
        self.assertEqual(data["bot_app_secret"], SECRET_A)

    def test_migrate_legacy_app_ip_form_success(self):
        # [RED-LOCK] 旧 app_ip 形态无 app_id：回读比对须把「缺键 None」与空串视为一致。
        self.write_config(self.identity())
        # 旧单行非 JSON 形态：[{app_ip: secret}]
        self.write_legacy('[{"app_ip": ' + json.dumps(SECRET_A) + "}]")
        self.assertTrue(cfg.migrate_credentials()["migrated"])
        data = self.read_config()
        self.assertEqual(data["bot_app_secret"], SECRET_A)
        self.assertNotIn("bot_app_id", data)

    def test_no_legacy_secret_returns_false_and_leaves_json(self):
        before = self.identity()
        self.write_config(before)
        os.environ["GLATA_BOT_CREDENTIALS"] = str(self.root / "missing.json")
        result = cfg.migrate_credentials()
        self.assertFalse(result["migrated"])
        self.assertEqual(result["reason"], "no-legacy-credentials")
        self.assertEqual(self.read_config(), before, "无旧凭证时不得改写 JSON")

    def test_secret_conflict_keeps_both_and_does_not_echo(self):
        self.write_config(self.identity(bot_app_secret=SECRET_B))
        self.write_legacy(json.dumps({"app_secret": SECRET_A}))
        with self.assertRaises(ValueError) as err:
            cfg.migrate_credentials()
        text = str(err.exception)
        self.assertNotIn(SECRET_A, text)
        self.assertNotIn(SECRET_B, text)
        self.assertEqual(self.read_config()["bot_app_secret"], SECRET_B, "JSON 未被覆盖")
        self.assertTrue(self.legacy_path.exists(), "旧文件未被删除")

    def test_app_id_conflict_keeps_both(self):
        self.write_config(self.identity(bot_app_id=APP_ID_JSON, bot_app_secret=SECRET_A))
        self.write_legacy(json.dumps({"app_id": APP_ID_LEGACY, "app_secret": SECRET_A}))
        with self.assertRaises(ValueError) as err:
            cfg.migrate_credentials()
        self.assertIn("bot_app_id", str(err.exception))
        data = self.read_config()
        self.assertEqual(data["bot_app_id"], APP_ID_JSON)
        self.assertTrue(self.legacy_path.exists())

    def test_remove_legacy_only_after_readback_ok(self):
        self.write_config(self.identity())
        self.write_legacy(json.dumps({"app_id": APP_ID_LEGACY, "app_secret": SECRET_A}))
        result = cfg.migrate_credentials(remove_legacy=True)
        self.assertTrue(result["migrated"])
        self.assertFalse(self.legacy_path.exists(), "回读校验通过后才删旧文件")
        data = self.read_config()
        self.assertEqual(data["bot_app_id"], APP_ID_LEGACY)
        self.assertEqual(data["bot_app_secret"], SECRET_A)

    def test_keep_legacy_by_default(self):
        # [RED-LOCK] 无 app_id 的成功迁移同样受回读比对 None vs "" 缺陷影响。
        self.write_config(self.identity())
        self.write_legacy(json.dumps({"app_secret": SECRET_A}))
        cfg.migrate_credentials()
        self.assertTrue(self.legacy_path.exists())

    def test_target_is_same_config_path_no_spill_to_root(self):
        # [RED-LOCK] 无 app_id 成功路径，受回读比对 None vs "" 缺陷影响。
        self.write_config(self.identity())
        self.write_legacy(json.dumps({"app_secret": SECRET_A}))
        cfg.migrate_credentials()
        # 写入目标必须跟随 GLATA_CONFIG_FILE，不向项目根默认文件 spill。
        self.assertEqual(cfg._config_path(), self.config_path)
        self.assertEqual(self.read_config()["bot_app_secret"], SECRET_A)
        root_default = ROOT / "config.local.json"
        root_tmp = ROOT / "config.local.json.tmp"
        self.assertFalse(root_tmp.exists())
        if root_default.exists():
            # 真实默认文件若存在，不得被本次迁移改写为合成 secret。
            self.assertNotIn(SECRET_A, root_default.read_text(encoding="utf-8"))

    def test_target_file_permissions_0600(self):
        # [RED-LOCK] 无 app_id 成功路径，受回读比对 None vs "" 缺陷影响。
        self.write_config(self.identity())
        self.write_legacy(json.dumps({"app_secret": SECRET_A}))
        cfg.migrate_credentials()
        mode = self.config_path.stat().st_mode
        self.assertEqual(mode & 0o077, 0, "配置文件不应有 group/other 权限位")

    def test_invalid_legacy_format_raises_without_echo(self):
        self.write_config(self.identity())
        self.write_legacy("{'app_secret': " + SECRET_A + " /* broken")
        with self.assertRaises(ValueError) as err:
            cfg.migrate_credentials()
        self.assertNotIn(SECRET_A, str(err.exception))
        self.assertEqual(self.read_config().get("bot_app_secret"), None)

    def test_invalid_charset_secret_rejected_no_write(self):
        self.write_config(self.identity())
        # 长度不足 / 非法字符：字符集不符，不得写入 JSON。
        self.write_legacy(json.dumps({"app_secret": "short"}))
        with self.assertRaises(ValueError):
            cfg.migrate_credentials()
        self.assertEqual(self.read_config().get("bot_app_secret"), None)
        self.assertTrue(self.legacy_path.exists())


class BotCredentialTests(_Fixture):
    """运行时凭据成对读取；env/JSON 非空冲突报错，不混错 app_id 与 secret。"""

    def test_json_pair_resolved(self):
        self.write_config(self.identity(bot_app_id=APP_ID_JSON, bot_app_secret=SECRET_A))
        app_id, secret = cfg.get_bot_credentials()
        self.assertEqual(app_id, APP_ID_JSON)
        self.assertEqual(secret, SECRET_A)

    def test_env_nonempty_overrides_json(self):
        self.write_config(self.identity(bot_app_id=APP_ID_JSON, bot_app_secret=SECRET_B))
        with patch.dict(os.environ, {"GLATA_BOT_APP_ID": APP_ID_ENV,
                                     "GLATA_BOT_APP_SECRET": SECRET_A}):
            app_id, secret = cfg.get_bot_credentials()
        self.assertEqual(app_id, APP_ID_ENV)
        self.assertEqual(secret, SECRET_A)

    def test_cross_field_source_mismatch_errors(self):
        # app_id 来自 env、secret 来自 JSON：跨字段来源不一致，拒绝错配。
        self.write_config(self.identity(bot_app_secret=SECRET_A))
        with patch.dict(os.environ, {"GLATA_BOT_APP_ID": APP_ID_ENV}):
            with self.assertRaises(ValueError):
                cfg.get_bot_credentials()

    def test_same_field_env_json_nonempty_conflict_errors(self):
        # [RED-LOCK] 同字段 env 与 JSON 都非空但取值不同，应报冲突而非静默取 env。
        self.write_config(self.identity(bot_app_id=APP_ID_JSON, bot_app_secret=SECRET_A))
        with patch.dict(os.environ, {"GLATA_BOT_APP_ID": APP_ID_ENV,
                                     "GLATA_BOT_APP_SECRET": SECRET_A}):
            with self.assertRaises(ValueError):
                cfg.get_bot_credentials()

    def test_invalid_app_id_rejected(self):
        self.write_config(self.identity(bot_app_id="plain_id", bot_app_secret=SECRET_A))
        with self.assertRaises(ValueError):
            cfg.get_bot_credentials()

    def test_invalid_secret_rejected(self):
        self.write_config(self.identity(bot_app_id=APP_ID_JSON, bot_app_secret="bad"))
        with self.assertRaises(ValueError):
            cfg.get_bot_credentials()

    def test_runtime_does_not_fallback_to_legacy_file(self):
        # 运行时只走 env / JSON；旧凭证文件存在也不得被回退读取。
        self.write_config(self.identity())
        self.write_legacy(json.dumps({"app_id": APP_ID_LEGACY, "app_secret": SECRET_A}))
        with self.assertRaises(ValueError):
            cfg.get_bot_credentials()

    def test_credentials_error_does_not_echo_secret(self):
        self.write_config(self.identity(bot_app_id=APP_ID_JSON, bot_app_secret=SECRET_A))
        with patch.dict(os.environ, {"GLATA_BOT_APP_SECRET": SECRET_B}):
            with self.assertRaises(ValueError) as err:
                cfg.get_bot_credentials()
        self.assertNotIn(SECRET_A, str(err.exception))
        self.assertNotIn(SECRET_B, str(err.exception))


class ConfigSourceTests(_Fixture):
    """来源标签只返 env / json / missing，绝不携带字段值。"""

    def test_source_env_tag(self):
        self.write_config(self.identity(chat_id=CHAT_ID))
        with patch.dict(os.environ, {"GLATA_CHAT_ID": "oc_" + "1" * 16}):
            self.assertEqual(cfg.config_source("chat_id"), "env")

    def test_source_json_tag(self):
        self.write_config(self.identity(chat_id=CHAT_ID))
        self.assertEqual(cfg.config_source("chat_id"), "json")

    def test_source_missing_tag(self):
        self.write_config(self.identity())
        self.assertEqual(cfg.config_source("notify_open_id"), "missing")

    def test_source_empty_env_still_env_tag(self):
        # [RED-LOCK] env 键存在但为空：仍标记 env（空值生效），不得静默回落 JSON。
        self.write_config(self.identity(chat_id=CHAT_ID))
        with patch.dict(os.environ, {"GLATA_CHAT_ID": ""}):
            self.assertEqual(cfg.config_source("chat_id"), "env")
            self.assertEqual(cfg.get_setting("chat_id"), "")

    def test_source_tag_never_carries_value(self):
        self.write_config(self.identity(bot_app_secret=SECRET_A,
                                         notify_open_id=USER_ID))
        for key in ("chat_id", "bot_app_id", "bot_app_secret", "notify_open_id"):
            tag = cfg.config_source(key)
            self.assertIn(tag, ("env", "json", "missing"))
            for sample in (SECRET_A, USER_ID, APP_ID_JSON, CHAT_ID):
                self.assertNotIn(sample, tag)


class StartupSettingsTests(_Fixture):
    """非隐私启动标量：env > JSON > 默认；附来源；不暴露任何身份 / 凭据。"""

    def test_defaults_and_default_source(self):
        self.write_config(self.identity())
        settings = cfg.get_startup_settings()
        self.assertEqual(settings["watch_interval"]["value"], 2)
        self.assertEqual(settings["model_health_timeout"]["value"], 20)
        self.assertEqual(settings["login_wait"]["value"], 300)
        self.assertEqual(settings["dom_wait"]["value"], 15)
        self.assertEqual(settings["browser_mode"]["value"], "headless")
        self.assertFalse(settings["inference_health"]["value"])
        for item in settings.values():
            self.assertEqual(item["source"], "default")

    def test_env_overrides_startup(self):
        self.write_config(self.identity())
        with patch.dict(os.environ, {"GLATA_INTERVAL": "5",
                                     "GLATA_BROWSER_MODE": "headed",
                                     "GLATA_INFERENCE_HEALTH": "1"}):
            settings = cfg.get_startup_settings()
        self.assertEqual(settings["watch_interval"]["value"], 5)
        self.assertEqual(settings["watch_interval"]["source"], "env")
        self.assertEqual(settings["browser_mode"]["value"], "headed")
        self.assertEqual(settings["browser_mode"]["source"], "env")
        self.assertTrue(settings["inference_health"]["value"])

    def test_json_startup_value_source_json(self):
        self.write_config(self.identity(watch_interval=7, dom_wait=20))
        settings = cfg.get_startup_settings()
        self.assertEqual(settings["watch_interval"]["value"], 7)
        self.assertEqual(settings["watch_interval"]["source"], "json")
        self.assertEqual(settings["dom_wait"]["value"], 20)
        self.assertEqual(settings["dom_wait"]["source"], "json")

    def test_json_full_startup_override(self):
        # 已落地的启动标量 / 字符串 / 布尔 / 枚举字段均可由 JSON 提供，来源标 json；
        # env 未设时不得回落默认。断言只覆盖本用例提供的键，不禁止后续新增字段。
        startup = {
            "watch_interval": 7,
            "model_health_timeout": 25,
            "login_wait": 320,
            "dom_wait": 20,
            "cdp_port": 9333,
            "cdp_profile": "/tmp/fixture/glata-profile",
            "chrome_bin": "/tmp/fixture/chrome",
            "home_url": "https://glata.example.invalid",
            "browser_mode": "headed",
            "inference_health": True,
            "workers": 4,
            "ai_timeout": 300,
            "notify_mode": "human",
            "background": True,
            "ocr_img_dir": "/tmp/fixture/imgs",
            "ocr_tesseract_bin": "/tmp/fixture/tesseract",
            "ocr_lang": "eng+chi_sim",
            "ocr_vision_bin": "/tmp/fixture/vision-ocr",
        }
        self.write_config(self.identity(**startup))
        settings = cfg.get_startup_settings()
        for key, expected in startup.items():
            self.assertIn(key, settings)
            self.assertEqual(settings[key]["value"], expected, key)
            self.assertEqual(settings[key]["source"], "json", key)

    def test_startup_exposes_no_privacy_fields(self):
        self.write_config(self.identity(bot_app_id=APP_ID_JSON,
                                         bot_app_secret=SECRET_A,
                                         notify_open_id=USER_ID))
        settings = cfg.get_startup_settings()
        self.assertFalse(PRIVACY_KEYS & set(settings.keys()))
        blob = json.dumps(settings, ensure_ascii=False)
        for sample in (SECRET_A, USER_ID, APP_ID_JSON, CHAT_ID):
            self.assertNotIn(sample, blob)

    def test_invalid_browser_mode_raises(self):
        self.write_config(self.identity())
        with patch.dict(os.environ, {"GLATA_BROWSER_MODE": "screenshot"}):
            with self.assertRaises(ValueError):
                cfg.get_startup_settings()

    def test_int_out_of_range_raises(self):
        self.write_config(self.identity())
        with patch.dict(os.environ, {"GLATA_INTERVAL": "0"}):
            with self.assertRaises(ValueError):
                cfg.get_startup_settings()


class NotifyModeSourceTests(_Fixture):
    """提醒模式 / 后台标记的中央 getter：env > JSON > 默认；非法值拒绝。"""

    def test_notify_mode_json_human(self):
        self.write_config(self.identity(notify_mode="human"))
        self.assertEqual(cfg.get_notify_mode(), "human")

    def test_notify_mode_json_all(self):
        self.write_config(self.identity(notify_mode="all"))
        self.assertEqual(cfg.get_notify_mode(), "all")

    def test_notify_mode_default_off(self):
        self.write_config(self.identity())
        self.assertEqual(cfg.get_notify_mode(), "off")

    def test_notify_mode_env_overrides_json(self):
        self.write_config(self.identity(notify_mode="human"))
        with patch.dict(os.environ, {"GLATA_NOTIFY_MODE": "all"}):
            self.assertEqual(cfg.get_notify_mode(), "all")

    def test_notify_mode_invalid_raises(self):
        self.write_config(self.identity(notify_mode="sms"))
        with self.assertRaises(ValueError):
            cfg.get_notify_mode()

    def test_background_json_default_and_env(self):
        self.write_config(self.identity(background=True))
        self.assertTrue(cfg.get_background_mode())
        self.write_config(self.identity())
        self.assertFalse(cfg.get_background_mode())
        with patch.dict(os.environ, {"GLATA_BG": "1"}):
            self.assertTrue(cfg.get_background_mode())

    def test_startup_getters_expose_no_privacy(self):
        self.write_config(self.identity(bot_app_secret=SECRET_A, notify_open_id=USER_ID,
                                         chat_id=CHAT_ID))
        for getter in (cfg.get_notify_mode, cfg.get_background_mode,
                       cfg.get_workers, cfg.get_ai_timeout):
            blob = json.dumps(getter())
            for sample in (SECRET_A, USER_ID, CHAT_ID):
                self.assertNotIn(sample, blob)

    def test_diag_source_json_when_no_cli_arg(self):
        # 无 --notify-mode：diag 经 getter 解析 JSON，来源标 json，不得被标成 cli。
        self.write_config(self.identity(notify_mode="human"))
        cfg.load_local.cache_clear()
        importlib.reload(diag)
        detail = diag.check_config_sources(cli_notify=False).detail
        self.assertIn("notify_mode=json", detail)

    def test_diag_source_cli_when_explicit_arg(self):
        self.write_config(self.identity(notify_mode="human"))
        cfg.load_local.cache_clear()
        importlib.reload(diag)
        detail = diag.check_config_sources(cli_notify=True).detail
        self.assertIn("notify_mode=cli", detail)


class PlaceholderAndConsumptionTests(_Fixture):
    """占位符拒绝、可选空值放行；example 不被运行时消费；无旁路直读。"""

    def test_placeholder_chat_rejected(self):
        self.write_config(self.identity(chat_id="oc_替换群"))
        with self.assertRaises(ValueError):
            cfg.check_config()

    def test_placeholder_name_rejected(self):
        self.write_config(self.identity(target_user_name="YOUR_NAME"))
        with self.assertRaises(ValueError):
            cfg.check_config()

    def test_empty_optional_fields_allowed(self):
        self.write_config(self.identity(notify_chat_id="", notify_open_id=""))
        cfg.check_config()

    def test_example_is_not_opened_by_runtime(self):
        # config.example.json 是模板；运行时代码不得 open / read_text 读取它。
        for py in ROOT.glob("*.py"):
            if py.name.startswith("test_"):
                continue
            text = py.read_text(encoding="utf-8")
            self.assertNotIn("config.example.json", text,
                             "%s 运行时读取了 example 模板" % py.name)

    def test_no_bypass_direct_config_read(self):
        # 除集中入口 project_config 与审计扫描 check_release 外，生产 py 不得
        # 直接 open / read_text / read_bytes 本地配置或旧凭证文件；help、注释、
        # 提示文案里出现文件名不算旁路直读。
        allow = {"project_config.py", "check_release.py"}
        read_calls = ("open(", ".read_text(", ".read_bytes(", "read_json(")
        for py in ROOT.glob("*.py"):
            if py.name.startswith("test_") or py.name in allow:
                continue
            for line in py.read_text(encoding="utf-8").splitlines():
                if any(call in line for call in read_calls) and (
                        "config.local.json" in line or "app_secret.json" in line):
                    self.fail("%s 存在旁路直读：%s" % (py.name, line.strip()))

    def test_scanner_flags_secret_and_real_ids(self):
        leaked_secret = 'app_secret = "' + SECRET_A + '"'
        self.assertTrue(scan_text(leaked_secret))
        real_chat = "私聊 " + CHAT_ID
        self.assertTrue(scan_text(real_chat))
        safe = "合成占位：oc_fixture；配置由本机读取，不回显个人值"
        self.assertFalse(scan_text(safe))


class ShellNotifyContractTests(unittest.TestCase):
    """真实 bash start.sh 副本 + 桩脚本：提醒模式来源优先级；不真实 notify/电话/网络。"""

    STUB_PY = """#!/bin/bash
if [ "$1" = "-c" ]; then
  exec "$REAL_PYTHON" -c "$2"
fi
script=$(basename "$1")
echo "|$script|${@:2}|" >> "$STUB_LOG"
case "$script" in
  project_config.py) exit "${STUB_CONFIG_RC:-0}";;
  ticket_notify.py) exit "${STUB_NOTIFY_RC:-0}";;
  startup_diag.py) exit "${STUB_DIAG_RC:-0}";;
  cdp_client.py) exit "${STUB_BROWSER_RC:-0}";;
  watch_and_run.py) exit "${STUB_WATCH_RC:-0}";;
  console.py) exit 0;;
esac
exit 0
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="glata-notify-")
        self.root = Path(self.tmp.name)
        (self.root / "logs").mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        shutil.copy(ROOT / "start.sh", self.root / "start.sh")
        py = self.bin / "python3"
        py.write_text(self.STUB_PY)
        py.chmod(0o755)
        self.log = self.root / "stub.log"
        self.config = self.root / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args, notify_mode="off", background=False):
        cfg_data = {"chat_id": CHAT_ID, "target_user_name": "测试本人",
                    "target_user_id": USER_ID, "target_user_ids": [SECOND_ID],
                    "notify_mode": notify_mode, "background": background}
        self.config.write_text(json.dumps(cfg_data), encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GLATA_", "LARK_", "DOUBAO_", "STUB_"))}
        env.update({"PATH": str(self.bin) + ":" + os.defpath,
                    "HOME": str(self.root), "STUB_LOG": str(self.log),
                    "REAL_PYTHON": sys.executable, "PYTHONPATH": str(ROOT),
                    "GLATA_CONFIG_FILE": str(self.config)})
        p = subprocess.run(["bash", str(self.root / "start.sh"), *args],
                           env=env, cwd=str(self.root),
                           capture_output=True, text=True, timeout=30)
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return p.returncode, lines, p.stdout + p.stderr

    @staticmethod
    def _records(lines, script):
        out = []
        for ln in lines:
            parts = ln.split("|")
            if len(parts) >= 3 and parts[1] == script:
                out.append(parts[2])
        return out

    def test_config_human_no_at_does_not_pass_cli_notify_arg(self):
        # 无 -at：shell 不传显式 --notify-mode，diag/watch 自行经 getter 解析 config；
        # mode 是否取自 JSON 由 diag source 小断言覆盖，不在桩脚本层迎合 cli 标签。
        _, lines, _ = self._run(notify_mode="human")
        diag = self._records(lines, "startup_diag.py")
        watch = self._records(lines, "watch_and_run.py")
        notify = self._records(lines, "ticket_notify.py")
        self.assertTrue(all("--notify-mode" not in a for a in diag),
                        "无 -at 时 diag 不应收到显式 notify 参数")
        self.assertTrue(all("--notify-mode" not in a for a in watch),
                        "无 -at 时 watch 不应被强制传入 notify 参数")
        self.assertTrue(notify, "human 应先过提醒前置检查（AT_MODE 由 getter 解析）")

    def test_config_all_no_at_does_not_pass_cli_notify_arg(self):
        _, lines, _ = self._run(notify_mode="all")
        diag = self._records(lines, "startup_diag.py")
        watch = self._records(lines, "watch_and_run.py")
        self.assertTrue(all("--notify-mode" not in a for a in diag))
        self.assertTrue(all("--notify-mode" not in a for a in watch))
        self.assertTrue(self._records(lines, "ticket_notify.py"))

    def test_cli_at_all_overrides_config(self):
        _, lines, _ = self._run("-at", "all", notify_mode="human")
        watch = self._records(lines, "watch_and_run.py")
        self.assertTrue(any("--notify-mode all" in a for a in watch))
        self.assertTrue(self._records(lines, "ticket_notify.py"))

    def test_cli_at_single_is_human_overrides_config(self):
        _, lines, _ = self._run("-at", notify_mode="all")
        watch = self._records(lines, "watch_and_run.py")
        self.assertTrue(any("--notify-mode human" in a for a in watch))

    def test_config_off_skips_notify_check(self):
        _, lines, _ = self._run(notify_mode="off")
        self.assertEqual(self._records(lines, "ticket_notify.py"), [])
        watch = self._records(lines, "watch_and_run.py")
        self.assertTrue(all("--notify-mode" not in a for a in watch))


if __name__ == "__main__":
    unittest.main()