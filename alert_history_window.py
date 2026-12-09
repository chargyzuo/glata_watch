#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警群历史滚动时间窗口：检索下推、本地严格裁剪与引用 gate（独立 helper）。

本模块**不读取任何配置文件**，也不定义第二份权威配置默认值：
窗口长度（days）由中央实现（oncall_ai_summary / project_config 链路）注入；
函数签名上的 ``days=3`` 只是未传入时的调用层兜底，权威值以中央注入为准。

时间模型（单一约定，调用方与测试都按此理解）：
  - ``now``：本次运行固定一次的时刻，epoch 秒（float）；窗口 [start, now] 闭区间。
  - start = now - days * 86400 秒；end = now。
  - 时间字段支持：epoch 秒 / epoch 毫秒（数字或纯数字字符串，>1e12 判为毫秒）；
    朴素字符串 ``%Y-%m-%d %H:%M:%S`` / ``%Y-%m-%d %H:%M`` / ``%Y-%m-%d``；
    带偏移的 ISO8601（含 Z）。
  - 朴素字符串按 ``tz_offset_hours``（默认 +8，与 read_oncall_chat.iso_since 的
    +08:00 约定一致）解释；epoch 值本身是绝对时刻，不涉及时区换算。
  - 无法解析 / 缺失 / 空的时间戳：**保守不引用**（unknown_time），不得猜测。

边界语义：
  - 恰好等于 start 或 now 的消息在窗内（闭区间）。
  - 晚于 now 的消息（未来时间）拒绝。
  - 早于 start 的消息（超窗）拒绝，且不得进入上下文或被引用。
  - days 非法（负数、非数字、NaN、无穷）抛 ``InvalidWindowError``。
  - days=0 的业务含义（禁用 / 零长度窗）由中央冻结并在调用前决定；本模块只做
    算术：0 对应 [now, now] 零长度闭区间，模块自身不额外定义「0=禁用」或「0=全量」。

相关性：保留「直接主题相关」强特征筛选（错误码 / 证书 CN / 域名 / 同报告人），
泛化关键词单独命中不算相关；不把策略放宽为弱偶然提及。相关性判定器可由中央注入。
"""
import datetime
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

# 毫秒/秒分界：epoch 毫秒在 2001 年前后即超过 1e12，秒值不会达到该量级。
_MS_THRESHOLD = 1e12
_SECONDS_PER_DAY = 86400

_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)

# 摘要 / 上下文里告警引用的显式标识。只有带 alert-ref 标记、告警段内或命中
# 已知 accepted/rejected 池的标识才按告警引用审计；本单聊天自己的消息 ID / 时间不误伤。
ALERT_REF_MARKER = "alert-ref"
_ALERT_REF_RE = re.compile(r"\[alert-ref:(om_[A-Za-z0-9_]+)\]")
_MSG_ID_RE = re.compile(r"om_[A-Za-z0-9_]+")
_WALLCLOCK_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2}|Z)?")
_URL_RE = re.compile(r"https?://[^\s\]）)，、；\"']+")
# 分钟精度时间与秒级 epoch 比对时的容忍差（数据本身可能只到分钟）。
_TIME_TOLERANCE_SEC = 120
# 告警段标题关键词（提示词既有「五、告警参考来源」）。
_ALERT_SECTION_KEYWORDS = ("告警参考", "告警参考来源")


class InvalidWindowError(ValueError):
    """窗口参数非法：days 非有限数值、负数等。"""


# ---------- 时间解析 ----------

def _aware_from_naive(text: str, tz_offset_hours: int) -> datetime.datetime:
    naive = None
    for fmt in _TIME_FORMATS:
        try:
            naive = datetime.datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if naive is None:
        raise ValueError("unrecognized time format: %s" % text)
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    return naive.replace(tzinfo=tz)


def parse_epoch(value, tz_offset_hours: int = 8) -> Optional[float]:
    """把消息时间字段解析为 epoch 秒；无法解析返回 None（保守不引用）。

    支持 int / float / 纯数字字符串（秒或毫秒）、朴素本地时间字符串、ISO8601。
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 子类，显式排除
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"[+-]?\d+(\.\d+)?", text):
            try:
                num = float(text)
            except ValueError:
                return None
        else:
            try:
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                dt = datetime.datetime.fromisoformat(text)
                if dt.tzinfo is None:
                    dt = _aware_from_naive(value.strip(), tz_offset_hours)
                return dt.timestamp()
            except ValueError:
                try:
                    dt = _aware_from_naive(value.strip(), tz_offset_hours)
                    return dt.timestamp()
                except ValueError:
                    return None
    else:
        return None

    if math.isnan(num) or math.isinf(num):
        return None
    if abs(num) > _MS_THRESHOLD:
        num = num / 1000.0
    return num


def format_epoch(epoch: float, tz_offset_hours: int = 8) -> str:
    """epoch 秒 -> 展示用墙钟时间（带偏移），与既有 ``YYYY-MM-DD HH:MM:SS+08:00`` 风格一致。"""
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    dt = datetime.datetime.fromtimestamp(epoch, tz)
    base = dt.strftime("%Y-%m-%d %H:%M:%S")
    offset = dt.strftime("%z")
    return "%s%s:%s" % (base, offset[:-2], offset[-2:])


# ---------- 窗口 ----------

@dataclass(frozen=True)
class Window:
    chat_id: str
    days: float
    now_epoch: float
    start_epoch: float
    end_epoch: float
    tz_offset_hours: int

    def server_range_params(self) -> dict:
        """供服务器检索下推的起止参数（绝对值，epoch + ISO8601 双份）。

        中央接 CLI 时应把 ``start`` / ``end`` 作为检索条件下推，而不是拉全量后再裁。
        """
        return {
            "chat_id": self.chat_id,
            "start_epoch": self.start_epoch,
            "end_epoch": self.end_epoch,
            # CLI 的 ISO 8601 解析器要求 T；展示文本的空格格式不能直接发送。
            "start": format_epoch(self.start_epoch, self.tz_offset_hours).replace(" ", "T", 1),
            "end": format_epoch(self.end_epoch, self.tz_offset_hours).replace(" ", "T", 1),
        }

    def cli_range_args(self) -> list:
        """返回 lark-cli 支持的 ISO 8601 起止参数；本地仍严格按 epoch 裁剪。"""
        params = self.server_range_params()
        return ["--start", params["start"], "--end", params["end"]]


def _validate_days(days) -> float:
    if isinstance(days, bool) or not isinstance(days, (int, float)):
        raise InvalidWindowError("days 必须是数字；收到 %r" % (days,))
    num = float(days)
    if math.isnan(num) or math.isinf(num):
        raise InvalidWindowError("days 不能是 NaN / 无穷：%r" % (days,))
    if num < 0:
        raise InvalidWindowError("days 不能为负：%r" % (days,))
    return num


def build_window(chat_id: str, days=3, now=None, tz_offset_hours: int = 8) -> Window:
    """构建单次运行固定的滚动窗口。

    - ``now`` 注入便于测试；生产由中央传入 ``time.time()`` 或固定本次运行时刻。
    - ``days`` 权威值由中央注入；签名 3 仅为调用层兜底，模块内不读配置文件。
    - ``chat_id`` 为空时仍可构建窗，但服务器下推与群匹配应在中央侧先判空跳过。
    """
    if not isinstance(tz_offset_hours, int) or not (-12 <= tz_offset_hours <= 14):
        raise InvalidWindowError("tz_offset_hours 必须在 [-12, 14] 内：%r" % (tz_offset_hours,))
    days_num = _validate_days(days)
    now_epoch = time.time() if now is None else float(now)
    if math.isnan(now_epoch) or math.isinf(now_epoch):
        raise InvalidWindowError("now 不能是 NaN / 无穷：%r" % (now,))
    start_epoch = now_epoch - days_num * _SECONDS_PER_DAY
    return Window(
        chat_id=chat_id or "",
        days=days_num,
        now_epoch=now_epoch,
        start_epoch=start_epoch,
        end_epoch=now_epoch,
        tz_offset_hours=tz_offset_hours,
    )


# ---------- 时间 gate ----------

def classify_time(epoch: Optional[float], window: Window) -> str:
    """返回 in / before / after / unknown。闭区间判定。"""
    if epoch is None:
        return "unknown"
    if epoch < window.start_epoch:
        return "before"
    if epoch > window.end_epoch:
        return "after"
    return "in"


def clip_messages(messages, window: Window, time_field: str = "create_time"):
    """按窗口做本地严格裁剪。

    返回 ``(accepted, skipped)``：
      - accepted: 窗内消息，附带 ``_epoch``（epoch 秒）与 ``_time``（展示串）；
        只保留进入上下文所需字段，超窗 / 未来 / 缺时间条目不会出现在这里。
      - skipped: 被裁掉的条目，含 ``reason``（before / after / unknown_time）与原始时间。

    分页混合场景：服务器返回的页面可能跨边界，裁剪一律以本地 epoch 严格判定，
    不依赖页面排序或服务器是否已按时间过滤。
    """
    accepted: list[dict] = []
    skipped: list[dict] = []
    for raw in messages or []:
        if not isinstance(raw, dict):
            skipped.append({"reason": "unknown_time", "raw": raw})
            continue
        epoch = parse_epoch(raw.get(time_field), window.tz_offset_hours)
        status = classify_time(epoch, window)
        if status != "in":
            reason = {"before": "out_of_window", "after": "future_time",
                      "unknown": "unknown_time"}[status]
            entry = {
                "message_id": raw.get("message_id"),
                "reason": reason,
                "raw_time": raw.get(time_field),
                "url": raw.get("url"),
            }
            if epoch is not None:
                entry["_epoch"] = epoch
            skipped.append(entry)
            continue
        item = dict(raw)
        item["_epoch"] = epoch
        item["_time"] = format_epoch(epoch, window.tz_offset_hours)
        accepted.append(item)
    accepted.sort(key=lambda m: m["_epoch"])
    return accepted, skipped


# ---------- 相关性 gate（保留直接主题相关，不放宽为弱偶然提及） ----------

def _default_extract_features():
    """复用既有 ticket_history 的强特征抽取；缺模块时返回 None，走保守策略。"""
    try:
        import sys
        sys_path = os.path.dirname(os.path.abspath(__file__))
        if sys_path not in sys.path:
            sys.path.insert(0, sys_path)
        import ticket_history  # type: ignore
        return ticket_history.extract_features
    except Exception:
        return None


def _relevance_default(message: dict, context: dict, extract_features) -> bool:
    """强特征对齐：错误码 / 证书 CN / 域名 / 同报告人；泛化关键词单独命中不算。

    注意：告警都来自同一个告警参考群，群 ID 相等不能说明告警与本单直接相关，
    因此不把同群计入强特征（区别于历史工单召回里的同值班号群）。
    """
    if context is None:
        return False  # 无本单上下文，无法判断直接相关，保守不纳入
    if extract_features is None:
        return False
    cur = extract_features(" ".join([
        context.get("chat_text") or "", context.get("ticket_title") or ""]))
    cand = extract_features(message.get("content") or "")
    shared_err = bool(cur["errors"] & cand["errors"])
    shared_cert = bool(cur["certs"] & cand["certs"])
    shared_dom = bool(cur["domains"] & cand["domains"])
    reporter = (context.get("reporter") or "").strip()
    same_reporter = bool(reporter and reporter in (message.get("reporter") or ""))
    return shared_err or shared_cert or shared_dom or same_reporter


@dataclass
class ReferenceResult:
    accepted: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    window: Optional[Window] = None
    incomplete_reason: Optional[str] = None

    def accepted_ids(self) -> set:
        return {m.get("message_id") for m in self.accepted if m.get("message_id")}


def select_references(messages, window: Window, context: Optional[dict] = None,
                      relevance: Optional[Callable] = None,
                      feature_extractor=None, max_items: int = 10,
                      time_field: str = "create_time") -> ReferenceResult:
    """两级 gate：先时间裁剪，再相关性筛选。两道都是实际代码判定，不是提示词说明。

    - ``messages``：服务器分页拉回的原始消息列表（可跨页、可跨边界）。
    - ``context``：本单上下文 ``{chat_text, ticket_title, chat_id, reporter}``。
    - ``relevance``：中央可注入的相关性判定 ``relevance(message, context) -> bool``；
      不传则用默认强特征 gate。
    - ``max_items``：进入上下文的告警条数上限（中央可调）。
    """
    time_accepted, time_skipped = clip_messages(messages, window, time_field=time_field)
    extractor = feature_extractor or _default_extract_features()
    accepted: list[dict] = []
    rejected: list[dict] = list(time_skipped)

    for msg in time_accepted:
        if relevance is not None:
            is_rel = bool(relevance(msg, context))
        else:
            is_rel = _relevance_default(msg, context, extractor)
        if not is_rel:
            rejected.append({
                "message_id": msg.get("message_id"),
                "reason": "not_directly_relevant",
                "raw_time": msg.get(time_field),
                "url": msg.get("url"),
                "_epoch": msg.get("_epoch"),
            })
            continue
        accepted.append(msg)

    # 保留最新的 max_items 条；较早的告警降级为 rejected，不进上下文。
    accepted.sort(key=lambda m: m["_epoch"], reverse=True)
    if max_items and len(accepted) > max_items:
        accepted, overflow = accepted[:max_items], accepted[max_items:]
        for msg in overflow:
            rejected.append({
                "message_id": msg.get("message_id"),
                "reason": "capacity_overflow",
                "raw_time": msg.get(time_field),
                "url": msg.get("url"),
                "_epoch": msg.get("_epoch"),
            })
    accepted.sort(key=lambda m: m["_epoch"])
    return ReferenceResult(accepted=accepted, rejected=rejected, window=window)


# ---------- 引用 / 摘要 gate ----------

def _marker(message_id: str) -> str:
    return "[%s:%s]" % (ALERT_REF_MARKER, message_id)


def build_reference_block(accepted, window: Window) -> str:
    """把通过两级 gate 的告警序列化成上下文段落，每条带显式 ``[alert-ref:ID]`` 标记。

    序列化前再过一次 epoch gate：任何条目若此刻不在窗内，直接丢弃并记入跳过，
    防止下游把超窗条目写进提示词。标记里带 message_id，摘要审计据此按 ID 核验。
    """
    lines: list[str] = []
    kept: list[dict] = []
    for msg in accepted or []:
        epoch = msg.get("_epoch")
        if epoch is None:
            epoch = parse_epoch(msg.get("create_time"), window.tz_offset_hours)
        if classify_time(epoch, window) != "in":
            continue
        item = dict(msg)
        item["_epoch"] = epoch
        item["_time"] = format_epoch(epoch, window.tz_offset_hours)
        kept.append(item)

    if not kept:
        return "（告警参考：窗口内未召回与本单直接相关的告警消息）"

    for i, msg in enumerate(kept, 1):
        sender = (msg.get("sender") or {}).get("name") or "系统"
        body = " ".join((msg.get("content") or "").split())[:300]
        mid = msg.get("message_id") or "-"
        lines.append("%d. %s %s %s: %s"
                     % (i, msg["_time"], _marker(mid), sender, body or "-"))
        if msg.get("url"):
            lines.append("   告警链接：%s" % msg["url"])
    lines.append("（以上告警均在本单 %s ~ %s 窗口内，仅作辅助证据，不替代本单聊天记录）"
                 % (format_epoch(window.start_epoch, window.tz_offset_hours),
                    format_epoch(window.end_epoch, window.tz_offset_hours)))
    return "\n".join(lines)


def _scope_text(text: str, section_heading: Optional[str]) -> str:
    """确定需要审计时间 / 裸 ID / URL 的文本范围。

    - 显式 ``[alert-ref:ID]`` 标记行始终纳入；
    - 指定 ``section_heading`` 时只取该标题到下一标题之间的段落；
    - 未指定标题时自动识别含「告警参考」的标题段；都找不到则只剩标记行。
    本单聊天自己的时间 / 消息 ID 不在该范围内，不会被误判为告警引用。
    """
    lines = (text or "").splitlines()
    in_section = False
    scope: list[str] = []
    for line in lines:
        is_heading = line.lstrip().startswith("#")
        if is_heading:
            if section_heading:
                in_section = section_heading in line
            else:
                in_section = any(k in line for k in _ALERT_SECTION_KEYWORDS)
        if in_section or _ALERT_REF_RE.search(line):
            scope.append(line)
    return "\n".join(scope)


# 只豁免明确声明为本次查询范围的一对端点；不是按整行、更不是按时间值全局豁免。
_STAMP = _WALLCLOCK_RE.pattern
_WINDOW_LABEL = (r"(?:(?:查询|检索|统计|滚动|提供的|给定的|指定的|本轮|本次|时间|历史)"
                 r"(?:时间|历史)?窗口|(?:查询|检索|统计)(?:时间)?(?:范围|区间)|(?<!\w)窗口)")
_RANGE_PAIR = (rf"(?P<start>{_STAMP})[ \t]*(?:之?后[ \t]*)?(?:[、,，][ \t]*)?"
               rf"(?:截至|截止(?:到)?|至|到|~|～|—|–|→|-)[ \t]*(?P<end>{_STAMP})")
_WINDOW_RANGES = (
    re.compile(_WINDOW_LABEL + r"(?:内)?[ \t]*(?:为|是)?[ \t]*[：:,，(（\[]?[ \t]*(?:自|从)?[ \t]*" + _RANGE_PAIR),
    re.compile(_RANGE_PAIR + r"[ \t]*[)）\]]?[ \t]*的?[ \t]*" + _WINDOW_LABEL + r"内"),
    re.compile(r"(?:^|(?<=[\n。；;：:，,]))[ \t]*(?:自|从)[ \t]*" + _RANGE_PAIR +
               r"(?=[ \t]*(?:期间|内)?[ \t]*[，,：:]?[ \t]*(?:未召回|未检索到|未查询到)[^。；;\n]{0,16}告警)"),
)
# 单个显示端点必须有明确的范围角色；裸时间或“告警发生于”走普通事件审计。
_SINGLE_BOUNDARIES = (
    ('start_epoch', re.compile(_WINDOW_LABEL + rf"[ \t]*(?:起点|开始(?:时间)?|起始(?:时间)?|下界)[：:为是 \t]*(?P<value>{_STAMP})")),
    ('end_epoch', re.compile(_WINDOW_LABEL + rf"[ \t]*(?:终点|末尾|截至|截止(?:时间)?|结束(?:时间)?|上界)[：:为是 \t]*(?P<value>{_STAMP})")),
    ('end_epoch', re.compile(rf"以[ \t]*(?P<value>{_STAMP})[ \t]*为基准[，,的 \t]*(?=告警参考群|滚动)")),
    ('start_epoch', re.compile(rf"告警参考群仅采用[ \t]*(?P<value>{_STAMP})[ \t]*之后的消息")),
)


def _boundary_matches(text, endpoint, tz):
    epoch = parse_epoch(text, tz)
    if epoch is None:
        return False
    # 边界按文字自身的显示精度比较；不能沿用事件匹配的两分钟容差。
    unit = 1 if re.search(r"[ T]\d{2}:\d{2}:\d{2}", text) else 60
    return math.floor(epoch / unit) == math.floor(endpoint / unit)


def _event_time_scope(scope, window, tz):
    if window is None:
        return scope
    # Markdown 加粗或行内代码不改变一个时间是不是窗口边界；只规范化时间审计副本。
    scope = re.sub(r'[*`]', ' ', scope)

    def remove_range(match):
        if (_boundary_matches(match['start'], window.start_epoch, tz)
                and _boundary_matches(match['end'], window.end_epoch, tz)):
            return ' '  # 此模式只能消费范围标签、连接词和两个端点，不能吞掉同句中的事件。
        return match[0]
    for pattern in _WINDOW_RANGES:
        scope = pattern.sub(remove_range, scope)
    for endpoint, pattern in _SINGLE_BOUNDARIES:
        bound = getattr(window, endpoint)
        scope = pattern.sub(lambda m: ' ' if _boundary_matches(m['value'], bound, tz) else m[0], scope)
    return scope


def _match_epoch(epoch: float, pairs: list) -> Optional[dict]:
    """在 (epoch, item) 列表里按容差找命中；返回条目或 None。"""
    for ref_epoch, item in pairs:
        if ref_epoch is not None and abs(ref_epoch - epoch) <= _TIME_TOLERANCE_SEC:
            return item
    return None


def _dedup(rows: list[dict]) -> list[dict]:
    seen = set()
    out: list[dict] = []
    for row in rows:
        key = (row.get("cite"), row.get("kind"), row.get("reason"))
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def audit_summary(summary_text: str, result: ReferenceResult,
                  alert_chat_id: Optional[str] = None,
                  section_heading: Optional[str] = None,
                  tz_offset_hours: int = 8) -> dict:
    """审计摘要里的告警引用，只审告警范围，不拦本单聊天时间 / 消息 ID。

    审计对象：
      1. 显式 ``[alert-ref:ID]`` 标记（全局）；
      2. 告警段 / 标记行内的链接：命中 accepted / rejected 池按池判定；
         链接指向告警群但不在池内 -> ``not_in_context``；其他链接忽略；
      3. 告警段 / 标记行内的裸消息 ID：仅当命中已知池才判定，否则忽略；
      4. 告警段 / 标记行内的墙钟时间：按 epoch 容差（分钟 / 秒 / 偏移归一）匹配。

    返回 ``{"ok", "approved", "blocked", "rejected"}``：
      - ``approved``：``{cite, kind, match}``，命中窗内直接相关条目；
      - ``blocked``：``{cite, kind, reason}``，reason ∈
        out_of_window / future_time / unknown_time / not_in_context /
        not_directly_relevant / capacity_overflow；
      - ``rejected`` 为 ``blocked`` 的兼容别名。
    """
    accepted = result.accepted
    rejected = result.rejected
    acc_by_id = {m.get("message_id"): m for m in accepted if m.get("message_id")}
    rej_by_id = {r.get("message_id"): r for r in rejected if r.get("message_id")}
    acc_by_url = {m.get("url"): m for m in accepted if m.get("url")}
    rej_by_url = {r.get("url"): r for r in rejected if r.get("url")}
    acc_epochs = [(m.get("_epoch"), m) for m in accepted if m.get("_epoch") is not None]
    rej_epochs = [(r.get("_epoch"), r) for r in rejected if r.get("_epoch") is not None]

    approved: list[dict] = []
    blocked: list[dict] = []
    text = summary_text or ""
    scope = _scope_text(text, section_heading)

    # 1) 显式标记：全局审计。
    for mid in _ALERT_REF_RE.findall(text):
        if mid in acc_by_id:
            approved.append({"cite": mid, "kind": "alert_ref", "match": "message_id"})
        elif mid in rej_by_id:
            blocked.append({"cite": mid, "kind": "alert_ref",
                            "reason": rej_by_id[mid]["reason"]})
        else:
            blocked.append({"cite": mid, "kind": "alert_ref", "reason": "not_in_context"})

    # 2) 链接：池内链接按池判定；告警群未知链接拒绝；其他链接忽略。
    for url in _URL_RE.findall(scope):
        if url in acc_by_url:
            approved.append({"cite": url, "kind": "alert_url", "match": "url"})
        elif url in rej_by_url:
            blocked.append({"cite": url, "kind": "alert_url",
                            "reason": rej_by_url[url]["reason"]})
        elif alert_chat_id and alert_chat_id in url:
            blocked.append({"cite": url, "kind": "alert_url", "reason": "not_in_context"})

    # 3) 裸消息 ID：只在已知池内判定，本单自己的 ID 忽略；标记内 ID 已在上一步处理。
    bare_scope = _ALERT_REF_RE.sub("", scope)
    for mid in _MSG_ID_RE.findall(bare_scope):
        if mid in acc_by_id:
            approved.append({"cite": mid, "kind": "message_id", "match": "message_id"})
        elif mid in rej_by_id:
            blocked.append({"cite": mid, "kind": "message_id",
                            "reason": rej_by_id[mid]["reason"]})

    # 4) 墙钟时间：epoch 容差归一化匹配；段内无匹配则忽略，不臆测归属。
    for cite in _WALLCLOCK_RE.findall(_event_time_scope(scope, result.window, tz_offset_hours)):
        epoch = parse_epoch(cite, tz_offset_hours)
        if epoch is None:
            continue
        if _match_epoch(epoch, acc_epochs):
            approved.append({"cite": cite, "kind": "alert_time", "match": "time"})
            continue
        hit_rej = _match_epoch(epoch, rej_epochs)
        if hit_rej:
            blocked.append({"cite": cite, "kind": "alert_time",
                            "reason": hit_rej["reason"]})

    approved = _dedup(approved)
    blocked = _dedup(blocked)
    return {"ok": not blocked, "approved": approved, "blocked": blocked,
            "rejected": blocked}


def strip_blocked_references(summary_text: str, blocked: list[dict]) -> str:
    """从摘要文本中摘除被 gate 拒绝的告警引用，返回清洗后的文本。

    中央可二选一：``ok=False`` 时直接阻止落盘；或落盘本函数返回的 ``cleaned``，
    并在报告里注明哪些告警引用已被移除。
    """
    out = summary_text or ""
    for item in blocked or []:
        cite, kind = item.get("cite"), item.get("kind")
        if not cite:
            continue
        if kind == "alert_ref":
            out = out.replace(_marker(cite), "")
        elif kind == "alert_url":
            out = out.replace(cite, "")
            out = re.sub(r"^\s*告警链接：\s*(?:\n|$)", "", out, flags=re.M)
        elif kind in ("alert_time", "message_id"):
            out = out.replace(cite, "")
    out = re.sub(r"\[alert-ref:\s*\]", "", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def gate_summary(summary_text: str, result: ReferenceResult, **kwargs) -> dict:
    """落盘 / 回传前的硬 gate：返回审计结果 + 清洗后文本。

    - ``ok`` 为 False 时，``blocked`` 是必须阻止或摘除的引用清单；
    - ``cleaned`` 为摘除 blocked 引用后的文本，供中央选择落盘；
    - 本函数只做代码判定，不联网、不调 AI。
    """
    audit = audit_summary(summary_text, result, **kwargs)
    audit["cleaned"] = strip_blocked_references(summary_text, audit["blocked"])
    audit["ok"] = not audit["blocked"]
    return audit
