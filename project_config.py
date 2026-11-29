"""集中读取非密钥部署配置：环境变量 > 本机 JSON > 安全空默认。

config.local.json 始终不入 Git。缺少配置时启动校验失败，而不是读取他人会话。
只缓存一次读取，避免每两秒扫描触发文件 IO；更改配置后正常重启监控。
"""
import argparse
import json
import os
import re
import shlex
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_KEYS = {
    "lark_cli_bin": "LARK_CLI_BIN",
    "chat_id": "GLATA_CHAT_ID",
    "target_user_id": "GLATA_TARGET_USER_ID",
    "target_user_ids": "GLATA_TARGET_USER_IDS",
    "target_user_name": "GLATA_TARGET_USER_NAME",
    "bot_app_id": "GLATA_BOT_APP_ID",
    "bot_app_secret": "GLATA_BOT_APP_SECRET",
    "notify_chat_id": "GLATA_NOTIFY_CHAT_ID",
    "notify_open_id": "GLATA_NOTIFY_OPEN_ID",
    "alert_reference_chat_id": "GLATA_ALERT_REFERENCE_CHAT_ID",
    "doubao_cli_bin": "DOUBAO_CLI_BIN",
    "watch_interval": "GLATA_INTERVAL",
    "browser_mode": "GLATA_BROWSER_MODE",
    "inference_health": "GLATA_INFERENCE_HEALTH",
    "model_health_timeout": "GLATA_MODEL_HEALTH_TIMEOUT",
    "login_wait": "GLATA_LOGIN_WAIT",
    "dom_wait": "GLATA_DOM_WAIT",
    "cdp_port": "GLATA_CDP_PORT",
    "cdp_profile": "GLATA_CDP_PROFILE",
    "chrome_bin": "GLATA_CHROME_BIN",
    "home_url": "GLATA_HOME_URL",
    "workers": "GLATA_WORKERS",
    "ai_timeout": "GLATA_AI_TIMEOUT",
    "notify_mode": "GLATA_NOTIFY_MODE",
    "background": "GLATA_BG",
    "ocr_img_dir": "ONCALL_IMG_DIR",
    "ocr_tesseract_bin": "TESSERACT_BIN",
    "ocr_lang": "OCR_LANG",
    "ocr_vision_bin": "VISION_OCR_BIN",
}

# 机器人密钥字符集（与既有通知客户端校验保持一致）；不在日志 / HTML / 测试输出中回显。
SECRET_RE = re.compile(r"[A-Za-z0-9_-]{16,256}")

# 唯一模型默认来源；watch / oncall_ai_summary / startup_diag 均不得各自硬编码默认。
DEFAULT_AI_MODEL = "DeepSeek V4.1 Flash"
# 模型名允许字母数字及常见分隔符；拒绝 shell 元字符，argv 以列表传递不做命令拼接。
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ./_\-+:]{0,63}$")

# 告警历史滚动窗口：默认 3 天，合法范围 1..30；0 / 负数 / 非整数在配置层拒绝，
# 不由 helper 解释为「禁用」或「全量」。
DEFAULT_ALERT_HISTORY_DAYS = 3
MIN_ALERT_DAYS, MAX_ALERT_DAYS = 1, 30

# 技能强门禁现状：doubao CLI 无 tool/skill allowlist，switch-mcp 服务端也未强制拦写命令，
# 因此清单只作为配置 / 预览与文字边界，不是执行层强制隔离。
SKILLS_ENFORCED = False
# 当前唯一已核对的技能（switch-mcp 站点交换机只读）；不接受任意路径 / 其他 server。
ALLOWED_SKILL_NAMES = {"switch-mcp"}
# switch-mcp 允许的动作枚举（只读检索 / 查看族）；其余动作拒绝。
ALLOWED_SKILL_ACTIONS = {"lookup", "search", "reverse", "display"}
# switch-mcp 为只读代理，仅允许 read_only；read_write 不开放。
SKILL_MODES = {"read_only"}
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,40}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_valid_model_name(name):
    return isinstance(name, str) and bool(MODEL_NAME_RE.fullmatch(name.strip()))


def get_ai_model(override=None):
    """解析 AI 模型：CLI --model 显式优先于本配置；此处只负责 JSON 配置与默认。

    - ``override``：CLI 显式传入值；非空且合法时直接采用，非法则报错不回退。
    - 缺字段（老配置）：兼容返回内置默认 DEFAULT_AI_MODEL。
    - 字段存在但为空/空白：明确报错，不静默回退默认。
    - 含非法字符：报错，不回退。
    """
    if override is not None:
        if not isinstance(override, str) or not is_valid_model_name(override):
            raise ValueError("CLI --model 模型名非法：%r" % (override,))
        return override.strip()
    data = load_local()
    if "ai_model" not in data:
        return DEFAULT_AI_MODEL
    value = data["ai_model"]
    if not isinstance(value, str):
        raise ValueError("ai_model 必须为字符串；当前类型 %s" % type(value).__name__)
    name = value.strip()
    if not name:
        raise ValueError("ai_model 配置为空：请填写合法模型名，或删除该项以使用默认模型 %s" % DEFAULT_AI_MODEL)
    if not MODEL_NAME_RE.fullmatch(name):
        raise ValueError("ai_model 模型名含非法字符：%s（仅允许字母数字与空格 . / _ - + :）" % name)
    return name


def get_alert_history_days():
    """告警/历史滚动窗口天数；缺字段返回默认，显式 null/空/0/越界/非整数明确报错。"""
    data = load_local()
    if "alert_history_days" not in data:
        return DEFAULT_ALERT_HISTORY_DAYS
    value = data["alert_history_days"]
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("alert_history_days 显式配置为空：请填写 1..%d 的正整数，或删除该项使用默认 %d"
                         % (MAX_ALERT_DAYS, DEFAULT_ALERT_HISTORY_DAYS))
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("alert_history_days 必须为整数天数；当前类型 %s" % type(value).__name__)
    if not (MIN_ALERT_DAYS <= value <= MAX_ALERT_DAYS):
        raise ValueError("alert_history_days 必须在 %d..%d 之间；0 表示禁用的语义不在此定义"
                         % (MIN_ALERT_DAYS, MAX_ALERT_DAYS))
    return value


def get_allowed_skills():
    """技能清单三态。

    - 缺字段 / null：legacy 未配置；执行策略不新增技能授权。
    - []：显式拒绝全部技能；不得自动视为全开。
    - 非空：申请开放的技能描述符；当前 SKILLS_ENFORCED=False，
      执行前必须按 fail-closed 拒绝真实调用（仅配置 / 预览可用）。
    """
    data = load_local()
    if "allowed_skills" not in data:
        return None
    value = data["allowed_skills"]
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("allowed_skills 必须为列表或 null")
    normalized = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("allowed_skills 每项必须为对象")
        name = str(item.get("name", "")).strip()
        if name not in ALLOWED_SKILL_NAMES:
            raise ValueError("技能名未在已核对清单内：%r" % name)
        purpose = item.get("purpose")
        if not isinstance(purpose, str) or not (1 <= len(purpose.strip()) <= 128) \
                or _CONTROL_CHAR_RE.search(purpose):
            raise ValueError("技能 %s 的 purpose 必须为 1..128 字的纯文本，不含控制字符" % name)
        purpose = purpose.strip()
        actions = item.get("allowed_actions", [])
        if not isinstance(actions, list) or not actions:
            raise ValueError("技能 %s 的 allowed_actions 必须为非空字符串列表" % name)
        if any(not isinstance(a, str) for a in actions):
            raise ValueError("技能 %s 的 allowed_actions 必须为字符串列表" % name)
        actions = [a.strip() for a in actions if a.strip()]
        if len(actions) != len(set(actions)):
            raise ValueError("技能 %s 的 allowed_actions 存在重复" % name)
        unknown = set(actions) - ALLOWED_SKILL_ACTIONS
        if unknown:
            raise ValueError("技能 %s 含未允许动作：%s" % (name, sorted(unknown)))
        mode = str(item.get("mode", "read_only")).strip()
        if mode not in SKILL_MODES:
            raise ValueError("技能 %s 的 mode 仅允许 read_only" % name)
        normalized.append({
            "name": name,
            "purpose": purpose,
            "allowed_actions": actions,
            "mode": mode,
        })
    return normalized


def get_skill_execution_policy():
    """统一技能 / AI 执行策略。

    - ``state``：legacy（未配置）/ deny_all（空清单）/ requested（非空申请）。
    - ``execution_supported``：恒 False——当前运行时没有可强制的技能 / 工具门禁。
    - ``ai_execution_allowed``：仅 legacy 为 True。legacy 保留既有并行 AI，但不新增技能
      授权、也不声明隔离保障；deny_all / requested 因无法拦工具，整条 AI 链路 fail-closed 拒绝。
    任何状态都不得宣称 enforced=True 或强隔离。
    """
    skills = get_allowed_skills()
    if skills is None:
        state, reason = "legacy", ("旧渠道无强 allowlist / 只读隔离，未声明权限保障；"
                                  "本次不新增任何技能授权，既有文本 AI 分析可继续。")
    elif skills == []:
        state, reason = "deny_all", ("配置显式拒绝全部技能；CLI 无法在执行层强禁，"
                                    "整条 AI 链路 fail-closed 拒绝（仅配置 / 预览可用）。")
    else:
        state, reason = "requested", ("申请清单未获强门禁支持；仅配置 / 预览可见，"
                                      "整条 AI 链路 fail-closed 拒绝（非零退出），不静默放行。")
    return {"state": state, "enforced": SKILLS_ENFORCED, "execution_supported": False,
            "ai_execution_allowed": state == "legacy",
            "skills": skills, "reason": reason}


def _config_path():
    return Path(os.environ.get("GLATA_CONFIG_FILE") or ROOT / "config.local.json").expanduser()


@lru_cache(maxsize=1)
def load_local():
    path = _config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ValueError("本机配置无法读取或不是合法 JSON；未输出配置内容") from None
    if not isinstance(data, dict):
        raise ValueError("本机配置必须为 JSON 对象")
    return data


def get_setting(key, default=""):
    env = ENV_KEYS.get(key)
    # env 键存在即生效（含空串，来源标 env）；取值优先级 env > 本机 JSON。
    if env and env in os.environ:
        return os.environ[env]
    return load_local().get(key, default)


def user_ids():
    value = get_setting("target_user_ids", [])
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise ValueError("target_user_ids 应为字符串数组或逗号分隔字符串")
    result = {x.strip() for x in value if x.strip()}
    primary = get_setting("target_user_id")
    if isinstance(primary, str) and primary:
        result.add(primary)
    return result


LEGACY_SECRET_FILE = ROOT / "app_secret.json"


def _read_legacy_credentials(path):
    """仅迁移期读取旧凭证文件；返回 (app_id|None, secret)。不回显原文。"""
    p = Path(path).expanduser()
    if not p.is_file():
        return None, None
    raw = p.read_text(encoding="utf-8-sig").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.fullmatch(
            r"\[\s*\{\s*(?:app_ip|app_secret)\s*:\s*([A-Za-z0-9_-]{16,256})\s*\}\s*\]", raw)
        if not match:
            raise ValueError("旧凭证格式无效；未输出原文")
        return None, match.group(1)
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, dict):
        raise ValueError("旧凭证格式无效；未输出原文")
    secret = data.get("app_secret") or data.get("app_ip")
    app_id = data.get("app_id")
    if not isinstance(secret, str) or not SECRET_RE.fullmatch(secret):
        raise ValueError("旧凭证 secret 格式无效")
    return app_id, secret


def get_doubao_cli_bin():
    """doubao CLI 路径：env > JSON > 空串（调用层再做 PATH 候选）。"""
    return get_setting("doubao_cli_bin", "")


def get_notify_open_id():
    return get_setting("notify_open_id", "")


def get_bot_credentials():
    """机器人 app_id / secret 的中央读取；返回 (app_id, secret)。

    字段优先级与其他配置一致：显式 env > 本机 JSON。为避免 app_id 与 secret
    来自不同入口被错配，两者都非空但来源不一致时只报成对来源冲突，不自动改写。
    旧凭证文件只由 ``migrate_credentials`` 一次性解析，运行时不再回落文件；
    secret 不回显到日志/HTML。
    """
    app_id = get_setting("bot_app_id", "")
    secret = get_setting("bot_app_secret", "")
    local = load_local()
    env_id = os.environ.get(ENV_KEYS["bot_app_id"])
    env_secret = os.environ.get(ENV_KEYS["bot_app_secret"])

    def _env_nonempty(value):
        return value is not None and value != ""

    partial_id = bool(_env_nonempty(env_id) and local.get("bot_app_id") and env_id != str(local["bot_app_id"]))
    partial_secret = bool(_env_nonempty(env_secret) and local.get("bot_app_secret") and env_secret != str(local["bot_app_secret"]))
    if sum((partial_id, partial_secret)) == 1:
        raise ValueError("bot_app_id 与 bot_app_secret 仅部分被环境变量覆盖：请统一在 env 或本机 JSON 配置，未自动改写")
    if not isinstance(app_id, str) or not re.fullmatch(r"cli_[A-Za-z0-9]+", app_id):
        raise ValueError("机器人 App ID 无效")
    if not isinstance(secret, str) or not SECRET_RE.fullmatch(secret):
        raise ValueError("机器人 App Secret 未配置或格式无效")
    if app_id and secret and config_source("bot_app_id") != config_source("bot_app_secret"):
        raise ValueError("bot_app_id 与 bot_app_secret 来源不一致：请统一在本机 JSON 配置，未自动改写")
    return app_id, secret


def config_source(key):
    """返回字段来源标签：env / json / missing；不返回字段值。

    env 键存在（即使空串）即标 ``env``；空串由调用层按字段规则处理。
    """
    env = ENV_KEYS.get(key)
    if env and env in os.environ:
        return "env"
    if key in load_local():
        return "json"
    return "missing"


def _effective(key, default):
    """启动标量取值：显式非空 env > 本机 JSON > 内置默认；附生效来源。"""
    env = ENV_KEYS.get(key)
    if env and os.environ.get(env) not in (None, ""):
        return os.environ[env], "env"
    data = load_local()
    if key in data and data[key] is not None and data[key] != "":
        return data[key], "json"
    return default, "default"


def _startup_int(key, default, low=1, high=3600):
    raw, source = _effective(key, default)
    if source == "default":
        return default, "default"
    if isinstance(raw, bool) or (not isinstance(raw, int)
            and not (isinstance(raw, str) and raw.strip().lstrip("-").isdigit())):
        raise ValueError("%s 必须为整数" % key)
    value = int(raw)
    if not (low <= value <= high):
        raise ValueError("%s 必须在 %d..%d 之间" % (key, low, high))
    return value, source


def _startup_bool(key, default=False):
    raw, source = _effective(key, default)
    if isinstance(raw, bool):
        return raw, source
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "", "false"), source
    return bool(raw), source


DEFAULT_HOME_URL = "https://glata.bytedance.com"
DEFAULT_CDP_PROFILE = "~/.glata_cdp_profile"
DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_WORKERS = 3
DEFAULT_AI_TIMEOUT = 420
DEFAULT_NOTIFY_MODE = "off"
DEFAULT_BACKGROUND = False
DEFAULT_OCR_IMG_DIR = "/private/tmp/oncall_imgs"
DEFAULT_TESSERACT_BIN = "tesseract"
DEFAULT_OCR_LANG = "eng+chi_sim"
NOTIFY_MODES = {"off", "human", "all"}
OCR_LANG_RE = re.compile(r"^[a-z0-9+_\-]{1,32}$")


def _startup_str(key, default):
    raw, source = _effective(key, default)
    if raw is None or str(raw).strip() == "":
        return default, "default"
    return str(raw).strip(), source


def _startup_optional_str(key):
    raw, source = _effective(key, "")
    if raw is None or str(raw).strip() == "":
        return "", source
    return str(raw).strip(), source


def get_startup_settings():
    """非隐私启动设置：interval / 模式 / 超时等布尔与标量，附带来源标签。

    取值：显式非空 env > 本机 JSON > 内置默认。本接口不暴露 open_id / 姓名 /
    群 ID / secret；预览与诊断只能读这里的标量。
    """
    interval, interval_source = _startup_int("watch_interval", 2, 1, 3600)
    model_timeout, model_timeout_source = _startup_int("model_health_timeout", 20, 1, 600)
    login_wait, login_source = _startup_int("login_wait", 300, 1, 3600)
    dom_wait, dom_source = _startup_int("dom_wait", 15, 1, 600)
    cdp_port, cdp_port_source = _startup_int("cdp_port", 9222, 1024, 65535)
    cdp_profile, cdp_profile_source = _startup_str("cdp_profile", DEFAULT_CDP_PROFILE)
    chrome_bin, chrome_bin_source = _startup_str("chrome_bin", DEFAULT_CHROME_BIN)
    home_url, home_url_source = _startup_str("home_url", DEFAULT_HOME_URL)
    if not home_url.startswith("https://"):
        raise ValueError("home_url 必须为 https:// 地址")
    browser_raw, browser_source = _effective("browser_mode", "headless")
    browser_mode = str(browser_raw).strip().lower()
    if browser_mode not in ("headless", "headed"):
        raise ValueError("browser_mode 仅支持 headless 或 headed")
    inference, inference_source = _startup_bool("inference_health", False)
    workers, workers_source = _startup_int("workers", DEFAULT_WORKERS, 1, 16)
    ai_timeout, ai_timeout_source = _startup_int("ai_timeout", DEFAULT_AI_TIMEOUT, 1, 3600)
    background, background_source = _startup_bool("background", DEFAULT_BACKGROUND)
    notify_raw, notify_source = _effective("notify_mode", DEFAULT_NOTIFY_MODE)
    notify_mode = str(notify_raw).strip().lower()
    if notify_mode not in NOTIFY_MODES:
        raise ValueError("notify_mode 仅支持 off / human / all")
    ocr_img_dir, ocr_img_source = _startup_str("ocr_img_dir", DEFAULT_OCR_IMG_DIR)
    tesseract_bin, tesseract_source = _startup_str("ocr_tesseract_bin", DEFAULT_TESSERACT_BIN)
    ocr_lang, ocr_lang_source = _startup_str("ocr_lang", DEFAULT_OCR_LANG)
    if not OCR_LANG_RE.fullmatch(ocr_lang):
        raise ValueError("ocr_lang 仅允许小写字母数字及 + _ -")
    vision_bin, vision_source = _startup_optional_str("ocr_vision_bin")
    return {
        "watch_interval": {"value": interval, "source": interval_source},
        "browser_mode": {"value": browser_mode, "source": browser_source},
        "inference_health": {"value": inference, "source": inference_source},
        "model_health_timeout": {"value": model_timeout, "source": model_timeout_source},
        "login_wait": {"value": login_wait, "source": login_source},
        "dom_wait": {"value": dom_wait, "source": dom_source},
        "cdp_port": {"value": cdp_port, "source": cdp_port_source},
        "cdp_profile": {"value": cdp_profile, "source": cdp_profile_source},
        "chrome_bin": {"value": chrome_bin, "source": chrome_bin_source},
        "home_url": {"value": home_url, "source": home_url_source},
        "workers": {"value": workers, "source": workers_source},
        "ai_timeout": {"value": ai_timeout, "source": ai_timeout_source},
        "notify_mode": {"value": notify_mode, "source": notify_source},
        "background": {"value": background, "source": background_source},
        "ocr_img_dir": {"value": ocr_img_dir, "source": ocr_img_source},
        "ocr_tesseract_bin": {"value": tesseract_bin, "source": tesseract_source},
        "ocr_lang": {"value": ocr_lang, "source": ocr_lang_source},
        "ocr_vision_bin": {"value": vision_bin, "source": vision_source},
    }


def get_cdp_port():
    return get_startup_settings()["cdp_port"]["value"]


def get_cdp_profile():
    return get_startup_settings()["cdp_profile"]["value"]


def get_chrome_bin():
    return get_startup_settings()["chrome_bin"]["value"]


def get_home_url():
    return get_startup_settings()["home_url"]["value"]


def get_workers():
    return get_startup_settings()["workers"]["value"]


def get_ai_timeout():
    return get_startup_settings()["ai_timeout"]["value"]


def get_notify_mode():
    return get_startup_settings()["notify_mode"]["value"]


def get_background_mode():
    return get_startup_settings()["background"]["value"]


def get_ocr_settings():
    settings = get_startup_settings()
    return {
        "img_dir": settings["ocr_img_dir"]["value"],
        "tesseract_bin": settings["ocr_tesseract_bin"]["value"],
        "lang": settings["ocr_lang"]["value"],
        "vision_bin": settings["ocr_vision_bin"]["value"],
    }


def migrate_credentials(remove_legacy=False):
    """把迁移期旧凭证文件并入唯一 JSON；冲突只报字段名，不覆盖、不删除。

    - 写入目标跟随 ``GLATA_CONFIG_FILE``，与 ``load_local`` 同一文件，不串配置。
    - 临时文件先以 0600 创建再写内容；写完回读校验成对格式，失败不删旧文件。
    - 不把 secret 写到 stdout / HTML / 报告。
    """
    data = dict(load_local())
    legacy_path = Path(os.environ.get("GLATA_BOT_CREDENTIALS") or LEGACY_SECRET_FILE)
    legacy_app_id, legacy_secret = _read_legacy_credentials(legacy_path)
    if not legacy_secret:
        return {"migrated": False, "reason": "no-legacy-credentials", "field": "bot_app_secret"}
    if data.get("bot_app_secret") and data["bot_app_secret"] != legacy_secret:
        raise ValueError("冲突字段 bot_app_secret：JSON 与旧凭证不一致，未覆盖、未删除旧文件")
    if legacy_app_id and data.get("bot_app_id") and data["bot_app_id"] != legacy_app_id:
        raise ValueError("冲突字段 bot_app_id：JSON 与旧凭证不一致，未覆盖、未删除旧文件")
    if legacy_app_id:
        data.setdefault("bot_app_id", legacy_app_id)
    data["bot_app_secret"] = legacy_secret

    app_id = data.get("bot_app_id") or ""
    if app_id and not re.fullmatch(r"cli_[A-Za-z0-9]+", app_id):
        raise ValueError("bot_app_id 格式无效，未写入、未删除旧文件")
    if not SECRET_RE.fullmatch(data["bot_app_secret"]):
        raise ValueError("bot_app_secret 格式无效，未写入、未删除旧文件")

    target = _config_path()
    tmp = target.with_suffix(target.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    except OSError:
        if tmp.exists():
            tmp.unlink()
        raise
    load_local.cache_clear()

    reread = load_local()
    if (reread.get("bot_app_secret") or "") != data["bot_app_secret"]:
        raise ValueError("迁移回读校验失败：旧凭证保留，未删除")
    if (reread.get("bot_app_id") or "") != app_id:
        raise ValueError("迁移回读校验失败：旧凭证保留，未删除")
    if remove_legacy and legacy_path.exists():
        legacy_path.unlink()
    return {"migrated": True, "field": "bot_app_secret", "source": "json"}


def check_config():
    """只检查字段格式，不联网、不输出姓名/真实标识或密钥。"""
    cli = get_setting("lark_cli_bin")
    if cli and (not isinstance(cli, str) or not os.path.isabs(os.path.expanduser(cli))):
        raise ValueError("lark_cli_bin 应为独立 CLI 的绝对路径，不接受命令片段")
    chat = get_setting("chat_id")
    name = get_setting("target_user_name")
    ids = user_ids()
    if not isinstance(chat, str) or not re.fullmatch(r"oc_[A-Za-z0-9]+", chat) or "替换" in chat:
        raise ValueError("请在 config.local.json 填写 chat_id（Glata 私聊 ID）")
    if not isinstance(name, str) or not name.strip() or name.startswith("YOUR_"):
        raise ValueError("请在 config.local.json 填写 target_user_name")
    primary = get_setting("target_user_id")
    if (not isinstance(primary, str) or not re.fullmatch(r"ou_[A-Za-z0-9]+", primary)
            or not ids or any(not re.fullmatch(r"ou_[A-Za-z0-9]+", x) for x in ids)):
        raise ValueError("请在 config.local.json 填写本人 target_user_id / target_user_ids")
    for key, prefix in (("bot_app_id", "cli"), ("notify_chat_id", "oc"),
                        ("alert_reference_chat_id", "oc")):
        value = get_setting(key)
        if value and (not isinstance(value, str) or not re.fullmatch(prefix + r"_[A-Za-z0-9]+", value)):
            raise ValueError("可选配置 %s 格式无效，请填写真实值或留空" % key)
    notify_open_id = get_notify_open_id()
    if notify_open_id and (not isinstance(notify_open_id, str)
                           or not re.fullmatch(r"ou_[A-Za-z0-9]+", notify_open_id)):
        raise ValueError("notify_open_id 格式无效，请填写真实 open_id 或留空")
    doubao_bin = get_doubao_cli_bin()
    if doubao_bin and (not isinstance(doubao_bin, str)
                       or not os.path.isabs(os.path.expanduser(doubao_bin))):
        raise ValueError("doubao_cli_bin 应为绝对路径，不接受命令片段")
    secret = get_setting("bot_app_secret")
    if secret and not (isinstance(secret, str) and SECRET_RE.fullmatch(secret)):
        raise ValueError("bot_app_secret 格式无效")
    # ai_model：缺字段兼容默认；空/非法在此明确报错，不静默回退。
    get_ai_model()
    # 窗口天数与技能清单同样离线校验；非法值不静默放宽。
    get_alert_history_days()
    get_allowed_skills()


def check_guidance(valid):
    """离线检查只输出下一步，不将格式正确误报为授权或访问成功。"""
    if not valid:
        print("解决办法：先用编辑器修正 config.local.json 中上述字段；已有文件不要覆盖。")
        print("若设置 GLATA_CONFIG_FILE，请编辑该文件；环境变量覆盖本机 JSON，需同时核对。")
        print("修正后重新运行：python3 project_config.py --check")
        print("本人 ID 不确定：先完成独立 CLI 用户授权，再运行 python3 deploy_check.py 获取配置建议。")
        return
    print("格式通过不代表用户已授权、ID 属于当前应用或 Glata 会话可读。")
    print("下一步：python3 deploy_check.py --preflight")
    print("  预检通过：bash start.sh（需要电话提醒时用 -at 或 -at all）")
    print("  提示用户授权不可用：按下面命令检查并完成本人 OAuth，不能重登 Chrome 代替。")
    cli = shlex.quote(os.path.expanduser(get_setting("lark_cli_bin") or "~/bin/lark-cli"))
    print("    %s auth status --json --verify" % cli)
    print('    %s auth login --scope "offline_access im:chat:read im:message:readonly im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user contact:user.base:readonly contact:user:search"' % cli)
    print("  提示本人不一致：用同一份 CLI 查询本人，再填写其 open_id/姓名：")
    print("    %s contact +search-user --user-ids me --as user --format json" % cli)
    print("    python3 deploy_check.py")
    print("  CLI 没有 auth 命令：路径选中了内置裁剪版，改 lark_cli_bin 为已安装独立版的绝对路径。")
    print("  Glata 不可读：核对本人实际会话 ID 与授权读取权限；不要换机器人身份或删除去重状态。")
    print("处理后再次运行 --preflight；通过才启动。以上命令仅供下一步执行，本次没有联网。")


def main():
    parser = argparse.ArgumentParser(description="本机配置校验；不读取群消息或调用机器人")
    parser.add_argument("--check", action="store_true", required=False)
    parser.add_argument("--migrate-credentials", action="store_true",
                        help="把旧机器人凭证文件并入 config.local.json；冲突时报字段名，不覆盖")
    parser.add_argument("--quiet", action="store_true", help="供一键入口使用，只打印格式检查结果")
    args = parser.parse_args()
    if args.migrate_credentials:
        try:
            result = migrate_credentials()
        except ValueError as exc:
            print("[错误] %s" % exc)
            return 4
        if result["migrated"]:
            print("机器人凭证已并入唯一本机配置（secret 未回显）；旧文件保留待复核后移除。")
        else:
            print("未发现可迁移的旧凭证文件。")
        return 0
    args.check = True
    try:
        check_config()
    except ValueError as exc:
        print("[错误] %s" % exc)
        if not args.quiet:
            check_guidance(False)
        return 4
    print("本机配置格式校验通过（未联网、未输出个人信息）")
    if not args.quiet:
        check_guidance(True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
