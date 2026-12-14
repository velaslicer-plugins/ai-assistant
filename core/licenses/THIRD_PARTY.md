# 第三方依赖

核心只用宽松许可的依赖（README 规则 1）。每加一个依赖都记在这里。

| 依赖 | 版本 | 许可 | 用途 | 备注 |
|---|---|---|---|---|
| numpy | 2.5.5 | BSD-3-Clause（另含 0BSD、MIT、Zlib、CC0 的子组件） | 数组运算 | |
| scipy | 1.18.1 | BSD-3-Clause | 连通域、KD 树、稀疏图、优化 | Windows 轮子自带 OpenBLAS（BSD-3）和 GCC 运行库（GPL-3.0 **带 GCC 运行库例外**，允许闭源程序链接分发） |
| pillow | 13.0.0 | MIT-CMU（HPND） | 读写图片 | |
| opencv-python-headless | 5.1.0.95 | Apache-2.0 | 图像滤波、仿射变换、三角形填充、k 均值 | 无界面版，不带 Qt |
| Python 标准库 | 3.13 | PSF-2.0 | 数据文件加密（hashlib、hmac、zlib）等 | |
| U²-Net-p 模型权重（Qin et al. 2020，github.com/xuebinqin/U-2-Net） | rembg 发布的 `u2netp.onnx`（v0.0.0 release），本库转成 `models/u2netp.npz` | Apache-2.0 | 实拍照片抠出物体（`slicer_ai/matte.py`，C-AI-001 20.2） | 只分发权重（4.3 MB）；推理是自己写的 numpy，不带 onnxruntime。rembg 的转换脚本没有用 |
| OpenCC 简繁转换数据（经 opencc-python-reimplemented 0.1.7） | — | Apache-2.0 | 开发时生成繁体文字表 `slicer_ai/i18n_tw.py`（`tools/gen_tw.py`） | 只分发生成的表，转换程序不分发 |

构建工具（不随产品分发）：

| 工具 | 版本 | 许可 | 说明 |
|---|---|---|---|
| onnx（Apache-2.0） | 开发时 | `tools/convert_matte_model.py` 读 ONNX 模型 | 不分发 |
| Nuitka | 见 `tools/build_exe.ps1` | AGPL-3.0 + 运行库例外 | 编译产物与我们自己的模块组合后可按自己的条款发布（C-AI-001 第 10.1 节 [S15]）；编译器本身不分发 |
