# Shotbox 第三方许可声明（THIRD-PARTY-NOTICES）

Third-party notices for Shotbox. Shotbox 自身的源码以 MIT 许可发布（见 `LICENSE`）。下列版本取自 `requirements-runtime.txt`，许可字段取自各包的元数据；Sparkle 与 OCR 模型的许可在 2026-10-11 回读过上游 LICENSE 原文。本文件在官方安装包的「设置 → 关于」和官网 box.gatheon.com 页脚中被引用。

## 一、开源库（随包 Python 依赖与二进制）

| 名称 | 版本 | 许可 | 商用条件 | 来源链接 |
|---|---|---|---|---|
| Sparkle（自动更新框架，嵌入 .app） | 2.9.1 | MIT（含内含第三方组件的许可） | 可商用；随包保留版权与许可文本 | https://github.com/sparkle-project/Sparkle |
| Python（py2app 打包的运行时） | 3.14.5 | PSF License | 可商用；保留版权与许可声明 | https://www.python.org |
| certifi | 2026.6.17 | MPL-2.0 | 可商用；未修改源码，随包保留许可声明 | https://github.com/certifi/python-certifi |
| Flask（含 Werkzeug、Jinja2、click、MarkupSafe、itsdangerous、blinker） | 3.1.3 | BSD-3-Clause | 可商用；保留版权声明 | https://github.com/pallets/flask |
| numpy | 2.5.0 | BSD-3-Clause（含 0BSD、MIT、Zlib、CC0 组件） | 可商用；保留版权声明 | https://github.com/numpy/numpy |
| onnxruntime | 1.27.0 | MIT | 可商用；保留版权与许可文本 | https://github.com/microsoft/onnxruntime |
| opencv-python | 4.13.0.92 | Apache-2.0 | 可商用；保留版权、许可与 NOTICE | https://github.com/opencv/opencv-python |
| Pillow | 12.2.0 | MIT-CMU | 可商用；保留版权与许可声明 | https://github.com/python-pillow/Pillow |
| pyclipper | 1.4.0 | MIT | 可商用；保留版权与许可文本 | https://github.com/greginvm/pyclipper |
| shapely | 2.1.2 | BSD-3-Clause | 可商用；保留版权声明 | https://github.com/shapely/shapely |
| rapidocr-onnxruntime | 1.2.3 | Apache-2.0 | 可商用；保留版权与许可文本 | https://github.com/RapidAI/RapidOCR |
| PyObjC（Cocoa、Quartz、Vision、WebKit 绑定） | 12.2.1 | MIT | 可商用；保留版权与许可文本 | https://github.com/ronaldoussoren/pyobjc |
| PyYAML | 6.0.3 | MIT | 可商用；保留版权与许可文本 | https://github.com/yaml/pyyaml |
| rumps | 0.4.0 | BSD-3-Clause | 可商用；保留版权声明 | https://github.com/jaredks/rumps |
| watchdog | 6.0.0 | Apache-2.0 | 可商用；保留版权与许可文本 | https://github.com/gorakhargosh/watchdog |
| mcp、mcp-types（Model Context Protocol SDK） | 2.0.0 | MIT | 可商用；保留版权与许可文本 | https://github.com/modelcontextprotocol/python-sdk |
| pydantic、pydantic-core | 2.13.4 / 2.46.4 | MIT | 可商用；保留版权与许可文本 | https://github.com/pydantic/pydantic |
| anyio | 4.14.2 | MIT | 可商用；保留版权与许可文本 | https://github.com/agronholm/anyio |
| jsonschema | 4.26.0 | MIT | 可商用；保留版权与许可文本 | https://github.com/python-jsonschema/jsonschema |
| starlette、sse-starlette | 1.6.0 / 3.4.8 | BSD-3-Clause | 可商用；保留版权声明 | https://github.com/encode/starlette |
| httpx2、httpcore2 | 2.10.0 | BSD-3-Clause | 可商用；保留版权声明 | https://pypi.org/project/httpx2/ |
| OpenSSL、SQLite、zstd、liblzma、mpdecimal（Python 运行时随包动态库） | 随 Python 3.14.5 打包 | Apache-2.0 / 公有领域 / BSD / 公有领域 / BSD | 可商用；保留各自声明 | 随 Python.framework |

填写与核验：

- 版本以 `requirements-runtime.txt` 为准，许可字段取自 `.venv` 内各包元数据；传递依赖（`h11`、`idna`、`attrs`、`referencing` 等）均为 MIT / BSD / Apache-2.0 / MPL 类宽松许可。
- MPL-2.0（certifi）为文件级弱 copyleft，Shotbox 未修改其源码。
- 随包二进制库中有 GPL / LGPL 许可的部分，见下一节。

## 二、随包二进制库中的 GPL / LGPL 组件

官方安装包（DMG）里带有 Python 轮子自带的原生动态库。下面两项的许可是 GPL 或 LGPL，以原样、未修改的二进制形式随包分发，Shotbox 没有修改过它们的源码，也没有静态链接进自己的代码。

| 组件 | 来自 | 许可 | 位置（官方安装包内） | 对应源码 |
|---|---|---|---|---|
| FFmpeg 相关动态库，包括 libx264、libx265 等 | opencv-python 轮子（`cv2/.dylibs/`） | 其中 libx264、libx265 为 GPL-2.0-or-later；轮子内其他库各有 GPL 或 LGPL 许可，见轮子内的 `LICENSE-3RD-PARTY.txt` | `Contents/Resources/lib/python3.14/cv2/.dylibs/` | opencv-python：https://github.com/opencv/opencv-python ；x264：https://code.videolan.org/videolan/x264 ；x265：https://bitbucket.org/multicoreware/x265_git ；FFmpeg：https://ffmpeg.org/download.html |
| GEOS | shapely 轮子（`shapely/.dylibs/`） | LGPL-2.1 | `Contents/Resources/lib/python3.14/shapely/.dylibs/` | GEOS：https://github.com/libgeos/geos ；shapely：https://github.com/shapely/shapely |

Shotbox 只用 OpenCV 做图像处理，用不到其中的视频编解码库。想拿到与某个版本对应的源码，可以到上面的上游项目下载对应版本，或来信 shotbox@gatheon.com。

## 三、字体

无随包字体。界面使用系统字体（PingFang、SF），不分发字体文件。

## 四、模型

| 名称 | 版本 | 许可 | 商用条件 | 来源链接 |
|---|---|---|---|---|
| PP-OCRv6 small 检测 / 识别（ONNX，随包 `assets/ocr-models`） | PP-OCRv6 small | Apache-2.0（PaddleOCR 与 RapidOCR 仓库 LICENSE 原文，2026-10-11 回读） | 可商用；保留版权与许可文本 | https://github.com/PaddlePaddle/PaddleOCR 、https://github.com/RapidAI/RapidOCR |
| ch_ppocr_mobile_v2.0_cls（方向分类，随 rapidocr-onnxruntime） | v2.0 | Apache-2.0 | 同上 | https://github.com/RapidAI/RapidOCR |

要点：模型本地推理，截图与文字不上传。

## 五、素材

图标与界面图为自有设计（Gatheon）。官网示意图、商店图不含他人作品。

## 六、给用户看的版本

本应用使用 Sparkle、Python、Flask、numpy、onnxruntime、OpenCV、RapidOCR（PP-OCR 模型）等开源软件，各自遵循 MIT、BSD、Apache-2.0、MPL-2.0 等许可；其中 OpenCV 与 shapely 的轮子附带的 FFmpeg 系动态库（含 GPL 组件）和 GEOS（LGPL-2.1）以未修改的二进制形式随官方安装包分发，源码见各上游项目。完整清单与许可见本文件。
