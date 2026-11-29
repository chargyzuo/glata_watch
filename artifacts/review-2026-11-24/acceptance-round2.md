# 第二轮验收审查：no_session 闭态证据 + 登录分流（2026-11-24）

审查方式：只读核对已落地 diff、离线合成样例实测、全量回归。未改生产文件/既有测试，未触达真实工单、
未发消息/电话，未重启监控。本目录检查脚本 `check_chat_id_classification.py` 不匹配 CI 发现规则。

## 验收结论（先给）

1. **no_session 闭态条件：按现状不予验收通过。** `Closure Type` / `conversation ended at`
   文本不能单独等同「无值班号会话」。需要权威字段或稳态空值证据；读不到明确依据时未知仍走重试。
2. **登录分流：代码与测试契约已落地，全量回归 106 项 OK。** 行为符合约定（见第二节）。
3. **未关闭、暂无值班号的排队单：当前未被跳过**，按字段未就绪重试，口径正确，保持。
4. **230002 不得概括为无值班号证据**（可能是权限/非成员/尚未入群）。现状 rc8 终态入 seen
   与该原则冲突，列为待收紧项（第三节）。

## 一、闭态证据充分性核查

### 1.1 现状判定链

- 信号来源（`cdp_client.py:241-248, 279-282`）：
  - `closure_type`：`Closure Type\n<值>` / `关闭类型\n<值>`
  - `session_end_time`：`conversation ended at\n<时间>` / `会话结束时间\n<时间>`
  - `closed = closure_type OR session_end_time`（单信号或即可）
- 提前返回（`cdp_client.py:359-368` 轮询内首次命中即返回；`:373-378` 超时兜底）。
- 落盘与跳过（`read_oncall_chat.py:508-517` 缓存 no_session；`watch_and_run.py:127-133, 314-320`
  `resolved_no_session` 入 seen、不重试、不调 AI）。

### 1.2 证据弱点（已离线复现或代码核对）

| 编号 | 弱点 | 依据 | 风险 |
|---|---|---|---|
| W1 | **无稳态确认**：闭态首次轮询命中即采信；登录判定有连续 3 次命中约束，闭态没有 | `cdp_client.py:336-340` 对照 `:359-368` | DOM 迟缓、上一页残留文本可致误跳过 |
| W2 | **单信号 OR**：结束时间或关闭类型任一即判闭态，无交叉印证 | `cdp_client.py:282` | 单一标签/残留时间误判 |
| W3 | **正则跨行误抓**（离线复现）：`Closure Type\n\nForm Type\nService Ticket` 被解析成 `closure_type="Form Type"`、`closed=True`；中文 `关闭类型` 正则同样用 `\s*` 允许跨行 | `cdp_client.py:245-247`；检查脚本 expectedFailure 用例 | 开放单空标签被误判关闭 |
| W4 | **无真实闭态无群样本**：173 条历史缓存中仅 2 条关闭单，都带历史 chat_id；`closed & no chat_id` 样本为 0 | `.ticket_cache.json` 统计 | 新分支仅合成用例覆盖，生产精度未验证 |
| W5 | **无权威状态枚举**：依据自由文本标签，未读取工单状态（Queued / In Progress / Resolved 等） | 代码与缓存字段集合 | 文案变体、别名无法识别 |
| W6 | **重开/旧会话残留**：旧 `conversation ended at` 与新转人工时间同页时，旧结束时间可置 closed | 离线样例 `reopen_old_endtime` | chat_id 在场时被成功分支优先兜住；chat_id 滞后时有误跳风险 |
| W7 | **误判缓存 7 天**：no_session 元数据按 `TICKET_CACHE_TTL=604800` 缓存，一次误判在 TTL 内持续跳过 | `read_oncall_chat.py` TTL 与 `:513-514` | 误判影响被放大并持久化 |

### 1.3 可验收的收紧口径（按保守倾向）

- **首选**：页面可直接读到明确空值或权威字段（工单状态枚举=已结束/已解决，或会话关联字段显式为空），
  且跨两次轮询稳态一致，才判 no_session。
- **保守兜底**：读不到明确权威字段时，未知一律按 `GlataFieldsNotReady` 重试；不得用
  Closure Type / 结束时间文本单独推断无会话。
- **不得发明页面文案**：空值/状态字段的确切标签须在真实 headed 会话中截取核对后再固化正则；
  未核对前维持重试，不臆造「无值班号/未关联会话」字样。
- **正则修复**：关闭值不跨行、非空、限已知取值集；排除 `Form Type` / `Service Ticket` 等标签词。
- **负向回归用例**：排队开放单、关闭标签空值、旧结束时间+新转人工、部分 DOM 首帧。

### 1.4 卡片侧已有状态枚举，但未参与定位决策

- `parse_card` 已从卡片正文解析 `status`（工单状态）与 `assignee_name`（经办人）
  （`read_oncall_chat.py:303,308,343-346`，`**` 与 `--` 已清洗）。
- 历史卡片取值分布：`处理中` 2946、`已解决` 1217、`待处理` 9、`待验证` 1、`已挂起` 2。
- **现状缺口**：`locate_group` 完全没有引用 `info["status"]` / `assignee_name`，
  闭态判断只依赖工单页文本正则。
- 建议佐证顺序（不臆造文案，取值以真实卡片/页面为准）：
  1. 优先读工单页权威状态字段（若 DOM 提供）；卡片状态仅作交叉印证，避免卡片滞后误判。
  2. 终态跳过需状态=`已解决`（`已挂起`/`待验证` 的语义须在真实 UI 核对后再归类，未核对前按未知重试）。
  3. `待处理` / `处理中` / `待验证` 不得按无会话跳过，继续重试。

### 1.5 历史有群的关闭单（当前分支顺序正确，保留）

页面仍渲染历史 chat_id 时，成功分支先于闭态分支（`cdp_client.py:351` → `:359`）；主循环再按
closed 跳过（`watch_and_run.py:321-326`）。检查脚本
`test_closed_body_with_past_chat_id_still_returns_chat_id` 锁定该顺序。

## 二、登录分流核对结果（已落地）

### 2.1 代码行为

- `login_required`：`watch_and_run.py:337-349` 单独 `auth_retry` 计数，`retry` 不增长，
  不 giveup、不入 seen，300s 后继续；日志 `[auth] 认证等待第 N 次`。
- 放行豁免：`:262-268` 登录条目不受 `retry < RETRY_MAX` 上限约束。
- 加载/解析：`:350-362` 维持原 6 次定位预算，耗尽 giveup 入 seen。
- 恢复成功：`:396-399` pending 转 `running`，清除 `auth_retry`；登录转解析时
  `:351` 清 `auth_retry`、`retry` 从原值继续。

### 2.2 测试覆盖（`test_ticket_resolve.py`，21 例）

首次入 pending 不烧预算；旧 retry 达上限的登录条目仍不入 seen；多轮登录永不 giveup；
恢复后转 running 并启动 AI；解析失败 6 次 giveup；登录→解析计数器交接。

### 2.3 残留观察（非本轮阻断项）

- 登录条目同样没有过期/年龄上限（与 R6 邻接，范围外）。
- 主循环兜底异常分支 `watch_and_run.py:405-409` 仍统一 `retry+1`，未按失败原因区分；
  仅定位返回失败走分流，locate 抛异常时会计入普通预算。

## 三、230002 风险（不得作为无群证据）

- `read_oncall_chat.py:874-879` 已诚实标注歧义：`not_in_chat`，hint「尚未拉你进群，或群已关闭」。
- 但 AI 子进程 `oncall_ai_summary.py:336-339` 将 230002 映射为 rc 8；
  `watch_and_run.py:206-212` 把 rc 8 当终态写 seen、不再重试。
- **风险**：成员尚未入群（权限/非成员）同样返回 230002，会被当成群已关闭而丢单。
- **口径建议**：230002 仅为「群不可读」信号，不能反推工单无群/已结束；除非工单页权威闭态佐证，
  否则应回到可重试路径。与 `README.md:58` 既有原则一致（不能单凭错误码认定工单已解决）。

## 四、未纳入本轮范围（按指示保持现状）

- R4：仅缺转人工时间、chat_id 可读的字段不全路径。
- R5：正文兜底 `oc_` 误抓其他群号风险。
- R6：pending 陈旧条目按年龄/翻页失效清理。
- R8：独立 AI 入口未识别 no_session 元数据。

## 五、回归结果

- 仓库全量：`.venv/bin/python -m unittest discover -s . -p "test_*.py"` → **Ran 106 tests, OK**。
- 本目录离线检查：**35 项 OK，1 项 expectedFailure**（W3 正则缺陷占位，修复后转正常断言）。
- 基线对照：审查启动时基线 85 项；本轮新增 21 项在 `test_ticket_resolve.py`。
