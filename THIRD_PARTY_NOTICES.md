# ProjectA 第三方资产与来源声明（THIRD_PARTY_NOTICES）

本文件随 ProjectA 源码仓库、标准发行包与纯净发行包一并提供。版本基线：v6.9.28（2026-12-16 修订）。
项目自身许可见 `LICENSE`（MIT License）。第三方资产继续按各自原始许可证分发，本声明不改变其许可。

## 1. 随包第三方文件（当前保留）

| 文件 | 大小 | SHA-256 | 来源与版本 | 许可证 |
|---|---:|---|---|---|
| `models/yamnet/yamnet_3s.onnx` | 16,109,405 B | `47363761b27c34fe1f9da8177c40589e9714b422e129f3210be730338f8cf72c` | RKNN Model Zoo `examples/yamnet` 发布件；下载地址 `https://ftrg.zbox.filez.com/v2/delivery/data/95f00b0fc900458ba134f8b180b3f7a1/examples/yamnet/yamnet_3s.onnx`（2026-12-16 重新下载与本地逐字节 SHA-256 一致） | Apache-2.0（上游仓库及再分发条款见下） |
| `models/yamnet/class_map.txt` | 8,203 B | `108826ee87f1c9ef2c907e73dadfb9444141fda2069f742b568bd3a93c71da1d` | `https://raw.githubusercontent.com/airockchip/rknn_model_zoo/main/examples/yamnet/model/yamnet_class_map.txt`（2026-12-16 下载摘要一致） | Apache-2.0（RKNN Model Zoo / YAMNet 类别表） |

- 上游仓库：**RKNN Model Zoo**，`https://github.com/airockchip/rknn_model_zoo`，`examples/yamnet`（2026-12-16 读取的目录/说明提交 `837db8e992815ff8647eadb709f07067f4bc3a71`）。该仓库根 `LICENSE` 为 Apache License 2.0，完整文本随附于 `licenses/Apache-2.0.txt`（SHA-256 `c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4`）。
- YAMNet 模型来源：Google **YAMNet**（AudioSet 事件分类），TensorFlow Models `research/audioset/yamnet`（`https://github.com/tensorflow/models/tree/master/research/audioset/yamnet`，文档 `https://www.tensorflow.org/hub/tutorials/yamnet`）；TensorFlow Models 仓库许可证为 Apache License 2.0，随附文本 `licenses/TensorFlow-Models-LICENSE.txt`（SHA-256 `5b17814bf0de8cf65069bc6d7cc38cff19fcaa864d243423ad3ef3db01b52385`，Copyright 2022 Google LLC）。原始权重由 Google 发布（`https://storage.googleapis.com/audioset/yamnet.h5`）；本包使用的 `yamnet_3s.onnx` 为 RKNN Model Zoo 提供的 ONNX 转换版本，ProjectA 未修改该文件。
- 用途：本地音频事件识别（`bridge/audio_events.py`），仅在用户启用相关可选能力时使用；不联网。商标与名称仅用于来源归属说明，不代表上游对 ProjectA 的认可或背书。

## 2. 已从公开仓库与发行包移除的资产

| 资产 | 原摘要 | 结论 |
|---|---|---|
| `bin/wx.exe`（wx-cli v0.3.0，Rust 单文件 CLI） | SHA-256 `8c06b00770e450256b677373238abd96be10f6dbdabd22f142ad42bd91a6fa53` | 原上游 `https://github.com/jackwener/wx-cli` 在 2026-12-16 查询返回 HTTP 451 Repository access blocked，无法核验当前许可证与再分发许可；按 CO-R9-004 要求**从公开仓库、标准包与纯净包移除**。默认 `reader.engine: replica` 不依赖该文件；核心聊天/发送/提醒/控制台功能不受影响。`tools/fetch_media_deps.py` 不下载该文件。 |

## 3. 运行时 Python 依赖（不随包内嵌）

`requirements-core.txt` 与 `requirements.txt` 仅列出依赖名，由使用者用 pip 从包索引安装，各依赖遵循其自身许可证（安装后可在 Python `site-packages` 的 METADATA 查看）。当前验证环境示例（非固定版本要求）：`wechatauto-replica 1.2.9`（Apache-2.0）、`PyYAML`（MIT）、`psutil`（BSD-3-Clause）、`uiautomation`（Apache-2.0）、`pywin32`（PSF）、`openpyxl`（MIT）、`python-pptx`（MIT）、`xlrd`（BSD）、`Pillow`/`cryptography`/`zstandard` 等按各自元数据许可。

## 4. 分发前核对

- 两份发行包与仓库均包含本文件、`LICENSE` 与 `licenses/Apache-2.0.txt`、`licenses/TensorFlow-Models-LICENSE.txt`；`tools/selfcheck_v4_delivery.py` 在打包/校验时核对成员与来源。
- 项目已采用 MIT 许可证（`LICENSE`）；本第三方声明独立保留，第三方资产仍按各自原始许可证分发。公开仓库不直接存放 16 MB 的 `models/yamnet/yamnet_3s.onnx`，构建前由 `tools/fetch_model.py` 按上表来源下载并核对 SHA-256。
