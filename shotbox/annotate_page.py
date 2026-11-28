"""标注编辑器页面（WKWebView 里跑的单页）+ 页面需要的纯 Python 小工具。

- PAGE：整页 HTML 模板，唯一占位符 `__BOOT__`（render() 注入启动参数 JSON）。
- image_info(path)：读图片像素尺寸与 DPI → 缩放倍率（≥ 144 DPI 视为 2x），只读文件头。
- png_with_dpi(raw, scale)：给 canvas 导出的 PNG 写回 pHYs（2x 图写 144 DPI），粘进文档才是正常大小。
- mime_for(path)：/annotate/image 的 Content-Type。

模板是普通 Python 字符串常量，py2app 随模块打包，不需要额外资源清单。
"""
import json
import os
import struct
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PPM_144 = 5669  # 144 DPI ≈ 5669.29 像素/米


def _png_chunks(f):
    """顺序读 PNG 块头：yield (type, length, data_or_None)。IDAT 及之后不再读。"""
    while True:
        head = f.read(8)
        if len(head) < 8:
            return
        length, ctype = struct.unpack(">I4s", head)
        if ctype in (b"IHDR", b"pHYs"):
            data = f.read(length)
            f.seek(4, 1)  # CRC
            yield ctype, length, data
        else:
            if ctype == b"IDAT" or ctype == b"IEND":
                return
            f.seek(length + 4, 1)
            yield ctype, length, None


def image_info(path):
    """{"w","h","dpi","scale"}；读不出时 w=h=0、scale=1，绝不抛异常。"""
    info = {"w": 0, "h": 0, "dpi": 0, "scale": 1}
    try:
        with open(path, "rb") as f:
            if f.read(8) == PNG_SIG:
                for ctype, _length, data in _png_chunks(f):
                    if ctype == b"IHDR" and data and len(data) >= 8:
                        info["w"], info["h"] = struct.unpack(">II", data[:8])
                    elif ctype == b"pHYs" and data and len(data) >= 9:
                        ppx, _ppy, unit = struct.unpack(">IIB", data[:9])
                        if unit == 1 and ppx > 0:
                            info["dpi"] = int(round(ppx * 0.0254))
            else:
                from PIL import Image
                with Image.open(path) as im:
                    info["w"], info["h"] = im.size
                    dpi = im.info.get("dpi")
                    if dpi and dpi[0]:
                        info["dpi"] = int(round(float(dpi[0])))
    except Exception:
        pass
    info["scale"] = 2 if info["dpi"] >= 143 else 1
    return info


def _chunk(ctype, data):
    return (struct.pack(">I", len(data)) + ctype + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))


def png_with_dpi(raw, scale):
    """canvas.toBlob 出的 PNG 不带 pHYs；2x 图补 144 DPI（已有 pHYs 则替换）。非 PNG / 1x 原样返回。"""
    try:
        scale = float(scale or 1)
    except (TypeError, ValueError):
        scale = 1.0
    if scale < 2 or not raw or not raw.startswith(PNG_SIG):
        return raw
    phys = _chunk(b"pHYs", struct.pack(">IIB", _PPM_144, _PPM_144, 1))
    out = [PNG_SIG]
    pos = 8
    inserted = False
    try:
        while pos + 8 <= len(raw):
            length, ctype = struct.unpack(">I4s", raw[pos:pos + 8])
            end = pos + 12 + length
            if end > len(raw):
                return raw
            if ctype == b"pHYs":
                pos = end
                continue
            out.append(raw[pos:end])
            if ctype == b"IHDR" and not inserted:
                out.append(phys)
                inserted = True
            pos = end
            if ctype == b"IEND":
                break
    except struct.error:
        return raw
    return b"".join(out) if inserted else raw


_MIMES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".heic": "image/heic", ".heif": "image/heif", ".webp": "image/webp",
}


def mime_for(path):
    return _MIMES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")


def render(boot):
    """注入启动参数。ensure_ascii + 转义 `</`，文件名里有什么都不会截断 <script>。"""
    js = json.dumps(boot, ensure_ascii=True).replace("</", "<\\/")
    return PAGE.replace("__BOOT__", js)


PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>标注</title>
<style>
:root{
  color-scheme:light dark;
  --tb:48px;--ib:40px;--lights:92px;--panel-w:264px;
  --bar:#F3F3F5;--bar-line:rgba(0,0,0,.10);--insp:#FAFAFB;--stage:#E6E6EA;
  --fg:#1D1D1F;--fg2:#5F5F65;--fg3:#9A9AA0;
  --hover:rgba(0,0,0,.055);--press:rgba(0,0,0,.10);
  --accent:#0A84FF;--on-bg:rgba(10,132,255,.13);--on-fg:#0A72E8;
  --seg:rgba(0,0,0,.055);--seg-on:#FFFFFF;--seg-on-sh:0 1px 2px rgba(0,0,0,.14),0 0 0 .5px rgba(0,0,0,.06);
  --btn:#FFFFFF;--btn-line:rgba(0,0,0,.12);--btn-sh:0 .5px 1px rgba(0,0,0,.10);
  --panel:#F7F7F9;--pop:rgba(252,252,253,.96);--pop-sh:0 12px 34px rgba(0,0,0,.16),0 0 0 .5px rgba(0,0,0,.12);
  --toast:rgba(28,28,30,.90);--toast-fg:#FFFFFF;
  --doc-sh:rgba(0,0,0,.20);--checker:#E2E2E6;
}
@media (prefers-color-scheme:dark){:root{
  --bar:#2B2B2E;--bar-line:rgba(0,0,0,.55);--insp:#252528;--stage:#18181A;
  --fg:#F2F2F4;--fg2:#B0B0B6;--fg3:#707076;
  --hover:rgba(255,255,255,.07);--press:rgba(255,255,255,.12);
  --on-bg:rgba(10,132,255,.24);--on-fg:#64B1FF;
  --seg:rgba(255,255,255,.07);--seg-on:#5A5A5F;--seg-on-sh:0 1px 2px rgba(0,0,0,.35);
  --btn:#46464A;--btn-line:rgba(255,255,255,.05);--btn-sh:0 .5px 1px rgba(0,0,0,.3);
  --panel:#212124;--pop:rgba(44,44,48,.96);--pop-sh:0 14px 40px rgba(0,0,0,.55),0 0 0 .5px rgba(255,255,255,.12);
  --toast:rgba(242,242,245,.94);--toast-fg:#1D1D1F;
  --doc-sh:rgba(0,0,0,.55);--checker:#2A2A2D;
}}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%;overflow:hidden;background:var(--stage);color:var(--fg);
  font:13px/1.3 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Helvetica Neue",sans-serif;
  -webkit-user-select:none;user-select:none;cursor:default;-webkit-font-smoothing:antialiased}
button{font:inherit;color:inherit;background:none;border:0;cursor:default;outline:none}
svg{display:block}
#bar{position:absolute;left:0;right:0;top:0;height:var(--tb);display:flex;align-items:center;gap:6px;
  padding:0 10px 0 var(--lights);background:var(--bar);z-index:20}
.grp{display:flex;align-items:center;gap:1px}
.fill{flex:1;min-width:8px;align-self:stretch}
.vsep{width:1px;height:18px;background:var(--bar-line);margin:0 3px;flex:none}
.tb{width:30px;height:30px;border-radius:7px;display:grid;place-items:center;color:var(--fg2);flex:none}
.tb svg{width:18px;height:18px}
.tb:hover{background:var(--hover);color:var(--fg)}
.tb:active{background:var(--press)}
.tb.on{background:var(--on-bg);color:var(--on-fg)}
.tb:disabled{opacity:.35;background:none}
.gsep{width:1px;height:16px;background:var(--bar-line);margin:0 3px;flex:none}
.btn{height:28px;padding:0 12px;border-radius:7px;display:flex;align-items:center;gap:6px;flex:none;
  background:var(--btn);box-shadow:var(--btn-sh),0 0 0 .5px var(--btn-line);font-weight:500}
.btn svg{width:15px;height:15px}
.btn:active{filter:brightness(.94)}
.btn.pri{background:var(--accent);color:#fff;box-shadow:0 .5px 1px rgba(0,0,0,.18);font-weight:600;padding:0 15px}
.btn.pri:active{filter:brightness(.9)}
#insp{position:absolute;left:0;right:0;top:var(--tb);height:var(--ib);display:flex;align-items:center;gap:10px;
  padding:0 12px;background:var(--insp);border-top:.5px solid var(--bar-line);border-bottom:.5px solid var(--bar-line);z-index:19;white-space:nowrap;overflow:hidden}
.ig{display:flex;align-items:center;gap:6px;flex:none}
.il{color:var(--fg3);font-size:12px}
.isep{width:1px;height:18px;background:var(--bar-line);flex:none}
.hint{color:var(--fg3);font-size:12px;overflow:hidden;text-overflow:ellipsis}
.ifill{flex:1}
.sw{width:20px;height:20px;border-radius:50%;position:relative;flex:none}
.sw i{position:absolute;inset:3px;border-radius:50%;box-shadow:inset 0 0 0 .5px rgba(0,0,0,.22)}
.sw.on{box-shadow:0 0 0 1.5px var(--accent)}
.sw:hover:not(.on){box-shadow:0 0 0 1.5px var(--fg3)}
.cc{width:20px;height:20px;border-radius:50%;position:relative;flex:none;display:block;
  background:conic-gradient(#FF3B30,#FFCC00,#34C759,#0A84FF,#AF52DE,#FF3B30)}
.cc::after{content:"";position:absolute;inset:4px;border-radius:50%;background:var(--cc,var(--insp));box-shadow:0 0 0 1.5px var(--insp)}
.cc.on{box-shadow:0 0 0 1.5px var(--accent)}
.cc input{position:absolute;inset:0;opacity:0;width:100%;height:100%;border:0;padding:0}
.seg{display:flex;background:var(--seg);border-radius:7px;padding:2px;gap:2px;flex:none}
.seg button{height:24px;min-width:28px;padding:0 7px;border-radius:5px;display:grid;place-items:center;color:var(--fg2);font-size:12px}
.seg button:hover{color:var(--fg)}
.seg button.on{background:var(--seg-on);color:var(--fg);box-shadow:var(--seg-on-sh)}
.dot{border-radius:50%;background:currentColor}
.ib2{width:28px;height:28px;border-radius:6px;display:grid;place-items:center;color:var(--fg2);flex:none}
.ib2:hover{background:var(--hover);color:var(--fg)}
.ib2 svg{width:16px;height:16px}
.zoomv{min-width:46px;height:24px;border-radius:5px;font-size:12px;color:var(--fg2);font-variant-numeric:tabular-nums}
.zoomv:hover{background:var(--hover);color:var(--fg)}
.ts{font-weight:650;font-size:12px;line-height:1}
.ts.l{padding:2px 5px;border-radius:4px;background:#FF3B30;color:#fff}
.ts.o{color:#fff;-webkit-text-stroke:2.5px #1D1D1F;paint-order:stroke fill}
.ts.p{text-shadow:0 1px 2px rgba(0,0,0,.45)}
.tbtn{height:24px;padding:0 10px;border-radius:6px;font-size:12px;color:var(--fg);background:var(--btn);box-shadow:var(--btn-sh),0 0 0 .5px var(--btn-line)}
.tbtn.pri{background:var(--accent);color:#fff}
.tbtn:active{filter:brightness(.93)}
#stage{position:absolute;left:0;right:0;top:calc(var(--tb) + var(--ib));bottom:0;overflow:hidden;background:var(--stage);touch-action:none}
body.bgp #stage,body.bgp #insp{right:var(--panel-w)}
#cv{position:absolute;left:0;top:0;width:100%;height:100%}
#ted{position:absolute;display:none;z-index:5;border:0;outline:1px dashed rgba(10,132,255,.9);outline-offset:2px;
  resize:none;overflow:hidden;white-space:pre;background:transparent;-webkit-user-select:text;user-select:text;cursor:text;
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Helvetica Neue",sans-serif;font-weight:600}
#msg{position:absolute;inset:0;display:none;align-items:center;justify-content:center;flex-direction:column;gap:8px;text-align:center;padding:24px}
#msg b{font-size:15px;font-weight:600}
#msg span{color:var(--fg2);font-size:12.5px;max-width:420px}
#bgp{position:absolute;right:0;top:var(--tb);bottom:0;width:var(--panel-w);background:var(--panel);
  border-left:.5px solid var(--bar-line);border-top:.5px solid var(--bar-line);z-index:18;display:none;flex-direction:column;overflow-y:auto}
body.bgp #bgp{display:flex}
.ph{display:flex;align-items:center;justify-content:space-between;height:var(--ib);padding:0 14px;border-bottom:.5px solid var(--bar-line);font-weight:600}
.psec{padding:14px 14px 4px}
.plab{display:flex;justify-content:space-between;color:var(--fg2);font-size:12px;margin-bottom:9px}
.plab b{font-weight:500;color:var(--fg);font-variant-numeric:tabular-nums}
.pgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.bgs{display:block;width:100%;aspect-ratio:1.3;border-radius:8px;position:relative;box-shadow:inset 0 0 0 .5px rgba(0,0,0,.18)}
.bgs.on{box-shadow:0 0 0 2px var(--panel),0 0 0 3.5px var(--accent)}
.bgs input{position:absolute;inset:0;opacity:0;width:100%;height:100%;border:0}
.bgs.none{background:repeating-conic-gradient(var(--checker) 0 25%,transparent 0 50%) 0 0/10px 10px,var(--btn)}
.bgs.solid::after{content:"";position:absolute;right:4px;bottom:4px;width:9px;height:9px;border-radius:50%;
  background:conic-gradient(#FF3B30,#FFCC00,#34C759,#0A84FF,#AF52DE,#FF3B30);box-shadow:0 0 0 1.5px #fff}
.blab{font-size:10.5px;color:var(--fg3);text-align:center;margin-top:4px}
.prow{display:flex;align-items:center;justify-content:space-between;padding:12px 14px;color:var(--fg2);font-size:12px}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:20px;background:transparent}
input[type=range]::-webkit-slider-runnable-track{height:4px;border-radius:2px;background:var(--seg)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:16px;height:16px;margin-top:-6px;border-radius:50%;background:#fff;
  box-shadow:0 1px 3px rgba(0,0,0,.3),0 0 0 .5px rgba(0,0,0,.15)}
.tg{position:relative;width:32px;height:19px;flex:none;display:block}
.tg input{position:absolute;opacity:0;inset:0;width:100%;height:100%;margin:0}
.tg i{position:absolute;inset:0;border-radius:10px;background:var(--seg);transition:background .15s;pointer-events:none}
.tg i::after{content:"";position:absolute;left:2px;top:2px;width:15px;height:15px;border-radius:50%;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.3);transition:transform .15s}
.tg input:checked+i{background:#34C759}
.tg input:checked+i::after{transform:translateX(13px)}
body.bgoff #bgp .psec,body.bgoff #bgp .prow{opacity:.5}
#pop{position:absolute;z-index:40;display:none;min-width:208px;padding:5px;border-radius:10px;background:var(--pop);box-shadow:var(--pop-sh);
  -webkit-backdrop-filter:blur(24px) saturate(1.6);backdrop-filter:blur(24px) saturate(1.6)}
#pop button{display:flex;width:100%;align-items:center;justify-content:space-between;gap:18px;height:26px;padding:0 10px;border-radius:5px;text-align:left}
#pop button:hover{background:var(--accent);color:#fff}
#pop button:hover kbd{color:rgba(255,255,255,.85)}
#pop kbd{font:inherit;color:var(--fg3);font-size:12px}
#pop hr{border:0;height:.5px;background:var(--bar-line);margin:5px 8px}
#tip{position:absolute;z-index:50;display:none;padding:4px 8px;border-radius:6px;background:var(--pop);box-shadow:var(--pop-sh);font-size:12px;white-space:nowrap;pointer-events:none;
  -webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px)}
#tip kbd{font:inherit;margin-left:7px;padding:0 5px;border-radius:4px;background:var(--seg);color:var(--fg2)}
#toast{position:absolute;left:50%;bottom:22px;transform:translate(-50%,8px);z-index:45;opacity:0;pointer-events:none;
  padding:8px 16px;border-radius:18px;background:var(--toast);color:var(--toast-fg);font-weight:500;
  box-shadow:0 8px 28px rgba(0,0,0,.25);transition:opacity .18s,transform .18s;
  -webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px);white-space:nowrap}
#toast.show{opacity:1;transform:translate(-50%,0)}
#toast.err{background:#D93A30;color:#fff}
#modal{position:absolute;inset:0;z-index:60;display:none;background:rgba(0,0,0,.18)}
#modal .dlg{position:absolute;left:50%;top:calc(var(--tb) + 8px);transform:translateX(-50%);width:340px;padding:18px 18px 14px;
  border-radius:12px;background:var(--pop);box-shadow:var(--pop-sh);-webkit-backdrop-filter:blur(30px);backdrop-filter:blur(30px)}
#modal b{display:block;font-size:13.5px;margin-bottom:5px}
#modal p{color:var(--fg2);font-size:12.5px;margin-bottom:16px}
#modal .row{display:flex;gap:8px;justify-content:flex-end}
@media (max-width:960px){#bCopy span{display:none}#bCopy{padding:0 8px}}
@media (max-width:780px){#gUndo,#sUndo{display:none}}
@media (max-width:720px){.tb{width:27px}.gsep{display:none}#bar{gap:4px}}
</style></head>
<body>
<header id="bar">
  <div class="grp" id="tools"></div>
  <div class="fill"></div>
  <div class="grp" id="gUndo">
    <button class="tb" id="bUndo" data-tip="撤销" data-key="⌘Z"></button>
    <button class="tb" id="bRedo" data-tip="重做" data-key="⇧⌘Z"></button>
  </div>
  <span class="vsep" id="sUndo"></span>
  <button class="tb" id="bBg" data-tip="背景"></button>
  <button class="tb" id="bMore" data-tip="更多"></button>
  <span class="vsep"></span>
  <button class="btn" id="bCopy" data-tip="复制标注图" data-key="⌘C"><span>复制</span></button>
  <button class="btn pri" id="bDone" data-tip="复制并存入图库" data-key="⏎">完成</button>
</header>
<div id="insp"></div>
<main id="stage"><canvas id="cv"></canvas><textarea id="ted" spellcheck="false" autocomplete="off"></textarea><div id="msg"></div></main>
<aside id="bgp">
  <div class="ph"><span>背景</span><label class="tg"><input type="checkbox" id="bgOn"><i></i></label></div>
  <div class="psec"><div class="plab"><span>样式</span></div><div class="pgrid" id="bgGrid"></div></div>
  <div class="psec"><div class="plab"><span>留白</span><b id="padV"></b></div><input type="range" id="bgPad" min="0" max="120" step="2"></div>
  <div class="psec"><div class="plab"><span>截图圆角</span><b id="radV"></b></div><input type="range" id="bgRad" min="0" max="24" step="1"></div>
  <div class="prow"><span>阴影</span><label class="tg"><input type="checkbox" id="bgShadow"><i></i></label></div>
</aside>
<div id="pop"></div>
<div id="tip"></div>
<div id="toast"></div>
<div id="modal"><div class="dlg"><b>有未保存的标注</b><p>关闭后，这次的改动不会保留。</p>
  <div class="row"><button class="tbtn" id="mDiscard">不保存</button><span style="flex:1"></span><button class="tbtn" id="mCancel">取消</button><button class="tbtn pri" id="mSave">存入图库</button></div></div></div>
<script>
'use strict';
const BOOT=__BOOT__;
const NAT=window.SB_NATIVE||{};
const S=Math.max(1,Number(BOOT.scale)||1);
const EID=String(BOOT.eid||NAT.eid||'');
const $=(s,r)=>(r||document).querySelector(s);
const $$=(s,r)=>Array.from((r||document).querySelectorAll(s));
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
const LS={get(k,d){try{const v=localStorage.getItem('sb.annotate.'+k);return v==null?d:JSON.parse(v)}catch(e){return d}},
          set(k,v){try{localStorage.setItem('sb.annotate.'+k,JSON.stringify(v))}catch(e){}}};
function post(m){try{const h=window.webkit&&window.webkit.messageHandlers&&window.webkit.messageHandlers.shotboxEditor;if(h){h.postMessage(m);return true}}catch(e){}return false}
function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}

// ———————————— 常量 ————————————
const COLORS=['#FF3B30','#FF9500','#FFCC00','#34C759','#0A84FF','#AF52DE','#FFFFFF','#1C1C1E'];
const CNAME={'#FF3B30':'红','#FF9500':'橙','#FFCC00':'黄','#34C759':'绿','#0A84FF':'蓝','#AF52DE':'紫','#FFFFFF':'白','#1C1C1E':'黑'};
// 尺寸档位都以 pt 记，绘制时 ×S（图片倍率）→ Retina 图上看起来与普通屏一样大
const SZ={stroke:{s:2.5,m:4,l:7},text:{s:15,m:22,l:34},num:{s:10,m:13,l:18},marker:{s:12,m:20,l:32},blur:{s:4,m:8,l:16},pixel:{s:5,m:9,l:15}};
const SZCAT={arrow:'stroke',line:'stroke',rect:'stroke',ellipse:'stroke',pen:'stroke',text:'text',num:'num',marker:'marker',blur:'blur',pixel:'pixel'};
const SZLAB={stroke:'粗细',text:'字号',num:'大小',marker:'粗细',blur:'强度',pixel:'颗粒'};
const COLOR_T=new Set(['arrow','line','rect','ellipse','text','num','pen','marker']);
const REDACT=new Set(['blur','pixel']);
const BOXT=new Set(['rect','ellipse','blur','pixel','spot']);
const TOOLS=[['select','V','选择'],0,['arrow','A','箭头'],['line','L','直线'],['rect','R','矩形'],['ellipse','O','椭圆'],0,
  ['text','T','文字'],['num','N','序号'],0,['pen','P','画笔'],['marker','H','荧光笔'],0,
  ['blur','B','模糊'],['pixel','X','像素化'],['spot','S','聚光灯'],0,['crop','C','裁剪']];
const KEYMAP={};TOOLS.forEach(t=>{if(t)KEYMAP[t[1].toLowerCase()]=t[0]});
const SV=(d,extra)=>'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"'+(extra||'')+'>'+d+'</svg>';
const IC={
  select:SV('<path d="M6.2 3.9 18.3 10.9l-5.4 1.5 3.1 5.7-2.4 1.3-3.1-5.8-4.2 3.6z"/>'),
  arrow:SV('<path d="M5.5 18.5 18 6"/><path d="M10 5.5h8.5V14"/>'),
  line:SV('<path d="M5 19 19 5"/>'),
  rect:SV('<rect x="4" y="5.5" width="16" height="13" rx="2.6"/>'),
  ellipse:SV('<ellipse cx="12" cy="12" rx="8.5" ry="7"/>'),
  text:SV('<path d="M5.5 7V5h13v2"/><path d="M12 5v14"/><path d="M9.3 19h5.4"/>'),
  num:SV('<circle cx="12" cy="12" r="8.6"/><path d="M10.4 9.6 12.6 8v8.2"/>'),
  pen:SV('<path d="M4.5 19.5 5.6 15 15.8 4.8a2.1 2.1 0 0 1 3 0l.4.4a2.1 2.1 0 0 1 0 3L9 18.4z"/><path d="M14 6.6l3.4 3.4"/>'),
  marker:SV('<path d="m9.2 15.8-2.7-2.7L15.3 4.3a1.9 1.9 0 0 1 2.7 0l1.4 1.4a1.9 1.9 0 0 1 0 2.7z"/><path d="M6.5 13.1 4.4 18l1.6 1.6 4.9-2.1"/><path d="M13 20h7" stroke-opacity=".5"/>'),
  blur:SV('<path d="M12 3.6c3.2 3.8 5.6 6.9 5.6 10a5.6 5.6 0 0 1-11.2 0c0-3.1 2.4-6.2 5.6-10z"/><path d="M9.3 14.4a2.7 2.7 0 0 0 2.2 2.4" stroke-opacity=".55"/>'),
  pixel:SV('<rect x="4" y="4" width="16" height="16" rx="2.6"/><path d="M4 9.4h16M4 14.6h16M9.4 4v16M14.6 4v16" stroke-opacity=".5"/><path d="M4.8 4.8h4.4v4.4H4.8zM14.8 14.8h4.4v4.4h-4.4zM9.6 9.6h4.8v4.8H9.6z" fill="currentColor" stroke="none" fill-opacity=".9"/>'),
  spot:SV('<path d="M4 8.5V6.5a2.5 2.5 0 0 1 2.5-2.5h2M15.5 4h2A2.5 2.5 0 0 1 20 6.5v2M20 15.5v2a2.5 2.5 0 0 1-2.5 2.5h-2M8.5 20h-2A2.5 2.5 0 0 1 4 17.5v-2"/><circle cx="12" cy="12" r="3.6" fill="currentColor" stroke="none"/>'),
  crop:SV('<path d="M7 3v12.5A1.5 1.5 0 0 0 8.5 17H21"/><path d="M3 7h12.5A1.5 1.5 0 0 1 17 8.5V21"/>'),
  undo:SV('<path d="M9 14.5 4.5 10 9 5.5"/><path d="M4.5 10h9.8a5.2 5.2 0 0 1 0 10.4H11"/>'),
  redo:SV('<path d="m15 14.5 4.5-4.5L15 5.5"/><path d="M19.5 10H9.7a5.2 5.2 0 0 0 0 10.4H13"/>'),
  bg:SV('<rect x="3.5" y="3.5" width="17" height="17" rx="4.2"/><rect x="7.6" y="7.6" width="8.8" height="8.8" rx="1.8"/>'),
  more:SV('<circle cx="6" cy="12" r="1.25" fill="currentColor"/><circle cx="12" cy="12" r="1.25" fill="currentColor"/><circle cx="18" cy="12" r="1.25" fill="currentColor"/>'),
  copy:SV('<rect x="8.5" y="8.5" width="11" height="11" rx="2.4"/><path d="M15.5 8.5V6.9a2.4 2.4 0 0 0-2.4-2.4H6.9a2.4 2.4 0 0 0-2.4 2.4v6.2a2.4 2.4 0 0 0 2.4 2.4h1.6"/>',' stroke-width="1.8"'),
  dup:SV('<rect x="8.5" y="8.5" width="11" height="11" rx="2.4"/><path d="M15.5 8.5V6.9a2.4 2.4 0 0 0-2.4-2.4H6.9a2.4 2.4 0 0 0-2.4 2.4v6.2a2.4 2.4 0 0 0 2.4 2.4h1.6"/><path d="M14 11.8v4.4M11.8 14h4.4"/>'),
  trash:SV('<path d="M4.5 7h15M9.8 4.5h4.4M6.8 7l.8 11.6a1.6 1.6 0 0 0 1.6 1.4h5.6a1.6 1.6 0 0 0 1.6-1.4L17.2 7"/>'),
  minus:SV('<path d="M6.5 12h11"/>'),
  plus:SV('<path d="M12 6.5v11M6.5 12h11"/>'),
  roundc:SV('<path d="M5 19V11a6 6 0 0 1 6-6h8"/>'),
  sharpc:SV('<path d="M5 19V5h14"/>'),
};
const BGS=[
  {id:'sunset',name:'暮色',a:135,stops:['#FF5F6D','#FFC371'],blobs:[['#FF8FB1',.15,.1],['#FFD86F',.9,.95]]},
  {id:'violet',name:'紫雾',a:135,stops:['#6A5AE0','#A06CD5','#F1A7C8'],blobs:[['#8EC5FC',.05,.95],['#FBC2EB',.95,.1]]},
  {id:'ocean',name:'海湾',a:140,stops:['#1E5BFF','#3FB8FF','#7CF3E8'],blobs:[['#5B6CFF',.1,.1],['#A8FFF0',.95,.9]]},
  {id:'mint',name:'青柠',a:135,stops:['#2BC48A','#9BE15D'],blobs:[['#43E9D3',.1,.9],['#E3F98C',.9,.1]]},
  {id:'peach',name:'蜜桃',a:150,stops:['#FFE1C4','#FBB7A4','#F7A6C4'],blobs:[['#FFF3D6',.1,.1],['#E9B6F2',.9,.95]]},
  {id:'night',name:'夜幕',a:160,stops:['#1F2230','#2E3248','#1A1C26'],blobs:[['#3D4FA8',.15,.1],['#6B3D8F',.95,.95]]},
];
function bgCss(b){return b.blobs.map(([c,x,y])=>`radial-gradient(circle at ${x*100}% ${y*100}%,${c}cc,transparent 62%)`).join(',')+`,linear-gradient(${b.a}deg,${b.stops.join(',')})`}

// ———————————— 状态 ————————————
const DEF0={color:'#FF3B30',marker:'#FFCC00',size:{stroke:'m',text:'m',num:'m',marker:'m',blur:'m',pixel:'m'},rectFill:false,rectRound:true,ellFill:false,textSt:'label',spotShape:'rect'};
const DEF=Object.assign({},DEF0,LS.get('def',{}));DEF.size=Object.assign({},DEF0.size,DEF.size||{});
const BG0={on:false,pad:48,preset:'violet',solid:'#FFFFFF',radius:10,shadow:true};
const doc={objs:[],crop:null,bg:Object.assign({},BG0,LS.get('bg',{}),{on:false}),num:1};
const IMG=new Image();
let IW=Number(BOOT.w)||0,IH=Number(BOOT.h)||0,loaded=false;
let uid=1,tool=LS.get('tool','arrow'),prevTool='select',mode=null,cropDraft=null;
let sel=new Set(),hoverId=null,drag=null,editing=null,spaceDown=false,lastDown={t:0,x:0,y:0};
const hist=[],fut=[];let dirty=false,busy=false;
const view={z:1,ox:0,oy:0,fit:true};let stageW=0,stageH=0,dpr=1,barsUntil=0;
const CACHE=new Map();
if(!KEYMAP[(TOOLS.find(t=>t&&t[0]===tool)||[])[1]?.toLowerCase()]||tool==='crop')tool='arrow';

const stage=$('#stage'),cv=$('#cv'),ctx=cv.getContext('2d'),ted=$('#ted'),insp=$('#insp');
const mcv=document.createElement('canvas'),mctx=mcv.getContext('2d');

// ———————————— 小工具 ————————————
const get=id=>doc.objs.find(o=>o.id===id);
const selObjs=()=>doc.objs.filter(o=>sel.has(o.id));
const clone=o=>JSON.parse(JSON.stringify(o));
function norm(r){const x=Math.min(r.x,r.x+r.w),y=Math.min(r.y,r.y+r.h);return{x,y,w:Math.abs(r.w),h:Math.abs(r.h)}}
function isect(a,b){const x=Math.max(a.x,b.x),y=Math.max(a.y,b.y),r=Math.min(a.x+a.w,b.x+b.w),btm=Math.min(a.y+a.h,b.y+b.h);return r>x&&btm>y?{x,y,w:r-x,h:btm-y}:null}
function boxOfPts(ps){let x0=1/0,y0=1/0,x1=-1/0,y1=-1/0;for(const p of ps){x0=Math.min(x0,p.x);y0=Math.min(y0,p.y);x1=Math.max(x1,p.x);y1=Math.max(y1,p.y)}return{x:x0,y:y0,w:x1-x0,h:y1-y0}}
function lum(hex){const m=/^#?([0-9a-f]{6})$/i.exec(hex||'');if(!m)return 0.5;const n=parseInt(m[1],16);
  const f=c=>{c/=255;return c<=0.03928?c/12.92:Math.pow((c+0.055)/1.055,2.4)};return 0.2126*f(n>>16&255)+0.7152*f(n>>8&255)+0.0722*f(n&255)}
const onColor=hex=>lum(hex)>0.42?'#1C1C1E':'#FFFFFF';
const fontOf=(fs,w)=>`${w||600} ${fs}px -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Helvetica Neue",sans-serif`;
const swOf=o=>SZ[SZCAT[o.t]||'stroke'][o.s||'m']*S;
const numR=o=>SZ.num[o.s||'m']*S*(o.k||1);
const cropR=()=>doc.crop||{x:0,y:0,w:IW,h:IH};
const padPx=()=>doc.bg.on?Math.round(doc.bg.pad*S):0;
function compR(){if(mode==='crop')return{x:0,y:0,w:IW,h:IH};const c=cropR(),p=padPx();return{x:c.x-p,y:c.y-p,w:c.w+2*p,h:c.h+2*p}}
const toS=p=>({x:view.ox+p.x*view.z,y:view.oy+p.y*view.z});
const toI=p=>({x:(p.x-view.ox)/view.z,y:(p.y-view.oy)/view.z});
function stagePt(e){const r=stage.getBoundingClientRect();return{x:e.clientX-r.left,y:e.clientY-r.top}}

function textLayout(o,txt){
  const fs=SZ.text[o.s||'m']*S*(o.k||1),lh=fs*1.26,st=o.st||'plain';
  const lines=String(txt!=null?txt:(o.text||'')).split('\n');mctx.font=fontOf(fs);
  let w=0;for(const l of lines)w=Math.max(w,mctx.measureText(l).width);
  const padX=st==='label'?fs*0.48:fs*0.14,padY=st==='label'?fs*0.24:fs*0.06;
  return{fs,lh,lines,st,padX,padY,w:Math.max(w,fs*0.55)+padX*2,h:lines.length*lh+padY*2};
}
function bbox(o){
  switch(o.t){
    case 'arrow':case 'line':{const b=boxOfPts([o.a,o.b]),w=swOf(o)*(o.t==='arrow'?2:0.5);return{x:b.x-w,y:b.y-w,w:b.w+2*w,h:b.h+2*w}}
    case 'text':{const L=textLayout(o);return{x:o.x,y:o.y,w:L.w,h:L.h}}
    case 'num':{const r=numR(o);return{x:o.x-r,y:o.y-r,w:2*r,h:2*r}}
    case 'pen':case 'marker':{const b=boxOfPts(o.pts),w=swOf(o)/2;return{x:b.x-w,y:b.y-w,w:b.w+2*w,h:b.h+2*w}}
    default:return norm(o);
  }
}
function translate(o,dx,dy){
  if(o.a){o.a.x+=dx;o.a.y+=dy;o.b.x+=dx;o.b.y+=dy}
  else if(o.pts){for(const p of o.pts){p.x+=dx;p.y+=dy}}
  else{o.x+=dx;o.y+=dy}
}
function addObj(o){o.id=uid++;doc.objs.push(o);return o}
function removeObj(id){doc.objs=doc.objs.filter(o=>o.id!==id);CACHE.delete(id)}

// ———————————— 历史 ————————————
function snap(){return JSON.stringify({objs:doc.objs,crop:doc.crop,bg:doc.bg,num:doc.num})}
function setDirty(v){if(dirty!==v){dirty=v;post({type:'dirty',v})}}
function pushHist(before){if(before==null||before===snap())return false;hist.push(before);if(hist.length>300)hist.shift();fut.length=0;setDirty(true);syncUndo();return true}
function restore(s){const d=JSON.parse(s);doc.objs=d.objs;doc.crop=d.crop;doc.bg=d.bg;doc.num=d.num;
  for(const o of doc.objs)uid=Math.max(uid,o.id+1);for(const id of [...sel])if(!get(id))sel.delete(id);
  syncAll();if(view.fit)fitView();render()}
function undo(){if(editing||drag||!hist.length)return;fut.push(snap());restore(hist.pop());setDirty(true);syncUndo()}
function redo(){if(editing||drag||!fut.length)return;hist.push(snap());restore(fut.pop());setDirty(true);syncUndo()}
function syncUndo(){$('#bUndo').disabled=!hist.length;$('#bRedo').disabled=!fut.length}

// ———————————— 视图 ————————————
function measure(){const r=stage.getBoundingClientRect();stageW=r.width;stageH=r.height;dpr=window.devicePixelRatio||1}
function fitView(){
  if(!IW||!IH)return;const r=compR(),pad=28,aw=Math.max(40,stageW-2*pad),ah=Math.max(40,stageH-2*pad);
  const zw=Math.min(aw/r.w,1/S),zb=Math.min(aw/r.w,ah/r.h,1/S),tall=zb<zw*0.45;
  view.z=tall?zw:zb;view.ox=(stageW-r.w*view.z)/2-r.x*view.z;
  view.oy=tall?pad-r.y*view.z:(stageH-r.h*view.z)/2-r.y*view.z;view.fit=true;syncZoom();
}
function clampPan(){
  const r=compR(),pad=24,z=view.z;
  for(const [k,size,off,len] of [['ox',stageW,r.x,r.w],['oy',stageH,r.y,r.h]]){
    const w=len*z,cur=view[k]+off*z;let lo,hi;
    if(w<=size-2*pad){lo=pad;hi=size-pad-w}else{lo=size-pad-w;hi=pad}
    view[k]=clamp(cur,lo,hi)-off*z;
  }
}
function zoomTo(z,cx,cy){
  if(!loaded)return;z=clamp(z,0.05/S,16/S);if(cx==null){cx=stageW/2;cy=stageH/2}
  const ix=(cx-view.ox)/view.z,iy=(cy-view.oy)/view.z;view.z=z;view.ox=cx-ix*z;view.oy=cy-iy*z;view.fit=false;
  clampPan();syncZoom();barsUntil=performance.now()+900;render();
}
const ZS=[.05,.1,.25,1/3,.5,2/3,.75,1,1.25,1.5,2,3,4,6,8,12,16];
function zoomStep(d){const c=view.z*S;let n=d>0?ZS.find(v=>v>c*1.01):[...ZS].reverse().find(v=>v<c*0.99);if(n)zoomTo(n/S)}
function syncZoom(){const el=$('#zoomv');if(el)el.textContent=Math.round(view.z*S*100)+'%'}

// ———————————— 绘制 ————————————
let rq=false;
function render(){if(!rq){rq=true;requestAnimationFrame(doRender)}}
let checkerPat=null,docShadow='rgba(0,0,0,.2)';
function themeSync(){const cs=getComputedStyle(document.documentElement);docShadow=cs.getPropertyValue('--doc-sh').trim()||docShadow;
  const c=document.createElement('canvas');c.width=c.height=16;const x=c.getContext('2d');x.fillStyle=cs.getPropertyValue('--checker').trim()||'#ddd';
  x.fillRect(0,0,8,8);x.fillRect(8,8,8,8);checkerPat=ctx.createPattern(c,'repeat');render()}
function doRender(){
  rq=false;measureDpr();
  const W=Math.max(1,Math.round(stageW*dpr)),H=Math.max(1,Math.round(stageH*dpr));
  if(cv.width!==W||cv.height!==H){cv.width=W;cv.height=H}
  ctx.setTransform(1,0,0,1,0,0);ctx.clearRect(0,0,W,H);
  if(!loaded)return;
  const r=compR(),sr={x:view.ox+r.x*view.z,y:view.oy+r.y*view.z,w:r.w*view.z,h:r.h*view.z};
  ctx.setTransform(dpr,0,0,dpr,0,0);
  if(!(doc.bg.on&&mode!=='crop')){ctx.save();ctx.shadowColor=docShadow;ctx.shadowBlur=18*dpr;ctx.shadowOffsetY=3*dpr;ctx.fillStyle='#808080';ctx.fillRect(sr.x,sr.y,sr.w,sr.h);ctx.restore()}
  if(checkerPat){ctx.fillStyle=checkerPat;ctx.fillRect(sr.x,sr.y,sr.w,sr.h)}
  const k=view.z*dpr;ctx.setTransform(k,0,0,k,view.ox*dpr,view.oy*dpr);
  ctx.imageSmoothingEnabled=k<2.5;ctx.imageSmoothingQuality='high';
  const vis={x:-view.ox/view.z,y:-view.oy/view.z,w:stageW/view.z,h:stageH/view.z};
  const R={ctx,k,view:true};
  if(mode==='crop'){ctx.save();ctx.beginPath();ctx.rect(0,0,IW,IH);ctx.clip();drawScene(R,isect(vis,{x:0,y:0,w:IW,h:IH})||{x:0,y:0,w:0,h:0});ctx.restore()}
  else drawComposition(R,vis);
  ctx.setTransform(dpr,0,0,dpr,0,0);ctx.imageSmoothingEnabled=true;
  drawOverlay();
  if(editing)placeEditor();
}
function measureDpr(){const d=window.devicePixelRatio||1;if(d!==dpr)dpr=d}
function rrPath(c,x,y,w,h,r){r=Math.max(0,Math.min(r,Math.abs(w)/2,Math.abs(h)/2));c.beginPath();
  if(c.roundRect&&r>0){c.roundRect(x,y,w,h,r);return}
  c.moveTo(x+r,y);c.arcTo(x+w,y,x+w,y+h,r);c.arcTo(x+w,y+h,x,y+h,r);c.arcTo(x,y+h,x,y,r);c.arcTo(x,y,x+w,y,r);c.closePath()}
function shadow(R,color,blurPt,offPt){const c=R.ctx;c.shadowColor=color;c.shadowBlur=blurPt*S*R.k;c.shadowOffsetX=0;c.shadowOffsetY=(offPt||0)*S*R.k}
function noShadow(c){c.shadowColor='transparent';c.shadowBlur=0;c.shadowOffsetX=0;c.shadowOffsetY=0}
function drawBackground(R,o){
  const c=R.ctx,bg=doc.bg;if(bg.preset==='none')return;
  if(bg.preset==='solid'){c.fillStyle=bg.solid||'#FFFFFF';c.fillRect(o.x,o.y,o.w,o.h);return}
  const b=BGS.find(x=>x.id===bg.preset)||BGS[0];
  const ang=(b.a-90)*Math.PI/180,cx=o.x+o.w/2,cy=o.y+o.h/2,len=Math.abs(o.w*Math.cos(ang))/2+Math.abs(o.h*Math.sin(ang))/2;
  const g=c.createLinearGradient(cx-Math.cos(ang)*len,cy-Math.sin(ang)*len,cx+Math.cos(ang)*len,cy+Math.sin(ang)*len);
  b.stops.forEach((s,i)=>g.addColorStop(i/(b.stops.length-1),s));c.fillStyle=g;c.fillRect(o.x,o.y,o.w,o.h);
  const rad=Math.max(o.w,o.h)*0.62;
  for(const [col,fx,fy] of b.blobs){const x=o.x+o.w*fx,y=o.y+o.h*fy,rg=c.createRadialGradient(x,y,0,x,y,rad);
    rg.addColorStop(0,col+'cc');rg.addColorStop(1,col+'00');c.fillStyle=rg;c.fillRect(o.x,o.y,o.w,o.h)}
}
function drawComposition(R,vis){
  const c=R.ctx,cr=cropR(),bg=doc.bg;
  c.save();
  if(bg.on){
    const p=padPx(),outer={x:cr.x-p,y:cr.y-p,w:cr.w+2*p,h:cr.h+2*p};
    c.save();c.beginPath();c.rect(outer.x,outer.y,outer.w,outer.h);c.clip();drawBackground(R,outer);
    const rad=bg.radius*S;
    if(bg.shadow){ // 只画影子：形状挪到画外，用 shadowOffset 拉回原位（截图有透明角时底下不会透出填充色）
      const off=100000;c.shadowColor='rgba(0,0,0,0.38)';c.shadowBlur=Math.max(8,Math.min(30,bg.pad*0.55+8))*S*R.k;
      c.shadowOffsetX=off*R.k;c.shadowOffsetY=(off+Math.max(3,Math.min(10,bg.pad*0.15))*S)*R.k;c.fillStyle='#000';
      rrPath(c,cr.x-off,cr.y-off,cr.w,cr.h,rad);c.fill();noShadow(c)}
    c.restore();rrPath(c,cr.x,cr.y,cr.w,cr.h,rad);c.clip();
  }else{c.beginPath();c.rect(cr.x,cr.y,cr.w,cr.h);c.clip()}
  const v=isect(vis,cr);if(v)drawScene(R,v);
  c.restore();
}
function drawBase(R,v){
  const c=R.ctx,sx=Math.max(0,Math.floor(v.x)),sy=Math.max(0,Math.floor(v.y)),ex=Math.min(IW,Math.ceil(v.x+v.w)),ey=Math.min(IH,Math.ceil(v.y+v.h));
  if(ex>sx&&ey>sy)c.drawImage(IMG,sx,sy,ex-sx,ey-sy,sx,sy,ex-sx,ey-sy);
  for(const o of doc.objs)if(REDACT.has(o.t)){const p=patch(o);if(p&&isect(p.r,v)){const sm=c.imageSmoothingEnabled;c.imageSmoothingEnabled=o.t==='blur';c.drawImage(p.cv,p.r.x,p.r.y,p.r.w,p.r.h);c.imageSmoothingEnabled=sm}}
}
function spotPath(c,o){const r=norm(o);if(o.shape==='ellipse'){c.beginPath();c.ellipse(r.x+r.w/2,r.y+r.h/2,r.w/2,r.h/2,0,0,Math.PI*2)}else rrPath(c,r.x,r.y,r.w,r.h,6*S)}
function drawScene(R,v){
  const c=R.ctx;drawBase(R,v);
  const spots=doc.objs.filter(o=>o.t==='spot');
  if(spots.length){
    c.save();c.fillStyle='rgba(0,0,0,0.55)';c.fillRect(v.x,v.y,v.w,v.h);c.restore();
    for(const o of spots){const b=isect(v,norm(o));if(!b)continue;c.save();spotPath(c,o);c.clip();drawBase(R,b);c.restore()}
  }
  for(const o of doc.objs){if(REDACT.has(o.t)||o.t==='spot')continue;if(editing&&editing.id===o.id)continue;c.save();drawObj(R,o);c.restore()}
}
function arrowPoly(a,b,w){
  const dx=b.x-a.x,dy=b.y-a.y,L=Math.hypot(dx,dy)||1,ux=dx/L,uy=dy/L,px=-uy,py=ux;
  let hl=w*3.6+6*S,hw=w*1.75+3.8*S,sw=w*0.64,tw=Math.max(w*0.2,0.6*S);
  if(hl>L*0.62){const f=L*0.62/hl;hl*=f;hw*=f;sw=Math.min(sw,hw*0.4)}
  const bx=b.x-ux*hl,by=b.y-uy*hl,nx=b.x-ux*hl*0.8,ny=b.y-uy*hl*0.8;
  return[[a.x+px*tw,a.y+py*tw],[nx+px*sw,ny+py*sw],[bx+px*hw,by+py*hw],[b.x,b.y],[bx-px*hw,by-py*hw],[nx-px*sw,ny-py*sw],[a.x-px*tw,a.y-py*tw]];
}
function smoothPath(c,pts){
  c.beginPath();c.moveTo(pts[0].x,pts[0].y);
  if(pts.length===1){c.lineTo(pts[0].x+0.01,pts[0].y);return}
  if(pts.length===2){c.lineTo(pts[1].x,pts[1].y);return}
  for(let i=1;i<pts.length-1;i++){const mx=(pts[i].x+pts[i+1].x)/2,my=(pts[i].y+pts[i+1].y)/2;c.quadraticCurveTo(pts[i].x,pts[i].y,mx,my)}
  const l=pts[pts.length-1];c.lineTo(l.x,l.y);
}
function drawObj(R,o){
  const c=R.ctx,w=swOf(o);c.lineCap='round';c.lineJoin='round';
  switch(o.t){
    case 'arrow':{const P=arrowPoly(o.a,o.b,w);c.beginPath();P.forEach((p,i)=>i?c.lineTo(p[0],p[1]):c.moveTo(p[0],p[1]));c.closePath();
      c.fillStyle=o.c;shadow(R,'rgba(0,0,0,.28)',3,1);c.fill();noShadow(c);c.strokeStyle=o.c;c.lineWidth=Math.max(w*0.22,0.8*S);c.stroke();break}
    case 'line':c.strokeStyle=o.c;c.lineWidth=w;shadow(R,'rgba(0,0,0,.25)',3,1);c.beginPath();c.moveTo(o.a.x,o.a.y);c.lineTo(o.b.x,o.b.y);c.stroke();break;
    case 'rect':{const r=norm(o),rad=o.round?Math.min(5*S+w,r.w/2,r.h/2):0;shadow(R,'rgba(0,0,0,.24)',3,1);
      if(o.fill){c.fillStyle=o.c;rrPath(c,r.x,r.y,r.w,r.h,rad);c.fill()}else{c.strokeStyle=o.c;c.lineWidth=w;rrPath(c,r.x,r.y,r.w,r.h,rad);c.stroke()}break}
    case 'ellipse':{const r=norm(o);shadow(R,'rgba(0,0,0,.24)',3,1);c.beginPath();c.ellipse(r.x+r.w/2,r.y+r.h/2,Math.max(.5,r.w/2),Math.max(.5,r.h/2),0,0,Math.PI*2);
      if(o.fill){c.fillStyle=o.c;c.fill()}else{c.strokeStyle=o.c;c.lineWidth=w;c.stroke()}break}
    case 'pen':if(o.pts.length){c.strokeStyle=o.c;c.lineWidth=w;shadow(R,'rgba(0,0,0,.2)',2,.5);smoothPath(c,o.pts);c.stroke()}break;
    case 'marker':if(o.pts.length){c.globalCompositeOperation='multiply';c.globalAlpha=0.9;c.strokeStyle=o.c;c.lineWidth=SZ.marker[o.s||'m']*S;c.lineCap='round';smoothPath(c,o.pts);c.stroke()}break;
    case 'num':{const r=numR(o),ring=lum(o.c)>0.8?'rgba(0,0,0,.22)':'#FFFFFF';
      shadow(R,'rgba(0,0,0,.3)',4,1);c.fillStyle=o.c;c.beginPath();c.arc(o.x,o.y,r,0,Math.PI*2);c.fill();noShadow(c);
      c.strokeStyle=ring;c.lineWidth=r*0.15;c.beginPath();c.arc(o.x,o.y,r-r*0.075,0,Math.PI*2);c.stroke();
      const s=String(o.n);c.fillStyle=onColor(o.c);c.font=fontOf(r*(s.length>2?0.78:s.length>1?0.95:1.12),700);c.textAlign='center';c.textBaseline='middle';
      c.fillText(s,o.x,o.y+r*0.04);break}
    case 'text':drawText(R,o);break;
  }
}
function drawText(R,o){
  const c=R.ctx,L=textLayout(o);c.font=fontOf(L.fs);c.textAlign='left';c.textBaseline='middle';
  const tx=o.x+L.padX,ty=i=>o.y+L.padY+L.lh*(i+0.5)+L.fs*0.02;
  if(L.st==='label'){c.fillStyle=o.c;shadow(R,'rgba(0,0,0,.26)',4,1);rrPath(c,o.x,o.y,L.w,L.h,L.fs*0.3);c.fill();noShadow(c);
    c.fillStyle=onColor(o.c);L.lines.forEach((l,i)=>c.fillText(l,tx,ty(i)))}
  else if(L.st==='outline'){c.lineJoin='round';c.lineWidth=L.fs*0.2;c.strokeStyle=lum(o.c)>0.42?'#1C1C1E':'#FFFFFF';
    L.lines.forEach((l,i)=>c.strokeText(l,tx,ty(i)));c.fillStyle=o.c;L.lines.forEach((l,i)=>c.fillText(l,tx,ty(i)))}
  else{const dark=lum(o.c)<0.25;c.shadowColor=dark?'rgba(255,255,255,.7)':'rgba(0,0,0,.5)';c.shadowBlur=L.fs*0.14*R.k;c.shadowOffsetY=(dark?0:L.fs*0.04)*R.k;
    c.fillStyle=o.c;L.lines.forEach((l,i)=>c.fillText(l,tx,ty(i)))}
}

// 模糊 / 像素化：只取原图区域，按几何缓存
let FILTER_OK=null;
function filterOk(){if(FILTER_OK!==null)return FILTER_OK;try{const a=document.createElement('canvas');a.width=20;a.height=2;const x=a.getContext('2d');
  x.fillStyle='#000';x.fillRect(0,0,20,2);x.fillStyle='#fff';x.fillRect(10,0,10,2);const b=document.createElement('canvas');b.width=20;b.height=2;const y=b.getContext('2d');
  if(!('filter' in y)){FILTER_OK=false;return false}y.filter='blur(3px)';y.drawImage(a,0,0);const p=y.getImageData(10,1,1,1).data;FILTER_OK=p[0]<250&&p[0]>5}catch(e){FILTER_OK=false}return FILTER_OK}
function boxSizes(sigma,n){const wI=Math.sqrt(12*sigma*sigma/n+1);let wl=Math.floor(wI);if(wl%2===0)wl--;const wu=wl+2;
  const m=Math.round((12*sigma*sigma-n*wl*wl-4*n*wl-3*n)/(-4*wl-4));const out=[];for(let i=0;i<n;i++)out.push(i<m?wl:wu);return out}
function boxPass(s,d,w,h,r,horiz){
  const n=horiz?w:h,m=horiz?h:w,st=horiz?4:w*4,ls=horiz?w*4:4,inv=1/(2*r+1);
  for(let line=0;line<m;line++){const base=line*ls;let a0=0,a1=0,a2=0,a3=0;
    for(let i=-r;i<=r;i++){const k=base+clamp(i,0,n-1)*st;a0+=s[k];a1+=s[k+1];a2+=s[k+2];a3+=s[k+3]}
    for(let i=0;i<n;i++){const o=base+i*st;d[o]=a0*inv;d[o+1]=a1*inv;d[o+2]=a2*inv;d[o+3]=a3*inv;
      const ka=base+Math.min(n-1,i+r+1)*st,ks=base+Math.max(0,i-r)*st;
      a0+=s[ka]-s[ks];a1+=s[ka+1]-s[ks+1];a2+=s[ka+2]-s[ks+2];a3+=s[ka+3]-s[ks+3]}}
}
function gaussBlur(id,sigma){ // 三次盒式模糊逼近高斯（边缘按最近像素延展，不会发黑）
  if(sigma<0.5)return;const w=id.width,h=id.height;let a=Float32Array.from(id.data),b=new Float32Array(a.length);
  for(const sz of boxSizes(sigma,3)){const r=(sz-1)>>1;if(r<1)continue;boxPass(a,b,w,h,r,true);boxPass(b,a,w,h,r,false)}
  id.data.set(a);
}
function patch(o){
  const r0=norm(o),x=Math.max(0,Math.floor(r0.x)),y=Math.max(0,Math.floor(r0.y)),x2=Math.min(IW,Math.ceil(r0.x+r0.w)),y2=Math.min(IH,Math.ceil(r0.y+r0.h));
  if(x2-x<1||y2-y<1)return null;const r={x,y,w:x2-x,h:y2-y};
  const key=o.t+'|'+x+','+y+','+r.w+','+r.h+'|'+(o.s||'m');const hit=CACHE.get(o.id);if(hit&&hit.key===key)return hit;
  let out;
  if(o.t==='pixel'){const blk=Math.max(2,Math.round(SZ.pixel[o.s||'m']*S)),sw=Math.ceil(r.w/blk),sh=Math.ceil(r.h/blk);
    out=document.createElement('canvas');out.width=sw;out.height=sh;const x2c=out.getContext('2d');x2c.imageSmoothingEnabled=true;x2c.imageSmoothingQuality='high';
    x2c.drawImage(IMG,r.x,r.y,r.w,r.h,0,0,sw,sh);
    const full=document.createElement('canvas');full.width=r.w;full.height=r.h;const fc=full.getContext('2d');fc.imageSmoothingEnabled=false;fc.drawImage(out,0,0,r.w,r.h);out=full;
  }else{
    const sigma=SZ.blur[o.s||'m']*S,m=Math.ceil(sigma*3),sx=Math.max(0,r.x-m),sy=Math.max(0,r.y-m),ex=Math.min(IW,r.x+r.w+m),ey=Math.min(IH,r.y+r.h+m);
    const area=(ex-sx)*(ey-sy),f=Math.max(1,Math.sqrt(area/1.2e6),sigma/10);
    const ww=Math.max(1,Math.round((ex-sx)/f)),hh=Math.max(1,Math.round((ey-sy)/f));
    const wk=document.createElement('canvas');wk.width=ww;wk.height=hh;const wc=wk.getContext('2d');wc.imageSmoothingQuality='high';
    if(filterOk()){wc.filter='blur('+(sigma/f)+'px)';wc.drawImage(IMG,sx,sy,ex-sx,ey-sy,0,0,ww,hh);wc.filter='none'}
    else{wc.drawImage(IMG,sx,sy,ex-sx,ey-sy,0,0,ww,hh);const id=wc.getImageData(0,0,ww,hh);gaussBlur(id,sigma/f);wc.putImageData(id,0,0)}
    out=document.createElement('canvas');out.width=r.w;out.height=r.h;const oc=out.getContext('2d');oc.imageSmoothingQuality='high';
    oc.drawImage(wk,(r.x-sx)/f,(r.y-sy)/f,r.w/f,r.h/f,0,0,r.w,r.h);
  }
  const p={key,cv:out,r};CACHE.set(o.id,p);return p;
}

// ———————————— 覆盖层（选中框 / 手柄 / 框选 / 裁剪）————————————
const HR=5;
function handlesOf(o){
  if(o.t==='arrow'||o.t==='line')return[['a',o.a.x,o.a.y],['b',o.b.x,o.b.y]];
  const b=bbox(o),L=b.x,T=b.y,Rr=b.x+b.w,B=b.y+b.h,mx=L+b.w/2,my=T+b.h/2;
  const hs=[['nw',L,T],['ne',Rr,T],['se',Rr,B],['sw',L,B]];
  if(BOXT.has(o.t))hs.push(['n',mx,T],['e',Rr,my],['s',mx,B],['w',L,my]);
  return hs;
}
const HCUR={nw:'nwse-resize',se:'nwse-resize',ne:'nesw-resize',sw:'nesw-resize',n:'ns-resize',s:'ns-resize',e:'ew-resize',w:'ew-resize',a:'move',b:'move'};
function drawHandle(x,y){const c=ctx;c.save();c.shadowColor='rgba(0,0,0,.35)';c.shadowBlur=3;c.shadowOffsetY=.5;c.fillStyle='#FFFFFF';
  c.beginPath();c.arc(x,y,HR,0,Math.PI*2);c.fill();c.shadowColor='transparent';c.strokeStyle='#0A84FF';c.lineWidth=1.5;c.stroke();c.restore()}
function sRect(b){const p=toS(b);return{x:p.x,y:p.y,w:b.w*view.z,h:b.h*view.z}}
function drawOverlay(){
  const c=ctx;
  if(mode==='crop'){drawCropUI();return}
  if(hoverId&&!sel.has(hoverId)&&!drag&&tool==='select'){const o=get(hoverId);if(o){const r=sRect(bbox(o));c.strokeStyle='rgba(10,132,255,.55)';c.lineWidth=1;c.strokeRect(r.x-.5,r.y-.5,r.w+1,r.h+1)}}
  const objs=selObjs();
  for(const o of objs){if(o.t==='arrow'||o.t==='line')continue;if(editing&&editing.id===o.id)continue;const r=sRect(bbox(o));
    c.strokeStyle='#0A84FF';c.lineWidth=1;c.strokeRect(Math.round(r.x)-.5,Math.round(r.y)-.5,Math.round(r.w)+1,Math.round(r.h)+1)}
  if(objs.length===1&&!editing&&!(drag&&drag.k==='create'&&drag.o.t!=='arrow'&&drag.o.t!=='line')){for(const [,x,y] of handlesOf(objs[0])){const p=toS({x,y});drawHandle(p.x,p.y)}}
  else if(objs.length>1){let u=null;for(const o of objs){const b=bbox(o);u=u?boxOfPts([{x:u.x,y:u.y},{x:u.x+u.w,y:u.y+u.h},{x:b.x,y:b.y},{x:b.x+b.w,y:b.y+b.h}]):b}
    const r=sRect(u);c.save();c.setLineDash([4,3]);c.strokeStyle='#0A84FF';c.strokeRect(r.x-3.5,r.y-3.5,r.w+7,r.h+7);c.restore()}
  if(drag&&drag.k==='marq'){const r=sRect(norm({x:drag.a.x,y:drag.a.y,w:drag.b.x-drag.a.x,h:drag.b.y-drag.a.y}));
    c.fillStyle='rgba(10,132,255,.10)';c.fillRect(r.x,r.y,r.w,r.h);c.strokeStyle='rgba(10,132,255,.9)';c.lineWidth=1;c.strokeRect(r.x+.5,r.y+.5,r.w-1,r.h-1)}
  drawBars();
}
function drawBars(){
  const now=performance.now();if(now>barsUntil)return;const r=compR(),a=Math.min(1,(barsUntil-now)/300),c=ctx;
  c.fillStyle=`rgba(128,128,128,${0.55*a})`;
  const vh=r.h*view.z;if(vh>stageH+1){const t=(-(view.oy+r.y*view.z))/vh,len=Math.max(30,stageH*stageH/vh);rrPath(c,stageW-8,clamp(t*stageH,2,stageH-len-2),5,len,2.5);c.fill()}
  const vw=r.w*view.z;if(vw>stageW+1){const t=(-(view.ox+r.x*view.z))/vw,len=Math.max(30,stageW*stageW/vw);rrPath(c,clamp(t*stageW,2,stageW-len-2),stageH-8,len,5,2.5);c.fill()}
  setTimeout(render,60);
}
function cropHandles(){const r=cropDraft,L=r.x,T=r.y,Rr=r.x+r.w,B=r.y+r.h,mx=L+r.w/2,my=T+r.h/2;
  return[['nw',L,T],['ne',Rr,T],['se',Rr,B],['sw',L,B],['n',mx,T],['e',Rr,my],['s',mx,B],['w',L,my]]}
function drawCropUI(){
  const c=ctx,r=sRect(cropDraft),img=sRect({x:0,y:0,w:IW,h:IH});
  c.save();c.beginPath();c.rect(img.x,img.y,img.w,img.h);c.rect(r.x,r.y,r.w,r.h);c.fillStyle='rgba(0,0,0,.55)';c.fill('evenodd');
  c.strokeStyle='rgba(255,255,255,.95)';c.lineWidth=1;c.strokeRect(r.x+.5,r.y+.5,r.w-1,r.h-1);
  if(drag&&drag.k&&drag.k.startsWith('crop')){c.strokeStyle='rgba(255,255,255,.4)';c.beginPath();
    for(const f of [1/3,2/3]){c.moveTo(r.x+r.w*f,r.y);c.lineTo(r.x+r.w*f,r.y+r.h);c.moveTo(r.x,r.y+r.h*f);c.lineTo(r.x+r.w,r.y+r.h*f)}c.stroke()}
  c.strokeStyle='#FFFFFF';c.lineWidth=3.5;c.lineCap='round';c.shadowColor='rgba(0,0,0,.4)';c.shadowBlur=3;
  const L=Math.min(18,r.w/3,r.h/3);c.beginPath();
  for(const [sx,sy,dx,dy] of [[r.x,r.y,1,1],[r.x+r.w,r.y,-1,1],[r.x+r.w,r.y+r.h,-1,-1],[r.x,r.y+r.h,1,-1]]){c.moveTo(sx+dx*L,sy);c.lineTo(sx,sy);c.lineTo(sx,sy+dy*L)}
  const E=Math.min(14,r.w/4,r.h/4);c.moveTo(r.x+r.w/2-E,r.y);c.lineTo(r.x+r.w/2+E,r.y);c.moveTo(r.x+r.w/2-E,r.y+r.h);c.lineTo(r.x+r.w/2+E,r.y+r.h);
  c.moveTo(r.x,r.y+r.h/2-E);c.lineTo(r.x,r.y+r.h/2+E);c.moveTo(r.x+r.w,r.y+r.h/2-E);c.lineTo(r.x+r.w,r.y+r.h/2+E);c.stroke();
  c.shadowColor='transparent';
  const label=Math.round(cropDraft.w)+' × '+Math.round(cropDraft.h);c.font=fontOf(11.5,600);const tw=c.measureText(label).width+14;
  let ly=r.y-26;if(ly<4)ly=r.y+8;const lx=clamp(r.x,4,stageW-tw-4);c.fillStyle='rgba(0,0,0,.66)';rrPath(c,lx,ly,tw,20,10);c.fill();
  c.fillStyle='#fff';c.textBaseline='middle';c.textAlign='left';c.fillText(label,lx+7,ly+10.5);c.restore();
}

// ———————————— 命中测试 ————————————
function segDist(p,a,b){const vx=b.x-a.x,vy=b.y-a.y,wx=p.x-a.x,wy=p.y-a.y,c1=vx*wx+vy*wy;if(c1<=0)return Math.hypot(wx,wy);
  const c2=vx*vx+vy*vy;if(c2<=c1)return Math.hypot(p.x-b.x,p.y-b.y);const t=c1/c2;return Math.hypot(p.x-(a.x+t*vx),p.y-(a.y+t*vy))}
function hitOne(o,p,tol){
  switch(o.t){
    case 'arrow':case 'line':return segDist(p,o.a,o.b)<=swOf(o)*(o.t==='arrow'?1.6:0.5)+tol;
    case 'pen':case 'marker':{const w=(o.t==='marker'?SZ.marker[o.s||'m']*S:swOf(o))/2+tol;if(o.pts.length===1)return Math.hypot(p.x-o.pts[0].x,p.y-o.pts[0].y)<=w;
      for(let i=1;i<o.pts.length;i++)if(segDist(p,o.pts[i-1],o.pts[i])<=w)return true;return false}
    case 'rect':case 'ellipse':{const r=norm(o);const inBox=p.x>=r.x-tol&&p.x<=r.x+r.w+tol&&p.y>=r.y-tol&&p.y<=r.y+r.h+tol;if(!inBox)return false;if(o.fill)return true;
      const w=swOf(o)/2+tol;if(o.t==='rect')return p.x<=r.x+w||p.x>=r.x+r.w-w||p.y<=r.y+w||p.y>=r.y+r.h-w;
      const rx=r.w/2,ry=r.h/2,cx=r.x+rx,cy=r.y+ry,d=Math.hypot((p.x-cx)/Math.max(rx,1),(p.y-cy)/Math.max(ry,1));return Math.abs(d-1)*Math.min(rx,ry)<=w||(rx<w*2||ry<w*2)}
    default:{const b=bbox(o);return p.x>=b.x-tol&&p.x<=b.x+b.w+tol&&p.y>=b.y-tol&&p.y<=b.y+b.h+tol}
  }
}
function hitObj(p){const tol=5/view.z;for(let i=doc.objs.length-1;i>=0;i--){const o=doc.objs[i];if(REDACT.has(o.t)||o.t==='spot')continue;if(hitOne(o,p,tol))return o}
  for(let i=doc.objs.length-1;i>=0;i--){const o=doc.objs[i];if(REDACT.has(o.t)||o.t==='spot'){if(hitOne(o,p,tol))return o}}return null}
function hitHandle(sp){const objs=selObjs();if(objs.length!==1)return null;const o=objs[0];
  for(const [id,x,y] of handlesOf(o)){const q=toS({x,y});if(Math.hypot(sp.x-q.x,sp.y-q.y)<=HR+4)return{o,h:id}}return null}
function hitCrop(sp){for(const [id,x,y] of cropHandles()){const q=toS({x,y});if(Math.hypot(sp.x-q.x,sp.y-q.y)<=12)return id}return null}

// ———————————— 指针交互 ————————————
function curFor(){if(spaceDown)return'grab';if(mode==='crop')return'crosshair';if(tool==='select')return'default';if(tool==='text')return'text';return'crosshair'}
function setCursor(c){stage.style.cursor=c||curFor()}
stage.addEventListener('mousedown',e=>{if(e.target!==ted)e.preventDefault()});
stage.addEventListener('contextmenu',e=>{if(e.target!==ted)e.preventDefault()});
stage.addEventListener('pointerdown',onDown);
stage.addEventListener('pointermove',onMove);
stage.addEventListener('pointerup',onUp);
stage.addEventListener('pointercancel',onUp);
function snap45(a,p){const dx=p.x-a.x,dy=p.y-a.y,ang=Math.round(Math.atan2(dy,dx)/(Math.PI/4))*(Math.PI/4),L=Math.hypot(dx,dy);return{x:a.x+Math.cos(ang)*L,y:a.y+Math.sin(ang)*L}}
function boxFrom(a,p,e){let w=p.x-a.x,h=p.y-a.y;if(e.shiftKey){const m=Math.max(Math.abs(w),Math.abs(h));w=Math.sign(w||1)*m;h=Math.sign(h||1)*m}
  if(e.altKey)return{x:a.x-w,y:a.y-h,w:2*w,h:2*h};return{x:a.x,y:a.y,w,h}}
function onDown(e){
  if(!loaded||e.target===ted||$('#modal').style.display==='block')return;
  closePop();
  if(editing){e.preventDefault();endEdit(true);return}
  e.preventDefault();try{stage.setPointerCapture(e.pointerId)}catch(_){}
  const sp=stagePt(e),p=toI(sp),dbl=e.timeStamp-lastDown.t<420&&Math.hypot(sp.x-lastDown.x,sp.y-lastDown.y)<6;
  lastDown={t:dbl?0:e.timeStamp,x:sp.x,y:sp.y};
  if(spaceDown||e.button===1){drag={k:'pan',sx:sp.x,sy:sp.y,ox:view.ox,oy:view.oy};setCursor('grabbing');return}
  if(e.button!==0)return;
  if(mode==='crop'){cropDown(sp,p);return}
  if(dbl){const h=hitObj(p);if(h&&h.t==='text'){sel=new Set([h.id]);beginEdit(h,false);return}}
  const hh=hitHandle(sp);
  if(hh){drag={k:'handle',o:hh.o,h:hh.h,orig:clone(hh.o),start:p,before:snap()};return}
  const hit=hitObj(p);
  if(tool==='select'){
    if(hit){if(e.shiftKey){sel.has(hit.id)?sel.delete(hit.id):sel.add(hit.id)}else if(!sel.has(hit.id))sel=new Set([hit.id]);if(sel.size)startMove(p)}
    else{if(!e.shiftKey)sel.clear();drag={k:'marq',a:p,b:p,base:new Set(sel)}}
    syncInspector();render();return;
  }
  if(hit&&sel.has(hit.id)){startMove(p);return}
  if(tool==='text'){if(hit&&hit.t==='text'){sel=new Set([hit.id]);beginEdit(hit,false);return}createText(p);return}
  const before=snap();
  if(tool==='num'){const o=addObj({t:'num',x:p.x,y:p.y,n:doc.num,c:DEF.color,s:DEF.size.num,k:1});doc.num++;sel=new Set([o.id]);
    drag={k:'move',start:p,orig:new Map([[o.id,clone(o)]]),before};syncInspector();render();return}
  let o;
  if(tool==='arrow'||tool==='line')o={t:tool,a:{...p},b:{...p},c:DEF.color,s:DEF.size.stroke};
  else if(tool==='pen')o={t:'pen',pts:[{...p}],c:DEF.color,s:DEF.size.stroke};
  else if(tool==='marker')o={t:'marker',pts:[{...p}],c:DEF.marker,s:DEF.size.marker};
  else if(tool==='rect')o={t:'rect',x:p.x,y:p.y,w:0,h:0,c:DEF.color,s:DEF.size.stroke,fill:DEF.rectFill,round:DEF.rectRound};
  else if(tool==='ellipse')o={t:'ellipse',x:p.x,y:p.y,w:0,h:0,c:DEF.color,s:DEF.size.stroke,fill:DEF.ellFill};
  else if(tool==='blur'||tool==='pixel')o={t:tool,x:p.x,y:p.y,w:0,h:0,s:DEF.size[tool]};
  else if(tool==='spot')o={t:'spot',x:p.x,y:p.y,w:0,h:0,shape:DEF.spotShape};
  if(!o)return;
  addObj(o);sel=new Set([o.id]);drag={k:'create',o,a:{...p},before,last:{...p}};syncInspector();render();
}
function startMove(p){drag={k:'move',start:p,orig:new Map(selObjs().map(o=>[o.id,clone(o)])),before:snap()}}
function onMove(e){
  const sp=stagePt(e),p=toI(sp);
  if(!drag){hover(sp,p);return}
  switch(drag.k){
    case 'pan':view.ox=drag.ox+(sp.x-drag.sx);view.oy=drag.oy+(sp.y-drag.sy);view.fit=false;clampPan();barsUntil=performance.now()+900;break;
    case 'move':{let dx=p.x-drag.start.x,dy=p.y-drag.start.y;if(e.shiftKey){if(Math.abs(dx)>Math.abs(dy))dy=0;else dx=0}
      for(const [id,orig] of drag.orig){const o=get(id);if(!o)continue;Object.assign(o,clone(orig));translate(o,dx,dy)}break}
    case 'handle':applyHandle(drag,p,e);break;
    case 'create':{const o=drag.o;
      if(o.t==='arrow'||o.t==='line')o.b=e.shiftKey?snap45(o.a,p):{...p};
      else if(o.pts){const evs=e.getCoalescedEvents?e.getCoalescedEvents():[e];for(const ev of evs){const q=toI(stagePt(ev)),l=o.pts[o.pts.length-1];
        if(Math.hypot(q.x-l.x,q.y-l.y)*view.z<1.2)continue;o.pts.push({x:l.x+(q.x-l.x)*0.6,y:l.y+(q.y-l.y)*0.6})}}
      else Object.assign(o,boxFrom(drag.a,p,e));break}
    case 'marq':{drag.b=p;const r=norm({x:drag.a.x,y:drag.a.y,w:p.x-drag.a.x,h:p.y-drag.a.y});sel=new Set(drag.base);
      for(const o of doc.objs)if(isect(bbox(o),{x:r.x,y:r.y,w:Math.max(r.w,.01),h:Math.max(r.h,.01)}))sel.add(o.id);break}
    case 'cropNew':cropDraft=normInt(boxFrom(drag.a,clampImg(p),e));break;
    case 'cropMove':{const o=drag.orig;cropDraft={x:clamp(Math.round(o.x+p.x-drag.start.x),0,IW-o.w),y:clamp(Math.round(o.y+p.y-drag.start.y),0,IH-o.h),w:o.w,h:o.h};break}
    case 'cropH':cropDraft=resizeBox(drag.orig,drag.h,clampImg(p),e.shiftKey,8,true);break;
  }
  render();
}
function onUp(e){
  if(!drag)return;const d=drag;drag=null;try{stage.releasePointerCapture(e.pointerId)}catch(_){}
  if(d.k==='create'){const o=d.o;let keep=true;
    if(o.t==='arrow'||o.t==='line')keep=Math.hypot(o.b.x-o.a.x,o.b.y-o.a.y)*view.z>=4;
    else if(o.pts){if(o.pts.length===1)o.pts.push({x:o.pts[0].x+0.01,y:o.pts[0].y});else{const l=toI(stagePt(e));o.pts.push(l)}}
    else{Object.assign(o,norm(o));keep=o.w*view.z>=3&&o.h*view.z>=3}
    if(!keep){removeObj(o.id);sel.delete(o.id)}
  }
  if(d.k==='handle'&&BOXT.has(d.o.t))Object.assign(d.o,norm(d.o));
  if(d.k==='cropNew'&&(cropDraft.w<4||cropDraft.h<4))cropDraft=d.prev;
  if(d.before!=null)pushHist(d.before);
  syncInspector();setCursor();render();
}
function hover(sp,p){
  if(!loaded)return;
  if(mode==='crop'){const h=hitCrop(sp);setCursor(h?HCUR[h]:(inRect(p,cropDraft)?'move':'crosshair'));return}
  const hh=hitHandle(sp);if(hh){setCursor(HCUR[hh.h]);if(hoverId){hoverId=null;render()}return}
  const o=hitObj(p),id=o?o.id:null;
  if(id!==hoverId){hoverId=id;render()}
  setCursor(o&&(tool==='select'||sel.has(o.id))?'move':(o&&o.t==='text'&&tool==='text'?'text':null));
}
function inRect(p,r){return p.x>=r.x&&p.x<=r.x+r.w&&p.y>=r.y&&p.y<=r.y+r.h}
function clampImg(p){return{x:clamp(p.x,0,IW),y:clamp(p.y,0,IH)}}
function normInt(r){const n=norm(r);const x=Math.round(n.x),y=Math.round(n.y);return{x,y,w:Math.round(n.x+n.w)-x,h:Math.round(n.y+n.h)-y}}
function resizeBox(o,h,p,keep,min,ints){
  let L=o.x,T=o.y,Rr=o.x+o.w,B=o.y+o.h;
  if(h.includes('w'))L=p.x;if(h.includes('e'))Rr=p.x;if(h.includes('n'))T=p.y;if(h.includes('s'))B=p.y;
  if(keep&&h.length===2&&o.w&&o.h){const ar=o.w/o.h,w=Rr-L,hh=B-T;if(Math.abs(w)/ar>Math.abs(hh)){const nh=Math.sign(hh||1)*Math.abs(w)/ar;if(h.includes('n'))T=B-nh;else B=T+nh}
    else{const nw=Math.sign(w||1)*Math.abs(hh)*ar;if(h.includes('w'))L=Rr-nw;else Rr=L+nw}}
  let r={x:L,y:T,w:Rr-L,h:B-T};
  if(ints){r=normInt(r);r.x=clamp(r.x,0,IW-min);r.y=clamp(r.y,0,IH-min);r.w=clamp(r.w,min,IW-r.x);r.h=clamp(r.h,min,IH-r.y)}
  return r;
}
function applyHandle(d,p,e){
  const o=d.o,g=d.orig;
  if(o.t==='arrow'||o.t==='line'){const other=d.h==='a'?o.b:o.a;o[d.h]=e.shiftKey?snap45(other,p):{...p};return}
  if(BOXT.has(o.t)){Object.assign(o,resizeBox(norm(g),d.h,p,e.shiftKey,0,false));return}
  const b0=bbox(g),fx=d.h.includes('w')?b0.x+b0.w:b0.x,fy=d.h.includes('n')?b0.y+b0.h:b0.y;
  let nw=Math.abs(p.x-fx),nh=Math.abs(p.y-fy);
  if(o.t==='text'||o.t==='num'){const f=Math.max(nw/Math.max(b0.w,1),nh/Math.max(b0.h,1));const k=clamp((g.k||1)*f,0.25,10);o.k=k;
    const b1=bbox(Object.assign({},g,{k}));const nx=d.h.includes('w')?fx-b1.w:fx,ny=d.h.includes('n')?fy-b1.h:fy;
    if(o.t==='text'){o.x=nx;o.y=ny}else{const r=numR(o);o.x=nx+r;o.y=ny+r}return}
  if(o.pts){if(e.shiftKey){const f=Math.max(nw/Math.max(b0.w,1),nh/Math.max(b0.h,1));nw=b0.w*f;nh=b0.h*f}
    const sx=nw/Math.max(b0.w,1),sy=nh/Math.max(b0.h,1),ox=d.h.includes('w')?fx-nw:fx,oy=d.h.includes('n')?fy-nh:fy;
    o.pts=g.pts.map(q=>({x:ox+(q.x-b0.x)*sx,y:oy+(q.y-b0.y)*sy}))}
}
stage.addEventListener('wheel',e=>{
  e.preventDefault();if(!loaded)return;
  if(e.ctrlKey||e.metaKey){const sp=stagePt(e);zoomTo(view.z*Math.exp(-clamp(e.deltaY,-40,40)*0.012),sp.x,sp.y);return}
  let dx=e.deltaX,dy=e.deltaY;if(e.deltaMode===1){dx*=16;dy*=16}if(e.shiftKey&&!dx){dx=dy;dy=0}
  view.ox-=dx;view.oy-=dy;view.fit=false;clampPan();barsUntil=performance.now()+900;render();
},{passive:false});

// ———————————— 裁剪 ————————————
function enterCrop(){if(editing)endEdit(true);mode='crop';sel.clear();cropDraft={...cropR()};fitView();syncAll();render()}
function applyCrop(){if(mode!=='crop')return;const before=snap(),c=cropDraft;mode=null;
  doc.crop=(c.x<=0&&c.y<=0&&c.w>=IW&&c.h>=IH)?null:{...c};tool=prevTool==='crop'?'select':prevTool;pushHist(before);fitView();syncAll();render()}
function cancelCrop(){if(mode!=='crop')return;mode=null;cropDraft=null;tool=prevTool==='crop'?'select':prevTool;fitView();syncAll();render()}
function cropDown(sp,p){const h=hitCrop(sp);
  if(h){drag={k:'cropH',h,orig:{...cropDraft}};return}
  if(inRect(p,cropDraft)){drag={k:'cropMove',start:p,orig:{...cropDraft}};return}
  drag={k:'cropNew',a:clampImg(p),prev:{...cropDraft}};cropDraft={...drag.a,w:0,h:0};render()}

// ———————————— 文字编辑（textarea 浮层；支持多行与中文输入法组字）————————————
function createText(p){const before=snap(),fs=SZ.text[DEF.size.text]*S;
  const o=addObj({t:'text',x:p.x-fs*0.3,y:p.y-fs*0.75,text:'',c:DEF.color,s:DEF.size.text,st:DEF.textSt,k:1});sel=new Set([o.id]);beginEdit(o,true,before)}
function beginEdit(o,isNew,before){
  editing={id:o.id,isNew,before:before||snap()};ted.value=o.text||'';ted.style.display='block';placeEditor();syncInspector();render();
  // WKWebView 坑：mousedown 默认动作会把焦点抢回 body。这里已 preventDefault，再延后一拍聚焦双保险
  setTimeout(()=>{if(!editing||editing.id!==o.id)return;ted.focus();const n=ted.value.length;try{ted.setSelectionRange(n,n)}catch(_){}},0);
}
function placeEditor(){
  const o=editing&&get(editing.id);if(!o){ted.style.display='none';return}
  const L=textLayout(o,ted.value),z=view.z,p=toS({x:o.x,y:o.y}),st=o.st||'plain';
  Object.assign(ted.style,{left:p.x+'px',top:p.y+'px',width:(L.w*z+4)+'px',height:(L.h*z+1)+'px',font:fontOf(L.fs*z),lineHeight:(L.lh*z)+'px',
    padding:(L.padY*z)+'px '+(L.padX*z)+'px',borderRadius:(st==='label'?L.fs*0.3*z:2)+'px',caretColor:st==='label'?onColor(o.c):o.c,
    color:st==='label'?onColor(o.c):o.c,background:st==='label'?o.c:'transparent',
    textShadow:st==='plain'?(lum(o.c)<0.25?'0 0 4px rgba(255,255,255,.7)':'0 1px 3px rgba(0,0,0,.5)'):'none',
    webkitTextStroke:st==='outline'?(L.fs*z*0.2)+'px '+(lum(o.c)>0.42?'#1C1C1E':'#FFFFFF'):'0',paintOrder:'stroke fill'});
}
ted.addEventListener('input',()=>{const o=editing&&get(editing.id);if(o)o.text=ted.value;placeEditor()});
ted.addEventListener('keydown',e=>{
  e.stopPropagation();
  if(e.isComposing||e.keyCode===229)return; // 输入法组字中：键交给输入法
  if(e.key==='Escape'||(e.key==='Enter'&&(e.metaKey||e.ctrlKey))){e.preventDefault();endEdit(true)}
});
ted.addEventListener('keyup',e=>e.stopPropagation());
ted.addEventListener('blur',()=>{setTimeout(()=>{if(editing&&document.hasFocus()&&document.activeElement!==ted)endEdit(true)},0)});
window.addEventListener('focus',()=>{if(editing)setTimeout(()=>ted.focus(),0)});
function endEdit(commit){
  if(!editing)return;const ed=editing;editing=null;const o=get(ed.id);ted.style.display='none';
  if(document.activeElement===ted)ted.blur();
  if(o){const t=commit?(ted.value||'').replace(/\s+$/,''):o.text;if(!t){removeObj(o.id);sel.delete(o.id)}else o.text=t}
  pushHist(ed.before);syncInspector();render();
}

// ———————————— 编辑动作 ————————————
function deleteSel(){if(!sel.size)return;const before=snap();for(const id of sel)removeObj(id);sel.clear();pushHist(before);syncInspector();render()}
function duplicateSel(){if(!sel.size)return;const before=snap(),d=12*S,nw=[];
  for(const o of selObjs()){const c=clone(o);delete c.id;translate(c,d,d);nw.push(addObj(c).id)}sel=new Set(nw);pushHist(before);syncInspector();render()}
function selectAll(){sel=new Set(doc.objs.map(o=>o.id));if(tool!=='select')setTool('select',true);syncInspector();render()}
let nudge=null;
function nudgeSel(dx,dy){if(!sel.size)return;if(!nudge)nudge={before:snap()};clearTimeout(nudge.t);for(const o of selObjs())translate(o,dx,dy);
  nudge.t=setTimeout(()=>{const n=nudge;nudge=null;pushHist(n.before)},600);render()}
function escape(){
  if(mode==='crop'){cancelCrop();return}
  if(drag){const d=drag;drag=null;if(d.before!=null){restore(d.before)}return}
  if(sel.size){sel.clear();syncInspector();render();return}
  if(tool!=='select')setTool('select');
}
function setTool(id,keepSel){
  if(editing)endEdit(true);
  if(mode==='crop'&&id!=='crop')applyCrop();
  if(id==='crop'){if(mode!=='crop'){prevTool=tool;tool='crop';enterCrop()}return}
  tool=id;if(id!=='select'&&!keepSel){sel.clear()}LS.set('tool',tool);setCursor();syncAll();render();
}
function resetNumbers(){const before=snap();doc.num=1;pushHist(before);syncInspector()}

// ———————————— 样式 ————————————
function ctxInfo(){
  if(mode==='crop')return{kind:'crop'};
  const objs=editing?[get(editing.id)].filter(Boolean):selObjs();
  if(objs.length)return{kind:'sel',objs,types:new Set(objs.map(o=>o.t))};
  return{kind:'tool',types:new Set([tool]),objs:[]};
}
function applyStyle(k,v,noHist,live){
  const I=ctxInfo(),before=snap();
  for(const o of I.objs){
    if(k==='c'&&COLOR_T.has(o.t))o.c=v;
    else if(k==='s'&&SZCAT[o.t]){o.s=v;CACHE.delete(o.id)}
    else if(k==='fill'&&(o.t==='rect'||o.t==='ellipse'))o.fill=v;
    else if(k==='round'&&o.t==='rect')o.round=v;
    else if(k==='st'&&o.t==='text')o.st=v;
    else if(k==='shape'&&o.t==='spot')o.shape=v;
  }
  for(const t of I.types){
    if(k==='c'){if(t==='marker')DEF.marker=v;else if(COLOR_T.has(t))DEF.color=v}
    else if(k==='s'&&SZCAT[t])DEF.size[SZCAT[t]]=v;
    else if(k==='fill'){if(t==='rect')DEF.rectFill=v;if(t==='ellipse')DEF.ellFill=v}
    else if(k==='round'&&t==='rect')DEF.rectRound=v;
    else if(k==='st'&&t==='text')DEF.textSt=v;
    else if(k==='shape'&&t==='spot')DEF.spotShape=v;
  }
  LS.set('def',DEF);
  if(!noHist&&!editing)pushHist(before);
  if(editing)placeEditor();
  if(live){const cc=$('.cc');if(cc){cc.classList.add('on');cc.style.setProperty('--cc',v);$$('#insp .sw').forEach(b=>b.classList.remove('on'))}}
  else syncInspector();
  render();
}
function seg(k,items,cur){return `<div class="seg" data-k="${k}">`+items.map(([v,html,tip])=>`<button class="${String(v)===String(cur)?'on':''}" data-v="${v}" data-tip="${tip}">${html}</button>`).join('')+'</div>'}
function sizeSeg(cat,cur){const dots={s:5,m:8,l:12};
  return `<span class="il">${SZLAB[cat]}</span>`+seg('s',['s','m','l'].map(v=>[v,cat==='text'?`<span style="font-weight:650;font-size:${{s:10,m:12.5,l:15}[v]}px">A</span>`:`<span class="dot" style="width:${dots[v]}px;height:${dots[v]}px"></span>`,{s:'小',m:'中',l:'大'}[v]]),cur)}
function syncInspector(){
  const I=ctxInfo();let h='';
  if(I.kind==='crop'){
    h=`<div class="ig"><span class="il">裁剪</span><b style="font-weight:600;font-variant-numeric:tabular-nums">${Math.round(cropDraft.w)} × ${Math.round(cropDraft.h)}</b><span class="il">px</span></div>`+
      `<span class="hint">拖动边角调整，⇧ 保持比例</span><div class="ifill"></div>`+
      `<button class="tbtn" data-act="cropReset">还原</button><button class="tbtn" data-act="cropCancel" data-tip="Esc">取消</button><button class="tbtn pri" data-act="cropApply" data-tip="⏎">应用</button>`;
    insp.innerHTML=h;return;
  }
  const o0=I.objs[0],types=I.types,hasColor=[...types].some(t=>COLOR_T.has(t));
  if(hasColor){const cur=o0&&COLOR_T.has(o0.t)?o0.c:(types.has('marker')?DEF.marker:DEF.color);const custom=!COLORS.includes(String(cur).toUpperCase());
    h+='<div class="ig" data-k="c">'+COLORS.map(c=>`<button class="sw${String(cur).toUpperCase()===c?' on':''}" data-v="${c}" data-tip="${CNAME[c]}"><i style="background:${c}"></i></button>`).join('')+
      `<label class="cc${custom?' on':''}" data-tip="自定义颜色" style="--cc:${custom?cur:'var(--insp)'}"><input type="color" id="ccIn" value="${/^#[0-9a-f]{6}$/i.test(cur)?cur:'#ff3b30'}"></label></div>`}
  const cats=new Set([...types].map(t=>SZCAT[t]).filter(Boolean));
  if(cats.size){const cat=[...cats][0],cur=o0&&SZCAT[o0.t]?o0.s:DEF.size[cat];if(h)h+='<span class="isep"></span>';h+='<div class="ig">'+sizeSeg(cats.size===1?cat:'stroke',cur)+'</div>'}
  const only=types.size===1?[...types][0]:null;
  if(only==='rect'){const f=o0?o0.fill:DEF.rectFill,r=o0?o0.round:DEF.rectRound;
    h+='<span class="isep"></span><div class="ig">'+seg('fill',[['false','描边','描边'],['true','填充','填充']],f)+seg('round',[['false',IC.sharpc,'直角'],['true',IC.roundc,'圆角']],r)+'</div>'}
  else if(only==='ellipse'){const f=o0?o0.fill:DEF.ellFill;h+='<span class="isep"></span><div class="ig">'+seg('fill',[['false','描边','描边'],['true','填充','填充']],f)+'</div>'}
  else if(only==='text'){const st=o0?o0.st:DEF.textSt;
    h+='<span class="isep"></span><div class="ig"><span class="il">样式</span>'+seg('st',[['plain','<span class="ts p">Aa</span>','纯文字'],['label','<span class="ts l">Aa</span>','标签'],['outline','<span class="ts o">Aa</span>','描边']],st)+'</div>'}
  else if(only==='spot'){const sh=o0?o0.shape:DEF.spotShape;h+='<div class="ig"><span class="il">形状</span>'+seg('shape',[['rect','矩形','矩形'],['ellipse','椭圆','椭圆']],sh)+'</div><span class="hint">区域外压暗，可放多个</span>'}
  else if(only==='num'&&I.kind==='tool'){h+=`<span class="isep"></span><div class="ig"><span class="il">下一个</span><b style="font-weight:600">${doc.num}</b><button class="tbtn" data-act="numReset">从 1 开始</button></div>`}
  else if(only==='select'){h+='<span class="hint">点选或框选对象 · 按住空格拖动画布</span>'}
  h+='<div class="ifill"></div>';
  if(I.kind==='sel'&&!editing)h+=`<button class="ib2" data-act="dup" data-tip="复制一份" data-key="⌘D">${IC.dup}</button><button class="ib2" data-act="del" data-tip="删除" data-key="⌫">${IC.trash}</button><span class="isep"></span>`;
  h+=`<div class="ig" style="gap:2px"><button class="ib2" data-act="zout" data-tip="缩小" data-key="⌘−">${IC.minus}</button><button class="zoomv" id="zoomv" data-act="zfit" data-tip="适合窗口" data-key="⌘0"></button><button class="ib2" data-act="zin" data-tip="放大" data-key="⌘+">${IC.plus}</button></div>`;
  insp.innerHTML=h;syncZoom();
  const cc=$('#ccIn');if(cc){let b0=null;cc.addEventListener('input',()=>{if(b0==null)b0=snap();applyStyle('c',cc.value,true,true)});
    cc.addEventListener('change',()=>{if(b0!=null&&!editing)pushHist(b0);b0=null;syncInspector()})}
}
insp.addEventListener('mousedown',e=>{if(!e.target.closest('input'))e.preventDefault()});
insp.addEventListener('click',e=>{
  const b=e.target.closest('button');if(!b)return;const a=b.dataset.act;
  if(a){({cropReset:()=>{cropDraft={x:0,y:0,w:IW,h:IH};syncInspector();render()},cropCancel:cancelCrop,cropApply:applyCrop,numReset:resetNumbers,
    dup:duplicateSel,del:deleteSel,zin:()=>zoomStep(1),zout:()=>zoomStep(-1),zfit:()=>{fitView();render()}})[a]?.();return}
  const k=b.closest('[data-k]')?.dataset.k;if(!k)return;let v=b.dataset.v;if(v==='true')v=true;else if(v==='false')v=false;applyStyle(k,v);
});

// ———————————— 工具条 ————————————
function buildToolbar(){
  $('#tools').innerHTML=TOOLS.map(t=>t?`<button class="tb" data-tool="${t[0]}" data-tip="${t[2]}" data-key="${t[1]}">${IC[t[0]]}</button>`:'<span class="gsep"></span>').join('');
  $('#bUndo').innerHTML=IC.undo;$('#bRedo').innerHTML=IC.redo;$('#bBg').innerHTML=IC.bg;$('#bMore').innerHTML=IC.more;$('#bCopy').insertAdjacentHTML('afterbegin',IC.copy);
}
function syncTools(){$$('#tools .tb').forEach(b=>b.classList.toggle('on',b.dataset.tool===(mode==='crop'?'crop':tool)));$('#bBg').classList.toggle('on',document.body.classList.contains('bgp'))}
function syncAll(){syncTools();syncInspector();syncUndo();syncBg()}
$('#bar').addEventListener('mousedown',e=>e.preventDefault());
$('#tools').addEventListener('click',e=>{const b=e.target.closest('[data-tool]');if(b)setTool(b.dataset.tool)});
$('#bUndo').onclick=undo;$('#bRedo').onclick=redo;
$('#bCopy').onclick=()=>act('copy');$('#bDone').onclick=()=>act('done');
$('#bBg').onclick=()=>toggleBgPanel();
$('#bMore').onclick=e=>{e.stopPropagation();const p=$('#pop');if(p.style.display==='block'){closePop();return}
  p.innerHTML=`<button data-a="save"><span>存入图库</span><kbd>⌘S</kbd></button><button data-a="saveas"><span>存为文件…</span><kbd>⇧⌘S</kbd></button>`+
    `<button data-a="pin"><span>钉到屏幕</span><kbd></kbd></button><hr><button data-a="close"><span>关闭</span><kbd>⌘W</kbd></button>`;
  const r=$('#bMore').getBoundingClientRect();p.style.display='block';p.style.top=(r.bottom+6)+'px';p.style.left=Math.max(8,Math.min(r.right-p.offsetWidth,window.innerWidth-p.offsetWidth-8))+'px';reportChrome()};
$('#pop').addEventListener('mousedown',e=>e.preventDefault());
$('#pop').addEventListener('click',e=>{const b=e.target.closest('[data-a]');if(!b)return;closePop();const a=b.dataset.a;if(a==='close')requestClose();else act(a)});
function closePop(){const p=$('#pop');if(p.style.display==='block'){p.style.display='none';reportChrome()}}
document.addEventListener('mousedown',e=>{if(!e.target.closest('#pop')&&!e.target.closest('#bMore'))closePop()},true);
// 自绘提示（带快捷键）
let tipT=null;
document.addEventListener('mouseover',e=>{const el=e.target.closest('[data-tip]');clearTimeout(tipT);const tip=$('#tip');
  if(!el||drag){tip.style.display='none';return}
  tipT=setTimeout(()=>{tip.innerHTML=esc(el.dataset.tip)+(el.dataset.key?`<kbd>${esc(el.dataset.key)}</kbd>`:'');tip.style.display='block';
    const r=el.getBoundingClientRect();let x=r.left+r.width/2-tip.offsetWidth/2;x=clamp(x,6,window.innerWidth-tip.offsetWidth-6);
    let y=r.bottom+7;if(y+tip.offsetHeight>window.innerHeight-4)y=r.top-tip.offsetHeight-7;tip.style.left=x+'px';tip.style.top=y+'px'},550)});
document.addEventListener('mouseout',e=>{if(e.target.closest('[data-tip]')){clearTimeout(tipT);$('#tip').style.display='none'}});
document.addEventListener('mousedown',()=>{clearTimeout(tipT);$('#tip').style.display='none'},true);
function reportChrome(){const rs=$$('#bar button,#pop').filter(el=>el.offsetParent!==null||el.id==='pop'&&el.style.display==='block').map(el=>{const r=el.getBoundingClientRect();return[r.left,r.top,r.width,r.height]});
  post({type:'chrome',tb:$('#bar').offsetHeight,noDrag:rs})}

// ———————————— 背景 ————————————
function buildBgGrid(){
  $('#bgGrid').innerHTML=BGS.map(b=>`<div><button class="bgs" data-bg="${b.id}" style="background:${bgCss(b)}" data-tip="${b.name}"></button><div class="blab">${b.name}</div></div>`).join('')+
    `<div><button class="bgs none" data-bg="none" data-tip="透明"></button><div class="blab">透明</div></div>`+
    `<div><label class="bgs solid" data-bg="solid" data-tip="纯色" style="display:block"><input type="color" id="bgSolid"></label><div class="blab">纯色</div></div>`;
}
function syncBg(){
  const bg=doc.bg;document.body.classList.toggle('bgoff',!bg.on);$('#bgOn').checked=bg.on;$('#bgShadow').checked=bg.shadow;
  $('#bgPad').value=bg.pad;$('#padV').textContent=bg.pad+' pt';$('#bgRad').value=bg.radius;$('#radV').textContent=bg.radius+' pt';
  $$('#bgGrid .bgs').forEach(el=>el.classList.toggle('on',el.dataset.bg===bg.preset));
  const so=$('#bgGrid .solid');if(so){so.style.background=bg.solid;$('#bgSolid').value=bg.solid}
  LS.set('bg',{pad:bg.pad,preset:bg.preset,solid:bg.solid,radius:bg.radius,shadow:bg.shadow});
}
function toggleBgPanel(force){
  const open=force!=null?force:!document.body.classList.contains('bgp');document.body.classList.toggle('bgp',open);
  if(open&&!doc.bg.on&&!toggleBgPanel.seen){setBg({on:true})}toggleBgPanel.seen=true;
  measure();if(view.fit)fitView();else clampPan();syncTools();render();setTimeout(reportChrome,0);
}
function setBg(patch,noHist){const before=snap();Object.assign(doc.bg,patch);if(!noHist)pushHist(before);syncBg();if(view.fit)fitView();else clampPan();render()}
$('#bgp').addEventListener('mousedown',e=>{if(!e.target.closest('input'))e.preventDefault()});
$('#bgGrid').addEventListener('click',e=>{const b=e.target.closest('[data-bg]');if(!b||(doc.bg.preset===b.dataset.bg&&doc.bg.on))return;setBg({preset:b.dataset.bg,on:true})});
$('#bgOn').addEventListener('change',e=>setBg({on:e.target.checked}));
$('#bgShadow').addEventListener('change',e=>setBg({shadow:e.target.checked,on:true}));
for(const [id,key] of [['bgPad','pad'],['bgRad','radius']]){const el=$('#'+id);let b0=null;
  el.addEventListener('input',()=>{if(b0==null)b0=snap();setBg({[key]:+el.value,on:true},true)});
  el.addEventListener('change',()=>{if(b0!=null)pushHist(b0);b0=null})}
let bgS0=null;
document.addEventListener('input',e=>{if(e.target.id==='bgSolid'){if(bgS0==null)bgS0=snap();setBg({preset:'solid',solid:e.target.value,on:true},true)}});
document.addEventListener('change',e=>{if(e.target.id==='bgSolid'){if(bgS0!=null)pushHist(bgS0);bgS0=null}});

// ———————————— 导出 / 保存 ————————————
async function exportBlob(){
  const c=cropR(),p=padPx(),W=c.w+2*p,H=c.h+2*p;
  if(W*H>268435456)throw new Error('toolarge');
  const out=document.createElement('canvas');out.width=W;out.height=H;const x=out.getContext('2d');if(!x)throw new Error('toolarge');
  x.imageSmoothingQuality='high';x.translate(p-c.x,p-c.y);
  const sv=editing;drawComposition({ctx:x,k:1,view:false},{x:c.x-p,y:c.y-p,w:W,h:H});
  const blob=await new Promise(res=>{try{out.toBlob(res,'image/png')}catch(e){res(null)}});
  out.width=out.height=0;if(!blob)throw new Error('toolarge');return blob;
}
const DONE_MSG={copy:'已复制',save:'已存入图库',pin:'已钉到屏幕'};
async function act(action){
  if(busy||!loaded)return;if(editing)endEdit(true);if(mode==='crop')applyCrop();closePop();
  busy=true;const slow=setTimeout(()=>toast('正在导出…'),400);
  try{
    const blob=await exportBlob();
    const q=new URLSearchParams({action,eid:EID,scale:String(S),name:BOOT.name||''});
    const r=await fetch('/api/annotate-save?'+q.toString(),{method:'POST',headers:{'Content-Type':'image/png'},body:blob});
    let j={};try{j=await r.json()}catch(_){}
    if(!r.ok||!j.ok)throw new Error(j.err||('HTTP '+r.status));
    clearTimeout(slow);if(DONE_MSG[action])toast(DONE_MSG[action]);else hideToast();
    if(action!=='saveas')setDirty(false);
  }catch(err){clearTimeout(slow);
    toast(String(err&&err.message)==='toolarge'?`图片太大，无法导出（${cropR().w} × ${cropR().h} px）`:'没能完成：'+(err&&err.message||err),true)}
  finally{busy=false}
}
let toastT=null;
function toast(msg,err){const t=$('#toast');t.textContent=msg;t.classList.toggle('err',!!err);t.classList.add('show');clearTimeout(toastT);toastT=setTimeout(hideToast,err?3200:1500)}
function hideToast(){$('#toast').classList.remove('show')}

// ———————————— 关闭 ————————————
function requestClose(){if(editing)endEdit(true);if(dirty){openModal();return}doClose()}
function doClose(){setDirty(false);if(!post({type:'close'}))fetch('/api/editor-close',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({eid:EID})}).catch(()=>{})}
function openModal(){$('#modal').style.display='block'}
function closeModal(){$('#modal').style.display='none'}
$('#mCancel').onclick=closeModal;$('#mDiscard').onclick=()=>{closeModal();doClose()};
$('#mSave').onclick=async()=>{closeModal();await act('save');if(!dirty)doClose()};

// ———————————— 键盘 ————————————
window.addEventListener('keydown',e=>{
  if($('#modal').style.display==='block'){if(e.key==='Escape'){closeModal();e.preventDefault()}else if(e.key==='Enter'){$('#mSave').click();e.preventDefault()}return}
  if(editing)return;
  const t=e.target;if(t&&((t.tagName==='INPUT'&&!['range','checkbox'].includes(t.type))||t.tagName==='TEXTAREA'))return;
  const mod=e.metaKey||e.ctrlKey,k=(e.key||'').toLowerCase(),code=e.code||'';
  if(mod){
    if(k==='z'||code==='KeyZ'){e.shiftKey?redo():undo()}
    else if(k==='c'||code==='KeyC'){if(e.shiftKey||e.altKey)return;act('copy')}
    else if(k==='s'||code==='KeyS'){act(e.shiftKey?'saveas':'save')}
    else if(k==='d'||code==='KeyD'){duplicateSel()}
    else if(k==='w'||code==='KeyW'){requestClose()}
    else if(k==='a'||code==='KeyA'){selectAll()}
    else if(k==='='||k==='+'||code==='Equal'){zoomStep(1)}
    else if(k==='-'||k==='_'||code==='Minus'){zoomStep(-1)}
    else if(k==='0'||code==='Digit0'){fitView();render()}
    else if(k==='1'||code==='Digit1'){zoomTo(1/S)}
    else if(k==='enter'){act('done')}
    else return;
    e.preventDefault();return;
  }
  if(e.key===' '){if(!e.repeat&&!drag){spaceDown=true;setCursor('grab')}e.preventDefault();return}
  if(e.key==='Escape'){closePop();escape();e.preventDefault();return}
  if(e.key==='Enter'){if(mode==='crop')applyCrop();else act('done');e.preventDefault();return}
  if(e.key==='Backspace'||e.key==='Delete'){deleteSel();e.preventDefault();return}
  const arrows={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]};
  if(arrows[e.key]&&sel.size){const s=(e.shiftKey?10:1)*S;nudgeSel(arrows[e.key][0]*s,arrows[e.key][1]*s);e.preventDefault();return}
  if(e.altKey||e.shiftKey)return;
  const id=KEYMAP[k]||KEYMAP[(code.startsWith('Key')?code.slice(3):'').toLowerCase()];
  if(id){setTool(id);e.preventDefault()}
});
window.addEventListener('keyup',e=>{if(e.key===' '){spaceDown=false;if(!drag)setCursor()}});
window.addEventListener('blur',()=>{spaceDown=false});

// ———————————— 原生桥（editor.py 调） ————————————
const chrome={tb:0,lights:0,fs:false};
function applyChrome(){const s=document.documentElement.style;if(chrome.tb)s.setProperty('--tb',chrome.tb+'px');
  s.setProperty('--lights',chrome.fs?'14px':(chrome.lights?chrome.lights+'px':''));if(!chrome.fs&&!chrome.lights)s.removeProperty('--lights');
  measure();if(view.fit)fitView();else clampPan();render();setTimeout(reportChrome,0)}
window.SB={
  pinch(m,x,y){const r=stage.getBoundingClientRect();zoomTo(view.z*(1+m),x-r.left,y-r.top)},
  smartZoom(x,y){const r=stage.getBoundingClientRect();if(Math.abs(view.z*S-1)<0.02){fitView();render()}else zoomTo(1/S,x-r.left,y-r.top)},
  toast(m,err){toast(m,err)},saved(name){setDirty(false);toast('已存为 '+name)},
  requestClose,setFullscreen(v){chrome.fs=!!v;applyChrome()},
  setChrome(tb,lights){if(tb)chrome.tb=tb;if(lights)chrome.lights=lights;applyChrome()},
  state(){const r=stage.getBoundingClientRect();return{loaded,w:IW,h:IH,scale:S,tool,mode,sel:[...sel],objs:clone(doc.objs),crop:doc.crop,bg:doc.bg,dirty,hist:hist.length,fut:fut.length,
    zoom:Math.round(view.z*S*100),view:{z:view.z,ox:view.ox,oy:view.oy,left:r.left,top:r.top,w:r.width,h:r.height},num:doc.num,
    editing:editing?{id:editing.id,value:ted.value,focused:document.activeElement===ted}:null,cropDraft,bgPanel:document.body.classList.contains('bgp'),
    modal:$('#modal').style.display==='block',dark:matchMedia('(prefers-color-scheme: dark)').matches,hasFocus:document.hasFocus(),filter:filterOk()}},
  toPage(ix,iy){const r=stage.getBoundingClientRect();return{x:r.left+view.ox+ix*view.z,y:r.top+view.oy+iy*view.z}},
  rectOf(sel){const el=$(sel);if(!el)return null;const r=el.getBoundingClientRect();return{x:r.left,y:r.top,w:r.width,h:r.height}},
  _:{doc,addObj,setTool,act,beginEdit,endEdit,fitView,render,select(ids){sel=new Set(ids);syncAll();render()},toggleBgPanel,setBg,enterCrop,applyCrop,get cropDraft(){return cropDraft},set cropDraft(v){cropDraft=v;syncInspector();render()},zoomTo,view,pushHist,snap},
};

// ———————————— 启动 ————————————
function showMsg(title,detail){const m=$('#msg');m.innerHTML=`<b>${esc(title)}</b><span>${esc(detail||'')}</span>`;m.style.display='flex';post({type:'ready',ok:false})}
async function boot(){
  if(NAT.tb||NAT.lights)window.SB.setChrome(NAT.tb,NAT.lights);
  buildToolbar();buildBgGrid();measure();themeSync();syncAll();setCursor();reportChrome();
  try{matchMedia('(prefers-color-scheme: dark)').addEventListener('change',themeSync)}catch(_){}
  new ResizeObserver(()=>{measure();if(view.fit)fitView();else clampPan();render();clearTimeout(boot.rt);boot.rt=setTimeout(reportChrome,60)}).observe(stage);
  const dims=IW&&IH?`${IW} × ${IH} px`:'';
  try{IMG.src=BOOT.img;if(IMG.decode)await IMG.decode();else await new Promise((res,rej)=>{IMG.onload=res;IMG.onerror=rej})}
  catch(e){if(!(IMG.complete&&IMG.naturalWidth)){showMsg('没能打开这张图片',IW*IH>16384*16384?`图片过大（${dims}），超出 WebKit 能处理的范围。`:(dims?`图片尺寸 ${dims}。文件可能已损坏或格式不受支持。`:'文件可能已被移动、删除或格式不受支持。'));return}}
  IW=IMG.naturalWidth;IH=IMG.naturalHeight;if(!IW||!IH){showMsg('没能打开这张图片',dims);return}
  loaded=true;fitView();doRender();syncInspector();
  let sent=false;const ready=()=>{if(sent)return;sent=true;post({type:'ready',ok:true,w:IW,h:IH,t:Math.round(performance.now())})};
  requestAnimationFrame(ready);setTimeout(ready,120); // 窗口被遮挡 / 屏幕休眠时 rAF 不触发，定时兜底
}
boot();
</script>
</body></html>"""
