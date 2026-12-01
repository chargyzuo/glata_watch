#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Prompt 结构预览生成器（本机只读 · ready）。

职责：
- 生成自包含 HTML 结构预览页，展示实际 prompt 的模块划分与当前安全配置值；
- prompt 各模块正文由中央 builder（prompt_builder.py :: build_prompt_sections）
  同一组 sections 产出，本脚本不静态复制提示词模板；
- 配置只读走 project_config 权威 accessor；非法配置在生成前 fail-closed，
  脚本不自设天数 / 技能清单 fallback，不伪报当前值。

技能三态（与 project_config.get_skill_execution_policy 口径一致）：
- legacy（缺字段 / null）：沿用旧 AI 执行路径；旧路径无强 skill / read-only 隔离保障，
  当前未设置强清单，不新增技能授权——不等于外部工具已被执行层封死；
- deny_all（[]）：显式拒绝全部技能；强限制渠道未就绪前，整条 AI 链路 fail-closed，仅预览配置；
- requested（非空）：申请开放技能描述符；未获强门禁支持，整条 AI 链路 fail-closed，仅预览配置。

策略字段（中央 accessor 权威返回，预览不做 state 反推 fallback）：
- execution_supported：是否存在强受控渠道（read-only / allowlist 强制隔离），当前恒 False；
- ai_execution_allowed：本状态下整条 AI 链路是否放行；仅 legacy 为 True，deny_all / requested 为 False。

安全边界：
- 策略 / 技能对象只接受白名单键；禁止把 raw config 整体传入 builder 或页面；
- builder 入参与 policy 进入渲染前先做纯文本前置扫描，命中真实 ID / 密钥字面量 / 联系方式即
  fail-closed 不写 HTML；日志只记类别，不回显命中原文，也不读取真实 secret 文件做比对；
- 技能展示 name / purpose / allowed_actions / mode；purpose 为中央校验过的纯文本，
  文档术语（如仅出现 “secret” 字样）不按凭证误报，只识别真实格式或敏感值。

边界：
- 不联网、不调用 AI / CLI、不读取 app_secret.json；
- 不修改 oncall_ai_summary.py / project_config.py / prompt_builder.py /
  config.local.json 等中央文件；
- 配置仍在 JSON 中手工修改；本页只读，不提供编辑器、不起服务器、不公开发布。

运行时 oncall_ai_summary 已接 build_prompt 同源入口；本预览与运行时共用同一 sections 构建逻辑。

用法：
  python3 generate_prompt_preview.py            # 生成 prompt_preview.html（与脚本同目录）
  python3 generate_prompt_preview.py --check     # 仅对已生成 HTML 做敏感信息扫描
"""

import html as html_mod
import importlib.util
import re
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_HTML = BASE_DIR / "prompt_preview.html"
GENERATOR_MARKER = "generated-by: generate_prompt_preview.py"

# --- 中央 builder 接口（实际 prompt 构建逻辑的唯一入口）---
BUILDER_MODULE_PATH = str(BASE_DIR / "prompt_builder.py")
BUILDER_FUNCTION = "build_prompt_sections"

# 合成样例：仅用于展示输入槽位结构，不含真实会话 ID、报告人、消息原文或截图内容。
SYNTHETIC_CHAT = (
    "【样例输入 · 合成内容，非真实工单】\n"
    "[2026-11-25 10:00] 报告人：样例用户\n"
    "样例问题：办公页面无法打开，样例报错 ERR_SAMPLE；工单号 IT-XXXXX。\n"
    "[Image: img_sample] 图片占位符，图中文字需人工看图确认。"
)

# 敏感模式：命中即拒绝写出 HTML；日志只记类别名，不回显命中原文。
# 只识别真实格式 / 敏感值；单独出现 secret/token 等文档术语不构成命中。
SECRET_PATTERNS = [
    ("会话/应用/消息 ID", re.compile(r"\b(?:oc|ou|cli|om)_[A-Za-z0-9]{6,}\b")),
    ("工单详情链接", re.compile(r"serviceTicket/detail/\d+")),
    ("密钥字面量", re.compile(
        r"(?i)\b(?:app_secret|secret_key|client_secret|cookie|session_token|"
        r"access_token|refresh_token|bearer)\s*[:=]\s*[\"']?[A-Za-z0-9_\-.]{8,}")),
    ("邮箱地址", re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("手机号码", re.compile(r"\b1[3-9]\d{9}\b")),
]

# 策略 / 技能对象的白名单键；白名单外的键一律视为越权携带，拒绝生成。
POLICY_WHITELIST_KEYS = {
    "state", "enforced", "execution_supported", "ai_execution_allowed",
    "skills", "reason",
}
SKILL_WHITELIST_KEYS = {"name", "purpose", "allowed_actions", "mode"}

# 启动设置白名单：仅标量与来源标签；open_id / 姓名 / 群 ID / secret 不在此列。
# 字段集合对齐当前 accessor；中央正式 schema 若新增 workers / bg / notify / AI 超时等安全标量，
# 仅按新增白名单描述符接入，不回填旧默认，不引入路径 / ID。
# 可展示的安全标量；缺项不伪造，路径 / URL 不在此列。
STARTUP_SAFE_KEYS = {
    "watch_interval", "browser_mode", "inference_health",
    "model_health_timeout", "login_wait", "dom_wait", "cdp_port",
    "workers", "ai_timeout", "notify_mode", "background", "ocr_lang",
}
# accessor 返回但预览禁止展示的路径 / URL：仅校验形状，值不进入卡片与页面。
STARTUP_SUPPRESSED_KEYS = {
    "cdp_profile", "chrome_bin", "home_url",
    "ocr_img_dir", "ocr_tesseract_bin", "ocr_vision_bin",
}
STARTUP_INT_KEYS = {
    "watch_interval", "model_health_timeout", "login_wait", "dom_wait",
    "cdp_port", "workers", "ai_timeout",
}
STARTUP_BOOL_KEYS = {"inference_health", "background"}
STARTUP_ENUM = {
    "browser_mode": ("headless", "headed"),
    "notify_mode": ("off", "human", "all"),
}
SOURCE_LABELS = {
    "env": "环境变量", "json": "config.local.json",
    "default": "内置默认", "missing": "未配置（默认兼容）",
}

# 结构骨架：与 prompt_builder.SECTION_IDS 一一对应；标题为结构标签，正文来自 builder。
SECTION_SKELETON = [
    ("role_goal", "角色与目标"),
    ("history_alignment", "历史工单对齐"),
    ("input_synthesis", "工单输入（合成样例，不含真实 ID）"),
    ("history_window", "历史 / 告警检索窗口"),
    ("alert_reference", "告警参考来源"),
    ("skills", "Skill 用途 / 只读边界"),
    ("evidence_rules", "证据与引用约束"),
    ("communication_policy", "通信与资料外发边界"),
    ("output_structure", "输出结构"),
]

FALLBACK_BODY = "builder 不可用，本节结构标签保留；未生成提示词正文，也未预置静态模板。"


# ---------- 安全配置读取（仅经中央 accessor，fail-closed） ----------

VALID_POLICY_STATES = ("legacy", "deny_all", "requested")


def _validate_skill_entry(entry):
    """技能描述符只接受白名单键与基础类型；不引入 raw config 字段。"""
    if not isinstance(entry, dict):
        raise ValueError("policy schema: skill entry not an object")
    if set(entry) - SKILL_WHITELIST_KEYS:
        raise ValueError("policy schema: skill entry has non-whitelist keys")
    for key in ("name", "purpose", "mode"):
        if key in entry and not isinstance(entry[key], str):
            raise ValueError("policy schema: skill %s must be a string" % key)
    actions = entry.get("allowed_actions")
    if actions is not None and (not isinstance(actions, list)
            or any(not isinstance(a, str) for a in actions)):
        raise ValueError("policy schema: skill allowed_actions invalid")


def _validate_startup(startup):
    """启动设置只接受白名单标量 + 来源标签；越权键 / 非法类型直接拒绝。

    返回 (safe, raw)：safe 仅供卡片渲染；raw 保留已校验条目供前置扫描，
    路径 / URL 条目不进入 safe。
    """
    if not isinstance(startup, dict):
        raise ValueError("startup schema: not an object")
    allowed = STARTUP_SAFE_KEYS | STARTUP_SUPPRESSED_KEYS
    if set(startup) - allowed:
        raise ValueError("startup schema: non-whitelist keys")
    safe, raw = {}, {}
    for key, entry in startup.items():
        if not isinstance(entry, dict) or set(entry) - {"value", "source"}:
            raise ValueError("startup schema: entry shape invalid")
        source = entry.get("source")
        if source not in SOURCE_LABELS:
            raise ValueError("startup schema: source label invalid")
        value = entry.get("value")
        if value is None or isinstance(value, (dict, list)):
            raise ValueError("startup schema: value must be a scalar")
        if key in STARTUP_INT_KEYS:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("startup schema: %s must be an integer" % key)
        elif key in STARTUP_BOOL_KEYS:
            if not isinstance(value, bool):
                raise ValueError("startup schema: %s must be bool" % key)
        elif key in STARTUP_ENUM:
            if not isinstance(value, str) or value not in STARTUP_ENUM[key]:
                raise ValueError("startup schema: %s invalid" % key)
        elif not isinstance(value, str):
            raise ValueError("startup schema: %s must be a string" % key)
        raw[key] = {"value": value, "source": source}
        if key in STARTUP_SAFE_KEYS:
            safe[key] = {"value": value, "source": source}
    return safe, raw


def load_safe_config():
    """经 project_config 权威 accessor 取白名单值；非法配置 / schema 不符直接抛错，不回落。"""
    sys.path.insert(0, str(BASE_DIR))
    import project_config as pc

    policy = pc.get_skill_execution_policy()
    if not isinstance(policy, dict):
        raise ValueError("policy schema: not an object")
    if set(policy) - POLICY_WHITELIST_KEYS:
        raise ValueError("policy schema: non-whitelist policy keys")
    state = policy.get("state")
    if state not in VALID_POLICY_STATES:
        raise ValueError("policy schema: invalid state")
    if "execution_supported" not in policy \
            or not isinstance(policy["execution_supported"], bool):
        raise ValueError("policy schema: execution_supported missing or non-bool")
    if "ai_execution_allowed" not in policy \
            or not isinstance(policy["ai_execution_allowed"], bool):
        raise ValueError("policy schema: ai_execution_allowed missing or non-bool")
    skills = policy.get("skills")
    if skills is not None and not isinstance(skills, list):
        raise ValueError("policy schema: skills must be list or null")
    for entry in skills or []:
        _validate_skill_entry(entry)
    # 口径一致性：仅 legacy 允许既有 AI 链路；其余状态必须 fail-closed 拒绝。
    if policy["ai_execution_allowed"] != (state == "legacy"):
        raise ValueError("policy schema: ai_execution_allowed / state mismatch")

    startup_safe, startup_raw = _validate_startup(pc.get_startup_settings())

    def _source_label(key):
        raw = pc.config_source(key)
        return SOURCE_LABELS.get(raw, raw)

    cfg = {
        "model": pc.get_ai_model(),
        "days": pc.get_alert_history_days(),
        "policy": policy,
        "skills": skills or [],
        "state": state,
        "reason": str(policy.get("reason", "")),
        "execution_supported": policy["execution_supported"],
        "ai_allowed": policy["ai_execution_allowed"],
        "startup": startup_safe,
        "startup_raw": startup_raw,
        "model_source": _source_label("ai_model"),
        "days_source": _source_label("alert_history_days"),
        "skills_source": _source_label("allowed_skills"),
    }
    return cfg


# ---------- 中央 builder 接入 ----------

def load_builder(cfg):
    """调用中央 builder 实际构建逻辑；返回 (status, payload)。

    预览入参全部为合成 / 白名单值：告警群 ID 固定传空（不读真实 oc_ ID），
    工单元信息固定传空 dict（不读真实工单）。
    """
    if not BUILDER_MODULE_PATH or not BUILDER_FUNCTION:
        return "pending", None
    path = Path(BUILDER_MODULE_PATH)
    if not path.is_absolute() or not path.exists():
        return "missing", BUILDER_MODULE_PATH
    try:
        spec = importlib.util.spec_from_file_location("preview_builder", path)
        if spec is None or spec.loader is None:
            return "missing", BUILDER_MODULE_PATH
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        func = getattr(module, BUILDER_FUNCTION)
        inputs = {
            "chat_text": SYNTHETIC_CHAT,
            "history_block": "",
            "alert_reference_chat_id": "",  # 预览永不注入真实告警群 ID
            "history_days": cfg["days"],
            "skill_policy": cfg["policy"],  # 三态策略由中央 accessor 产出，预览不自行推断
            "model": cfg["model"],
            "ticket": {},  # 预览永不注入真实工单
            "startup_settings": cfg["startup_raw"],  # 已校验标量；路径/URL 不进卡片，仅过前置扫描
        }
        # 入参前置扫描：真实 ID / 密钥字面量 / 联系方式命中即拒绝，不进入 builder、不写页面。
        input_hits = scan_sensitive("\n".join(_collect_strings(inputs, [])))
        if input_hits:
            return "error", "sensitive-input:" + ",".join(input_hits)
        sections = func(
            chat_text=inputs["chat_text"],
            history_block=inputs["history_block"],
            alert_reference_chat_id=inputs["alert_reference_chat_id"],
            history_days=inputs["history_days"],
            skill_policy=inputs["skill_policy"],
            model=inputs["model"],
            now=None,
            ticket=inputs["ticket"],
        )
        if not isinstance(sections, list):
            return "error", "builder 返回类型不是 list"
        return "ready", {"sections": sections,
                          "meta": {"builder_source": "%s :: %s" % (path.name, BUILDER_FUNCTION)}}
    except Exception as exc:  # noqa: BLE001 - 预览脚本只记异常类别
        return "error", type(exc).__name__


# ---------- 敏感扫描 ----------

def _collect_strings(obj, out):
    """递归收集 dict/list 内字符串；只用于纯文本扫描，不回显结构外的值。"""
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            _collect_strings(value, out)
    elif isinstance(obj, list):
        for value in obj:
            _collect_strings(value, out)
    return out


def scan_sensitive(text):
    """扫描敏感命中类别；返回类别名列表，不回显命中片段。"""
    return [label for label, pat in SECRET_PATTERNS if pat.search(text)]


def esc(value):
    return html_mod.escape(str(value), quote=True)


# ---------- 页面渲染 ----------

def _with_source(value_html, source):
    return '%s <span class="src">（来源：%s）</span>' % (value_html, esc(source))


def render_config_card(cfg):
    state = cfg["state"]
    model_value = esc(cfg["model"]) if cfg["model"] else "（未配置）"
    rows = [
        ("当前模型", _with_source(model_value, cfg["model_source"])),
        ("滚动窗口", _with_source("%d 天" % cfg["days"], cfg["days_source"])),
    ]

    if state == "legacy":
        skill_text = "未配置（legacy）：沿用旧执行路径；无强 skill / read-only 保障，不新增授权"
    elif state == "deny_all":
        skill_text = "拒绝全部（[]）：显式 deny-all；强渠道未就绪前整条 AI 链路 fail-closed"
    else:
        entries = []
        for s in cfg["skills"]:
            name = esc(s["name"])
            purpose = esc(s.get("purpose", "").strip() or "（未填写用途）")
            actions = "、".join(sorted(s.get("allowed_actions", []))) or "无"
            mode = esc(s.get("mode", "read_only"))
            entries.append("%s｜用途：%s｜动作：%s｜模式：%s"
                           % (name, purpose, actions, mode))
        skill_text = "申请开放：%s；未获强门禁支持，仅预览配置" % "；".join(entries)
    rows.append(("技能配置", _with_source(skill_text, cfg["skills_source"])))

    if cfg["execution_supported"]:
        rows.append(("强受控渠道", "已支持（read-only / allowlist 强限制）"))
    else:
        rows.append(("强受控渠道", "不支持：技能强受控执行不支持，清单仅作配置 / 预览与文字边界"))

    if cfg["ai_allowed"]:
        ai_text = "沿用旧执行路径（legacy）；旧路径无强隔离，当前未设置强清单，不新增技能授权"
    else:
        ai_text = "拒绝：强限制渠道未就绪，整条 AI 链路 fail-closed，仅预览配置"
    rows.append(("AI 执行放行", ai_text))

    body = "".join(
        '<div class="cfg-row"><span class="cfg-key">%s</span>'
        '<span class="cfg-val">%s</span></div>' % (k, v) for k, v in rows)
    return '<section class="card"><h2>当前安全配置值（白名单字段）</h2>%s</section>' % body


STARTUP_LABELS = [
    ("watch_interval", "巡检间隔", "秒"),
    ("browser_mode", "浏览器模式", ""),
    ("inference_health", "推理健康检查", ""),
    ("model_health_timeout", "模型健康超时", "秒"),
    ("login_wait", "登录等待", "秒"),
    ("dom_wait", "DOM 等待", "秒"),
    ("cdp_port", "CDP 端口", ""),
    ("workers", "并发工作线程", "个"),
    ("ai_timeout", "AI 超时", "秒"),
    ("notify_mode", "通知模式", ""),
    ("background", "后台运行", ""),
    ("ocr_lang", "OCR 语言", ""),
]


def render_startup_card(cfg):
    """只渲染非隐私标量；路径 / ID / 姓名 / open_id / secret 一律不在此卡出现。"""
    rows = []
    for key, label, unit in STARTUP_LABELS:
        entry = cfg["startup"].get(key)
        if not entry:
            continue
        value = entry["value"]
        if key in STARTUP_BOOL_KEYS:
            value_text = "开" if value else "关"
        elif unit:
            value_text = "%d %s" % (value, unit)
        else:
            value_text = str(value)
        rows.append((label, _with_source(esc(value_text),
                                         SOURCE_LABELS.get(entry["source"], entry["source"]))))
    body = "".join(
        '<div class="cfg-row"><span class="cfg-key">%s</span>'
        '<span class="cfg-val">%s</span></div>' % (k, v) for k, v in rows)
    return '<section class="card"><h2>启动设置（非隐私标量）</h2>%s</section>' % body


def render_sections(builder_payload):
    builder_sections = {}
    meta_note = ""
    if isinstance(builder_payload, dict):
        for item in builder_payload.get("sections") or []:
            if isinstance(item, dict) and item.get("id"):
                builder_sections[item["id"]] = item
        meta_note = (builder_payload.get("meta") or {}).get("note") or ""

    cards = []
    for sid, fallback_title in SECTION_SKELETON:
        item = builder_sections.get(sid)
        if item and item.get("body"):
            title_text = item.get("title") or fallback_title
            body_text = item["body"]
            badge = '<span class="badge badge-ready">来自 builder</span>'
        else:
            title_text = fallback_title
            body_text = FALLBACK_BODY
            badge = '<span class="badge badge-pending">builder 未产出</span>'
        cards.append(
            '<section class="card"><h2>%s %s</h2><div class="section-body">%s</div></section>'
            % (esc(title_text), badge, esc(body_text).replace("\n", "<br>")))
    if meta_note:
        cards.append('<p class="meta-note">%s</p>' % esc(meta_note))
    return "\n".join(cards)


def render_html(cfg, builder_status, builder_payload):
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    status_map = {
        "pending": "接口未配置",
        "missing": "builder 文件缺失",
        "error": "builder 调用异常：%s",
        "ready": "已接入中央 builder",
    }
    if builder_status == "error" and isinstance(builder_payload, str):
        status_label = esc(status_map[builder_status] % builder_payload)
    else:
        status_label = esc(status_map.get(builder_status, builder_status))

    builder_source = ""
    if isinstance(builder_payload, dict):
        builder_source = (builder_payload.get("meta") or {}).get("builder_source") or ""

    sections_html = render_sections(builder_payload)
    config_html = render_config_card(cfg)
    startup_html = render_startup_card(cfg)

    if cfg["ai_allowed"]:
        notice_policy = ("旧执行路径无强隔离；当前未设置强清单。本页仅做配置与结构核对，"
                         "不新增技能授权；技能强受控执行在强限制渠道就绪前不支持。")
    else:
        notice_policy = ("强限制渠道未就绪：整条 AI 链路 fail-closed 拒绝，"
                         "本页仅预览配置，不放行真实执行。")
    notice_html = (
        '<div class="notice">本页为只读结构预览：不提供在线编辑，不起本地服务器，不公开发布。'
        "{policy} 配置请仍在 JSON 中手工修改，修改后重新运行 "
        "<code>python3 generate_prompt_preview.py</code> 覆盖生成本页；手工改动不会保留。</div>"
    ).format(policy=esc(notice_policy))

    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<!-- {marker} -->
<title>Prompt 结构预览（本机只读）</title>
<style>
  :root {{
    --bg: #f4f5f7; --card: #ffffff; --border: #e2e5ea; --text: #1f2937;
    --muted: #6b7280; --accent: #0f766e; --accent-soft: #e6f4f1;
    --warn-bg: #fef3c7; --warn-fg: #b45309; --pending: #9ca3af;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px 16px 48px; background: var(--bg);
    color: var(--text); font: 15px/1.7 -apple-system, BlinkMacSystemFont,
    "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif; }}
  .wrap {{ max-width: 860px; margin: 0 auto; }}
  header.top {{ margin-bottom: 20px; }}
  h1 {{ font-size: 22px; margin: 0 0 8px; }}
  .sub {{ color: var(--muted); font-size: 14px; }}
  .meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 10px; margin: 16px 0; }}
  .meta-cell {{ background: var(--card); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px 14px; }}
  .meta-cell .k {{ color: var(--muted); font-size: 12px; margin-bottom: 2px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px 18px; margin: 14px 0; }}
  .card h2 {{ font-size: 16px; margin: 0 0 10px; display: flex; align-items: center;
    gap: 8px; flex-wrap: wrap; }}
  .section-body {{ color: #374151; white-space: normal; }}
  .badge {{ font-size: 12px; font-weight: 500; border-radius: 999px; padding: 2px 10px; }}
  .badge-pending {{ background: #f3f4f6; color: var(--pending); }}
  .badge-ready {{ background: var(--accent-soft); color: var(--accent); }}
  .cfg-row {{ display: flex; justify-content: space-between; gap: 16px;
    padding: 8px 0; border-top: 1px solid var(--border); }}
  .cfg-row:first-of-type {{ border-top: none; }}
  .cfg-key {{ color: var(--muted); }}
  .cfg-val {{ text-align: right; }}
  .src {{ color: var(--muted); font-size: 12px; }}
  .notice {{ background: var(--warn-bg); color: var(--warn-fg); border-radius: 10px;
    padding: 12px 16px; margin: 16px 0; font-size: 13px; }}
  footer {{ color: var(--muted); font-size: 12px; margin-top: 24px; line-height: 1.8; }}
  .meta-note {{ color: var(--muted); font-size: 13px; }}
  code {{ background: #f3f4f6; padding: 1px 5px; border-radius: 4px; }}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <h1>Prompt 结构预览（本机只读）</h1>
    <div class="sub">页面由脚本调用中央 builder 实际构建逻辑生成；prompt 正文与运行时同源，本页不预置第二份模板。</div>
  </header>

  <div class="meta-grid">
    <div class="meta-cell"><div class="k">生成时间</div><div>{now}</div></div>
    <div class="meta-cell"><div class="k">配置来源</div><div>仅显示来源标签（config.local.json / 环境变量 / 内置默认），不回显隐私字段值</div></div>
    <div class="meta-cell"><div class="k">builder 接口状态</div><div>{status}</div></div>
    <div class="meta-cell"><div class="k">构建入口</div><div>{builder_source}</div></div>
  </div>

  {config}

  {startup}

  {sections}

  {notice}

  <footer>
    <div>限制：页面内容由脚本从同一 prompt 构建逻辑与同一份配置生成；凭证、cookie、账号 ID、
    真实工单与聊天记录均已剔除，不写入本页或脚本日志。样例输入为合成占位，不代表真实工单。</div>
    <div>本文件仅保留本机，不提交公开 Git；预览不含外部 CDN / 网络资源。</div>
  </footer>
</div>
</body>
</html>
""".format(marker=GENERATOR_MARKER, now=esc(now), status=status_label,
           builder_source=esc(builder_source) or "（未接入）",
           config=config_html, startup=startup_html,
           sections=sections_html, notice=notice_html)


# ---------- 入口 ----------

def check_existing():
    if not OUTPUT_HTML.exists():
        print("[提示] 尚未生成 %s" % OUTPUT_HTML.name)
        return 1
    text = OUTPUT_HTML.read_text(encoding="utf-8")
    hits = scan_sensitive(text)
    if hits:
        print("[不通过] 命中敏感类别：%s（未回显原文）" % ", ".join(hits))
        return 3
    print("[通过] %s 未发现凭证 / 真实 ID / 联系方式类敏感信息。" % OUTPUT_HTML.name)
    return 0


def main():
    if "--check" in sys.argv:
        return check_existing()

    # 查重：已存在且不是本脚本生成的文件，一律不覆盖。
    if OUTPUT_HTML.exists():
        existing = OUTPUT_HTML.read_text(encoding="utf-8")
        if GENERATOR_MARKER not in existing:
            print("[中止] 已存在非本脚本生成的 %s，未覆盖；如确认要替换，请先备份该文件。"
                  % OUTPUT_HTML.name)
            return 2

    # 配置非法：fail-closed，不生成页面、不伪报当前值。
    try:
        cfg = load_safe_config()
    except ValueError as exc:
        print("[中止] 配置校验未通过（%s）；未生成页面。请先在 JSON 中修正，不回退默认值。"
              % type(exc).__name__)
        return 4

    builder_status, builder_payload = load_builder(cfg)
    if builder_status in ("missing", "error", "pending"):
        print("[中止] builder 状态：%s；未生成页面。" % builder_status)
        return 5

    html_text = render_html(cfg, builder_status, builder_payload)
    hits = scan_sensitive(html_text)
    if hits:
        print("[中止] 生成内容命中敏感类别：%s；未写出 HTML。" % ", ".join(hits))
        return 3

    OUTPUT_HTML.write_text(html_text, encoding="utf-8")
    print("[完成] 已生成 %s（builder：%s）" % (OUTPUT_HTML.name, builder_status))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
