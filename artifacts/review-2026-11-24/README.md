# 只读审查：chat_id 提取 / 重试 / 去重流程（2026-11-24 11:31、11:33 两单）

## 结论（压缩）

1. **两次「工单页未取到 chat_id」都不是权威的无值班号结论，真实原因是 Glata 网页登录态失效**：
   工单 52269457（11:31，人工 P-3）与 52285442（11:33 第 4 次重试，Monisight P-0）
   在 `logs/oncall-2026-11-24.log` 中均为 `[ticket] 读工单页失败 … 工单页需要重新登录 Glata`。
   证据对照 `evidence-ledger.md` §1、§2。
2. 基线代码把登录失效、页面未就绪、会话尚未转人工、解析为空压成同一个
   `ticket_page_failed → pending 重试`，共用 6 次 × 300s 预算；耗尽后 giveup 入 `seen`，
   登录恢复也不会再召回。今日已有 3 单因此被静默放弃（台账 §3）。
3. **权威「无值班号」只在页面成功加载后才能判定**：告警表单类型、工单已结束/无活跃会话、
   卡片无工单号、同任务去重 —— 这四类才允许跳过且不重试。
4. 审查期间观察到修复代理已在主工作树落地部分改动（详见第二节对账）：故障异常分类、
   失败原因透传、关闭无会话权威跳过已到位；**登录预算隔离、缺转人工时间、兜底 oc_ 误抓、
   pending 陈旧清理** 四项仍未解决。
5. 本审查未改动任何生产文件、现有测试、运行状态；未发工单/电话、未重启监控。离线检查见
   `check_chat_id_classification.py`（`run_review_checks.sh` 运行，不触网、不读真实凭据）。

## 〇、审查基线与工作树对账

- 基线提交：main `db5b274f3f3a4d48ee350fbe2d594cd898fdc74b`。
- 审查启动时工作树：未提交 `oncall_ai_summary.py` 改动，未跟踪 `ticket_history.py` /
  `test_ticket_history.py`（须保留）；`DEPLOY.md` 本地修改未触碰。
- 审查过程中工作树出现并行修复改动（只读核对，未改同一批文件）：
  已修改 `cdp_client.py`、`read_oncall_chat.py`、`watch_and_run.py`、`oncall_ai_summary.py`，
  新增 `test_ticket_resolve.py`。下列风险状态均按**当前工作树**复核。

### 已缓解（当前工作树）

| 基线风险 | 现状与代码位置 |
|---|---|
| 失败原因不可见 | 新增三类异常 `GlataLoginRequired / GlataPageUnavailable / GlataFieldsNotReady`（`cdp_client.py:32-44`）；失败分类记入内存表并透传到 `info["ticket_fail_reason"]`（`read_oncall_chat.py:396-413, 483-498`；`watch_and_run.py:148-149`）；pending 持久化 `fail_reason`，watch 日志按分类打标签（`watch_and_run.py:330-345`） |
| 关闭无会话被当瞬时失败 | `read_ticket` 对 `closed` 页面提前返回 `no_session` 元数据（`cdp_client.py:359-368, 373-378`）；`ticket_info` 识别为权威无会话并缓存（`read_oncall_chat.py:508-517`）；主循环 `resolved_no_session` 分支直接 seen 不重试（`watch_and_run.py:127-133, 314-320`） |
| 告警工单误重试 | Alert 提前返回 → `alert_only` → `alert_ticket` 跳过（`cdp_client.py:343-350`；`read_oncall_chat.py:500-507`；`watch_and_run.py:125-126, 307-313`） |
| 回归覆盖 | 新增 `test_ticket_resolve.py`：三类失败可重试不可跳过、无会话/告警权威跳过、read_ticket 分类、主循环分支 |

### 仍未解决（验收重点）

| 编号 | 风险 | 现状证据 |
|---|---|---|
| R1（高） | **登录/授权失效仍共用定位重试预算，耗尽后写入 seen** | `watch_and_run.py:328-340`：所有 `group is None` 统一 `retry+1`，`n >= RETRY_MAX` 即入 seen，未按 `fail_reason == TICKET_FAIL_LOGIN` 分流；`test_ticket_resolve.py:152-159` 只覆盖首次入 pending，未覆盖预算耗尽。线上实证：52285442 六次登录失败后 11:43:36 giveup 入 seen（`watch-2026-11-24.log:2647`） |
| R4（中） | **chat_id 可读但 transfer_time 缺失仍判字段未就绪** | `cdp_client.py:351` 成功条件仍是 `chat_id and transfer_time`；缺转人工时间会轮询到超时抛 `GlataFieldsNotReady` |
| R5（中） | **兜底正则可抓取正文无关会话号** | `cdp_client.py:262-264`：标签正则未命中时取正文任意 `oc_[0-9a-f]{32}`；被引用的告警群/其他群 ID 可能被当成值班号群 |
| R6（中） | **pending 无年龄 TTL，陈旧条目永久残留** | `watch_and_run.py:262-266` 只按 `retry < RETRY_MAX` 与 `next_retry` 放行；无翻页失效/年龄清理。实证：51170079（2026-11-11）仍在 pending（台账 §4） |
| R8（低） | **独立 AI 入口未识别 no_session 元数据** | `oncall_ai_summary.py:172-187`：仅判断 `tmeta.get("chat_id")`；无会话元数据走到 187 行通用报错 rc 2。主循环在启动 AI 前已跳过此分支，影响仅限卡片驱动的独立运行 |

## 一、响应分类矩阵：哪些足以证明无值班号，哪些必须重试

### A. 权威终态 —— 足以证明无需值班号群，跳过且不重试

| 场景 | 代码位置 | 当前处理 |
|---|---|---|
| 卡片无工单详情链接 | `watch_and_run.py:146-147, 301-306` | `no_ticket_no` → seen |
| 页面已加载，Form Type=Alert/告警 | `cdp_client.py:343-350`；`read_oncall_chat.py:500-507`；`watch_and_run.py:125-126, 307-313` | `alert_ticket` → seen |
| 页面已加载，确认会话结束/关闭且无会话编号 | `cdp_client.py:359-368, 373-378`；`read_oncall_chat.py:508-517`；`watch_and_run.py:127-133, 314-320` | `resolved_no_session` → seen |
| 已拿到 chat_id 但拉群返回 230002（群已关闭/被移出） | `read_oncall_chat.py:827-832`；`oncall_ai_summary.py:335-340`；`watch_and_run.py:192-197` | rc 8 → seen，不重试 |
| 同工单同转人工轮次已完成/已放弃 | `watch_and_run.py:355-366`；`oncall_ai_summary.py:302-316` | 去重合并，不启动第二个 AI |

### B. 必须重试 —— 瞬时或外部依赖未就绪，不能判定无值班号

| 场景 | 代码位置 | 本次是否出现 |
|---|---|---|
| **Glata 网页登录态失效（`GlataLoginRequired`）** | `cdp_client.py:336-340, 371-372` | **两单均为此类** |
| 调试浏览器/标签/导航不可用、页面空白（`GlataPageUnavailable`） | `cdp_client.py:311-320, 379-380` | — |
| 页面已加载但字段未就绪/解析不出（`GlataFieldsNotReady`） | `cdp_client.py:381-382` | — |
| 人工工单排队尚未转人工：页面已加载、非告警、无会话号、非关闭 | `read_oncall_chat.py:518-520` | 潜在 |

> B 类里「排队未转人工」可能持续数十分钟，与「登录失效」「页面未就绪」的可恢复性不同，
> 修复时应分别记账；登录类尤其不应在 6 次失败后永久丢单（R1）。

## 二、可复现实例

### 线上（只读观察，不触发任何动作）

- 监控登录态失效期间：每张新卡片 300s 一轮、共 6 轮；对照台账 §1/§2 时间线与 oncall 日志文案。
- 审查时点：52285442 已 6 次耗尽 giveup 入 seen；52269457 retry=4 仍 pending；51170079 为 11-11 陈旧条目。
- 运行进程 10:16:23 启动，早于工作树修复落地；线上当前行为仍是旧代码，改动需重启后生效（本次未重启）。

### 离线合成（本审查产物，不触网）

`check_chat_id_classification.py` 覆盖：
1. 6 种页面文本的 `parse_fields` 判定；
2. `read_ticket` 的登录 / 告警 / 关闭无会话 / 页面空白 / 字段未就绪 / 缺转人工时间路径；
3. `ticket_info` 三类失败分类 + 告警 + 关闭无会话 + 成功映射；
4. `process_new` 分支：failed 入 pending 并带原因、alert/resolved/no_ticket 入 seen、去重不二次投 AI、达预算入 seen；
5. 提醒分支：human 未确认保持等待、alert_only 过滤。

运行：`bash run_review_checks.sh`（仓库 `.venv`，仅标准库 + 既有模块 mock）。
当前结果：29 项，1 项 skip（R1 验收占位，修复后启用）。

## 三、回归测试需求（验收修复代理时逐条核对）

| 编号 | 需求 | 对应风险 | 状态 |
|---|---|---|---|
| T1 | 页面结果分类单测：success / alert / closed-no-session / login / load / parse / not_transferred 各自落到正确分支，分支理由可断言 | R2, R3, R4 | 分类骨架已在 `test_ticket_resolve.py`；缺 not_transferred 与缺 transfer_time 用例 |
| T2 | **auth_failed 不计入页面定位重试预算；giveup 不得把登录失效单写入 seen**，应保留可恢复或落入独立清单并显式告警 | R1 | 未落地（本目录 skip 占位用例） |
| T3 | pending 条目持久化原因分类；watch 日志能直接区分「登录失效 / 加载失败 / 字段未就绪 / 尚未转人工 / 解析为空」 | R2 | 已落地（`fail_reason` + 标签） |
| T4 | closed 无会话工单走权威跳过：不重试、不调 AI、不拉群 | R3 | 已落地 |
| T5 | chat_id 缺 transfer_time、正文无关 oc_ 兜底两条解析路径有防御与用例 | R4, R5 | 未落地 |
| T6 | pending 陈旧条目按年龄或翻页失效清理，不再长期残留 | R6 | 未落地 |
| T7 | 提醒保持未确认不猜测；human/all 两模式分类语义不变 | R7 | 既有测试覆盖，保持 |
| T8 | 独立 AI 入口识别 no_session 元数据，不再报通用「未取到会话编号」 | R8 | 未落地 |

## 四、修复时必须保持不变的既有语义（验收对照）

- **并行 AI**：`workers` 上限内并发，后台进程独立于监控主循环（`watch_and_run.py:368-385`）。
- **任务去重**：`task_key(工单号, 转人工时间, chat_id, since)` 同轮次合并；跨进程文件锁；完成凭据 + SHA256 校验
  （`ai_task_guard.py:19-22, 68-102, 105-111`；`watch_and_run.py:355-366`）。
- **终态码**：rc 0 成功、rc 8 群已关闭不重试、rc 9 旧 AI 仍在运行只等待、rc 10 状态损坏不清空
  （`watch_and_run.py:191-224`；`oncall_ai_summary.py:302-319`）。
- **超时续写**：超时保存会话并标记，下一次只发续写指令，不重发完整问题（`oncall_ai_summary.py:88-95, 239-250, 381-391`）。
- **AI 上游错误**：返回体含服务不可用等关键词时判失败待重试，不写成成功报告（`oncall_ai_summary.py:410-417`）。
- **提醒独立**：提醒状态独立持久化，重启建基线不回放；不确定结果不自动重拨；提醒异常不影响 AI 分析
  （`ticket_notify.py:201-215, 286-331`；`watch_and_run.py:89-94, 295-300`）。
- **状态损坏**：去重/AI 状态文件损坏时停止而非当空状态覆盖（`ai_task_guard.py:44-53`；`watch_and_run.py:61-70`）。

## 五、范围与约束遵守记录

- 只读：未修改 `watch_and_run.py` / `read_oncall_chat.py` / `cdp_client.py` / `oncall_ai_summary.py` /
  `ticket_notify.py` 等实现文件，未改动既有 `test_*.py`。
- 未操作真实工单、未 @人、未电话加急；未启动/停止监控或调试浏览器；未提交、未推送。
- 未跟踪文件 `ticket_history.py` / `test_ticket_history.py` 与未提交的 `oncall_ai_summary.py` 改动原样保留；
  `DEPLOY.md` 的本地修改未触碰。
- 本目录 `artifacts/review-2026-11-24/` 不匹配 CI 的 `test_*.py` 发现规则，也不在 `release_files.txt` 清单内。
