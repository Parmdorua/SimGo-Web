/* SimGo 3.0 网页电话（SIP.js SimpleUser + WebRTC，无外部运行时依赖）
 * - 拨号时按当前选中号码卡自动加路由前缀：*1→quectel0、*2→quectel1、*3→quectel2、*4→quectel3
 * - 来电横幅 / 通话中浮条全局可见（跨标签）
 * - 空闲时号码盘输入号码；通话中号码盘发送 DTMF 按键音
 */
(function () {
  'use strict';

  var cfg = null;
  var cfgPromise = null;
  var su = null;            // 当前 SimpleUser 实例
  var gen = 0;              // 实例代号：忽略旧实例的迟到回调
  var mode = 'idle';        // idle | calling | incoming | active
  var peer = '';
  var remote = '';
  var statusText = '正在检测…';
  var statusLevel = 'warn'; // ok | warn | bad
  var registered = false;
  var outgoingPending = false;
  var reconnectTimer = null;
  var ringTimer = null;
  var ringCtx = null;
  var dtmfLog = '';         // 通话中按键记录（最多 16 位）
  var dialDeviceIndex = 0;  // 0..3 → *1..*4
  var blockedReason = '';   // 当前选中卡已停用等：禁止拨号并提示
  var userHungUp = false;
  var ringingSeen = false;  // 外呼是否已收到 180/183（对方振铃）
  var callStartAt = 0;      // 通话接通时刻（毫秒）
  var callTimerId = null;
  var ringbackTimer = null;
  var ringbackCtx = null;

  function $(id) { return document.getElementById(id); }

  function notifyCallEnded(failed, who) {
    try {
      window.dispatchEvent(new CustomEvent('simgo:call-ended', {
        detail: { failed: !!failed, peer: who || '' }
      }));
    } catch (e) { /* ignore */ }
  }

  function show(id, visible) {
    var node = $(id);
    if (node) node.hidden = !visible;
  }

  function setText(id, text) {
    var node = $(id);
    if (node) node.textContent = text;
  }

  function setStatus(level, text) {
    statusLevel = level;
    statusText = text;
    render();
  }

  function toast(msg) {
    if (window.SimgoUI && window.SimgoUI.toast) {
      window.SimgoUI.toast(msg, true);
      return;
    }
    var node = $('toast');
    if (!node) return;
    node.textContent = msg;
    node.className = 'toast show error';
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { node.className = 'toast'; }, 4000);
  }

  function normPeer(raw) {
    var s = String(raw || '').replace(/[^\d+]/g, '');
    if (s.indexOf('+86') === 0 && s.length === 14) s = s.slice(3);
    return s;
  }

  var lastCallSig = '';
  function emitCallState() {
    var sig = mode + '|' + dialDeviceIndex;
    if (sig === lastCallSig) return;
    lastCallSig = sig;
    try {
      window.dispatchEvent(new CustomEvent('simgo:call-state', {
        detail: { mode: mode, deviceIndex: dialDeviceIndex }
      }));
    } catch (e) { /* ignore */ }
  }

  function render() {
    emitCallState();
    var dot = $('phoneDot');
    if (dot) dot.className = 'dot ' + (statusLevel || 'warn');
    setText('phoneState', statusText);
    setText('phoneRemote', remote);
    show('phoneRemote', mode !== 'idle' && !!remote);
    show('callTimer', mode === 'active');
    if (mode === 'active' && callStartAt) {
      setText('callTimer', fmtDuration((Date.now() - callStartAt) / 1000));
    }

    var ringing = mode === 'incoming';
    show('phoneIdleRow', mode === 'idle');
    show('phoneRingRow', ringing);
    show('phoneActiveRow', mode === 'calling' || mode === 'active');
    show('dialBtn', mode === 'idle');
    // 号码盘：空闲时输入号码；通话中作为 DTMF 键盘
    show('dialpad', mode === 'idle' || mode === 'active');
    show('dtmfHint', mode === 'active' && !!dtmfLog);

    var banner = $('incomingBanner');
    if (banner) banner.hidden = !ringing;
    setText('incomingWho', peer || '未知号码');

    // 通话中浮条：跨标签可见，但拨号页自身已有通话面板，不再重复悬浮遮挡号码盘
    var bar = $('activeCallBar');
    if (bar) {
      var dialView = $('view-dial');
      var onDialView = !!(dialView && dialView.classList.contains('active'));
      var showBar = (mode === 'calling' || mode === 'active') && !onDialView;
      bar.hidden = !showBar;
      if (showBar) {
        setText('acbWho', peer || '通话');
        if (mode === 'calling') {
          setText('acbState', ringingSeen ? '对方振铃中…' : '正在呼叫…');
        } else {
          setText('acbState', callStartAt ? '通话中 ' + fmtDuration((Date.now() - callStartAt) / 1000) : '通话中');
        }
      }
    }

    var retry = $('phoneRetry');
    if (retry) {
      retry.hidden = !(cfg && cfg.enabled && window.isSecureContext && statusLevel === 'bad');
    }
    var dialBtn = $('dialBtn');
    if (dialBtn) dialBtn.disabled = !registered;
    var mute = $('muteBtn');
    var acbMute = $('acbMute');
    if (su && (mute || acbMute)) {
      try {
        var label = su.isMuted() ? '取消静音' : '静音';
        if (mute) mute.textContent = label;
        if (acbMute) acbMute.textContent = label;
      } catch (e) { /* ignore */ }
    }
  }

  // ------------------------- 提示音（来电铃声） -------------------------
  function beep() {
    try {
      if (!ringCtx) {
        var AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return;
        ringCtx = new AC();
      }
      if (ringCtx.state === 'suspended') { ringCtx.resume && ringCtx.resume(); }
      var now = ringCtx.currentTime;
      [0, 0.2].forEach(function (offset) {
        var osc = ringCtx.createOscillator();
        var gain = ringCtx.createGain();
        osc.type = 'sine';
        osc.frequency.value = offset ? 1000 : 820;
        gain.gain.setValueAtTime(0.0001, now + offset);
        gain.gain.exponentialRampToValueAtTime(0.18, now + offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + 0.16);
        osc.connect(gain);
        gain.connect(ringCtx.destination);
        osc.start(now + offset);
        osc.stop(now + offset + 0.18);
      });
    } catch (e) { /* 浏览器禁止自动播放时静默 */ }
  }

  function startRing() {
    stopRing();
    beep();
    ringTimer = setInterval(beep, 1800);
  }

  function stopRing() {
    if (ringTimer) {
      clearInterval(ringTimer);
      ringTimer = null;
    }
  }

  // ------------------------- 回铃音（外呼等待接听） -------------------------
  // 国内回铃音：450Hz，响 1 秒停 4 秒；网页端无法收到运营商早期媒体时由浏览器本地播放
  function ringbackBurst() {
    try {
      if (!ringbackCtx) {
        var AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return;
        ringbackCtx = new AC();
      }
      if (ringbackCtx.state === 'suspended') { ringbackCtx.resume && ringbackCtx.resume(); }
      var now = ringbackCtx.currentTime;
      var osc = ringbackCtx.createOscillator();
      var gain = ringbackCtx.createGain();
      osc.type = 'sine';
      osc.frequency.value = 450;
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.linearRampToValueAtTime(0.12, now + 0.03);
      gain.gain.setValueAtTime(0.12, now + 0.97);
      gain.gain.linearRampToValueAtTime(0.0001, now + 1.0);
      osc.connect(gain);
      gain.connect(ringbackCtx.destination);
      osc.start(now);
      osc.stop(now + 1.02);
    } catch (e) { /* 浏览器禁止自动播放时静默 */ }
  }

  function startRingback() {
    if (ringbackTimer) return;
    ringbackBurst();
    ringbackTimer = setInterval(ringbackBurst, 5000);
  }

  function stopRingback() {
    if (ringbackTimer) {
      clearInterval(ringbackTimer);
      ringbackTimer = null;
    }
  }

  // ------------------------- 通话计时 -------------------------
  function fmtDuration(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = sec % 60;
    function pad(n) { return n < 10 ? '0' + n : '' + n; }
    return h > 0 ? (h + ':' + pad(m) + ':' + pad(s)) : (pad(m) + ':' + pad(s));
  }

  function tickCallTimer() {
    if (!callStartAt) return;
    var txt = fmtDuration((Date.now() - callStartAt) / 1000);
    setText('callTimer', txt);
    var bar = $('activeCallBar');
    if (bar && !bar.hidden) setText('acbState', '通话中 ' + txt);
  }

  function startCallTimer() {
    stopCallTimer();
    callStartAt = Date.now();
    tickCallTimer();
    callTimerId = setInterval(tickCallTimer, 500);
  }

  function stopCallTimer() {
    if (callTimerId) {
      clearInterval(callTimerId);
      callTimerId = null;
    }
    callStartAt = 0;
    setText('callTimer', '00:00');
  }

  // ------------------------- 配置与生命周期 -------------------------
  function loadConfig() {
    if (cfgPromise) return cfgPromise;
    cfgPromise = fetch('/api/webrtc/config', { cache: 'no-store', credentials: 'same-origin' })
      .then(function (res) {
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function (data) { cfg = data; return data; })
      .catch(function (err) {
        cfg = null;
        cfgPromise = null;
        throw err;
      });
    return cfgPromise;
  }

  function secureHint() {
    var port = (cfg && cfg.https_port) || 8443;
    var url = 'https://' + location.hostname + ':' + port + '/#dial';
    var box = $('phoneHint');
    if (!box) return;
    box.innerHTML = '';
    var p1 = document.createElement('div');
    p1.textContent = '当前是 HTTP 访问，浏览器禁止网页获取麦克风。请改用 HTTPS 地址打开本页后再拨打电话：';
    var a = document.createElement('a');
    a.href = url;
    a.textContent = url;
    var p2 = document.createElement('div');
    p2.className = 'hint-small';
    p2.textContent = '首次打开会提示证书不受信任（自签证书），点「高级 → 继续前往」即可；MicroSIP 仍可照常在 52060 端口使用。';
    box.appendChild(p1);
    box.appendChild(a);
    box.appendChild(p2);
  }

  function clearHint() {
    var box = $('phoneHint');
    if (box) box.innerHTML = '';
  }

  function resetDtmf() {
    dtmfLog = '';
    var tip = $('dtmfHint');
    if (tip) { tip.hidden = true; tip.textContent = ''; }
  }

  function teardown() {
    stopRing();
    stopRingback();
    stopCallTimer();
    ringingSeen = false;
    resetDtmf();
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (su) {
      var old = su;
      su = null;
      try { old.disconnect(); } catch (e) { /* ignore */ }
    }
    outgoingPending = false;
    registered = false;
    mode = 'idle';
    peer = '';
    remote = '';
  }

  function scheduleReconnect(delay) {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      startPhone();
    }, delay || 5000);
  }

  function startPhone() {
    if (!cfg || !cfg.enabled || !window.isSecureContext) return;
    if (typeof SIP === 'undefined' || !SIP.SimpleUser) {
      setStatus('bad', 'WebRTC 组件未加载');
      return;
    }
    teardown();
    clearHint();
    gen += 1;
    var myGen = gen;
    var domain = location.hostname;
    var wsUrl = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + (cfg.ws_path || '/ws');

    var delegate = {
      onServerConnect: function () {
        if (myGen !== gen) return;
        setStatus('warn', '信令已连接，正在注册…');
      },
      onRegistered: function () {
        if (myGen !== gen) return;
        registered = true;
        setStatus('ok', '网页电话就绪');
      },
      onUnregistered: function () {
        if (myGen !== gen) return;
        registered = false;
        setStatus('warn', '信令已连接，注册失效重试中…');
      },
      onServerDisconnect: function () {
        if (myGen !== gen) return;
        registered = false;
        stopRing();
        stopRingback();
        stopCallTimer();
        ringingSeen = false;
        if (mode !== 'idle') { mode = 'idle'; peer = ''; remote = ''; }
        setStatus('bad', '信令已断开，正在重连…');
        scheduleReconnect(5000);
      },
      onCallCreated: function () {
        if (myGen !== gen) return;
        if (!outgoingPending) return; // 来电的 onCallCreated，等 onCallReceived 再切换界面
        outgoingPending = false;
        mode = 'calling';
        remote = '正在呼叫 ' + peer;
        setStatus('ok', '正在呼叫…');
      },
      onCallReceived: function () {
        if (myGen !== gen) return;
        var who = '未知号码';
        try {
          var ri = su && su.session && su.session.remoteIdentity;
          var u = ri && ri.uri && ri.uri.user;
          var dn = ri && ri.displayName;
          if (u) who = normPeer(u);
          else if (dn) who = dn;
        } catch (e) { /* ignore */ }
        peer = who;
        ringingSeen = false;
        mode = 'incoming';
        remote = '来电：' + who;
        setStatus('ok', '有来电，请接听');
        startRing();
      },
      onCallAnswered: function () {
        if (myGen !== gen) return;
        stopRing();
        stopRingback();
        ringingSeen = false;
        mode = 'active';
        remote = peer || '通话中';
        startCallTimer();
        setStatus('ok', '通话中');
        render();
      },
      onCallHangup: function () {
        if (myGen !== gen) return;
        stopRing();
        stopRingback();
        stopCallTimer();
        ringingSeen = false;
        resetDtmf();
        var wasMode = mode;
        var wasPeer = peer;
        var abortedByUser = userHungUp;
        userHungUp = false;
        mode = 'idle';
        peer = '';
        remote = '';
        outgoingPending = false;
        setStatus(registered ? 'ok' : 'warn', registered ? '网页电话就绪' : '信令未连接');
        var failed = (wasMode === 'calling' && !abortedByUser);
        if (failed) {
          toast('呼叫失败：' + (wasPeer || '号码') + ' 未接通（信令被拒绝或线路不可用，详情见最近通话）');
        }
        notifyCallEnded(failed, wasPeer);
      }
    };

    try {
      su = new SIP.SimpleUser(wsUrl, {
        aor: 'sip:' + cfg.username + '@' + domain,
        delegate: delegate,
        media: {
          constraints: { audio: true, video: false },
          remote: { audio: $('remoteAudio') }
        },
        userAgentOptions: {
          authorizationUsername: cfg.username,
          authorizationPassword: cfg.password,
          displayName: '网页电话',
          logLevel: 'error'
        },
        registererOptions: { expires: 300 },
        reconnectionAttempts: 2,
        reconnectionDelay: 3
      });
    } catch (e) {
      su = null;
      setStatus('bad', '初始化失败：' + (e && e.message ? e.message : e));
      scheduleReconnect(8000);
      return;
    }

    setStatus('warn', '正在连接信令…');
    su.connect().then(function () {
      if (myGen !== gen) return;
      return su.register();
    }).catch(function (err) {
      if (myGen !== gen) return;
      setStatus('bad', '连接失败：' + (err && err.message ? err.message : err));
      scheduleReconnect(5000);
    });
  }

  // ------------------------- 号码盘 -------------------------
  function sendDtmf(key) {
    if (!su || mode !== 'active') return;
    if (!/^[0-9A-D#*]$/.test(key)) return;
    try {
      var p = su.sendDTMF(key);
      if (p && p.catch) p.catch(function () { toast('按键音发送失败'); });
    } catch (e) {
      toast('按键音发送失败');
    }
    dtmfLog = (dtmfLog + key).slice(-16);
    var tip = $('dtmfHint');
    if (tip) {
      tip.hidden = false;
      tip.textContent = 'DTMF 按键：' + dtmfLog;
    }
  }

  function keyPress(key) {
    if (mode === 'active') {          // 通话中：发 RFC4733 按键音
      sendDtmf(key);
      return;
    }
    if (mode !== 'idle') return;      // 呼叫中 / 振铃中忽略
    var input = $('dialInput');
    if (!input) return;
    if (input.value.length >= 24) return;
    input.value += key;
  }

  function doBackspace() {
    if (mode !== 'idle') return;
    var input = $('dialInput');
    if (!input) return;
    input.value = input.value.slice(0, -1);
  }

  // ------------------------- 操作 -------------------------
  function targetUri(num) {
    var idx = Math.max(0, Math.min(3, Number(dialDeviceIndex) || 0));
    return 'sip:*' + (idx + 1) + num + '@' + location.hostname;
  }

  function doDial() {
    var input = $('dialInput');
    var raw = input ? input.value.trim() : '';
    var num = raw.replace(/[^\d+]/g, '');
    if (!/^\+?\d{5,20}$/.test(num)) {
      toast('号码格式不正确（如 10000 或 13800138000）');
      return;
    }
    if (blockedReason) {
      toast(blockedReason, true);
      return;
    }
    if (!su || !registered || mode !== 'idle') {
      toast('网页电话尚未就绪或正在通话中');
      return;
    }
    peer = normPeer(num);
    outgoingPending = true;
    userHungUp = false;
    ringingSeen = false;
    stopRingback();
    mode = 'calling';
    remote = '正在呼叫 ' + peer;
    setStatus('ok', '正在呼叫…');
    var callPromise = su.call(targetUri(num), { earlyMedia: true }, {
      requestDelegate: {
        onProgress: function (ev) {
          if (myGen !== gen) return;
          var code = ev && ev.message ? ev.message.statusCode : 0;
          if (code !== 180 && code !== 183) return;
          if (mode !== 'calling') return;
          ringingSeen = true;
          remote = '正在呼叫 ' + peer + '（等待接听）';
          setStatus('ok', '对方振铃中…');
          startRingback();
          render();
        }
      }
    });
    if (callPromise && callPromise.catch) callPromise.catch(function (err) {
      var failedPeer = peer;
      stopRingback();
      stopCallTimer();
      ringingSeen = false;
      outgoingPending = false;
      if (mode === 'calling') {
        mode = 'idle';
        peer = '';
        remote = '';
        setStatus('ok', '拨号失败');
      }
      var msg = err && err.message ? err.message : String(err);
      if (/permission|NotAllowed|denied/i.test(msg)) msg = '麦克风权限被拒绝，请在浏览器地址栏允许麦克风';
      toast('拨号失败：' + msg, true);
      notifyCallEnded(true, failedPeer);
    });
  }

  function doAnswer() {
    if (!su || mode !== 'incoming') return;
    stopRing();
    su.answer().catch(function (err) {
      var msg = err && err.message ? err.message : String(err);
      if (/permission|NotAllowed|denied/i.test(msg)) msg = '麦克风权限被拒绝，请在浏览器地址栏允许麦克风';
      toast('接听失败：' + msg);
    });
  }

  function doDecline() {
    if (!su || mode !== 'incoming') return;
    stopRing();
    try { su.decline(); } catch (e) { /* ignore */ }
  }

  function doHangup() {
    if (!su || (mode !== 'active' && mode !== 'calling')) return;
    stopRing();
    stopRingback();
    stopCallTimer();
    userHungUp = true;
    su.hangup().catch(function () {
      // 会话已结束但事件未到：兜底复位
      ringingSeen = false;
      mode = 'idle';
      peer = '';
      remote = '';
      outgoingPending = false;
      resetDtmf();
      render();
    });
  }

  function doMute() {
    if (!su) return;
    try {
      if (su.isMuted()) su.unmute(); else su.mute();
    } catch (e) { /* ignore */ }
    render();
  }

  function bind() {
    var on = function (id, fn) {
      var node = $(id);
      if (node) node.addEventListener('click', fn);
    };
    on('dialBtn', doDial);
    on('dialBack', doBackspace);
    var pad = $('dialpad');
    if (pad) {
      pad.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest ? ev.target.closest('button[data-key]') : null;
        if (!btn) return;
        ev.preventDefault();
        keyPress(btn.getAttribute('data-key'));
        if (mode === 'active') {
          btn.classList.add('flash');
          setTimeout(function () { btn.classList.remove('flash'); }, 140);
        }
      });
    }
    on('answerBtn', doAnswer);
    on('incomingAnswer', doAnswer);
    on('rejectBtn', doDecline);
    on('incomingDecline', doDecline);
    on('hangupBtn', doHangup);
    on('acbHangup', doHangup);
    on('muteBtn', doMute);
    on('acbMute', doMute);
    on('phoneRetry', function () { startPhone(); });
    var input = $('dialInput');
    if (input) {
      input.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          doDial();
        }
      });
    }
  }

  var cfgLoading = false;

  // 加载 /api/webrtc/config 并启动电话；3.18 起页内登录，登录前不自动请求，登录后由 onShow 触发
  function bootPhone() {
    if (cfgLoading) return;
    cfgLoading = true;
    loadConfig().then(function (data) {
      cfgLoading = false;
      if (!data.enabled) {
        setStatus('bad', '网页电话未启用');
        var box = $('phoneHint');
        if (box) box.textContent = '镜像内缺少 WebRTC 组件（sip.min.js）或分机配置未渲染。';
        return;
      }
      if (!window.isSecureContext) {
        setStatus('warn', '需要 HTTPS 才能使用麦克风');
        secureHint();
        render();
        return;
      }
      if (!window.RTCPeerConnection || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        setStatus('bad', '当前浏览器不支持 WebRTC，无法使用网页电话');
        return;
      }
      startPhone();
    }).catch(function (err) {
      cfgLoading = false;
      setStatus('bad', '配置加载失败：' + (err && err.message ? err.message : err));
    });
    render();
  }

  function init() {
    if (init.inited) return;
    init.inited = true;
    bind();
    if (!('isSecureContext' in window)) {
      window.isSecureContext = location.protocol === 'https:' || location.hostname === 'localhost';
    }
  }

  window.SimgoCall = {
    onShow: function () {
      init();
      if (!cfg) { bootPhone(); return; }
      if (cfg.enabled && window.isSecureContext && !su && !reconnectTimer) startPhone();
      render();
    },
    // 设置当前选中的号码卡序号（0=quectel0 → *1，1=quectel1 → *2 …）
    setDevice: function (idx) {
      var n = Number(idx);
      dialDeviceIndex = (isFinite(n) && n >= 0 && n <= 3) ? Math.floor(n) : 0;
    },
    // 填入号码（回拨 / 发短信跳转拨号用）
    setNumber: function (num) {
      var input = $('dialInput');
      if (input && mode === 'idle') {
        input.value = String(num || '').replace(/[^\d+*#]/g, '');
      }
      var view = document.getElementById('view-dial');
      if (view) view.scrollTop = 0;
    },
    // 当前选中卡停用/不可拨时的提示（空串表示可拨）
    setBlocked: function (reason) {
      blockedReason = reason ? String(reason) : '';
      render();
    },
    getDeviceIndex: function () { return dialDeviceIndex; },
    getState: function () { return { mode: mode, deviceIndex: dialDeviceIndex, peer: peer }; },
    isBusy: function () { return mode !== 'idle'; }
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
  // 注意：DOM 就绪时只绑定事件，不主动请求配置；未登录时请求会被 401 拒绝，登录后 startApp → onShow 再加载
})();
