# ProjectA

> 本机运行的 Windows 微信 AI 陪伴助手（公开测试版 v6.9.28，MIT 许可）。
> 本地优先、默认干跑、白名单目标、可审计与可回滚。

ProjectA 在本机 Windows 上读取你**已授权**的微信 4.x 桌面端会话，以可配置人格与记忆生成拟人回复，并提供每日提醒、主动问候、商家客服辅助、控制台管理、诊断与升级/回滚能力。所有配置、聊天数据库与日志默认只保存在本机；除你自行配置的模型接口及下文明确列出的联网功能外，不上传其他服务器。

## 当前状态

- 版本：`6.9.28`（2026-12-17，公开测试版，R15–R17 修订）。
- 发行件：`ProjectA_v6.9.28_20261217.zip`（标准包）与 `ProjectA_v6.9.28_pure.zip`（纯净包），同版本文档、许可与第三方声明随包提供；源码仓库以 MIT 许可公开（见 [`LICENSE`](LICENSE)），第三方资产仍按各自许可证（见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）。
- 试用前请先阅读 [`docs/隐私与试用说明.md`](docs/隐私与试用说明.md)、[`docs/安装指南.md`](docs/安装指南.md)、[`docs/已知限制.md`](docs/已知限制.md)。
- 公开测试版面向自行部署与受控试用；清洁机兼容、跨 DPI、24 小时浸泡等仍请按 [`docs/已知限制.md`](docs/已知限制.md) 自行验证并反馈。

## 功能概览

- **本地聊天助手**：对白名单内联系人与群聊生成回复；群聊仅在白名单群且被 @ 本机当前账号昵称时触发（@ 他人/群主不触发；账号身份证据不足时零触发零限流）。
- **人格与记忆**：多档案人格（公开示例档案 + 自定义档案）、长期记忆与摘要、关系状态；支持普通聊天、角色扮演与商家模式。
- **发送安全**：默认干跑（`sender.dry_run: true`）；公开默认通道 `keymouse`（纯键鼠，不写微信进程内存）；空值/未知通道按 `keymouse` 处理，旧 UIA/GUI 通道必须显式 `send_channel: uia|auto` **且** `allow_memory_write: true`（严格原生布尔）；预热、单条、分段、提醒、队列与文件发送统一校验隐私确认、授权目标/账号绑定、暂停与提交前检查，任何不确定零提交并进入「待核对」；文件发送仅支持已授权旧 GUI 通道并在控制台显示其能力/不可用原因。
- **标题识别与微信异常闸（R16/R17）**：当前会话标题只用 **UI Automation 只读** 读取标题带 Text 控件（不调用任何写/动作 pattern；点击/粘贴/回车仍走模拟键鼠），生僻字与群成员数不再被 OCR 误判；UIA 失败 fail-closed 且不回退 OCR。只有微信**进程异常消失**才立即停止助手与 UIA/发送入口（恢复需人工重启助手）；窗口最小化或被点 X 收起到托盘不算异常退出，助手继续收消息/排队并延后补发，窗口恢复后自动发送。
- **不抢键鼠与快速补发（R17）**：`user_busy` 默认阈值 3 秒，检测到用户键鼠活动时零注入、延后重排（用户忙碌/窗口隐藏 5 秒后重试，空闲后自动补发）；长耗时同步发送期间守护线程有界续写心跳（上限 420 秒），避免被看门狗误杀导致漏发；同一正文已确认落库不会重复记账。
- **提醒与主动消息**：每日固定提醒、群提醒单一记账、主动问候引擎（静默时段默认不打扰）；定时重试责任唯一，结果不确定时持久化待核对。
- **控制台**：首次配置检查、隐私确认、联系人/群/人格/模型设置、试发（仅唯一授权目标）、待核对与诊断包预览/导出。
- **运维能力**：带 SHA-256 强制校验的升级与回滚、数据库备份/修复、日志轮转、诊断包与自检工具。
- **隐私优先**：默认不启用 Agent 派任务；默认不写微信进程内存；诊断包只含结构化摘要/原因码/计数。

## 系统要求

- Windows 10/11 x64，已安装并登录微信 4.x 桌面端；需管理员权限运行服务（Windows UIPI 限制键鼠输入到高完整性进程）。
- **Python 3.12+ x64**（3.12 / 3.13 验证；`install.py --check` 与 `--check-ready` 会拒绝 3.10/3.11 或 32 位解释器）；核心依赖见 [`requirements-core.txt`](requirements-core.txt)，音视频选配见 [`requirements.txt`](requirements.txt)。
- 一个可用的 OpenAI 兼容模型接口（`base_url` / `model` / `api_key`）或你已配置的其他受支持提供方。

## 快速开始（使用发行 ZIP）

1. 从 Releases 下载 `ProjectA_v6.9.28_20261217.zip` 与同名 `.sha256`（或 `SHA256SUMS.txt`），或从源码构建（见下文先运行 `python tools\fetch_model.py`），核对校验值后解压到可写目录（建议路径尽量短且不含空格）。
2. 在解压目录用 `python install.py --check` 做安装前诊断（平台 Windows 64 位/Python 3.12+、微信目录与核心依赖；尚未配置属正常状态）；首次安装运行 `python install.py` 按向导填写模型接口、模型名、访问密钥、自测会话 wxid/显示名与公开人格（默认无需 Agent）；完成向导后用 `python install.py --check-ready` 做完整检查（环境与有效配置均就绪才退出 0）。
3. **服务与界面是两个入口**：
   - 服务：双击 `run_bridge.bat`（会请求管理员权限）或运行 `python tools\supervisor.py`；开机自启需另执行 `python install.py --autostart`。
   - 控制台：双击 `启动控制台.bat`（或 `python -m bridge.web.console --port 625 --open`），浏览器打开 `http://127.0.0.1:625`。
4. 在控制台完成「首次配置检查」，阅读并点击「确认隐私与试用说明」，先保持默认干跑对自测会话验证流程；确认接收对象无误、且你已获授权后，再在控制台关闭干跑并发一条合成测试消息在接收端确认送达，最后才启用自动回复/提醒/主动消息。
5. 详细步骤见 [`docs/使用手册_v6.9.28.md`](docs/使用手册_v6.9.28.md)、[`docs/快速上手.md`](docs/快速上手.md)、[`docs/故障排查.md`](docs/故障排查.md) 与 [`docs/隐私与试用说明.md`](docs/隐私与试用说明.md)。

## 联网功能边界

除你配置的模型接口外，助手在以下条件会主动联网（均属本机发起，详见 [`docs/隐私与试用说明.md`](docs/隐私与试用说明.md)）：

- 模型调用：对话/摘要/判断/图片理解发送上下文或图片数据到 `llm.base_url`（及可选备用接口）。
- 入站链接/卡片展开：对含 http(s) 链接或卡片的消息抓取目标站点标题/正文（发送目标 URL 与 HTTP 头）；公开发行模板默认关闭浏览器补抓（`research.browser_fetch: false`）。
- 联网检索：仅在 `research.enabled: true` 且用户提出明确检索需求时访问搜索与来源站点（默认关闭）。
- 天气/新闻/热搜/更新：分别仅在 `weather.enabled`、proactive/news/hot 来源、`update.enabled` 等显式开启时访问对应公开服务（公开模板默认关闭）。
- 媒体下载与可选模型：下载收到的表情/媒体资源（含目标 URL 与 HTTP 头）；首次使用语音转写时 faster-whisper 可能从模型镜像下载模型文件。

## 从源码构建与复验

仓库包含打包与门禁脚本，可从当前源码确定性重建发行包：

```bat
pip install pyyaml
python tools\check_public_repo.py
python tools\fetch_model.py
python tools\package.py
python tools\build_clean_delivery.py --standard dist\ProjectA_v6.9.28_20261217.zip
python tools\selfcheck_v4_delivery.py --root . --standard dist\ProjectA_v6.9.28_20261217.zip --pure delivery\pure\ProjectA_v6.9.28_pure.zip
```

说明：为便于通过 GitHub 网页/API 分发源码，仓库不直接存放 16 MB 的第三方模型二进制；构建前运行 `python tools/fetch_model.py` 从 `THIRD_PARTY_NOTICES.md` 登记的来源下载并逐字节校验 SHA-256（CI 同样先执行该步骤）。

`tools/package.py` 按固定成员清单与固定 ZIP 元数据生成标准包，`tools/build_clean_delivery.py` 生成纯净包；`tools/selfcheck_v4_delivery.py` 独立校验成员、来源、敏感标记与哈希；CI 配置见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)。源码/Release 分发范围与维护命令见 [`docs/RELEASING.md`](docs/RELEASING.md)。

## 仓库结构

```text
bridge/        运行时核心（聊天、记忆、人格、安全护栏、发送、控制台后端）
bridge/web/    本地控制台路由与静态页面
models/        yamnet 声音事件模型（第三方，Apache-2.0；来源见 THIRD_PARTY_NOTICES.md）
docs/          使用手册、安装、故障排查、已知限制、隐私与试用说明、发行模板、发布手册
persona/       公开示例人格与模板（不含私人档案）
tools/         打包、升级回滚、备份导出、体检与自检工具
install.py     安装体检与首次配置向导
*.bat          一键安装、启动服务/控制台、回滚与浸泡脚本
config.yaml    公开默认配置（不含密钥与真实联系人；首次安装生成个人配置）
LICENSE        MIT 许可证（第三方资产按各自许可证）
THIRD_PARTY_NOTICES.md  第三方资产来源、版本、摘要与许可声明
licenses/      Apache-2.0 及 TensorFlow Models 许可证全文
```

说明：`bin/wx.exe`（wx-cli v0.3.0）因上游访问受限且无法核验再分发许可，已从公开仓库与两份发行包移除；默认 `reader.engine: replica` 不依赖它。

## 隐私与安全

- 不要把 `config.secret.yaml`、`config.override.yaml`、`data/`、`logs/`、`private/`、真实人格或任何 API Key 提交到仓库或 Issue。
- 运行数据默认写入本机 `data/`、`logs/`、`backup/` 与 `persona/`；这些路径已在 `.gitignore` 中排除（保留空目录占位）。
- 模型调用与联网功能的数据字段见 [`docs/隐私与试用说明.md`](docs/隐私与试用说明.md)。
- 安全问题请按 [`SECURITY.md`](SECURITY.md) 私下报告，不要在公开 Issue 中粘贴密钥或聊天内容。

## 免责声明

本项目为独立第三方工具，与腾讯/微信官方无关；微信及相关商标归其权利人所有。使用自动化能力可能受微信客户端版本、平台规则与当地法律约束，请仅在获得授权的账号与会话中使用，并自行评估合规风险。软件按“现状”提供，不附带任何明示或暗示担保；详见 [`LICENSE`](LICENSE) 与 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 许可

本项目以 [MIT License](LICENSE) 开源发布（Copyright (c) 2026 ProjectA contributors）。第三方组件与资产（包括 `models/yamnet/*`、Python 依赖等）仍遵循各自原始许可证，详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) 与 `licenses/`。
