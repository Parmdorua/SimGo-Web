/* SimGo 3.0 控制台前端逻辑（原生 JS，无第三方依赖）
 * 4 个底部标签：拨号 / 最近通话 / 消息 / 仪表盘
 * 仪表盘集成：合并大卡片（每卡可展开详情与计数）、开关机（启用/停用，含模组飞行模式）操作反馈日志、
 *             通知设置（通道 / 全局默认规则 / 每卡单独规则 / 变量插入 / 预览 / 测试 / 通知记录）、系统信息
 */
(function () {
  'use strict';

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
  var LS_DEVICE = 'simgo.device';

  var VIEW_TITLES = {
    dial: ['拨号', '选卡 · 网页电话'],
    calls: ['最近通话', '录音 · 未接'],
    sms: ['消息', '短信会话 · 发送'],
    dash: ['仪表盘', '号码卡 · 通知 · 系统']
  };

  var S = {
    view: 'dial',
    status: null,
    sims: [],
    selectedDevice: '',
    lastStatusOk: null,
    callState: { mode: 'idle', deviceIndex: 0 },
    calls: { filter: 'all', device: '', items: [], selectMode: false, selected: {}, loadedOnce: false, loading: false },
    sms: { device: '', threads: [], threadSig: '', current: '', messages: [], msgSig: '', sendDevice: '', sendDeviceManual: false, selectMode: false, selectedThreads: {} },
    dash: { liveSig: {}, open: {} },
    notify: {
      loaded: false,
      config: { channels: [], default_rules: {}, sim_rules: {} },
      events: [], vars: [], defaultWebhookBody: '', version: 0
    },
    auth: { required: true, user: '', ok: false, checking: true },
    push: { loaded: false, supported: false, enabled: false, subscriptions: 0, vapid: '', busy: false, perm: 'default', localSub: null },
    appStarted: false,
    lastRuleInput: null
  };

  // ------------------------------------------------------------------
  // 基础工具
  // ------------------------------------------------------------------
  function esc(v) {
    return String(v === undefined || v === null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function pad2(n) { return (n < 10 ? '0' : '') + n; }
  function clone(o) { return JSON.parse(JSON.stringify(o)); }
  function nowClock() { var d = new Date(); return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds()); }
  function startOfDay(d) { var x = new Date(d.getTime()); x.setHours(0, 0, 0, 0); return Math.round(x.getTime() / 1000); }

  function fmtSmart(ts) {
    if (!ts) return '';
    var d = new Date(Number(ts) * 1000);
    if (isNaN(d.getTime())) return '';
    var now = new Date();
    var hm = pad2(d.getHours()) + ':' + pad2(d.getMinutes());
    var ds = startOfDay(d);
    if (ds === startOfDay(now)) return '今天 ' + hm;
    var yd = new Date(now.getTime()); yd.setDate(yd.getDate() - 1);
    if (ds === startOfDay(yd)) return '昨天 ' + hm;
    var md = (d.getMonth() + 1) + '/' + d.getDate();
    if (d.getFullYear() !== now.getFullYear()) return d.getFullYear() + '/' + md + ' ' + hm;
    return md + ' ' + hm;
  }

  function fmtClockOnly(ts) {
    if (!ts) return '';
    var d = new Date(Number(ts) * 1000);
    if (isNaN(d.getTime())) return '';
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
  }

  function fmtDur(sec) {
    sec = Math.max(0, Number(sec) || 0);
    if (sec < 60) return sec + ' 秒';
    var m = Math.floor(sec / 60);
    return m + ' 分 ' + pad2(sec % 60) + ' 秒';
  }

  function fmtBytes(n) {
    n = Math.max(0, Number(n) || 0);
    if (n < 1024) return Math.round(n) + ' B';
    var kb = n / 1024;
    if (kb < 1024) return (kb < 10 ? kb.toFixed(2) : kb.toFixed(1)) + ' KB';
    var mb = kb / 1024;
    if (mb < 1024) return (mb < 10 ? mb.toFixed(2) : mb.toFixed(1)) + ' MB';
    var gb = mb / 1024;
    return (gb < 10 ? gb.toFixed(2) : gb.toFixed(1)) + ' GB';
  }

  function fmtSince(ts) {
    if (!ts) return '';
    var diff = Math.max(0, Math.floor(Date.now() / 1000 - Number(ts)));
    if (diff < 60) return '刚刚';
    var m = Math.floor(diff / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
    if (h < 1) return m + ' 分钟';
    if (d < 1) return h + ' 小时 ' + (m % 60) + ' 分';
    return d + ' 天 ' + (h % 24) + ' 小时';
  }

  function fmtUptime(text) {
    if (!text) return '';
    var out = [];
    var m;
    if ((m = /(\d+)\s*day/.exec(text))) out.push(m[1] + ' 天');
    if ((m = /(\d+)\s*hour/.exec(text))) out.push(m[1] + ' 小时');
    if ((m = /(\d+)\s*minute/.exec(text))) out.push(m[1] + ' 分');
    if (!out.length && (m = /(\d+)\s*second/.exec(text))) out.push(m[1] + ' 秒');
    return out.length ? out.join(' ') : text;
  }

  function clientNorm(raw) {
    var s = String(raw || '').replace(/[^\d+]/g, '');
    if (s.indexOf('+86') === 0) s = s.slice(3);
    else if (/^86\d{11}$/.test(s)) s = s.slice(2);
    return s;
  }

  // 显示用号码：国内号码默认隐藏 +86（/0086）前缀，+8613800138000 → 13800138000；
  // 其它国家/地区区号（+852 等）与短号原样显示。
  function dispPhone(raw) {
    var s = String(raw === undefined || raw === null ? '' : raw).trim();
    if (!s) return '';
    var t = s.replace(/^(?:\+86|0086)[\s-]*/, '');
    return t || s;
  }

  // ------------------------------------------------------------------
  // Toast / 请求 / 弹窗 / 复制
  // ------------------------------------------------------------------
  var toastTimer = null;
  function toast(msg, isError) {
    var node = $('#toast');
    if (!node) return;
    node.textContent = String(msg === undefined || msg === null ? '' : msg);
    node.className = 'toast show' + (isError ? ' error' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { node.className = 'toast'; }, isError ? 5200 : 3200);
  }
  window.SimgoUI = { toast: toast };

  async function api(path, options) {
    var opts = Object.assign({ cache: 'no-store', credentials: 'same-origin' }, options || {});
    var res = await fetch(path, opts);
    var data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (res.status === 401) {
      handleApiUnauthorized();
      throw new Error('登录已过期，请重新登录');
    }
    if (!res.ok) throw new Error((data && data.error) || ('请求失败 HTTP ' + res.status));
    if (data === null) throw new Error('服务器返回内容无法解析');
    return data;
  }
  function post(path, body) {
    return api(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    });
  }

  var modalResolve = null;
  function openModal(opts) {
    return new Promise(function (resolve) {
      var bd = $('#modalBackdrop');
      var title = $('#modalTitle');
      var msg = $('#modalMessage');
      var pre = $('#modalPre');
      var ok = $('#modalOk');
      var cancel = $('#modalCancel');
      if (modalResolve) { try { modalResolve(false); } catch (e) { /* ignore */ } modalResolve = null; }
      modalResolve = resolve;
      title.textContent = opts.title || '提示';
      if (opts.message) { msg.textContent = opts.message; msg.hidden = false; } else { msg.textContent = ''; msg.hidden = true; }
      if (opts.pre) { pre.textContent = opts.pre; pre.hidden = false; } else { pre.textContent = ''; pre.hidden = true; }
      ok.textContent = opts.okText || '确定';
      ok.className = 'btn ' + (opts.danger ? 'danger' : 'primary');
      cancel.hidden = !!opts.hideCancel;
      cancel.textContent = opts.cancelText || '取消';
      bd.hidden = false;
      function done(val) {
        if (!modalResolve) return;
        modalResolve = null;
        bd.hidden = true;
        ok.onclick = null; cancel.onclick = null; bd.onclick = null;
        resolve(val);
      }
      ok.onclick = function () { done(true); };
      cancel.onclick = function () { done(false); };
      bd.onclick = function (ev) { if (ev.target === bd) done(false); };
    });
  }
  function confirmDialog(title, message, okText, danger) {
    return openModal({ title: title, message: message, okText: okText || '确定', cancelText: '取消', danger: !!danger });
  }
  function alertDialog(title, message, pre) {
    return openModal({ title: title, message: message, pre: pre, okText: '知道了', hideCancel: true });
  }

  function copyText(text) {
    function fallback() {
      try {
        var ta = document.createElement('textarea');
        ta.value = text;
        ta.setAttribute('readonly', '');
        ta.style.position = 'fixed';
        ta.style.top = '0';
        ta.style.left = '0';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        ta.setSelectionRange(0, text.length);
        var ok = document.execCommand('copy');
        document.body.removeChild(ta);
        return ok;
      } catch (e) { return false; }
    }
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(function () { return true; }).catch(function () { return fallback(); });
    }
    return Promise.resolve(fallback());
  }

  // ------------------------------------------------------------------
  // 号码卡辅助
  // ------------------------------------------------------------------
  function simByDevice(dev) {
    for (var i = 0; i < S.sims.length; i++) if (S.sims[i].device === dev) return S.sims[i];
    return null;
  }
  function devIndex(dev) {
    var m = /^quectel(\d+)$/.exec(String(dev || ''));
    return m ? Number(m[1]) : 0;
  }
  function devTag(dev) {
    var sim = simByDevice(dev);
    if (sim && sim.alias) return sim.alias;
    return '卡' + (devIndex(dev) + 1);
  }
  function devLabel(dev) {
    var sim = simByDevice(dev);
    var n = '卡' + (devIndex(dev) + 1);
    if (!sim) return dev || n;
    if (sim.alias && sim.number) return n + ' · ' + sim.alias + '（' + dispPhone(sim.number) + '）';
    if (sim.alias) return n + ' · ' + sim.alias;
    if (sim.number) return n + ' · ' + dispPhone(sim.number);
    return n;
  }
  function ledgers(rows) {
    return '<div class="ledger">' + rows.join('') + '</div>';
  }
  function ledgerRow(k, v, cls) {
    return '<div class="ledger-row"><span class="ledger-k">' + esc(k) + '</span><span class="ledger-v' + (cls ? ' ' + cls : '') + '">' + v + '</span></div>';
  }
  function powerIsOn(sim) {
    return !!sim && sim.enabled !== false && !sim.stopped && sim.state !== 'Stopped';
  }

  // 顶部状态：
  // 第一行 AS 服务状态；第二行“在线号卡数 / 总号卡数”与“在线模组数 / 总模组数”并排（分机状态移到各卡展开明细里）
  function renderTop(st) {
    var a = $('#chipAsterisk');
    if (a) {
      if (st.asterisk_ok) { a.textContent = 'Asterisk 正常'; a.className = 'chip ok'; }
      else { a.textContent = 'Asterisk 未就绪'; a.className = 'chip bad'; }
    }
    var sims = S.sims || [];
    var total = sims.length;
    var onlineSims = sims.filter(function (s) { return s.online; }).length;
    var onlineMods = sims.filter(function (s) { return s.online; }).length;
    var tone = total === 0 ? 'warn' : (onlineSims === total ? 'ok' : (onlineSims === 0 ? 'bad' : 'warn'));
    var cs = $('#chipSims');
    if (cs) {
      cs.textContent = '号卡 ' + onlineSims + '/' + total;
      cs.className = 'chip ' + tone;
      cs.title = '在线号卡 ' + onlineSims + ' 张 / 共 ' + total + ' 张';
    }
    var cm = $('#chipModems');
    if (cm) {
      cm.textContent = '模组 ' + onlineMods + '/' + total;
      cm.className = 'chip ' + tone;
      cm.title = '在线模组 ' + onlineMods + ' 个 / 共 ' + total + ' 个（已关机 / 飞行模式不计入在线）';
    }
  }

  function setBadge(sel, n) {
    var el = $(sel);
    if (!el) return;
    if (n > 0) { el.textContent = n > 99 ? '99+' : String(n); el.hidden = false; }
    else { el.hidden = true; }
  }
  function updateBadges() {
    var u = 0, m = 0;
    S.sims.forEach(function (s) {
      u += (s.unread && s.unread.all) || 0;
      m += (s.missed && s.missed.all) || 0;
    });
    setBadge('#tabBadgeCalls', m);
    setBadge('#tabBadgeSms', u);
  }

  // ------------------------------------------------------------------
  // 拨号页：号码卡横向卡片
  // ------------------------------------------------------------------
  // 胶囊状态标签：左段是标签名（白底），右段是状态（深色底）
  function statPill(name, value, tone) {
    return '<span class="stat-pill' + (tone ? ' ' + tone : '') + '"><span class="sp-k">' + esc(name) + '</span><span class="sp-v">' + esc(value) + '</span></span>';
  }

  function simProvider(sim) {
    if (!sim) return '未知运营商';
    return sim.provider_cn || (sim.provider && sim.provider !== 'NONE' ? sim.provider : '未知运营商');
  }
  function simAliasText(sim) {
    if (!sim) return '';
    return String(sim.alias || '').trim();
  }
  function isSimStopped(sim) {
    return !!sim && (!!sim.stopped || sim.enabled === false);
  }
  // 运营商标签配色：电信蓝 / 联通红 / 移动绿
  function providerCSS(sim) {
    var p = String((sim && (sim.provider_cn || sim.provider)) || '');
    if (/电信|telecom/i.test(p)) return 'op-ct';
    if (/联通|unicom/i.test(p)) return 'op-cu';
    if (/移动|mobile/i.test(p)) return 'op-cm';
    return 'op-other';
  }

  // 模组状态（与号卡状态相互独立）：
  // 停用 = 驱动停止 + 模组 AT+CFUN=4 飞行模式 → 模组显示“飞行模式”；正常时同步通道状态（就绪 / 通话中 / 振铃等）
  function modemStatusInfo(sim) {
    if (!sim) return { text: '未知', tone: 'muted' };
    if (isSimStopped(sim)) return { text: '飞行模式', tone: 'off' };
    var st = sim.state || '';
    var map = {
      'Free': '就绪', 'Ready': '就绪', 'Active': '通话中', 'Ring': '振铃', 'Dialing': '拨号中',
      'Waiting': '等待', 'GSM not registered': '未注册', 'Not connected': '未连接',
      'Not initialized': '未初始化', 'Stopped': '飞行模式', 'Unknown': '未知'
    };
    if (map[st]) {
      var busy = (st === 'Active' || st === 'Ring' || st === 'Dialing' || st === 'Waiting');
      return { text: map[st], tone: busy ? 'busy' : ((st === 'Free' || st === 'Ready') ? 'ok' : 'off') };
    }
    return { text: sim.state_cn || '未知', tone: 'off' };
  }

  // 号码卡状态：在线 / 通话中 / 已关机（停用）
  function numberStatusInfo(sim) {
    if (!sim) return { text: '未知', tone: 'off' };
    if (isSimStopped(sim)) return { text: '已关机', tone: 'off' };
    var cs = S.callState || {};
    if ((cs.mode === 'active' || cs.mode === 'calling') && Number(cs.deviceIndex) === devIndex(sim.device)) {
      return { text: cs.mode === 'active' ? '通话中' : '呼叫中', tone: 'busy' };
    }
    var st = sim.state || '';
    if (st === 'Active' || st === 'Dialing' || st === 'Waiting') return { text: '通话中', tone: 'busy' };
    if (st === 'Ring') return { text: '响铃', tone: 'busy' };
    if (sim.online) return { text: '在线', tone: 'ok' };
    if (sim.state_cn) return { text: String(sim.state_cn).split('（')[0] || '离线', tone: 'warn' };
    return { text: '离线', tone: 'off' };
  }
  function numberStatusClass(tone) {
    if (tone === 'ok') return 'st-online';
    if (tone === 'busy' || tone === 'warn') return 'st-busy';
    return 'st-off';
  }

  var stripSig = '';
  function renderSimStrip() {
    var box = $('#simStrip');
    if (!box) return;
    var sig = JSON.stringify(S.sims.map(function (s) {
      return [s.device, s.alias, s.number, s.name, s.provider_cn, s.provider, s.online, s.enabled, s.stopped, s.state_cn, s.state];
    })) + '|' + S.selectedDevice + '|' + (S.callState ? S.callState.mode + ':' + S.callState.deviceIndex : '');
    if (sig === stripSig) return;
    stripSig = sig;
    if (!S.sims.length) {
      box.innerHTML = '<div class="sim-chip empty">未检测到号码卡（Asterisk 未就绪或无模组）</div>';
      return;
    }
    box.innerHTML = S.sims.map(function (s) {
      var sel = s.device === S.selectedDevice;
      var alias = simAliasText(s);
      var num = dispPhone(s.number) || '—';
      var ns = numberStatusInfo(s);
      var ms = modemStatusInfo(s);
      return '<button type="button" class="sim-chip' + (sel ? ' selected' : '') + '" data-device="' + esc(s.device) + '" role="tab" aria-selected="' + (sel ? 'true' : 'false') + '">' +
        '<span class="chip-head">' +
        '<span class="op-tag ' + providerCSS(s) + '">' + esc(simProvider(s)) + '</span>' +
        '<span class="st-tag ' + numberStatusClass(ns.tone) + '"><i></i>' + esc(ns.text) + '</span>' +
        '</span>' +
        '<span class="chip-num">' + esc(num) + '</span>' +
        '<span class="chip-foot">' + statPill('模组', ms.text, ms.tone) +
        (alias ? '<span class="chip-alias">' + esc(alias) + '</span>' : '') +
        '</span>' +
        '</button>';
    }).join('');
  }

  function selectDevice(dev) {
    if (!dev || dev === S.selectedDevice) return;
    S.selectedDevice = dev;
    try { localStorage.setItem(LS_DEVICE, dev); } catch (e) { /* ignore */ }
    stripSig = '';
    renderSimStrip();
    updateDialTarget();
  }

  function updateDialTarget() {
    if (window.SimgoCall && window.SimgoCall.setDevice) {
      window.SimgoCall.setDevice(devIndex(S.selectedDevice || 'quectel0'));
    }
    var blocked = '';
    var sim = simByDevice(S.selectedDevice);
    if (sim) {
      var label = '卡' + (devIndex(sim.device) + 1) + (sim.alias ? '（' + sim.alias + '）' : '');
      var st = sim.state || '';
      if (isSimStopped(sim)) {
        blocked = label + ' 已关机，无法拨打电话。请先到「仪表盘」点击「启用」并等待就绪后再拨。';
      } else if (S.status && S.status.asterisk_ok && st && st !== 'Unknown' && !sim.online) {
        blocked = label + ' 当前状态：' + (sim.state_cn || st) + '，暂时无法拨出。请等待注册网络或检查信号。';
      }
    } else if (S.status && !S.status.asterisk_ok) {
      blocked = 'Asterisk 未就绪，暂时无法拨号';
    }
    if (window.SimgoCall && window.SimgoCall.setBlocked) window.SimgoCall.setBlocked(blocked);
    var box = $('#dialBlocked');
    if (box) {
      box.hidden = !blocked;
      var bt = $('#dialBlockedText');
      if (bt) bt.textContent = blocked;
    }
  }

  // 下拉框（通话按卡筛选 / 短信按卡筛选 / 短信发送卡）
  var selectSig = '';
  function refreshSelects() {
    var sig = S.sims.map(function (s) { return s.device + '|' + (s.alias || '') + '|' + (s.number || ''); }).join(';');
    if (sig === selectSig) return;
    selectSig = sig;
    var allHtml = '<option value="">全部号码</option>' + S.sims.map(function (s) {
      return '<option value="' + esc(s.device) + '">' + esc(devLabel(s.device)) + '</option>';
    }).join('');
    var cd = $('#callsDevice');
    if (cd) {
      if (S.calls.device && !simByDevice(S.calls.device)) S.calls.device = '';
      cd.innerHTML = allHtml;
      cd.value = S.calls.device || '';
    }
    var sd = $('#smsDevice');
    if (sd) {
      if (S.sms.device && !simByDevice(S.sms.device)) S.sms.device = '';
      sd.innerHTML = allHtml;
      sd.value = S.sms.device || '';
    }
    var ss = $('#smsSendDevice');
    if (ss) {
      ss.innerHTML = S.sims.map(function (s) {
        return '<option value="' + esc(s.device) + '">' + esc(devLabel(s.device)) + '</option>';
      }).join('');
      var want = S.sms.sendDevice || S.selectedDevice || (S.sims[0] && S.sims[0].device) || '';
      if (S.sims.some(function (s) { return s.device === want; })) ss.value = want;
    }
  }

  // ------------------------------------------------------------------
  // 状态轮询
  // ------------------------------------------------------------------
  async function loadStatus(force) {
    try {
      var st = await api('/api/status' + (force ? '?_=' + Date.now() : ''));
      S.status = st;
      S.sims = Array.isArray(st.sims) ? st.sims : [];
      var verEl = $('#dashVersion'); if (verEl) verEl.textContent = 'SimGo v' + (st.version || '');
      var exists = S.sims.some(function (s) { return s.device === S.selectedDevice; });
      if (!exists) {
        var saved = '';
        try { saved = localStorage.getItem(LS_DEVICE) || ''; } catch (e) { /* ignore */ }
        if (saved && S.sims.some(function (s) { return s.device === saved; })) S.selectedDevice = saved;
        else S.selectedDevice = S.sims.length ? S.sims[0].device : '';
        try { if (S.selectedDevice) localStorage.setItem(LS_DEVICE, S.selectedDevice); } catch (e) { /* ignore */ }
      }
      S.lastStatusOk = true;
      renderTop(st);
      renderSimStrip();
      refreshSelects();
      updateDialTarget();
      renderDashLive();
      renderSys();
      updateBadges();
    } catch (e) {
      var firstFail = S.lastStatusOk !== false;
      S.lastStatusOk = false;
      var a = $('#chipAsterisk'); if (a) { a.textContent = '状态获取失败'; a.className = 'chip bad'; }
      var cs1 = $('#chipSims'); if (cs1) { cs1.textContent = '号卡 —'; cs1.className = 'chip bad'; }
      var cm1 = $('#chipModems'); if (cm1) { cm1.textContent = '模组 —'; cm1.className = 'chip bad'; }
      if (firstFail) toast('状态获取失败：' + e.message, true);
    }
  }

  // ------------------------------------------------------------------
  // 最近通话
  // ------------------------------------------------------------------
  function callDispositionClass(c) {
    if (c.disposition === 'ANSWERED') return 'answered';
    if (c.disposition === 'NO ANSWER') return 'noanswer';
    if (c.disposition === 'FAILED' || c.disposition === 'CONGESTION' || c.disposition === 'BUSY') return 'failed';
    return 'other';
  }

  async function loadCalls(silent) {
    if (S.calls.loading) return;
    S.calls.loading = true;
    try {
      var q = '/api/calls?limit=200&filter=' + encodeURIComponent(S.calls.filter) +
        (S.calls.device ? '&device=' + encodeURIComponent(S.calls.device) : '');
      var data = await api(q);
      var items = data.calls || [];
      var visible = {};
      items.forEach(function (c) { visible[c.id] = true; });
      Object.keys(S.calls.selected).forEach(function (id) { if (!visible[id]) delete S.calls.selected[id]; });
      S.calls.items = items;
      S.calls.loadedOnce = true;
      renderCalls();
      // 未接来电：点开记录列表后消掉未接计数
      var unseen = items.filter(function (c) { return c.missed && !c.seen; }).map(function (c) { return c.id; });
      if (unseen.length) {
        items.forEach(function (c) { if (unseen.indexOf(c.id) >= 0) c.seen = true; });
        try {
          await post('/api/calls/seen', { ids: unseen });
          loadStatus();
        } catch (e) { /* 忽略，下次轮询重试 */ }
      }
    } catch (e) {
      if (!silent || !S.calls.loadedOnce) {
        var box = $('#callsList');
        if (box) box.innerHTML = '<div class="empty error">通话记录加载失败：' + esc(e.message) + '</div>';
      }
    } finally {
      S.calls.loading = false;
    }
  }

  var ICON_CALL = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h3l2 5-2.5 1.5a12 12 0 0 0 6 6L15 14l5 2v3a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2z"/></svg>';
  var ICON_SMS = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v11H9l-5 4V5z"/></svg>';
  var ICON_EDIT = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4l10-10-4-4L4 16v4z"/><path d="M13.5 5.5l4 4"/></svg>';

  function renderCalls() {
    var box = $('#callsList');
    if (!box) return;
    if (!S.calls.loadedOnce) { box.innerHTML = '<div class="empty">加载中…</div>'; updateCallsSelectionUI(); return; }
    var items = S.calls.items;
    if (!items.length) {
      box.innerHTML = '<div class="empty">' + (S.calls.filter === 'missed' ? '没有未接来电' : '暂无通话记录') + '</div>';
      updateCallsSelectionUI();
      return;
    }
    var html = '';
    items.forEach(function (c) {
      var checked = !!S.calls.selected[c.id];
      var badgeClass = c.dir === 'out' ? 'out' : (c.missed ? 'missed' : 'in');
      var badgeText = c.dir === 'out' ? '去电' : (c.missed ? '未接' : '来电');
      var meta = ['<span>' + esc(fmtSmart(c.start_ts)) + '</span>'];
      if (c.dir === 'out' || c.disposition === 'ANSWERED') meta.push('<span>时长 ' + esc(fmtDur(c.billsec || c.duration)) + '</span>');
      if (c.answer_ts) meta.push('<span>接通 ' + esc(fmtClockOnly(c.answer_ts)) + '</span>');
      if (c.rec_deleted && !c.has_recording) meta.push('<span>录音已删除</span>');
      html += '<div class="call-swipe' + (S.calls.selectMode ? ' select-mode' : '') + '" data-swipe-id="' + esc(c.id) + '">';
      html += '<div class="call-row" data-id="' + esc(c.id) + '">';
      if (S.calls.selectMode) html += '<input type="checkbox" class="call-check" data-id="' + esc(c.id) + '"' + (checked ? ' checked' : '') + ' aria-label="选择该记录">';
      html += '<div class="call-body">';
      html += '<div class="call-line1"><span class="badge ' + badgeClass + '">' + badgeText + '</span><strong class="peer">' + esc(dispPhone(c.peer) || '未知号码') + '</strong>' +
        '<span class="pill ' + callDispositionClass(c) + '">' + esc(c.disposition_text || c.disposition || '未知') + '</span>' +
        '<span class="dev-tag" title="' + esc((c.device || '') + ' · ' + devLabel(c.device)) + '">' + esc(devTag(c.device)) + '</span></div>';
      html += '<div class="call-meta">' + meta.join('') + '</div>';
      if (c.has_recording) {
        var url = '/api/recordings/audio/' + encodeURIComponent(c.recording);
        html += '<div class="rec-box"><div class="rec-bar">' +
          '<audio class="rec-audio" controls preload="none" src="' + esc(url) + '"></audio>' +
          '<button type="button" class="icon-btn rec-more" data-act="rec-menu-toggle" aria-label="录音操作" title="录音操作">⋯</button>' +
          '</div><div class="rec-menu" hidden>' +
          '<a class="rec-menu-item" href="' + esc(url) + '" download>下载录音</a>' +
          '<button type="button" class="rec-menu-item danger" data-act="call-rec-del" data-id="' + esc(c.id) + '">删除录音</button>' +
          '</div></div>';
      }
      html += '</div>';
      if (!S.calls.selectMode) {
        html += '<div class="call-side">' +
          '<button type="button" class="icon-act" data-act="call-dial" data-peer="' + esc(c.peer || '') + '" aria-label="回拨" title="回拨">' + ICON_CALL + '</button>' +
          '<button type="button" class="icon-act" data-act="call-sms" data-peer="' + esc(c.peer || '') + '" aria-label="发短信" title="发短信">' + ICON_SMS + '</button>' +
          '</div>';
      }
      html += '</div>';
      html += '<button type="button" class="call-swipe-del" data-act="call-swipe-del" data-id="' + esc(c.id) + '">删除</button>';
      html += '</div>';
    });
    box.innerHTML = html;
    updateCallsSelectionUI();
  }

  function updateCallsSelectionUI() {
    var ids = Object.keys(S.calls.selected);
    var count = ids.length;
    var bar = $('#callsBatchBar');
    if (bar) bar.hidden = !S.calls.selectMode;
    var cnt = $('#callsSelectedCount'); if (cnt) cnt.textContent = '已选 ' + count + ' 条';
    var del = $('#callsDeleteSelected'); if (del) del.disabled = count === 0;
    var tgl = $('#callsSelectToggle'); if (tgl) tgl.textContent = S.calls.selectMode ? '完成' : '批量管理';
    var all = $('#callsSelectAll');
    if (all) {
      all.checked = S.calls.items.length > 0 && count === S.calls.items.length;
      all.indeterminate = count > 0 && count < S.calls.items.length;
    }
  }

  async function deleteCallsNow(ids) {
    ids = (Array.isArray(ids) ? ids : (ids ? [ids] : [])).filter(Boolean);
    if (!ids.length) return;
    try {
      var res = await post('/api/calls/delete', { ids: ids });
      ids.forEach(function (id) { delete S.calls.selected[id]; });
      var text = '已删除 ' + (res.deleted || 0) + ' 条记录，同步删除录音 ' + (res.recordings_deleted || 0) + ' 个';
      toast(text);
      if ((res.deleted || 0) === 0 && res.detail) alertDialog('删除结果', text, res.detail);
      await loadCalls(true);
      loadStatus(true);
    } catch (e) {
      toast('删除失败：' + e.message, true);
      alertDialog('删除失败', e.message);
    }
  }

  async function deleteCallsByIds(ids) {
    ids = (ids || []).filter(Boolean);
    if (!ids.length) return;
    var ok = await confirmDialog(
      '删除通话记录',
      '将删除 ' + ids.length + ' 条通话记录，并同步删除对应录音文件（若存在），删除后无法恢复。\n\n确定删除？',
      '删除', true
    );
    if (!ok) return;
    await deleteCallsNow(ids);
  }

  async function deleteRecording(callId, btn) {
    var ok = await confirmDialog('删除录音', '确定删除这条录音文件？删除后无法恢复（通话记录保留）。', '删除', true);
    if (!ok) return;
    if (btn) { btn.disabled = true; btn.textContent = '删除中…'; }
    try {
      await post('/api/recordings/delete', { call_id: callId });
      toast('录音已删除');
      await loadCalls(true);
      loadStatus(true);
    } catch (e) {
      toast('删除录音失败：' + e.message, true);
      if (btn) { btn.disabled = false; btn.textContent = '删除录音'; }
    }
  }

  // ------------------------------------------------------------------
  // 消息
  // ------------------------------------------------------------------
  async function loadThreads(silent) {
    try {
      var q = '/api/sms/threads' + (S.sms.device ? '?device=' + encodeURIComponent(S.sms.device) : '');
      var data = await api(q);
      var threads = data.threads || [];
      var sig = JSON.stringify(threads);
      if (sig !== S.sms.threadSig) {
        S.sms.threadSig = sig;
        S.sms.threads = threads;
        renderThreads();
      }
    } catch (e) {
      if (!silent) toast('短信会话加载失败：' + e.message, true);
    }
  }

  function renderThreads() {
    var box = $('#threadList');
    if (!box) return;
    if (!S.sms.threads.length) {
      box.innerHTML = '<div class="empty small">暂无短信记录' + (S.sms.device ? '（当前筛选号码下）' : '') + '</div>';
      updateSmsSelectionUI();
      return;
    }
    box.innerHTML = S.sms.threads.map(function (t) {
      var unread = t.unread > 0 ? '<i class="unread-dot">' + (t.unread > 99 ? '99+' : t.unread) + '</i>' : '';
      var devTags = (t.devices || []).map(function (d) { return '<span class="dev-tag">' + esc(devTag(d)) + '</span>'; }).join('');
      var ck = S.sms.selectMode ? '<input type="checkbox" class="thread-check" data-number="' + esc(t.number) + '"' + (S.sms.selectedThreads[t.number] ? ' checked' : '') + ' aria-label="选择会话">' : '';
      return '<button type="button" class="thread-item' + (S.sms.current === t.number ? ' active' : '') + (S.sms.selectMode ? ' selecting' : '') + '" data-act="open-thread" data-number="' + esc(t.number) + '">' +
        '<div class="thread-top">' + ck + '<strong class="thread-num">' + esc(dispPhone(t.number) || '未知号码') + '</strong>' + unread + devTags +
        '<span class="thread-time">' + esc(fmtSmart(t.last_ts)) + '</span></div>' +
        '<div class="thread-preview">' + (t.last_dir === 'out' ? '<span class="thread-dir">我：</span>' : '') +
        '<span class="thread-body">' + esc(String(t.last_body || '').replace(/\s+/g, ' ')) + '</span></div>' +
        '</button>';
    }).join('');
    updateSmsSelectionUI();
  }

  function updateSmsSelectionUI() {
    var ids = Object.keys(S.sms.selectedThreads);
    var bar = $('#smsBatchBar');
    if (bar) bar.hidden = !S.sms.selectMode;
    var cnt = $('#smsSelectedCount'); if (cnt) cnt.textContent = '已选 ' + ids.length + ' 个会话';
    var del = $('#smsDeleteSelected'); if (del) del.disabled = ids.length === 0;
    var tgl = $('#smsSelectToggle'); if (tgl) tgl.textContent = S.sms.selectMode ? '完成' : '批量管理';
    var all = $('#smsSelectAll');
    if (all) {
      var total = S.sms.threads.length;
      all.checked = total > 0 && ids.length === total;
      all.indeterminate = ids.length > 0 && ids.length < total;
    }
  }

  function setSmsSelectMode(on) {
    S.sms.selectMode = !!on;
    if (!S.sms.selectMode) S.sms.selectedThreads = {};
    renderThreads();
  }

  async function deleteSmsMessage(id) {
    if (!id) return;
    var ok = await confirmDialog('删除短信', '确定删除这条短信？删除后无法恢复。', '删除', true);
    if (!ok) return;
    try {
      var res = await post('/api/sms/delete', { ids: [id] });
      toast('已删除 ' + (res.deleted || 0) + ' 条短信');
      S.sms.msgSig = '';
      await loadMessages(true);
      loadThreads(true);
      loadStatus(true);
    } catch (e) {
      toast('删除失败：' + e.message, true);
    }
  }

  async function deleteSelectedThreads() {
    var numbers = Object.keys(S.sms.selectedThreads);
    if (!numbers.length) return;
    var ok = await confirmDialog('删除短信会话', '将删除选中的 ' + numbers.length + ' 个会话下的全部短信，删除后无法恢复。\n\n确定删除？', '删除', true);
    if (!ok) return;
    try {
      var res = await post('/api/sms/delete', { numbers: numbers });
      toast('已删除 ' + (res.deleted || 0) + ' 条短信');
      S.sms.selectedThreads = {};
      S.sms.selectMode = false;
      if (S.sms.current && numbers.indexOf(S.sms.current) >= 0) closeThread();
      S.sms.threadSig = '';
      S.sms.msgSig = '';
      await loadThreads(true);
      if (S.sms.current) await loadMessages(true);
      loadStatus(true);
    } catch (e) {
      toast('删除失败：' + e.message, true);
    }
  }

  function isStandalone() {
    try {
      if (window.navigator && window.navigator.standalone === true) return true;
      if (window.matchMedia) {
        return window.matchMedia('(display-mode: standalone)').matches || window.matchMedia('(display-mode: fullscreen)').matches;
      }
    } catch (e) { /* ignore */ }
    return false;
  }

  function fullScreenHeight() {
    var w = (window.screen && window.screen.width) || 0;
    var h = (window.screen && window.screen.height) || 0;
    var portrait = true;
    if (typeof window.orientation === 'number') {
      portrait = (Math.abs(window.orientation) !== 90 && Math.abs(window.orientation) !== 270);
    } else if (window.matchMedia) {
      portrait = window.matchMedia('(orientation: portrait)').matches;
    }
    if (!w || !h) return 0;
    return portrait ? Math.max(w, h) : Math.min(w, h);
  }

  // 3.18：iOS 26 主屏幕 Web App 的 WebKit 回归会让 100dvh / visualViewport.height 比真实屏幕少一个顶部安全区高度
  // （如 402×874 的屏幕只得到 812），若把 --app-h 固定成该值，底部会永久留出一条空白。
  // 因此 standalone 下默认不写 --app-h（由 CSS 的 100vh 撑满整屏），只有软键盘弹出导致可视高度明显变小时才收缩。
  function syncViewportHeight() {
    var root = document.documentElement;
    if (!root) return;
    var vv = window.visualViewport;
    var h = (vv && vv.height) || window.innerHeight || 0;
    if (isStandalone()) {
      var full = fullScreenHeight();
      if (!full) full = Math.max(window.innerHeight || 0, h);
      if (h > 0 && full > 0 && full - h > 120) root.style.setProperty('--app-h', Math.round(h) + 'px');
      else root.style.removeProperty('--app-h');
      return;
    }
    if (h > 0) root.style.setProperty('--app-h', Math.round(h) + 'px');
  }

  function openThread(number) {
    var num = clientNorm(number);
    if (!num) return;
    if (!/^\+?\d{5,20}$/.test(num)) { toast('号码格式不正确（如 10000 或 13800138000）', true); return; }
    syncViewportHeight();
    S.sms.current = num;
    S.sms.messages = [];
    S.sms.msgSig = '';
    var layout = $('#smsLayout'); if (layout) layout.classList.add('chat-open');
    var ph = $('#chatPlaceholder'); if (ph) ph.hidden = true;
    var chat = $('#chat'); if (chat) chat.hidden = false;
    var cn = $('#chatNumber'); if (cn) cn.textContent = num;
    var cc = $('#chatCount'); if (cc) cc.textContent = '';
    var sendSel = $('#smsSendDevice');
    if (sendSel) {
      var want = S.sms.sendDeviceManual && S.sms.sendDevice
        ? S.sms.sendDevice
        : (S.sms.device || S.selectedDevice || (S.sims[0] && S.sims[0].device) || '');
      if (!S.sims.some(function (s) { return s.device === want; })) want = (S.sims[0] && S.sims[0].device) || '';
      sendSel.value = want;
      S.sms.sendDevice = want;
    }
    renderThreads();
    loadMessages(true);
  }

  function closeThread() {
    S.sms.current = '';
    S.sms.messages = [];
    S.sms.msgSig = '';
    var layout = $('#smsLayout'); if (layout) layout.classList.remove('chat-open');
    var chat = $('#chat'); if (chat) chat.hidden = true;
    var ph = $('#chatPlaceholder'); if (ph) ph.hidden = false;
    renderThreads();
  }

  function renderMessages(msgs) {
    var box = $('#messages');
    if (!box) return;
    if (!msgs.length) {
      box.innerHTML = '<div class="empty small">还没有短信记录，发送第一条吧</div>';
      return;
    }
    box.innerHTML = msgs.map(function (m) {
      var isOut = m.direction === 'out';
      var meta = '<span>' + esc(fmtSmart(m.ts)) + '</span>';
      if (m.device) meta += '<span>' + esc(devTag(m.device)) + '</span>';
      if (isOut) meta += '<span>' + esc(m.status === 'queued' ? '已提交发送' : (m.status === 'received' ? '已接收' : (m.status || ''))) + '</span>';
      return '<div class="bubble-row ' + (isOut ? 'out' : 'in') + '"><div class="bubble">' +
        '<div class="bubble-body">' + esc(m.body || '') + '</div>' +
        '<div class="bubble-meta">' + meta +
        '<button type="button" class="bubble-del" data-act="sms-del" data-id="' + esc(m.id) + '" aria-label="删除这条短信" title="删除这条短信">×</button>' +
        '</div></div></div>';
    }).join('');
  }

  async function loadMessages(force) {
    var number = S.sms.current;
    if (!number) return;
    try {
      var q = '/api/sms/messages?number=' + encodeURIComponent(number) +
        (S.sms.device ? '&device=' + encodeURIComponent(S.sms.device) : '');
      var data = await api(q);
      if (S.sms.current !== number) return;
      var msgs = data.messages || [];
      var box = $('#messages');
      var nearBottom = true;
      if (box) nearBottom = (box.scrollHeight - box.scrollTop - box.clientHeight) < 120;
      var last = msgs.length ? msgs[msgs.length - 1] : null;
      var sig = msgs.length + '|' + (last ? last.id + '|' + (last.read === false ? '0' : '1') : '');
      var changed = sig !== S.sms.msgSig;
      S.sms.msgSig = sig;
      S.sms.messages = msgs;
      if (changed || force) {
        renderMessages(msgs);
        if (box && (force || nearBottom)) box.scrollTop = box.scrollHeight;
      }
      var cc = $('#chatCount'); if (cc) cc.textContent = msgs.length + ' 条短信';
      var hasUnread = msgs.some(function (m) { return m.direction === 'in' && m.read === false; });
      if (hasUnread) {
        try {
          await post('/api/sms/read', { number: number });
          msgs.forEach(function (m) { m.read = true; });
          if (last) S.sms.msgSig = msgs.length + '|' + last.id + '|1';
          loadThreads(true);
          loadStatus();
        } catch (e) { /* ignore */ }
      }
    } catch (e) {
      if (force) toast('短信加载失败：' + e.message, true);
    }
  }

  async function sendSms(ev) {
    if (ev) ev.preventDefault();
    if (!S.sms.current) return;
    var ta = $('#smsText');
    var btn = $('#sendBtn');
    var text = ta ? ta.value.trim() : '';
    if (!text) { toast('请输入短信内容', true); return; }
    var dev = ($('#smsSendDevice') || {}).value || '';
    if (!dev) { toast('没有可用的发送号码卡', true); return; }
    if (btn) { btn.disabled = true; btn.textContent = '发送中…'; }
    try {
      await post('/api/sms/send', { device: dev, to: S.sms.current, text: text });
      if (ta) { ta.value = ''; ta.style.height = ''; }
      toast('短信已提交发送');
      await loadMessages(true);
      loadThreads(true);
      loadStatus();
    } catch (e) {
      if (String(e.message || '').length > 60) alertDialog('发送失败', e.message);
      else toast('发送失败：' + e.message, true);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '发送'; }
    }
  }

  function autoGrowTextarea() {
    var ta = $('#smsText');
    if (!ta) return;
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight || 40, 110) + 'px';
  }

  // ------------------------------------------------------------------
  // 仪表盘：合并大卡片（顶部汇总 + 每张卡一行，可展开全部详情）
  // ------------------------------------------------------------------
  var DASH_CHEV = '<span class="row-chev" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg></span>';

  function dashItemEl(dev) {
    return $('#dashSummary .sim-item[data-device="' + dev + '"]');
  }

  function ensureDashBuilt() {
    var box = $('#dashSummary');
    if (!box) return;
    var have = $$('.sim-item', box).map(function (el) { return el.getAttribute('data-device'); });
    if (!S.sims.length) {
      if (have.length || !$('.dash-empty', box)) {
        var st = S.status || {};
        box.innerHTML = '<div class="sum-head"><div class="sum-count-wrap"><strong class="sum-count">0</strong><span class="sum-count-unit">张号码卡</span></div>' +
          '<div class="sum-meta">' + (st.asterisk_ok ? '未识别到号码卡/模组' : 'Asterisk 未就绪') + '</div></div>' +
          '<div class="dash-empty">未检测到号码卡（Asterisk 未就绪或无模组）</div>';
      }
      S.dash.liveSig = {};
      return;
    }
    if (have.join('|') === S.sims.map(function (s) { return s.device; }).join('|')) return;
    S.dash.liveSig = {};
    var html = '<div class="sum-head" data-role="sum-head"></div><div class="sim-list">';
    S.sims.forEach(function (sim) {
      var dev = sim.device;
      html += '<section class="sim-item" data-device="' + esc(dev) + '">' +
        '<div class="sim-row" role="button" tabindex="0" aria-expanded="false" data-act="dash-toggle" data-device="' + esc(dev) + '">' +
        '<div class="row-body">' +
        '<div class="row-top" data-role="row-top"></div>' +
        '<div class="row-mod" data-role="row-mod"></div>' +
        '</div>' +
        DASH_CHEV +
        '</div>' +
        '<div class="sim-detail">' +
        '<div class="detail-ops">' +
        '<span class="detail-title">详细状态</span><span class="spacer"></span>' +
        '<button type="button" class="icon-btn detail-rename" data-act="alias-edit" data-device="' + esc(dev) + '" title="修改备注" aria-label="修改备注">' + ICON_EDIT + '</button>' +
        '<button type="button" class="switch-btn compact" data-act="power" data-device="' + esc(dev) + '" title="启用 / 停用（停用 = 停止驱动 + 模组进入飞行模式）"><span class="sw"></span><span class="sw-text">—</span></button>' +
        '</div>' +
        '<div class="sim-live" data-role="sim-live"></div>' +
        '<details class="card-notify" data-device="' + esc(dev) + '"><summary><span>通知设置</span><span class="spacer"></span><span class="muted small card-notify-state" data-role="notify-state"></span></summary><div class="card-notify-body"></div></details>' +
        '</div>' +
        '</section>';
    });
    html += '</div>';
    box.innerHTML = html;
    $$('.card-notify', box).forEach(function (d) {
      d.addEventListener('toggle', function () { if (d.open) onCardNotifyToggle(d); });
    });
  }

  function rowTopHTML(sim) {
    var ns = numberStatusInfo(sim);
    var alias = simAliasText(sim);
    return '<div class="row-left">' +
      '<span class="op-tag ' + providerCSS(sim) + '">' + esc(simProvider(sim)) + '</span>' +
      '<span class="sum-num">' + esc(dispPhone(sim.number) || alias || '—') + '</span>' +
      (alias ? '<span class="sum-alias">' + esc(alias) + '</span>' : '') +
      '</div>' +
      '<span class="st-tag ' + numberStatusClass(ns.tone) + '"><i></i>' + esc(ns.text) + '</span>';
  }

  function rowModHTML(sim) {
    var ms = modemStatusInfo(sim);
    var model = sim.model || sim.model_reported || '';
    var h = '<span class="mod-pill"><span class="mp-k">模组</span><span class="mp-v">' + esc(model || '—') + '</span></span>';
    h += '<span class="mod-state ' + (ms.tone || 'off') + '"><i></i>' + esc(ms.text) + '</span>';
    var sig = sigBars(sim.rssi_dbm);
    h += '<span class="row-sig"><span class="sig-label">信号</span>' + (sig || '<span class="sig-none">—</span>') + '</span>';
    return h;
  }

  function renderDashHead() {
    var box = $('#dashSummary');
    if (!box) return;
    var head = $('[data-role="sum-head"]', box);
    if (!head) return;
    var sims = S.sims;
    var st = S.status || {};
    var online = sims.filter(function (s) { return s.online; }).length;
    var h = '<div class="sum-count-wrap"><strong class="sum-count">' + sims.length + '</strong><span class="sum-count-unit">张号码卡</span></div>' +
      '<div class="sum-meta">在线 ' + online + ' 张 · 模组 ' + sims.length + ' 个 · ' + (st.asterisk_ok ? '语音正常' : '语音未就绪') + '</div>';
    if (head.getAttribute('data-sig') !== h) {
      head.setAttribute('data-sig', h);
      head.innerHTML = h;
    }
  }

  function sigBars(dbm) {
    if (dbm === null || dbm === undefined) return '';
    var lv = 0;
    if (dbm >= -65) lv = 5;
    else if (dbm >= -75) lv = 4;
    else if (dbm >= -85) lv = 3;
    else if (dbm >= -95) lv = 2;
    else if (dbm >= -105) lv = 1;
    var h = '<span class="sig-bars" aria-hidden="true">';
    for (var i = 1; i <= 5; i++) h += '<i' + (i <= lv ? ' class="on"' : '') + '></i>';
    return h + '</span>';
  }

  function sipExtValue(kind) {
    var st = S.status || {};
    var x = kind === 'web' ? (st.web_sip || {}) : (st.sip || {});
    if (!x.ext) return '<span class="muted">—</span>';
    return esc(x.ext) + ' · ' + (x.online ? '在线（终端 ' + (x.count || 0) + '）' : '离线');
  }

  function trafficHTML(sim) {
    var t = sim.traffic || {};
    var avail = !!t.available;
    var tsTxt = avail && t.ts ? ('采样 ' + fmtSmart(t.ts)) : '暂无采样';
    function cell(label, obj) {
      obj = obj || { sent: 0, recv: 0 };
      var total = (obj.sent || 0) + (obj.recv || 0);
      return '<div class="traffic-cell"><span class="traffic-label">' + label + '</span>' +
        '<strong class="traffic-val">' + (avail ? esc(fmtBytes(total)) : '—') + '</strong>' +
        '<span class="traffic-sub"><span>↑' + (avail ? esc(fmtBytes(obj.sent)) : '—') + '</span><span>↓' + (avail ? esc(fmtBytes(obj.recv)) : '—') + '</span></span></div>';
    }
    return '<div class="traffic-box">' +
      '<div class="traffic-head"><span class="traffic-title">流量统计</span><span class="muted small">' + esc(tsTxt) + '</span><span class="spacer"></span>' +
      '<button type="button" class="link-btn" data-act="traffic-sample" data-device="' + esc(sim.device) + '">刷新</button>' +
      '<button type="button" class="link-btn danger-link" data-act="traffic-reset" data-device="' + esc(sim.device) + '">清零</button></div>' +
      '<div class="traffic-grid">' + cell('今日', t.today) + cell('本月', t.month) + cell('累计', { sent: t.sent, recv: t.recv }) + '</div>' +
      '</div>';
  }

  function simLiveHTML(sim) {
    var h = '';
    var stDot = sim.online ? 'ok' : (isSimStopped(sim) ? 'bad' : 'warn');
    var stateTxt;
    if (isSimStopped(sim)) {
      stateTxt = '飞行模式 <button type="button" class="sig-help" data-act="mod-help" aria-label="飞行模式说明" title="飞行模式说明">!</button>';
    } else {
      stateTxt = esc(sim.state_cn || sim.state || '未知');
      if (sim.state_raw && sim.state_raw !== sim.state) stateTxt += ' <span class="muted small">(' + esc(sim.state_raw) + ')</span>';
    }
    h += ledgerRow('模组状态', '<span class="state-line"><span class="dot ' + stDot + '"></span>' + stateTxt + '</span>');
    var sig = '—';
    if (sim.rssi_dbm !== null && sim.rssi_dbm !== undefined) {
      sig = esc(sim.rssi_dbm) + ' dBm' + (sim.rssi ? ' <span class="muted small">· CSQ ' + esc(sim.rssi) + '/31</span>' : '');
    } else if (sim.signal) {
      sig = esc(sim.signal);
    }
    h += ledgerRow('信号强度', sig + ' <button type="button" class="sig-help" data-act="sig-help" aria-label="信号强度与 CSQ 说明" title="信号强度与 CSQ 说明">!</button>');
    h += ledgerRow('模块型号', esc(sim.model || '—'));
    h += ledgerRow('固件版本', esc(sim.firmware || '—'));
    h += ledgerRow('IMEI', esc(sim.imei || '—'), 'mono');
    h += ledgerRow('IMSI', esc(sim.imsi || '—'), 'mono');
    h += ledgerRow('在线时长', sim.online && sim.online_since ? esc(fmtSince(sim.online_since)) : '—');
    h += ledgerRow('软电话', sipExtValue('soft'));
    h += ledgerRow('网页电话', sipExtValue('web'));
    var out = '<div class="ledger">' + h + '</div>';
    out += trafficHTML(sim);

    var m = sim.missed || { today: 0, all: 0 };
    var u = sim.unread || { today: 0, all: 0 };
    var recent = sim.recent || {};
    var rm = recent.missed, rs = recent.sms;
    var mLine = rm
      ? '<span class="counter-latest"><b>' + esc(dispPhone(rm.peer) || '未知号码') + '</b> · ' + esc(fmtSmart(rm.ts)) + '</span>'
      : '<span class="counter-latest muted">暂无未接来电</span>';
    var sLine = rs
      ? '<span class="counter-latest sms"><b>' + esc(dispPhone(rs.peer) || '未知号码') + '</b>：' + esc(rs.text || '') + '</span>'
      : '<span class="counter-latest muted">暂无未读短信</span>';
    out += '<div class="counters">' +
      '<button type="button" class="counter missed' + (m.all > 0 ? ' has' : '') + '" data-act="go-missed" data-device="' + esc(sim.device) + '">' +
      '<span class="counter-label">未接来电</span><span class="counter-val">今日 <b>' + (m.today || 0) + '</b> / 全部 <b>' + (m.all || 0) + '</b></span>' + mLine + '</button>' +
      '<button type="button" class="counter unread' + (u.all > 0 ? ' has' : '') + '" data-act="go-unread" data-device="' + esc(sim.device) + '">' +
      '<span class="counter-label">未读短信</span><span class="counter-val">今日 <b>' + (u.today || 0) + '</b> / 全部 <b>' + (u.all || 0) + '</b></span>' + sLine + '</button>' +
      '</div>';
    return out;
  }

  function closeSigPop() {
    var pop = $('#sigPop');
    if (pop) pop.hidden = true;
  }

  var HELP_POP = {
    sig: {
      label: '信号强度说明',
      html: '<div class="sig-pop-title">信号强度说明</div>' +
        '<div class="sig-pop-sec"><b>信号格数对应范围</b>' +
        '<div class="sig-pop-grid">' +
        '<span>5 格</span><span>≥ -65 dBm</span>' +
        '<span>4 格</span><span>-65 ~ -75 dBm</span>' +
        '<span>3 格</span><span>-75 ~ -85 dBm</span>' +
        '<span>2 格</span><span>-85 ~ -95 dBm</span>' +
        '<span>1 格</span><span>-95 ~ -105 dBm</span>' +
        '<span>0 格</span><span>&lt; -105 dBm</span>' +
        '</div></div>' +
        '<div class="sig-pop-sec"><b>CSQ 是什么</b>' +
        '<p>CSQ 是模组上报的信号质量值（0 ~ 31，数值越大信号越好；99 表示未知或不可用）。页面括号里的 dBm 由 CSQ 换算：dBm = -113 + 2 × CSQ，例如 CSQ 28 ≈ -57 dBm。在线卡由后端每 30 秒发一次 AT+CSQ 定时刷新。</p></div>'
    },
    mod: {
      label: '飞行模式说明',
      html: '<div class="sig-pop-title">飞行模式说明</div>' +
        '<div class="sig-pop-sec"><b>停用（关机）时</b>' +
        '<p>先向模组发送 AT+CFUN=4 进入飞行模式（关闭射频并注销网络），再停止驱动释放串口与声卡。此时号卡状态显示「已关机」，模组状态显示「飞行模式」；外部来电会听到关机 / 无法接通类提示，页面仍保留最近一次识别到的型号、固件、IMEI 等信息。</p></div>' +
        '<div class="sig-pop-sec"><b>启用（开机）时</b>' +
        '<p>启动驱动后发送 AT+CFUN=1 退出飞行模式，等待模组重新注册网络（约 15~40 秒），恢复后即可正常通话与收发短信。</p></div>'
    }
  };

  function toggleHelpPop(btn, kind) {
    var pop = $('#sigPop');
    if (!pop) return;
    if (!pop.hidden) { closeSigPop(); return; }
    var def = HELP_POP[kind] || HELP_POP.sig;
    pop.setAttribute('aria-label', def.label);
    pop.innerHTML = def.html;
    pop.hidden = false;
    var r = btn.getBoundingClientRect();
    var w = Math.min(320, window.innerWidth - 24);
    pop.style.width = w + 'px';
    var left = Math.max(12, Math.min(r.left - 16, window.innerWidth - w - 12));
    pop.style.left = left + 'px';
    var top = r.bottom + 8;
    if (top + pop.offsetHeight > window.innerHeight - 12) top = Math.max(12, r.top - pop.offsetHeight - 8);
    pop.style.top = top + 'px';
  }

  function toggleSigPop(btn) {
    toggleHelpPop(btn, 'sig');
  }

  function updateSwitchStates(card, sim) {
    var p = $('.switch-btn[data-act="power"]', card);
    if (p && p.getAttribute('data-busy') !== '1') {
      var on = powerIsOn(sim);
      p.className = 'switch-btn compact ' + (on ? 'on' : 'off');
      var pt = $('.sw-text', p); if (pt) pt.textContent = on ? '已启用' : '已停用';
    }
  }

  function toggleDashItem(dev) {
    if (!dev) return;
    S.dash.open = S.dash.open || {};
    S.dash.open[dev] = !S.dash.open[dev];
    var item = dashItemEl(dev);
    if (!item) return;
    item.classList.toggle('open', !!S.dash.open[dev]);
    var row = $('.sim-row', item);
    if (row) row.setAttribute('aria-expanded', S.dash.open[dev] ? 'true' : 'false');
  }

  function renderDashLive() {
    if (S.view !== 'dash') return;
    ensureDashBuilt();
    if (!S.sims.length) return;
    renderDashHead();
    S.sims.forEach(function (sim) {
      var item = dashItemEl(sim.device);
      if (!item) return;
      var open = !!(S.dash.open && S.dash.open[sim.device]);
      item.classList.toggle('open', open);
      var row = $('.sim-row', item);
      if (row) row.setAttribute('aria-expanded', open ? 'true' : 'false');
      var rt = $('[data-role="row-top"]', item);
      if (rt) {
        var top = rowTopHTML(sim);
        if (rt.getAttribute('data-sig') !== top) {
          rt.setAttribute('data-sig', top);
          rt.innerHTML = top;
        }
      }
      var rm = $('[data-role="row-mod"]', item);
      if (rm) {
        var modh = rowModHTML(sim);
        if (rm.getAttribute('data-sig') !== modh) {
          rm.setAttribute('data-sig', modh);
          rm.innerHTML = modh;
        }
      }
      var live = $('[data-role="sim-live"]', item);
      if (live) {
        var html = simLiveHTML(sim);
        if (S.dash.liveSig[sim.device] !== html) {
          S.dash.liveSig[sim.device] = html;
          live.innerHTML = html;
        }
      }
      updateSwitchStates(item, sim);
      updateCardNotifyState(sim.device);
    });
  }

  // ------------------------------------------------------------------
  // 仪表盘：操作反馈日志（开关机 + 自动识别设备）
  // ------------------------------------------------------------------
  async function loadDashboardOpLog(silent) {
    var box = $('#oplogList');
    if (!box) return;
    try {
      var data = await api('/api/oplog?limit=40');
      var logs = data.logs || [];
      var st = $('#oplogState');
      if (st) st.textContent = '含自动识别设备日志 · 共 ' + logs.length + ' 条';
      if (!logs.length) {
        box.innerHTML = '<div class="empty small">暂无操作记录（启用/停用号码卡或容器启动自动识别后会出现在这里）</div>';
        return;
      }
      box.innerHTML = logs.map(function (l) {
        var ok = !!l.ok;
        var src = l.source === 'discovery' ? '<span class="tag tag-disc">自动识别</span>' : '';
        return '<details class="log-item"><summary>' +
          '<span class="' + (ok ? 'log-ok' : 'log-bad') + '">' + (ok ? '成功' : '失败') + '</span>' +
          src +
          '<strong>' + esc(l.title || l.action || '操作') + '</strong>' +
          (l.device ? '<span class="dev-tag">' + esc(devTag(l.device)) + '</span>' : '') +
          '<span class="log-time">' + esc(fmtSmart(l.ts)) + '</span>' +
          '</summary>' +
          '<pre class="log-detail">' + esc(l.detail || '(无详情)') + '</pre>' +
          '</details>';
      }).join('');
    } catch (e) {
      if (!silent) toast('操作日志加载失败：' + e.message, true);
    }
  }

  function onSwitchClick(action, btn) {
    if (btn.getAttribute('data-busy') === '1') return;
    var dev = btn.getAttribute('data-device');
    var sim = simByDevice(dev);
    if (!sim) { toast('未找到该号码卡信息，请刷新后重试', true); return; }
    if (powerIsOn(sim)) {
      confirmDialog(
        '停用号码卡（关机）',
        '停用 ' + devTag(dev) + '（' + dev + '）会先让模组进入飞行模式（关闭射频、注销网络，外部来电会听到关机/无法接通类提示），再停止驱动并释放串口与声卡。\n启用后可恢复（最长约 60 秒）。\n\n确定停用？',
        '停用', true
      ).then(function (ok) { if (ok) runSimOp(dev, 'power', false); });
    } else {
      runSimOp(dev, 'power', true);
    }
  }

  async function runSimOp(dev, action, on) {
    var card = dashItemEl(dev);
    if (!card) return;
    var btn = $('.switch-btn[data-act="' + action + '"]', card);
    if (btn && btn.getAttribute('data-busy') === '1') return;
    var label = on ? '启用' : '停用';
    if (btn) {
      btn.setAttribute('data-busy', '1');
      btn.classList.add('busy');
      var txt = $('.sw-text', btn); if (txt) txt.textContent = '执行中…';
    }
    toast('正在' + label + ' ' + devTag(dev) + '（' + (on ? '启动驱动并退出飞行模式' : '飞行模式 + 停止驱动') + '），最长约 60 秒，请保持页面打开…');
    try {
      var res = await post('/api/sim/power', { device: dev, on: !!on });
      var ok = !!res.ok;
      toast((ok ? '操作成功：' : '操作失败：') + (res.message || ''), !ok);
      if (!ok) alertDialog('操作失败', (res.message || '') + '\n\n详细日志见下方「操作反馈日志」', res.detail || '');
    } catch (e) {
      toast('操作失败：' + (e && e.message ? e.message : e), true);
      alertDialog('操作失败', '操作请求未成功完成：' + (e && e.message ? e.message : String(e)) +
        '\n\n可能原因：\n  - 网络中断或页面登录状态过期（刷新页面后重试）\n  - 后端服务异常（可在 NAS 查看 sudo docker logs --tail 60 simgo）\n  - 请求超时（网络较慢或服务繁忙）');
    } finally {
      if (btn) {
        btn.removeAttribute('data-busy');
        btn.classList.remove('busy');
      }
      loadStatus(true);
      loadDashboardOpLog(true);
      setTimeout(function () { loadStatus(true); loadNotifyLog(true); loadDashboardOpLog(true); }, 4000);
    }
  }

  async function sampleTraffic(dev, btn) {
    if (btn) btn.disabled = true;
    try {
      var res = await post('/api/sim/traffic/sample', { device: dev });
      if (res.ok) { toast('流量已更新'); loadStatus(true); }
      else toast('读取流量失败：' + (res.message || '未知错误'), true);
    } catch (e) {
      toast('读取流量失败：' + e.message, true);
    } finally {
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }

  async function resetTraffic(dev) {
    var ok = await confirmDialog('清零流量统计', '将向模组发送 AT+QGDCNT=0 并把流量计数归零（今日/本月/累计都会从 0 重新统计），确定继续？', '清零', true);
    if (!ok) return;
    try {
      var res = await post('/api/sim/traffic/reset', { device: dev });
      if (res.ok) { toast('流量统计已清零'); loadStatus(true); loadDashboardOpLog(true); }
      else toast('清零失败：' + (res.message || '未知错误'), true);
    } catch (e) {
      toast('清零失败：' + e.message, true);
    }
  }

  async function editAlias(dev) {
    var sim = simByDevice(dev);
    var cur = sim && sim.alias ? sim.alias : '';
    var input = window.prompt('设置号码卡备注名（最多 32 字，留空恢复默认）', cur);
    if (input === null) return;
    var alias = String(input).trim().slice(0, 32);
    try {
      var res = await post('/api/sim/alias', { device: dev, alias: alias });
      if (sim) sim.alias = res.alias || '';
      stripSig = '';
      selectSig = '';
      renderSimStrip();
      refreshSelects();
      renderDashLive();
      toast('备注已保存');
      loadStatus(true);
    } catch (e) {
      toast('保存失败：' + e.message, true);
    }
  }

  // ------------------------------------------------------------------
  // 通知中心：配置 / 通道 / 规则编辑器
  // ------------------------------------------------------------------
  function notifyCfg() {
    if (!S.notify.config) S.notify.config = { channels: [], default_rules: {}, sim_rules: {} };
    if (!Array.isArray(S.notify.config.channels)) S.notify.config.channels = [];
    if (!S.notify.config.default_rules) S.notify.config.default_rules = {};
    if (!S.notify.config.sim_rules) S.notify.config.sim_rules = {};
    return S.notify.config;
  }

  async function loadNotify(silent) {
    if (S.notify.loading) return;
    S.notify.loading = true;
    try {
      var data = await api('/api/notify/config');
      S.notify.config = data.config || { channels: [], default_rules: {}, sim_rules: {} };
      S.notify.events = data.events || [];
      S.notify.vars = data.vars || [];
      S.notify.defaultWebhookBody = data.default_webhook_body || '';
      S.notify.loaded = true;
      S.notify.version += 1;
      renderNotifyAll();
      loadNotifyLog(true);
      loadPushConfig(true).then(refreshPushCard);
    } catch (e) {
      if (!silent) {
        var gl = $('#globalRules');
        if (gl) gl.innerHTML = '<div class="empty small error">通知配置加载失败：' + esc(e.message) + '</div>';
        var cl = $('#channelList');
        if (cl) cl.innerHTML = '<div class="empty small error">通知配置加载失败：' + esc(e.message) + '</div>';
      }
    } finally {
      S.notify.loading = false;
    }
  }

  async function saveNotifyFull(next) {
    var resp = await post('/api/notify/config', next);
    S.notify.config = resp.config || next;
    S.notify.loaded = true;
    S.notify.version += 1;
    return resp;
  }

  function renderNotifyAll() {
    renderChannels();
    renderGlobalRules();
    renderVarRef();
    refreshCardNotifies();
    S.sims.forEach(function (s) { updateCardNotifyState(s.device); });
  }

  function renderVarRef() {
    var box = $('#varRef');
    if (!box) return;
    var vars = S.notify.vars || [];
    box.innerHTML = vars.map(function (v) {
      return '<div class="var-line"><code>{{' + esc(v.key) + '}}</code><span>' + esc(v.desc || '') + '</span></div>';
    }).join('') +
      '<div class="muted small" style="margin-top:4px">写法：<code>{{变量名}}</code>，例如 <code>{{peer}}</code>；未定义的变量会原样保留。每个事件可用的变量见事件展开后的「插入变量」按钮。</div>';
  }

  function fieldHTML(label, inner) {
    return '<label class="field"><span class="field-label">' + esc(label) + '</span>' + inner + '</label>';
  }

  function channelHTML(ch) {
    var cfg = ch.config || {};
    var isBark = ch.type === 'bark';
    var h = '<div class="channel-item" data-ch-id="' + esc(ch.id) + '" data-ch-type="' + esc(ch.type) + '">';
    h += '<div class="channel-head"><span class="ch-name">' + esc(ch.name || (isBark ? 'Bark' : 'Webhook')) + '</span>' +
      '<span class="tag ' + (isBark ? 'tag-bark' : 'tag-hook') + '">' + (isBark ? 'Bark' : 'Webhook') + '</span><span class="spacer"></span>' +
      '<button type="button" class="btn tiny ghost" data-act="ch-test">测试</button>' +
      '<button type="button" class="btn tiny primary" data-act="ch-save">保存</button>' +
      '<button type="button" class="btn tiny danger-ghost" data-act="ch-del">删除</button></div>';
    h += '<div class="channel-body">';
    h += fieldHTML('名称（备注）', '<input type="text" data-ch-field="name" value="' + esc(ch.name || '') + '" maxlength="40" autocomplete="off">');
    if (isBark) {
      h += fieldHTML('服务器地址', '<input type="text" data-ch-field="server" value="' + esc(cfg.server || 'https://api.day.app') + '" placeholder="https://api.day.app" autocomplete="off" autocapitalize="off" spellcheck="false">');
      var keyPh = cfg.key_set ? ('已保存：' + (cfg.key_masked || '••••••') + '（留空表示不修改）') : '粘贴 Bark App 中的设备 Key';
      h += fieldHTML('设备 Key', '<input type="text" data-ch-field="key" value="" placeholder="' + esc(keyPh) + '" autocomplete="off" autocapitalize="off" spellcheck="false">');
      h += '<div class="field-row">' +
        fieldHTML('分组 group', '<input type="text" data-ch-field="group" value="' + esc(cfg.group || 'SimGo') + '" maxlength="40" placeholder="SimGo">') +
        fieldHTML('铃声 sound', '<input type="text" data-ch-field="sound" value="' + esc(cfg.sound || '') + '" maxlength="40" placeholder="可空，如 bell">') +
        '</div>';
      h += fieldHTML('推送级别 level', '<select data-ch-field="level">' +
        '<option value="active"' + (!cfg.level || cfg.level === 'active' ? ' selected' : '') + '>active · 默认立即提醒</option>' +
        '<option value="timeSensitive"' + (cfg.level === 'timeSensitive' ? ' selected' : '') + '>timeSensitive · 时效性提醒</option>' +
        '<option value="passive"' + (cfg.level === 'passive' ? ' selected' : '') + '>passive · 仅通知中心</option>' +
        '</select>');
      h += '<label class="chk"><input type="checkbox" data-ch-field="call"' + (cfg.call ? ' checked' : '') + '> 默认持续响铃（推送体带 call=1）</label>';
    } else {
      h += fieldHTML('Webhook URL', '<input type="url" data-ch-field="url" value="' + esc(cfg.url || '') + '" placeholder="https://example.com/webhook" autocomplete="off" autocapitalize="off" spellcheck="false">');
      h += fieldHTML('请求方法', '<select data-ch-field="method">' + ['POST', 'GET', 'PUT'].map(function (m) {
        return '<option value="' + m + '"' + ((cfg.method || 'POST').toUpperCase() === m ? ' selected' : '') + '>' + m + '</option>';
      }).join('') + '</select>');
      h += fieldHTML('自定义 Headers（JSON 对象，可空）', '<textarea data-ch-field="headers" rows="2" placeholder="{&quot;Authorization&quot;:&quot;Bearer xxx&quot;}" autocapitalize="off" spellcheck="false">' + esc(cfg.headers || '') + '</textarea>');
      h += fieldHTML('请求体模板（JSON，可空则用默认）', '<textarea data-ch-field="body" rows="3" placeholder="' + esc(S.notify.defaultWebhookBody || '') + '" spellcheck="false">' + esc(cfg.body || '') + '</textarea>');
      h += '<p class="muted small" style="line-height:1.55">请求体变量：{{event}} {{event_cn}} {{title}} {{body}} {{sim_alias}} {{sim_number}} {{device}} {{peer}} {{sms_text}} {{call_status}} {{state}} {{reason}} {{provider}} {{signal}} {{time}} {{date}} {{weekday}}</p>';
    }
    h += '<label class="chk"><input type="checkbox" data-ch-field="enabled"' + (ch.enabled !== false ? ' checked' : '') + '> 启用该通道</label>';
    h += '<pre class="ch-result" hidden></pre>';
    h += '</div></div>';
    return h;
  }

  function renderChannels() {
    var box = $('#channelList');
    if (!box) return;
    if (!S.notify.loaded) { box.innerHTML = '<div class="empty small">加载中…</div>'; return; }
    var chs = notifyCfg().channels;
    var ccs = $('#channelCountState'); if (ccs) ccs.textContent = chs.length ? ('共 ' + chs.length + ' 个通道') : '暂无通道';
    if (!chs.length) {
      box.innerHTML = '<div class="empty small">还没有推送通道。点击上方「＋ Bark」或「＋ Webhook」添加，保存后即可在下面的事件规则里勾选。</div>';
      return;
    }
    box.innerHTML = chs.map(channelHTML).join('');
  }

  function readChannel(item) {
    var type = item.getAttribute('data-ch-type');
    var id = item.getAttribute('data-ch-id');
    function val(f) { var n = $('[data-ch-field="' + f + '"]', item); return n ? n.value : ''; }
    function ck(f) { var n = $('[data-ch-field="' + f + '"]', item); return !!(n && n.checked); }
    var ch = { id: id, type: type, name: String(val('name') || '').trim(), enabled: ck('enabled'), config: {} };
    if (type === 'bark') {
      ch.name = ch.name || 'Bark';
      ch.config = {
        server: String(val('server') || '').trim() || 'https://api.day.app',
        key: String(val('key') || '').trim(),
        group: String(val('group') || '').trim() || 'SimGo',
        sound: String(val('sound') || '').trim(),
        level: String(val('level') || 'active'),
        call: ck('call')
      };
    } else {
      ch.name = ch.name || 'Webhook';
      ch.config = {
        url: String(val('url') || '').trim(),
        method: String(val('method') || 'POST'),
        headers: String(val('headers') || '').trim(),
        body: String(val('body') || '')
      };
    }
    return ch;
  }

  function showChannelResult(item, ok, title, detail) {
    var pre = item ? $('.ch-result', item) : null;
    if (!pre) return;
    pre.hidden = false;
    pre.className = 'ch-result ' + (ok ? 'ok' : 'bad');
    pre.textContent = title + (detail ? '\n\n' + detail : '');
  }

  function addChannel(type) {
    if (!S.notify.loaded) { toast('通知配置尚未加载，请稍后重试', true); return; }
    var cfg = notifyCfg();
    if (cfg.channels.length >= 20) { toast('最多支持 20 个推送通道', true); return; }
    var id = 'c' + Date.now().toString(36) + Math.floor(Math.random() * 1296).toString(36);
    var ch = type === 'bark'
      ? { id: id, name: 'Bark', type: 'bark', enabled: true, config: { server: 'https://api.day.app', key: '', group: 'SimGo', sound: '', level: 'active', call: false } }
      : { id: id, name: 'Webhook', type: 'webhook', enabled: true, config: { url: '', method: 'POST', headers: '', body: '' } };
    cfg.channels.push(ch);
    renderChannels();
    var items = $$('#channelList .channel-item');
    var last = items[items.length - 1];
    if (last && last.scrollIntoView) { try { last.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) { /* ignore */ } }
    toast('已添加' + (type === 'bark' ? ' Bark' : ' Webhook') + '通道：填写后点「保存」生效');
  }

  async function saveChannel(item, btn) {
    if (!item) return;
    var ch = readChannel(item);
    var channels = notifyCfg().channels;
    var idx = -1;
    for (var i = 0; i < channels.length; i++) if (channels[i].id === ch.id) { idx = i; break; }
    if (idx < 0) { toast('通道不存在，请刷新页面', true); return; }
    var next = clone(notifyCfg());
    next.channels[idx] = ch;
    if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
    try {
      await saveNotifyFull(next);
      renderNotifyAll();
      toast('通道已保存');
    } catch (e) {
      showChannelResult(item, false, '保存失败：' + e.message, '请检查填写内容后重试。');
      toast('保存失败：' + e.message, true);
    } finally {
      if (btn && document.body.contains(btn)) { btn.disabled = false; btn.textContent = '保存'; }
    }
  }

  async function testChannel(item, btn) {
    if (!item) return;
    var ch = readChannel(item);
    var pre = $('.ch-result', item);
    if (pre) { pre.hidden = false; pre.className = 'ch-result'; pre.textContent = '正在发送测试推送…'; }
    if (btn) { btn.disabled = true; btn.textContent = '测试中…'; }
    try {
      var res = await post('/api/notify/test', { channel: ch });
      var ok = !!res.ok;
      var head = ok ? ('测试成功' + (res.latency_ms ? '（' + res.latency_ms + ' ms）' : '') + (res.message ? ' · ' + res.message : '')) : ('测试失败：' + (res.message || '未知错误'));
      if (pre) {
        pre.className = 'ch-result ' + (ok ? 'ok' : 'bad');
        pre.textContent = head + '\n\n' + (res.detail || '');
      }
      toast(ok ? '测试推送已发送，请检查接收端' : ('测试失败：' + (res.message || '见详情')), !ok);
    } catch (e) {
      if (pre) { pre.className = 'ch-result bad'; pre.textContent = '测试请求失败：' + e.message; }
      toast('测试失败：' + e.message, true);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '测试'; }
    }
  }

  async function deleteChannel(item) {
    if (!item) return;
    var id = item.getAttribute('data-ch-id');
    var nameEl = $('.ch-name', item);
    var name = nameEl ? nameEl.textContent : '该通道';
    var ok = await confirmDialog('删除推送通道', '确定删除通道「' + name + '」？已引用它的规则将不再推送到该通道。', '删除', true);
    if (!ok) return;
    var next = clone(notifyCfg());
    next.channels = next.channels.filter(function (c) { return c.id !== id; });
    try {
      await saveNotifyFull(next);
      renderNotifyAll();
      toast('通道已删除');
    } catch (e) {
      toast('删除失败：' + e.message, true);
    }
  }

  // -------- 规则编辑器（全局默认 & 每卡单独共用） --------
  function ruleEditorHTML(scope, rules) {
    var evs = S.notify.events || [];
    var chs = notifyCfg().channels;
    var html = '';
    evs.forEach(function (ev) {
      var r = (rules && rules[ev.key]) || {};
      var enabled = r.enabled !== false;
      var title = r.title !== undefined ? r.title : (ev.default_title || '');
      var body = r.body !== undefined ? r.body : (ev.default_body || '');
      var chans = Array.isArray(r.channels) ? r.channels : [];
      var barkCall = r.bark_call !== undefined ? !!r.bark_call : !!ev.bark_call;
      html += '<details class="rule-item" data-event="' + esc(ev.key) + '" data-scope="' + esc(scope) + '">';
      html += '<summary><span class="rule-name">' + esc(ev.cn) + '</span><span class="rule-state ' + (enabled ? 'on' : 'off') + '">' + (enabled ? '已启用' : '已停用') + '</span></summary>';
      html += '<div class="rule-body">';
      if (ev.desc) html += '<div class="muted small">' + esc(ev.desc) + '</div>';
      html += '<label class="chk"><input type="checkbox" data-field="enabled"' + (enabled ? ' checked' : '') + '> 启用此通知</label>';
      if (ev.bark_call) {
        html += '<label class="chk"><input type="checkbox" data-field="bark_call"' + (barkCall ? ' checked' : '') + '> Bark 持续响铃（推送体带 call=1，仅 Bark 通道有效）</label>';
      }
      html += '<div class="field"><span class="field-label">推送通道</span><div class="ch-picks">';
      if (!chs.length) {
        html += '<span class="muted small">还没有推送通道：请先在上方添加 Bark 或 Webhook 通道并保存</span>';
      } else {
        chs.forEach(function (ch) {
          var ck = chans.indexOf(ch.id) >= 0;
          html += '<label class="pick"><input type="checkbox" data-field="channels" value="' + esc(ch.id) + '"' + (ck ? ' checked' : '') + '>' +
            esc(ch.name || ch.type) + '<span class="tag ' + (ch.type === 'bark' ? 'tag-bark' : 'tag-hook') + '">' + (ch.type === 'bark' ? 'Bark' : 'Webhook') + '</span>' +
            (ch.enabled === false ? '<span class="tag">已停用</span>' : '') + '</label>';
        });
      }
      html += '</div></div>';
      html += '<label class="field"><span class="field-label">标题模板</span><input type="text" data-field="title" value="' + esc(title) + '" maxlength="200" autocomplete="off"></label>';
      html += '<label class="field"><span class="field-label">正文模板</span><textarea data-field="body" rows="3" maxlength="2000">' + esc(body) + '</textarea></label>';
      html += '<div class="var-chips"><span class="muted small">插入变量：</span>';
      (ev.vars || []).forEach(function (v) {
        var meta = (S.notify.vars || []).filter(function (x) { return x.key === v; })[0];
        html += '<button type="button" class="var-chip" data-act="var-insert" data-var="' + esc(v) + '" title="' + esc(meta ? meta.desc : v) + '">{{' + esc(v) + '}}</button>';
      });
      html += '</div>';
      html += '<div class="rule-actions"><button type="button" class="btn tiny ghost" data-act="rule-preview">预览渲染结果</button>' +
        '<button type="button" class="btn tiny ghost" data-act="rule-reset">恢复默认模板</button></div>';
      html += '<pre class="rule-preview" hidden></pre>';
      html += '</div></details>';
    });
    return html;
  }

  function collectRules(scopeEl) {
    var out = {};
    $$('.rule-item', scopeEl).forEach(function (item) {
      var ev = item.getAttribute('data-event');
      var en = $('[data-field="enabled"]', item);
      var ti = $('[data-field="title"]', item);
      var bo = $('[data-field="body"]', item);
      var bc = $('[data-field="bark_call"]', item);
      var chans = $$('input[data-field="channels"]:checked', item).map(function (c) { return c.value; });
      out[ev] = {
        enabled: en ? en.checked : true,
        channels: chans,
        title: ti ? ti.value : '',
        body: bo ? bo.value : '',
        bark_call: bc ? bc.checked : false
      };
    });
    return out;
  }

  function renderGlobalRules() {
    var box = $('#globalRules');
    if (!box) return;
    if (!S.notify.loaded) { box.innerHTML = '<div class="empty small">加载中…</div>'; return; }
    if (!(S.notify.events || []).length) { box.innerHTML = '<div class="empty small error">未获取到通知事件定义</div>'; return; }
    box.innerHTML = ruleEditorHTML('global', notifyCfg().default_rules || {});
  }

  async function saveGlobalRules(btn) {
    if (!S.notify.loaded) { toast('通知配置尚未加载，请稍后重试', true); return; }
    var box = $('#globalRules');
    if (!box) return;
    var rules = collectRules(box);
    if (!Object.keys(rules).length) { toast('没有可保存的规则', true); return; }
    var next = clone(notifyCfg());
    next.default_rules = rules;
    if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
    try {
      await saveNotifyFull(next);
      renderNotifyAll();
      toast('全局默认规则已保存');
    } catch (e) {
      toast('保存失败：' + e.message, true);
    } finally {
      if (btn && document.body.contains(btn)) { btn.disabled = false; btn.textContent = '保存默认规则'; }
    }
  }

  function updateCardNotifyState(dev) {
    var card = dashItemEl(dev);
    if (!card) return;
    var el = $('[data-role="notify-state"]', card);
    if (!el) return;
    if (!S.notify.loaded) { el.textContent = ''; return; }
    var sc = notifyCfg().sim_rules[dev];
    if (sc && sc.custom) el.textContent = sc.master === false ? '单独设置 · 已停用' : '单独设置 · 已启用';
    else el.textContent = '使用全局默认';
  }

  function simNotifyHTML(dev) {
    var cfg = notifyCfg();
    var sr = cfg.sim_rules[dev] || { custom: false, master: true, rules: {} };
    var custom = !!sr.custom;
    var master = sr.master !== false;
    var rules = (sr.rules && Object.keys(sr.rules).length) ? sr.rules : (cfg.default_rules || {});
    var h = '';
    h += '<label class="chk"><input type="checkbox" data-field="sim-custom"' + (custom ? ' checked' : '') + '> 该号码卡单独设置通知规则（不使用全局默认）</label>';
    h += '<div class="sim-notify-editor"' + (custom ? '' : ' hidden') + '>';
    h += '<label class="chk"><input type="checkbox" data-field="sim-master"' + (master ? ' checked' : '') + '> 启用该卡通知（关闭后该卡所有事件都不推送）</label>';
    h += '<div class="muted small">该卡的事件规则（勾选通道后才会推送；模板写法 {{变量}}，可点下方变量插入）。</div>';
    h += '<div class="rule-list">' + ruleEditorHTML('sim:' + dev, rules) + '</div>';
    h += '</div>';
    h += '<div class="sim-notify-foot"><span class="sim-notify-status muted small" data-role="sim-notify-status"></span>' +
      '<button type="button" class="btn tiny primary" data-act="sim-notify-save" data-device="' + esc(dev) + '">保存本卡通知设置</button></div>';
    return h;
  }

  function updateSimNotifyView(body) {
    if (!body) return;
    var c = $('[data-field="sim-custom"]', body);
    var ed = $('.sim-notify-editor', body);
    var st = $('[data-role="sim-notify-status"]', body);
    if (c && ed) ed.hidden = !c.checked;
    if (!st) return;
    if (!c || !c.checked) { st.textContent = '当前使用全局默认规则'; return; }
    var m = $('[data-field="sim-master"]', body);
    st.textContent = (m && !m.checked) ? '单独设置：该卡通知已停用' : '单独设置：该卡通知已启用（修改后请点保存）';
  }

  function setCardNotifyBody(details) {
    var dev = details.getAttribute('data-device');
    var body = $('.card-notify-body', details);
    if (!body) return;
    if (!S.notify.loaded) {
      body.innerHTML = '<div class="empty small">通知配置加载中…</div>';
      return;
    }
    body.innerHTML = simNotifyHTML(dev);
    body.setAttribute('data-ver', String(S.notify.version));
    updateSimNotifyView(body);
  }

  function onCardNotifyToggle(details) {
    if (!details.open) return;
    var body = $('.card-notify-body', details);
    if (!body) return;
    var ver = String(S.notify.version);
    if (S.notify.loaded && body.getAttribute('data-ver') === ver && body.innerHTML.trim()) return;
    if (!S.notify.loaded) {
      body.innerHTML = '<div class="empty small">通知配置加载中…</div>';
      loadNotify(true);
      return;
    }
    body.innerHTML = simNotifyHTML(details.getAttribute('data-device'));
    body.setAttribute('data-ver', ver);
    updateSimNotifyView(body);
  }

  function refreshCardNotifies() {
    $$('#dashSummary .sim-item').forEach(function (card) {
      var details = $('.card-notify', card);
      if (!details) return;
      var body = $('.card-notify-body', card);
      if (!body) return;
      if (details.open) setCardNotifyBody(details);
      else body.setAttribute('data-ver', '');
    });
  }

  async function saveSimNotify(dev, btn) {
    var card = dashItemEl(dev);
    if (!card) return;
    var body = $('.card-notify-body', card);
    if (!body) return;
    if (!S.notify.loaded) { toast('通知配置尚未加载，请稍后重试', true); return; }
    var customEl = $('[data-field="sim-custom"]', body);
    var masterEl = $('[data-field="sim-master"]', body);
    var custom = !!(customEl && customEl.checked);
    var master = !(masterEl && !masterEl.checked);
    var rules = collectRules(body);
    var next = clone(notifyCfg());
    next.sim_rules = next.sim_rules || {};
    next.sim_rules[dev] = { custom: custom, master: master, rules: rules };
    if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
    try {
      await saveNotifyFull(next);
      updateCardNotifyState(dev);
      var st = $('[data-role="sim-notify-status"]', body);
      if (st) st.textContent = '已保存 ' + nowClock();
      toast('已保存 ' + devTag(dev) + ' 的通知设置');
    } catch (e) {
      toast('保存失败：' + e.message, true);
    } finally {
      if (btn && document.body.contains(btn)) { btn.disabled = false; btn.textContent = '保存本卡通知设置'; }
    }
  }

  async function previewRule(btn) {
    var item = btn.closest('.rule-item');
    if (!item) return;
    var ev = item.getAttribute('data-event');
    var scope = item.getAttribute('data-scope') || '';
    var device = scope.indexOf('sim:') === 0 ? scope.slice(4) : '';
    var ti = $('[data-field="title"]', item);
    var bo = $('[data-field="body"]', item);
    var pre = $('.rule-preview', item);
    if (pre) { pre.hidden = false; pre.className = 'rule-preview'; pre.textContent = '渲染中…'; }
    try {
      var res = await post('/api/notify/preview', { event: ev, device: device, title: ti ? ti.value : '', body: bo ? bo.value : '' });
      if (pre) {
        pre.className = 'rule-preview';
        pre.textContent = '标题：' + (res.title || '') + '\n正文：' + (res.body || '') + '\n\n（示例数据预览' + (device ? '，卡：' + device : '，未指定卡') + '；实际发送时按真实事件填充变量）';
      }
    } catch (e) {
      if (pre) { pre.className = 'rule-preview bad'; pre.textContent = '预览失败：' + e.message; }
    }
  }

  function resetRule(btn) {
    var item = btn.closest('.rule-item');
    if (!item) return;
    var key = item.getAttribute('data-event');
    var meta = (S.notify.events || []).filter(function (e) { return e.key === key; })[0];
    if (!meta) return;
    var en = $('[data-field="enabled"]', item);
    if (en) {
      en.checked = true;
      var st = $('.rule-state', item);
      if (st) { st.textContent = '已启用'; st.className = 'rule-state on'; }
    }
    var bc = $('[data-field="bark_call"]', item);
    if (bc) bc.checked = !!meta.bark_call;
    var ti = $('[data-field="title"]', item);
    if (ti) ti.value = meta.default_title || '';
    var bo = $('[data-field="body"]', item);
    if (bo) bo.value = meta.default_body || '';
    var pre = $('.rule-preview', item);
    if (pre) { pre.hidden = true; pre.textContent = ''; }
    toast('已恢复默认模板（保存后生效）');
  }

  function insertVar(btn) {
    var item = btn.closest('.rule-item');
    if (!item) return;
    var token = '{{' + btn.getAttribute('data-var') + '}}';
    var input = S.lastRuleInput;
    if (!input || !item.contains(input)) input = $('[data-field="body"]', item);
    if (!input) return;
    try {
      var start = input.selectionStart, end = input.selectionEnd;
      if (typeof start === 'number' && typeof end === 'number') {
        input.value = input.value.slice(0, start) + token + input.value.slice(end);
        var pos = start + token.length;
        input.selectionStart = input.selectionEnd = pos;
      } else {
        input.value += token;
      }
      S.lastRuleInput = input;
      input.focus();
    } catch (e) {
      input.value += token;
    }
  }

  async function loadNotifyLog(silent) {
    var box = $('#notifyLogList');
    if (!box) return;
    try {
      var data = await api('/api/notify/log?limit=40');
      var logs = data.logs || [];
      var nls = $('#notifyLogState'); if (nls) nls.textContent = logs.length ? ('最近 ' + logs.length + ' 条') : '暂无记录';
      if (!logs.length) {
        box.innerHTML = '<div class="empty small">暂无通知记录（事件触发或测试推送后会出现在这里）</div>';
        return;
      }
      box.innerHTML = logs.map(function (l) {
        var ok = !!l.ok;
        return '<details class="log-item"><summary>' +
          '<span class="' + (ok ? 'log-ok' : 'log-bad') + '">' + (ok ? '成功' : '失败') + '</span>' +
          '<strong>' + esc(l.event_cn || l.event) + '</strong>' +
          (l.device ? '<span class="dev-tag">' + esc(devTag(l.device)) + '</span>' : '') +
          '<span class="log-ch">' + esc(l.channel || '') + '</span>' +
          '<span class="log-time">' + esc(fmtSmart(l.ts)) + (l.latency_ms ? ' · ' + l.latency_ms + 'ms' : '') + '</span>' +
          '</summary>' +
          '<div class="muted small" style="padding:0 9px 6px">' + esc(l.title || '') + (l.error ? ' · 错误：' + esc(l.error) : '') + '</div>' +
          (l.detail ? '<pre class="log-detail">' + esc(l.detail) + '</pre>' : '') +
          '</details>';
      }).join('');
    } catch (e) {
      if (!silent) toast('通知记录加载失败：' + e.message, true);
    }
  }

  // ------------------------------------------------------------------
  // 仪表盘：系统信息
  // ------------------------------------------------------------------
  function renderSys() {
    var box = $('#sysInfo');
    if (!box) return;
    var st = S.status;
    if (!st) { box.innerHTML = '<div class="empty small">加载中…</div>'; return; }
    var sip = st.sip || {};
    var web = st.web_sip || {};
    var host = location.hostname;
    var httpUrl = 'http://' + host + ':' + (st.web_port || 8088);
    var httpsUrl = 'https://' + host + ':' + (st.web_https_port || 8443);
    var rows = [];
    rows.push(ledgerRow('运行时间', esc(st.uptime ? fmtUptime(st.uptime) : '—')));
    rows.push(ledgerRow('Asterisk', st.asterisk_ok
      ? '<span class="state-line"><span class="dot ok"></span>正常</span>'
      : '<span class="state-line"><span class="dot bad"></span>未就绪</span>'));
    rows.push(ledgerRow('软件电话分机', sip.ext
      ? esc(sip.ext) + ' · ' + (sip.online ? '在线（当前终端 ' + (sip.count || 0) + '）' : '离线') + ' <span class="muted small">TLS ' + esc(host) + ':52060</span>'
      : '—'));
    rows.push(ledgerRow('网页电话分机', web.ext
      ? esc(web.ext) + ' · ' + (web.online ? '在线（当前终端 ' + (web.count || 0) + '）' : '离线')
      : '—'));
    rows.push(ledgerRow('HTTP 入口', '<span class="mono">' + esc(httpUrl) + '</span>'));
    rows.push(ledgerRow('HTTPS 入口', '<span class="mono">' + esc(httpsUrl) + '</span>' + (st.https_available ? '' : ' <span class="muted small">（未检测到证书）</span>')));
    rows.push(ledgerRow('当前访问', window.isSecureContext
      ? '<span class="state-line"><span class="dot ok"></span>HTTPS / 安全上下文，可使用网页电话</span>'
      : '<span class="state-line"><span class="dot warn"></span>HTTP 访问，网页电话需改用 HTTPS 地址</span>'));
    rows.push(ledgerRow('号码卡', esc(S.sims.length + ' 张' + (S.sims.length ? '（' + S.sims.map(function (s) { return '卡' + (devIndex(s.device) + 1); }).join('、') + '）' : ''))));
    box.innerHTML = ledgers(rows);
  }

  // ------------------------------------------------------------------
  // 视图切换 / 跳转
  // ------------------------------------------------------------------
  function switchView(name) {
    if (['dial', 'calls', 'sms', 'dash'].indexOf(name) < 0) name = 'dial';
    var changed = S.view !== name;
    S.view = name;
    $$('.view').forEach(function (v) { v.classList.toggle('active', v.id === 'view-' + name); });
    $$('.tab').forEach(function (b) { b.classList.toggle('active', b.getAttribute('data-view') === name); });
    var t = VIEW_TITLES[name] || ['SimGo', ''];
    var vt = $('#viewTitle'); if (vt) vt.textContent = t[0];
    var vs = $('#viewSub'); if (vs) vs.textContent = t[1];
    if (name === 'dial') {
      loadStatus();
    } else if (name === 'calls') {
      if (changed || !S.calls.loadedOnce) loadCalls();
    } else if (name === 'sms') {
      loadThreads(true);
      if (S.sms.current) loadMessages(false);
    } else if (name === 'dash') {
      renderDashLive();
      renderSys();
      loadDashboardOpLog(true);
      if (!S.notify.loaded) loadNotify();
      else loadNotifyLog(true);
    }
    if (window.SimgoCall && window.SimgoCall.onShow) window.SimgoCall.onShow();
    try { if (history.replaceState) history.replaceState(null, '', '#' + name); } catch (e) { /* ignore */ }
  }

  function goCalls(dev, filter) {
    S.calls.device = dev || '';
    S.calls.filter = filter === 'missed' ? 'missed' : 'all';
    S.calls.selectMode = false;
    S.calls.selected = {};
    S.calls.loadedOnce = false;
    var sel = $('#callsDevice'); if (sel) sel.value = S.calls.device;
    S.calls.items = [];
    $$('#callsFilter button').forEach(function (b) {
      b.classList.toggle('active', b.getAttribute('data-filter') === S.calls.filter);
    });
    var box = $('#callsList'); if (box) box.innerHTML = '<div class="empty">加载中…</div>';
    updateCallsSelectionUI();
    switchView('calls');
  }

  function goSms(dev) {
    if (S.sms.current) closeThread();
    S.sms.device = dev || '';
    S.sms.threadSig = '';
    var sel = $('#smsDevice'); if (sel) sel.value = S.sms.device;
    switchView('sms');
  }

  function dialFrom(peer) {
    var num = clientNorm(peer || '');
    if (!/^\+?\d{5,20}$/.test(num)) { toast('该记录没有可回拨的号码', true); return; }
    switchView('dial');
    if (window.SimgoCall && window.SimgoCall.setNumber) window.SimgoCall.setNumber(num);
    var view = $('#view-dial'); if (view) view.scrollTop = 0;
  }

  function smsTo(peer) {
    var num = clientNorm(peer || '');
    if (!/^\+?\d{5,20}$/.test(num)) { toast('该记录没有号码', true); return; }
    if (S.sms.device) {
      S.sms.device = '';
      S.sms.threadSig = '';
      var sel = $('#smsDevice'); if (sel) sel.value = '';
    }
    switchView('sms');
    openThread(num);
  }

  // ------------------------------------------------------------------
  // 事件委托
  // ------------------------------------------------------------------
  var swipeState = null;
  function closeSwipes(except) {
    $$('#callsList .call-swipe.open').forEach(function (w) {
      if (w !== except) w.classList.remove('open');
    });
  }
  function onCallsPointerDown(ev) {
    if (S.calls.selectMode) return;
    if (ev.pointerType === 'mouse' && ev.button !== 0) return;
    var t = ev.target;
    if (!t || !t.closest) return;
    if (t.closest('button, a, audio, input, .rec-box')) return;
    var row = t.closest('.call-row');
    if (!row) return;
    var wrap = row.parentElement;
    if (!wrap || !wrap.classList.contains('call-swipe')) return;
    var base = wrap.classList.contains('open') ? -84 : 0;
    swipeState = { wrap: wrap, row: row, startX: ev.clientX, startY: ev.clientY, base: base, horiz: false, tx: null, id: ev.pointerId };
  }
  function onCallsPointerMove(ev) {
    var st = swipeState;
    if (!st || st.id !== ev.pointerId) return;
    var dx = ev.clientX - st.startX;
    var dy = ev.clientY - st.startY;
    if (!st.horiz) {
      if (Math.abs(dx) < 8 && Math.abs(dy) < 8) return;
      if (Math.abs(dy) > Math.abs(dx)) { swipeState = null; return; }
      st.horiz = true;
      try { st.row.setPointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    }
    var tx = Math.max(-84, Math.min(st.base + dx, 0));
    st.tx = tx;
    st.row.style.transition = 'none';
    st.row.style.transform = 'translateX(' + tx + 'px)';
  }
  function onCallsPointerUp(ev) {
    var st = swipeState;
    if (!st || st.id !== ev.pointerId) return;
    swipeState = null;
    if (!st.horiz) return;
    st.row.style.transition = '';
    st.row.style.transform = '';
    var tx = (st.tx === null) ? st.base : st.tx;
    if (tx <= -42) { closeSwipes(st.wrap); st.wrap.classList.add('open'); }
    else { st.wrap.classList.remove('open'); }
    try { st.row.releasePointerCapture(ev.pointerId); } catch (e) { /* ignore */ }
    var suppress = function (e) {
      e.stopPropagation();
      e.preventDefault();
      st.row.removeEventListener('click', suppress, true);
    };
    st.row.addEventListener('click', suppress, true);
  }
  function toggleRecMenu(btn) {
    var box = btn.closest('.rec-box');
    if (!box) return;
    var menu = $('.rec-menu', box);
    if (!menu) return;
    var willOpen = menu.hidden;
    $$('.rec-menu').forEach(function (m) { m.hidden = true; });
    menu.hidden = !willOpen;
  }
  function onSwipeDelete(btn) {
    if (btn.getAttribute('data-confirm') === '1') {
      btn.removeAttribute('data-confirm');
      btn.disabled = true;
      deleteCallsNow(btn.getAttribute('data-id'));
      return;
    }
    $$('#callsList .call-swipe-del').forEach(function (b) {
      if (b !== btn) { b.removeAttribute('data-confirm'); b.textContent = '删除'; }
    });
    btn.setAttribute('data-confirm', '1');
    btn.textContent = '确认删除';
    setTimeout(function () {
      if (btn.getAttribute('data-confirm') === '1') {
        btn.removeAttribute('data-confirm');
        btn.textContent = '删除';
      }
    }, 2600);
  }

  function handleAction(act, el) {
    switch (act) {
      case 'goto-dash': switchView('dash'); break;
      case 'dash-toggle': toggleDashItem(el.getAttribute('data-device')); break;
      case 'alias-edit': editAlias(el.getAttribute('data-device')); break;
      case 'go-missed': goCalls(el.getAttribute('data-device'), 'missed'); break;
      case 'go-unread': goSms(el.getAttribute('data-device')); break;
      case 'power': onSwitchClick(act, el); break;
      case 'call-swipe-del': onSwipeDelete(el); break;
      case 'rec-menu-toggle': toggleRecMenu(el); break;
      case 'sms-del': deleteSmsMessage(el.getAttribute('data-id')); break;
      case 'sig-help': toggleSigPop(el); break;
      case 'mod-help': toggleHelpPop(el, 'mod'); break;
      case 'traffic-sample': sampleTraffic(el.getAttribute('data-device'), el); break;
      case 'traffic-reset': resetTraffic(el.getAttribute('data-device')); break;
      case 'sim-notify-save': saveSimNotify(el.getAttribute('data-device'), el); break;
      case 'rule-preview': previewRule(el); break;
      case 'rule-reset': resetRule(el); break;
      case 'var-insert': insertVar(el); break;
      case 'ch-test': testChannel(el.closest('.channel-item'), el); break;
      case 'ch-save': saveChannel(el.closest('.channel-item'), el); break;
      case 'ch-del': deleteChannel(el.closest('.channel-item')); break;
      case 'open-thread': if (!S.sms.selectMode) openThread(el.getAttribute('data-number')); break;
      case 'call-dial': dialFrom(el.getAttribute('data-peer')); break;
      case 'call-sms': smsTo(el.getAttribute('data-peer')); break;
      case 'call-rec-del': deleteRecording(el.getAttribute('data-id'), el); break;
      case 'call-del': deleteCallsByIds([el.getAttribute('data-id')]); break;
      default: break;
    }
  }

  function bindDelegates() {
    document.addEventListener('click', function (ev) {
      var t = ev.target;
      if (!t || !t.closest) return;
      if (!t.closest('[data-act="rec-menu-toggle"]')) {
        $$('.rec-menu').forEach(function (m) { m.hidden = true; });
      }
      if (!t.closest('.call-swipe')) closeSwipes(null);
      if (!t.closest('.sig-pop') && !t.closest('[data-act="sig-help"]') && !t.closest('[data-act="mod-help"]')) closeSigPop();
      var actEl = t.closest('[data-act]');
      if (actEl) {
        var act = actEl.getAttribute('data-act');
        // 规则项内部的 data-act 按钮不在 label 内，直接处理
        handleAction(act, actEl);
        return;
      }
      var tab = t.closest('.tab');
      if (tab) { switchView(tab.getAttribute('data-view')); return; }
      var chip = t.closest('.sim-chip[data-device]');
      if (chip) { selectDevice(chip.getAttribute('data-device')); return; }
      var f = t.closest('#callsFilter button');
      if (f) {
        S.calls.filter = f.getAttribute('data-filter') === 'missed' ? 'missed' : 'all';
        S.calls.loadedOnce = false;
        S.calls.items = [];
        S.calls.selected = {};
        $$('#callsFilter button').forEach(function (b) { b.classList.toggle('active', b === f); });
        var box = $('#callsList'); if (box) box.innerHTML = '<div class="empty">加载中…</div>';
        updateCallsSelectionUI();
        loadCalls();
        return;
      }
    });

    document.addEventListener('change', function (ev) {
      var t = ev.target;
      if (!t) return;
      if (t.id === 'callsSelectAll') {
        if (t.checked) S.calls.items.forEach(function (c) { S.calls.selected[c.id] = true; });
        else S.calls.selected = {};
        renderCalls();
        return;
      }
      if (t.classList && t.classList.contains('call-check')) {
        var id = t.getAttribute('data-id');
        if (t.checked) S.calls.selected[id] = true; else delete S.calls.selected[id];
        updateCallsSelectionUI();
        return;
      }
      if (t.id === 'smsSelectAll') {
        if (t.checked) S.sms.threads.forEach(function (x) { S.sms.selectedThreads[x.number] = true; });
        else S.sms.selectedThreads = {};
        renderThreads();
        return;
      }
      if (t.classList && t.classList.contains('thread-check')) {
        var num = t.getAttribute('data-number');
        if (t.checked) S.sms.selectedThreads[num] = true; else delete S.sms.selectedThreads[num];
        updateSmsSelectionUI();
        return;
      }
      if (t.id === 'callsDevice') {
        S.calls.device = t.value || '';
        S.calls.loadedOnce = false;
        S.calls.items = [];
        S.calls.selected = {};
        var box = $('#callsList'); if (box) box.innerHTML = '<div class="empty">加载中…</div>';
        updateCallsSelectionUI();
        loadCalls();
        return;
      }
      if (t.id === 'smsDevice') {
        var nd = t.value || '';
        if (nd !== S.sms.device) {
          S.sms.device = nd;
          S.sms.threadSig = '';
          if (S.sms.current) closeThread();
          S.sms.threads = [];
          renderThreads();
          loadThreads();
        }
        return;
      }
      if (t.id === 'smsSendDevice') {
        S.sms.sendDevice = t.value || '';
        S.sms.sendDeviceManual = true;
        return;
      }
      var field = t.getAttribute ? t.getAttribute('data-field') : '';
      if (field === 'sim-custom' || field === 'sim-master') {
        updateSimNotifyView(t.closest('.card-notify-body'));
        return;
      }
      if (field === 'enabled' && t.closest('.rule-item')) {
        var item = t.closest('.rule-item');
        var st = $('.rule-state', item);
        if (st) { st.textContent = t.checked ? '已启用' : '已停用'; st.className = 'rule-state ' + (t.checked ? 'on' : 'off'); }
        return;
      }
    });

    document.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Enter' && ev.key !== ' ') return;
      var t = ev.target;
      if (!t || !t.closest) return;
      var row = t.closest('.sim-row[data-act="dash-toggle"]');
      if (!row || t !== row) return;
      ev.preventDefault();
      toggleDashItem(row.getAttribute('data-device'));
    });

    document.addEventListener('focusin', function (ev) {
      var t = ev.target;
      if (!t || !t.closest) return;
      var f = t.getAttribute ? t.getAttribute('data-field') : '';
      if ((f === 'title' || f === 'body') && t.closest('.rule-item')) S.lastRuleInput = t;
    });
  }

  // ------------------------------------------------------------------
  // 3.18 页内登录 / 会话
  // ------------------------------------------------------------------
  function showBoot(show) {
    var b = $('#bootView');
    if (b) b.hidden = !show;
  }

  function setLoginError(msg) {
    var el = $('#loginError');
    if (!el) return;
    if (!msg) { el.hidden = true; el.textContent = ''; return; }
    el.hidden = false;
    el.textContent = msg;
  }

  function showLoginView(msg) {
    S.auth.ok = false;
    var app = $('#app'), lv = $('#loginView');
    showBoot(false);
    if (app) app.hidden = true;
    if (lv) lv.hidden = false;
    setLoginError(msg || '');
    var lp = $('#loginPass'), lu = $('#loginUser'), submit = $('#loginSubmit'), eye = $('#loginEye');
    if (submit) { submit.disabled = false; submit.textContent = '登录'; }
    if (eye) { eye.textContent = '显示'; eye.setAttribute('aria-label', '显示密码'); }
    if (lp) lp.type = 'password';
    setTimeout(function () {
      try {
        if (lu && !lu.value) lu.focus();
        else if (lp) lp.focus();
      } catch (e) { /* ignore */ }
    }, 60);
  }

  function showAppView() {
    var app = $('#app'), lv = $('#loginView');
    showBoot(false);
    if (lv) lv.hidden = true;
    if (app) app.hidden = false;
    var lo = $('#logoutBtn');
    if (lo) lo.hidden = !S.auth.required;
  }

  async function refreshSession() {
    var res = await fetch('/api/session', { cache: 'no-store', credentials: 'same-origin' });
    var data = await res.json();
    S.auth.required = !!data.auth_required;
    S.auth.user = data.user || '';
    S.auth.ok = !!data.authenticated || !data.auth_required;
    S.auth.checking = false;
    return data;
  }

  async function onLoginSubmit(ev) {
    if (ev) ev.preventDefault();
    var lu = $('#loginUser'), lp = $('#loginPass'), btn = $('#loginSubmit');
    var user = lu ? String(lu.value || '').trim() : '';
    var pass = lp ? String(lp.value || '') : '';
    if (!user) { setLoginError('请输入用户名'); if (lu) lu.focus(); return; }
    if (!pass) { setLoginError('请输入密码'); if (lp) lp.focus(); return; }
    setLoginError('');
    if (btn) { btn.disabled = true; btn.textContent = '登录中…'; }
    try {
      var res = await fetch('/api/login', {
        method: 'POST',
        cache: 'no-store',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: user, password: pass })
      });
      var data = null;
      try { data = await res.json(); } catch (e) { data = null; }
      if (res.ok && data && data.ok) {
        S.auth.ok = true;
        S.auth.user = data.user || user;
        S.auth.required = data.auth_required !== false;
        if (lp) lp.value = '';
        await startApp();
        return;
      }
      setLoginError((data && data.error) || ('登录失败（HTTP ' + res.status + '）'));
      if (lp) { lp.value = ''; lp.focus(); }
    } catch (e) {
      setLoginError('无法连接 SimGo 服务，请确认 NAS 在线后重试');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '登录'; }
    }
  }

  async function onLogoutClick() {
    try {
      await fetch('/api/logout', {
        method: 'POST', cache: 'no-store', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: '{}'
      });
    } catch (e) { /* ignore */ }
    S.auth.ok = false;
    location.reload();
  }

  function handleApiUnauthorized() {
    if (S.auth.checking) return;
    var lv = $('#loginView');
    var already = !!(lv && !lv.hidden);
    S.auth.ok = false;
    if (!already) showLoginView('登录已过期，请重新登录');
  }

  function bindLoginUI() {
    var form = $('#loginForm');
    if (form) form.addEventListener('submit', onLoginSubmit);
    var eye = $('#loginEye');
    if (eye) eye.addEventListener('click', function () {
      var lp = $('#loginPass');
      if (!lp) return;
      var show = lp.type === 'password';
      lp.type = show ? 'text' : 'password';
      eye.textContent = show ? '隐藏' : '显示';
      eye.setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
      try { lp.focus(); } catch (e) { /* ignore */ }
    });
  }

  // ------------------------------------------------------------------
  // 3.18 Web App 通知（Web Push）：设置开关 / 授权订阅 / 测试
  // ------------------------------------------------------------------
  function pushSupported() {
    if (window.isSecureContext === false) return false;
    return !!(('serviceWorker' in navigator) && ('PushManager' in window) && ('Notification' in window));
  }

  function urlBase64ToUint8Array(base64String) {
    var padding = '='.repeat((4 - (base64String.length % 4)) % 4);
    var base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
    var raw = atob(base64);
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function bufToB64Url(buf) {
    var bytes = new Uint8Array(buf), s = '';
    for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function subToJSON(sub) {
    if (sub && typeof sub.toJSON === 'function') {
      try {
        var j = sub.toJSON();
        if (j && j.endpoint && j.keys && j.keys.p256dh && j.keys.auth) return j;
      } catch (e) { /* fallback */ }
    }
    return {
      endpoint: sub.endpoint,
      keys: { p256dh: bufToB64Url(sub.getKey('p256dh')), auth: bufToB64Url(sub.getKey('auth')) }
    };
  }

  async function getLocalSubscription() {
    if (!pushSupported() || !navigator.serviceWorker) return null;
    try {
      var reg = await navigator.serviceWorker.getRegistration('/');
      if (!reg || !reg.pushManager) return null;
      return await reg.pushManager.getSubscription();
    } catch (e) { return null; }
  }

  async function refreshPushCard() {
    S.push.localSub = await getLocalSubscription();
    renderPushCard();
  }

  async function loadPushConfig(silent) {
    try {
      var data = await api('/api/push/config');
      S.push.enabled = !!data.enabled;
      S.push.subscriptions = Number(data.subscriptions || 0);
      S.push.vapid = data.vapid_public_key || '';
    } catch (e) {
      if (!silent) toast('Web App 通知状态读取失败：' + (e && e.message ? e.message : e), true);
    }
    S.push.loaded = true;
    renderPushCard();
  }

  function renderPushCard() {
    var card = $('#webPushCard');
    if (!card) return;
    var btn = $('#webPushToggle'), label = $('#webPushToggleText'), status = $('#webPushStatus');
    var testBtn = $('#webPushTest'), resubBtn = $('#webPushResub');
    var supported = pushSupported();
    S.push.supported = supported;
    var perm = 'default';
    try { perm = (window.Notification && window.Notification.permission) || 'default'; } catch (e) { perm = 'default'; }
    S.push.perm = perm;
    if (btn) {
      btn.disabled = S.push.busy || !supported;
      btn.classList.toggle('on', !!S.push.enabled);
      btn.classList.toggle('busy', !!S.push.busy);
      btn.setAttribute('aria-checked', S.push.enabled ? 'true' : 'false');
      if (label) label.textContent = S.push.busy ? '处理中…' : (S.push.enabled ? '已开启' : '关闭');
    }
    if (status) {
      var txt = '', cls = '';
      if (!S.push.loaded) {
        txt = '正在读取状态…';
      } else if (!supported) {
        txt = '当前环境不支持系统通知。iPhone 请用 https://<NAS>:8443 打开并在 Safari 里「添加到主屏幕」，再从主屏幕图标进入本页；电脑浏览器请用 https 或 localhost 访问。';
        cls = 'warn';
      } else if (S.push.enabled) {
        if (perm === 'denied') {
          txt = '服务端已开启，但本机通知权限被拒绝：请到 iPhone「设置 → 通知 → SimGo」中允许通知，再点下方「授权当前设备」。';
          cls = 'warn';
        } else if (perm !== 'granted') {
          txt = '服务端已开启，但当前设备尚未授权通知：点击上方开关重新开启并允许通知。';
          cls = 'warn';
        } else if (!S.push.localSub) {
          txt = '服务端已开启，已订阅 ' + S.push.subscriptions + ' 台设备；当前设备尚未订阅，点下方「授权当前设备」即可接收通知。';
          cls = 'warn';
        } else {
          txt = '已开启：已订阅 ' + S.push.subscriptions + ' 台设备；所有已启用规则的通知都会同时以系统通知推送。';
          cls = 'on';
        }
      } else {
        txt = '未开启。打开开关时系统会请求通知权限；授权后的设备会收到来电、短信等系统通知。';
      }
      status.textContent = txt;
      status.className = 'webpush-status' + (cls ? ' ' + cls : '');
    }
    if (testBtn) testBtn.hidden = !(S.push.enabled && S.push.subscriptions > 0);
    if (resubBtn) resubBtn.hidden = !(supported && perm === 'granted' && S.push.enabled && !S.push.localSub);
  }

  function hidePushResult() {
    var pre = $('#webPushResult');
    if (pre) { pre.hidden = true; pre.textContent = ''; }
  }

  async function enableWebPush() {
    if (S.push.busy) return;
    if (!pushSupported()) {
      toast('当前环境不支持系统通知：iPhone 请用 https 地址打开并「添加到主屏幕」后从图标启动', true);
      return;
    }
    S.push.busy = true;
    renderPushCard();
    try {
      // 必须在用户点击的同一调用栈里申请权限（iOS 要求用户手势）
      var perm = 'default';
      try { perm = await Notification.requestPermission(); } catch (e) { perm = 'denied'; }
      if (perm !== 'granted') {
        S.push.perm = perm;
        toast(perm === 'denied' ? '通知权限被拒绝：请到 iPhone 设置 → 通知 → SimGo 开启后重试' : '没有允许通知，无法开启', true);
        return;
      }
      var cfg = await api('/api/push/config');
      var vapid = cfg.vapid_public_key || S.push.vapid;
      if (!vapid) throw new Error('服务端没有返回推送公钥');
      if (!navigator.serviceWorker) throw new Error('浏览器不支持 Service Worker');
      var reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
      await navigator.serviceWorker.ready;
      var sub = await reg.pushManager.getSubscription();
      if (!sub) {
        sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(vapid)
        });
      }
      await post('/api/push/subscribe', { subscription: subToJSON(sub), ua: navigator.userAgent });
      var res = await post('/api/push/config', { enabled: true });
      S.push.enabled = !!res.enabled;
      S.push.subscriptions = Number(res.subscriptions || 0);
      S.push.vapid = res.vapid_public_key || vapid;
      S.push.localSub = sub;
      S.push.loaded = true;
      hidePushResult();
      toast(res.message || '已开启 Web App 通知');
    } catch (e) {
      toast('开启失败：' + (e && e.message ? e.message : e), true);
    } finally {
      S.push.busy = false;
      renderPushCard();
    }
  }

  async function disableWebPush() {
    if (S.push.busy) return;
    S.push.busy = true;
    renderPushCard();
    try {
      var sub = await getLocalSubscription();
      var endpoint = sub ? sub.endpoint : '';
      var res = await post('/api/push/config', { enabled: false });
      S.push.enabled = false;
      S.push.subscriptions = Number(res.subscriptions || 0);
      if (endpoint) { try { await post('/api/push/unsubscribe', { endpoint: endpoint }); } catch (e) { /* ignore */ } }
      if (sub) { try { await sub.unsubscribe(); } catch (e) { /* ignore */ } }
      S.push.localSub = null;
      S.push.loaded = true;
      hidePushResult();
      toast('已关闭 Web App 通知');
    } catch (e) {
      toast('关闭失败：' + (e && e.message ? e.message : e), true);
    } finally {
      S.push.busy = false;
      renderPushCard();
    }
  }

  async function testWebPush(btn) {
    var pre = $('#webPushResult');
    if (pre) { pre.hidden = false; pre.className = 'ch-result'; pre.textContent = '正在发送测试通知…'; }
    if (btn) { btn.disabled = true; btn.textContent = '发送中…'; }
    try {
      var res = await post('/api/push/test', {});
      var ok = !!res.ok;
      if (pre) {
        pre.className = 'ch-result ' + (ok ? 'ok' : 'bad');
        pre.textContent = (ok ? '测试通知已发送' : '测试失败') + (res.message ? ' · ' + res.message : '') + '\n\n' + (res.detail || '');
      }
      toast(res.message || (ok ? '测试通知已发送' : '测试失败'), !ok);
    } catch (e) {
      if (pre) { pre.className = 'ch-result bad'; pre.textContent = '测试请求失败：' + (e && e.message ? e.message : e); }
      toast('测试失败：' + (e && e.message ? e.message : e), true);
    } finally {
      if (btn && document.body.contains(btn)) { btn.disabled = false; btn.textContent = '发送测试通知'; }
    }
  }

  function bindControls() {
    window.addEventListener('resize', function () { closeSigPop(); });
    window.addEventListener('scroll', function () { closeSigPop(); }, true);

    var wpt = $('#webPushToggle');
    if (wpt) wpt.addEventListener('click', function () {
      if (S.push.busy) return;
      if (S.push.enabled) disableWebPush(); else enableWebPush();
    });
    var wptest = $('#webPushTest');
    if (wptest) wptest.addEventListener('click', function () { testWebPush(wptest); });
    var wpresub = $('#webPushResub');
    if (wpresub) wpresub.addEventListener('click', function () { enableWebPush(); });
    var logoutBtn = $('#logoutBtn');
    if (logoutBtn) logoutBtn.addEventListener('click', onLogoutClick);

    var rc = $('#callsRefresh'); if (rc) rc.addEventListener('click', function () { loadCalls(); });
    var sr = $('#smsRefresh'); if (sr) sr.addEventListener('click', function () { loadThreads(); if (S.sms.current) loadMessages(true); });
    var rt = $('#refreshThread'); if (rt) rt.addEventListener('click', function () { loadMessages(true); loadThreads(true); });
    var back = $('#backBtn'); if (back) back.addEventListener('click', closeThread);
    var composer = $('#composer'); if (composer) composer.addEventListener('submit', sendSms);
    var ta = $('#smsText');
    if (ta) {
      ta.addEventListener('keydown', function (ev) {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter') { ev.preventDefault(); sendSms(); }
      });
      ta.addEventListener('input', autoGrowTextarea);
    }
    var nf = $('#newThreadForm');
    if (nf) nf.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var input = $('#newNumber');
      var num = clientNorm(input ? input.value : '');
      if (!/^\+?\d{5,20}$/.test(num)) { toast('号码格式不正确（如 10000 或 13800138000）', true); return; }
      if (input) { input.value = ''; input.blur(); }
      openThread(num);
    });
    var tgl = $('#callsSelectToggle');
    if (tgl) tgl.addEventListener('click', function () {
      S.calls.selectMode = !S.calls.selectMode;
      if (!S.calls.selectMode) S.calls.selected = {};
      renderCalls();
    });
    var cancel = $('#callsCancelSelect');
    if (cancel) cancel.addEventListener('click', function () {
      S.calls.selectMode = false;
      S.calls.selected = {};
      renderCalls();
    });
    var delSel = $('#callsDeleteSelected');
    if (delSel) delSel.addEventListener('click', function () {
      var ids = Object.keys(S.calls.selected);
      if (!ids.length) return;
      deleteCallsByIds(ids);
    });
    var sst = $('#smsSelectToggle');
    if (sst) sst.addEventListener('click', function () { setSmsSelectMode(!S.sms.selectMode); });
    var scancel = $('#smsCancelSelect');
    if (scancel) scancel.addEventListener('click', function () { setSmsSelectMode(false); });
    var sdel = $('#smsDeleteSelected');
    if (sdel) sdel.addEventListener('click', function () { deleteSelectedThreads(); });
    var cl = $('#callsList');
    if (cl) {
      cl.addEventListener('pointerdown', onCallsPointerDown);
      cl.addEventListener('pointermove', onCallsPointerMove);
      cl.addEventListener('pointerup', onCallsPointerUp);
      cl.addEventListener('pointercancel', onCallsPointerUp);
    }
    var ab = $('#addBark'); if (ab) ab.addEventListener('click', function () { addChannel('bark'); });
    var aw = $('#addWebhook'); if (aw) aw.addEventListener('click', function () { addChannel('webhook'); });
    var sgr = $('#saveGlobalRules'); if (sgr) sgr.addEventListener('click', function () { saveGlobalRules(sgr); });
    var rnl = $('#reloadNotifyLog'); if (rnl) rnl.addEventListener('click', function () { loadNotifyLog(); });
    var dr = $('#dashRefresh'); if (dr) dr.addEventListener('click', function () {
      loadStatus(true);
      loadDashboardOpLog(true);
      if (!S.notify.loaded) loadNotify(); else loadNotifyLog(true);
    });
    var orf = $('#oplogRefresh'); if (orf) orf.addEventListener('click', function () { loadDashboardOpLog(); });
  }

  // ------------------------------------------------------------------
  // 轮询
  // ------------------------------------------------------------------
  function callsAudioPlaying() {
    var list = $$('#callsList audio');
    for (var i = 0; i < list.length; i++) {
      if (!list[i].paused && !list[i].ended) return true;
    }
    return false;
  }

  var pollCount = 0;
  function tick() {
    if (document.hidden || !S.auth.ok) return;
    pollCount++;
    if (S.view === 'calls') {
      if (!S.calls.selectMode && !callsAudioPlaying()) loadCalls(true);
    } else if (S.view === 'sms') {
      loadThreads(true);
      if (S.sms.current) loadMessages(false);
    } else if (S.view === 'dash') {
      if (pollCount % 2 === 0) { loadNotifyLog(true); loadDashboardOpLog(true); }
    }
  }

  async function startApp() {
    showAppView();
    syncViewportHeight();
    if (!S.appStarted) {
      S.appStarted = true;
      bindDelegates();
      bindControls();
      var initial = (location.hash || '').replace('#', '');
      if (['dial', 'calls', 'sms', 'dash'].indexOf(initial) < 0) initial = 'dial';
      switchView(initial);
      loadStatus();
      loadNotify(true);
      refreshPushCard();
      setInterval(function () { if (!document.hidden && S.auth.ok) loadStatus(); }, 6000);
      setInterval(tick, 8000);
      document.addEventListener('visibilitychange', function () {
        if (!document.hidden && S.auth.ok) { syncViewportHeight(); loadStatus(); tick(); }
      });
      window.addEventListener('hashchange', function () {
        var h = (location.hash || '').replace('#', '');
        if (['dial', 'calls', 'sms', 'dash'].indexOf(h) >= 0 && h !== S.view && S.auth.ok) switchView(h);
      });
      window.addEventListener('simgo:call-state', function (ev) {
        S.callState = ev.detail || { mode: 'idle', deviceIndex: 0 };
        stripSig = '';
        renderSimStrip();
        if (S.view === 'dash') renderDashLive();
      });
      // 网页电话呼叫结束（含快速失败）：立刻刷新状态与仪表盘；3.5 秒后再刷一次（等待 CDR 同步）
      window.addEventListener('simgo:call-ended', function () {
        loadStatus(true);
        setTimeout(function () {
          loadStatus();
          if (S.view === 'calls') loadCalls(true);
        }, 3500);
      });
    } else {
      loadStatus();
      loadNotify(true);
      refreshPushCard();
    }
    // 登录后让网页电话加载配置（未登录前 call.js 不请求 /api/webrtc/config，避免 401）
    try {
      if (window.SimgoCall && window.SimgoCall.onShow) window.SimgoCall.onShow();
    } catch (e) { /* ignore */ }
  }

  async function boot() {
    bindLoginUI();
    window.addEventListener('resize', syncViewportHeight);
    window.addEventListener('orientationchange', syncViewportHeight);
    window.addEventListener('pageshow', syncViewportHeight);
    if (window.visualViewport) window.visualViewport.addEventListener('resize', syncViewportHeight);
    syncViewportHeight();
    try {
      var sess = await refreshSession();
      if (sess.authenticated || !sess.auth_required) {
        await startApp();
      } else {
        var lu = $('#loginUser');
        if (lu && !lu.value) lu.value = sess.user || '';
        showLoginView('');
      }
    } catch (e) {
      // 服务暂时不可达：也展示登录页（点登录会重试）
      S.auth.checking = false;
      showLoginView('无法连接 SimGo 服务，请确认 NAS 在线后重试');
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
