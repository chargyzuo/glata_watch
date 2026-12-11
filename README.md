# Glata 工单自动分析

在自己的 Mac 上一键启动，自动监听 Glata 私聊中的新工单：解析详情链接、读取工单页权威会话信息、拉取本次问题的聊天记录、本地 OCR、调用 doubao CLI 检索资料并生成 Markdown 分析。电话加急是独立可选分支，不替代 AI 分析。

## 快速入口

首次部署见 [DEPLOY.md](DEPLOY.md)。GitHub 中为去内部图片与资料链接的公开部署副本；维护者本机可保留飞书单向同步原版，两者不反向覆盖飞书。当前官方 doubao CLI npm 制品的 macOS 路径限 ARM64，Intel 上的离线源码回归不等于 CLI 运行支持。

每个新终端先进入本人项目并激活虚拟环境；采用 DEPLOY 用户目录安装时设置 CLI 路径：

```bash
cd ~/glata_watch
source .venv/bin/activate
export PATH="$HOME/.local/glata-tools/bin:$PATH"
# doubao CLI 绝对路径写入 config.local.json 的 doubao_cli_bin；DOUBAO_CLI_BIN 仅兼容 env 覆盖。
```

部署完成后以下三种启动方式任选一条，不连续执行：

```bash
cd ~/glata_watch
bash start.sh          # 提醒模式取 config.local.json / env / 默认
bash start.sh -at      # 人工工单：自动分析 + 机器人 @本人并电话加急
bash start.sh -at all  # 所有 @本人的工单含告警都提醒；只有人工工单做 AI 分析
```

提醒正文固定为 **“你有新工单！！！！”**。`all` 不是 @所有人。监控运行期间换参数不会热切换，需要先停止，再以新参数启动。

```bash
bash stop.sh          # 停监控，保留专用浏览器
bash stop.sh --all    # 同时正常关闭专用浏览器，保留登录数据
GLATA_BG=1 bash start.sh -at  # 不显示日志控制台
python3 console.py   # 再连接只读控制台；Ctrl+C 只退出控制台，不停监控
```

## 流程与边界

```text
watch_and_run.py（默认每 2 秒一轮；单实例）
  └─ lark-cli 拉取 Glata 私聊最新页（50 条，无 reactions）
      ├─ 没有新的 @本人 工单：继续扫描
      ├─ 提醒分支：独立状态 + 2 个轻量线程 → 机器人消息 → 电话加急
      └─ 人工分析：详情 URL → 工单号
          → 专用 Chrome 读取 chat_id / 转人工时间 / Form Type / 关闭状态
          → 已关闭或 Alert：跳过分析
          → 独立 AI 子进程（默认最多 3 单并发）
              → 按 chat_id + 转人工时间前 90 秒拉聊天记录
              → 欢迎卡辅助裁剪 → 本地截图 OCR
              → doubao CLI → Markdown 分析报告
```

- 群名、报告人不是定位依据；工单页提供会话映射。取得 ID 不代表已有该群访问权限。
- 底层消息访问仍通过 lark-cli 用户授权调用飞书接口，**不是飞书事件长连接**。CDP WebSocket 仅用于读取专用浏览器页面。
- 主监控同时按消息 ID 与“工单号＋转人工时间”的任务键去重；同一轮问题的不同通知卡片合并，不同工单仍可并发。独立增量工具按 `message_position` 本地比较，两者都不是“未读消息”。
- 默认首次部署第一轮仅建立分析基线；已有状态时继续处理未处理卡片和重试。电话提醒每次启动都重新建立最新位置基线，不补拨历史或停机期间的提醒。
- 超过 AI 并发上限的卡片留到后续扫描；定位仍发生在主循环，页面加载慢会延长那一轮。2 秒是目标周期，不是每次请求的耗时保证。
- 新卡片仍只扫描最新 50 条；已登记且到期的卡片即使翻出最新页，也会按原消息 ID 补取，不补发提醒。停机或突发消息超过一页时，从未登记的卡片仍可能漏掉。
- 待重试卡片重新读取工单页面，不沿用旧会话或关闭状态。值班号群返回 230002 只表示当前不可读，保留待重试；只有页面有明确结束证据才跳过。确认是 TS 升级且无值班号的工单不拉聊天、不启动 AI。

## 配置：只改本机文件，不改源码

```bash
cp config.example.json config.local.json  # 仅首次；已有文件不要覆盖
chmod 600 config.local.json
# 用编辑器填写配置后
python3 project_config.py --check
```

`config.local.json` 是唯一本机编辑入口，不入 Git、不进分发包；`config.example.json` 仅发行占位，运行时不读取。非密钥配置优先级为 **CLI 显式参数 > 显式环境变量 > 本机 JSON > 安全默认**；env 键存在即标 `env`，空值按空值生效，不静默回落 JSON。诊断来源标签为 `env` / `json` / `missing` / `default` / `cli`，只返回标签不回显值；修改后重启生效。机器人 `bot_app_id` / `bot_app_secret` 只存本机 JSON（或成对一致的显式 env 覆盖），旧 `app_secret.json` 不再作为运行入口。

| JSON 字段 | 环境变量 | 用途 |
|---|---|---|
| `lark_cli_bin` | `LARK_CLI_BIN` | 独立 CLI 的绝对路径；配置后禁止候选回落 |
| `chat_id` | `GLATA_CHAT_ID` | 监听的 Glata 私聊 |
| `target_user_name` | `GLATA_TARGET_USER_NAME` | 本人姓名，跨应用 ID 的匹配兜底 |
| `target_user_id` | `GLATA_TARGET_USER_ID` | 本人主要 open_id |
| `target_user_ids` | `GLATA_TARGET_USER_IDS` | 多应用本人 ID 数组；环境变量用逗号分隔 |
| `bot_app_id` | `GLATA_BOT_APP_ID` | 机器人应用 ID；凭证未含 app_id 时的后备应用 ID |
| `bot_app_secret` | `GLATA_BOT_APP_SECRET` | 机器人应用 Secret，仅存本机 JSON，权限 600，不进日志/HTML/报告 |
| `notify_open_id` | `GLATA_NOTIFY_OPEN_ID` | 提醒机器人应用下的本人 open_id，用于同名消歧；可选 |
| `notify_chat_id` | `GLATA_NOTIFY_CHAT_ID` | 机器人外发提醒群，不是 Glata 私聊 |
| `alert_reference_chat_id` | `GLATA_ALERT_REFERENCE_CHAT_ID` | 可选告警检索参考群，不是提醒群 |
| `doubao_cli_bin` | `DOUBAO_CLI_BIN` | doubao CLI 绝对路径；优先填本机 JSON，未配置时调用层再在 PATH 找 `doubao`，env 仅兼容覆盖 |
| `ai_model` | — | doubao 模型；CLI `--model` 覆盖优先，缺字段回落内置默认 `DeepSeek V4.1 Flash` |
| `alert_history_days` | — | 告警/历史滚动窗口正整数 1..30，默认 3；缺字段兼容 3，显式空/0 报错 |
| `allowed_skills` | — | 技能清单三态：`null`=legacy（旧 AI 继续，但不新增授权、不承诺隔离）；`[]`=显式 deny 全部；非空=申请清单。后两者运行时无强门禁，整条 AI fail-closed 拒绝，仅可配置/预览。描述符仅允许已核对技能 `switch-mcp`，`mode` 仅 `read_only`，`purpose` 为 1..128 字纯文本，动作限 `lookup/search/reverse/display` |
| `watch_interval` | `GLATA_INTERVAL` | 轮询间隔秒数，整数 1..3600，默认 2；CLI `--interval` 显式传参优先 |
| `browser_mode` | `GLATA_BROWSER_MODE` | 专用浏览器模式，仅 `headless`/`headed`，默认 `headless` |
| `inference_health` | `GLATA_INFERENCE_HEALTH` | 是否做真实推理健康探测，布尔，默认 `false`；默认关闭以避免污染项目会话 |
| `model_health_timeout` | `GLATA_MODEL_HEALTH_TIMEOUT` | 模型目录/推理探测超时秒数，整数 1..600，默认 20 |
| `login_wait` | `GLATA_LOGIN_WAIT` | headed 登录有界等待秒数，整数 1..3600，默认 300 |
| `dom_wait` | `GLATA_DOM_WAIT` | 登录/DOM 渲染有界等待秒数，整数 1..600，默认 15 |
| `cdp_port` | `GLATA_CDP_PORT` | 专用 CDP 调试端口，整数 1024..65535，默认 9222 |
| `cdp_profile` | `GLATA_CDP_PROFILE` | 专用浏览器 profile 目录，默认 `~/.glata_cdp_profile`；登录态不跨 profile 复用 |
| `chrome_bin` | `GLATA_CHROME_BIN` | Chrome 可执行文件路径，默认本机 Google Chrome 路径 |
| `home_url` | `GLATA_HOME_URL` | Glata 首页，必须为 `https://` 地址，默认 `https://glata.bytedance.com` |
| `workers` | `GLATA_WORKERS` | 并行分析工单数，整数 1..16，默认 3；CLI `--workers` 优先 |
| `ai_timeout` | `GLATA_AI_TIMEOUT` | 单次 AI 分析超时秒数，整数 1..3600，默认 420；CLI `--timeout` 优先 |
| `notify_mode` | `GLATA_NOTIFY_MODE` | 提醒模式 `off`/`human`/`all`，默认 `off`；未显式 `-at` 时由内部 getter 解析，CLI `-at` / `--notify-mode` 仅在显式传入时优先并标 `cli` |
| `background` | `GLATA_BG` | 是否纯后台不进入控制台，布尔，默认 `false` |
| `ocr_img_dir` | `ONCALL_IMG_DIR` | OCR 图片临时目录，默认 `/private/tmp/oncall_imgs` |
| `ocr_tesseract_bin` | `TESSERACT_BIN` | Tesseract 可执行文件，默认 `tesseract`（允许命令名或路径） |
| `ocr_lang` | `OCR_LANG` | OCR 语言标签，默认 `eng+chi_sim`，仅允许小写字母数字与 `+ _ -` |
| `ocr_vision_bin` | `VISION_OCR_BIN` | Vision OCR 可执行文件；留空时使用项目内置候选路径 |

非隐私启动标量统一由 `project_config.get_startup_settings()` 读取，返回 `{value, source}`；`startup_diag.py`、`cdp_client.py`、`read_oncall_chat.py` 与 `watch_and_run.py` 不另读 env 默认值。`notify_open_id`、`doubao_cli_bin` 允许留空，但 example 模板必须列出。

程序没有维护者个人身份默认值；配置缺失应明确失败，不允许静默扫描他人的会话。跨应用 open_id 不同，`target_user_ids` 必须只包含自己已确认的 ID。姓名兜底可能有同名风险，应按实际卡片核对。

### 后台用户授权与本人 ID

后台读取使用独立官方 CLI 的持久用户 OAuth 授权，所有读取显式 `--as user`，不依赖豆包临时注入 token；电话仍走原机器人应用，不重置其 Secret。官方安装/登录入口见 `https://github.com/larksuite/cli`。应使用已核验支持 `auth` 的独立可执行文件，不要把客户端内置裁剪版当作可独立登录的版本。

独立 CLI 登录后，在自己的终端运行（路径按本机实际安装位置）：

```bash
"$LARK_CLI_BIN" contact +search-user --user-ids me --as user --format json
```

只取 `data.users` 中唯一“本人”记录：`open_id` 填 `config.local.json` 的 `target_user_id`，`localized_name` 填 `target_user_name`。输出含个人信息，只留本机，不复制到公开文档/仓库。不同应用的 open_id 不同；不是机器人的 ID、报告人的 ID、工号或手机号。`target_user_ids` 仅补其他应用下已经确认属于自己的 ID，不能用它绕过登录用户校验。

```bash
python3 deploy_check.py              # 只读探测并打印配置建议
python3 deploy_check.py --preflight  # 不显示真实值；验证固定 CLI 的本人及 Glata 可读性
```

`start.sh` 在启动监控前分别检查飞书 CLI 的本人授权和 Glata 专用浏览器的网页授权。CLI 令牌失效才需要重新 OAuth；仅 Glata 网页要求授权时不重登 CLI。不改监听 ID、不复制临时 token、不清去重状态。更换 CLI 应用后，配置的本人 ID 要与新 CLI 查询结果一致。

### 其他运行配置

- `LARK_CLI_BIN`：固定独立飞书 CLI 路径，优先于 `lark_cli_bin`；未显式配置时优先 `~/bin/lark-cli`，最后保留旧客户端探测兼容。指定路径无效或授权失效时不会切换其他候选。
- `GLATA_INTERVAL`：一键入口扫描周期秒数，默认 2；经 `get_startup_settings()` 读取。
- `GLATA_BROWSER_MODE`：默认 `headless`，显式登录用 `headed`。
- `GLATA_CDP_PORT` / `GLATA_CDP_PROFILE` / `GLATA_CHROME_BIN`：专用 Chrome 端口、profile、可执行文件。
- `GLATA_INFERENCE_HEALTH` / `GLATA_MODEL_HEALTH_TIMEOUT` / `GLATA_LOGIN_WAIT` / `GLATA_DOM_WAIT`：推理健康开关、模型健康超时、登录等待、DOM 等待；标量经 `get_startup_settings()` 读取并附来源标签，不含身份/密钥。
- 提醒机器人本人 ID 写入 JSON `notify_open_id`；不再维护旧凭证文件入口。
- `VISION_OCR_BIN` / `TESSERACT_BIN` / `OCR_LANG` / `ONCALL_IMG_DIR`：OCR 引擎、语言和图片暂存位置。

## 浏览器后台与登录

日常优先用无窗口 Chrome 预检。**飞书 CLI 授权和 Glata 网页授权是两回事。** `bash start.sh` 优先验证近期本人卡片的工单详情，不把旧接待页当成已授权。需要授权时，本机交互终端会在监控专用 Chrome 中另开临时窗口，请核对应用和账号后本人确认。工单回跳后，脚本在同一 Chrome 进程的监控窗口复检，通过才关闭临时授权窗口并启动监控，不退出 Chrome、不重新启动 headless。复检失败或超时会保留授权窗口；如果在临时窗口另开了其他标签，脚本不会关闭它们。默认最小化保留下来的监控窗口。`bash start.sh --diagnose` 只检查现有页面，不打开窗口、不启动监控。

后台/有窗口模式不能同时使用同一个 profile。停止不删除 profile；不导出 cookie、不复制他人的登录数据。CDP 只绑定本机地址，不能向公网开放调试端口。

## 提醒分支

机器人需已发布、已进入提醒群，并取得最小应用身份权限：`im:message:send_as_bot`、`im:chat.members:read`、`im:message.urgent:phone`。完整申请、发布和本机凭证教程见 DEPLOY。

```bash
python3 ticket_notify.py --check  # 仅鉴权、读成员、确认目标；不发消息、不拨电话
```

这个自检不证明发送/电话权限、额度或实际来电正常。提醒按工单号持久去重：同一单的多张卡片只尝试一次，缺少可靠工单号就不发提醒。历史可核验的尝试记录会导入去重索引，切模式或重启不补拨。电话结果不确定或失败时不自动重拨；提醒状态独立于分析状态。不要通过删除状态强制重拨。提醒线程失败不阻断人工 AI 分析。

## AI、OCR 与告警参考

默认模型保持 `DeepSeek V4.1 Flash`，唯一默认值定义在 `project_config.py`。可在 `config.local.json` 用 `ai_model` 指定模型；优先级：CLI `--model` 显式传参 > 配置 `ai_model` > 内置默认。模型名仅允许字母数字与空格 `. / _ - + :`，空值、非法字符或目录不可用会明确报错，不静默回退默认。提示词要求浓缩问题与补充信息各不超过 100 字，先找内部资料，未找到再查互联网；字数由模型生成，尚无自动逐项字数验收。

Lark 值班号工单优先沿用“转人工时间”；缺失时，从本单明细里的“服务开始时间”精确到秒读取，不往前留 90 秒，也不要求欢迎卡。只读工单绑定的值班号，遇到下一轮欢迎卡即停止。没有可靠起点时重试；已按旧规则建立的会话保持原绑定，不因升级重复分析。

聊天记录是输入主体；OpenAPI 不可见的 Copilot 摘要不补造。截图使用 macOS Vision OCR，失败时尝试 Tesseract；OCR 存在误识别和长度裁剪，图片占位符不能被当作已识别文字。

从工单分析创建的会话中追问历史消息时，使用会话里固定绑定的 `read_ticket_chat.py` 命令。它核验工单轮次、豆包会话和飞书本人身份，默认取本单范围内最近 20 条，最多 50 条。明确要求读截图时，在原命令末尾追加 `--with-images`；可加 `--before` 指定带时区的 ISO 8601 截止时间来定位更早的消息。每次最多尝试 4 张图片：用飞书 OpenAPI 下载同条消息的图片并做本地 OCR，临时原图处理后清理。不读取网页，不取其他附件，不发送消息、不改权限。占位符、失败状态不是已读图；OCR 无法识别布局等非文字内容。旧会话的原提示词不会自动更新，但原有固定命令可以追加该开关，无需重跑工单。

配置告警参考群后，每次分析由程序按 `alert_history_days` 向前滚动设置起止时间，使用本人权限限时分页读取，再筛选直接相关告警供模型引用。查询未查全会在报告头部注明，不能当作完整窗口无相关结果。未通过时窗与相关性筛选的告警不能引用；模型输出仍需人工审阅，不自动执行网络配置或回复客户。

## 文件与数据

| 文件 | 作用 |
|---|---|
| `project_config.py` / `config.example.json` | 集中配置读取、空输入保护、模板 |
| `start.sh` / `stop.sh` / `console.py` | 一键启停与关键日志控制台 |
| `watch_and_run.py` | 扫描、定位、并发调度、重试 |
| `read_oncall_chat.py` | 卡片解析、精确拉消息、元数据与 OCR |
| `cdp_client.py` | 专用浏览器生命周期与中英文工单字段解析 |
| `oncall_ai_summary.py` / `ai_task_guard.py` | 同任务进程锁、完成凭据、会话安全合并、提示词与模型输出 |
| `ticket_notify.py` | 异步机器人提醒、电话加急与防重复状态 |
| `deploy_check.py` | 部署环境与本人配置探测，结果只留本机 |
| `fetch_glata_auto.py` / `deploy/*.template` | 可选旧增量归档工具；不是完整监控必需步骤 |
| `vision_ocr.swift` / `build_vision_ocr.sh` | 本地 OCR 源码和编译脚本 |
| `test_*.py` | 合成数据离线回归，不调用真实电话/AI |
| `check_release.py` / `release_files.txt` / `make_dist.sh` | 白名单和隐私检查、生成干净分发包 |

本机业务产物：`oncall_chats/`（消息 JSON、输入文本、报告、分析/提醒/OCR/AI 会话状态）、`logs/`、根目录 `.ticket_cache.json`、`.watch.pid`、独立工具的 `.last_position`。都不入 Git。不要上传整个工作目录。

监控新报告使用 `<任务键>_summary.md`，不同转人工轮次分开保存，不再覆盖同群旧问题。手动 `--chat-id` 旧入口保持原文件名。`.watch_state.json` 新增 `tasks` 索引且兼容旧结构，不清空旧 seen/pending；`.ai_task_*.lock`、`.ai_done_*.json` 保护同任务进程与成功报告。完成凭据校验不一致时明确报错、不自动重跑。会话元数据在成功、失败及可获取超时输出时加锁合并保存；超时后的下一轮只续写同一会话，不重发完整问题。若报告中的告警引用未通过校验，程序保留原会话，只请求修订引用及其影响的结论，不重发开场或聊天记录；无法确认原会话时停止调用，不另开会话。查询窗口的起止时间不算告警事件，修订稿仍需通过相同的引用校验。其他失败若 CLI 未输出会话号，仍不能保证重试复用。

电话提醒仍保持原来按通知卡片独立处理的语义，本次合并仅针对 AI 分析，不改电话分支。

## 失败与排查

- 工单页定位失败：最多 6 次、通常间隔 300 秒；通用处理异常按现有逻辑 60 秒后重试。
- AI 失败：通常 120 秒后重试，累计上限 6 次。单次超时默认 420 秒；若仍超时，下一轮只续写同一会话，不重复发送完整问题。不是所有错误都等 5 分钟。
- 阶段三返回 `0` 写报告；`6/7` 表示 CLI/上游错误，不写假报告；`8` 表示群不可读，监控按现实现为终态。需要区分权限、成员变化和关闭，不扩大解释。
- `stop.sh` 只停监控，已启动的独立 AI 可能继续完成。新版 AI 同任务锁与完成凭据防止重启期间重复调用；返回 `9` 表示仍忙，等待 10 秒检查、不计失败，`10` 表示本机状态/产物校验失败。旧版已在运行的进程不持新锁，升级前应等旧分析结束再停启；历史会话和报告不会自动合并或删除。
- 模型推理/检索耗时受网络和服务影响，没有固定 RTT 承诺。本版未重新跑真实 AI 性能基准。

排查先看控制台，再看 `logs/watch-*.log` 与对应 `logs/ai-*.log`。CLI 兼容性和权限取决于实际部署版本，安装后先自检。

## 维护与更新

```bash
python3 -m unittest discover -p 'test_*.py' -v
python3 check_release.py
bash make_dist.sh
```

提交规范与安全边界见 [CONTRIBUTING.md](CONTRIBUTING.md) 和 [SECURITY.md](SECURITY.md)。GitHub Actions 使用合成数据回归，不配置个人凭证；私有仓库也不是业务数据备份盘。更新采用有说明的普通 commit，不强推、不随意删除本机状态。
