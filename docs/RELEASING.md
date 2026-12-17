# ProjectA 公开发布（GitHub Repository / Release）维护手册

本手册面向仓库维护者，说明如何从本仓库重建发行包、校验并发布到 GitHub。发布动作对外可见，须由仓库所有者确认并执行（或明确授权）。

## 源代码与 Release 的分发范围

- **源码仓库**：公开源码、公开示例人格、文档、打包/门禁工具与 `LICENSE` / `THIRD_PARTY_NOTICES.md` / `licenses/`；不包含真实配置、密钥、聊天数据库、日志、备份或内部审核证据。
- **GitHub Release 附件**：仅 5 个文件——标准 ZIP、标准 ZIP 的 `.sha256`、纯净 ZIP、纯净 ZIP 的 `.sha256`、`SHA256SUMS.txt`。两者版本/构建必须来自同一固定提交。
- **反馈渠道**：不要在公开 Issue 粘贴密钥或聊天内容；安全/隐私问题按 `SECURITY.md` 通过仓库所有者公布的安全渠道私下反馈，普通问题使用仓库 Issue 模板（如启用）。发布记录保留在内部即可，不进入公开仓库。
- **既有本地数据**：升级/回滚只替换代码与文档，保留 `config*.yaml`、`data/`、`logs/`、`persona/` 与待核对记录；`bin/wx.exe` 已从候选移除，升级时会清理旧副本并可从升级前像恢复。

## 发布前检查

1. 确认 `LICENSE`（当前为 MIT License）、`THIRD_PARTY_NOTICES.md`、`licenses/*` 与 `SECURITY.md` 已由所有者核对；如调整许可，先替换 `LICENSE` 并同步 `README.md` 的许可段落。
2. 确认版本号：`VERSION.txt`、`CHANGELOG.md`、`docs/使用手册_v<版本>.md` 一致。
3. 确认工作区干净，不含 `config.secret.yaml`、`config.override.yaml`、`data/`、`logs/`、`private/`、真实人格或密钥：

   ```bat
   git status --short
   python tools\check_public_repo.py
   ```

4. 公开仓库克隆后先运行 `python tools\fetch_model.py` 下载并校验 YAMNet 模型；再运行 `python tools\package.py`（需要 `pip install pyyaml`）与 `python tools\build_clean_delivery.py --standard dist\ProjectA_v<版本>_<日期>.zip`，再以 `tools\selfcheck_v4_delivery.py` 校验；生成/核对 `SHA256SUMS.txt`（两包各自摘要与文件名一致）。同一源码应重建出完全相同的 ZIP 摘要。
5. 在 GitHub Actions 上确认 `repo-check` 工作流通过（Windows + Python 3.12/3.13）。
6. 公开历史卫生：新仓库必须从当前干净工作树建立独立公开历史（不得携带包含已移除 `bin/wx.exe` 的旧提交）；发布前对 `main`、tag 与 bundle 全部可达对象核对旧路径与旧 blob（`git rev-list --all --objects -- bin/wx.exe` 为空，旧 blob `5bb610db…` 不可达/不存在），在独立 fresh clone 中复验。升级从旧版 updater 首次转版时，先按 Release 附件 `SHA256SUMS.txt` 用 `Get-FileHash` 手工核对 ZIP 摘要，再运行升版；新版控制台/工具会在停服前校验 `.sha256` 并以真就绪条件判定成功或自动回滚。

## 创建公开仓库（首次）

外部可见操作，需所有者明确批准后执行：

```bash
git remote add origin https://github.com/<owner>/<repo>.git
git push -u origin main
```

仓库应设置为 Private 先核对成员与内容，再按所有者决定公开；公开前的可见性、目标仓库与发布资产须取得用户批准。

## 创建 GitHub Release

将重建得到的标准/纯净包与校验文件作为附件上传（共 5 个，缺一不可）：

- `dist/ProjectA_v<版本>_<日期>.zip`
- `dist/ProjectA_v<版本>_<日期>.zip.sha256`
- `delivery/pure/ProjectA_v<版本>_pure.zip`
- `delivery/pure/ProjectA_v<版本>_pure.zip.sha256`
- `SHA256SUMS.txt`

发布说明可使用 `docs/更新说明_v<版本>.md`。示例（`gh` 需已登录且有仓库写权限）：

```bash
git tag -a v6.9.28 -m "ProjectA v6.9.28 trial release candidate"
git push origin v6.9.28
gh release create v6.9.28 \
  dist/ProjectA_v6.9.28_20261216.zip \
  dist/ProjectA_v6.9.28_20261216.zip.sha256 \
  delivery/pure/ProjectA_v6.9.28_pure.zip \
  delivery/pure/ProjectA_v6.9.28_pure.zip.sha256 \
  SHA256SUMS.txt \
  --title "ProjectA v6.9.28 小范围试用候选" \
  --notes-file docs/更新说明_v6.9.28.md
```

## 发布后核对

- 从 Release 页面下载两个 ZIP 与两个 `.sha256`、`SHA256SUMS.txt`，逐个核对 5 个附件：两包实际 SHA-256 与 sidecar、总清单一致，版本与 Git 标签一致；
- 干净解压标准包，运行 `python install.py --check`；按手册安装依赖，走首次配置、隐私确认、干跑演练与授权自测收件；
- 按 `docs/小批量测试说明.md`、`docs/隐私与试用说明.md` 与 `docs/已知限制.md` 向小范围试用者说明边界；
- 记录发布票号、Git 提交、5 个附件 SHA-256 与 Actions 运行链接。

## 安全与清理

- 一旦误提交密钥：立即在供应商处吊销/轮换，再清理历史（`git filter-repo`）并强制推送；仅删除文件不等同吊销。
- 不要将内部审核证据、诊断包、日志、备份或真实聊天记录提交到公开仓库。
- 固定仓库只读文档与 Issue 模板提醒用户不要粘贴真实聊天/密钥。
