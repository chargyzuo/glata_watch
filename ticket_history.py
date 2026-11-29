#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地历史工单召回：找出与本单可能是同一问题的历史工单。

数据来源都是本机已有文件，不联网、无第三方依赖：
  - glata_messages.jsonl      Glata 通知卡片（含工单标题、描述、地点、报告人、详情链接）
  - .ticket_cache.json        工单页元数据（chat_id / 转人工时间 / 详情 URL）
  - oncall_chats/*_summary.md 历史 AI 分析报告（按报告头里的群 chat_id 建索引）

任何一步失败都返回空结果，绝不影响主流程。GLATA_WATCH_BASE 可覆盖根目录（便于回归）。
"""
import glob
import json
import os
import re
import time
from datetime import datetime

BASE_DIR = os.environ.get("GLATA_WATCH_BASE") or os.path.dirname(os.path.abspath(__file__))
ONCALL_DIR = os.path.join(BASE_DIR, "oncall_chats")
MESSAGES_PATH = os.path.join(BASE_DIR, "glata_messages.jsonl")
CACHE_PATH = os.path.join(BASE_DIR, ".ticket_cache.json")
INSIGHTS_PATH = os.path.join(ONCALL_DIR, ".ticket_insights.jsonl")

MAX_CANDIDATES = 3
MIN_SCORE = 24
SUMMARY_EXCERPT = 420

# 闭集症状词表：只做粗粒度对齐，不承担语义判断
KEYWORDS = [
    "谷歌", "google", "drive", "gmail", "证书", "私密连接", "hsts", "ssl", "tls",
    "代理", "无痕", "vpn", "飞连", "swg", "zscaler", "dns", "解析", "丢包",
    "wifi", "无线", "有线", "网速", "登录", "密码", "账号", "权限", "打印机",
    "邮件", "outlook", "teams", "slack", "office", "激活", "安装", "蓝屏", "重启",
]

TICKET_LINK_RE = re.compile(r"serviceTicket/detail/(\d+)")
ERR_RE = re.compile(r"(?:NET::)?ERR_[A-Z0-9_]+")
CERT_CN_RE = re.compile(r"\*\.(?:[a-z0-9-]+\.)+[a-z]{2,}")
DOMAIN_RE = re.compile(r"\b(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|tv|info|me|app|dev)\b")
SUMMARY_GROUP_RE = re.compile(r"群[:：]\s*(.*?)\s*\((oc_[0-9a-z]+)\)")


def _read_text(path, limit=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit) if limit else f.read()
    except OSError:
        return ""


def _field(content, name):
    """从卡片正文取 **字段：**值；值可跨行，遇到下一个 **字段** 结束。"""
    m = re.search(r"\*\*%s[：:]\*\*\s*(.*?)(?=\n\*\*|\Z)" % name, content, re.S)
    if not m:
        return ""
    return " ".join(m.group(1).split())[:400]


def parse_cards(path=MESSAGES_PATH):
    """解析所有工单通知卡片，按工单号去重，保留信息最全的一条。"""
    cards = {}
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return cards
    with fh:
        for line in fh:
            if "serviceTicket/detail/" not in line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            content = msg.get("content") or ""
            m = TICKET_LINK_RE.search(content)
            if not m:
                continue
            tno = m.group(1)
            item = {
                "ticket_no": tno,
                "title": _field(content, "工单标题"),
                "desc": _field(content, "描述"),
                "location": _field(content, "地点"),
                "reporter": _field(content, "报告人"),
                "create_time": msg.get("create_time") or "",
                "url": "https://glata.bytedance.com/ens/engineer/serviceTicket/detail/%s" % tno,
                "raw": content[:2000],
            }
            old = cards.get(tno)
            if old is None or len(item["desc"]) + len(item["title"]) > len(old["desc"]) + len(old["title"]):
                cards[tno] = item
    return cards


def load_ticket_meta():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def index_summaries():
    """chat_id -> 历史分析报告路径；同一群取最新。"""
    idx = {}
    for path in glob.glob(os.path.join(ONCALL_DIR, "*_summary.md")):
        head = _read_text(path, 1200)
        m = SUMMARY_GROUP_RE.search(head)
        cid = m.group(2) if m else None
        if not cid:
            m2 = re.match(r"(oc_[0-9a-z]+)_summary\.md", os.path.basename(path))
            cid = m2.group(1) if m2 else None
        if not cid:
            continue
        if cid not in idx or os.path.getmtime(path) > os.path.getmtime(idx[cid]):
            idx[cid] = path
    return idx


def summary_excerpt(path):
    """优先取「判断/结论」小节，退化为正文前段。"""
    text = _read_text(path)
    if not text:
        return ""
    body = text.split("---\n\n", 1)[-1]
    for key in ("判断", "结论", "与历史工单", "建议动作"):
        m = re.search(r"#+\s*[一二三四五六七八九十、]*\s*%s[^\n]*\n(.*?)(?=\n#+\s|\Z)" % key, body, re.S)
        if m and m.group(1).strip():
            body = m.group(1)
            break
    return " ".join(body.split())[:SUMMARY_EXCERPT]


def extract_features(text):
    raw = text or ""
    low = raw.lower()
    # NET:: 前缀只是 Chrome 展示格式，归一化后再比对
    errs = {e.upper().replace("NET::", "") for e in ERR_RE.findall(raw)}
    certs = {c.lower() for c in CERT_CN_RE.findall(low)}
    domains = {d.lower() for d in DOMAIN_RE.findall(low)}
    # 按后缀过滤会大面积误召回的通用域名（含其子域）
    generic = ("bytedance.com", "larkoffice.com", "feishu.cn", "google.com", "gstatic.com")
    domains = {d for d in domains if not d.endswith(generic)}
    if "drive.google.com" in low:
        domains.add("drive.google.com")
    kws = {k for k in KEYWORDS if k in low}
    return {"errors": errs, "certs": certs, "domains": domains, "keywords": kws}


def _days_between(a, b):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return abs((datetime.strptime(a, fmt) - datetime.strptime(b, fmt)).days)
        except (ValueError, TypeError):
            continue
    return None


def _city(location):
    parts = (location or "").split("-")
    return parts[2].strip() if len(parts) >= 3 else ""


def recall(chat_text, ticket=None, chat_id=None, now=None):
    """返回候选历史工单列表，按相似度降序，最多 MAX_CANDIDATES 条。"""
    ticket = ticket or {}
    cards = parse_cards()
    meta = load_ticket_meta()
    summaries = index_summaries()

    cur_feat = extract_features(" ".join([chat_text or "", ticket.get("ticket_title") or ""]))
    cur_city = _city(ticket.get("location") or "")
    cur_reporter = (ticket.get("reporter_name") or "").strip()
    if not cur_reporter and chat_text:
        m = re.search(r"转人工", chat_text)
        cur_reporter = ""
    now_str = now or time.strftime("%Y-%m-%d %H:%M:%S")

    results = []
    for tno, card in cards.items():
        if str(tno) == str(ticket.get("ticket_no") or ""):
            continue
        cand_feat = extract_features(" ".join([card["title"], card["desc"], card["raw"]]))
        cand_meta = meta.get(str(tno)) or {}
        cand_chat = cand_meta.get("chat_id")
        cand_time = (cand_meta.get("transfer_time") or card["create_time"] or "")[:19]
        spath = summaries.get(cand_chat) if cand_chat else None
        # 卡片正文通常没有证书/错误码，历史分析报告才是结案证据；命中任一卡片特征才读报告
        if spath and (cand_feat["errors"] or cand_feat["certs"] or cand_feat["domains"]
                      or cand_feat["keywords"] or cand_chat == chat_id or cur_reporter):
            sfeat = extract_features(_read_text(spath, 8000))
            cand_feat = {k: cand_feat[k] | sfeat[k] for k in cand_feat}

        score, hits = 0, []
        if chat_id and cand_chat and cand_chat == chat_id:
            score += 40
            hits.append("同一值班号群")
        shared_err = cur_feat["errors"] & cand_feat["errors"]
        if shared_err:
            score += min(48, 24 * len(shared_err))
            hits.append("错误码 " + "/".join(sorted(shared_err)))
        shared_cert = cur_feat["certs"] & cand_feat["certs"]
        if shared_cert:
            score += 24
            hits.append("证书 CN " + "/".join(sorted(shared_cert)))
        shared_dom = cur_feat["domains"] & cand_feat["domains"]
        if shared_dom:
            score += min(24, 12 * len(shared_dom))
            hits.append("域名 " + "/".join(sorted(shared_dom)))
        shared_kw = cur_feat["keywords"] & cand_feat["keywords"]
        if shared_kw:
            score += min(15, 3 * len(shared_kw))
            hits.append("关键词 " + "/".join(sorted(shared_kw)))
        if cur_reporter and cur_reporter in (card["reporter"] or ""):
            score += 18
            hits.append("同一报告人")
        if cur_city and _city(card["location"]) == cur_city:
            score += 6
            hits.append("同一城市")
        days = _days_between(cand_time, now_str)
        if days is not None:
            score += 12 if days <= 3 else 8 if days <= 7 else 4 if days <= 30 else 0

        # 光靠泛化关键词和同城不足以下结论，必须有强特征（错误码/证书/域名/同群/同报告人）
        strong = (bool(chat_id and cand_chat == chat_id)
                  or bool(cur_reporter and cur_reporter in (card["reporter"] or ""))
                  or bool(shared_err or shared_cert or shared_dom))
        if score < MIN_SCORE or not strong:
            continue
        results.append({
            "ticket_no": "IT-%s" % tno,
            "title": card["title"],
            "time": cand_time,
            "location": card["location"],
            "reporter": card["reporter"],
            "url": card["url"],
            "score": score,
            "hits": hits,
            "summary_path": spath,
            "summary": summary_excerpt(spath) if spath else "",
        })
    results.sort(key=lambda x: (-x["score"], x["time"]))
    return results[:MAX_CANDIDATES]


def build_block(chat_text, ticket=None, chat_id=None):
    """生成给提示词的历史工单段落；无候选时明确说明未召回。"""
    cands = recall(chat_text, ticket=ticket, chat_id=chat_id)
    if not cands:
        return "（本地未召回到可能同问题的历史工单）"
    lines = []
    for i, c in enumerate(cands, 1):
        lines.append("%d. %s｜%s｜%s｜%s｜相似度 %d（%s）"
                     % (i, c["ticket_no"], c["title"] or "-", c["time"], c["location"] or "-",
                        c["score"], "；".join(c["hits"]) or "时间窗相近"))
        lines.append("   工单链接：%s" % c["url"])
        if c["summary"]:
            lines.append("   历史分析（本地报告，%s）：%s"
                         % (os.path.basename(c["summary_path"]), c["summary"]))
    return "\n".join(lines)


def register_insight(ticket, chat_id=None, chat_text=None):
    """把本单强特征落一条本地索引；失败不影响主流程。"""
    ticket = ticket or {}
    try:
        feat = extract_features(" ".join([chat_text or "", ticket.get("ticket_title") or ""]))
        rec = {
            "ticket_no": ticket.get("ticket_no"),
            "chat_id": chat_id,
            "title": ticket.get("ticket_title"),
            "location": ticket.get("location"),
            "reporter": ticket.get("reporter_name"),
            "errors": sorted(feat["errors"]),
            "certs": sorted(feat["certs"]),
            "domains": sorted(feat["domains"]),
            "keywords": sorted(feat["keywords"]),
            "ts": time.time(),
        }
        os.makedirs(ONCALL_DIR, exist_ok=True)
        with open(INSIGHTS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False
