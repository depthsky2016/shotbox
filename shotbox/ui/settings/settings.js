/* Shotbox 设置中心 · 前端（原生 JS，无构建、无外部依赖）
 * 接口契约：docs/research/2026-10-05-设置中心实现契约.md
 * 规则：改动即时生效；失败回滚并在该行下方说明（无 toast）；确认一律用页内面板（WKWebView 没有原生对话框）。
 */
(function () {
  'use strict';

  /* ================= 基础 ================= */
  const Q = new URLSearchParams(location.search);
  const forcedTheme = Q.get('theme');
  if (forcedTheme === 'light' || forcedTheme === 'dark') document.documentElement.dataset.theme = forcedTheme;

  const PAGES = ['general', 'capture', 'keys', 'ai', 'privacy', 'about'];
  const TITLES = { general: '通用', capture: '截图', keys: '快捷键', ai: 'AI 接入', privacy: '隐私与数据', about: '关于' };
  const LS_PAGE = 'sb.settings.page';

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmt = (n) => Number(n || 0).toLocaleString('en-US');
  const pad2 = (n) => (n < 10 ? '0' : '') + n;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const lsGet = (k) => { try { return localStorage.getItem(k); } catch (e) { return null; } };
  const lsSet = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* 隐私模式或被禁用时忽略 */ } };

  const IC = {
    check: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 6.3 5 8.7l4.5-5"/></svg>',
    ext: '<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M3 2h5v5M8 2 2.5 7.5"/></svg>',
    minus: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 6h6"/></svg>',
    plus: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M6 2.5v7M2.5 6h7"/></svg>',
    warn: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2.2 14.3 13H1.7L8 2.2Z"/><path d="M8 6.5v3M8 11.3h.01"/></svg>',
    ai: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5c.5 4.2 2.3 6 6.5 6.5-4.2.5-6 2.3-6.5 6.5-.5-4.2-2.3-6-6.5-6.5 4.2-.5 6-2.3 6.5-6.5Z"/><path d="M18.5 15.5c.2 1.6.9 2.3 2.5 2.5-1.6.2-2.3.9-2.5 2.5-.2-1.6-.9-2.3-2.5-2.5 1.6-.2 2.3-.9 2.5-2.5Z"/></svg>',
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5c.5 4.2 2.3 6 6.5 6.5-4.2.5-6 2.3-6.5 6.5-.5-4.2-2.3-6-6.5-6.5 4.2-.5 6-2.3 6.5-6.5Z"/></svg>',
    folder: (c) => `<svg class="fd" viewBox="0 0 20 16" aria-hidden="true"><path d="M1.5 3.2c0-1 .8-1.7 1.7-1.7h4.3l1.7 1.8h7.6c.9 0 1.7.8 1.7 1.7v8.3c0 1-.8 1.7-1.7 1.7H3.2c-1 0-1.7-.8-1.7-1.7Z" fill="${c}"/><path d="M1.5 5.6h17" stroke="rgba(255,255,255,.45)" stroke-width="1"/></svg>`,
  };

  /* ================= 数据与状态 ================= */
  const HK_GROUPS = [
    ['截图', [['shutter_region', '区域截图'], ['capture_text', '截取文字'], ['shutter_window', '窗口截图'],
      ['shutter_fullscreen', '全屏截图'], ['scroll_capture', '滚动长截图'], ['capture_previous', '截上次区域']]],
    ['窗口与面板', [['open_window', '打开主窗口'], ['quickpaste_palette', '快速粘贴面板']]],
  ];
  const SCOPE_META = {
    'context.inbox.read': ['读取新增输入', '知道今天新截了什么、收藏了什么', false],
    'context.search': ['搜索历史资料', '按需检索已授权的截图与收藏', false],
    'context.detail.read': ['读取正文', '读取某一条截图文字或剪贴板正文', false],
    'context.manage.apply': ['整理资料', '添加标签、分类、合集与归档状态', false],
    'context.manage.auto': ['自动整理', '对新内容自动执行可撤销的整理', false],
    'context.sensitive.read': ['敏感剪贴板', '读取被标记为敏感的文本', true],
    'context.image.read': ['原图路径', '获得原图在本机的位置', true],
  };
  const DEFAULT_SCOPES = ['context.inbox.read', 'context.search', 'context.detail.read', 'context.manage.apply', 'context.manage.auto'];
  const PRODUCTS = [
    ['Filewise', '文件自动归位，下载和桌面不再乱', 'https://filewise.gatheon.com'],
    ['ScreenNote', '截图自动分流，图中文字全文可搜', 'https://note.gatheon.com'],
    ['SnapCal', '截图即日程，读懂中文口语', 'https://cal.gatheon.com'],
    ['ScreenStack', '票据凭证截图自动归类', 'https://tidy.gatheon.com'],
  ];

  const S = {
    page: 'general',
    s: null,          // GET /api/settings
    ai: null,         // GET /api/ai/overview（'err' 表示读取失败）
    ocr: null,        // GET /api/ocr-rebuild/status
    perms: null,      // {screen, files}（'err' 表示探测失败）
    err: {}, errT: {},
    pend: {},
    flash: {}, flashT: {},
    rec: null, recSeq: 0,
    sheet: null, openerSig: null,
    loadFailed: false,
    picking: false, rescanning: false, updating: false,
    lastSig: '', rendering: false, ocrT: null,
    wseq: 0,                         // 写入序号：任何非 GET 请求开始、结束各 +1；读请求发出到返回之间变了，这次读的结果可能是旧值，丢弃
    refreshBusy: false, refreshQueued: false,   // 刷新去重：上一轮没回来不再发下一轮
    hkNote: [],                      // 恢复默认时被先停用的快捷键（与片段撞键），在快捷键页提示
    family: undefined, famLang: 'zh', famOpen: false, famCounted: false, famReload: false,   // 家族导流卡：undefined 未读，null 没有可显示的
  };

  const READ_TIMEOUT_MS = 15000;   // 读请求最多等这么久：卡住的读不能让「上一轮没回来」的去重永远生效
  async function api(path, method, body) {
    const verb = method || 'GET', write = verb !== 'GET';
    const opt = { method: verb, headers: {} };
    if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    let timer = null;
    if (!write && typeof AbortController === 'function') {
      const ac = new AbortController();
      opt.signal = ac.signal;
      timer = setTimeout(() => ac.abort(), READ_TIMEOUT_MS);
    }
    if (write) S.wseq++;
    try {
      let res;
      try { res = await fetch(path, opt); } catch (e) { return { ok: false, status: 0, data: { message: '连不上 Shotbox，已恢复原值' } }; }
      let data = null;
      try { data = await res.json(); } catch (e) { data = null; }
      data = data && typeof data === 'object' ? data : {};
      return { ok: res.ok && data.ok !== false, status: res.status, data };
    } finally {
      if (timer) clearTimeout(timer);
      if (write) S.wseq++;
    }
  }
  // 读请求：记下发出时的写入序号；返回时序号变了（期间有写入）就标 stale，调用方丢弃这份可能是旧值的结果
  async function apiRead(path) {
    const seq = S.wseq;
    const r = await api(path);
    r.stale = S.wseq !== seq;
    return r;
  }
  const msgOf = (r, fallback) => (r && r.data && r.data.message) || fallback;

  /* ================= 小工具 ================= */
  function homeDir() {
    const d = (S.s && S.s.data_dir) || '';
    const m = d.match(/^(.*?)\/Library\/Application Support\//);
    return m ? m[1] : '';
  }
  function tilde(p) {
    const h = homeDir();
    if (h && p === h) return '~';
    if (h && p.indexOf(h + '/') === 0) return '~' + p.slice(h.length);
    return p;
  }
  function fmtDate(iso, withTime) {
    const d = iso ? new Date(iso) : null;
    if (!d || isNaN(d.getTime())) return '';
    const yr = d.getFullYear() !== new Date().getFullYear() ? d.getFullYear() + ' 年 ' : '';
    let s = yr + (d.getMonth() + 1) + ' 月 ' + d.getDate() + ' 日';
    if (withTime) s += ' ' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
    return s;
  }
  function keycaps(label) {
    const m = /^([⌃⌥⇧⌘]*)(.*)$/u.exec(label || '');
    const keys = Array.from(m[1]);
    if (m[2]) keys.push(m[2]);
    return keys.map((k) => `<span class="key">${esc(k)}</span>`).join('');
  }
  const lid = (k) => 'L-' + String(k).replace(/[^\w]/g, '_');
  const isCfgKey = (k) => k && k.indexOf('x:') !== 0;
  const clone = (v) => (v === undefined ? v : JSON.parse(JSON.stringify(v)));

  function setErr(k, msg) {
    S.err[k] = msg;
    clearTimeout(S.errT[k]);
    S.errT[k] = setTimeout(() => {
      const el = document.querySelector(`[data-ek="${k}"]`);
      if (el) el.classList.add('fade');
      setTimeout(() => { delete S.err[k]; const e2 = document.querySelector(`[data-ek="${k}"]`); if (e2) e2.remove(); }, 320);
    }, 4000);
  }
  function clearErr(k) { clearTimeout(S.errT[k]); delete S.err[k]; }
  function setFlash(k) {
    S.flash[k] = true;
    clearTimeout(S.flashT[k]);
    S.flashT[k] = setTimeout(() => {
      delete S.flash[k];
      const el = document.querySelector(`[data-fk="${k}"]`);
      if (el) el.remove();
    }, 1500);
  }
  const errHTML = (k) => (k && S.err[k] ? `<div class="row-err" role="alert" data-ek="${esc(k)}">${esc(S.err[k])}</div>` : '');
  const savedHTML = (k) => (S.flash[k] ? `<span class="saved" data-fk="${esc(k)}">${IC.check}已保存</span>` : '');

  /* ================= 组件 ================= */
  function sw(on, k, dis) {
    return `<button class="sw${on ? ' on' : ''}" role="switch" aria-checked="${!!on}" aria-labelledby="${lid(k)}" data-act="toggle" data-f="${esc(k)}:sw"${dis ? ' disabled' : ''}></button>`;
  }
  function seg(k, opts, cur, dis, act, label) {
    const name = label ? `aria-label="${esc(label)}"` : `aria-labelledby="${lid(k)}"`;
    return `<div class="seg" role="radiogroup" ${name}>${opts.map(([v, l]) => {
      const on = String(v) === String(cur);
      return `<button class="${on ? 'on' : ''}" role="radio" aria-checked="${on}" tabindex="${on ? 0 : -1}" data-act="${act || 'seg'}" data-v="${esc(v)}" data-f="${esc(k)}:seg:${esc(v)}"${dis ? ' disabled' : ''}>${esc(l)}</button>`;
    }).join('')}</div>`;
  }
  function sel(k, opts, cur) {
    return `<span class="sel"><select aria-labelledby="${lid(k)}" data-act="select" data-f="${esc(k)}:sel">${opts.map(([v, l]) =>
      `<option value="${esc(v)}"${String(v) === String(cur) ? ' selected' : ''}>${esc(l)}</option>`).join('')}</select></span>`;
  }
  function row(o) {
    const dk = isCfgKey(o.k) ? ` data-key="${esc(o.k)}"` : '';
    return `<div class="row${o.cls ? ' ' + o.cls : ''}"${dk}>${o.lead || ''}<div class="text"><div class="lbl" id="${lid(o.k)}">${o.lbl}</div>`
      + `${o.sub ? `<div class="sub${o.subCls ? ' ' + o.subCls : ''}">${o.sub}</div>` : ''}${o.extra || ''}${errHTML(o.k)}</div><div class="ctl">${o.ctl || ''}</div></div>`;
  }
  const section = (h, body, foot) =>
    `<div class="section">${h ? `<div class="sec-h">${h}</div>` : ''}<div class="card">${body}</div>${foot ? `<div class="foot">${foot}</div>` : ''}</div>`;
  const pill = (cls, text) => `<span class="pill ${cls}"><i></i>${text}</span>`;

  /* ================= 家族导流标准卡（设置 → 通用 第一屏顶部） ================= */
  // 逻辑与规则在 shotbox/family.py；这里只画。文案不出现「推荐」「热门」「限时」，不加角标红点。右键（或菜单键）有「不再显示」。
  const FAM_TXT = {
    zh: { title: '作者的其他作品', all: '全部作品', dismiss: '不再显示' },
    en: { title: 'More by the same developer', all: 'All apps', dismiss: 'Don’t show again' },
  };
  function famRow(e) {
    return `<button class="row row-link fam" data-act="fam-open" data-key="${esc(e.key)}" data-primary="${e.is_primary ? 1 : 0}" data-f="x:fam:${esc(e.key)}">`
      + `<img class="fam-ic" src="/api/family/icon/${encodeURIComponent(e.key)}" alt="" width="32" height="32">`
      + `<div class="text"><div class="lbl">${esc(e.name)}</div><div class="sub">${esc(e.card_line || e.tagline)}</div></div>`
      + `<div class="ctl"><span class="ext">${IC.ext}</span></div></button>`;
  }
  function famHTML() {
    const f = S.family;
    if (!f) return '';
    const T = FAM_TXT[S.famLang] || FAM_TXT.zh;
    let body = famRow(f.primary);
    if (f.others && f.others.length) {
      body += `<button class="row row-link fam-more" data-act="fam-more" aria-expanded="${S.famOpen}" data-f="x:fam:more"><div class="text"><div class="lbl">${T.all}</div></div>`
        + `<div class="ctl"><span class="chev${S.famOpen ? ' up' : ''}" aria-hidden="true"></span></div></button>`;
      if (S.famOpen) body += f.others.map(famRow).join('');
    }
    return section(T.title, body);
  }

  /* ================= 页面：通用 ================= */
  function pgGeneral() {
    const s = S.s, on = !s.paused, dirs = s.watch_dirs || [];
    const stat = on
      ? `${dirs.length} 个文件夹${s.library_total != null ? ` · 已收录 ${fmt(s.library_total)} 张，全部可在本机搜索` : ''}`
      : '已暂停 · Shotbox 快捷键截图照常保存，重启后自动恢复';
    const top = `<div class="section"><div class="card">`
      + row({ k: 'paused', cls: 'status', lead: `<span class="status-dot${on ? '' : ' off'}"></span>`, lbl: '收录新截图', sub: stat, ctl: sw(on, 'paused') })
      + row({ k: 'autostart', lbl: '登录 Mac 时自动启动', ctl: sw(s.autostart, 'autostart') })
      + '</div></div>';

    const sysd = s.system_screenshot_dir;
    const folders = dirs.map((p, i) => `<div class="folder">${IC.folder('var(--folder)')}<span class="path" id="fd-${i}" title="${esc(p)}">${esc(tilde(p))}</span>`
      + (p === sysd
        ? '<span class="pill mute">系统截图位置</span>'
        : `<button class="iconbtn" data-act="rmdir" data-i="${i}" data-f="watch_dirs:rm:${i}" aria-label="移除文件夹" aria-describedby="fd-${i}" title="移除（不会删除文件）">${IC.minus}</button>`)
      + '</div>').join('');
    const dirsCard = `<div class="section"><div class="sec-h">收录这些文件夹里的新截图</div>`
      + `<div class="card" data-key="watch_dirs">${folders}`
      + `<div class="addrow"><button class="btn ghost" data-act="adddir" data-f="watch_dirs:add"${S.picking ? ' disabled' : ''}>${IC.plus}${S.picking ? '选择中…' : '添加文件夹…'}</button></div></div>`
      + `${errHTML('watch_dirs')}`
      + '<div class="foot">系统截图（<span class="kbd">⇧⌘3</span>、<span class="kbd">⇧⌘4</span>）的保存位置自动收录，无需添加。移除文件夹不会删除其中的文件。</div></div>';

    const ex = s.clipboard_exclusions || {};
    const textOn = !!s.clipboard_text_enabled;
    const exErr = ['password', 'otp', 'card'].map((n) => S.err['clipboard_exclusions.' + n]).find(Boolean);
    const chips = [['password', '密码与密钥'], ['otp', '验证码'], ['card', '银行卡号']].map(([n, l]) => {
      const kk = 'clipboard_exclusions.' + n;
      return `<button class="chip${ex[n] ? ' on' : ''}" role="checkbox" aria-checked="${!!ex[n]}" data-key="${kk}" data-act="chip" data-n="${n}" data-f="${kk}"><span class="cb">${IC.check}</span>${l}</button>`;
    }).join('');
    const clip = section('剪贴板',
      row({ k: 'clipboard_enabled', lbl: '收录剪贴板里的截图', sub: '只复制、不存文件的截图（如微信截图）也会收录。开启后会读取你复制的图片。', ctl: sw(s.clipboard_enabled, 'clipboard_enabled') })
      + row({ k: 'clipboard_text_enabled', lbl: '保存复制过的文字', sub: '在「剪贴板 · 片段」里搜索和再次粘贴', ctl: sw(textOn, 'clipboard_text_enabled') })
      + `<div class="sub-row${textOn ? '' : ' muted'}"><div class="sub" style="margin:0">不保存以下敏感内容</div><div class="chips">${chips}</div>`
      + `${exErr ? `<div class="row-err" role="alert">${esc(exErr)}</div>` : ''}</div>`);
    return famHTML() + top + dirsCard + clip;
  }

  /* ================= 页面：截图 ================= */
  function capDirty() {
    const d = S.s.defaults && S.s.defaults.capture;
    return !!d && Object.keys(d).some((k) => S.s[k] !== d[k]);
  }
  function pgCapture() {
    const s = S.s, sys = s.capture_engine === 'system';
    const dis = sys ? ' disabled' : '';
    const hkText = (s.hotkeys && s.hotkeys.capture_text && s.hotkeys.capture_text.label) || '⇧⌘1';
    const closeOpts = [[5, '5 秒'], [8, '8 秒'], [15, '15 秒'], [0, '一直显示']];
    if (!closeOpts.some(([v]) => v === s.qa_autoclose_sec)) closeOpts.push([s.qa_autoclose_sec, s.qa_autoclose_sec + ' 秒']);
    return section('框选',
      row({ k: 'capture_engine', lbl: '截图方式', sub: sys ? '使用 macOS 自带的截图界面' : '画面静止、带放大镜，悬停窗口单击即截', ctl: seg('capture_engine', [['shotbox', 'Shotbox 框选'], ['system', '系统截图']], s.capture_engine) })
      + row({ k: 'capture_magnifier', cls: sys ? 'disabled' : '', lbl: '放大镜', sub: sys ? '仅 Shotbox 框选可用' : '框选时显示放大的像素和颜色值，按 C 复制颜色值', ctl: sw(s.capture_magnifier, 'capture_magnifier', sys) })
      + row({ k: 'window_capture_shadow', cls: sys ? 'disabled' : '', lbl: '截窗口时保留阴影', sub: sys ? '仅 Shotbox 框选可用' : '', ctl: sw(s.window_capture_shadow, 'window_capture_shadow', sys) }),
    'Shotbox 框选出错时会自动改用系统截图。')
      + section('截完之后',
        row({ k: 'after_capture_copy', lbl: '自动复制到剪贴板', ctl: sw(s.after_capture_copy, 'after_capture_copy') })
        + row({ k: 'qa_position', lbl: '截后卡片位置', ctl: seg('qa_position', [['left', '左下'], ['right', '右下']], s.qa_position) })
        + row({ k: 'qa_autoclose_sec', lbl: '卡片停留时间', sub: '鼠标停在卡片上时不会收起', ctl: sel('qa_autoclose_sec', closeOpts, s.qa_autoclose_sec) }),
      `卡片可直接拖进其他 App，双击打开标注。截取文字（<span class="kbd">${esc(hkText)}</span>）只复制文字，不保存图片。`)
      + (capDirty() ? `<div class="page-actions">${errHTML('x:reset-capture')}<button class="link" data-act="reset-capture" data-f="x:reset-capture">恢复本页默认设置</button></div>` : errHTML('x:reset-capture'));
  }

  /* ================= 页面：快捷键 ================= */
  function hkDirty() {
    const d = S.s.defaults && S.s.defaults.hotkeys;
    if (!d) return false;
    return Object.keys(d).some((a) => {
      const c = (S.s.hotkeys || {})[a] || {}, x = d[a] || {};
      return c.keyCode !== x.keyCode || c.mask !== x.mask || !!c.enabled !== !!x.enabled;
    });
  }
  function conflictText(c, combo) {
    const lab = esc((combo && combo.label) || c.label || '');
    if (c.kind === 'action') return `${lab} 已用于「${esc(c.name)}」。替换后，「${esc(c.name)}」的快捷键会停用。`;
    if (c.kind === 'snippet') return `${lab} 已用于片段「${esc(c.name)}」。替换后，该片段的快捷键会清除。`;
    return `${lab} 是 macOS 常用的系统快捷键，仍然使用可能和系统功能冲突。`;
  }
  function hkRow(a, name) {
    const h = (S.s.hotkeys || {})[a];
    if (!h) return '';
    const k = 'hotkeys.' + a;
    const rec = S.rec && S.rec.action === a ? S.rec : null;
    let keyBtn, extra = '';
    if (rec && rec.state === 'recording') {
      keyBtn = `<button class="hk rec" aria-live="polite" data-act="rec-wait" data-f="${k}:rec"><span class="rec-tx">按下新的快捷键</span><span class="caret"></span></button>`;
    } else if (rec && rec.state === 'conflict') {
      keyBtn = `<button class="hk conflict" tabindex="-1" data-act="rec-wait" data-f="${k}:rec" aria-label="${esc(name)}的新组合 ${esc((rec.combo && rec.combo.label) || '')}，有冲突">${keycaps(rec.combo && rec.combo.label)}</button>`;
      const sys = rec.conflict && rec.conflict.kind === 'system';
      extra = `<div class="sub-row"><div class="notice warn">${IC.warn}<span class="grow">${conflictText(rec.conflict || {}, rec.combo)}</span>`
        + `<button class="btn" data-act="resolve" data-d="replace" data-f="${k}:replace"${rec.busy ? ' disabled' : ''}>${sys ? '仍然使用' : '替换'}</button>`
        + `<button class="btn" data-act="resolve" data-d="cancel" data-f="${k}:cancel"${rec.busy ? ' disabled' : ''}>取消</button></div></div>`;
    } else {
      keyBtn = `<button class="hk${h.enabled ? '' : ' off'}" data-act="rec" data-a="${a}" data-f="${k}:rec" aria-label="${esc(name)}快捷键 ${esc(h.label)}，点击更改">${keycaps(h.label)}</button>`;
    }
    return row({ k, lbl: name, ctl: savedHTML(k) + keyBtn + sw(h.enabled, k) }) + extra;
  }
  function pgKeys() {
    const s = S.s;
    const known = new Set(HK_GROUPS.flatMap(([, items]) => items.map((i) => i[0])));
    const extra = (s.hotkey_actions || []).filter((x) => !known.has(x.action) && (s.hotkeys || {})[x.action]).map((x) => [x.action, x.name]);
    let out = '';
    HK_GROUPS.forEach(([h, items], gi) => {
      const list = gi === 1 ? items.concat(extra) : items;
      out += section(h, list.map(([a, n]) => hkRow(a, n)).join(''),
        gi === 0 ? '点击快捷键后按新组合更改，按 Esc 取消。系统占用的组合（如 <span class="kbd">⇧⌘4</span>）无法录制。' : '');
    });
    out += section('片段', row({ k: 'x:snippets', lbl: '单个片段的快捷键', sub: '在「剪贴板 · 片段」里给片段设置，按下即粘贴该片段', ctl: '<button class="btn" data-act="open-clip" data-f="x:snippets">打开剪贴板 · 片段</button>' }));
    out += S.hkNote.map((n) => `<div class="section"><div class="notice warn" role="status">${IC.warn}<span class="grow">「${esc(n.name)}」的 ${esc(n.label)} 与片段「${esc(n.snippet)}」相同，已先停用。</span></div></div>`).join('');
    out += hkDirty() ? `<div class="page-actions">${errHTML('x:reset-keys')}<button class="link" data-act="reset-keys" data-f="x:reset-keys">恢复默认快捷键</button></div>` : errHTML('x:reset-keys');
    return out;
  }

  /* ================= 页面：AI 接入 ================= */
  function scopeLabel(key) {
    if (SCOPE_META[key]) return SCOPE_META[key][0];
    const f = S.ai && S.ai.scopes && S.ai.scopes.find((x) => x.key === key);
    return (f && f.label) || key;
  }
  function pgAI() {
    const ai = S.ai;
    const clients = ai && ai !== 'err' ? (ai.clients || []).filter((c) => !c.revoked_at) : [];
    const loaded = ai && ai !== 'err';
    const intro = `<div class="section"><div class="card"><div class="intro"><span class="tile t-ai">${IC.ai}</span>`
      + '<div class="text" style="flex:1"><h2>让 AI 整理你的截图和收藏</h2><p>AI 只读取你授权的范围，每次整理都可撤销。</p></div>'
      + (loaded && clients.length ? '<div class="ctl"><button class="btn pri" data-act="pair-open" data-f="x:pair">连接新的 AI</button></div>' : '')
      + '</div></div></div>';
    let body;
    if (!ai) body = '<div class="loading">正在读取…</div>';
    else if (ai === 'err') body = '<div class="empty"><div class="lbl">没能读取已连接的 AI</div><div class="sub">Shotbox 暂时没有响应，可以稍后重试。</div><button class="btn" data-act="ai-retry" data-f="x:ai-retry">重试</button></div>';
    else if (!clients.length) {
      body = `<div class="empty">${IC.star}<div class="lbl">还没有连接 AI</div><div class="sub">连接后，AI 可以按你授权的范围读取今天的截图和收藏，并自动整理。</div><button class="btn pri" data-act="pair-open" data-f="x:pair">连接新的 AI</button></div>`;
    } else {
      body = clients.map((c, i) => {
        const meta = `${fmtDate(c.created_at)}连接 · ${c.last_used_at ? '最近访问 ' + fmtDate(c.last_used_at, true) : '尚未访问'}`;
        const init = Array.from(String(c.name || '?').trim())[0] || '?';
        return `<div class="row" style="align-items:flex-start;padding-top:12px;padding-bottom:12px"><span class="avatar av${((c.id || i + 1) - 1) % 4}">${esc(init.toUpperCase())}</span>`
          + `<div class="text"><div class="lbl" style="font-weight:600">${esc(c.name)}</div>`
          + `<div class="scopes">${(c.scopes || []).map((x) => `<span class="scope">${esc(scopeLabel(x))}</span>`).join('')}</div>`
          + `<div class="meta">${esc(meta)}</div></div>`
          + `<div class="ctl" style="align-self:center"><button class="btn danger" data-act="revoke" data-id="${c.id}" data-f="x:revoke:${c.id}">撤销访问</button></div></div>`;
      }).join('');
    }
    return intro + `<div class="section"><div class="sec-h">已连接${loaded ? ` <span class="count">${clients.length}</span>` : ''}</div><div class="card">${body}</div>`
      + '<div class="foot">AI 的每次整理都有记录、可撤销；连接只在本机有效。<br>AI 不能删除资料、修改识别出的文字或标题，也不能自行扩大权限。</div></div>';
  }

  /* ================= 页面：隐私与数据 ================= */
  function permCtl(v, pane) {
    if (S.perms === 'err') return '<span class="pill mute">无法检测</span>';
    if (!S.perms) return '<span class="pill mute">检测中</span>';
    if (v) return pill('ok', '已允许');
    return pill('warn', '未允许') + `<button class="btn" data-act="open-perm" data-pane="${pane}" data-f="x:perm-${pane}">打开系统设置</button>`;
  }
  function ocrRow() {
    const o = S.ocr || { status: 'idle' }, st = o.status || 'idle';
    const total = o.total || 0, done = o.processed || 0, pct = total ? Math.min(100, Math.round(done * 100 / total)) : 0;
    const nums = `${fmt(done)} / ${fmt(total)} · 已更新 ${fmt(o.updated)} 张${o.failed ? ` · 失败 ${fmt(o.failed)} 张` : ''}`;
    const E = errHTML('x:ocr');
    if (st === 'running' || st === 'paused') {
      const ctl = st === 'running'
        ? '<button class="btn" data-act="ocr-pause" data-f="x:ocr:pause">暂停</button><button class="btn danger" data-act="ocr-cancel" data-f="x:ocr:cancel">取消</button>'
        : '<button class="btn pri" data-act="ocr-resume" data-f="x:ocr:resume">继续</button><button class="btn danger" data-act="ocr-cancel" data-f="x:ocr:cancel">取消</button>';
      return `<div class="row" style="align-items:flex-start"><div class="text"><div class="lbl" id="${lid('x:ocr')}">重新识别全部文字</div>`
        + `<div class="sub">${st === 'running' ? '正在识别' : '已暂停'} ${nums}</div>`
        + `<div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><i style="width:${pct}%"></i></div>`
        + `${o.backup ? '<div class="meta">开始前已备份截图库</div>' : ''}${E}</div><div class="ctl">${ctl}</div></div>`;
    }
    const last = st === 'done' ? `<div class="meta">上次已完成 · 更新 ${fmt(o.updated)} 张</div>` : st === 'cancelled' ? `<div class="meta">上次已取消 · 更新 ${fmt(o.updated)} 张</div>` : '';
    return row({ k: 'x:ocr', lbl: '重新识别全部文字', sub: '用当前引擎重新识别全部截图，开始前自动备份，可随时暂停。<br>标题、分类和标签保持不变。', extra: last,
      ctl: `<button class="btn" data-act="ocr-start" data-f="x:ocr:start">${st === 'idle' ? '开始…' : '重新开始…'}</button>` });
  }
  function pgPrivacy() {
    const s = S.s, optin = !!s.email_optin_enabled;
    const cdOpts = [[7, '保留 7 天'], [10, '保留 10 天'], [30, '保留 30 天']];
    if (!cdOpts.some(([v]) => v === s.cleanup_days)) cdOpts.push([s.cleanup_days, '保留 ' + s.cleanup_days + ' 天']);
    const emailRow = `<div class="sub-row${optin ? '' : ' muted'}" data-key="optin_email"><div style="display:flex;gap:10px;align-items:center">`
      + `<input class="field" type="email" data-act="email" data-f="optin_email:input" aria-label="邮箱" placeholder="你的邮箱" autocomplete="off" spellcheck="false" value="${esc(s.optin_email || '')}"${optin ? '' : ' disabled'}>`
      + `${savedHTML('optin_email')}</div>${errHTML('optin_email')}</div>`;
    return section('隐私',
      row({ k: 'telemetry_enabled', lbl: '匿名使用统计', sub: '只统计功能使用次数、耗时区间和失败类型，不含截图、文字、标题和个人信息', ctl: sw(s.telemetry_enabled, 'telemetry_enabled') })
      + row({ k: 'email_optin_enabled', lbl: '接收开发者的新工具消息', sub: '只用于告知开发者的其他工具', ctl: sw(optin, 'email_optin_enabled') })
      + emailRow)
      + section('权限',
        row({ k: 'x:perm-screen', lbl: '屏幕录制', sub: 'Shotbox 框选、截窗口和滚动长截图需要', ctl: permCtl(S.perms && S.perms.screen, 'screen') })
        + row({ k: 'x:perm-files', lbl: '桌面文件', sub: '扫描桌面上已有的截图需要', ctl: permCtl(S.perms && S.perms.files, 'files') }))
      + section('资料库',
        row({ k: 'x:reveal', lbl: '资料库位置', subCls: 'mono', sub: esc(tilde(s.data_dir || '')), ctl: '<button class="btn" data-act="reveal" data-f="x:reveal">在访达中显示</button>' })
        + row({ k: 'cleanup_days', lbl: '回收站与过期验证码', sub: '回收站里的截图到期后永久删除；验证码截图到期后移到「待清理」', ctl: sel('cleanup_days', cdOpts, s.cleanup_days) })
        + row({ k: 'x:rescan', lbl: '扫描已有截图', sub: S.rescanning ? '扫描在后台进行，完成后会收到系统通知' : '把收录文件夹里已有的截图加入资料库',
          ctl: `<button class="btn" data-act="rescan" data-f="x:rescan"${S.rescanning ? ' disabled' : ''}>${S.rescanning ? '已开始' : '扫描'}</button>` })
        + ocrRow())
      + `<div class="section"><div class="sec-h">重置</div><div class="card danger-zone">`
      + row({ k: 'x:reset-all', lbl: '恢复默认设置', sub: '截图、截后卡片和快捷键回到初始状态。<br>隐私选项、资料库、收录文件夹和已连接的 AI 保持不变。', ctl: '<button class="btn danger" data-act="reset-all" data-f="x:reset-all">恢复默认…</button>' })
      + '</div></div>';
  }

  /* ================= 页面：关于 ================= */
  function pgAbout() {
    const s = S.s;
    const lnk = (k, lbl, sub, url, text) => `<button class="row row-link" data-act="open-url" data-url="${esc(url)}" data-f="x:${k}"><div class="text"><div class="lbl">${lbl}</div>${sub ? `<div class="sub">${sub}</div>` : ''}</div>`
      + `<div class="ctl"><span class="ext">${text}${IC.ext}</span></div></button>`;
    return `<div class="section"><div class="card"><div class="ident"><img class="appicon" src="/settings/app-icon.png" alt="" width="64" height="64">`
      + `<div class="text" style="flex:1"><div class="name">Shotbox</div><div class="ver">版本 ${esc(s.version || '')}</div>`
      + `<div class="stat">截图即保存${s.library_total != null ? ` · 已收录 ${fmt(s.library_total)} 张，全部可在本机搜索` : ''}</div></div>`
      + `<div class="ctl"><button class="btn" data-act="check-update" data-f="x:update"${S.updating ? ' disabled' : ''}>${S.updating ? '正在检查…' : '检查更新'}</button></div></div></div></div>`
      + section('帮助与支持',
        lnk('site', '官网', '', 'https://box.gatheon.com', 'box.gatheon.com')
        + lnk('help', '使用帮助', '', 'https://box.gatheon.com/support', '打开')
        + lnk('privacy', '隐私政策', '截图和文字默认只保存在这台 Mac 上', 'https://box.gatheon.com/privacy', '打开')
        + lnk('mail', '联系开发者', '', 'mailto:shotbox@gatheon.com', 'shotbox@gatheon.com')
        + lnk('licenses', '开源许可', 'Sparkle、Python、Flask、OpenCV、RapidOCR（PP-OCR 模型）等，遵循 MIT、BSD、Apache-2.0、MPL-2.0 许可', 'https://box.gatheon.com/#licenses', '查看'))
      + `<div class="section"><div class="sub" style="padding:0 4px">© 2026 Gatheon · 版本 ${esc(s.version || '')}${s.build ? ' (' + esc(String(s.build)) + ')' : ''}</div></div>`
      + `<div class="section"><div class="sec-h">更多 Gatheon 产品</div><div class="card"><div class="products">`
      + PRODUCTS.map(([n, d, u], i) => `<button class="prod" data-act="open-url" data-url="${u}" data-f="x:prod:${i}"><div class="lbl">${n} <span class="ext" style="vertical-align:1px">${IC.ext}</span></div><div class="sub">${d}</div></button>`).join('')
      + '</div></div><div class="page-actions" style="margin-top:8px"><button class="link" data-act="open-url" data-url="https://gatheon.com" data-f="x:all">查看全部产品</button></div></div>';
  }

  const PAGE_FN = { general: pgGeneral, capture: pgCapture, keys: pgKeys, ai: pgAI, privacy: pgPrivacy, about: pgAbout };

  /* ================= 渲染 ================= */
  const stateSig = () => JSON.stringify([S.s, S.ai, S.ocr, S.perms, S.family, S.famOpen]);

  function focusSig(container) {
    const el = document.activeElement;
    return el && container && container.contains(el) && el.dataset ? el.dataset.f || null : null;
  }
  function restoreFocus(container, sig) {
    if (!sig) return;
    const el = container.querySelector(`[data-f="${sig.replace(/"/g, '\\"')}"]`);
    if (el && !el.disabled) el.focus({ preventScroll: true });
  }

  function render() {
    S.rendering = true;
    try {
      const page = $('#page'), sig = focusSig(page);
      $('#title').textContent = TITLES[S.page];
      $$('.side a[data-k]').forEach((a) => {
        const on = a.dataset.k === S.page;
        a.classList.toggle('on', on);
        if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
      });
      if (S.s) page.innerHTML = PAGE_FN[S.page]();
      else page.innerHTML = S.loadFailed
        ? '<div class="empty"><div class="lbl">没能读取设置</div><div class="sub">Shotbox 暂时没有响应，会自动重试。</div><button class="btn" data-act="reload" data-f="x:reload">立即重试</button></div>'
        : '<div class="loading">正在读取…</div>';
      restoreFocus(page, sig);
      S.lastSig = stateSig();
      if (S.s) { document.body.dataset.ready = '1'; document.body.dataset.page = S.page; }
    } finally { S.rendering = false; }
    syncTimers();
  }
  function renderIfChanged() {
    if (S.lastSig === stateSig()) return;
    const a = document.activeElement;
    if (a && a.matches && a.matches('input.field')) return;   // 输入中不重绘，避免吞字
    render();
  }

  /* ================= 数据加载 ================= */
  function applyServer(obj) {
    if (!obj || typeof obj !== 'object' || !('watch_dirs' in obj)) return false;
    const next = Object.assign({}, obj);
    delete next.ok;
    S.s = Object.assign({}, S.s, next);
    return true;
  }
  // force：刚在服务端发生了变化（录制保存）、需要权威值时跳过「读的过程中有写入」的丢弃；仍不覆盖在途的保存
  async function loadSettings(force) {
    const r = await apiRead('/api/settings');
    if (r.ok) {
      S.loadFailed = false;
      if ((force || !r.stale || !S.s) && !Object.keys(S.pend).length) applyServer(r.data);
    } else if (!S.s) S.loadFailed = true;
    return r.ok;
  }
  async function loadAI() {
    const r = await apiRead('/api/ai/overview');
    if (r.ok) { if (!r.stale || !S.ai || S.ai === 'err') S.ai = r.data; } else if (!S.ai) S.ai = 'err';
  }
  async function loadPerms() {
    const r = await api('/api/permissions');
    S.perms = r.ok ? { screen: !!r.data.screen_recording, files: !!r.data.desktop_files } : (S.perms && S.perms !== 'err' ? S.perms : 'err');
  }
  async function loadOcr() {
    const r = await apiRead('/api/ocr-rebuild/status');
    if (r.ok && (!r.stale || !S.ocr)) S.ocr = r.data;
  }
  // 家族导流卡：进设置 / 窗口重新显示时读一次（不跟 5 秒轮询）；出现一次记一次展示，没有可显示的作品就整块不出现
  async function loadFamily() {
    const r = await api('/api/family');
    S.family = r.ok ? (r.data.pick || null) : null;
    S.famLang = (r.data && r.data.lang) || 'zh';
    S.famReload = false;
    // 冷启动：后台正在取表 / 下图标时还挑不出来，隔 3 秒再读，最多 10 次（取完不会自己刷新界面）
    if (!S.family && r.ok && r.data.refreshing && (S.famRetry || 0) < 10) { S.famRetry = (S.famRetry || 0) + 1; setTimeout(() => { S.famReload = true; refresh(true); }, 3000); }
    if (S.family && !S.famCounted) { S.famCounted = true; api('/api/family/event', 'POST', { event: 'appeared' }); }
  }
  async function loadPageData(withPerms) {
    if (S.page === 'general' && (S.family === undefined || S.famReload)) await loadFamily();
    if (S.page === 'ai') await loadAI();
    if (S.page === 'privacy') await Promise.all([withPerms ? loadPerms() : null, loadOcr()]);
  }
  // 权限探测会读一次桌面文件，只在进入页面 / 窗口重新获得焦点时做，不跟 5 秒轮询
  // 去重：上一轮还没回来，5 秒轮询直接跳过；窗口重新获得焦点要的权限探测不能丢，排到这一轮之后补一次
  async function refresh(withPerms) {
    if (S.refreshBusy) { if (withPerms) S.refreshQueued = true; return; }
    S.refreshBusy = true;
    try {
      await loadSettings();
      await loadPageData(withPerms);
    } finally { S.refreshBusy = false; }
    if (!S.s) render(); else renderIfChanged();
    if (S.refreshQueued) { S.refreshQueued = false; await refresh(true); }
  }
  function syncTimers() {
    const need = S.page === 'privacy' && S.ocr && S.ocr.status === 'running' && !document.hidden;
    if (need && !S.ocrT) S.ocrT = setInterval(async () => { await loadOcr(); renderIfChanged(); }, 1500);
    if (!need && S.ocrT) { clearInterval(S.ocrT); S.ocrT = null; }
  }

  /* ================= 保存 ================= */
  function snapshot(patch) { const p = {}; Object.keys(patch).forEach((k) => { p[k] = clone(S.s[k]); }); return p; }

  async function save(ek, patch, opt) {
    if (S.pend[ek]) return false;
    const prev = opt ? null : snapshot(patch);
    if (opt) opt.apply(); else Object.assign(S.s, patch);
    S.pend[ek] = 1; clearErr(ek);
    const r = await api('/api/settings', 'POST', patch);
    delete S.pend[ek];
    if (r.ok) {
      if (!Object.keys(S.pend).length) applyServer(r.data);
    } else {
      if (opt) opt.revert(); else Object.assign(S.s, prev);
      setErr(ek, (opt && opt.errMsg && opt.errMsg(r)) || msgOf(r, '没能保存，已恢复原值'));
    }
    render();
    return r.ok;
  }

  function saveHotkeyEnabled(a, v) {
    const h = S.s.hotkeys[a], old = h.enabled;
    return save('hotkeys.' + a, { hotkeys: { [a]: { enabled: v } } }, {
      apply: () => { h.enabled = v; },
      revert: () => { h.enabled = old; },
      errMsg: (r) => {
        const c = r.data && r.data.conflict;
        if (r.data && r.data.message) return r.data.message;
        return r.status === 409 && c ? `${h.label} 已用于「${c.name}」，不能同时启用。` : null;
      },
    });
  }

  /* ================= 快捷键录制 ================= */
  function endRec(msg) {
    const a = S.rec && S.rec.action;
    S.rec = null;
    if (a && msg) setErr('hotkeys.' + a, msg);
    render();
  }
  async function pollRec(token) {
    const t0 = Date.now();
    let fails = 0;
    while (S.rec && S.rec.token === token && S.rec.state === 'recording') {
      await sleep(250);
      if (!S.rec || S.rec.token !== token) return;
      if (Date.now() - t0 > 10000) { endRec('没有收到按键，这个组合可能已被系统占用'); return; }
      const r = await api('/api/hotkey/record/status');
      if (!S.rec || S.rec.token !== token) return;
      if (!r.ok) { if (++fails >= 3) { endRec('没能读取录制状态，已恢复原值'); return; } continue; }
      const d = r.data, a = S.rec.action;
      if (d.state === 'saved') {
        S.wseq++;   // 服务端刚写入了新组合：此前发出、还没回来的读可能是旧值，作废
        await loadSettings(true);
        S.rec = null; S.hkNote = []; setFlash('hotkeys.' + a); render(); return;
      }
      if (d.state === 'conflict') {
        S.rec = Object.assign({}, S.rec, { state: 'conflict', combo: d.combo, conflict: d.conflict || {} });
        render();
        const b = $(`[data-f="hotkeys.${a}:cancel"]`); if (b) b.focus();
        return;
      }
      if (d.state === 'cancelled' || d.state === 'idle') { endRec(d.error ? '没能录制，稍后再试' : undefined); return; }
      if (d.state === 'timeout') { endRec('没有收到按键，这个组合可能已被系统占用'); return; }
    }
  }
  async function cancelConflict() {
    if (!S.rec || S.rec.state !== 'conflict') return;
    S.rec = null;
    render();
    await api('/api/hotkey/record/resolve', 'POST', { decision: 'cancel' });
  }

  /* ================= 弹出面板 ================= */
  function sheetBody() {
    const sh = S.sheet;
    if (!sh) return '';
    if (sh.type === 'confirm') {
      return `<div class="scrim" data-act="scrim"><div class="sheet narrow" role="alertdialog" aria-modal="true" aria-labelledby="sh-t" aria-describedby="sh-d">`
        + `<div class="sheet-hd"><h3 id="sh-t">${esc(sh.title)}</h3><p id="sh-d">${sh.body}</p></div>`
        + `<div class="sheet-ft">${sh.err ? `<span class="sheet-err" role="alert">${esc(sh.err)}</span>` : ''}`
        + `<button class="btn" data-act="sheet-close" data-f="sheet:cancel">${sh.cancel || '取消'}</button>`
        + `<button class="btn ${sh.okCls || ''}" data-act="sheet-ok" data-f="sheet:ok"${sh.busy ? ' disabled' : ''}>${sh.ok}</button></div></div></div>`;
    }
    if (sh.type === 'pair') {
      const defs = (S.ai && S.ai.scopes) || Object.keys(SCOPE_META).map((key) => ({ key }));
      const scopeRows = sh.mode === 'custom' ? defs.map((d) => {
        const m = SCOPE_META[d.key] || [d.label || d.key, d.detail || '', false];
        const on = sh.scopes.indexOf(d.key) >= 0;
        return `<button class="opt${on ? ' on' : ''}" role="checkbox" aria-checked="${on}" data-act="pair-scope" data-v="${esc(d.key)}" data-f="sheet:scope:${esc(d.key)}">`
          + `<span class="cb">${IC.check}</span><span><span class="lbl">${esc(m[0])}${m[2] ? '<span class="tag">可能离开本机</span>' : ''}</span><span class="sub" style="display:block;margin-top:1px">${esc(m[1])}</span></span></button>`;
      }).join('') : '';
      const none = sh.mode === 'custom' && !sh.scopes.length;
      return `<div class="scrim" data-act="scrim"><div class="sheet" role="dialog" aria-modal="true" aria-labelledby="sh-t">`
        + '<div class="sheet-hd"><h3 id="sh-t">连接新的 AI</h3><p>生成一份只给这个 AI 用的连接配置，可随时撤销。</p></div><div class="sheet-bd">'
        + `<div class="form-l" id="sh-name-l">名称</div><input class="field block" data-act="pair-name" data-f="sheet:name" aria-labelledby="sh-name-l" maxlength="120" autocomplete="off" spellcheck="false" placeholder="例如 Claude Desktop、Cursor" value="${esc(sh.name)}">`
        + '<div class="form-l" id="sh-perm-l">权限</div><div role="radiogroup" aria-labelledby="sh-perm-l">'
        + `<button class="radio${sh.mode === 'smart' ? ' on' : ''}" role="radio" aria-checked="${sh.mode === 'smart'}" tabindex="${sh.mode === 'smart' ? 0 : -1}" data-act="pair-mode" data-v="smart" data-f="sheet:mode:smart"><span class="dot"></span><span><span class="lbl">智能整理（推荐）</span><span class="sub" style="display:block">读取新增内容、搜索、读取正文、整理和自动整理；不含敏感剪贴板和原图路径</span></span></button>`
        + `<button class="radio${sh.mode === 'custom' ? ' on' : ''}" role="radio" aria-checked="${sh.mode === 'custom'}" tabindex="${sh.mode === 'custom' ? 0 : -1}" data-act="pair-mode" data-v="custom" data-f="sheet:mode:custom"><span class="dot"></span><span><span class="lbl">自定义</span><span class="sub" style="display:block">逐项选择 7 种权限</span></span></button></div>`
        + scopeRows
        + `<div class="cloud-note">${IC.warn}<span>使用云端模型的 AI 读取正文时，相关内容会离开这台 Mac。</span></div></div>`
        + `<div class="sheet-ft">${sh.err || none ? `<span class="sheet-err" role="alert">${esc(sh.err || '至少选择一项权限')}</span>` : ''}`
        + '<button class="btn" data-act="sheet-close" data-f="sheet:cancel">取消</button>'
        + `<button class="btn pri" data-act="pair-go" data-f="sheet:go"${sh.busy || none ? ' disabled' : ''}>${sh.busy ? '正在生成…' : '生成连接配置'}</button></div></div></div>`;
    }
    if (sh.type === 'config') {
      const copyTxt = sh.copied === 'ok' ? '已复制' : sh.copied === 'sel' ? '已选中，按 ⌘C 复制' : '复制配置';
      return `<div class="scrim" data-act="scrim"><div class="sheet" role="dialog" aria-modal="true" aria-labelledby="sh-t">`
        + `<div class="sheet-hd"><h3 id="sh-t">${esc(sh.name)} 的连接配置</h3><p>复制到 AI 客户端的本机配置中即可连接。</p></div><div class="sheet-bd">`
        + `<div class="once">${IC.warn}<span>密钥只显示这一次，关闭后无法再查看，需要时重新生成。</span></div>`
        + `<div class="cfg-bar">${seg('x:cfgfmt', [['mcp', 'MCP'], ['http', '本机 HTTP']], sh.fmt, false, 'cfg-fmt', '连接配置格式')}`
        + `<button class="btn" data-act="cfg-copy" data-f="sheet:copy">${copyTxt}</button></div>`
        + `<div class="code" id="cfg-code" tabindex="0" role="textbox" aria-readonly="true" aria-label="连接配置">${esc(cfgText(sh))}</div>`
        + `<div class="sub" style="margin-top:8px">${sh.fmt === 'mcp' ? '适用于 Claude Desktop、Cursor 等支持 MCP 的客户端。' : '适用于任何能访问本机地址的 AI，在 Authorization 头里带上密钥。'}</div></div>`
        + '<div class="sheet-ft"><button class="btn pri" data-act="sheet-close" data-f="sheet:done">完成</button></div></div></div>';
    }
    return '';
  }
  function cfgText(sh) {
    if (sh.fmt === 'http') return `Base URL: ${(sh.http && sh.http.base_url) || ''}\nAuthorization: ${(sh.http && sh.http.authorization) || ''}`;
    const m = sh.mcp || {}, env = Object.keys(m.env || {}).map((k) => `${JSON.stringify(k)}: ${JSON.stringify(m.env[k])}`).join(', ');
    const lines = ['{', '  "mcpServers": {', '    "shotbox": {', `      "command": ${JSON.stringify(m.command || '')},`];
    if (m.args && m.args.length) lines.push(`      "args": ${JSON.stringify(m.args)},`);
    lines.push(`      "env": { ${env} }`, '    }', '  }', '}');
    return lines.join('\n');
  }
  function renderSheet() {
    const box = $('#sheet'), sig = focusSig(box);
    box.innerHTML = sheetBody();
    restoreFocus(box, sig);
  }
  function setInert(on) { ['side', 'toolbar', 'scroll'].forEach((id) => { const el = document.getElementById(id); if (el) el.inert = on; }); }
  function openSheet(sh, focusSel) {
    S.openerSig = focusSig($('#page')) || (document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.f : null) || null;
    S.sheet = sh;
    setInert(true);
    renderSheet();
    const t = $(focusSel || '#sheet [data-f="sheet:cancel"]') || $('#sheet button');
    if (t) { t.focus({ preventScroll: true }); if (t.select) t.select(); }
  }
  function closeSheet() {
    if (!S.sheet) return;
    S.sheet = null;
    setInert(false);
    renderSheet();
    restoreFocus($('#page'), S.openerSig);
  }
  function confirmSheet(o) {
    openSheet(Object.assign({ type: 'confirm', busy: false, err: '' }, o));
  }

  /* ================= 动作 ================= */
  const ACT = {};

  ACT.toggle = (el) => {
    const row = el.closest('[data-key]'); if (!row) return;
    const key = row.dataset.key, nv = el.getAttribute('aria-checked') !== 'true';
    if (S.pend[key]) return;
    el.classList.toggle('on', nv); el.setAttribute('aria-checked', String(nv));   // 立即反馈，保留开关动画
    if (key === 'paused') save(key, { paused: !nv });
    else if (key.indexOf('hotkeys.') === 0) saveHotkeyEnabled(key.slice(8), nv);
    else {
      save(key, { [key]: nv }).then((ok) => {
        if (ok && key === 'email_optin_enabled' && nv) { const i = $('input[data-act="email"]'); if (i) i.focus(); }
      });
    }
  };
  ACT.seg = (el) => {
    const row = el.closest('[data-key]'); if (!row) return;
    const key = row.dataset.key, v = el.dataset.v;
    if (S.pend[key] || String(S.s[key]) === v) return;
    $$('[role="radio"]', el.parentNode).forEach((b) => { const on = b === el; b.classList.toggle('on', on); b.setAttribute('aria-checked', String(on)); });
    save(key, { [key]: v });
  };
  ACT.chip = (el) => {
    const n = el.dataset.n, key = 'clipboard_exclusions.' + n;
    if (S.pend[key]) return;
    const cur = Object.assign({ password: true, otp: true, card: true }, S.s.clipboard_exclusions);
    const old = !!cur[n], nv = !old;
    el.classList.toggle('on', nv); el.setAttribute('aria-checked', String(nv));
    // 只发改动的这一项（服务端按项合并），回滚也只回这一项：连点两个胶囊时互不覆盖
    const put = (v) => { S.s.clipboard_exclusions = Object.assign({ password: true, otp: true, card: true }, S.s.clipboard_exclusions, { [n]: v }); };
    save(key, { clipboard_exclusions: { [n]: nv } }, { apply: () => put(nv), revert: () => put(old) });
  };
  ACT.rmdir = (el) => {
    const i = +el.dataset.i, dirs = S.s.watch_dirs.slice();
    dirs.splice(i, 1);
    save('watch_dirs', { watch_dirs: dirs });
  };
  ACT.adddir = async () => {
    if (S.picking) return;
    S.picking = true; clearErr('watch_dirs'); render();
    const r = await api('/api/watch-dirs/pick', 'POST', {});
    S.picking = false;
    if (r.ok) applyServer(r.data.settings);
    else if (!(r.data && r.data.cancelled)) setErr('watch_dirs', msgOf(r, '没能添加文件夹'));
    render();
  };

  ACT.rec = async (el) => {
    if (S.rec) return;
    const a = el.dataset.a, token = ++S.recSeq, k = 'hotkeys.' + a;
    S.rec = { action: a, state: 'recording', token };
    S.hkNote = []; clearErr(k); render();
    const r = await api('/api/hotkey/record', 'POST', { action: a });
    if (!S.rec || S.rec.token !== token) return;
    if (!r.ok) { endRec(msgOf(r, '没能开始录制，稍后再试')); return; }
    pollRec(token);
  };
  ACT['rec-wait'] = () => {};
  ACT.resolve = async (el) => {
    const rec = S.rec;
    if (!rec || rec.state !== 'conflict' || rec.busy) return;
    const decision = el.dataset.d, a = rec.action, k = 'hotkeys.' + a;
    rec.busy = true; render();
    const r = await api('/api/hotkey/record/resolve', 'POST', { decision });
    S.rec = null;
    if (decision === 'replace' && r.ok) {
      if (!applyServer(r.data.settings)) await loadSettings(true);
      S.hkNote = [];
      setFlash(k);
    } else if (!r.ok) {
      await loadSettings(true);
      setErr(k, msgOf(r, '没能完成，已恢复原值'));
    }
    render();
  };
  ACT['open-clip'] = async () => {
    await api('/api/clipboard-window/open', 'POST', {});
  };
  ACT['reset-capture'] = async () => {
    const r = await api('/api/settings/reset', 'POST', { scope: 'capture' });
    if (r.ok) { applyServer(r.data.settings || r.data); clearErr('x:reset-capture'); } else setErr('x:reset-capture', msgOf(r, '没能恢复默认，稍后再试'));
    render();
  };
  ACT['reset-keys'] = () => confirmSheet({
    title: '恢复默认快捷键？', body: '8 个快捷键回到默认组合和默认启用状态。<br>片段的快捷键不受影响，和它们撞键的默认动作会先停用。', ok: '恢复默认', okCls: 'danger-fill',
    run: async () => {
      const r = await api('/api/settings/reset', 'POST', { scope: 'hotkeys' });
      if (!r.ok) return { ok: false, message: msgOf(r, '没能恢复默认，稍后再试') };
      applyServer(r.data.settings || r.data); S.hkNote = r.data.hotkeys_disabled || []; return { ok: true };
    },
  });
  ACT['reset-all'] = () => confirmSheet({
    title: '恢复默认设置？', body: '截图、截后卡片和快捷键回到初始状态。<br>隐私选项、资料库、收录文件夹和已连接的 AI 保持不变。<br>撞了片段快捷键的默认动作会先停用。', ok: '恢复默认', okCls: 'danger-fill',
    run: async () => {
      const r = await api('/api/settings/reset', 'POST', { scope: 'all' });
      if (!r.ok) return { ok: false, message: msgOf(r, '没能恢复默认，稍后再试') };
      applyServer(r.data.settings || r.data); S.hkNote = r.data.hotkeys_disabled || []; return { ok: true };
    },
  });

  ACT['ai-retry'] = async () => { S.ai = null; render(); await loadAI(); render(); };
  ACT['pair-open'] = () => {
    const defs = (S.ai && S.ai !== 'err' && S.ai.default_scopes) || DEFAULT_SCOPES;
    openSheet({ type: 'pair', name: 'Claude Desktop', mode: 'smart', scopes: defs.slice(), busy: false, err: '' }, '#sheet input');
  };
  ACT['pair-mode'] = (el) => { S.sheet.mode = el.dataset.v; S.sheet.err = ''; renderSheet(); };
  ACT['pair-scope'] = (el) => {
    const sc = S.sheet.scopes, i = sc.indexOf(el.dataset.v);
    if (i >= 0) sc.splice(i, 1); else sc.push(el.dataset.v);
    S.sheet.err = ''; renderSheet();
  };
  ACT['pair-go'] = async () => {
    const sh = S.sheet;
    if (!sh || sh.type !== 'pair' || sh.busy) return;
    const scopes = sh.mode === 'smart' ? ((S.ai && S.ai !== 'err' && S.ai.default_scopes) || DEFAULT_SCOPES) : sh.scopes.slice();
    if (!scopes.length) return;
    const name = (sh.name || '').trim() || '我的 AI 助手';
    sh.busy = true; sh.err = ''; renderSheet();
    const r = await api('/api/ai/pair', 'POST', { name, scopes });
    if (S.sheet !== sh) return;
    if (!r.ok) { sh.busy = false; sh.err = msgOf(r, '没能生成连接配置，稍后再试'); renderSheet(); return; }
    S.sheet = { type: 'config', name: (r.data.client && r.data.client.name) || name, mcp: r.data.mcp, http: r.data.http, fmt: 'mcp', copied: '' };
    renderSheet();
    const d = $('#sheet [data-f="sheet:done"]'); if (d) d.focus({ preventScroll: true });
    loadAI().then(renderIfChanged);
  };
  ACT['cfg-fmt'] = (el) => { S.sheet.fmt = el.dataset.v; S.sheet.copied = ''; renderSheet(); };
  ACT['cfg-copy'] = async () => {
    const sh = S.sheet; if (!sh || sh.type !== 'config') return;
    const text = cfgText(sh);
    let how = '';
    try { await navigator.clipboard.writeText(text); how = 'ok'; } catch (e) { how = ''; }
    if (!how) {
      const c = $('#cfg-code');
      if (c) {
        const range = document.createRange(); range.selectNodeContents(c);
        const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
        let ok = false; try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
        how = ok ? 'ok' : 'sel';
      }
    }
    sh.copied = how; if (how) sh.didCopy = true; renderSheet();
    if (how === 'sel') { const c = $('#cfg-code'); if (c) { const range = document.createRange(); range.selectNodeContents(c); const s2 = window.getSelection(); s2.removeAllRanges(); s2.addRange(range); } }
    setTimeout(() => { if (S.sheet === sh && sh.copied === how) { sh.copied = ''; renderSheet(); } }, 1800);
  };
  ACT.revoke = (el) => {
    const id = +el.dataset.id, c = (S.ai && S.ai.clients || []).find((x) => x.id === id);
    confirmSheet({
      title: `撤销「${(c && c.name) || 'AI'}」的访问？`, body: '撤销后，该 AI 将不能继续读取或整理你的 Shotbox 输入。', ok: '撤销访问', okCls: 'danger-fill',
      run: async () => {
        const r = await api(`/api/ai/clients/${id}/revoke`, 'POST', {});
        await loadAI();
        return r.ok ? { ok: true } : { ok: false, message: msgOf(r, '没能撤销，稍后再试') };
      },
    });
  };

  ACT['open-perm'] = async (el) => {
    const r = await api('/api/permissions/open', 'POST', { pane: el.dataset.pane });
    if (!r.ok) { setErr('x:perm-' + el.dataset.pane, msgOf(r, '没能打开系统设置')); render(); }
  };
  ACT.reveal = async () => {
    const r = await api('/api/reveal-data', 'POST', {});
    if (!r.ok) { setErr('x:reveal', msgOf(r, '没能在访达中显示')); render(); }
  };
  ACT.rescan = async () => {
    if (S.rescanning) return;
    const r = await api('/api/rescan', 'POST', {});
    if (!r.ok) { setErr('x:rescan', msgOf(r, '没能开始扫描')); render(); return; }
    S.rescanning = true; render();
    setTimeout(() => { S.rescanning = false; if (S.page === 'privacy') render(); }, 4000);
  };
  ACT['ocr-start'] = () => confirmSheet({
    title: '重新识别全部文字？', ok: '开始识别', okCls: 'pri',
    body: '用当前引擎重新识别全部截图文字，开始前自动备份截图库。<br>已有标题、分类和标签保持不变，过程中可随时暂停。<br>新识别出的文字可能让截图加入对应的智能合集。',
    run: async () => {
      const r = await api('/api/ocr-rebuild/start', 'POST', {});
      if (!r.ok) return { ok: false, message: msgOf(r, '没能开始，稍后再试') };
      await loadOcr(); return { ok: true };
    },
  });
  async function ocrSimple(action) {
    clearErr('x:ocr');
    const r = await api('/api/ocr-rebuild/' + action, 'POST', {});
    if (!r.ok) setErr('x:ocr', msgOf(r, '没能完成，稍后再试'));
    await loadOcr(); render();
  }
  ACT['ocr-pause'] = () => ocrSimple('pause');
  ACT['ocr-resume'] = () => ocrSimple('resume');
  ACT['ocr-cancel'] = () => confirmSheet({
    title: '取消重新识别？', body: '已重新识别的截图保留新文字，其余保持原样。', cancel: '返回', ok: '取消识别', okCls: 'danger-fill',
    run: async () => {
      const r = await api('/api/ocr-rebuild/cancel', 'POST', {});
      await loadOcr();
      return r.ok ? { ok: true } : { ok: false, message: msgOf(r, '没能取消，稍后再试') };
    },
  });

  ACT['check-update'] = async () => {
    if (S.updating) return;
    S.updating = true; render();
    await api('/api/check-update', 'POST', {});
    setTimeout(() => { S.updating = false; if (S.page === 'about') render(); }, 2000);
  };
  ACT['open-url'] = async (el) => { await api('/api/open-url', 'POST', { url: el.dataset.url }); };
  ACT['fam-open'] = async (el) => { await api('/api/family/event', 'POST', { event: 'click', key: el.dataset.key, primary: el.dataset.primary === '1' }); };   // 链接由服务端按自己挑的那份打开，不信前端
  ACT['fam-more'] = (el) => {
    S.famOpen = !S.famOpen;
    if (S.famOpen) api('/api/family/event', 'POST', { event: 'expanded' });
    render();
  };
  function famMenuClose() { const m = $('#fam-menu'); if (m) m.remove(); }
  document.addEventListener('contextmenu', (e) => {
    const el = e.target.closest && e.target.closest('.fam[data-key]');
    famMenuClose();
    if (!el) return;
    e.preventDefault();
    const T = FAM_TXT[S.famLang] || FAM_TXT.zh, key = el.dataset.key;
    const m = document.createElement('div');
    m.id = 'fam-menu'; m.className = 'fam-menu'; m.setAttribute('role', 'menu');
    m.style.left = Math.min(e.clientX, window.innerWidth - 150) + 'px'; m.style.top = Math.min(e.clientY, window.innerHeight - 44) + 'px';
    m.innerHTML = `<button role="menuitem" data-act="fam-dismiss" data-key="${esc(key)}">${esc(T.dismiss)}</button>`;
    document.body.appendChild(m);
    m.querySelector('button').focus({ preventScroll: true });
  });
  document.addEventListener('click', () => { famMenuClose(); }, true);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') famMenuClose(); }, true);
  ACT['fam-dismiss'] = async (el) => {
    famMenuClose();
    await api('/api/family/event', 'POST', { event: 'dismiss', key: el.dataset.key });
    await loadFamily();
    render();
  };
  ACT.reload = async () => { await refresh(true); };

  ACT['sheet-close'] = () => {
    if (S.sheet && S.sheet.type === 'config') { loadAI().then(renderIfChanged); }
    closeSheet();
  };
  ACT['sheet-ok'] = async () => {
    const sh = S.sheet;
    if (!sh || sh.type !== 'confirm' || sh.busy) return;
    sh.busy = true; sh.err = ''; renderSheet();
    const r = await sh.run();
    if (S.sheet !== sh) return;
    if (r.ok) { closeSheet(); render(); } else { sh.busy = false; sh.err = r.message || '没能完成，稍后再试'; renderSheet(); }
  };
  ACT.scrim = (el, e) => {
    if (e.target !== el || !S.sheet || S.sheet.type === 'config') return;
    closeSheet();
  };

  /* ================= 事件 ================= */
  document.addEventListener('click', (e) => {
    const el = e.target.closest('[data-act]');
    if (!el || el.disabled) return;
    const fn = ACT[el.dataset.act];
    if (fn) fn(el, e);
  });

  document.addEventListener('change', (e) => {
    const el = e.target;
    if (!el.matches || !el.matches('select[data-act="select"]')) return;
    const row = el.closest('[data-key]'); if (!row) return;
    save(row.dataset.key, { [row.dataset.key]: +el.value });
  });

  document.addEventListener('input', (e) => {
    const el = e.target;
    if (el.matches && el.matches('input[data-act="pair-name"]') && S.sheet) S.sheet.name = el.value;
  });

  async function commitEmail(el) {
    if (S.rendering || !S.s) return;
    const v = el.value.trim();
    if (v === (S.s.optin_email || '')) return;
    const old = S.s.optin_email || '';
    const ok = await save('optin_email', { optin_email: v }, { apply: () => { S.s.optin_email = v; }, revert: () => { S.s.optin_email = old; } });
    if (ok) { setFlash('optin_email'); render(); }
  }
  document.addEventListener('focusout', (e) => {
    if (e.target.matches && e.target.matches('input[data-act="email"]')) commitEmail(e.target);
  });

  function trapTab(e) {
    const f = $$('#sheet button:not(:disabled), #sheet input:not(:disabled), #sheet [tabindex="0"]').filter((n) => n.offsetParent !== null && n.tabIndex >= 0);
    if (!f.length) return;
    const i = f.indexOf(document.activeElement);
    const j = e.shiftKey ? (i <= 0 ? f.length - 1 : i - 1) : (i < 0 || i === f.length - 1 ? 0 : i + 1);
    e.preventDefault(); f[j].focus();
  }

  document.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    const t = e.target;
    if (e.key === 'Escape') {
      if (S.sheet) {
        e.preventDefault();
        if (S.sheet.type !== 'config') { closeSheet(); return; }
        // 连接配置里的密钥只显示一次：还没复制过时 Esc 不直接关，只把焦点移到「完成」，由用户明确确认
        if (S.sheet.didCopy) { ACT['sheet-close'](); return; }
        const d = $('#sheet [data-f="sheet:done"]'); if (d) d.focus({ preventScroll: true });
        return;
      }
      if (S.rec && S.rec.state === 'conflict') { e.preventDefault(); cancelConflict(); return; }
      if (S.rec) return;   // 录制中 Esc 由原生层处理
      if (t.matches && t.matches('input[data-act="email"]')) { e.preventDefault(); t.value = S.s.optin_email || ''; t.blur(); return; }
      if (t.matches && t.matches('input, select')) return;
      e.preventDefault();
      api('/api/settings-window/close', 'POST', {});
      return;
    }
    if (e.key === 'Tab' && S.sheet) { trapTab(e); return; }
    if (e.key === 'Enter' && t.matches) {
      if (t.matches('input[data-act="email"]')) { e.preventDefault(); t.blur(); return; }
      if (t.matches('input[data-act="pair-name"]')) { e.preventDefault(); ACT['pair-go'](); return; }
    }
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && t.closest && t.closest('.side a[data-k]')) {
      const links = $$('.side a[data-k]'), i = links.indexOf(t.closest('a'));
      const j = Math.max(0, Math.min(links.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)));
      e.preventDefault(); links[j].focus(); location.hash = links[j].dataset.k;
      return;
    }
    const g = t.closest && t.closest('[role="radiogroup"]');
    if (g && (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'ArrowUp' || e.key === 'ArrowDown')) {
      const items = $$('[role="radio"]', g).filter((n) => !n.disabled), i = items.indexOf(t.closest('[role="radio"]'));
      if (i < 0) return;
      const d = e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 1;
      const n = items[(i + d + items.length) % items.length];
      e.preventDefault(); n.focus(); n.click();
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) cancelConflict(); else { S.famCounted = false; S.famReload = true; refresh(true); }
    syncTimers();
  });

  /* ================= 导航与启动 ================= */
  function setPage(k) {
    if (S.page === 'keys' && k !== 'keys') { cancelConflict(); S.hkNote = []; }
    if (S.sheet) { S.sheet = null; setInert(false); renderSheet(); }
    S.page = k;
    lsSet(LS_PAGE, k);
    $('#scroll').scrollTop = 0;
    render();
    loadPageData(true).then(renderIfChanged);
  }
  function onHash() {
    const k = location.hash.slice(1);
    if (PAGES.indexOf(k) >= 0 && k !== S.page) setPage(k);
  }
  window.addEventListener('hashchange', onHash);

  window.__sbRefresh = () => refresh(true);

  (function init() {
    const h = location.hash.slice(1), last = lsGet(LS_PAGE);
    S.page = PAGES.indexOf(h) >= 0 ? h : (PAGES.indexOf(last) >= 0 ? last : 'general');
    if (location.hash.slice(1) !== S.page) { try { history.replaceState(null, '', '#' + S.page); } catch (e) { /* 忽略 */ } }
    render();
    refresh(true);
    setInterval(() => { if (!document.hidden) refresh(false); }, 5000);
  })();
})();
