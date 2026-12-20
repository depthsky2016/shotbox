<p align="center"><img src="assets/Shotbox.iconset/icon_256x256@2x.png" width="96" alt="Shotbox"></p>

<h1 align="center">Shotbox</h1>

<p align="center"><b>截过的图，记得一个词就找得回。免费开源的 Mac 菜单栏截图工具，图里的字在本机识别。</b></p>

<p align="center"><a href="README.md">English</a> · 中文 · <a href="https://box.gatheon.com/?ct=github-shotbox">官网</a> · <a href="https://github.com/depthsky2016/shotbox/releases/latest">下载</a></p>

Mac 菜单栏截图工具。截图后在本机识别图里的字、自动起标题，之后记得图里的一个词，就能把原图搜回来。官网与下载：[box.gatheon.com](https://box.gatheon.com)。

<p align="center">
  <a href="https://box.gatheon.com/?ct=github-shotbox-badge"><img src="https://img.shields.io/badge/%E5%AE%98%E7%BD%91-box.gatheon.com-5A52D9?style=for-the-badge&logo=safari&logoColor=white" height="40" alt="官网: box.gatheon.com"></a>
  &nbsp;
  <a href="https://github.com/depthsky2016/shotbox/releases/latest"><img src="https://img.shields.io/badge/%E4%B8%8B%E8%BD%BD-%E5%85%8D%E8%B4%B9%20%C2%B7%20Mac-1F1A13?style=for-the-badge&logo=apple&logoColor=white" height="40" alt="下载"></a>
</p>

![Shotbox 截图库](https://box.gatheon.com/box-img/01-grid.webp)

## 它做什么

- 搜回原图。每张截图保存时会在本机做文字识别，并生成标题。几周后你只记得图里出现过一个词，在搜索框里输入它，就能找到那张图。
- 把验证码、金额、日期、电话、网址这类内容抽成可复制的字段，不用再对着图片一个字一个字地敲。
- 滚动长截图。按 ⌥⌘K，对着网页、聊天记录、文档往下滚，拼成一张长图。
- 截图之后，屏幕角落会出现一张小卡片，可以直接复制、标注、保存或丢弃。
- 给 Claude 等 AI 客户端开一个只连本机的 MCP 连接。AI 客户端可以在你授权的范围内检索你的截图，数据不经过任何云端中转。

## 安装

- 官网下载：https://box.gatheon.com
- Homebrew：`brew install --cask gatheon-apps/tap/shotbox`
- GitHub Releases：本仓库的 Releases 页面

要求 macOS 13 或更新，仅支持 Apple 芯片的 Mac（M1 及以后），暂不支持 Intel Mac。官方安装包已经过 Apple 公证。安装包约 200 MB，因为里面带了文字识别模型和 Python 运行环境。

## 隐私

- 文字识别在本机完成，可以离线使用，不需要账号。
- 官方安装包默认发送匿名使用统计，内容限于功能使用次数、耗时区间和失败类型，不含截图、识别出的文字、标题和路径。可以在设置里关闭。
- 从源码自行构建的版本默认不发送任何统计，统计地址要在构建时显式设置才会生效。

## 从源码运行与构建

环境：macOS 13 或更新；Python 3.14（依赖版本是在 3.14.5 上验证的，MCP 启动脚本里也按 python3.14 的目录写）；Xcode 命令行工具（编译热键助手需要 `swiftc`）。

运行单元测试：

```bash
python3.14 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m unittest discover -s tests -p "test_*.py"
```

`tests/` 里文件名带 `e2e_` 的脚本会拉起界面、截屏或模拟输入，需要在真实桌面上手动运行，不属于上面的命令。

从源码启动：

```bash
pip install -r requirements-runtime.txt
python ensure_ocr_models.py     # 下载并校验文字识别模型（约 30 MB）
swiftc -O hotkey/main.swift -o bin/shotbox-hotkey
python run.py                   # 菜单栏出现图标，搜索界面在 http://127.0.0.1:5176/
```

文字识别模型是 PP-OCRv6 small 的检测和识别两个 ONNX 文件，地址和 sha256 记录在 `assets/ocr-models/MANIFEST.json`，由 `ensure_ocr_models.py` 下载。

打包成 App：

```bash
./build.sh
```

产物是 `dist/Shotbox.app`。`build.sh` 会建 venv、装依赖、编译热键助手、下载模型、用 py2app 打包，然后做 ad-hoc 签名。设置环境变量 `CODESIGN_IDENTITY` 可以换成你自己的签名身份。脚本不会把 App 装进 /Applications，也不会注册开机启动项。

自行构建的版本和官方版有几处不同：

- 不带自动更新。只有同时设置 `SHOTBOX_FEED_URL` 和 `SHOTBOX_SU_PUBLIC_KEY` 两个环境变量，并且自己把 Sparkle.framework 放进 App，才会启用 Sparkle 更新。
- Bundle ID 默认是 `dev.local.shotbox`，官方版是另一个，所以系统会把两者当成不同的 App。第一次运行自己构建的版本时，屏幕录制、辅助功能等权限需要重新授权。用 ad-hoc 签名时，每次重新构建后也要重新授权。可以用 `SHOTBOX_BUNDLE_ID` 改成别的值。
- 不发送匿名统计。要接自己的接收端，设置 `SHOTBOX_TELEMETRY_ENDPOINT` 和 `SHOTBOX_OPTIN_ENDPOINT`。
- 开机启动项的标识跟随 Bundle ID（打包后从 App 的 Info.plist 读取，从源码运行时用默认值）。仅有端到端测试里的剪贴板名称和少数注释还写着官方版的标识，不影响使用。

首次运行时，系统会要求授权：屏幕录制（自带快门和滚动截图需要），辅助功能（全局快捷键等功能会按需提示）。被动监听截图文件本身不需要屏幕录制权限。

数据保存在 `~/Library/Application Support/Shotbox`。

## 目录结构

```
shotbox/            App 源码（Python）：捕获、识别、入库、搜索界面、设置页、MCP
shotbox/ui/         设置页的 HTML / CSS / JS
hotkey/main.swift   全局热键助手（Swift）
bin/                打进 App 的两个启动脚本（shotbox-mcp、shotbox-ai-plugin）
assets/             图标、菜单栏图标、OCR 模型清单
tests/              单元测试与端到端脚本
run.py              从源码启动
setup.py            py2app 打包配置
build.sh            一键构建脚本
ensure_ocr_models.py  模型下载与校验
install.sh          读取官方更新清单并安装最新版的脚本
```

## 作者和其他工具

我白天社畜，晚上和 AI 一起做产品，留给产品的只有晚上两个小时。这一路怎么做的，我都记录在[业余巨头](https://sidegiants.com/?ct=github-shotbox)；其他工具和最近在写的东西，在[我的 GitHub 主页](https://github.com/depthsky2016)。

加作者[微信](https://sidegiants.com/wx?p=shotbox&s=github) sidegiants，送一款 App 的永久版，有问题也直接找我。

- [Filewise](https://github.com/depthsky2016/filewise)：在本机读懂文件内容，把「下载 (3).pdf」改成看得懂的名字，不用写规则。
- [Zapthen](https://github.com/depthsky2016/zapthen)：按住右键 0.3 秒叫出面板，搜 App、算算式、翻剪贴板。
- [常新](https://github.com/depthsky2016/freshen)：一次查完 Mac 上所有 App 的更新，点一下装好，旧版留 3 天可还原。

## 许可

源码以 MIT 许可发布，见 [LICENSE](LICENSE)。Shotbox 的名称与图标不随 MIT 授权，见 [TRADEMARK.md](TRADEMARK.md)。第三方组件的许可见 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)。

## 反馈

在本仓库提 issue，或写信到 shotbox@gatheon.com。
