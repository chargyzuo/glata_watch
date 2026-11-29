# 证据台账 — 2026-11-24 两次「工单页未取到 chat_id」审查

> 说明：§1–§4 为日志/状态快照证据（不随代码改动变化）。§5 为基线提交 `db5b274` 时的代码索引；
> 并行修复后行号有变动，当前工作树的准确索引见 §6。

审查基准：main `db5b274f3f3a4d48ee350fbe2d594cd898fdc74b`，工作区含未提交
`oncall_ai_summary.py` 改动与未跟踪 `ticket_history.py` / `test_ticket_history.py`，均未改动。
监控进程 10:16:23 启动（PID 75681，`--notify-mode off`），本审查全程只读，未发工单/电话、未重启。

## 1. 事件 A：11:31 卡片，人工 P-3 工单 52269457（报告人 徐斌）

| 项 | 位置 |
|---|---|
| 卡片 message_id | `om_x100b7f640162908cde608dcac367a58`，create_time `2026-11-24 11:31` |
| 卡片原文 | `glata_messages.jsonl`（按 message_id 检索）；`new_tickets.jsonl:19`；`new_tickets_summary.log:908,925` |
| 工单标题 | 访问外部接口被拦截及生产环境访问外网是否受限的问题（P-3，人工报障） |
| 第 1 次定位 | `logs/watch-2026-11-24.log:2261` 发现卡片；`:2262` card 11:31:09；`:2263` `[pending] 工单页未取到 chat_id，第 1 次，300s 后重试` 11:31:14 |
| 页面真实失败原因 | `logs/oncall-2026-11-24.log:22` `[ticket] 读工单页失败 52269457: 工单页需要重新登录 Glata …`（login_help 文案）11:31:14 |
| 第 2 次定位 | `logs/watch-2026-11-24.log:2422` card 11:36:15；`:2425` pending 第 2 次 11:36:20；`logs/oncall-2026-11-24.log:24` 同登录失败 11:36:20 |
| 第 3、4 次 | oncall 11:41:26、11:46:33 登录失败；watch 对应 card/pending 记录 |
| 当前状态 | `.watch_state.json` → pending，`retry=4`，`next_retry` 2026-11-24 11:51:33；旧 pending 记录未带 `fail_reason`（运行进程启动于修复落地之前，见 §7） |

## 2. 事件 B：11:33 再次处理的卡片，Monisight P-0 基线工单 52285442（卡片 11:17 到达）

| 项 | 位置 |
|---|---|
| 卡片 message_id | `om_x100b7f6450ed48a4cffe8aada5ed45a`，create_time `2026-11-24 11:17` |
| 卡片原文 | `glata_messages.jsonl`（按 message_id 检索）；`new_tickets.jsonl:18`；`new_tickets_summary.log:892,904` |
| 工单标题 | 【办公网络】CNCTU19-POP-INTERNET-A_[Baseline-Net-POP]-ISP-Circuit Packet Loss Greater Than 15%（P-0，创建人 Monisight，报告人 --） |
| 第 1 次 | `watch:1849` card 11:17:55；`oncall:19` 登录失败 11:18:00 |
| 第 2 次 | `watch:2009` card 11:23:02；`oncall:20` 登录失败 11:23:07 |
| 第 3 次 | `watch:2169` card 11:28:09；`oncall:21` 登录失败 11:28:15 |
| 第 4 次（用户 11:33 观察点） | `watch:2328` 发现卡片；`:2329` card 11:33:16；`:2330` pending 第 4 次 11:33:21；`oncall:23` 登录失败 11:33:21 |
| 第 5 次 | `watch:2487` card 11:38:22；`:2513` pending 第 5 次 11:38:30；`oncall:2512` 登录失败 11:38:30 |
| 第 6 次（已 giveup） | `watch:2646` card 11:43:31；`:2647` `[giveup] … 重试 6 次仍读不到工单页 chat_id，放弃` 11:43:36；`oncall` 11:43:36 登录失败 |
| 当前状态 | 已写入 `seen`（R1 静默丢单实证：登录失效耗尽 6 次预算后入 seen，登录恢复也不会再召回） |

## 3. 同日更早的 3 单 giveup（同一登录态原因，已落入 seen 不再处理）

| 工单 | 卡片 message_id | giveup 位置 | oncall 失败序列 |
|---|---|---|---|
| 52285388（Monisight 基线） | `om_x100b7f7b51ec50b4dfc3921f3cccd5e` | `watch:745` 10:42:33 | `oncall:1,2,3,4,7,10` |
| 52231397（人工：刷卡器下线） | `om_x100b7f7bcaeec0a4c0ce1a9715100cf` | `watch:1370` 11:02:34 | `oncall:5,8,11,13,15,17` |
| 52245392（Monisight 基线） | `om_x100b7f7bd0a2b4a4ce9fa37478db987` | `watch:1585` 11:09:28 | `oncall:6,9,12,14,16,18` |

`.watch_state.json` 当前 `seen` 共 195 条；上述 3 单未留在 pending。

## 4. 陈旧 pending（无 TTL 清理）

- `om_x100b600bd6113ca0cff482bc52ac932` / 工单 51170079，卡片 2026-11-11 13:13，
  pending `retry=1`，`next_retry` 2026-11-11 15:14:09（早已过期），不在 `seen`。
- 卡片若仍在最新 50 条内会被反复重试；若已翻出页面，该条目永久残留在 pending。

## 5. 代码证据索引

### 重试与去重主流程 `watch_and_run.py`
- `:40-41` `RETRY_MAX=6`、`RETRY_GAP=300`（工单页定位失败的重试预算与间隔）
- `:105-135` `locate_group`：返回 `(group, cache, info, reason)`，reason 取值
  `ticket_page` / `alert_ticket`（:120）/ `no_ticket_no`（:134）/ `ticket_page_failed`（:135）
- `:286-291` `no_ticket_no` → 直接 seen 跳过
- `:292-298` `alert_ticket` → 直接 seen 跳过
- `:299-305` 工单已结束 → seen 跳过
- `:306-318` group 为空：计数 +1，达上限 giveup 入 seen（:308-311），否则 pending 300s 后重试（:313-316）
- `:326-337` 同工单同转人工轮次 `task_key` 去重，已 done/giveup 的合并重复通知
- `:428-433` 重启恢复：残留 `state=running` 条目重新入队并把 retry +1

### 工单页读取 `read_oncall_chat.py`
- `:438-479` `ticket_info(ticket_no)`：缓存命中条件 `:448-452`
- `:454-457` cdp_client 导入失败 → `None`
- `:459-462` `read_ticket` 抛异常 → 记 `[ticket] 读工单页失败`，返回 `None`
- `:463-470` Form Type=Alert/告警 → `alert_only=True` 并缓存
- `:471-473` 元数据无 chat_id → 记 `[ticket] 工单页未给出会话编号`，返回 `None`
- `:787-797` 卡片驱动：`no_ticket_no` / `ticket_page_failed` 两种失败状态
- `:807-814` 已结束工单 `resolved_skip`
- `:822-837` 拉群消息：230002 → `not_in_chat`，其他 → `chat_fetch_failed`

### 页面 DOM 解析 `cdp_client.py`
- `:287-344` `read_ticket`：浏览器/页面不可用 `:289-290,292-298`；
  登录页连续 3 次命中抛 `login_help()` `:314-318,339-340`；
  Alert 提前返回 `:321-328`；成功条件 **chat_id 与 transfer_time 同时存在** `:329-336`；
  超时抛「页面字段未就绪」`:338-342`
- `:218-221` chat_id 标签正则；`:253-255` 兜底：正文任意位置 `oc_[0-9a-f]{32}`
- `:265-267` 关闭类型/会话结束时间解析，`closed` 派生
- `:283` 登录页文案判定

### AI 阶段 `oncall_ai_summary.py`
- `:172-187` `resolve_target`：工单页拿不到 chat_id → RuntimeError，退出码 2（`:290-292`）
- `:302-316` 任务锁 + 完成凭据去重；TaskBusy → rc 9
- `:335-340` 230002 → rc 8（终态不重试）
- `:392-417` doubao 缺失/超时/空内容/非零退出/上游错误 → rc 3/4/5/6/7

### 提醒分支 `ticket_notify.py`
- `:270-284` `confirm_manual`：human 模式下，`alert_only` 标记 `filtered_alert`；
  未拿到 `ticket_metadata_loaded`+`form_type` 时**不猜测**，留待工单页重试再确认

## 6. 当前工作树代码索引（并行修复后对账）

### 异常分类 `cdp_client.py`
- `:32-36` `GlataLoginRequired` 网页登录态失效（可重试，不可跳过）
- `:39-40` `GlataPageUnavailable` 浏览器/标签/导航/页面空白
- `:43-44` `GlataFieldsNotReady` 字段未就绪/解析失败
- `:311-320` 浏览器/页面不可用 → `GlataPageUnavailable`
- `:336-340` 登录页连续 3 次命中 → `GlataLoginRequired(login_help())`
- `:343-350` Alert 提前返回
- `:351-358` 成功条件：chat_id 与 transfer_time 同时存在（**R4 缺口仍在此**）
- `:359-368, 373-378` closed 页面 → `no_session=True` 元数据
- `:379-382` 空白 → `GlataPageUnavailable`；其余超时 → `GlataFieldsNotReady`
- `:262-264` 兜底正则任意 `oc_[0-9a-f]{32}`（**R5 缺口仍在此**）

### 失败分类与元数据 `read_oncall_chat.py`
- `:396-398` `TICKET_FAIL_LOGIN / LOAD / PARSE` 三类常量
- `:400-413` 内存失败表 `_recent_ticket_failure`：记录/读取/清空
- `:475-498` 导入失败、三类异常、未知异常分别记账并返回 None
- `:499` 成功后清空失败记录
- `:500-507` Alert → `alert_only`
- `:508-517` closed/no_session → 权威无会话元数据并缓存
- `:518-520` 已加载但无会话号且非关闭 → PARSE 失败

### 主循环 `watch_and_run.py`
- `:40-41` `RETRY_MAX=6`、`RETRY_GAP=300`
- `:105-150` `locate_group`：reason 取值 `ticket_page / alert_ticket /
  resolved_no_session / no_ticket_no / ticket_page_failed`；`:148-149` 挂接 `ticket_fail_reason`
- `:301-306` `no_ticket_no` → seen
- `:307-313` `alert_ticket` → seen
- `:314-320` `resolved_no_session` → seen，不重试
- `:328-347` group 为空：统一计数重试；`:337-340` 达预算 giveup 入 seen（**R1 缺口：未按 LOGIN 分流**）；
  `:342-344` pending 持久化 `fail_reason`；`:345` 分类标签日志
- `:355-366` `task_key` 去重
- `:262-266` pending 放行条件（**R6 缺口：无年龄/翻页清理**）

### AI 阶段 `oncall_ai_summary.py`
- `:172-187` `resolve_target`：仅判 `chat_id`；**no_session 元数据未在此识别（R8）**
- `:302-319` 任务锁/凭据去重，rc 9 / rc 10
- `:335-340` 230002 → rc 8
- `:392-417` doubao 失败码 3/4/5/6/7

### 提醒 `ticket_notify.py`
- `:270-284` `confirm_manual`：未拿到 `ticket_metadata_loaded`+`form_type` 时保持等待，不猜测

## 7. 运行进程与工作树版本差（重要）

- 监控进程 PID 75681，启动于 2026-11-24 10:16:23；并行修复落地在工作树之后，**运行进程仍加载旧代码**：
  oncall 日志仍是旧文案 `[ticket] 读工单页失败 …`（无 `[登录态失效]` 分类前缀），watch giveup 日志仍是
  `重试 6 次仍读不到工单页 chat_id`（无原因标签）。
- 工作树中的分类/无会话跳过改动需重启监控才生效；本次审查按约束未重启、未操作运行状态。
- 旧代码行为在本次审查窗口内已实证两次后果：
  1. 52285442：6 次登录失败后 11:43:36 giveup 入 `seen`（`watch:2647`）；
  2. 同日更早 3 单 giveup（§3）同样入 `seen`。
- 审查期间未提交、未推送；`DEPLOY.md` 本地修改保持原样；未跟踪的 `ticket_history.py` /
  `test_ticket_history.py` 与并行产物 `chat_id修复.patch`、`test_ticket_resolve.py` 均未改动。
