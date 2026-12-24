"""首启引导入口。

正常走 onboarding_window 的一个窗口三步（定截图键 → 屏幕录制 → 截第一张）；
窗口建不出来时退回本文件里原来的 rumps.alert 分步流程（run_alerts）。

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


def _step(idx, action=None):
    """记录走到了引导第几步（只发桶名 step_N，无任何内容）；action 给了就是这一步上的选择
    （step_N_open = 点了去开启 / 去授权，step_N_skip = 跳过）。步号跟内容走，不跟出现顺序走：
    1 定截图键（提示框回退里是欢迎）、2 屏幕录制、3 桌面旧图、4 匿名统计、5 截第一张（见 docs/analytics.md）。"""
    try:
        extra = "step_%d" % idx if not action else "step_%d_%s" % (idx, action)
        telemetry.track("onboarding_step", extra=extra)
    except Exception:
        pass


# 授权后重启回来要接着走的阶段（config.onboard_stage：key / screen / try / done）
RESUME_STAGES = ("screen", "try")


def should_run_at_launch(cfg):
    """启动时要不要拉起引导：没走完过，或停在屏幕录制 / 截第一张（授权后的那次重启）。"""
    cfg = cfg or {}
    return not cfg.get("onboarded") or cfg.get("onboard_stage") in RESUME_STAGES


def run(app=None, manual=False):
    """主线程执行。manual=True：菜单「权限与引导…」重跑，从第 1 步开始。
    任何异常都兜底，确保最终标记 onboarded。"""
    if rumps is None:
        _mark_done()
        return
    try:
        resuming = not manual and config.load_config().get("onboard_stage") in RESUME_STAGES
    except Exception:
        resuming = False
    try:
        from . import onboarding_window
        onboarding_window.start(app, manual=manual)
        return
    except Exception as e:
        print("[shotbox] onboarding window failed:", e, flush=True)
    if resuming:
        # 接续时窗口建不出来：前面几步已经走过，不再从欢迎框重来
        _mark_done()
        _land(app)
        return
    run_alerts(app)


def run_alerts(app=None):
    """回退：原来的分步提示框流程。"""
    try:
        from AppKit import NSApp
        NSApp().activateIgnoringOtherApps_(True)  # 抢焦点，否则 alert 可能被埋在后面
    except Exception:
        pass
    guide_opened = False
    try:
        _welcome()
        _scan_step(app)
        _telemetry_step()
    except Exception as e:
        print("[shotbox] onboarding error:", e, flush=True)
    finally:
        _mark_done()
    # 屏幕录制放到最后一步、且在标记完成之后（2026-12-24）：
    # ① 它要开的是非模态引导窗（拖图标 / 轮询到手自己收），前面几步的模态提示框压着它没法操作；
    # ② 授权后 Shotbox 要重启一次，先标记完成，重启回来不会把引导从头再走一遍。
    try:
        guide_opened = _shutter_step()
    except Exception as e:
        print("[shotbox] onboarding shutter step error:", e, flush=True)
    _step(9, "done")
    if not guide_opened:
        _land(app)


def _land(app):
    """引导走完落到主窗口：新用户看得到东西在哪、空库时那一屏写着怎么截第一张。
    （去开屏幕录制的人不落：引导窗和系统设置正在前面，主窗口会挡住它们。）"""
    try:
        if app is not None and hasattr(app, "after_onboarding"):
            app.after_onboarding()
    except Exception as e:
        print("[shotbox] onboarding landing failed:", e, flush=True)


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
    """可选：自有快门（当场框选 + 自动复制）。已授权则跳过此步。返回是否打开了授权引导。"""
    _step(2)
    granted = permissions.screen_recording_ok()
    telemetry.track_permission("screen_recording", "granted" if granted else "denied")
    if granted:
        return False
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
    if r != 1:
        _step(2, "skip")
        return False
    _step(2, "open")
    # 走和「按快捷键时发现没授权」同一个引导窗：拉起屏幕录制面板、教怎么加、授权到手自动收掉并重启。
    # 引导窗建不出来时它自己退回「打开设置 + 文字提示」。
    try:
        from . import capture_shutter
        capture_shutter._open_screen_guide()
    except Exception as e:
        print("[shotbox] onboarding screen guide failed:", e, flush=True)
        try:
            permissions.open_pane("screen")
        except Exception:
            pass
    return True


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
    _step(3, "open" if r == 1 else "skip")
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
        config.update_config(lambda c: c.update({"onboarded": True, "onboard_stage": "done"}))
    except Exception as e:
        print("[shotbox] mark onboarded failed:", e, flush=True)
