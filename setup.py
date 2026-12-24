"""py2app 打包：把 Shotbox 打成有自己身份的独立 .app（bundle id 取环境变量 SHOTBOX_BUNDLE_ID，默认 dev.local.shotbox）。
跑起来的进程本体就是 Shotbox，TCC 权限(屏幕录制等)归 Shotbox 而非 Python。

构建： ./.venv/bin/python setup.py py2app
产物： dist/Shotbox.app
"""
import os

from setuptools import setup

# 自行构建默认不用官方的 Bundle ID，避免和官方版抢同一个系统身份（权限、开机启动项）。
BUNDLE_ID = os.environ.get("SHOTBOX_BUNDLE_ID", "dev.local.shotbox")

OPTIONS = {
    "argv_emulation": False,
    "iconfile": "Shotbox.icns",
    "plist": {
        "CFBundleName": "Shotbox",
        "CFBundleDisplayName": "Shotbox",
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleVersion": "0.12.10",
        "CFBundleShortVersionString": "0.12.10",
        "LSUIElement": True,                 # 菜单栏 app，无 Dock
        # GUI(Finder/Dock/open)启动经 LaunchServices 注入的 env 会让 Python 取到 US-ASCII 编码，
        # 文本模式 open() 读图标文件触发 LookupError: unknown encoding: US-ASCII → 启动崩。
        # 焊死 UTF-8（PYTHONUTF8 由 launchd 在解释器启动前注入，根治所有启动方式，不再只靠 LaunchAgent）。
        "LSEnvironment": {
            "PYTHONUTF8": "1",
            "LANG": "en_US.UTF-8",
            "LC_CTYPE": "en_US.UTF-8",
        },
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "13.0",
    },
    "packages": [
        "shotbox", "flask", "jinja2", "werkzeug", "click",
        "markupsafe", "itsdangerous", "blinker",
        "watchdog", "rumps", "PIL", "certifi",  # certifi: 遥测 HTTPS 的 CA bundle，避免冻结后 TLS 校验挂
        # 本地 OCR：RapidOCR（ONNX 本地推理，自带模型、不依赖系统 Vision）+ 其原生依赖。
        # 全量 packages 拷贝，确保 .onnx 模型 / 原生 .so/.dylib / 配置 yaml 都进 bundle。
        "rapidocr_onnxruntime", "onnxruntime", "cv2", "numpy", "shapely", "pyclipper",
        # Personal Input Layer: include the standard MCP SDK and its runtime so
        # the app bundle can serve generic AI clients without a source checkout.
        "mcp", "mcp_types", "pydantic", "pydantic_core", "anyio", "starlette",
        "sse_starlette", "httpx2", "httpcore2", "jsonschema",
    ],
    "includes": [
        "objc", "Foundation", "AppKit", "Quartz", "Vision", "WebKit",
        "CoreFoundation", "PyObjCTools",
        "yaml", "six", "flatbuffers",
        "shotbox.ai_mcp", "shotbox.ai_plugin",
    ],
    "resources": [
        "bin/shotbox-hotkey", "bin/shotbox-ai-plugin", "bin/shotbox-mcp", "assets/menubar.png",
        # OCR 模型（PP-OCRv6 det/rec，2026-09-08 P0 回归修复随包纳管）：用 (子目录, [文件...])
        # 元组形式显式枚举，保持打包后落在 Contents/Resources/assets/ocr-models/，与仓库内
        # assets/ocr-models/ 路径镜像一致——shotbox/ocr.py 的候选目录解析依赖这个结构。
        # 若直接把目录字符串 "assets/ocr-models" 塞进 resources，py2app 的
        # normalize_data_file() 会把它当整体一份资源、目标路径只取 basename("ocr-models")，
        # 丢掉 "assets/" 前缀、落到 Contents/Resources/ocr-models/，与预期不符，故显式枚举文件。
        # 打包前必须先跑 ensure_ocr_models.py 确保这三个文件存在（build.sh/release.sh 已接入）。
        ("assets/ocr-models", [
            "assets/ocr-models/PP-OCRv6_det_small.onnx",
            "assets/ocr-models/PP-OCRv6_rec_small.onnx",
            "assets/ocr-models/MANIFEST.json",
        ]),
    ],
}

# —— 可选：Sparkle 自动更新。两个环境变量都设置才写入，默认不带自动更新 ——
_FEED = os.environ.get("SHOTBOX_FEED_URL", "").strip()
_SU_KEY = os.environ.get("SHOTBOX_SU_PUBLIC_KEY", "").strip()
if _FEED and _SU_KEY:
    OPTIONS["plist"].update({
        "SUFeedURL": _FEED,
        "SUPublicEDKey": _SU_KEY,
        "SUEnableAutomaticChecks": True,
        "SUAutomaticallyUpdate": True,
        "SUScheduledCheckInterval": 86400,
    })

# —— 可选：匿名统计端点。不设置则打出来的包不发送任何统计（见 shotbox/telemetry.py）——
for _env, _key in (("SHOTBOX_TELEMETRY_ENDPOINT", "ShotboxTelemetryEndpoint"),
                   ("SHOTBOX_OPTIN_ENDPOINT", "ShotboxOptinEndpoint")):
    if os.environ.get(_env, "").strip():
        OPTIONS["plist"][_key] = os.environ[_env].strip()

setup(
    app=["run.py"],
    name="Shotbox",
    options={"py2app": OPTIONS},
    setup_requires=["py2app"],
)
