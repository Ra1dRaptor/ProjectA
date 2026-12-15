# ProjectA @VERSION@ 发行说明

本包含公开默认配置、两套公开示例人格、控制台、安装、更新和回滚工具、项目许可 `LICENSE`、第三方来源声明 `THIRD_PARTY_NOTICES.md` 与 `licenses/` 许可证全文。运行数据目录只含空占位。

首次安装默认无任务代理、无接收对象、`sender.dry_run: true` 且不真实发送；公开发送默认通道 `keymouse`（纯键鼠，不写微信进程内存）；隐私说明需在控制台确认后，真实发送与既有队列补发才会执行。

升级/回滚：先备份配置、数据库与自定义人格；使用 `python tools/update.py --check --from <新ZIP> --sha256 <摘要>` 预览，再以同参数升级；缺失或错误 SHA-256 会拒绝升级。回退使用 `rollback.bat` 或 `python tools/update.py --rollback`，配置/数据/待核对保留，回退后复验启动、自检与自测会话收件。

本说明不包含开发日志、内部审核证据或本机升级历史。
