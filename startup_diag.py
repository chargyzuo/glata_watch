"""启动前统一诊断：配置 / 依赖 / 本人身份 / doubao 模型 / 浏览器会话 DOM / 提醒前置 / 进程冲突。

设计原则：
- 只读优先：默认不发推理提示词、不 resume 会话、不写默认模型或身份、不改 420s 超时。
- 浏览器会话以真实 DOM 正文标记判定，不按 URL 是否含 login、也不按静态二维码定性。
- 已有健康 monitor 时普通入口明确「已运行/不重复启动」；`--diagnose` 才在运行期间
  做只读完整诊断，不停监控、不杀活跃 AI、不切换浏览器模式。
- 失败只给查证原因与可执行下一步；不自动改 ID、不升权限、不换身份、不删 state。

退出码：
    0  就绪 / 已在运行不重复启动
    1  本机配置或缺硬依赖（python / websocket / lark-cli 路径 / Chrome）
    2  本人 OAuth 身份或 Glata 会话可读失败（需本人 CLI 授权）
    3  doubao 登录或目标模型不可用（有界探测；未放大超时、未改默认模型）
    4  专用浏览器/CDP/profile 失效或会话 DOM 未登录
    5  提醒前置条件缺失（human / all）
    6  进程 / 端口 / profile 归属或模式冲突，拒绝自动切模式
    7  headed 人工登录有界等待超时；窗口保留，未启动 monitor
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import cdp_client
import project_config

ROOT = os.path.dirname(os.path.abspath(__file__))
ONCALL_DIR = os.path.join(ROOT, "oncall_chats")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_LARK = 2
EXIT_MODEL = 3
EXIT_BROWSER = 4
EXIT_NOTIFY = 5
EXIT_CONFLICT = 6
EXIT_RECOVERY_TIMEOUT = 7
EXIT_SKILL = 8

# 取值走中央 accessor：显式非空 env > 本机 JSON > 内置默认。
_STARTUP = project_config.get_startup_settings()
INFERENCE_HEALTH = _STARTUP["inference_health"]["value"]
MODEL_HEALTH_TIMEOUT = _STARTUP["model_health_timeout"]["value"]
LOGIN_WAIT = _STARTUP["login_wait"]["value"]
DOM_WAIT = _STARTUP["dom_wait"]["value"]
HOME_URL = _STARTUP["home_url"]["value"]

LOGIN_MARKERS = ("Log In With QR Code", "扫码登录", "Scan this QR code")
RECEPTION_MARKERS = ("Service Desk", "All Tickets", "AI Insights")
# 已登录工单详情页字段（不含接待页导航词）；命中至少 2 项才视为登录态，避免单个词误判。
DETAIL_MARKERS = ("工单编号", "标题", "状态", "处理人", "优先级")

# 默认模型常量唯一来源在 project_config；这里仅作向后兼容别名，实际目标取 get_ai_model()。
DEFAULT_MODEL = project_config.DEFAULT_AI_MODEL


class Check(object):
    """单项诊断结果。status: ok / warn / fail / skip / unknown。"""

    def __init__(self, name, status, detail="", exit_code=EXIT_OK, next_step="",
                 allow_recover=True):
        self.name = name
        self.status = status
        self.detail = detail
        self.exit_code = exit_code
        self.next_step = next_step
        # 仅令牌/登录态类失败允许委托本人 CLI 重授权；身份不一致、权限不足不可无脑重授权。
        self.allow_recover = allow_recover

    def as_dict(self):
        return {"name": self.name, "status": self.status, "detail": self.detail,
                "exit_code": self.exit_code, "next_step": self.next_step}


def _run(cmd, timeout=20, env=None):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


# ---------- 1. 本机配置 ----------

def check_config():
    try:
        project_config.check_config()
        return Check("本机配置", "ok", "格式通过；未输出个人值")
    except ValueError as exc:
        return Check("本机配置", "fail", str(exc), EXIT_CONFIG,
                     "修正 config.local.json 对应字段后重跑 python3 project_config.py --check；"
                     "不要填他人会话或替换占位值。")


SOURCE_BUSINESS_FIELDS = (
    "lark_cli_bin", "chat_id", "target_user_name", "target_user_id", "target_user_ids",
    "bot_app_id", "bot_app_secret", "notify_open_id", "notify_chat_id",
    "alert_reference_chat_id", "doubao_cli_bin", "ai_model",
    "alert_history_days", "allowed_skills",
)


def check_config_sources(cli_notify=False, cli_model=False):
    """列出字段来源标签：env / json / missing / default / cli；不回显任何值。"""
    labels = []
    env_fields = []
    for key in SOURCE_BUSINESS_FIELDS:
        source = project_config.config_source(key)
        if key == "ai_model" and cli_model:
            source = "cli"
        labels.append("%s=%s" % (key, source))
        if source == "env":
            env_fields.append(key)
    for key, item in _STARTUP.items():
        source = item["source"]
        if key == "notify_mode" and cli_notify:
            source = "cli"
        labels.append("%s=%s" % (key, source))
    if os.environ.get("GLATA_CONFIG_FILE"):
        labels.append("config_path=custom-override")
    next_step = ""
    if env_fields:
        next_step = "env 仅为兼容覆盖；唯一可编辑入口是 config.local.json。env 字段：%s" % ", ".join(env_fields)
    return Check("配置来源", "ok", "；".join(labels), next_step=next_step)


# ---------- 2. 关键依赖与 CLI 路径 ----------

def check_deps():
    problems = []

    if sys.version_info < (3, 9):
        problems.append("python3 版本 %s，需要 >= 3.9" % sys.version.split()[0])

    try:
        import websocket  # noqa: F401
    except Exception:
        problems.append("缺少 websocket-client")

    doubao = project_config.get_doubao_cli_bin() or shutil.which("doubao")
    if not doubao or not os.path.isfile(os.path.expanduser(doubao)):
        problems.append("doubao cli 不可用：优先在 config.local.json 配置 doubao_cli_bin；DOUBAO_CLI_BIN 仅兼容覆盖")

    if not os.path.isfile(cdp_client.CHROME_BIN):
        problems.append("Google Chrome 未找到：%s" % cdp_client.CHROME_BIN)

    try:
        import read_oncall_chat as core
        clis = core.find_lark_clis()
        if not clis:
            problems.append("未找到可执行的独立 lark-cli；请安装后在 config.local.json 固定 lark_cli_bin")
    except RuntimeError as exc:
        problems.append(str(exc))
    except Exception as exc:  # 配置/解析异常归到依赖层
        problems.append("lark-cli 探测异常：%s" % exc)

    optional = []
    swiftc = shutil.which("swiftc")
    if not swiftc:
        optional.append("swiftc 未安装（OCR 可选，需 Xcode CLT）")
    vision = os.path.join(ROOT, "bin", "vision_ocr")
    if not (os.path.exists(vision) and os.access(vision, os.X_OK)):
        optional.append("bin/vision_ocr 未编译（可选）")

    if problems:
        return Check("关键依赖", "fail", "；".join(problems), EXIT_CONFIG,
                     "补齐上述依赖/CLI 路径后重新诊断；固定路径不要写成命令片段。")
    detail = "python %s / websocket / doubao / Chrome / lark-cli 路径均就位" % sys.version.split()[0]
    if optional:
        detail += "；可选项：" + "、".join(optional)
    return Check("关键依赖", "ok", detail)


# ---------- 3. 本人 OAuth 身份与 Glata 卡片可读 ----------

def check_lark_identity():
    import read_oncall_chat as core
    try:
        runner = core.LarkRunner()
        data = runner.call(["contact", "+search-user", "--user-ids", "me", "--format", "json"])
        users = (data.get("data") or {}).get("users") or []
        if len(users) != 1:
            return Check("本人身份", "fail", "本人查询未返回唯一用户", EXIT_LARK,
                         "用固定独立 CLI 完成本人 OAuth 授权后重跑诊断；不要换机器人身份。")
        me = users[0]
        if (me.get("open_id") != project_config.get_setting("target_user_id")
                or (me.get("localized_name") or "").strip()
                != project_config.get_setting("target_user_name").strip()):
            return Check("本人身份", "fail", "CLI 登录用户与本机本人配置不一致", EXIT_LARK,
                         "用同一份 CLI 查询本人，核对 config.local.json 的 target_user_id / 姓名；不自动改 ID。",
                         allow_recover=False)
        msg_data = runner.call(["im", "+chat-messages-list", "--chat-id", core.CHAT_ID,
                     "--page-size", "1", "--no-reactions", "--format", "json"])
        messages = (msg_data.get("data") or {}).get("messages")
        if not isinstance(messages, list):
            raise RuntimeError("Glata 读取响应缺少 messages")
        return Check("本人身份与 Glata 可读", "ok", "本人身份一致，Glata 会话消息可读（未输出个人值）")
    except core.LarkAuthError as exc:
        return Check("本人身份", "fail", exc.reason, EXIT_LARK,
                     "在本机终端用固定独立 CLI 完成本人 OAuth；网页 Chrome 登录不能替代 CLI 授权。")
    except RuntimeError as exc:
        return Check("本人身份/Glata 可读", "fail", str(exc)[:200], EXIT_LARK,
                     "核对本人授权与 Glata 会话读取权限；不删去重 state、不换身份。",
                     allow_recover=False)


# ---------- 4. doubao 登录 / 目录 / 推理健康（分层，不污染会话） ----------

def _doubao_bin():
    return project_config.get_doubao_cli_bin() or shutil.which("doubao") or "doubao"


def _last_ai_failures():
    """读取本地最近一次 AI 失败时间与原因；只读，不改 state。"""
    records = []
    sess_path = os.path.join(ONCALL_DIR, ".ai_sessions.json")
    timed = {}
    try:
        with open(sess_path, encoding="utf-8") as f:
            sess = json.load(f)
        for key, val in sess.items():
            if isinstance(val, dict) and val.get("timed_out_at"):
                timed[key] = float(val["timed_out_at"])
    except (OSError, ValueError):
        pass

    state_path = os.path.join(ONCALL_DIR, ".watch_state.json")
    status_by_key = {}
    try:
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        for key, val in (state.get("tasks") or {}).items():
            status_by_key[key] = val.get("status")
    except (OSError, ValueError):
        pass

    for key, ts in timed.items():
        records.append((ts, key, status_by_key.get(key) or "超时记录"))

    records.sort(reverse=True)
    out = []
    for ts, key, status in records[:3]:
        out.append("%s %s（本地记录；原因以 AI 日志 [error] 为准）"
                   % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), status))
    return out

def _inference_probe(model, timeout):
    """可选隔离推理探测：临时 -C 目录、不 resume、不写默认模型；返回 (ok, detail)。"""
    tmp = tempfile.mkdtemp(prefix="glata-model-health-")
    try:
        cmd = [_doubao_bin(), "-C", tmp, "-p", "reply with the single word: ok",
               "--model", model, "--output-format", "text"]
        r = _run(cmd, timeout=timeout)
        if r.returncode != 0:
            return False, "隔离推理调用 exit=%d: %s" % (r.returncode, (r.stderr or r.stdout)[:160])
        if not (r.stdout or "").strip():
            return False, "隔离推理调用无返回内容"
        return True, "隔离临时目录推理调用在 %ds 内有返回" % timeout
    except subprocess.TimeoutExpired:
        return False, "隔离推理调用 %ds 超时（不代表目录不可用）" % timeout
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_skill_policy():
    """技能执行策略预检：必须在 doubao CLI 模型/登录探测之前判定。

    legacy（未配置）保留既有旧 AI，但不新增授权、也不声明隔离保障；
    deny_all / requested 因运行时无强门禁，整条 AI 链路 fail-closed 拒绝，
    预检非零退出，next action 仅配置 / 预览，不发起 CLI 探测。
    """
    try:
        policy = project_config.get_skill_execution_policy()
    except ValueError as exc:
        return Check("技能策略", "fail", str(exc), EXIT_CONFIG,
                     "修正 allowed_skills 配置；不静默回退到放行。")
    if policy.get("ai_execution_allowed"):
        return Check("技能策略", "warn",
                     "state=legacy：既有旧 AI 可运行；未新增技能授权，也不承诺工具/网络隔离。",
                     EXIT_OK, "legacy 不代表强门禁；如需技能清单，仅可查看配置/预览。")
    return Check("技能策略", "fail",
                 "state=%s：运行时无强门禁，整条 AI 链路 fail-closed 拒绝。%s"
                 % (policy["state"], policy["reason"]),
                 EXIT_SKILL, "仅可查看配置 / 提示词预览；不启动监控、不发起 doubao 调用。")


def check_doubao_model():
    binpath = _doubao_bin()
    if not os.path.isfile(os.path.expanduser(binpath)):
        return Check("doubao cli", "fail", "找不到 doubao cli：%s" % binpath, EXIT_MODEL,
                     "安装 doubao 客户端，或在 config.local.json 填 doubao_cli_bin；DOUBAO_CLI_BIN 仅兼容 env 覆盖。")

    try:
        target_model = project_config.get_ai_model()
    except ValueError as exc:
        return Check("模型配置", "fail", str(exc), EXIT_MODEL,
                     "修正 ai_model 配置，或删除该项使用内置默认模型；不静默回退。")

    # L1 登录态（只读）
    try:
        r = _run([binpath, "auth", "status", "--verify"], timeout=MODEL_HEALTH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return Check("doubao 登录", "fail", "auth status %ds 超时" % MODEL_HEALTH_TIMEOUT,
                     EXIT_MODEL, "检查 doubao 账号登录状态；不自动登出或换身份。")
    if r.returncode != 0 or not (r.stdout or "").strip():
        return Check("doubao 登录", "fail", "账号未通过验证或登录态输出为空（exit=%d）" % r.returncode,
                     EXIT_MODEL, "在本机完成 doubao 登录；目录可用不等于推理服务可用。")

    # L2 模型目录（只读，不接受 --model 写入）
    try:
        r = _run([binpath, "model", "list", "--output-format", "text"],
                 timeout=MODEL_HEALTH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return Check("模型目录", "fail", "model list %ds 超时" % MODEL_HEALTH_TIMEOUT,
                     EXIT_MODEL, "模型目录请求超时；稍后重试，不放大 AI 任务 420s 超时。")
    catalog = (r.stdout or "").strip()
    if r.returncode != 0:
        return Check("模型目录", "fail", "model list 退出码 %d" % r.returncode,
                     EXIT_MODEL, "模型目录请求失败；稍后重试，不放大 AI 任务 420s 超时。")
    if not catalog:
        return Check("模型目录", "fail", "model list 输出为空，无法确认目标模型",
                     EXIT_MODEL, "核对 doubao 客户端与模型目录；空目录不能视为模型可用。")
    if target_model not in catalog:
        return Check("模型目录", "fail", "目标模型 %s 不在可用列表" % target_model,
                     EXIT_MODEL, "核对模型名称；目录与推理服务是两层，需分别确认。")

    failures = _last_ai_failures()
    if INFERENCE_HEALTH:
        ok, detail = _inference_probe(target_model, MODEL_HEALTH_TIMEOUT)
        if ok:
            status, code = "ok", EXIT_OK
        else:
            status, code = "fail", EXIT_MODEL
        detail = "登录与目录通过；" + detail
        if failures:
            detail += "；最近本地失败：" + "；".join(failures)
        return Check("doubao 推理健康", status, detail, code,
                     "推理探测失败不等于目录不可用；按 AI 日志排查上游/网络，不改 420s。")

    detail = ("登录与模型目录通过；推理健康本轮未探测（默认不发提示词，避免污染项目会话）。"
               "AI 单次超时仍可能在运行期出现，诊断有界、不放大 420s。")
    if failures:
        detail += " 最近本地 AI 失败：" + "；".join(failures)
    return Check("doubao 登录/目录", "warn", detail, EXIT_OK,
                 "如需真实推理探测，显式设置 GLATA_INFERENCE_HEALTH=1 后重跑 --diagnose。")


# ---------- 5. 专用 Chrome / CDP / profile 与 Glata 会话 DOM ----------

def _ps_browser_lines():
    try:
        r = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True)
        return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    except Exception:
        return []


def _page_dom(page):
    """读取单个标签页标题与正文；异常返回 (None, "")，不抛断整体探查。"""
    try:
        conn = cdp_client._Conn(page["webSocketDebuggerUrl"])
        try:
            conn.call("Page.enable")
            title = conn.ev("document.title") or ""
            body = conn.ev("document.body ? document.body.innerText : ''") or ""
        finally:
            conn.close()
        return title, body
    except Exception:
        return None, ""


def _classify_body(body):
    if any(m in body for m in LOGIN_MARKERS):
        return "login"
    if any(m in body for m in RECEPTION_MARKERS):
        return "reception"
    if sum(m in body for m in DETAIL_MARKERS) >= 2:
        return "detail"
    return "unknown"


def _inspect_pages():
    """遍历全部标签页正文，不按 URL 过滤 accounts 登录页。

    返回 (state, title, body)；state ∈ reception / detail / login / unknown / empty / none。
    """
    pages = cdp_client._pages()
    state, title, body = "none", "", ""
    for page in pages:
        t, b = _page_dom(page)
        if not b:
            state = "empty"
            continue
        cls = _classify_body(b)
        if cls == "login":
            return "login", t, b
        if cls == "reception":
            return "reception", t, b
        if cls == "detail":
            return "detail", t, b
        state, title, body = "unknown", t, b
    return state, title, body


def _wait_session(deadline, consecutive=2):
    """有界轮询稳态 DOM。

    reception 需至少 ``consecutive`` 次连续一致才判定就绪；login/unknown/empty/none
    不首读即判稳态，只在有界窗口内继续等账户授权中间态，超时返回最后一次状态。
    返回 reception / login / unknown / empty / none。
    """
    streak = 0
    last = "none"
    while time.monotonic() < deadline:
        try:
            state, _, _ = _inspect_pages()
        except Exception:
            state = "none"
        if state == last:
            streak += 1
        else:
            last, streak = state, 1
        if state == "reception" and streak >= consecutive:
            return "reception"
        time.sleep(1)
    return last


def _dedicated_matched():
    for line in _ps_browser_lines():
        fields = line.split(None, 1)
        if len(fields) == 2 and fields[0].isdigit() \
                and cdp_client._matches_browser_command(fields[1]):
            return True
    return False


def _navigation_safe(allow_open):
    """是否允许预检导航开页：调用方允许，且无活跃 AI（monitor 已在上游短路，不抢浏览器）。"""
    if not allow_open:
        return False
    proc = existing_process()
    return not proc["ai_jobs"]


def check_browser_session(allow_open=False, diagnose=False):
    if not cdp_client.is_alive():
        if allow_open:
            # 预检安全路径：同专用 profile 拉起后台浏览器；diagnose 只读不拉起、不导航。
            if not cdp_client.ensure_chrome(mode="headless"):
                return Check("专用浏览器", "fail", "CDP %s 无响应且同 profile 拉起失败" % cdp_client.CDP_PORT,
                             EXIT_BROWSER, "检查 Chrome 路径与专用 profile；保留 profile 数据后重试。")
        else:
            return Check("专用浏览器", "fail", "CDP %s 无响应（浏览器未运行）" % cdp_client.CDP_PORT,
                         EXIT_BROWSER, "预检可同 profile 拉起后台窗口；diagnose 只读不启动浏览器。")

    # 归属校验：端口必须绑定本专用 profile，避免把别的 Chrome 实例当专用浏览器。
    if not _dedicated_matched():
        return Check("浏览器 profile 归属", "fail",
                     "CDP 在线但进程未匹配专用端口/profile；归属未知，拒绝自动切换模式",
                     EXIT_CONFLICT, "确认 %s 端口对应的 --user-data-dir=%s；不要复用其他 Chrome profile。"
                     % (cdp_client.CDP_PORT, cdp_client.PROFILE_DIR))

    try:
        state, title, body = _inspect_pages()
    except Exception as exc:
        return Check("CDP 页面枚举", "fail", "读取 CDP targets 失败：%s" % exc, EXIT_BROWSER,
                     "重试诊断；持续失败则检查专用 Chrome 是否损坏后重启同 profile 实例。")

    if state in ("reception", "detail"):
        mode = cdp_client.running_browser_mode()
        label = "接待页" if state == "reception" else "工单详情页"
        return Check("Glata 会话 DOM", "ok",
                     "%s已渲染（标题 %s，模式 %s）；会话可读，未按 URL 定性" % (label, title, mode))

    if state == "login":
        return Check("Glata 会话 DOM", "fail", "页面为飞书扫码登录态（DOM 正文判定，非 URL 推断）",
                     EXIT_BROWSER, "同专用 profile 起 headed 窗口本人扫码/SSO；回跳接待页后再回后台 headless 复检。")

    # 已加载但字段未识别 / 空白 / 无标签页：diagnose 只读不导航；存在活跃 AI 也不开新页。
    safe = _navigation_safe(allow_open)
    if diagnose:
        if state == "unknown":
            return Check("Glata 会话 DOM", "unknown",
                         "页面已加载但正文既非扫码、接待也非详情字段：%s" % body[:120],
                         EXIT_BROWSER, "打开工单详情页确认真实字段；字段未就绪按加载/解析失败重试，不当作无会话。")
        label = "空白标签页" if state == "empty" else "无 Glata 标签页"
        return Check("Glata 会话 DOM", "unknown",
                     "只读诊断未导航；当前%s，不能判定会话就绪" % label,
                     EXIT_BROWSER, "预检（非 diagnose、无活跃 AI）会同专用 profile 打开 Glata 首页做有界 DOM 探查。")

    if not safe:
        if state == "unknown":
            return Check("Glata 会话 DOM", "unknown",
                         "存在活跃 AI，未新开导航；页面字段未识别：%s" % body[:120],
                         EXIT_BROWSER, "待活跃 AI 结束后，预检可同专用 profile 打开首页探查。")
        label = "空白标签页" if state == "empty" else "无 Glata 标签页"
        return Check("Glata 会话 DOM", "fail",
                     "存在活跃 AI，禁止新开导航；当前%s，未打开首页" % label,
                     EXIT_BROWSER, "待活跃 AI 结束后，预检可同专用 profile 打开首页探查。")

    # 预检安全路径：同 profile 打开首页，有界等待连续稳态 DOM；无 tab/空白/未识别页不等于就绪。
    if not cdp_client._open_page(HOME_URL):
        return Check("Glata 会话 DOM", "fail", "打开 Glata 首页失败", EXIT_BROWSER,
                     "保留 profile 数据，检查 CDP 与网络后重试；不复制其他 profile 凭证。")
    state = _wait_session(time.monotonic() + DOM_WAIT)
    if state in ("reception", "detail"):
        return Check("Glata 会话 DOM", "ok", "首页已打开并连续渲染已登录页面；会话可读")
    if state == "login":
        return Check("Glata 会话 DOM", "fail", "首页打开后仍为扫码登录态", EXIT_BROWSER,
                     "同专用 profile 起 headed 窗口本人扫码/SSO；回跳接待页后再回后台 headless 复检。")
    if state == "unknown":
        return Check("Glata 会话 DOM", "unknown",
                     "首页有界等待后正文仍未识别为已登录字段：%s" % body[:120],
                     EXIT_BROWSER, "打开工单详情页确认真实字段；字段未就绪按加载/解析失败重试。")
    return Check("Glata 会话 DOM", "fail",
                 "有界等待 %ds 内未连续渲染已登录页面（state=%s）" % (DOM_WAIT, state), EXIT_BROWSER,
                 "字段未就绪按加载/解析失败重试；不要把无标签页或空白页当成已登录。")


# ---------- 6. 可选提醒前置 ----------

def check_notify(mode):
    if mode == "off":
        return Check("提醒前置", "skip", "notify-mode off：不实例化提醒管理器；不影响正常 AI 分析落盘")
    try:
        import ticket_notify
        import read_oncall_chat as core
        ticket_notify.create_manager(mode, core, lambda *_: None)
        return Check("提醒前置", "ok", "提醒模式 %s 配置校验通过" % mode)
    except ticket_notify.NotifyError as exc:
        return Check("提醒前置", "fail", str(exc)[:200], EXIT_NOTIFY,
                     "核对提醒机器人/通知会话配置；不需要提醒时用默认 off 启动。")
    except Exception as exc:
        return Check("提醒前置", "fail", "提醒管理器初始化异常：%s" % exc, EXIT_NOTIFY,
                     "排查 ticket_notify 配置；off 模式可跳过此项。")


# ---------- 7. 已有进程 / 冲突 ----------

def existing_process():
    """只读扫描；返回 monitor / 活跃 AI / 浏览器归属信息，不杀任何进程。

    browser_lines 保留全部疑似浏览器进程（含端口/profile 不匹配者），归属判定交给
    _conflict_check 与 check_browser_session，避免预过滤把错误 profile 分支变成死代码。
    """
    monitor, ai_jobs, browser_lines = [], [], []
    for line in _ps_browser_lines():
        fields = line.split(None, 1)
        if len(fields) != 2 or not fields[0].isdigit():
            continue
        cmd = fields[1]
        if "watch_and_run.py" in cmd:
            monitor.append({"pid": int(fields[0]), "cmd": cmd})
        elif "oncall_ai_summary.py" in cmd:
            ai_jobs.append({"pid": int(fields[0]), "cmd": cmd})
        elif ("--type=" not in cmd
              and ("chrome" in cmd.lower() or "--remote-debugging-port" in cmd)):
            browser_lines.append({"pid": int(fields[0]), "cmd": cmd})
    return {"monitor": monitor, "ai_jobs": ai_jobs, "browser_lines": browser_lines}


def _watch_pid_valid():
    pid_file = os.path.join(ROOT, ".watch.pid")
    try:
        with open(pid_file) as f:
            pid = f.read().strip()
        if not pid.isdigit():
            return None
        cmd = subprocess.run(["ps", "-p", pid, "-o", "command="],
                             capture_output=True, text=True).stdout
        return int(pid) if "watch_and_run.py" in cmd else None
    except OSError:
        return None


# ---------- 汇总编排 ----------

def run_preflight(notify_mode="off", interactive=False, diagnose=False, recover=False,
                  cli_notify=False, cli_model=False):
    checks = []

    cfg = check_config()
    checks.append(cfg)
    if cfg.exit_code != EXIT_OK:
        return cfg.exit_code, checks

    checks.append(check_config_sources(cli_notify=cli_notify, cli_model=cli_model))

    deps = check_deps()
    checks.append(deps)
    if deps.exit_code != EXIT_OK:
        return deps.exit_code, checks

    lark = check_lark_identity()
    checks.append(lark)
    if lark.exit_code != EXIT_OK:
        return lark.exit_code, checks

    skill = check_skill_policy()
    checks.append(skill)
    if skill.exit_code != EXIT_OK:
        return skill.exit_code, checks

    model = check_doubao_model()
    checks.append(model)
    if model.exit_code != EXIT_OK:
        return model.exit_code, checks

    proc = existing_process()
    if proc["monitor"] and not diagnose:
        pid = _watch_pid_valid()
        checks.append(Check("已有监控", "ok",
                            "检测到 watch_and_run 已运行（pid %s）；不重复启动，不停浏览器/AI"
                            % (pid or proc["monitor"][0]["pid"])))
        return EXIT_OK, checks

    # 活跃 AI 只保留记录，不中断；模式/归属冲突在此拒绝自动切换。
    conflict = _conflict_check(proc)
    if conflict:
        checks.append(conflict)
        if conflict.exit_code != EXIT_OK:
            return conflict.exit_code, checks

    # 活跃 AI 存在时禁止新开导航（保留旧标签只读判定）；monitor 已在上面短路。
    allow_open = not diagnose and not proc["ai_jobs"]
    browser = check_browser_session(allow_open=allow_open, diagnose=diagnose)
    checks.append(browser)
    if browser.exit_code != EXIT_OK:
        if diagnose or not interactive or not recover:
            return browser.exit_code, checks
        rc = recover_headed_login()
        if rc != EXIT_OK:
            checks.append(Check("headed 恢复", "fail",
                                "登录未在 %ds 有界等待内完成，未启动 monitor" % LOGIN_WAIT,
                                rc, "完成扫码/SSO 后重跑 bash start.sh；不复制其他 profile 凭证。"))
            return rc, checks
        # 回切 headless 后的真实开页 DOM 复检已在 recover_headed_login 内完成；这里继续提醒门禁。

    notify = check_notify(notify_mode)
    checks.append(notify)
    if notify.exit_code != EXIT_OK:
        return notify.exit_code, checks

    return EXIT_OK, checks


def _conflict_check(proc):
    # 占用本专用端口、但 profile 不属于专用实例的浏览器：拒绝自动切模式。
    our_port = "--remote-debugging-port=%d" % cdp_client.CDP_PORT
    for b in proc["browser_lines"]:
        cmd = b["cmd"]
        if our_port in cmd and not cdp_client._matches_browser_command(cmd):
            return Check("浏览器归属冲突", "fail",
                         "端口 %d 存在归属未知的浏览器进程（pid %s）" % (cdp_client.CDP_PORT, b["pid"]),
                         EXIT_CONFLICT,
                         "确认该进程的 --user-data-dir；不要把其他 profile 的登录态复制到专用 profile。")
    if proc["ai_jobs"]:
        return Check("活跃 AI 任务", "warn",
                     "检测到 %d 个活跃 oncall_ai_summary 子进程；予以保留，不中断、不回放旧单"
                     % len(proc["ai_jobs"]), EXIT_OK)
    return None


def recover_headed_login(wait=LOGIN_WAIT):
    """仅交互 TTY 调用：同专用 profile 起 headed，有界等待实际回跳接待页，再回 headless 复检。

    - 已有 monitor 或活跃 AI 时拒绝切换浏览器模式，返回冲突码，不杀任何业务进程。
    - 归属核验通过后才停止专用 headless 实例；归属未知不动。
    - 回切 headless 后必须真实打开首页并调用 check_browser_session 复检，无 tab 不算通过。
    超时不杀业务 state；返回退出码。
    """
    if not sys.stdin.isatty():
        return EXIT_BROWSER

    proc = existing_process()
    if proc["monitor"] or proc["ai_jobs"]:
        return EXIT_CONFLICT

    # 归属核验：当前在线浏览器必须属于专用 profile，否则不停止、不切换。
    if cdp_client.is_alive() and not _dedicated_matched():
        return EXIT_CONFLICT

    if cdp_client.is_alive():
        if not cdp_client.stop_browser():
            return EXIT_CONFLICT

    os.environ["GLATA_BROWSER_MODE"] = "headed"
    if not cdp_client.ensure_chrome(mode="headed"):
        return EXIT_BROWSER
    cdp_client._open_page(HOME_URL)
    print("[恢复] 已在专用 profile 打开 headed 窗口；请在窗口内本人扫码/SSO，本进程有界等待回跳接待页。",
          flush=True)

    deadline = time.monotonic() + wait
    rendered = False
    while time.monotonic() < deadline:
        time.sleep(min(5, max(0, deadline - time.monotonic())))
        if _session_rendered():
            rendered = True
            break

    if not rendered:
        return EXIT_RECOVERY_TIMEOUT

    # 回 headless：停专用 headed 实例，同 profile 重启后台浏览器，真实开页复检。
    cdp_client.stop_browser()
    os.environ["GLATA_BROWSER_MODE"] = "headless"
    if not cdp_client.ensure_chrome(mode="headless"):
        return EXIT_BROWSER
    cdp_client._open_page(HOME_URL)
    recheck = check_browser_session(allow_open=True)
    return EXIT_OK if recheck.exit_code == EXIT_OK else EXIT_BROWSER


def _session_rendered():
    """seam：当前专用 profile 是否已渲染已登录页面（忽略 URL，按正文 DOM 判定）。"""
    try:
        state, _, _ = _inspect_pages()
        return state in ("reception", "detail")
    except Exception:
        return False


def _print_report(checks, code):
    for c in checks:
        mark = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]",
                "skip": "[SKIP]", "unknown": "[????]"}.get(c.status, "[????]")
        line = "%s %-22s %s" % (mark, c.name, c.detail)
        print(line)
        if c.next_step:
            print("       下一步：%s" % c.next_step)
    print("-" * 64)
    print("诊断结论退出码：%d" % code)


def main(argv=None):
    ap = argparse.ArgumentParser(description="启动前统一诊断；--diagnose 只读，不干预活跃实例")
    ap.add_argument("--preflight", action="store_true", help="启动前预检（供 start.sh 调用）")
    ap.add_argument("--diagnose", action="store_true", help="只读完整诊断；已有 monitor 也不短路、不启动 monitor")
    ap.add_argument("--auth-on-failure", action="store_true", help="预检身份失败时委托既有本人授权流程")
    ap.add_argument("--recover-on-login", action="store_true",
                    help="浏览器会话失效时，仅交互 TTY 下同 profile 起 headed 有界等待回跳，成功后回 headless 复检")
    ap.add_argument("--notify-mode", choices=("off", "human", "all"), default=None)
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = ap.parse_args(argv)

    cli_notify = "--notify-mode" in (argv or sys.argv)
    cli_model = "--model" in (argv or sys.argv)
    if args.notify_mode is None:
        args.notify_mode = project_config.get_notify_mode()
    interactive = sys.stdin.isatty()
    code, checks = run_preflight(args.notify_mode, interactive=interactive,
                                  diagnose=args.diagnose, recover=args.recover_on_login,
                                  cli_notify=cli_notify, cli_model=cli_model)

    if args.json:
        print(json.dumps({"exit_code": code, "checks": [c.as_dict() for c in checks]},
                         ensure_ascii=False, indent=2))
    else:
        _print_report(checks, code)

    # 身份失败且显式要求授权恢复时，才委托既有 CLI 授权流程。
    # 非交互后台不发起登录：recover_user_auth 内部独立 TTY 守卫，非 TTY 直接退 4。
    # 身份不一致 / 权限不足等非令牌问题标记 allow_recover=False，不无脑重授权。
    lark_check = next((c for c in checks if c.exit_code == EXIT_LARK), None)
    recoverable = getattr(lark_check, "allow_recover", True)
    if code == EXIT_LARK and args.auth_on_failure and not args.diagnose and recoverable:
        import deploy_check
        import read_oncall_chat as core
        try:
            fake = core.LarkAuthError()
            recovered = deploy_check.recover_user_auth(fake)
        except Exception as exc:  # 授权未完成不伪装成功
            print("[错误] 本机授权未完成：%s；未启动监控。" % exc)
            return EXIT_LARK
        if recovered != EXIT_OK:
            return recovered
        # 授权成功后重新跑全部门禁（模型/浏览器/提醒），有界一次；不再递归 OAuth。
        # Glata 浏览器恢复沿用入口原始 recover 标志，本次重跑不再次触发 OAuth 授权。
        code, checks = run_preflight(args.notify_mode, interactive=interactive,
                                      diagnose=False, recover=args.recover_on_login,
                                      cli_notify=cli_notify, cli_model=cli_model)
        if args.json:
            print(json.dumps({"exit_code": code, "checks": [c.as_dict() for c in checks]},
                             ensure_ascii=False, indent=2))
        else:
            _print_report(checks, code)
    return code


if __name__ == "__main__":
    sys.exit(main())
