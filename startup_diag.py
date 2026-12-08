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
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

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
                     "--page-size", "50", "--no-reactions", "--format", "json"])
        messages = (msg_data.get("data") or {}).get("messages")
        if not isinstance(messages, list):
            raise RuntimeError("Glata 读取响应缺少 messages")
        result = Check("本人身份与 Glata 可读", "ok", "本人身份一致，Glata 会话消息可读（未输出个人值）")
        # 复用同一次只读请求；只提取本人业务卡片中的数字编号，绝不直接导航消息里的 URL。
        for msg in messages:
            if not isinstance(msg, dict) or not msg.get('content') or msg.get('deleted') or not core.is_target_card(msg):
                continue
            no = core.parse_card(msg['content'], msg.get('mentions')).get('ticket_no') or ''
            if re.fullmatch(r'[0-9]{1,20}', no):
                result.ticket_probe = cdp_client.DETAIL_URL % no
                break
        return result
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
    """只读模式：先检查确属 Glata 的登录/授权页，不能被旧接待页遮住。"""
    pages = cdp_client._pages()
    relevant = [p for p in pages if cdp_client.glata_auth_redirect(p.get('url', ''))]
    relevant += [p for p in pages if cdp_client._origin(p.get('url'))[0] == cdp_client.GLATA_HOST]
    best = ('none', '', '')
    for page in relevant:
        url = page.get('url', '')
        title, body = _page_dom(page)
        auth = cdp_client.auth_screen(url, title, body)
        if auth:
            return auth, '', ''
        if cdp_client._origin(url)[0] != cdp_client.GLATA_HOST:
            if body:
                return 'unknown', '', ''
            continue
        state = _classify_body(body) if body else 'empty'
        if state == 'login':
            return state, '', ''
        if best[0] not in ('detail', 'reception'):
            best = (state, '', '')
    return best


_RECEPTION_URL = 'https://glata.bytedance.com/ens/engineer/reception'
_DETAIL_PATH = re.compile(r'/ens/engineer/serviceTicket/detail/([0-9]{1,20})/?$')


def _probe_url(ticket_url):
    """只使用本应用的规范业务入口；不保留 state/token，也不重放短期授权链接。"""
    host, path = cdp_client._origin(ticket_url)
    detail = _DETAIL_PATH.fullmatch(path)
    if host == cdp_client.GLATA_HOST and detail:
        return cdp_client.DETAIL_URL % detail[1]
    return _RECEPTION_URL


def _consent_ticket(url):
    """只读提取官方回调中的数字工单号；后续新开固定详情入口，不使用原授权参数。"""
    if not cdp_client.glata_auth_redirect(url):
        return None
    query = parse_qs(urlsplit(url).query)
    try:
        target = _probe_url(json.loads(query.get('state', ['{}'])[0]).get('ru'))
        if target != _RECEPTION_URL:
            return target
    except (ValueError, AttributeError, TypeError):
        pass
    for callback in query.get('redirect_uri', []):
        # 只可能逐层缩短，且 glata_auth_redirect 验证了这条官方回调链。
        target = _consent_ticket(callback)
        if target:
            return target
    return None


def _probe_state(page, target, timeout=3):
    """从刚创建的同一 target 原子读取 URL 与 DOM，绝不改用其他标签页。"""
    conn = cdp_client._Conn(page['webSocketDebuggerUrl'], timeout=timeout)
    try:
        snap = conn.ev('''(() => ({url:location.href,title:document.title,
            body:document.body?.innerText || '',
            fields:[...document.querySelectorAll('.ticket-basic-info-content > *')]
                .filter(r=>r.children.length===2).map(r=>[r.children[0].innerText.trim(),r.children[1].innerText.trim()])
        }))()''')
    finally:
        conn.close()
    if not isinstance(snap, dict):
        return 'unknown'
    url, body = snap.get('url') or '', snap.get('body') or ''
    auth = cdp_client.auth_screen(url, snap.get('title'), body)
    if auth:  # 这是从固定 Glata 入口新开的同一标签，不依赖可变 redirect_uri 形式。
        return auth
    host, path = cdp_client._origin(url)
    if host != cdp_client.GLATA_HOST or not body.strip():
        return 'unknown'
    _, expected = cdp_client._origin(target)
    detail = _DETAIL_PATH.fullmatch(expected)
    if detail:
        if path.rstrip('/') != expected.rstrip('/'):
            return 'unknown'
        fields = {k.strip().casefold():v.strip() for k,v in snap.get('fields', []) if v.strip()}
        ident = next((fields[k] for k in ('工单编号','ticket id','ticket number','ticket no.','ticket no','ticket #') if k in fields), '')
        form = fields.get('表单类型') or fields.get('form type')
        # 不以导航菜单或正文偶然提及单号认定详情就绪；没有值班号也可以验证网页授权。
        return 'detail' if ident.upper() == 'IT-' + detail[1] and form else 'unknown'
    if path.rstrip('/') in ('/ens/engineer/reception', '/ens/reception'):
        if any(m in body for m in RECEPTION_MARKERS) or ('服务台' in body and '全部工单' in body):
            return 'reception'
    return 'unknown'


def _await_probe(page, target, seconds, human=False):
    deadline = time.monotonic() + seconds
    last, streak = 'unknown', 0
    while time.monotonic() < deadline:
        try:
            state = _probe_state(page, target, timeout=min(3, max(.05, deadline - time.monotonic())))
        except Exception:
            state = 'unknown'  # 导航/页面切换可能暂时断开；只重读这个 target。
        streak = streak + 1 if last == state else 1
        last = state
        if streak >= 2 and (state in ('detail', 'reception') or (not human and state in ('login', 'consent'))):
            return state
        time.sleep(min(.4, max(0, deadline - time.monotonic())))
    return 'timeout'


def _fresh_probe(target, *, background=False, minimize=False):
    page = cdp_client.new_probe_tab(target, background=background)
    keep = False
    minimized = None
    try:
        state = _await_probe(page, target, DOM_WAIT)
        if state in ('detail', 'reception'):
            if minimize:
                try:
                    minimized = cdp_client.set_probe_window_state(page, 'minimized')
                except Exception:
                    minimized = False  # 窗口管理失败不等于授权丢失；继续保留同一进程。
            # 无其他业务标签时留下已验证的页供监控复用；失败页始终清理。
            keep = not any(p.get('id') != page['id'] and cdp_client._origin(p.get('url'))[0] == cdp_client.GLATA_HOST
                           for p in cdp_client._pages())
        return state, minimized
    finally:
        if not keep:
            cdp_client.close_probe_tab(page)


def _report_preserved_window(check, minimized):
    if minimized is True:
        check.detail += '；保留当前 Chrome 会话，专用窗口已最小化，不是 headless。'
    elif minimized is False:
        check.status = 'warn'
        check.detail += '；会话有效，但 Chrome 未确认窗口已最小化。'
        check.next_step = '可以手动最小化监控窗口，不要退出 Chrome 或关闭监控窗口。'
    else:
        check.detail += '；按配置保留专用 Chrome 窗口。'


def _web_result(state, target=None):
    if state in ('login', 'consent'):
        detail = 'Glata 正等待本人点击飞书 Authorize（授权），不是 CLI OAuth 失效' if state == 'consent' else 'Glata 网页为飞书扫码登录态（DOM 确认）'
        return Check('Glata 网页授权', 'fail', detail, EXIT_BROWSER,
                     '在本机交互终端运行 bash start.sh；在专用窗口核对应用与账号后自行确认。')
    if state in ('reception', 'detail'):
        verified = ('本次工单详情已重新打开，编号和表单字段已核对' if state == 'detail' else
                    '无近期本人卡片：已验证新打开的接待页，尚未验证某张工单') if target else '现有业务页可见；只读诊断没有发起新的工单导航'
        return Check('Glata 会话 DOM', 'ok', verified)
    return Check('Glata 会话 DOM', 'unknown', '未能核实目标页面；不当作已授权，也不当作需要重新授权', EXIT_BROWSER,
                 '核对专用浏览器、连通性及单据访问权限；未启动新的监控。', allow_recover=False)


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
    return not proc["monitor"] and not proc["ai_jobs"]


def check_browser_session(allow_open=False, diagnose=False, target=None):
    if not cdp_client.is_alive():
        if not diagnose and allow_open and _navigation_safe(allow_open):
            # 只读诊断不拉起/导航；活动业务存在时也不改浏览器状态。
            if not cdp_client.ensure_chrome(mode="headless"):
                return Check("专用浏览器", "fail", "CDP %s 无响应且同 profile 拉起失败" % cdp_client.CDP_PORT,
                             EXIT_BROWSER, "检查 Chrome 路径与专用 profile；保留 profile 数据后重试。", allow_recover=False)
        else:
            return Check("专用浏览器", "fail", "CDP %s 无响应（浏览器未运行）" % cdp_client.CDP_PORT,
                         EXIT_BROWSER, "预检可同 profile 拉起后台窗口；diagnose 只读不启动浏览器。", allow_recover=False)

    # 归属校验：端口必须绑定本专用 profile，避免把别的 Chrome 实例当专用浏览器。
    if not _dedicated_matched():
        return Check("浏览器 profile 归属", "fail",
                     "CDP 在线但进程未匹配专用端口/profile；归属未知，拒绝自动切换模式",
                     EXIT_CONFLICT, "确认 %s 端口对应的 --user-data-dir=%s；不要复用其他 Chrome profile。"
                     % (cdp_client.CDP_PORT, cdp_client.PROFILE_DIR))

    try:
        if diagnose or not allow_open:
            return _web_result(_inspect_pages()[0])
        if not _navigation_safe(allow_open):
            return Check('Glata 网页授权', 'fail', '已有任务占用浏览器；未导航', EXIT_CONFLICT, allow_recover=False)
        # 新安装或最近一页没有本人卡片：仍不能用接待页掩盖已经存在的待授权页。
        target = _probe_url(target or HOME_URL)
        if target == _RECEPTION_URL:
            pages = cdp_client._pages()
            auth_target = next((t for page in pages if (t := _consent_ticket(page.get('url')))), None)
            target = auth_target or target
            if target == _RECEPTION_URL:
                observed = _inspect_pages()[0]
                if observed in ('login', 'consent'):
                    return _web_result(observed, target)
        headed = cdp_client.running_browser_mode() == 'headed'
        state, minimized = _fresh_probe(target, background=headed,
                                        minimize=headed and _STARTUP['browser_mode']['value'] == 'headless')
        result = _web_result(state, target)
        if result.exit_code == EXIT_OK and headed:
            _report_preserved_window(result, minimized)
        result.web_target = target
        return result
    except Exception as exc:
        return Check('Glata 会话 DOM', 'fail', '探测标签不可读取（%s）' % type(exc).__name__, EXIT_BROWSER,
                     '检查专用 Chrome 和连通性；未启动新的监控。', allow_recover=False)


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
        # 只识别实际 Python/脚本进程，不能把 echo、shell -c 或测试参数里的文件名当活动任务。
        script = re.match(r'^(?:(?:\S*/)?[Pp]ython(?:w|[\d.]*)?\s+)?(?:\S*/)?(watch_and_run|oncall_ai_summary)\.py(?:\s|$)', cmd)
        if script:
            (monitor if script[1] == 'watch_and_run' else ai_jobs).append({'pid': int(fields[0]), 'cmd': cmd})
        elif ("--type=" not in cmd
              and ("chrome" in cmd.lower() or "--remote-debugging-port" in cmd)):
            browser_lines.append({"pid": int(fields[0]), "cmd": cmd})
    return {"monitor": monitor, "ai_jobs": ai_jobs, "browser_lines": browser_lines}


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
        # 正常复用在 start.sh 的只读分支完成。预检途中另有 monitor 时停止启动，避免竞态双开。
        checks.append(Check('已有监控', 'fail', '启动期间检测到已有监控，不重复启动。', EXIT_CONFLICT))
        return EXIT_CONFLICT, checks

    # 活跃 AI 只保留记录，不中断；模式/归属冲突在此拒绝自动切换。
    conflict = _conflict_check(proc)
    if conflict:
        checks.append(conflict)
        if conflict.exit_code != EXIT_OK:
            return conflict.exit_code, checks

    # 活跃 AI 存在时禁止新开导航（保留旧标签只读判定）；monitor 已在上面短路。
    allow_open = not diagnose and not proc["ai_jobs"] and not proc["monitor"]
    target = _probe_url(getattr(lark, 'ticket_probe', None) or HOME_URL)
    if not diagnose and not allow_open:
        return EXIT_CONFLICT, checks + [Check('Glata 网页授权', 'fail', '活跃任务在场，不能执行启动探测。', EXIT_CONFLICT)]
    browser = check_browser_session(allow_open=allow_open, diagnose=diagnose, target=target)
    checks.append(browser)
    if browser.exit_code != EXIT_OK:
        if (diagnose or not interactive or not recover or browser.exit_code != EXIT_BROWSER
                or not browser.allow_recover):
            return browser.exit_code, checks
        print('[启动检查] ' + browser.detail, flush=True)
        restored = recover_headed_login(target=getattr(browser, 'web_target', target))
        checks[-1] = restored
        if restored.exit_code != EXIT_OK:
            return restored.exit_code, checks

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


def _can_switch_browser():
    proc = existing_process()
    return (not proc['monitor'] and not proc['ai_jobs']
            and (not cdp_client.is_alive() or _dedicated_matched()))


def recover_headed_login(wait=LOGIN_WAIT, target=None):
    """本人确认后保留同一专用 Chrome 进程，再独立打开原业务入口复检。"""
    target = _probe_url(target or HOME_URL)

    def failed(detail, code=EXIT_BROWSER, next_step='核对专用 Chrome；完成本人确认后重新运行 bash start.sh。'):
        return Check('网页授权恢复', 'fail', detail + '；未启动监控。', code, next_step, allow_recover=False)

    if not sys.stdin.isatty():
        return failed('需要本机交互终端')

    monitor_page = None
    keep_monitor_page = False
    try:
        if not _can_switch_browser():
            return failed('已有任务或浏览器归属冲突，未切换窗口', EXIT_CONFLICT)
        if cdp_client.is_alive() and cdp_client.running_browser_mode() != 'headed':
            if not cdp_client.stop_browser():
                return failed('专用后台浏览器未正常退出', EXIT_CONFLICT)
        if (not cdp_client.ensure_chrome(mode='headed') or not _dedicated_matched()
                or cdp_client.running_browser_mode() != 'headed'):
            return failed('未能打开或核实专用窗口')
        monitor_page = cdp_client.new_probe_tab('about:blank', background=True)
        monitor_window = cdp_client._probe_window(monitor_page)
        page = cdp_client.new_probe_tab(target, new_window=True)
        auth_window = cdp_client._probe_window(page)
        print('[恢复] 请在新开的专用授权窗口核对账号和 Glata 应用，点击 Authorize（授权）或按提示扫码。'
              '复检通过后只关闭授权窗口，不退出 Chrome。', flush=True)
        if _await_probe(page, target, wait, human=True) not in ('detail', 'reception'):
            return failed('等待本人登录或授权超时，已保留专用窗口', EXIT_RECOVERY_TIMEOUT)
        if (not _can_switch_browser() or not cdp_client.is_alive()
                or cdp_client.running_browser_mode() != 'headed'):
            return failed('复检前浏览器或活动任务状态已变化，保留当前窗口', EXIT_CONFLICT)
        # 监控页在打开授权窗口前已定位，不让新标签被分配到刚激活的授权窗口。
        cdp_client.navigate_probe_tab(monitor_page, target)
        result = _web_result(_await_probe(monitor_page, target, DOM_WAIT), target)
        if result.exit_code:
            return failed('原页面已回跳，但同一 Chrome 的监控页仍未通过：' + result.detail,
                          next_step='保留授权窗口，不要重做 CLI OAuth；核对 Glata 页面是否持续要求授权。')
        result.name = 'Glata 网页授权'
        result.detail = '同一 Chrome 会话中的监控页已通过复检'
        keep_monitor_page = True
        try:
            closed = cdp_client.close_authorization_window(page, monitor_page, auth_window, monitor_window)
        except Exception:
            closed = False  # 不确定时不再执行关闭，也不重启已验证的 Chrome。
        if closed:
            result.detail += '；临时授权窗口已关闭'
        else:
            result.status = 'warn'
            result.detail += '；未确认临时授权窗口已关闭，未操作其他标签'
        minimized = None
        if (auth_window is not None and monitor_window is not None and auth_window != monitor_window
                and _STARTUP['browser_mode']['value'] == 'headless'):
            try:
                if cdp_client._probe_window(monitor_page) == monitor_window:
                    minimized = cdp_client.set_probe_window_state(monitor_page, 'minimized')
            except Exception:
                minimized = False
        _report_preserved_window(result, minimized)
        return result
    except Exception as exc:
        return failed('无法核实专用窗口（%s），未主动关闭授权窗口' % type(exc).__name__)
    finally:
        if monitor_page is not None and not keep_monitor_page:
            try:
                cdp_client.close_probe_tab(monitor_page)
            except (OSError, ValueError):
                pass  # 不重放关闭请求；保留授权窗口给本人查看。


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
                    help="交互终端打开专用授权窗口，确认后保留同一浏览器会话复检")
    ap.add_argument("--notify-mode", choices=("off", "human", "all"), default=None)
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ap.add_argument('--check-running-web', action='store_true', help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.check_running_web:
        check = check_browser_session(diagnose=True)
        _print_report([check], check.exit_code)
        if check.exit_code:
            print('已有实例未被停止。请待正在分析的任务结束后正常停止监控，再在交互终端运行 bash start.sh 完成网页授权。')
        return check.exit_code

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
