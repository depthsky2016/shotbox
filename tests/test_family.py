# -*- coding: utf-8 -*-
"""家族导流标准卡（shotbox/family.py）单测。

规则与 40-内部工具/gatheon-growth-kit/Family/Tests/GatheonFamilyTests/FamilyTests.swift 的 20 条逐条对齐
（方法名保留原用例名，便于对照），另加宿主侧接线（Service）和遥测白名单的用例。
全程用临时目录、假 fetch、假 track，不出网、不碰真实 DATA。
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shotbox import family as F
from shotbox import telemetry

CN = timezone(timedelta(hours=8))


def product(platform, name, store=None, bundle=(), languages=None, excl=(), on_sale=True, site=None):
    return {"platform": platform, "on_sale": on_sale, "paid": False, "name": {"zh": name, "en": name + "-en"},
            "tagline": {"zh": "句", "en": "line"}, "icon": "https://gatheon.com/family/icons/x.png", "store_id": store,
            "site": ({"zh": site, "en": site + "en/"} if site else {}), "bundle_ids": list(bundle),
            "languages": languages, "regions_exclude": list(excl)}


def make_registry():
    return {"version": 1, "updated": "", "campaigns": [], "products": {
        "zapthen": product("mac", "Z", bundle=["z"], site="https://zapthen.com/"),
        "voice": product("mac", "声", bundle=["v"], site="https://voiceinput.app/"),
        "voice-ios": product("ios", "声键盘", store="111"),
        "shotbox": product("mac", "S", bundle=["s"], site="https://box.gatheon.com/"),
        "enonly": product("mac", "EnOnly", bundle=["l"], languages=["en"], site="https://example.com/"),
        "mind": product("ios", "象", store="222", excl=["CN"]),
        "old": product("mac", "旧", on_sale=False, site="https://old.example/"),
        "pot": product("ios", "盆", store="333"),
    }, "hosts": {
        "zapthen": {"platform": "mac", "position": "top", "enabled": True,
                    "candidates": [{"key": "voice", "weight": 50}, {"key": "shotbox", "weight": 30}, {"key": "enonly", "weight": 20}]},
        "pot": {"platform": "ios", "position": "top", "enabled": True,
                "candidates": [{"key": "mind", "weight": 50}, {"key": "voice-ios", "weight": 30}, {"key": "shotbox", "weight": 20}]},
        "off": {"platform": "mac", "position": "top", "enabled": False, "candidates": [{"key": "voice", "weight": 1}]},
    }}


def installed_of(ids):
    return lambda p: bool(set(ids) & set(p["bundle_ids"]))


def do_pick(host="zapthen", lang="zh-Hans", region=None, now=None, installed=(), state=None, reg=None, icon_ready=lambda k: True):
    return F.pick(reg or make_registry(), host, lang, state or F.State(), installed=installed_of(installed),
                  region=region, now=now, icon_ready=icon_ready)


def keys(p):
    return F.all_keys(p)


class TestRules(unittest.TestCase):
    # —— 规则 1：去掉自己 / 平台装不了 / 语言地区不该出现 ——
    def test_rule1_excludesSelfAndOrdersByWeight(self):
        reg = make_registry()
        reg["hosts"]["zapthen"]["candidates"].append({"key": "zapthen", "weight": 99})
        p = do_pick(reg=reg)
        self.assertEqual(p["primary"]["key"], "voice")
        self.assertNotIn("zapthen", keys(p))

    def test_rule1_enOnlyNeverInChinese_butShownInEnglish(self):
        self.assertNotIn("enonly", keys(do_pick(lang="zh-Hans")))
        self.assertNotIn("enonly", keys(do_pick(lang="zh-Hant")))
        self.assertIn("enonly", keys(do_pick(lang="en")))
        self.assertIn("enonly", keys(do_pick(lang="ja")))

    def test_rule1_iosHostOnlyStoreProducts(self):
        p = do_pick("pot")
        self.assertEqual(keys(p), ["mind", "voice-ios"])      # shotbox 无 store_id，被去掉
        for e in [p["primary"]] + p["others"]:
            self.assertTrue(e["link"].startswith("https://apps.apple.com/"))

    def test_rule1_regionExcluded(self):
        self.assertEqual(do_pick("pot", region="CN")["primary"]["key"], "voice-ios")
        self.assertEqual(do_pick("pot", region="US")["primary"]["key"], "mind")
        self.assertEqual(do_pick("pot", region=None)["primary"]["key"], "mind")

    def test_rule1_notOnSaleAndDisabledHostAndUnknownHost(self):
        reg = make_registry()
        reg["hosts"]["zapthen"]["candidates"].insert(0, {"key": "old", "weight": 100})
        self.assertNotIn("old", keys(do_pick(reg=reg)))
        self.assertIsNone(do_pick("off"))
        self.assertIsNone(do_pick("nobody"))

    # —— 规则 2：已装 ——
    def test_rule2_installedRemoved(self):
        p = do_pick(installed=["v"])
        self.assertEqual(p["primary"]["key"], "shotbox")
        self.assertNotIn("voice", keys(p))

    # —— 规则 3：不再显示 ——
    def test_rule3_dismissed(self):
        st = F.State(); F.dismiss("voice", st)
        self.assertEqual(do_pick(state=st)["primary"]["key"], "shotbox")

    # —— 规则 5：一款不剩 → None ——
    def test_rule5_nothingLeft(self):
        self.assertIsNone(do_pick(installed=["v", "s", "l"]))
        st = F.State(dismissed=["voice", "shotbox"]); st.dismissed.add("enonly")
        self.assertIsNone(do_pick(state=st))

    # —— 主卡专用句 pitch（2026-11-29，对齐 Swift 真源 b268baf 的三条同名用例） ——
    @staticmethod
    def registry_with_pitch():
        reg = make_registry()
        reg["hosts"]["zapthen"]["candidates"][0]["pitch"] = {"zh": "专用句", "en": "pitch-en"}   # voice 这一对有 pitch
        return reg

    def test_pitch_primary_uses_pitch_when_pair_has_it(self):
        zh = do_pick(lang="zh-Hans", reg=self.registry_with_pitch())
        self.assertEqual(zh["primary"]["key"], "voice")
        self.assertEqual(zh["primary"]["card_line"], "专用句")
        self.assertEqual(do_pick(lang="zh-Hant", reg=self.registry_with_pitch())["primary"]["card_line"], "专用句")   # 繁体取 zh
        self.assertEqual(do_pick(lang="ja", reg=self.registry_with_pitch())["primary"]["card_line"], "pitch-en")     # 其余取 en

    def test_pitch_falls_back_to_tagline_when_no_pitch(self):
        # 没有 pitch 字段
        self.assertEqual(do_pick(lang="zh-Hans")["primary"]["card_line"], "句")
        # 只有 en、当前是中文界面：不拿英文顶替，退回列表句
        reg = make_registry()
        reg["hosts"]["zapthen"]["candidates"][0]["pitch"] = {"en": "only-en"}
        self.assertEqual(do_pick(lang="zh-Hans", reg=reg)["primary"]["card_line"], "句")
        # 主卡轮换到没有 pitch 的候选（voice 连续未点 5 次 → shotbox 做主卡）
        st = F.State(misses={"voice": F.ROTATION_THRESHOLD})
        rotated = do_pick(lang="zh-Hans", state=st, reg=self.registry_with_pitch())
        self.assertEqual(rotated["primary"]["key"], "shotbox")
        self.assertEqual(rotated["primary"]["card_line"], "句")

    def test_pitch_list_always_uses_tagline(self):
        reg = self.registry_with_pitch()
        reg["hosts"]["zapthen"]["candidates"][1]["pitch"] = {"zh": "别的专用句", "en": "other-pitch"}   # shotbox 也有 pitch，但它在列表里
        p = do_pick(lang="zh-Hans", reg=reg)
        self.assertEqual(p["primary"]["card_line"], "专用句")
        self.assertTrue(p["others"])
        for e in p["others"]:
            self.assertIsNone(e["pitch"])
            self.assertEqual(e["card_line"], "句")
            self.assertEqual(e["card_line"], e["tagline"])
        self.assertEqual(p["primary"]["tagline"], "句")   # 主卡的列表句字段本身也不被替换

    # —— 规则 4：主卡 5 次未点轮换 ——
    def test_rule4_rotationAfterFiveMisses(self):
        st = F.State()
        for i in range(1, 6):
            p = do_pick(lang="en", state=st)
            self.assertEqual(p["primary"]["key"], "voice", "第 %d 次仍是第一名" % i)
            F.record_impression(p, st)
        self.assertEqual(st.misses["voice"], 5)
        p6 = do_pick(lang="en", state=st)
        self.assertEqual(p6["primary"]["key"], "shotbox", "第 6 次轮到下一名")
        self.assertEqual([e["key"] for e in p6["others"]], ["voice", "enonly"])

    def test_rule4_clickResetsMisses(self):
        st = F.State(misses={"voice": 4})
        F.record_click("voice", st)
        self.assertEqual(st.misses["voice"], 0)
        self.assertEqual(do_pick(state=st)["primary"]["key"], "voice")

    def test_rule4_allRotatedStartsOver(self):
        st = F.State(misses={"voice": 5, "shotbox": 5})   # 中文界面只剩这两款
        p = do_pick(state=st)
        self.assertEqual(p["primary"]["key"], "voice")
        F.record_impression(p, st)
        self.assertEqual(st.misses["voice"], 1)
        self.assertEqual(st.misses["shotbox"], 0)

    def test_campaignPinsTargetOnTopWithinWindow(self):
        reg = make_registry()
        reg["campaigns"] = [{"target": "mind", "from": "2026-12-01", "until": "2026-12-14"}]
        inside = datetime(2026, 12, 14, 20, 0, tzinfo=CN)
        outside = datetime(2026, 12, 15, 8, 0, tzinfo=CN)
        before = datetime(2026, 11, 30, 12, 0, tzinfo=CN)
        self.assertEqual(do_pick("pot", now=inside, reg=reg)["primary"]["key"], "mind")
        self.assertEqual(do_pick("pot", now=outside, reg=reg)["primary"]["key"], "mind")    # 本来就是第一名
        reg["campaigns"] = [{"target": "voice-ios", "until": "2026-12-14"}]
        self.assertEqual(do_pick("pot", now=inside, reg=reg)["primary"]["key"], "voice-ios")
        self.assertEqual(do_pick("pot", now=outside, reg=reg)["primary"]["key"], "mind")
        reg["campaigns"] = [{"target": "voice-ios", "from": "2026-12-01", "until": "2026-12-14"}]
        self.assertEqual(do_pick("pot", now=before, reg=reg)["primary"]["key"], "mind")

    def test_iconNotReadyDropsThatProduct(self):
        self.assertEqual(do_pick(icon_ready=lambda k: k != "voice")["primary"]["key"], "shotbox")

    # —— 链接参数（设计第三节 4） ——
    def test_links(self):
        reg = make_registry(); P = reg["products"]
        self.assertEqual(F.link_url("zapthen", "mac", P["voice"], "en"), "https://voiceinput.app/en/?utm_source=zapthen&utm_medium=app&utm_campaign=family")
        self.assertEqual(F.link_url("zapthen", "mac", P["voice"], "zh-Hans"), "https://voiceinput.app/?utm_source=zapthen&utm_medium=app&utm_campaign=family")
        self.assertEqual(F.link_url("zapthen", "mac", P["voice-ios"], "en"), "https://apps.apple.com/app/id111?pt=128474688&ct=zapthen-app&mt=8")
        self.assertEqual(F.link_url("pot", "ios", P["mind"], "zh-Hans"), "https://apps.apple.com/app/id222?pt=128474688&ct=pot-app&mt=8")
        self.assertIsNone(F.link_url("pot", "ios", P["shotbox"], "en"))

    def test_localizedNameFallback(self):
        p = F._prod(product("mac", "声"))
        self.assertEqual(F.localized(p["name"], "zh-Hant"), "声")
        self.assertEqual(F.localized(p["name"], "fr"), "声-en")


class TestLoader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-family-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "family"
        self.json = json.dumps(make_registry()).encode()

    # —— 取表：每天至多一次 / 缓存 / 随包兜底 / 坏数据不覆盖 ——
    def test_loaderFallsBackToBundledThenCache(self):
        t = [1_000_000.0]; calls = [0]

        def fetch(_u):
            calls[0] += 1
            raise OSError("offline")
        l = F.Loader(self.dir, bundled=self.json, now=lambda: t[0], fetch=fetch)
        self.assertIsNotNone(l.current())                         # 随包
        self.assertTrue(l.refresh_if_needed()); self.assertEqual(calls[0], 1)
        self.assertIsNotNone(l.current())                         # 取失败仍可用随包
        self.assertFalse(l.refresh_if_needed()); self.assertEqual(calls[0], 1)   # 失败也算一次，当天不重试
        t[0] += 24 * 3600 + 1
        self.assertTrue(l.refresh_if_needed()); self.assertEqual(calls[0], 2)    # 满一天再取

    def test_loaderCachesFetchedAndPrefersItOverBundled(self):
        newer = make_registry(); newer["updated"] = "NEW"
        data = json.dumps(newer).encode()
        l = F.Loader(self.dir, bundled=self.json, fetch=lambda _u: data)
        self.assertEqual(l.current()["updated"], "")
        l.refresh_if_needed()
        self.assertEqual(l.current()["updated"], "NEW")
        l2 = F.Loader(self.dir, bundled=self.json, fetch=lambda _u: (_ for _ in ()).throw(OSError("timeout")))   # 下次启动仍读缓存
        self.assertEqual(l2.current()["updated"], "NEW")

    def test_loaderIgnoresGarbage(self):
        l = F.Loader(self.dir, bundled=self.json, fetch=lambda _u: b"<html>")
        l.refresh_if_needed()
        self.assertEqual(len(l.current()["products"]), len(make_registry()["products"]))

    def test_noBundledNoCacheIsNone(self):
        self.assertIsNone(F.Loader(self.dir, bundled=None).current())

    def test_decodesRealSiteShape(self):
        raw = ('{"version":1,"updated":"x","products":{"a":{"platform":"mac","on_sale":true,"paid":false,"name":{"en":"A"},"tagline":{"en":"t"},'
               '"icon":"https://x/a.png","store_id":null,"site":{"en":"https://a/"},"bundle_ids":["b"],"url_scheme":null,"languages":["en"],'
               '"regions_exclude":["CN"]}},"hosts":{"a":{"platform":"mac","position":"top","enabled":true,"candidates":[{"key":"a","weight":1}]}},"campaigns":[]}')
        r = F.decode(raw.encode())
        p = F._prod(r["products"]["a"])
        self.assertEqual(p["languages"], ["en"]); self.assertEqual(p["regions_exclude"], ["CN"])

    def test_bundledRegistryIsValidAndShotboxHostHasCandidates(self):
        r = F.decode(F.BUNDLED_PATH.read_bytes())
        self.assertEqual(r["version"], 1)
        self.assertTrue(r["hosts"][F.HOST_KEY]["candidates"])
        for k, p in r["products"].items():                          # 随包表里没有只有英文的产品
            self.assertIn("zh", p["name"], k)


class TestService(unittest.TestCase):
    """宿主侧接线：中文界面、已装检测、图标没下到不显示、展示 / 点击 / 展开 / 不再显示的遥测与状态、轮换。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shotbox-family-svc-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.events, self.opened = [], []
        self.bundled = F.BUNDLED_PATH.read_bytes()

    def svc(self, installed=lambda p: False, ui=lambda: "zh-Hans"):
        return F.Service(self.dir, bundled=self.bundled, installed=installed, region=lambda: "CN", ui=ui,
                         track=lambda *a: self.events.append(a), open_url=self.opened.append, remote_enabled=False)

    def icons(self, ks):
        (self.dir / "icons").mkdir(parents=True, exist_ok=True)
        for k in ks:
            (self.dir / "icons" / ("%s.png" % k)).write_bytes(F._PNG + b"x")

    def test_primaryIsVoiceInput_linkCarriesUtm_andClickIsRecorded(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        s = self.svc(); p = s.current_pick()
        self.assertEqual(p["primary"]["key"], "voiceinput")
        self.assertNotIn("shotbox", keys(p))                       # 去掉自己
        self.assertTrue(s.click("voiceinput"))
        self.assertIn("utm_source=shotbox&utm_medium=app&utm_campaign=family", self.opened[0])
        self.assertEqual(self.events, [("family_click", "voiceinput", "top", True)])

    def test_clickReportsPrimaryAsShownEvenIfRotatedSince(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        for _ in range(5):
            self.svc().note_appeared()                               # 轮换已发生：此刻主卡是 zapthen
        s = self.svc()
        self.assertEqual(s.current_pick()["primary"]["key"], "zapthen")
        self.assertTrue(s.click("voiceinput", primary=True))         # 但用户点的是渲染时的主卡 voiceinput
        self.assertEqual(self.events[-1], ("family_click", "voiceinput", "top", True))

    def test_clickOnlyAcceptsKeysItPicked(self):
        self.icons(["voiceinput"])
        s = self.svc()
        self.assertFalse(s.click("enonly"))
        self.assertFalse(s.click("../etc"))
        self.assertEqual(self.opened, [])

    def test_iconNotDownloadedMeansNotShown(self):
        self.icons(["zapthen"])
        self.assertEqual(self.svc().current_pick()["primary"]["key"], "zapthen")
        (self.dir / "icons" / "zapthen.png").unlink()
        self.assertIsNone(self.svc().current_pick())               # 一款不剩 → 整块不显示

    def test_installedRemoved(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        reg = F.decode(self.bundled)
        ids = set(reg["products"]["voiceinput"]["bundle_ids"]); self.assertTrue(ids)
        s = self.svc(installed=lambda p: bool(ids & set(p["bundle_ids"])))
        self.assertEqual(s.current_pick()["primary"]["key"], "zapthen")

    def test_dismissPersists(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        s = self.svc()
        self.assertTrue(s.dismiss("voiceinput"))
        self.assertEqual(self.svc().current_pick()["primary"]["key"], "zapthen")   # 重新建服务（模拟下次启动）仍生效
        self.assertEqual(self.events, [])                                          # 不再显示不计点击

    def test_rotationAfterFiveImpressionsAndClickResets(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        for _ in range(5):
            self.svc().note_appeared()
        s = self.svc()
        self.assertEqual(s.current_pick()["primary"]["key"], "zapthen")
        s.click("zapthen")
        self.assertEqual(s.store.load().misses["zapthen"], 0)

    def test_chineseUiOnlyShowsProductsWithChineseNameAndHasChineseCopy(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        p = self.svc().current_pick()
        self.assertEqual(p["primary"]["name"], "声忆")
        reg = F.decode(F.BUNDLED_PATH.read_bytes())
        for k in keys(p):
            self.assertIn("zh", reg["products"][k]["name"], k)
        self.assertEqual(self.svc(ui=lambda: "en").current_pick()["primary"]["name"], "VoiceInput")

    def test_impressionEventsShape(self):
        self.icons(["voiceinput", "zapthen", "filewise"])
        s = self.svc()
        s.note_appeared(); s.note_expanded()
        self.assertEqual(self.events[0], ("family_impression", "voiceinput", "top", True))
        self.assertEqual([e[1] for e in self.events[1:]], ["zapthen", "filewise"])
        self.assertTrue(all(e[0] == "family_impression" and e[3] is False for e in self.events[1:]))

    def test_refreshDownloadsOnlyGatheonPngIcons(self):
        got = []

        def icon_fetch(u):
            got.append(u)
            return F._PNG + b"ok" if "zapthen" in u else b"<html>"          # 不是 PNG 的丢掉
        s = F.Service(self.dir, bundled=self.bundled, track=lambda *a: None, fetch=lambda u: self.bundled, icon_fetch=icon_fetch)
        s.refresh()
        self.assertTrue((self.dir / "icons" / "zapthen.png").exists())
        self.assertFalse((self.dir / "icons" / "voiceinput.png").exists())
        self.assertTrue(all(u.startswith("https://gatheon.com/") for u in got))


class TestFamilyColdStart(unittest.TestCase):
    """事故 11-29 的闸：空缓存目录、不注入图标、走真实网络，经与线上相同的路径（web.api_family → web._family 工厂）
    取表 + 下图标，断言 pick 非空、图标落盘。Shotbox 取表挂在设置页的 /api/family 上（不依赖卡片先显示），
    但取完不会自己刷新界面，所以接口要在后台还没取完时告诉前端 refreshing，让它再读一次。"""

    def _online(self):
        try:
            import urllib.request
            urllib.request.urlopen(urllib.request.Request(F.REGISTRY_URL, headers={"User-Agent": "Shotbox-test"}), timeout=8).read(16)
        except Exception as e:
            self.skipTest("gatheon.com 不可达，跳过 FamilyColdStart：%s" % e)

    def _client(self, cfg_family_preview=False):
        from shotbox import config, telemetry, web
        tmp = tempfile.TemporaryDirectory(prefix="shotbox-family-cold-")
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        for target, val in ((config, {"DATA": d}), (telemetry, {"_release_build": lambda: True}), (F, {"mac_installed": lambda p: False}),
                            (web, {"_FAMILY": None})):
            p = patch.multiple(target, **val)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(config, "load_config", lambda: {"family_preview_ignore_installed": cfg_family_preview})
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(telemetry, "track_family", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: setattr(web, "_FAMILY", None))
        return web.app.test_client(), d

    def test_FamilyColdStart_emptyCacheEventuallyHasPickAndIconsOnDisk(self):
        self.skipTest("公开副本不联网取表，跳过")
        self._online()
        c, d = self._client()
        self.assertFalse((d / "family" / "icons").exists())
        first = c.get("/api/family").get_json()
        self.assertIsNone(first["pick"], "空缓存、没图标时第一次必然没有可显示的")
        self.assertTrue(first.get("refreshing"), "后台还在取表时接口必须告诉前端 refreshing，否则界面不会再读")
        deadline, pick = time.time() + 30, None
        while time.time() < deadline and not pick:
            time.sleep(1)
            pick = c.get("/api/family").get_json()["pick"]
        self.assertIsNotNone(pick, "30 秒内没挑出作品：取表或下图标没跑")
        self.assertTrue((d / "family" / "icons" / ("%s.png" % pick["primary"]["key"])).exists())
        self.assertTrue((d / "family" / "registry.json").exists())
        self.assertEqual(c.get("/api/family/icon/%s" % pick["primary"]["key"]).status_code, 200)


class TestFamilyPreviewIgnoreInstalled(unittest.TestCase):
    """预览开关：config.json 的 family_preview_ignore_installed 为真时，候选一律当没装（作者本机几款全装时也能看到卡）。"""

    def test_flagMakesInstalledCandidatesVisible(self):
        with tempfile.TemporaryDirectory(prefix="shotbox-family-prev-") as t:
            d = Path(t)
            (d / "icons").mkdir()
            for k in ("voiceinput", "zapthen", "filewise"):
                (d / "icons" / ("%s.png" % k)).write_bytes(F._PNG + b"x")
            flag = {"on": False}
            with patch.object(F, "mac_installed", lambda p: True):
                s = F.make_service(d, track=None, open_url=None, remote_enabled=False, preview_ignore=lambda: flag["on"])
                self.assertIsNone(s.current_pick(), "全装时不显示")
                flag["on"] = True
                self.assertIsNotNone(s.current_pick(), "开关打开后一律当没装")


class TestTelemetryWhitelist(unittest.TestCase):
    def test_eventsAreWhitelisted(self):
        self.assertIn("family_impression", telemetry._ALLOWED_EVENTS)
        self.assertIn("family_click", telemetry._ALLOWED_EVENTS)

    def test_trackFamilyShape(self):
        with patch.object(telemetry, "track") as t:
            telemetry.track_family("family_impression", "voiceinput", "top", True)
            telemetry.track_family("family_click", "voiceinput-ios", "bottom", False)
        t.assert_any_call("family_impression", extra="voiceinput.top.primary")
        t.assert_any_call("family_click", extra="voiceinput-ios.bottom.more")
        for call in t.call_args_list:
            self.assertRegex(call.kwargs["extra"], telemetry._EXTRA_RE.pattern)

    def test_trackFamilyDropsIllegalInput(self):
        with patch.object(telemetry, "track") as t:
            telemetry.track_family("capture", "voiceinput", "top", True)          # 事件名不对
            telemetry.track_family("family_click", "Voice Input", "top", True)    # target 形状不对
            telemetry.track_family("family_click", "voiceinput", "middle", True)  # slot 不对
            telemetry.track_family("family_click", "a" * 40, "top", True)
        t.assert_not_called()

    def test_realTrackAcceptsAndQueuesWhenEnabled(self):
        with patch.object(telemetry, "_enabled", return_value=True), patch.object(telemetry, "_ensure_worker"), \
                patch.object(telemetry, "_device_id", return_value="d"), patch.object(telemetry, "_queue") as q:
            telemetry.track_family("family_click", "zapthen", "top", True)
        ev = q.put_nowait.call_args[0][0]
        self.assertEqual((ev["type"], ev["extra"], ev["product"]), ("family_click", "zapthen.top.primary", "shotbox"))


if __name__ == "__main__":
    unittest.main()
