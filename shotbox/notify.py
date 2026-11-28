"""确认条 v0.1 = 系统通知「已存 · 可搜索」。

原生非激活 NSPanel 浮层（1.6s、划走即弃）是 Swift 化时的升级；
v0.1 用通知做最小可用的「事后告知」。
"""
import subprocess


def notify(title: str, message: str, subtitle: str = ""):
    # 优先走 rumps（在菜单栏 app 运行时）
    try:
        import rumps
        rumps.notification(title, subtitle, message)
        return
    except Exception:
        pass
    try:
        body = message.replace('"', "'")
        ttl = title.replace('"', "'")
        subprocess.run(
            ["osascript", "-e", f'display notification "{body}" with title "{ttl}"'],
            capture_output=True, timeout=4,
        )
    except Exception:
        print(f"[notify] {title}: {message}")
