"""开机自启（LaunchAgent）管理 —— 供设置页开关用。

LaunchAgent 直接跑打包后的 .app 可执行（/Applications/Shotbox.app，ASCII 路径），
进程身份即 Shotbox（Bundle ID 见 shotbox.BUNDLE_ID），TCC 权限归 Shotbox 而非 Python。

关键：禁用开机自启 = 移除 plist 文件（下次登录不再起），但**不 bootout**，
否则会杀掉当前正在运行的进程（当前进程就是这个 agent）。

ProcessType=Interactive 必须写：不写时 launchd 按后台守护进程拉起（spawn type = daemon），
优先级压到 20 并限流，普通前台 App 是 46；机器一忙，截图框要几秒才出来（2026-12-21 实测）。
"""
import os
import subprocess

HOME = os.path.expanduser("~")
from . import BUNDLE_ID  # noqa: E402

LABEL = BUNDLE_ID
PLIST = os.path.join(HOME, "Library", "LaunchAgents", f"{LABEL}.plist")
LOG = os.path.join(HOME, "Library", "Logs", "Shotbox.log")
APP_EXE = "/Applications/Shotbox.app/Contents/MacOS/Shotbox"
BOOTSTRAP_TIMEOUT_S = 10

_PLIST_BODY = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{APP_EXE}</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>PYTHONUTF8</key><string>1</string><key>LANG</key><string>en_US.UTF-8</string></dict>
  <key>ProcessType</key><string>Interactive</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>{LOG}</string>
  <key>StandardErrorPath</key><string>{LOG}</string>
</dict></plist>
"""


def enabled() -> bool:
    return os.path.exists(PLIST)


def enable() -> bool:
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    with open(PLIST, "w") as f:
        f.write(_PLIST_BODY)
    try:
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", PLIST],
                       capture_output=True, timeout=BOOTSTRAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # plist 已经写好，下次登录照常拉起；这次 bootstrap 卡住就不等了（调用方不能被它拖住）
        print("[shotbox] launchctl bootstrap timed out", flush=True)
    return True


def upgrade_plist() -> bool:
    """老版本写下的 plist 没有 ProcessType：启动时换成新内容，下次登录生效
    （不重新加载：那会杀掉当前进程）。没开自启的不碰。返回是否改写。"""
    try:
        with open(PLIST, encoding="utf-8") as f:
            if "<key>ProcessType</key>" in f.read():
                return False
        tmp = PLIST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(_PLIST_BODY)
        os.replace(tmp, PLIST)
        print("[shotbox] autostart plist upgraded (ProcessType=Interactive)", flush=True)
        return True
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError) as e:
        print("[shotbox] autostart plist upgrade failed:", e, flush=True)
        return False


def disable() -> bool:
    try:
        if os.path.exists(PLIST):
            os.remove(PLIST)
    except OSError:
        pass
    return True
