"""通过 CDP 读取 Glata 工单详情页的权威字段（chat_id / 转人工时间）。

为什么需要它：
本项目读取工单页可见 DOM 来取得权威字段，不提取或复用页面认证 header。
这里复用一个常驻的专用浏览器（独立 profile，登录态过期需本人验证），
从渲染后的页面文本抽取字段。

依赖：websocket-client
"""

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from urllib.parse import parse_qs, quote, urlsplit

import project_config

CDP_PORT = project_config.get_cdp_port()
CHROME_BIN = project_config.get_chrome_bin()
PROFILE_DIR = os.path.expanduser(project_config.get_cdp_profile())

BASE = "http://127.0.0.1:%d" % CDP_PORT
DETAIL_URL = "https://glata.bytedance.com/ens/engineer/serviceTicket/detail/%s"


class GlataLoginRequired(RuntimeError):
    """工单页跳回扫码登录：专用浏览器的网页登录态失效（授权失败）。

    属可重试故障：登录恢复前不能当成「工单确无值班号会话」跳过。
    """


class GlataPageUnavailable(RuntimeError):
    """浏览器/标签页/导航不可用或页面空白（加载失败）。属可重试故障。"""


class GlataFieldsNotReady(RuntimeError):
    """页面已加载但权威字段未就绪或无法解析（解析/渲染失败）。属可重试故障。"""


def _gj(path, timeout=5):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def is_alive():
    try:
        _gj("/json/version", timeout=2)
        return True
    except Exception:
        return False


def browser_mode():
    value = os.environ.get("GLATA_BROWSER_MODE", "headless").strip().lower()
    if value not in ("headless", "headed"):
        raise ValueError("GLATA_BROWSER_MODE 仅支持 headless 或 headed")
    return value


def _browser_command(mode):
    if mode not in ("headless", "headed"):
        raise ValueError("浏览器模式无效")
    cmd = [CHROME_BIN, "--remote-debugging-address=127.0.0.1",
           "--remote-debugging-port=%d" % CDP_PORT,
           "--user-data-dir=" + PROFILE_DIR,
           "--no-first-run", "--no-default-browser-check"]
    if mode == "headless":
        cmd.append("--headless=new")
    cmd.append("about:blank")
    return cmd


def _matches_browser_command(line):
    # ps 的 command 不会为应用路径中的空格补引号，不能用 shlex 拆可执行路径。
    if not line.startswith(CHROME_BIN + " ") or re.search(r"(?:^|\s)--type=", line):
        return False
    port = "--remote-debugging-port=%d" % CDP_PORT
    profile = "--user-data-dir=" + PROFILE_DIR
    return (bool(re.search(r"(?:^|\s)" + re.escape(port) + r"(?:\s|$)", line))
            and bool(re.search(r"(?:^|\s)" + re.escape(profile) + r"(?:\s--|\s(?:about:|https?://)|$)", line)))


def running_browser_mode():
    """只查询进程参数，不读取 profile / cookie / token；未知时保守复用。"""
    result = subprocess.run(["ps", "-ax", "-o", "command="], capture_output=True, text=True)
    for line in result.stdout.splitlines():
        if _matches_browser_command(line.strip()):
            return "headless" if "--headless" in line else "headed"
    return "unknown"


def ensure_chrome(start=True, wait=15, mode=None):
    """后台复用专用浏览器；默认无窗口，首次登录显式选择 headed。"""
    requested = mode or browser_mode()
    if requested not in ("headless", "headed"):
        raise ValueError("浏览器模式无效")
    if is_alive():
        if requested == "headed" and running_browser_mode() == "headless":
            raise RuntimeError("后台浏览器已在线，不能同时用同一 profile 开登录窗口。"
                               "先 bash stop.sh --all，再 GLATA_BROWSER_MODE=headed bash start.sh 登录。")
        return True  # 不导航、不新开标签、不重启已有浏览器。
    if not start or not os.path.isfile(CHROME_BIN):
        return False
    os.makedirs(os.path.dirname(PROFILE_DIR), exist_ok=True)
    # 多个 AI/启动进程可能同时恢复浏览器；锁只保护 Chrome 启动，不串行飞书调用。
    with open(PROFILE_DIR + ".launch.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if is_alive():
            return True
        os.makedirs(PROFILE_DIR, exist_ok=True)
        try:
            process = subprocess.Popen(_browser_command(requested),
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
        except OSError:
            return False
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if is_alive():
                return True
            if process.poll() is not None:
                return False
            time.sleep(0.25)
    return False


def stop_browser(wait=5):
    """只结束同时匹配 Chrome 路径、端口和专用 profile 的主进程。"""
    import signal
    result = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True)
    pids = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2 or not fields[0].isdigit():
            continue
        if _matches_browser_command(fields[1]):
            pids.append(int(fields[0]))
    if not pids:
        print("没有匹配的专用浏览器，未操作其他 Chrome 实例")
        return True
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not is_alive():
            print("专用调试浏览器已关闭（保留 profile 登录数据）")
            return True
        time.sleep(0.25)
    print("[警告] 专用浏览器尚未退出，未强杀；请确认后再切换模式", file=sys.stderr)
    return False


def login_help():
    return ("工单页需要重新登录 Glata（不同于飞书 CLI 授权）。"
            "待分析任务结束并停止监控后，在本机终端运行 bash start.sh，由本人在专用窗口扫码。")


def consent_help():
    return ("Glata 网页等待本人点击 Authorize / 授权（不是飞书 CLI 授权失效）。"
            "待分析任务结束并停止监控后，在本机终端运行 bash start.sh。")


def _pages():
    return [t for t in _gj("/json/list") if t.get("type") == "page"]


def _origin(url):
    try:
        u = urlsplit(url or '')
        if u.scheme == 'https' and u.port in (None, 443) and u.username is None and u.password is None:
            return u.hostname, u.path
    except (TypeError, ValueError):
        pass
    return None, ''


GLATA_HOST = 'glata.bytedance.com'
ACCOUNT_HOSTS = {'accounts.feishu.cn', 'accounts.larkoffice.com', 'accounts.larksuite.com'}
_CONSENT_TEXT = re.compile(r'requests permissions from the following account|previously granted permissions|请求以下权限|申请以下权限|已授权的权限', re.I)
_CONSENT_ACTION = re.compile(r'^\s*(?:authorize|allow|同意授权|同意|允许|授权)\s*$', re.I | re.M)


def glata_auth_redirect(url, depth=0):
    """只核对飞书官方回调是否指向 Glata；绝不重放/输出 URL 查询参数。"""
    host, _ = _origin(url)
    if host not in ACCOUNT_HOSTS or depth > 2:
        return False
    for callback in parse_qs(urlsplit(url).query).get('redirect_uri', []):
        if _origin(callback) == (GLATA_HOST, '/tanna/oauth/lark') or glata_auth_redirect(callback, depth+1):
            return True
    return False


def auth_screen(url, title, body):
    host, path = _origin(url)
    if host not in ACCOUNT_HOSTS and host != GLATA_HOST:
        return None
    body = body or ''
    if host in ACCOUNT_HOSTS:
        # 须为授权界面的组合证据，不能把工单正文里的「授权/Authorize」误分类。
        consent_text = _CONSENT_TEXT.search(body)
        consent_action = _CONSENT_ACTION.search(body)
        if (consent_text or consent_action) and (consent_text or 'authorization' in (title or '').lower()
                or '授权' in (title or '') or path.startswith('/open-apis/authen/')):
            return 'consent'
    if host in ACCOUNT_HOSTS or 'login' in path.lower():
        if any(s in body.casefold() for s in ('log in with qr code', '扫码登录', 'scan this qr code')):
            return 'login'
    return None


def _pick_page():
    """优先真正的 Glata 标签；仅在没有可用业务页时复用明确回跳 Glata 的专用授权页。"""
    pages = _pages()
    for page in pages:
        if _origin(page.get('url'))[0] == GLATA_HOST:
            return page
    return (next((p for p in pages if glata_auth_redirect(p.get('url'))), None)
            or next((p for p in pages if p.get('url') in ('about:blank', 'chrome://newtab/')), None))


def new_probe_tab(url, background=False, *, new_window=False):
    """在同一浏览器会话创建目标；创建结果不明时不重放。"""
    if background and new_window:
        raise ValueError('授权窗口必须是前台窗口')
    if _origin(url)[0] != GLATA_HOST and not (background and url == 'about:blank'):
        raise ValueError('探测入口不属于 Glata')
    if background or new_window:
        # 先在原窗口占一个后台标签，再单独开可见授权窗口；两者共用会话。
        params = {'url': url, 'background': True} if background else {'url': url, 'newWindow': True}
        conn = _Conn(_gj('/json/version', timeout=2)['webSocketDebuggerUrl'], timeout=3)
        try:
            target = (conn.call('Target.createTarget', params).get('result') or {}).get('targetId')
        finally:
            conn.close()
        if not target:
            raise GlataPageUnavailable('未取得新建页面的标识')
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            for page in _pages():
                if page.get('id') == target and page.get('webSocketDebuggerUrl'):
                    return page
            time.sleep(.1)
        close_probe_tab({'id': target})
        raise GlataPageUnavailable('未取得后台探测标签连接')
    req = urllib.request.Request(BASE + '/json/new?' + quote(url, safe=':/'), method='PUT')
    with urllib.request.urlopen(req, timeout=5) as response:
        page = json.load(response)
    if not page.get('id') or not page.get('webSocketDebuggerUrl'):
        raise GlataPageUnavailable('未取得探测标签标识')
    return page


def close_probe_tab(page):
    """仅关闭本次创建的标签，不操作其他页面。"""
    target = str(page['id'])
    if not re.fullmatch(r'[A-Za-z0-9_-]+', target):
        raise ValueError('探测标签标识无效')
    with urllib.request.urlopen(BASE + '/json/close/' + target, timeout=3) as response:
        response.read()


def _probe_window(page):
    conn = _Conn(page['webSocketDebuggerUrl'], timeout=2)
    try:
        result = conn.call('Browser.getWindowForTarget', {'targetId': page['id']}).get('result') or {}
        window_id = result.get('windowId')
        return window_id if type(window_id) is int else None
    finally:
        conn.close()


def navigate_probe_tab(page, url):
    """复检时导航已预留的后台标签，绝不复用授权窗口或当前活动标签。"""
    if _origin(url)[0] != GLATA_HOST:
        raise ValueError('探测入口不属于 Glata')
    conn = _Conn(page['webSocketDebuggerUrl'], timeout=3)
    try:
        response = conn.call('Page.navigate', {'url': url})
        result = response.get('result') or {}
        if 'error' in response or result.get('errorText') or not result.get('frameId'):
            raise GlataPageUnavailable('监控标签导航失败')
    finally:
        conn.close()


def close_authorization_window(page, monitor_page, auth_window, monitor_window):
    """只关闭自己创建的授权标签；最后一个标签关闭时 Chrome 会关闭该窗口。"""
    if (auth_window is None or monitor_window is None or auth_window == monitor_window
            or page['id'] == monitor_page['id']):
        return False
    if _probe_window(monitor_page) != monitor_window:
        return False
    # 同一标签如果被手动移到其他窗口，不把它或那个窗口当成原授权窗口。
    present = any(tab.get('id') == page['id'] for tab in _pages())
    if present and _probe_window(page) != auth_window:
        return False
    if present:
        try:
            close_probe_tab(page)
        except OSError:
            pass  # 结果不明时仅读回，绝不重复发送关闭请求。
    conn = _Conn(monitor_page['webSocketDebuggerUrl'], timeout=2)
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = conn.call('Browser.getWindowBounds', {'windowId': auth_window})
            if (result.get('error') or {}).get('message') == 'Browser window not found':
                return not any(tab.get('id') == page['id'] for tab in _pages())
            time.sleep(.1)
        return False  # 若用户在授权窗另开了其他标签，不关闭这些标签。
    finally:
        conn.close()


def set_probe_window_state(page, state):
    """只处理该 CDP 标签所属的专用窗口；不结束进程或更改登录数据。"""
    if state not in ('normal', 'minimized'):
        raise ValueError('不支持的窗口状态')
    conn = _Conn(page['webSocketDebuggerUrl'], timeout=2)
    try:
        info = conn.call('Browser.getWindowForTarget', {'targetId': page['id']}).get('result') or {}
        if 'windowId' not in info:
            return False
        current = (info.get('bounds') or {}).get('windowState')
        if current == state or (state == 'normal' and current in ('maximized', 'fullscreen')):
            return True
        params = {'windowId': info['windowId']}
        result = conn.call('Browser.setWindowBounds', {**params, 'bounds': {'windowState': state}})
        if 'error' in result:
            return False
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            result = conn.call('Browser.getWindowBounds', params).get('result') or {}
            if (result.get('bounds') or {}).get('windowState') == state:
                return True
            time.sleep(.1)
        return False
    finally:
        conn.close()


def _open_page(url):
    """浏览器的 tab 可能被用户全部关掉。此时新开一个，否则读工单页会一直失败。

    Chrome 新版本要求 PUT /json/new，老一些的只认 GET，两者都试一遍。
    """
    for method in ("PUT", "GET"):
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/json/new?%s" % (CDP_PORT, url), method=method)
            urllib.request.urlopen(req, timeout=10).read()
            time.sleep(2.5)
            return True
        except Exception:
            continue
    return False


class _Conn(object):
    def __init__(self, ws_url, timeout=25):
        import websocket
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        self.mid = 0

    def call(self, method, params=None):
        self.mid += 1
        mid = self.mid
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                return m

    def ev(self, expr):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return (r.get("result", {}).get("result") or {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ---------- 字段解析 ----------

CHAT_ID_PATS = [
    r"Helpdesk Session Chat ID\s*\n?\s*(oc_[0-9a-f]{32})",
    r"值班号会话编号\s*\n?\s*(oc_[0-9a-f]{32})",
]
TRANSFER_PATS = [
    r"Transfer to agent at\s*\n?\s*(\d{4}-\d{2}-\d{2})\s*\n?\s*(\d{2}:\d{2}:\d{2})",
    r"转人工时间\s*\n?\s*(\d{4}-\d{2}-\d{2})\s*\n?\s*(\d{2}:\d{2}:\d{2})",
]
SESSION_END_PATS = [
    r"conversation ended at\s*\n?\s*(\d{4}-\d{2}-\d{2})\s*\n?\s*(\d{2}:\d{2}:\d{2})",
    r"会话结束时间\s*\n?\s*(\d{4}-\d{2}-\d{2})\s*\n?\s*(\d{2}:\d{2}:\d{2})",
]
CLOSURE_PATS = [
    # 取值只在同行或紧接的下一行；不跨空行，避免把后面的 Form Type 等字段名误抓成关闭类型
    r"Closure Type[ \t]*[:：]?[ \t]*([A-Za-z][A-Za-z \-]{0,20})",
    r"Closure Type[ \t]*\n[ \t]*([A-Za-z][A-Za-z \-]{0,20})",
    r"关闭类型[ \t]*[:：]?[ \t]*([^\n]{1,20})",
]
# 关闭类型取值若撞上这些字段名/类型词，视为空标签，不认定为已关闭
_CLOSURE_BAD_WORDS = (
    "form type", "requester", "transfer", "helpdesk", "closure", "session",
    "service ticket", "request", "alert", "chat", "type",
    "表单", "报告人", "转人工", "会话", "关闭", "值班号", "工单", "类型",
)


def _clean_closure(value):
    if not value:
        return None
    v = value.strip()
    if not v:
        return None
    low = v.lower()
    if low in _CLOSURE_BAD_WORDS or any(low.startswith(w) for w in _CLOSURE_BAD_WORDS):
        return None
    return v
REQUESTER_PATS = [
    r"Requester\s*\n\s*([^\n]{1,60})",
    r"报告人\s*\n\s*([^\n]{1,60})",
]


def _first(patterns, text, groups=1):
    for p in patterns:
        m = re.search(p, text)
        if m:
            return m.group(1) if groups == 1 else m.groups()
    return None


def parse_fields(text):
    """从页面文本里抽字段。中英文界面都兼容。"""
    out = {}

    cid = _first(CHAT_ID_PATS, text)
    if not cid:
        m = re.search(r"oc_[0-9a-f]{32}", text)
        cid = m.group(0) if m else None
    out["chat_id"] = cid

    tr = _first(TRANSFER_PATS, text, groups=2)
    out["transfer_time"] = ("%s %s" % tr) if tr else None

    se = _first(SESSION_END_PATS, text, groups=2)
    out["session_end_time"] = ("%s %s" % se) if se else None

    # 工单是否已结束：结束后值班号群会被关闭，再拉聊天记录必然 230002
    ct = _clean_closure(_first(CLOSURE_PATS, text))
    out["closure_type"] = ct
    out["closed"] = bool(out["closure_type"] or out["session_end_time"])

    m = re.search(r"(IT-\d{6,})", text)
    out["ticket_id"] = m.group(1) if m else None

    req = _first(REQUESTER_PATS, text)
    if req:
        req = req.strip()
        if req.lower() in ("created by", "创建人"):
            req = None
    out["requester"] = req

    ft = _first([r"Form\s*Type\s*\n\s*([A-Za-z ]+)", r"表单类型\s*\n\s*([^\n]+)"], text)
    out["form_type"] = ft.strip() if ft else None

    # 是否看起来像登录页
    out["_login_page"] = ("Log In With QR Code" in text) or ("扫码登录" in text) or ("Scan this QR code" in text)
    return out


# 只读详情/操作记录标签；不打开聊天记录，不在描述/评论全文中搜索 TS。
_TS_PROBE_JS = r"""((id, action) => {
  const clean = s => (s || '').trim().toLowerCase();
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const tab = (...names) => tabs.find(e => names.includes(clean(e.textContent)));
  const detail = tab('工单明细','ticket details','ticket detail','details');
  const audit = tab('操作记录','operation records','operation log','activity log','operation history');
  const panel = t => t && document.getElementById(t.getAttribute('aria-controls'));
  const p = panel(detail), h = panel(audit);
  if (!p || !audit || !location.pathname.endsWith('/detail/' + id)) return null;
  const fields = new Map();
  for (const row of p.querySelectorAll('.ticket-basic-info-content > *')) {
    if (row.children.length !== 2) continue;
    fields.set(clean(row.children[0].textContent), clean(row.children[1].textContent));
  }
  const get = (...names) => names.map(n => fields.get(n)).find(Boolean) || '';
  if (get('工单编号','ticket id','ticket number','ticket no.') !== 'it-' + id) return null;
  if (action === 'restore') { if (audit.getAttribute('aria-selected') === 'true') detail.click(); return null; }
  const valid = ['手动','manual'].includes(get('创建方式','creation method','creation mode','created by method')) &&
    ['本地服务台','local service desk'].includes(get('工单来源','ticket source','source')) &&
    get('表单类型','form type') === 'incident';
  // 值班号字段哪怕还没有填入有效 ID，也不可据此判定本单不建会话。
  const full = p.textContent || '';
  if (!valid || !/创建时间|created at|creation time/i.test(full) ||
      !/更新时间|updated at|update time/i.test(full) ||
      /值班号会话编号|转人工时间|Helpdesk Session Chat ID|Transfer to agent at|oc_[0-9a-f]{32}/i.test(full)) return null;
  if (action === 'verify-detail') return {eligible:detail.getAttribute('aria-selected') === 'true'};
  if (audit.getAttribute('aria-selected') !== 'true') {
    if (action === 'inspect' && detail.getAttribute('aria-selected') === 'true') { audit.click(); return {opened:true}; }
    return null;
  }
  const entries = h ? [...h.querySelectorAll('.arco-comment-content')] : [];
  const total = (h?.innerText || '').match(/共\s*(\d+)\s*条|total\s*[:：]?\s*(\d+)\b/i);
  if (!total || +(total[1] || total[2]) !== entries.length || !entries.length) return {match:false};
  const person = (...labels) => {
    const label = [...p.querySelectorAll('div')].find(e=>!e.children.length && labels.includes(clean(e.textContent)));
    const row = label?.parentElement;
    return row?.children.length === 2 ? clean(row.children[1].textContent) : '';
  };
  const requester = person('报告人','requester'), creator = person('创建人','created by','creator');
  if (!requester || /^(?:--?|n\/a|无)$/.test(requester) || requester !== creator) return {match:false};
  let dept = null, transfer = false;
  for (const event of entries) {
    const [op, ...rows] = event.children;
    if (!op || op.tagName !== 'P') continue;
    const operation = clean(op.textContent);
    if (/^(?:操作[：:]\s*转单|operation:\s*(?:transfer|transfer ticket))$/.test(operation)) {
      for (const r of rows) {
        const nodes = [...r.childNodes];
        if (!/^(?:操作内容[：:]\s*更改经办人|operation content:\s*change assignee)\s*[（(]$/i.test((nodes[0]?.textContent || '').trim())) continue;
        const arrow = nodes.findIndex(n => n.nodeName.toLowerCase() === 'svg');
        const from = nodes[arrow-1], to = nodes[arrow+1];
        // 不把“空 → 首位经办人”的初次分派算作转单。
        if (arrow > 1 && from?.nodeType === 1 && to?.nodeType === 1 && clean(from.textContent)
            && clean(to.textContent) && clean(from.textContent) !== clean(to.textContent)) transfer = true;
      }
    }
    if (!/^(?:操作[：:]\s*设置字段值|operation:\s*set field value)$/.test(operation)) continue;
    for (const r of rows) {
      const nodes = [...r.childNodes];
      if (!/^(?:操作内容[：:]\s*报告人部门|operation content:\s*requester department)\s*[（(]$/i.test((nodes[0]?.textContent || '').trim())) continue;
      const arrow = nodes.findIndex(n => n.nodeName.toLowerCase() === 'svg');
      // 多次改部门、未知结构或缺失目标值都不自动略过。
      const value = arrow < 0 ? '' : (nodes[arrow+1]?.textContent || '').trim().replace(/[）)]$/, '');
      const ts = /(?:^|\s*[-/＞>]\s*)(?:technical services|ts|技术服务)(?:$|\s*[-/＞>]\s*)/i.test(value);
      dept = dept === null ? ts : false;
    }
  }
  return {match:dept === true && transfer};
})(%s, %s)"""


def _ts_probe(conn, ticket_no, action):
    return conn.ev(_TS_PROBE_JS % (json.dumps(str(ticket_no)), json.dumps(action)))


def _ts_no_session(conn, ticket_no, fields, deadline, poll):
    """只在候选表单查看只读操作记录；回到同一工单并确认仍无会话才接受。"""
    if (fields.get('ticket_id') != 'IT-' + str(ticket_no) or fields.get('chat_id')
            or fields.get('transfer_time') or fields.get('_login_page')
            or (fields.get('form_type') or '').lower() != 'incident'):
        return False
    opened = False
    try:
        result = _ts_probe(conn, ticket_no, 'inspect')
        if not isinstance(result, dict) or not result.get('opened'):
            return None  # 明细可能还在渲染；本轮未打开记录，不把它当成一次证据核验。
        opened = True
        stop = min(deadline, time.time() + 5)
        while time.time() < stop:
            time.sleep(min(0.25, poll))
            result = _ts_probe(conn, ticket_no, 'read')
            if isinstance(result, dict) and result.get('match') is True:
                break
        else:
            return False
    finally:
        if opened:
            _ts_probe(conn, ticket_no, 'restore')
    # 切换标签页是异步渲染；复查期间如出现会话字段或单号变化都不能跳过。
    stop = min(deadline, time.time() + 1.5)
    while time.time() < stop:
        check = _ts_probe(conn, ticket_no, 'verify-detail')
        if isinstance(check, dict) and check.get('eligible') is True:
            return True
        time.sleep(min(0.25, poll))
    return False


# 只读同一工单的明细字段；不切换标签，不将聊天、备注或创建/更新时间当服务开始时间。
_HELPDESK_START_JS = r"""((no,cid)=>{
 const clean=s=>(s||'').trim().toLowerCase(), tabs=[...document.querySelectorAll('[role=tab]')];
 const detail=tabs.find(t=>['工单明细','ticket details','ticket detail','details'].includes(clean(t.textContent)) && t.getAttribute('aria-selected')==='true');
 if(location.origin!=='https://glata.bytedance.com'||!location.pathname.endsWith('/detail/'+no)||!detail)return null;
 const p=document.getElementById(detail.getAttribute('aria-controls')), vals=new Map(); if(!p)return null;
 for(const row of p.querySelectorAll('.ticket-basic-info-content > *')){
  if(row.children.length===2)vals.set(clean(row.children[0].textContent),row.children[1].textContent.trim());
 }
 const get=(...names)=>names.map(k=>vals.get(k)).find(Boolean)||'';
 const desk=get('值班号工单编号','helpdesk ticket id','helpdesk ticket number');
 const zh=['值班号','helpdesk'].includes(clean(get('创建方式','creation method','creation mode'))) && ['lark值班号','lark helpdesk','feishu helpdesk'].includes(clean(get('工单来源','ticket source','source')));
 const en=clean(get('ticket source'))==='on-call' && clean(get('channel'))==='lark on-call';
 if(get('工单编号','ticket id','ticket number')!=='IT-'+no||get('值班号会话编号','helpdesk session chat id')!==cid||
    !/^\d+$/.test(desk)||!(zh||en))return null;
 // 时间区为键值列表。只认与创建/更新时间同组的结构化行，不读取描述中仿写的标签。
 const labels=['服务开始时间','service start time','reported date'];
 const rows=[...p.querySelectorAll('div')].filter(r=>r.children.length===2 &&
    !r.children[0].children.length && labels.includes(clean(r.children[0].textContent)) &&
    [...r.parentElement.children].some(s=>['创建时间','created','created at'].includes(clean(s.firstElementChild?.textContent))) &&
    [...r.parentElement.children].some(s=>['更新时间','updated time','updated at'].includes(clean(s.firstElementChild?.textContent))));
 if(rows.length!==1)return null;
 return {desk,service:rows[0].children[1].innerText.trim().replace(/\s+/g,' ')};
})(%s,%s)"""


def _helpdesk_start(conn, ticket_no, fields):
    if (fields.get('ticket_id') != 'IT-'+str(ticket_no) or fields.get('closed') or fields.get('_login_page')
            or fields.get('transfer_time') or not re.fullmatch(r'oc_[0-9a-f]{32}',fields.get('chat_id') or '')):
        return None
    rec = conn.ev(_HELPDESK_START_JS % (json.dumps(str(ticket_no)), json.dumps(fields['chat_id'])))
    if (not isinstance(rec, dict) or not re.fullmatch(r'\d+', str(rec.get('desk') or ''))
            or not isinstance(rec.get('service'), str)
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', rec['service'])):
        return None
    try:
        value = dt.datetime.fromisoformat(rec['service'])
    except ValueError:
        return None
    if value > dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(tzinfo=None):
        return None
    return dict(session_start_time=rec['service'], start_source='service_start', helpdesk_ticket=rec['desk'])


def read_ticket(ticket_no, timeout=30, poll=0.8, verbose=False):
    """打开工单详情页并抽取字段。返回 dict；失败抛对应分类异常。

    故障分类（均属可重试，不能当成「工单确无值班号会话」跳过）：
      - GlataLoginRequired   工单页跳回扫码登录（网页授权失效），需本人重新登录；
      - GlataPageUnavailable 浏览器/标签/导航不可用或页面空白（加载失败）；
      - GlataFieldsNotReady  页面已加载但权威字段未就绪/无法解析（解析失败）。
    no_session 只来自页面经确认的明确标记，不由关闭/结束状态自行推导。
    """
    if not ensure_chrome():
        raise GlataPageUnavailable("调试浏览器未启动，且自动拉起失败（检查 Chrome 路径/端口 %d）" % CDP_PORT)

    target = DETAIL_URL % str(ticket_no)
    page = _pick_page()
    fresh = page is None
    if fresh:
        try:
            page = new_probe_tab(target)  # 重定向后仍跟踪同一标签，不会误选其他旧页。
        except (OSError, ValueError) as exc:
            raise GlataPageUnavailable('无法打开 Glata 工单详情页') from exc
    conn = _Conn(page["webSocketDebuggerUrl"])
    try:
        conn.call("Page.enable")
        if not fresh:
            conn.call("Page.navigate", {"url": target})

        deadline = time.time() + timeout
        text = ""
        login_hits = 0
        consent = False
        ts_audit_tried = False
        candidate_reads = 0
        while time.time() < deadline:
            time.sleep(poll)
            text = conn.ev("document.body.innerText") or ""
            f = parse_fields(text)
            # 飞书 consent 有别于扫码登录；回调中出现 Glata 域名不代表已进入详情页。
            # 只在疑似授权界面额外读取实时 origin/title，不输出授权链接或账户信息。
            consent = False
            if _CONSENT_TEXT.search(text) or _CONSENT_ACTION.search(text):
                consent = auth_screen(conn.ev('location.href'), conn.ev('document.title'), text) == 'consent'
            if consent or (f.get("_login_page") and not f.get("chat_id")):
                login_hits += 1
                if login_hits >= 3:
                    raise GlataLoginRequired(consent_help() if consent else login_help())
                continue
            login_hits = 0
            # 告警工单（Form Type=Alert）没有值班号群，等 chat_id 只会白等 30 秒
            if f.get("form_type") and re.match(r"^(Alert|告警)$", f["form_type"].strip(), re.I):
                f["ticket_no"] = str(ticket_no)
                f["url"] = target
                f.pop("_login_page", None)
                if verbose:
                    sys.stderr.write("[ticket] %s 是告警工单（Form Type=%s），无需值班号\n"
                                     % (ticket_no, f["form_type"]))
                return f
            if f.get("chat_id") and f.get("transfer_time"):
                f["ticket_no"] = str(ticket_no)
                f["url"] = target
                f.pop("_login_page", None)
                if verbose:
                    sys.stderr.write("[ticket] %s chat_id=%s transfer=%s\n"
                                     % (ticket_no, f["chat_id"], f["transfer_time"]))
                return f
            if f.get('chat_id') and not f.get('transfer_time') and not f.get('closed'):
                fallback = _helpdesk_start(conn, ticket_no, f)
                if fallback:
                    # 复核本单和会话，避免导航或异步渲染切换后拼接两个页面的字段。
                    current = parse_fields(conn.ev('document.body.innerText') or '')
                    if (current.get('ticket_id') == 'IT-'+str(ticket_no) and current.get('chat_id') == f['chat_id']
                            and not current.get('closed') and not current.get('_login_page')):
                        if not current.get('transfer_time'):
                            current.update(fallback)
                        current.update(ticket_no=str(ticket_no), url=target)
                        current.pop('_login_page', None)
                        return current
            # 缺字段本身不是无会话。连续读到匹配单号的人工 Incident，再核对结构化来源和流转。
            candidate = (f.get('ticket_id') == 'IT-' + str(ticket_no) and not f.get('chat_id')
                         and not f.get('transfer_time') and (f.get('form_type') or '').lower() == 'incident'
                         and re.search(r'(?im)^\s*(?:本地服务台|local service desk)\s*$', text))
            candidate_reads = candidate_reads + 1 if candidate else 0
            if not ts_audit_tried and candidate_reads >= 2:
                outcome = _ts_no_session(conn, ticket_no, f, deadline, poll)
                ts_audit_tried = outcome is not None
                if outcome:
                    f.update(ticket_no=str(ticket_no), url=target, explicit_no_session=True,
                             no_session=True, no_session_reason='ts_escalation')
                    f.pop('_login_page', None)
                    return f
            # 其他明确无会话的情形沿用原有处理。
            # 关闭/结束但无会话号、或字段不全，都落到下面的 FieldsNotReady 重试。
            if f.get("explicit_no_session"):
                f["ticket_no"] = str(ticket_no)
                f["url"] = target
                f["no_session"] = True
                f.pop("_login_page", None)
                if verbose:
                    sys.stderr.write("[ticket] %s 页面明确标记无活跃值班号会话\n" % ticket_no)
                return f

        f = parse_fields(text)
        if consent or f.get("_login_page"):
            raise GlataLoginRequired(consent_help() if consent else login_help())
        if f.get("explicit_no_session"):
            f["ticket_no"] = str(ticket_no)
            f["url"] = target
            f["no_session"] = True
            f.pop("_login_page", None)
            return f
        if not text.strip():
            raise GlataPageUnavailable("页面空白（%ss 超时，导航未完成）：%s" % (timeout, target))
        raise GlataFieldsNotReady("页面字段未就绪（%ss 超时，页面长度 %d）：%s"
                                  % (timeout, len(text), target))
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="专用调试浏览器：默认后台运行；飞书 CLI 授权不等于 Glata 网页登录")
    parser.add_argument("ticket_no", nargs="?", help="需要读取的工单号")
    parser.add_argument("--ensure-browser", action="store_true", help="仅确保浏览器在线，不读取工单或触发 AI")
    parser.add_argument("--require-browser", action="store_true", help="只验证专用浏览器仍在线；不自动重启")
    parser.add_argument("--stop-browser", action="store_true", help="仅关闭匹配端口/profile 的专用浏览器，不删登录数据")
    args = parser.parse_args(argv)
    try:
        if args.stop_browser:
            return 0 if stop_browser() else 4
        if args.require_browser:
            if not is_alive() or running_browser_mode() not in ('headless', 'headed'):
                raise RuntimeError('刚预检的专用浏览器已离线或无法核实；未启动监控、未重新打开 Chrome，请重新运行 bash start.sh')
            return 0
        if args.ensure_browser:
            mode = browser_mode()
            was_alive = is_alive()
            if not ensure_chrome(mode=mode):
                raise RuntimeError("专用浏览器启动失败：检查 Chrome 路径、端口、profile 是否被占用；未删除任何登录数据")
            if mode == "headed" and not _pages():
                if not _open_page(project_config.get_home_url()):
                    raise RuntimeError("浏览器已在线但登录标签创建失败")
            elif mode == "headed" and not was_alive:
                _open_page(project_config.get_home_url())
            if mode == "headless":
                if was_alive:
                    current = running_browser_mode()
                    label = {"headless": "无窗口后台", "headed": "原有窗口，未强制重启", "unknown": "保持现有模式"}[current]
                    print("调试浏览器已在线，复用现有实例 (端口 %d，%s)；不重复开页" % (CDP_PORT, label))
                else:
                    print("调试浏览器已在后台启动 (端口 %d，无窗口)" % CDP_PORT)
            else:
                print("调试浏览器登录窗口已在线 (端口 %d)，请完成 Glata 登录；日常无需此模式" % CDP_PORT)
            return 0
        if not args.ticket_no or not str(args.ticket_no).isdigit():
            parser.error("请提供数字工单号，或使用 --ensure-browser")
        print(json.dumps(read_ticket(args.ticket_no, verbose=True), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, RuntimeError) as exc:
        print("[错误] %s" % exc, file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
