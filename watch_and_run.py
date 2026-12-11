#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
全流程自动触发（阶段1 → 阶段2 → 阶段3）。

手动启动后常驻：轮询 Glata 私聊，发现新的「@我 新工单」卡片就自动：
  1. 解析工单号 → 工单页读取 chat_id / 转人工时间
  2. 精确拉取本次 IT 值班号聊天记录 → 图片本地 OCR
  3. 并发调用 doubao cli，落盘 _summary.md
可选工单增强提示：-at 仅人工工单，-at all 含告警；机器人 @本人并电话加急。

用法:
  python3 watch_and_run.py                    # 常驻，2s 轮询，只处理启动后新到的卡片
  python3 watch_and_run.py --once             # 只跑一轮（自测用）
  python3 watch_and_run.py --run-existing     # 启动时把已有未处理卡片也补跑一遍
  python3 watch_and_run.py --interval 30      # 30s 轮询
  python3 watch_and_run.py --no-ocr --model <模型名>

退出：Ctrl+C
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import read_oncall_chat as core
from ai_task_guard import task_key, atomic_text, read_json, StateError, completed_report
from project_config import get_ai_model, get_startup_settings, is_valid_model_name

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AI_SCRIPT = os.path.join(BASE_DIR, "oncall_ai_summary.py")
STATE_PATH = os.path.join(core.ONCALL_DIR, ".watch_state.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")
PY = sys.executable or "python3"

RETRY_MAX = 6        # 定位不到值班号群时最多重试次数
RETRY_GAP = 300      # 每次重试间隔（秒），等 Glata 把人拉进群
RETRY_CARD_BATCH = 12  # 一轮只按 ID 补取少量已登记的旧卡片，不翻查无关历史。


_idle_rounds = 0   # 连续空转轮数，用于日志降频


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, "watch-%s.log" % datetime.date.today().isoformat())
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------- 状态 ----------

def load_state():
    # 损坏状态不能当成全新部署并清空，否则会丢失已完成任务和重复触发。
    state = read_json(STATE_PATH)
    state.setdefault("seen", [])
    state.setdefault("pending", {})
    state.setdefault("tasks", {})
    if (not isinstance(state["seen"], list) or not isinstance(state["pending"], dict)
            or not isinstance(state["tasks"], dict)):
        raise StateError("监控去重状态字段无效，未清空覆盖")
    return state


def save_state(s):
    try:
        os.makedirs(core.ONCALL_DIR, exist_ok=True)
        atomic_text(STATE_PATH, json.dumps(s, ensure_ascii=False, indent=2) + "\n")
    except Exception as e:
        log("[warn] 状态写入失败: %s" % e)


# ---------- 取新卡片 ----------

def fetch_cards(runner, page_size=50, notifier=None):
    """共用一次最新页拉取：分析仍筛人工卡片，提醒按独立模式筛选。"""
    msgs = core.fetch_chat_messages(runner, core.CHAT_ID, page_size=page_size)
    if not msgs:
        runner.reset()
        raise RuntimeError("拉取返回 0 条消息，疑似 lark-cli 会话异常，已重置后重试")
    if notifier:
        try:
            notifier.observe(msgs)
            notifier.poll()
        except Exception as exc:
            log("[notify_error] 提醒状态处理失败（%s），本轮不拨打，继续原有分析" % type(exc).__name__)
    cards = [m for m in msgs if core.is_target_card(m)]
    alerts = [m for m in msgs if core.is_alert_card(m)]
    if alerts:
        log("[scan] 忽略 %d 条 @我 的告警卡片（不进入 AI 分析）" % len(alerts))
    cards.sort(key=core.position, reverse=True)
    return cards


# ---------- 定位值班号 ----------

def locate_group(runner, card, cache):
    """返回 (group, cache, info, reason)；group 为 None 表示定位失败或可忽略。

    唯一路径：卡片工单号 -> 工单页权威 chat_id / 转人工时间，不猜群名。
    reason 分类：
      - ticket_page       工单页取到值班号会话；
      - alert_ticket      告警工单，确无值班号，可忽略；
      - resolved_no_session 页面经确认的明确无会话标记，可忽略；
      - no_ticket_no      卡片缺工单号，可忽略；
      - ticket_page_failed 授权/加载/解析失败，必须重试，不可跳过。
    """
    info = core.parse_card(card.get("content", ""), card.get("mentions") or [])

    tno = info.get("ticket_no")
    if tno:
        # 积压工单重新核对当前页面，不能续用旧轮次的会话或关闭状态。
        tmeta = core.ticket_info(tno, force=True) if card.get("_retry") else core.ticket_info(tno)
        if tmeta:
            info.update(ticket_metadata_loaded=True,
                        form_type=(tmeta.get("form_type") or "").strip(),
                        alert_only=bool(tmeta.get("alert_only")))
        if tmeta and tmeta.get("alert_only"):
            return None, cache, info, "alert_ticket"
        if tmeta and (tmeta.get("explicit_no_session") or tmeta.get("no_session")) \
                and not tmeta.get("chat_id"):
            info["transfer_time"] = tmeta.get("transfer_time")
            info["session_end_time"] = tmeta.get("session_end_time")
            info["closed"] = bool(tmeta.get("closed"))
            info["closure_type"] = tmeta.get("closure_type")
            info["no_session_reason"] = tmeta.get("no_session_reason")
            return None, cache, info, "resolved_no_session"
        if tmeta and tmeta.get("chat_id"):
            info["transfer_time"] = tmeta.get("transfer_time")
            info["session_end_time"] = tmeta.get("session_end_time")
            info["closed"] = bool(tmeta.get("closed"))
            info["closure_type"] = tmeta.get("closure_type")
            info.update({k:tmeta[k] for k in ('session_start_time','start_source') if tmeta.get(k)})
            log("[ticket] %s -> %s (%s %s%s)"
                % (tno, tmeta["chat_id"], core.start_label(info), core.round_start(info),
                   (", 已结束: %s" % tmeta.get("closure_type")) if tmeta.get("closed") else ""))
            return ({"chat_id": tmeta["chat_id"], "name": "工单页直取"},
                    cache, info, "ticket_page")

    rname, rid = info.get("reporter_name"), info.get("reporter_open_id")
    if not tno:
        return None, cache, info, "no_ticket_no"
    failure = core.ticket_failure(tno) or {}
    info["ticket_fail_reason"] = failure.get("reason")
    return None, cache, info, "ticket_page_failed"


# ---------- 后台 AI 任务 ----------

def start_ai_job(chat_id, args, since=None, analysis_key=None, ticket=None):
    """把阶段3 拉成独立后台进程，主循环不再等它。输出落 ai-<chat>-<时间>.log。"""
    cmd = [PY, AI_SCRIPT, "--chat-id", chat_id]
    if analysis_key:
        cmd += ["--task-key", analysis_key]
    if since:
        cmd += ["--since", since]
    if args.limit is not None:
        cmd += ["--limit", str(args.limit)]
    if args.no_ocr:
        cmd += ["--no-ocr"]
    if args.no_session:
        cmd += ["--no-session"]
    cmd += ["--model", args.model, "--timeout", str(args.timeout)]
    os.makedirs(LOG_DIR, exist_ok=True)
    tag = datetime.datetime.now().strftime("%H%M%S")
    log_path = os.path.join(LOG_DIR, "ai-%s-%s.log" % (chat_id, tag))
    fh = open(log_path, "w", encoding="utf-8")
    try:
        if ticket:
            context = {k: str(ticket[k])[:1024] for k in ("ticket_no", "ticket_title", "reporter_name", "start_source", "session_start_time")
                       if ticket.get(k)}
            cmd.append("--ticket-context-stdin")
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as metadata:
                json.dump(context, metadata, ensure_ascii=False)
                metadata.seek(0)
                p = subprocess.Popen(cmd, stdin=metadata, stdout=fh, stderr=subprocess.STDOUT,
                                     text=True, start_new_session=True, cwd=BASE_DIR)
        else:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                 text=True, start_new_session=True, cwd=BASE_DIR)
    except Exception:
        fh.close()
        raise
    return {"p": p, "fh": fh, "log_path": log_path, "chat_id": chat_id,
            "task_key": analysis_key, "report_key": analysis_key or chat_id,
            "started": time.time(), "forced": False}


def collect_jobs(jobs, state, args):
    """回收已结束的后台分析，更新 seen / pending。"""
    for mid, j in list(jobs.items()):
        rc = j["p"].poll()
        if rc is None:
            if time.time() - j["started"] > args.timeout + 180:
                log("[timeout] %s 超过 %ds 未结束，终止" % (j["chat_id"], args.timeout + 180))
                j["forced"] = True
                try:
                    # 子任务以独立进程组启动；同时停止同组 CLI，避免残留导致下次重复执行。
                    os.killpg(j["p"].pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                rc = j["p"].poll()
                if rc is None:
                    continue
            else:
                continue
        try:
            j["fh"].close()
        except Exception:
            pass
        jobs.pop(mid, None)
        elapsed = time.time() - j["started"]
        key = j.get("task_key") or state["pending"].get(mid, {}).get("task_key")
        task = state.setdefault("tasks", {}).get(key)
        done = rc == 0 and not j["forced"]
        report = None
        if key and (done or j["forced"]):
            try:
                report = completed_report(core.ONCALL_DIR, key)
            except (StateError, OSError):
                log("[warn] 分析完成凭据无法核验，未标记完成")
            done = bool(report)
            if rc == 0 and not done:
                rc = 10
        if task:
            task["status"] = "done" if done else "retry"
        if done:
            log("[done] %s 分析完成，耗时 %.1fs" % (j["chat_id"], elapsed))
            if mid not in state["seen"]:
                state["seen"].append(mid)
            state["pending"].pop(mid, None)
            log("[file] %s" % os.path.join(core.ONCALL_DIR, "%s_summary.md" % j.get("report_key", j["chat_id"])))
        elif rc in (8, 9) and not j["forced"]:
            previous = state["pending"].get(mid, {})
            wait = 10 if rc == 9 else RETRY_GAP
            state["pending"][mid] = dict(previous, next_retry=time.time() + wait,
                                         fail_reason="group_unreadable" if rc == 8 else "task_busy")
            state["pending"][mid].pop("state", None)
            if rc == 8:
                log("[pending] 值班号群暂不可读（230002），%ds 后复查工单页面；不标记完成、不扣失败次数" % wait)
            else:
                log("[wait] 同一轮工单的旧 AI 仍在运行，10s 后检查，不重复调用")
        else:
            n = state["pending"].get(mid, {}).get("retry", 0) + 1
            log("[fail] %s 分析失败 (rc=%s, %.1fs)，第 %d 次，日志 %s"
                % (j["chat_id"], rc, elapsed, n, j["log_path"]))
            if n >= RETRY_MAX:
                log("[giveup] %s 连续失败 %d 次，放弃" % (j["chat_id"], n))
                if mid not in state["seen"]:
                    state["seen"].append(mid)
                if task:
                    task["status"] = "giveup"
                state["pending"].pop(mid, None)
            else:
                state["pending"][mid] = {"retry": n, "next_retry": time.time() + 120,
                                         "task_key": key,
                                         "at": state["pending"].get(mid, {}).get("at")}
        save_state(state)


# ---------- 主循环 ----------

def recover_retry_cards(runner, state, retry_ids, current_ids, now):
    """按已登记的消息 ID 找回翻出最新页的卡片，不喂给提醒器。"""
    pending = state["pending"]
    missing = sorted(set(retry_ids) - current_ids,
                     key=lambda mid: (pending[mid].get("next_retry", 0), mid))[:RETRY_CARD_BATCH]
    if not missing:
        return []
    mids = [mid for mid in missing if re.fullmatch(r"om_[A-Za-z0-9_]+", mid)]
    cards = []
    try:
        if mids:
            response = runner.call(["im", "+messages-mget", "--message-ids", ",".join(mids),
                                    "--no-reactions", "--format", "json"], timeout=25)
            allowed = set(mids)
            cards = [m for m in response["data"]["messages"] if isinstance(m, dict)
                     and m.get("message_id") in allowed and m.get("chat_id") == core.CHAT_ID
                     and not m.get("deleted") and core.is_target_card(m)]
    except Exception as exc:
        log("[warn] 暂时无法按 ID 补取待重试卡片（%s），保留原重试次数" % type(exc).__name__)
    found = {m["message_id"] for m in cards}
    if found:
        log("[recover] 按消息 ID 取回 %d 张已登记卡片，不补发提醒" % len(found))
    unavailable = set(missing) - found
    if unavailable:
        for mid in unavailable:
            pending[mid]["next_retry"] = now + RETRY_GAP
        save_state(state)
        log("[pending] %d 张旧卡片暂不可复核，保留待重试、%ds 后再查" % (len(unavailable), RETRY_GAP))
    return cards


def retry_is_due(mid, row, seen, jobs, now):
    return (mid not in seen and mid not in jobs and row.get("state") != "running"
            and row.get("next_retry", 0) <= now
            and (row.get("fail_reason") in (core.TICKET_FAIL_LOGIN, "group_unreadable", "report_state_invalid")
                 or row.get("retry", 0) < RETRY_MAX))


def process_new(runner, cache, args, state, jobs, baseline_only=False, notifier=None):
    """处理所有未处理的卡片；baseline_only=True 时只登记不执行。"""
    global _idle_rounds
    try:
        cards = fetch_cards(runner, notifier=notifier)
    except Exception:
        # 当最新页暂不可读时，已登记且到期的卡片仍可走独立的按 ID 读取。
        now = time.time()
        if baseline_only or not any(retry_is_due(mid, row, state["seen"], jobs, now)
                                    for mid, row in state["pending"].items()):
            raise
        log("[warn] 最新页读取失败；本轮仅复核到期的已登记卡片")
        cards = []
    seen_ids = set(state["seen"])
    current_ids = {c.get("message_id") for c in cards}
    todo = [c for c in cards
            if c.get("message_id") not in seen_ids
            and c.get("message_id") not in state["pending"]
            and c.get("message_id") not in jobs]
    # 之前待定（Glata 还没拉进群）的卡片，到重试时间才重新尝试；正在后台跑的不重投
    now = time.time()
    retry_ids = [k for k, v in state["pending"].items()
                 if retry_is_due(k, v, seen_ids, jobs, now)]
    if baseline_only:
        state["seen"] = list({c.get("message_id") for c in cards} | set(state["seen"]))
        save_state(state)
        log("[baseline] 已登记 %d 张存量卡片，只处理之后新到的" % len(cards))
        return cache

    retry_cards = [c for c in cards if c.get("message_id") in retry_ids]
    recovered = recover_retry_cards(runner, state, retry_ids, current_ids, now)
    due_ids = set(retry_ids)
    recovered_ids = {c["message_id"] for c in recovered}
    by_id = {c["message_id"]: dict(c, _retry=True) if c["message_id"] in due_ids else c
             for c in todo + retry_cards + recovered}
    todo = sorted(by_id.values(), key=core.position, reverse=True)

    if not todo:
        _idle_rounds += 1
        # 空转日志降频：2 秒一轮的话每秒都写会把日志撑到几十 MB
        if _idle_rounds == 1 or _idle_rounds % 30 == 0:
            log("[scan] 空闲 %d 轮，无新卡片（最新 %s）"
                % (_idle_rounds, (cards[0].get("create_time") if cards else None) or "-"))
        return cache

    _idle_rounds = 0
    log("[scan] 发现 %d 张待处理卡片" % len(todo))
    for card in todo:
        mid = card.get("message_id")
        t0 = time.time()
        log("[card] ---- %s | %s ----" % (card.get("create_time"), mid))
        try:
            group, cache, info, err = locate_group(runner, card, cache)
            if notifier and mid not in recovered_ids:
                try:
                    notifier.confirm_manual(card, info)
                    notifier.poll()
                except Exception as exc:
                    log("[notify_error] 提醒确认失败（%s），继续原有分析" % type(exc).__name__)
            if err == "no_ticket_no":
                log("[skip] 卡片未带工单详情链接，无法定位值班号，标记跳过")
                state["seen"].append(mid)
                state["pending"].pop(mid, None)
                save_state(state)
                continue
            if err == "alert_ticket":
                log("[skip] %s 是告警工单（Form Type=Alert），非人工报障，不处理"
                    % info.get("ticket_no"))
                state["seen"].append(mid)
                state["pending"].pop(mid, None)
                save_state(state)
                continue
            if err == "resolved_no_session":
                why = ("TS 升级、无值班号" if info.get("no_session_reason") == "ts_escalation"
                       else "页面明确标记无活跃值班号会话")
                log("[skip] %s %s，不查聊天、不启动分析、不重试" % (info.get("ticket_no"), why))
                state["seen"].append(mid)
                state["pending"].pop(mid, None)
                save_state(state)
                continue
            if group and info.get("closed"):
                log("[skip] %s 工单页已有结束标记（%s），不再拉取值班号"
                    % (info.get("ticket_no"), info.get("closure_type") or "-"))
                key = state["pending"].get(mid, {}).get("task_key")
                entry = state.setdefault("tasks", {}).get(key)
                if entry and entry.get("owner") == mid and entry.get("status") == "retry":
                    entry["status"] = "skipped_closed"
                state["seen"].append(mid)
                state["pending"].pop(mid, None)
                save_state(state)
                continue
            if not group:
                prev = state["pending"].get(mid, {})
                reason = info.get("ticket_fail_reason")
                reason_labels = {
                    core.TICKET_FAIL_LOAD: "工单页加载失败",
                    core.TICKET_FAIL_PARSE: "工单页字段未就绪",
                }
                if reason == core.TICKET_FAIL_LOGIN:
                    # 授权失效是外部登录态问题，不是工单本身无会话：单独认证计数，
                    # 不增长定位预算、不 giveup、不入 seen；登录恢复后随下一轮正常重试。
                    auth_n = prev.get("auth_retry", 0) + 1
                    state["pending"][mid] = dict(prev, retry=prev.get("retry", 0), auth_retry=auth_n,
                                                 at=card.get("create_time"), next_retry=time.time() + RETRY_GAP,
                                                 fail_reason=reason)
                    log("[auth] 工单页登录态失效，认证等待第 %d 次（不计入定位预算），%ds 后重试"
                        % (auth_n, RETRY_GAP))
                else:
                    n = prev.get('locate_retry', 0 if prev.get('task_key') else prev.get('retry', 0)) + 1
                    label = reason_labels.get(reason, "工单页未取到 chat_id")
                    if n >= RETRY_MAX:
                        log("[giveup] %s 重试 %d 次仍读不到工单页（%s），放弃"
                            % (mid, RETRY_MAX, label))
                        state["seen"].append(mid)
                        state["pending"].pop(mid, None)
                    else:
                        state["pending"][mid] = dict(prev, retry=prev.get('retry', 0) if prev.get('task_key') else n,
                                                     locate_retry=n, at=card.get("create_time"),
                                                     next_retry=time.time() + RETRY_GAP, fail_reason=reason)
                        state["pending"][mid].pop("auth_retry", None)
                        log("[pending] %s，第 %d 次，%ds 后重试" % (label, n, RETRY_GAP))
                save_state(state)
                continue

            chat_id = group["chat_id"]
            since = core.round_since(info)
            log("[oncall] %s -> %s (%s)%s"
                % (info.get("reporter_name") or info.get("ticket_no"), group.get("name"), chat_id,
                   (" start=%s" % since) if since else ""))

            # 同工单同转人工轮次只由一张主卡片负责；重复通知登记seen，不启动第二个AI。
            analysis_key = task_key(info.get("ticket_no"), core.round_start(info), chat_id, since)
            tasks = state.setdefault("tasks", {})
            existing = tasks.get(analysis_key)
            # 进程可能在报告落盘后、回收前退出。凭据有效才直接复用，不重新启动模型。
            try:
                report = completed_report(core.ONCALL_DIR, analysis_key)
            except (StateError, OSError):
                previous = state["pending"].get(mid, {})
                state["pending"][mid] = dict(previous, next_retry=time.time() + RETRY_GAP,
                                             fail_reason="report_state_invalid")
                log("[pending] 工单 %s 报告凭据不可核验，保留待处理、不重跑 AI"
                    % (info.get("ticket_no") or "-"))
                save_state(state)
                continue
            if report:
                tasks[analysis_key] = {"owner": (existing or {}).get("owner") or mid, "status": "done"}
                state["seen"].append(mid)
                state["pending"].pop(mid, None)
                log("[dedup] 工单 %s 已有校验通过的报告，不重跑 AI" % (info.get("ticket_no") or "-"))
                save_state(state)
                continue
            if existing and (existing.get("owner") != mid or existing.get("status") in ("done", "giveup", "skipped_closed")):
                if mid not in state["seen"]:
                    state["seen"].append(mid)
                state["pending"].pop(mid, None)
                log("[dedup] 工单 %s 同一转人工轮次已登记（%s），合并重复通知，不重复调用 AI"
                    % (info.get("ticket_no") or "-", existing.get("status")))
                save_state(state)
                continue

            if len(jobs) >= args.workers:
                # 已达并发上限：不登记，下一轮再投，避免把任务堆在无人监管的队列里
                log("[wait] %d 单正在并行分析（上限 %d），%s 留到下一轮"
                    % (len(jobs), args.workers, chat_id))
                continue
            previous = state["pending"].get(mid, {})
            # 定位阶段从未调用 AI。只有属于同一分析键的旧计数才占用其修订/重试预算。
            previous_retry = previous.get('retry', 0) if previous.get('task_key') == analysis_key else 0
            j = start_ai_job(chat_id, args, since=since, analysis_key=analysis_key, ticket=info)
            j["task_key"] = analysis_key
            j["report_key"] = analysis_key
            jobs[mid] = j
            tasks[analysis_key] = {"owner": mid, "status": "running"}
            state["pending"][mid] = {"retry": previous_retry, "next_retry": 0,
                                     "task_key": analysis_key,
                                     "state": "running", "chat_id": chat_id,
                                     "at": card.get("create_time")}
            save_state(state)
            log("[queue] %s 已进入后台分析（当前并行 %d 单），日志 %s"
                % (chat_id, len(jobs), j["log_path"]))
        except Exception as e:
            log("[error] 处理卡片 %s 出错: %s" % (mid, e))
            previous = state["pending"].get(mid, {})
            state["pending"][mid] = dict(previous,
                                         retry=previous.get("retry", 0) + 1,
                                         next_retry=time.time() + 60)
            state["pending"][mid].pop("state", None)
            save_state(state)
    return cache


LOCK_PATH = os.path.join(core.ONCALL_DIR, ".watch.lock")


def acquire_single_instance():
    """独占锁防止双开监控重复处理卡片；不锁住其他手工 lark-cli 调用。"""
    os.makedirs(core.ONCALL_DIR, exist_ok=True)
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        print("[错误] 已有监控实例在运行（%s 被占用）。要重启先 bash stop.sh。" % LOCK_PATH)
        sys.exit(3)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=None,
                    help="轮询间隔秒数；未传时由中央配置 JSON/env/默认解析")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出（自测用）")
    ap.add_argument("--run-existing", action="store_true", help="启动时把已有未处理卡片也补跑")
    ap.add_argument("--model", default=get_ai_model(),
                    help="doubao 模型；CLI 显式传入优先于 config.local.json 的 ai_model")
    ap.add_argument("--timeout", type=int, default=None, help="单次 AI 超时秒数；未传时由中央配置解析")
    ap.add_argument("--workers", type=int, default=None, help="同时并行分析的工单数；未传时由中央配置解析")
    ap.add_argument("--limit", type=int, default=None, help="透传给阶段3 的 --limit（默认不传=全部）")
    ap.add_argument("--no-ocr", action="store_true", help="透传 --no-ocr")
    ap.add_argument("--no-session", action="store_true", help="透传 --no-session")
    ap.add_argument("--notify-mode", choices=("off", "human", "all"), default=None,
                    help="工单增强提示：off 关闭 / human 仅人工 / all 含告警；启动入口用 -at")
    ap.add_argument("-at", nargs="?", const="human", choices=("human", "all"), default=None,
                    help="-at 仅人工工单；-at all 包含告警（均仅 @本人）")
    args = ap.parse_args()
    if not is_valid_model_name(args.model):
        ap.error("模型名非法（仅允许字母数字与空格 . / _ - + :，不接受 shell 元字符）：%s" % args.model)
    if args.at:
        args.notify_mode = args.at
    startup = get_startup_settings()
    if args.interval is None:
        args.interval = startup["watch_interval"]["value"]
    if args.workers is None:
        args.workers = startup["workers"]["value"]
    if args.timeout is None:
        args.timeout = startup["ai_timeout"]["value"]
    if args.notify_mode is None:
        args.notify_mode = startup["notify_mode"]["value"]

    _lock = acquire_single_instance()
    notifier = None
    if args.notify_mode != "off":
        import ticket_notify
        try:
            notifier = ticket_notify.create_manager(args.notify_mode, core, log)
        except ticket_notify.NotifyError as exc:
            log("[notify_error] 工单增强提示配置校验失败：%s；监控未启动" % exc)
            return 4

    log("=" * 60)
    log("全流程监控启动 | 轮询 %ds | 并行上限 %d 单 | 只处理启动后新到的卡片 | Ctrl+C 退出"
        % (args.interval, args.workers))

    log("[notify] 工单增强提示模式：%s" % args.notify_mode)
    runner = core.LarkRunner()
    cache = None   # 定位只走工单页，不再使用群名索引
    # 首次基线必须在创建状态文件之前判断，否则 save_state 会令条件永远为假。
    baseline = not args.run_existing and not os.path.exists(STATE_PATH)
    state = load_state()
    jobs = {}      # message_id -> 后台分析进程

    # 监控重启不等于分析失败：有效凭据会直接复用，旧进程仍在运行则由任务锁拦截。
    for k, v in list(state["pending"].items()):
        if v.get("state") == "running":
            v.pop("state", None)
            v["next_retry"] = 0
            log("[recover] 上次尚未回收的卡片 %s 重新检查（保留失败次数）" % k)
    save_state(state)

    first_round = True
    fail_streak = 0

    try:
        while True:
            started = time.time()
            try:
                if notifier:
                    try:
                        notifier.poll()
                    except Exception as exc:
                        log("[notify_error] 提醒工作异常（%s），继续扫描" % type(exc).__name__)
                collect_jobs(jobs, state, args)
                cache = process_new(runner, cache, args, state, jobs,
                                    baseline_only=(first_round and baseline), notifier=notifier)
                first_round = False
                fail_streak = 0
            except KeyboardInterrupt:
                raise
            except Exception as e:
                fail_streak += 1
                # 连续失败时降频打印，避免 2 秒一条把日志刷爆
                if fail_streak <= 3 or fail_streak % 10 == 0:
                    log("[error] 本轮异常（连续 %d 次）: %s" % (fail_streak, e))
            if args.once:
                break
            # 扫描本身很快（秒级），按固定间隔巡检；AI 在后台跑，不再占用这里的时间
            base = args.interval
            if fail_streak:
                # 出错后指数退避，最多 60 秒，避免无效请求连打
                base = min(args.interval * (2 ** min(fail_streak, 5)), 60)
            elapsed = time.time() - started
            wait = base - elapsed
            if wait > 0:
                time.sleep(wait)
    finally:
        if notifier:
            notifier.close()
        if jobs:
            log("[exit] 仍有 %d 单在后台分析，进程独立于监控、会继续跑完：%s"
                % (len(jobs), ", ".join(j["chat_id"] for j in jobs.values())))


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except StateError as exc:
        log("[error] %s；监控未启动，请检查本机去重状态" % exc)
        sys.exit(4)
    except KeyboardInterrupt:
        log("已退出监控")
        sys.exit(0)
