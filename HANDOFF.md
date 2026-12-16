# HANDOFF（公开仓库状态）

- 当前公开候选版本：`6.9.28`（2026-12-16，小范围试用候选）。
- 公开仓库包含运行源码、公开示例人格、发行文档与打包门禁工具；不含私人配置、密钥、真实联系人、真实聊天数据与内部审核记录。
- 发行包由 `python tools/package.py` 与 `python tools/build_clean_delivery.py` 确定性构建；CI 运行 `tools/check_public_repo.py` 与发行包校验。
- 首发附件：`ProjectA_v6.9.28_20261216.zip`、`ProjectA_v6.9.28_pure.zip` 及对应 `.sha256`。
- 2026-12-16 R12 修订：主动消息每位开启主动的联系人每天保底 1 条；标题 OCR 归一化兼容竖线分隔符变体（含 `|` 联系人名），修复提醒发送时的标题误判。
- 后续状态：清洁 Windows 兼容（跨 DPI/OCR/24h）与受控外部试用仍待验证；真实发送默认保持关闭（`sender.dry_run: true`），仅授权试用者按 `docs/隐私与试用说明.md` 确认后自行开启。
- 维护者发布前请复核 `docs/已知限制.md`、`SECURITY.md` 与 `LICENSE`，不要把内部记录或个人数据提交进仓库。
