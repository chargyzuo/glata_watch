<title>glata_watch · DEPLOY 部署教程</title>

# 部署教程

适用 macOS Apple Silicon。按顺序执行；任何一步失败就停止，不跳过授权、不改源码绕过。

链路：准备环境 → 登录 doubao 与 lark-cli → 填写本人 ID/会话 → 登录 Glata → 启动 → 新工单验收。

## 1. 准备环境

需要 Chrome、Node 18+、Python 3.12、Apple Command Line Tools；官方 doubao CLI 目前只支持 macOS ARM64，Intel Mac 不走本流程。

```bash
xcode-select -p
# 未安装时执行，安装完重开终端
xcode-select --install
node -v
node -p "process.platform + '-' + process.arch"
python3.12 --version
test -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

# 目标目录已有 glata_watch 时不要重复 clone
git clone https://github.com/chargyzuo/glata_watch.git
cd glata_watch
git log -1 --oneline
head -5 CHANGELOG.md   # 首条版本应不低于 0.1.3
python3.12 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
bash build_vision_ocr.sh
```

node -p 必须输出 darwin-arm64；Python 可用官方安装器；OCR 使用本机 Swift 编译，不复制其他架构产物。

## 2. 安装并登录两个 CLI

doubao 负责分析，lark-cli 负责读取消息。两者都装到 \~/.local/glata-tools，避免污染系统目录。

```bash
export PATH="$HOME/.local/glata-tools/bin:$PATH"
npm install -g '@bytedance/doubao-cli' --prefix "$HOME/.local/glata-tools" --registry=https://registry.npmjs.org/
export DOUBAO_CLI_BIN="$HOME/.local/glata-tools/bin/doubao"
"$DOUBAO_CLI_BIN" --version
"$DOUBAO_CLI_BIN" auth status --verify
# 未登录或失效时才执行，扫码后等待命令成功
"$DOUBAO_CLI_BIN" login --qr=png
"$DOUBAO_CLI_BIN" model list --json
```

模型列表应包含 DeepSeek V4.1 Flash；不要把默认模型替换成其他模型。

```bash
npm install -g '@larksuite/cli@1.0.100' --prefix "$HOME/.local/glata-tools" --registry=https://registry.npmjs.org/
export LARK_CLI_BIN="$HOME/.local/glata-tools/bin/lark-cli"
export LARK_CLI="$LARK_CLI_BIN"
"$LARK_CLI_BIN" --version
# 首次没有可用应用时执行一次；已有配置不要重复 init
"$LARK_CLI_BIN" config init
```

独立 CLI 的用户授权：先申请最小读取权限，再本人扫码；扫码不等于已保存令牌，必须完成同一次 device-code 登录。

```bash
"$LARK_CLI_BIN" auth login --scope "offline_access im:chat:read im:message:readonly im:message.p2p_msg:get_as_user im:message.group_msg:get_as_user contact:user.base:readonly contact:user:search" --no-wait --json
# 从返回值取 verification_url 生成二维码
"$LARK_CLI_BIN" auth qrcode "<verification_url>" --output ./logs/lark-user-auth.png --size 512
open ./logs/lark-user-auth.png
# 本人扫码确认后，用同一次 device_code 完成登录
"$LARK_CLI_BIN" auth login --device-code "<device_code>"
"$LARK_CLI_BIN" auth status --json --verify
"$LARK_CLI_BIN" contact +search-user --user-ids me --as user --format json
```

必须看到 identities.user.available=true；只有机器人可用不算本人授权成功。本人查询结果里的 open_id 填 target_user_id，localized_name 填 target_user_name。链接、device_code、二维码只留本机。

## 3. 填写会话与本机配置

从本人飞书会话设置读取 ID，不能抄截图里的值。三个 ID 各管一件事：Glata 私聊用于监听，提醒群用于发消息，告警群只给 AI 做参考。

![这是Glata机器人的操作界面截图，用于演示获取配置所需会话ID的操作指引。界面右侧的设置面板中，“单聊消息推送”选项下方的会话ID文本框被红色方框重点标注，对应教程中Glata私聊关联config.local.json的chat_id的相关说明，提示用户在此处获取对应的ID数值，截图仅为位置示意，实际取值以用户自身的会话信息为准。](https://feishu.cn/file/ZveQbcIOVonD31xzYTqcxT5Zn5H)

**图1：**Glata 私聊 → config.local.json 的 chat_id。

![这是一张深色主题的即时通讯群聊界面截图，用于演示Glata私聊对应config.local.json中chat_id的取值位置。界面左侧是群聊的消息对话区域，展示了多条测试类聊天消息；界面右侧是群聊的设置面板，底部“群ID”字段后显示了一串以oe_c开头的字符序列，该字段区域被红色方框重点标注，明确指示此处就是需要获取填写的chat_id的对应位置，提示用户自行复制自身对应会话的ID完成配置。](https://feishu.cn/file/Fbf7bOtBeoZNwKxPblzcI1fpnVf)

**图2：**提醒输出群 → notify_chat_id。

![这张截图是部署教程里的配置取值示例，用来展示获取提醒输出群对应notify_chat_id的操作界面。截图右侧设置栏的下方区域，用红色方框醒目标注出当前群聊的ID字段，该字段就是需要填写的notify_chat_id的对应取值，页面同时还显示了两条SONET相关的告警日志内容，教程提示此处仅为位置示意，实际填写的取值需要以用户本人的对应会话ID为准。](https://feishu.cn/file/NvJlbbBnpoTW6txn1uicdjpOnNf)

**图3：**告警参考群 → alert_reference_chat_id。

截图只示意位置，取值以本人会话为准。配置模板不要覆盖他人的文件。

```bash
umask 077
if [ ! -e config.local.json ]; then cp config.example.json config.local.json; fi
chmod 600 config.local.json
nano config.local.json
```

```JSON
{
  "lark_cli_bin": "",
  "chat_id": "",
  "target_user_name": "",
  "target_user_id": "",
  "target_user_ids": [],
  "bot_app_id": "",
  "bot_app_secret": "",
  "notify_open_id": "",
  "notify_chat_id": "",
  "alert_reference_chat_id": "",
  "doubao_cli_bin": "",
  "ai_model": "DeepSeek V4.1 Flash",
  "alert_history_days": 3,
  "allowed_skills": null,
  "watch_interval": 2,
  "browser_mode": "headless",
  "inference_health": false,
  "model_health_timeout": 20,
  "login_wait": 300,
  "dom_wait": 15,
  "cdp_port": 9222,
  "cdp_profile": "~/.glata_cdp_profile",
  "chrome_bin": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "home_url": "https://glata.bytedance.com",
  "workers": 3,
  "ai_timeout": 420,
  "notify_mode": "off",
  "background": false,
  "ocr_img_dir": "/private/tmp/oncall_imgs",
  "ocr_tesseract_bin": "tesseract",
  "ocr_lang": "eng+chi_sim",
  "ocr_vision_bin": ""
}
```

lark_cli_bin 填上面 LARK_CLI_BIN 的绝对路径；doubao_cli_bin 可留空，由 PATH 候选解析。target_user_id、target_user_name、chat_id 必填；bot_app_id 与 bot_app_secret 成对，只在电话提醒时填，不使用提醒时留空；notify_open_id、notify_chat_id、alert_reference_chat_id 不使用时留空，不要填说明文字。

ai_model 默认 DeepSeek V4.1 Flash；启动命令 --model 显式传入时优先于本配置，未新增模型环境变量。alert_history_days 为整数 1..30，默认 3；窗口取本次运行时刻往前 days 天的 24 小时闭区间，0、空、越界或非整数在配置层拒绝，超窗历史不进上下文、不被引用。allowed_skills 三态：null 为旧版兼容（legacy，无强清单隔离保障，不新增授权）；[] 拒绝全部；非空为申请条目 {name, purpose, allowed_actions, mode}。当前 CLI 不支持 skill/tool 强只读门禁，[] 与申请条目在执行前 fail-closed 明确拒绝，仅配置与结构预览可见，不静默放开；上述 fail-closed 拒绝与告警硬 gate 已按本轮本地验收，CLI 执行层强门禁与后续中央接线仍以最终验收为准。

可选启动参数（一般保持默认；取值优先级：命令行显式参数 > 显式环境变量 > 本机 JSON > 内置默认；环境变量键存在即标 env 来源（含空值），必要字段为空会报错、不静默回落，来源在诊断中标注 env/json/default）：watch_interval 默认 2 秒；browser_mode 默认 headless；inference_health 默认 false；model_health_timeout 默认 20 秒；login_wait 默认 300 秒；dom_wait 默认 15 秒；cdp_port 默认 9222；cdp_profile 默认 \~/.glata_cdp_profile；chrome_bin 默认本机 Chrome 路径；home_url 默认 https://glata.bytedance.com；workers 默认 3；ai_timeout 默认 420 秒；notify_mode 默认 off（human/all 由 -at 启动参数切换）；background 默认 false；ocr_img_dir 默认 /private/tmp/oncall_imgs；ocr_tesseract_bin 默认 tesseract；ocr_lang 默认 eng+chi_sim；ocr_vision_bin 留空时回退内置候选。

同一字段环境变量键存在即生效并标注 env 来源（含空值）；必要字段为空会报错、不静默回落。bot_app_id 与 bot_app_secret 必须成对且来源一致，仅部分被环境变量覆盖或来源不一致时停止并提示，不自动改写。OAuth 授权、钥匙串、浏览器 profile 登录态、已读标记、缓存与日志都不是业务配置，不并入 config.local.json。config.example.json 是随发行携带的样例资产，运行时不读取、不需要编辑；本机运行配置只编辑 config.local.json。

```bash
bash start.sh --diagnose   # 只读完整诊断，不启动监控
```

诊断只读核对配置、本人身份与 Glata 会话可读性等；失败就停止，不要清去重状态或换机器人身份。

## 4. 首次登录 Glata 网页

飞书 CLI 授权和 Glata 网页登录是两件事。专用浏览器使用独立调试端口与本机专用 profile（默认 127.0.0.1:9222、\~/.glata_cdp_profile），登录态只保存在该 profile；首次登录用有窗口浏览器由本人完成扫码/SSO，不要复用其他 Chrome profile，也不要复制他人凭证。

```bash
bash stop.sh --all
GLATA_BROWSER_MODE=headed python3 cdp_client.py --ensure-browser
# 在打开的窗口访问 https://glata.bytedance.com，确认能打开自己有权限的工单
python3 cdp_client.py --stop-browser
```

## 5. 启动前自检

```bash
# 只读完整诊断：不启动监控、不启停浏览器；monitor 运行期间也可运行
bash start.sh --diagnose

# 需要手动离线回归时（测试会临时启停专用浏览器，先停监控）
bash stop.sh
python3 -m unittest discover -p 'test_*.py'
python3 project_config.py --check
python3 deploy_check.py --offline
```

普通 bash start.sh 启动前会跑同一套统一预检：本机配置、关键依赖、本人 OAuth 身份与 Glata 会话可读、doubao 登录态与目标模型目录（最近 AI 失败记录只读列出，默认不发推理提示词）、专用 Chrome 端口/profile 与会话 DOM、可选提醒模式前置、已有实例与提醒模式冲突。诊断只代表启动时刻就绪，不代表运行期永不故障；预检失败不放大 AI 任务 420 秒超时。

可调参数（一般保持默认）：GLATA_LOGIN_WAIT 为交互终端 headed 登录的有界等待秒数，默认 300；GLATA_MODEL_HEALTH_TIMEOUT 为 doubao 登录态与模型目录探测的超时秒数，默认 20。

## 6. 启动与停止

每个新终端先进入项目并激活虚拟环境；以下启动方式只选一条，不要连续启动。

```bash
cd glata_watch
source .venv/bin/activate
export PATH="$HOME/.local/glata-tools/bin:$PATH"
export DOUBAO_CLI_BIN="$HOME/.local/glata-tools/bin/doubao"

bash start.sh              # 只做人工工单 AI 分析（启动前统一预检）
# bash start.sh -at        # 人工工单 + 机器人 @本人并电话加急
# bash start.sh -at all    # 所有 @本人工单都提醒，告警仍不进 AI
# bash start.sh --diagnose # 只读诊断，不启动监控
```

浏览器默认 headless 后台运行、不弹窗；已登录的专用会话静默复用。其他 AI 或后台部署使用 GLATA_BG=1 bash start.sh，避免前台控制台占用；查看关键日志用 python3 console.py。会话失效时，仅交互终端会在同一专用 profile 起 headed 窗口由本人扫码/SSO，有界等待回跳接待页后回 headless 复检；非交互环境不弹窗、不无限阻塞，给出原因和下一步后非零退出。

```bash
bash stop.sh       # 停监控，已启动的 AI 可能继续收尾
bash stop.sh --all # 同时停专用 Chrome，保留登录 profile
```

启动后等一张自己的新人工工单：确认自动入队、生成报告、报告证据可追溯，且下一轮扫描没有被 AI 阻塞。启动脚本不会自动提升权限、不切换身份、不删除本机状态、不回放旧工单；已有实例或提醒模式冲突时拒绝重复启动，先 bash stop.sh 再按新参数启动。

## 7. 电话提醒

不需要电话就跳到第 8 节。复用或新建企业自建应用，添加机器人，申请以下三个应用身份权限并发布；把机器人加入专用提醒群，允许其加急。

**自建应用申请：**进入 [飞书开放平台开发者后台](https://open.larkoffice.com/app)，点击“创建企业自建应用”，填写应用名称、描述及图标后创建。

**添加机器人能力：**进入上面创建的应用 → 应用能力 → 添加应用能力 → 按能力添加 → 机器人 → 添加。[查看添加机器人操作图示](https://bytedance.larkoffice.com/wiki/XG41wphwEipZAcknlIVcpwmSnUX#XKHfdo9iHovg7IxNMZ4cxQCinkc)；权限仍按下表的三个应用身份权限申请，不照搬链接文档中其他业务的配置。

| 权限 | 用途 |
|-|-|
| im:message:send_as_bot | 机器人发消息 |
| im:chat.members:read | 读取群成员，确认本人 ID |
| im:message.urgent:phone | 给自己发出的消息电话加急 |

机器人凭证统一填在 config.local.json 的 bot_app_id 与 bot_app_secret。旧版 app_secret.json 仅作迁移来源：首次运行 python3 project_config.py --migrate-credentials 一次性并入本机 JSON，复核无误后再移除旧文件；运行时不再回落旧文件，secret 不回显到日志或报告。

```bash
chmod 600 config.local.json
python3 ticket_notify.py --check
bash start.sh -at
```

check 只读，不发消息不拨电话。真实验收只等一张新工单，确认机器人 @本人、正文“你有新工单！！！！”、电话加急成功，同时 AI 报告照常生成。失败或结果不确定不自动重拨，不删除提醒状态强制重试。

## 8. 常见问题

| 现象 | 处理 |
|-|-|
| 配置校验失败 | 检查 config.local.json 是否为严格 JSON、必填 ID 是否已填 |
| lark-cli 授权失败 | 确认使用独立 CLI、本人 OAuth 完成；不要借用他人 token |
| Glata 页面读不到 | 以页面 DOM 正文判定登录态；同专用 profile 起 headed 窗口本人扫码/SSO，回跳接待页后回后台复检；确认工单权限和页面字段 |
| 230002 群不可读 | 可能未入群、被移出或群已关闭；当前按不可读处理，不据此认定已解决 |
| OCR 为空 | 确认本机 Vision 已编译、截图可读；不要把未识别文字当事实 |
| AI 超时 | 默认 420 秒；仍超时会复用同一会话续写，不重发完整问题；预检不放大该超时；查看 logs/ai-\*.log |
| 同一工单重复会话 | 检查任务键、.watch_state.json 的 tasks 和 .ai_sessions.json；不要删状态试探 |
| 工单已关闭但仍有通知 | 以工单页关闭状态为准；正常跳过，不强行重试 |
| 启动诊断非零退出 | 按诊断报告标注的类别核对：配置与依赖、本人身份或 Glata 可读、doubao 登录或模型目录、专用浏览器/profile、提醒前置、进程或模式冲突、登录等待超时；脚本不自动升权限、不换身份、不删状态、不回放旧单 |
| 运行期登录态/权限/模型服务异常 | 这类故障运行期仍可能发生，启动预检不能保证其永不出现；按 logs/watch-\*.log 与 logs/ai-\*.log 排查，不要把重启自检当作已恢复 |
| 模型目录可用但推理不通 | 目录与推理服务是两层；默认诊断只查登录态与模型目录、列出最近本地 AI 失败，不发推理提示词；如需隔离有界推理探测，显式设置 GLATA_INFERENCE_HEALTH=1 后重跑 --diagnose，探测失败不等于目录不可用 |

日常排障先看 logs/watch-\*.log 和对应 logs/ai-\*.log。oncall_chats/ 下的状态、会话和报告是本机业务数据，不随 Git 更新，也不要整目录上传或清空。运行期故障不因重启自检而保证消失；诊断失败以非零退出并标注类别，具体编号随实现整理，以本机 --diagnose 输出为准。