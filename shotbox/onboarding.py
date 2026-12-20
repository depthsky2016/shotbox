"""首启零门槛引导（主线程 rumps.alert 分步）。

核心红线：**不开任何权限也要能走完，app 照常常驻监听新图。**
桌面/屏幕录制权限一律定位成「可选增强」，绝不说成必需，绝不制造门槛。
每步都可跳过，结束置 config.onboarded=True。
"""
from . import config, permissions, telemetry

# rumps.alert 返回值：1=OK(首按钮) / 0=cancel / 2+=other。无 rumps 时整个流程降级跳过。
try:
    import rumps
except Exception:  # pragma: no cover
    rumps = None


def _hk(action):
    """某个动作当前的快捷键显示名：读配置（用户改过就跟着变），没有就用默认；文案不写死键位。"""
    try:
        h = (config.load_config().get("hotkeys") or {}).get(action) or {}
        if h.get("label"):
            return h["label"]
    except Exception:
        pass
    return (config.default_hotkeys().get(action) or {}).get("label", "")


def _step(idx):
    """记录走到了引导第几步（只发桶名 step_N，无任何内容）。"""
    try:
        telemetry.track("onboarding_step", extra="step_%d" % idx)
    except Exception:
        pass


def run(app=None):
    """主线程执行：分步 alert。任何异常都兜底，确保最终标记 onboarded。"""
    if rumps is None:
        _mark_done()
        return
    try:
        _welcome()
        _shutter_step()
        _scan_step(app)
        _telemetry_step()
    except Exception as e:
        print("[shotbox] onboarding error:", e, flush=True)
    finally:
        _mark_done()


def _welcome():
    _step(1)
    rumps.alert(
        title="欢迎使用 Shotbox",
        message="你照常截图，它自动帮你存好，还能搜得回来。\n\n"
                "系统截图（⇧⌘4）存到桌面的图会被自动收录、识别文字、可搜索。"
                f"想更快一步：{_hk('shutter_region')} 框选区域，{_hk('capture_text')} 直接截取文字。\n\n"
                "不用改任何习惯，装上就开始工作。",
        ok="开始",
    )


def _shutter_step():
    """可选：自有快门（当场框选 + 自动复制）。已授权则跳过此步。"""
    _step(2)
    granted = permissions.screen_recording_ok()
    telemetry.track_permission("screen_recording", "granted" if granted else "denied")
    if granted:
        return
    r = rumps.alert(
        title=f"想用 {_hk('shutter_region')} 框选截图吗？（可选）",
        message=f"开启「屏幕录制」权限后，{_hk('shutter_region')} 框选区域，截完自动复制到剪贴板，"
                "直接粘贴，并即时入库。\n\n"
                f"提示：macOS 要求授权后重启 App 才生效，开启后第一次按 {_hk('shutter_region')}，"
                "Shotbox 会自动重启一下，属正常。\n\n"
                "不开也完全没问题：被动收录桌面截图照常工作。",
        ok="去开启",
        cancel="跳过",
    )
    if r == 1:
        try:
            permissions.open_pane("screen")
        except Exception:
            pass


def _start_first_scan(app, wait_permission):
    """桌面能读（或授权后）当场扫描旧截图并弹一次搜索示范；app 由 app.py 传入，单测里可为 None。"""
    try:
        if app is not None and hasattr(app, "first_scan_demo"):
            app.first_scan_demo(wait_permission=wait_permission)
    except Exception as e:
        print("[shotbox] start first scan failed:", e, flush=True)


def _scan_step(app=None):
    """可选增强：扫描桌面已有旧图。已能读就直接扫（引导结束弹一次搜索示范）；不授权保持原样，新图照常收录。"""
    _step(3)
    readable = permissions.desktop_readable()
    # 桌面/文稿访问对应系统设置里的「完全磁盘访问权限」面板，kind 用 fda。
    telemetry.track_permission("fda", "granted" if readable else "denied")
    if readable:
        _start_first_scan(app, wait_permission=False)
        return
    r = rumps.alert(
        title="把桌面已有的旧截图也收进来？（可选增强）",
        message="授予「桌面/文件夹访问」后，Shotbox 会马上收进你桌面上已有的截图，"
                "再用里面读到的一个词替你搜一次，看看能不能找回来。\n\n"
                "这只是可选增强 —— 不开也能正常使用：之后新截的图照样自动收录。",
        ok="去授权",
        cancel="暂不",
    )
    if r == 1:
        try:
            permissions.open_pane("files")
        except Exception:
            pass
        _start_first_scan(app, wait_permission=True)


def _telemetry_step():
    """告知默认开了匿名统计，并给当场关闭的入口（不止事后设置页）。"""
    _step(4)
    r = rumps.alert(
        title="匿名使用统计（默认开启）",
        message="为了把产品做得更好，Shotbox 默认开启匿名用量统计：\n"
                "只发功能使用次数、耗时分桶与失败原因分类，永不含截图内容、文字、标题或任何个人信息。\n\n"
                "在「设置」里可随时关闭。",
        ok="保持开启",
        cancel="关闭统计",
    )
    if r == 0:  # cancel = 当场关闭
        try:
            config.update_config(lambda c: c.__setitem__("telemetry_enabled", False))
            print("[shotbox] telemetry disabled from onboarding", flush=True)
        except Exception:
            pass


def _mark_done():
    try:
        config.update_config(lambda c: c.__setitem__("onboarded", True))
    except Exception as e:
        print("[shotbox] mark onboarded failed:", e, flush=True)
