/**
 * RapidAlert Dashboard — app.js
 * Single-file vanilla JS. WebSocket-driven, no framework.
 */

const App = {
  ws: null,
  wsReady: false,
  cameras: {},      // { name: { config, results, lastTs, thumbB64, eventPhotos, drift, is_incident } }
  alerts: [],
  metrics: {},
  prompts: { master: '', cameras: {} },
  alertCount: 0,
  activeFilter: 'all',
  activeAlertFilter: 'medium',
  audioMuted: false,
  audioCtx: null,
  activeCamModal: null,
  modalAuditState: 'CLEAN',
  modalViewMode: 'live', // 'live' | 'event'
  selectedEventIdx: null,
  camCurrentPage: 1,
  camsPerPage: parseInt(localStorage.getItem('rapidalert_layout_cams') || '4', 10) === 6 ? 6 : 4,
  activeFollowups: {},
  adminToken: sessionStorage.getItem('rapidalert_admin_token') || null,
  adminUser: sessionStorage.getItem('rapidalert_admin_user') || 'admin',
  isAuthConfigured: true,

  // ════════════════════════════════════════════════════════════
  //  Bootstrap
  // ════════════════════════════════════════════════════════════
  init() {
    this.initTheme();
    this._updateLayoutUi();
    this._initAudio();
    this.bindUIEvents();
    this._bindWakeListeners();
    this.connectWS();
    this.startLivenessWatchdog();
    this._startStreamWatchdog();
    this.startTimestampTicker();
  },

  _initAudio() {
    this.audioMuted = localStorage.getItem('rapidalert_audio_mute') === 'true';
    const btn = document.getElementById('btn-audio-toggle');
    const icon = document.getElementById('audio-toggle-icon');
    if (icon) icon.textContent = this.audioMuted ? '🔇' : '🔊';
    if (btn) {
      btn.title = this.audioMuted ? 'Alert Audio Muted (Click to Unmute)' : 'Alert Audio Active (Click to Mute)';
      btn.addEventListener('click', () => {
        this.audioMuted = !this.audioMuted;
        localStorage.setItem('rapidalert_audio_mute', this.audioMuted ? 'true' : 'false');
        if (icon) icon.textContent = this.audioMuted ? '🔇' : '🔊';
        btn.title = this.audioMuted ? 'Alert Audio Muted (Click to Unmute)' : 'Alert Audio Active (Click to Mute)';
        this._showToast(this.audioMuted ? 'Audio chime muted' : 'Audio chime enabled', 'ok');
        if (!this.audioMuted) {
          this._playAlertChime('medium');
        }
      });
    }
  },

  _playAlertChime(severity = 'high') {
    if (this.audioMuted) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      if (!this.audioCtx) this.audioCtx = new AudioCtx();
      if (this.audioCtx.state === 'suspended') {
        this.audioCtx.resume();
      }
      const now = this.audioCtx.currentTime;
      const osc = this.audioCtx.createOscillator();
      const gain = this.audioCtx.createGain();

      const sev = (severity || 'low').toLowerCase();
      if (sev === 'high') {
        osc.type = 'sine';
        osc.frequency.setValueAtTime(880, now);
        osc.frequency.exponentialRampToValueAtTime(587, now + 0.18);
        gain.gain.setValueAtTime(0.18, now);
        gain.gain.exponentialRampToValueAtTime(0.01, now + 0.35);
        osc.connect(gain);
        gain.connect(this.audioCtx.destination);
        osc.start(now);
        osc.stop(now + 0.35);
      } else if (sev === 'medium') {
        osc.type = 'sine';
        osc.frequency.setValueAtTime(587, now);
        osc.frequency.exponentialRampToValueAtTime(784, now + 0.12);
        gain.gain.setValueAtTime(0.12, now);
        gain.gain.exponentialRampToValueAtTime(0.01, now + 0.25);
        osc.connect(gain);
        gain.connect(this.audioCtx.destination);
        osc.start(now);
        osc.stop(now + 0.25);
      }
    } catch (e) {
      console.debug('Web audio chime silenced:', e);
    }
  },

  initTheme() {
    const saved = localStorage.getItem('rapidalert_theme') || localStorage.getItem('theme');
    const isLight = saved === 'light';
    if (isLight) {
      document.documentElement.classList.add('light-mode');
      document.body.classList.add('light-mode');
    } else {
      document.documentElement.classList.remove('light-mode');
      document.body.classList.remove('light-mode');
    }
    const icon = document.getElementById('theme-toggle-icon');
    if (icon) icon.innerText = isLight ? '🌙' : '☀️';
  },

  toggleTheme() {
    const isLight = document.body.classList.toggle('light-mode');
    document.documentElement.classList.toggle('light-mode', isLight);
    const icon = document.getElementById('theme-toggle-icon');
    if (icon) icon.innerText = isLight ? '🌙' : '☀️';
    localStorage.setItem('rapidalert_theme', isLight ? 'light' : 'dark');
    localStorage.setItem('theme', isLight ? 'light' : 'dark');
  },

  // ════════════════════════════════════════════════════════════
  //  WebSocket & Autonomous Self-Healing
  // ════════════════════════════════════════════════════════════
  connectWS() {
    if (this.ws && (this.ws.readyState === WebSocket.CONNECTING || this.ws.readyState === WebSocket.OPEN)) {
      return;
    }
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    try {
      this.ws = new WebSocket(`${proto}//${location.host}/ws`);
    } catch (e) {
      console.warn('WS construct error:', e);
      return;
    }

    this.ws.onopen = () => {
      this.wsReady = true;
      this._lastWsMsgTime = Date.now();
      this._wsStatus(true);
      this._frameRafPending = {};
    };

    this.ws.onclose = () => {
      this.wsReady = false;
      this._wsStatus(false);
      this._frameRafPending = {};
      if (this._reconnectTimer) clearTimeout(this._reconnectTimer);
      this._reconnectTimer = setTimeout(() => this.connectWS(), 2000);
    };

    this.ws.onerror = () => {
      this.wsReady = false;
      this._wsStatus(false);
    };

    this.ws.onmessage = ({ data }) => {
      this._lastWsMsgTime = Date.now();
      try { this.handleMessage(JSON.parse(data)); }
      catch (e) { console.warn('WS parse error:', e); }
    };
  },

  startLivenessWatchdog() {
    this._lastWsMsgTime = Date.now();
    setInterval(() => {
      const now = Date.now();
      const silenceMs = now - (this._lastWsMsgTime || now);
      // If socket is disconnected, or if no messages arrived for > 6s (e.g. after computer sleep / half-open socket)
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN || silenceMs > 6000) {
        this._wsStatus(false);
        this._frameRafPending = {};
        if (this.ws) {
          try { this.ws.close(); } catch (_) {}
        }
        this.connectWS();
        this._fetchStatusSnapshot();
      }
    }, 3000);
  },

  _bindWakeListeners() {
    // When user unlocks OS / returns to tab after screen sleep or switches tabs
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        this.onTabWake();
      } else {
        this.onTabSleep();
      }
    });
    window.addEventListener('focus', () => this.onTabWake());

    // Immediate stream & socket teardown on reload or page navigation:
    // Releases browser HTTP connections instantly so the next load has 0 queue latency.
    window.addEventListener('beforeunload', () => {
      this.onTabSleep();
      if (this.ws) {
        try { this.ws.close(); } catch (_) {}
      }
    });
    window.addEventListener('pagehide', () => {
      this.onTabSleep();
    });
  },

  onTabSleep() {
    for (const name of Object.keys(this.cameras || {})) {
      this._detachDirectStream(name);
    }
  },

  onTabWake() {
    this._frameRafPending = {};
    const now = Date.now();
    const silenceMs = now - (this._lastWsMsgTime || 0);
    if (!this.wsReady || silenceMs > 3500) {
      if (this.ws) {
        try { this.ws.close(); } catch (_) {}
      }
      this.connectWS();
    }
    this._fetchStatusSnapshot();
    this._scheduleStreamSync();
  },

  async _fetchStatusSnapshot() {
    try {
      const res = await fetch('/api/status');
      if (res.ok) {
        const data = await res.json();
        for (const [cam, item] of Object.entries(data)) {
          if (!this.cameras[cam]) {
            this.cameras[cam] = { config: { name: cam }, results: [], lastTs: 0, lastFrameTs: 0, thumbB64: null, eventPhotos: [] };
          }
          if (item && item.ts) {
            this.cameras[cam].lastAnalysisTs = item.ts;
          }
        }
      }
    } catch (_) {}
  },

  handleMessage(msg) {
    switch (msg.type) {
      case 'init':    return this.onInit(msg);
      case 'alert':   return this.onAlert(msg);
      case 'alert_linked': return this.onAlertLinked(msg);
      case 'result_concurrent': return this.onResultConcurrent(msg);
      case 'camera_frame': return this.onCameraFrame(msg);
      case 'scene_shift': return this.onSceneShift(msg);
      case 'sys_metrics': return this.onSysMetrics(msg);
      case 'metrics': return this.onMetrics(msg);
      case 'cameras': return this.onCameras(msg);
      case 'prompts': return this.onPrompts(msg);
      case 'config_updated': return this.onConfigUpdated(msg);
      case 'network_status': return this.onNetworkStatus(msg.data || msg);
      case 'system_error': return this.onSystemError(msg);
      case 'followup_status': return this.onFollowupStatus(msg);
      case 'active_streams_count': return this.onActiveStreamsCount(msg);
      case 'ping':    break; // keep-alive, no-op
    }
  },

  onActiveStreamsCount(msg) {
    const total = msg.active_streams || 0;
    const cams = msg.active_cams || [];
    const badge = document.getElementById('live-streams-pull-badge');
    const textEl = document.getElementById('live-streams-pull-text');
    if (textEl) {
      textEl.textContent = `${total} Stream${total === 1 ? '' : 's'} Pulled`;
    }
    if (badge) {
      badge.classList.toggle('empty', total === 0);
      badge.title = total > 0
        ? `Live Streams Pulled (${total}): ${cams.join(', ')}`
        : 'Zero active video display streams currently pulled.';
    }
  },

  async _fetchActiveStreams() {
    try {
      const res = await fetch('/api/cameras/active-streams');
      if (res.ok) {
        const data = await res.json();
        this.onActiveStreamsCount(data);
      }
    } catch (_) {}
  },

  _sortAlerts() {
    this.alerts.sort((a, b) => (b.ts || 0) - (a.ts || 0));
    this.alertCount = this.alerts.length;
  },

  async _fetchInitialAlerts() {
    try {
      const res = await fetch('/api/alerts?n=60');
      if (res.ok) {
        const alerts = await res.json();
        if (Array.isArray(alerts) && alerts.length > 0) {
          const valid = alerts.filter(a => !a.is_drift && !String(a.observation || '').startsWith('⚡ DINOv2'));
          for (const a of valid) {
            if (!this.alerts.some(existing => existing.id === a.id)) {
              this.alerts.push(a);
            }
          }
          this._sortAlerts();
          this._renderAllAlerts();
        }
      }
    } catch (e) {
      console.warn('Error fetching initial alerts via REST:', e);
    }
  },

  _renderAllAlerts() {
    const feed = document.getElementById('alerts-feed');
    if (!feed) return;

    // Ensure empty placeholder exists at the top
    let empty = document.getElementById('alerts-empty');
    if (!empty) {
      feed.insertAdjacentHTML('afterbegin', `
        <div class="alerts-empty" id="alerts-empty">
          <div class="alerts-empty-icon">🛡️</div>
          <p>System Normal</p>
          <small>Real-time AI incidents and scene shifts will appear here.</small>
        </div>
      `);
      empty = document.getElementById('alerts-empty');
    }

    // Remove existing alert cards
    feed.querySelectorAll('.alert-item').forEach(el => el.remove());

    const af = this.activeAlertFilter || 'medium';
    let visibleCount = 0;
    const frag = document.createDocumentFragment();

    for (const a of this.alerts) {
      const item = this._createAlertElement(a, false);
      const show = this._matchesAlertFilter(a, af);
      item.style.display = show ? '' : 'none';
      if (show) visibleCount++;
      frag.appendChild(item);
    }

    feed.appendChild(frag);
    this._updateEmptyState(visibleCount);
    this._syncAlertCount(visibleCount);
  },

  // ════════════════════════════════════════════════════════════
  //  Message handlers
  // ════════════════════════════════════════════════════════════
  onInit(msg) {
    this.cameras = {};
    for (const cam of (msg.cameras || [])) {
      this.cameras[cam.name] = {
        config: cam,
        results: [],
        lastTs: 0,
        thumbB64: null,
        eventPhotos: [],
        drift: null,
        is_incident: false
      };
    }

    if (msg.thumbnails) {
      for (const [cam, thumbs] of Object.entries(msg.thumbnails)) {
        if (this.cameras[cam] && thumbs && thumbs.length > 0) {
          this.cameras[cam].thumbB64 = thumbs[0];
        }
      }
    }

    if (msg.concurrent_results) {
      for (const [cam, data] of Object.entries(msg.concurrent_results)) {
        if (this.cameras[cam]) {
          if (data.results && data.results.length > 0) {
            this.cameras[cam].results = data.results;
          }
          if (data.thumbnails_b64 && data.thumbnails_b64.length > 0) {
            this.cameras[cam].eventPhotos = data.thumbnails_b64;
          }
        }
      }
    } else if (msg.results) {
      for (const [cam, res] of Object.entries(msg.results)) {
        if (this.cameras[cam]) {
          this.cameras[cam].results = [res];
          this.cameras[cam].lastTs = res.ts || Date.now() / 1000;
        }
      }
    }

    if (msg.drifts) {
      for (const [cam, val] of Object.entries(msg.drifts)) {
        if (this.cameras[cam]) this.cameras[cam].drift = val;
      }
    }

    if (msg.alerts && Array.isArray(msg.alerts)) {
      const valid = msg.alerts.filter(a => !a.is_drift && !String(a.observation || '').startsWith('⚡ DINOv2'));
      for (const a of valid) {
        if (!this.alerts.some(existing => existing.id === a.id)) {
          this.alerts.push(a);
        }
      }
      this._sortAlerts();
      this._renderAllAlerts();
    }

    if (msg.metrics) this._applyMetrics(msg.metrics);
    if (msg.prompts) this._applyPrompts(msg.prompts);
    if (msg.system) {
      this.systemConfig = msg.system;
      this._applySysConfigFields(msg.system);
    }
    if (msg.network) {
      this.onNetworkStatus(msg.network);
    }

    if (msg.recent_errors && Array.isArray(msg.recent_errors)) {
      this._updateErrorBadge(msg.recent_errors.length);
    }

    // Render fixed camera grid
    this._renderCameraGrid();
  },

  onConfigUpdated(msg) {
    if (msg.system) {
      this.systemConfig = msg.system;
      this._applySysConfigFields(msg.system);
      if (msg.system.network) this.onNetworkStatus(msg.system.network);
    }
    if (msg.cameras) {
      for (const c of msg.cameras) {
        if (this.cameras[c.name]) this.cameras[c.name].config = c;
      }
      this._syncCamTable(msg.cameras);
      this._renderCameraGrid();
    }
    this._showToast('Configuration hot-reloaded!', 'ok');
  },

  onCameraFrame(msg) {
    const { cam, thumbnail_b64 } = msg;
    if (!this.cameras[cam]) return;
    this.cameras[cam].thumbB64 = thumbnail_b64;
    this.cameras[cam].lastFrameTs = Date.now() / 1000;

    // Skip all DOM/image work when the tab is hidden or an overlay covers the grid
    // (only the camera shown in the cam-modal still needs frames).
    if (document.hidden) return;
    const isOnPage = this._isCamOnCurrentPage(cam);
    const isModalOpen = (this.activeCamModal === cam);
    if (!isModalOpen && (!isOnPage || this._overlayOpen)) {
      return;
    }

    if (!this._frameRafPending) {
      this._frameRafPending = {};
    }
    const lastPending = this._frameRafPending[cam] || 0;
    const now = Date.now();
    if (lastPending && (now - lastPending < 50)) {
      return;
    }
    this._frameRafPending[cam] = now;

    requestAnimationFrame(() => {
      this._frameRafPending[cam] = 0;
      const cardImg = document.getElementById(`cam-card-img-${this._eid(cam)}`);
      if (cardImg && (!cardImg.src || !cardImg.src.includes('/stream'))) {
        cardImg.src = `data:image/jpeg;base64,${thumbnail_b64}`;
        cardImg.style.opacity = '1';
      }
      if (this.activeCamModal === cam && this.modalViewMode === 'live') {
        const modalImg = document.getElementById('modal-frame');
        const loading = document.getElementById('modal-frame-loading');
        if (modalImg && (!modalImg.src || !modalImg.src.includes('/stream'))) {
          modalImg.src = `data:image/jpeg;base64,${thumbnail_b64}`;
          modalImg.style.opacity = '1';
          if (loading) loading.style.display = 'none';
        }
      }
    });
  },

  onSysMetrics(msg) {
    this._setText('metric-gpu', `${msg.gpu}%`);
    this._setText('metric-cpu', `${msg.cpu}%`);
    this._setText('metric-ram', `${msg.ram}%`);
  },

  onFollowupStatus(msg) {
    const { cam, active, cycle, severity, resolved } = msg;
    if (!cam) return;
    if (!this.activeFollowups) this.activeFollowups = {};
    if (active) {
      this.activeFollowups[cam] = {
        active: true,
        cycle: cycle || 1,
        severity: severity || 'HIGH',
        ts: Date.now()
      };
    } else if (resolved || active === false) {
      delete this.activeFollowups[cam];
    }
    this._renderFollowupObservationBanner();
  },

  onResultConcurrent(msg) {
    const { cam, results, thumbnails_b64, drift, is_incident, is_followup } = msg;

    if (!this.cameras[cam]) {
      this.cameras[cam] = { config: { name: cam }, results: [], lastTs: 0, thumbB64: null, eventPhotos: [] };
    }

    this.cameras[cam].results = results;
    this.cameras[cam].lastTs = Date.now() / 1000;
    this.cameras[cam].drift = drift;
    this.cameras[cam].is_incident = is_incident;

    // Store event-based photos captured for AI analysis
    if (thumbnails_b64 && thumbnails_b64.length > 0) {
      this.cameras[cam].eventPhotos = thumbnails_b64;
    }

    // Update active follow-up observation tracker
    if (!this.activeFollowups) this.activeFollowups = {};
    if (is_followup) {
      const topRes = (results && results[0]) || {};
      const sev = (topRes.severity || 'LOW').toUpperCase();
      const saf = (topRes.safety || 'OK').toUpperCase();
      const is_elevated_res = (sev === 'HIGH' || sev === 'EXTREME' || saf === 'DANGER');
      if (!is_elevated_res) {
        delete this.activeFollowups[cam];
      } else {
        this.activeFollowups[cam] = {
          active: true,
          cycle: msg.cycle || 1,
          severity: sev,
          ts: Date.now()
        };
      }
      this._renderFollowupObservationBanner();
    } else if (is_incident) {
      const topRes = (results && results[0]) || {};
      const sev = (topRes.severity || 'LOW').toUpperCase();
      const saf = (topRes.safety || 'OK').toUpperCase();
      const is_elevated_res = (sev === 'HIGH' || sev === 'EXTREME' || saf === 'DANGER');
      if (is_elevated_res) {
        this.activeFollowups[cam] = {
          active: true,
          cycle: 1,
          severity: sev,
          ts: Date.now()
        };
        this._renderFollowupObservationBanner();
      }
    }

    this._renderCamCard(cam);
  },

  onSceneShift(msg) {
    const { cam, drift } = msg;
    if (this.cameras[cam]) {
      this.cameras[cam].drift = drift;
      this.cameras[cam].is_incident = true;
      if (this.cameras[cam].thumbB64 && (!this.cameras[cam].eventPhotos || this.cameras[cam].eventPhotos.length === 0)) {
        this.cameras[cam].eventPhotos = [this.cameras[cam].thumbB64];
      }
      this._renderCamCard(cam);
    }
  },

  onAlert(msg) {
    const alert = msg.data || msg.alert || msg;
    if (!alert) return;
    // Deduplicate by ID
    if (alert.id && this.alerts.some(a => a.id === alert.id)) return;

    // Link parent if this is a follow-up
    if (alert.parent_id) {
      const parent = this.alerts.find(a => a.id === alert.parent_id);
      if (parent) {
        parent.followup_id = alert.id;
      }
      if (this.activeAlert && this.activeAlert.id === alert.parent_id) {
        this.activeAlert.followup_id = alert.id;
        this._renderPairBanner(this.activeAlert);
      }
    }

    // If alert indicates elevated severity or active follow-up, track observation
    const is_elevated = (alert.severity === 'HIGH' || alert.severity === 'EXTREME' || alert.safety === 'DANGER');
    if (alert.cam) {
      if (is_elevated) {
        if (!this.activeFollowups) this.activeFollowups = {};
        this.activeFollowups[alert.cam] = {
          active: true,
          cycle: alert.cycle || 1,
          severity: alert.severity || 'HIGH',
          ts: Date.now()
        };
      } else if (alert.is_followup) {
        if (this.activeFollowups) delete this.activeFollowups[alert.cam];
      }
      this._renderFollowupObservationBanner();
    }

    this.alerts.unshift(alert);
    if (this.alerts.length > 200) this.alerts.pop();
    this.alertCount = this.alerts.length;
    this._renderAlert(alert, true);
    this._applyAlertFilter();
    this._syncAlertCount();
    this._playAlertChime(alert.severity || 'high');

    // If alert inspector modal is currently viewing this camera, dynamically refresh related list
    if (this.activeAlert && this.activeAlert.cam === alert.cam) {
      this._renderRelatedAlerts(this.activeAlert);
    }
  },

  onAlertLinked(msg) {
    const parent = this.alerts.find(a => a.id === msg.parent_id);
    if (parent) {
      parent.followup_id = msg.followup_id;
      if (msg.incident_id) parent.incident_id = msg.incident_id;
    }
    if (this.activeAlert && this.activeAlert.id === msg.parent_id) {
      this.activeAlert.followup_id = msg.followup_id;
      this._renderPairBanner(this.activeAlert);
    }
  },

  onMetrics(msg) {
    this._applyMetrics(msg.data || msg);
  },

  onCameras(msg) {
    const cams = msg.data || [];
    const names = new Set(cams.map(c => c.name));

    // Remove stale cards
    for (const name of Object.keys(this.cameras)) {
      if (!names.has(name)) {
        // Close its live video session first; otherwise the connection (and the transcoder
        // on the Thor) keeps running until the page is closed.
        this._detachDirectStream(name);
        delete this.cameras[name];
        document.getElementById(`cam-card-${this._eid(name)}`)?.remove();
      }
    }

    // Add / update
    for (const cam of cams) {
      if (!this.cameras[cam.name]) {
        this.cameras[cam.name] = { config: cam, result: null, lastTs: 0, thumbB64: null };
        this._renderCamCard(cam.name);
      } else {
        this.cameras[cam.name].config = cam;
      }
    }

    this._updateCamCount();
    this._syncEmptyState();
    this._syncCamTable(cams);
    this._renderSidebar();
  },

  onPrompts(msg) {
    this._applyPrompts(msg.data || msg);
  },

  // ════════════════════════════════════════════════════════════
  //  Camera Grid Rendering & 4-Stream Pagination
  // ════════════════════════════════════════════════════════════
  _renderCameraGrid(forceRefresh = false) {
    const grid = document.getElementById('camera-grid');
    const empty = document.getElementById('empty-camera-grid');
    const badge = document.getElementById('cams-active-badge');
    if (!grid) return;

    const camNames = Object.keys(this.cameras);
    let activeCount = 0;

    // 1. Gather all cameras matching active filter
    const eligibleCams = [];
    for (const name of camNames) {
      const cam = this.cameras[name];
      const isEnabled = cam.config?.enabled !== false;
      if (isEnabled) activeCount++;

      if (this._shouldShowCamCard(name)) {
        eligibleCams.push(name);
      }
    }

    // 2. Compute pagination bounds
    const totalCams = eligibleCams.length;
    const totalPages = Math.max(1, Math.ceil(totalCams / this.camsPerPage));
    if (this.camCurrentPage > totalPages) this.camCurrentPage = totalPages;
    if (this.camCurrentPage < 1) this.camCurrentPage = 1;

    const startIndex = (this.camCurrentPage - 1) * this.camsPerPage;
    const endIndex = Math.min(startIndex + this.camsPerPage, totalCams);
    const visibleOnPage = new Set(eligibleCams.slice(startIndex, endIndex));

    // 3. Show/hide cards for this page, then let the stream policy decide connections
    for (const name of camNames) {
      const card = document.getElementById(`cam-card-${this._eid(name)}`);
      if (card) {
        card.style.display = visibleOnPage.has(name) ? 'flex' : 'none';
      }
    }
    for (const name of camNames) {
      this._renderCamCard(name);
    }
    this._syncStreams(forceRefresh);

    // 5. Update Header Badges & Empty State
    if (badge) {
      badge.textContent = `${activeCount} / ${camNames.length} Active`;
    }

    if (empty) {
      empty.style.display = totalCams === 0 ? 'flex' : 'none';
    }

    // 6. Update Pagination Bar
    this._renderPagination(totalCams, totalPages, startIndex, endIndex);

    // 7. Refresh Active Follow-Up Observation Banner
    this._renderFollowupObservationBanner();
  },

  _getCamSlug(name) {
    // Must match get_safe_cam_slug() in backend/services/mediamtx_service.py exactly.
    return (name || '').trim().toLowerCase().replace(/[^a-z0-9_]/g, '_') || 'cam';
  },

  // ── Live video: WebRTC from MediaMTX ─────────────────────────────
  // MediaMTX hardware-transcodes a camera (H.265 -> H.264 on the Thor) only while somebody is
  // watching its "<slug>_live" path, and serves it over WebRTC (WHEP). That gives real video at
  // the camera's frame rate with no per-frame work in the Python backend. The older MJPEG <img>
  // stream stays as the automatic fallback.
  _LIVE_VIDEO_START_TIMEOUT_MS: 15000,   // on-demand transcoder start + first keyframe
  _LIVE_VIDEO_RETRY_AFTER_MS: 60000,     // after a failure, use MJPEG this long before retrying

  _liveVideoUrl(name) {
    return `${location.protocol}//${location.hostname}:8889/${this._getCamSlug(name)}_live/whep`;
  },

  _liveVideoAllowed(name) {
    if (!window.RTCPeerConnection) return false;
    return Date.now() >= ((this._liveVideoFailUntil || {})[name] || 0);
  },

  _stopLiveVideo(key) {
    const s = this._rtc && this._rtc[key];
    if (!s) return;
    delete this._rtc[key];
    s.stopped = true;
    clearTimeout(s.timer);
    try { s.abort.abort(); } catch (_) {}
    try { s.pc.close(); } catch (_) {}
    if (s.sessionUrl) fetch(s.sessionUrl, { method: 'DELETE' }).catch(() => {});
    if (s.video) {
      try { s.video.srcObject = null; } catch (_) {}
      s.video.style.display = 'none';
    }
  },

  // key: one session per slot ('card:<name>' or 'modal'). onPlaying/onFail are optional.
  _startLiveVideo(key, name, video, onPlaying, onFail) {
    this._rtc = this._rtc || {};
    this._stopLiveVideo(key);
    const pc = new RTCPeerConnection();
    const s = { pc, video, name, abort: new AbortController(), stopped: false, playing: false };
    this._rtc[key] = s;

    const fail = (why) => {
      if (s.stopped) return;
      console.warn(`[LiveVideo] ${name}: ${why}; using MJPEG fallback`);
      this._liveVideoFailUntil = this._liveVideoFailUntil || {};
      this._liveVideoFailUntil[name] = Date.now() + this._LIVE_VIDEO_RETRY_AFTER_MS;
      this._stopLiveVideo(key);
      if (onFail) onFail();
    };

    s.timer = setTimeout(() => { if (!s.playing) fail('no video within start timeout'); },
      this._LIVE_VIDEO_START_TIMEOUT_MS);
    video.onplaying = () => {
      if (s.stopped || s.playing) return;
      s.playing = true;
      clearTimeout(s.timer);
      video.style.display = 'block';
      if (onPlaying) onPlaying();
    };
    pc.addTransceiver('video', { direction: 'recvonly' });
    pc.ontrack = (e) => {
      video.srcObject = e.streams[0] || new MediaStream([e.track]);
      video.play().catch(() => {});
    };
    pc.onconnectionstatechange = () => {
      if (pc.connectionState === 'failed') fail('connection failed');
    };

    (async () => {
      await pc.setLocalDescription(await pc.createOffer());
      // Non-trickle: wait briefly for ICE candidates so one POST carries everything.
      await new Promise((resolve) => {
        if (pc.iceGatheringState === 'complete') return resolve();
        const t = setTimeout(resolve, 1500);
        pc.addEventListener('icegatheringstatechange', () => {
          if (pc.iceGatheringState === 'complete') { clearTimeout(t); resolve(); }
        });
      });
      if (s.stopped) return;
      const url = this._liveVideoUrl(name);
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/sdp' },
        body: pc.localDescription.sdp,
        signal: s.abort.signal,
      });
      if (res.status !== 201) throw new Error(`WHEP HTTP ${res.status}`);
      const loc = res.headers.get('Location');
      if (loc) s.sessionUrl = new URL(loc, url).toString();
      const answer = await res.text();
      if (s.stopped) return;
      await pc.setRemoteDescription({ type: 'answer', sdp: answer });
    })().catch((e) => { if (!s.stopped) fail(e && e.message ? e.message : 'signalling error'); });
  },

  _attachDirectStream(name, forceRefresh = false) {
    if (!this._liveVideoAllowed(name)) {
      this._liveVideoFallback = this._liveVideoFallback || {};
      this._liveVideoFallback[name] = true;
      return this._attachMjpegStream(name, forceRefresh);
    }
    const eid = this._eid(name);
    const wrap = document.getElementById(`cam-video-${eid}`);
    const cardImg = document.getElementById(`cam-card-img-${eid}`);
    if (!wrap || !cardImg) return;
    const key = `card:${name}`;
    if (this._rtc && this._rtc[key] && !forceRefresh) return;

    let video = document.getElementById(`cam-card-video-${eid}`);
    if (!video) {
      video = document.createElement('video');
      video.id = `cam-card-video-${eid}`;
      video.className = 'cam-card-video-el';
      video.muted = true;
      video.autoplay = true;
      video.playsInline = true;
      video.style.display = 'none';
      cardImg.insertAdjacentElement('afterend', video);
    }
    this._startLiveVideo(key, name, video,
      () => {
        // Video is up: drop the MJPEG request if one was running underneath it.
        if (this._liveVideoFallback) delete this._liveVideoFallback[name];
        if ((cardImg.getAttribute('src') || '').includes('/stream')) {
          cardImg.src = '';
          cardImg.removeAttribute('src');
        }
      },
      () => {
        this._liveVideoFallback = this._liveVideoFallback || {};
        this._liveVideoFallback[name] = true;
        // Not forced: if MJPEG is already showing, leave it alone (a forced reconnect flickers).
        if (this._streamWanted(name)) this._attachMjpegStream(name, false);
      });
  },

  _attachMjpegStream(name, forceRefresh = false) {
    const eid = this._eid(name);
    const cardImg = document.getElementById(`cam-card-img-${eid}`);
    if (!cardImg) return;

    const streamUrl = `/api/cameras/${encodeURIComponent(name)}/stream?width=640&quality=70`;
    const curSrc = cardImg.getAttribute('src') || '';
    if (forceRefresh || !curSrc || !curSrc.includes(`/api/cameras/${encodeURIComponent(name)}/stream`)) {
      cardImg.src = `${streamUrl}&t=${Date.now()}`;
    }
    cardImg.onerror = () => {
      setTimeout(() => {
        // Firefox also reports an error when we clear the address ourselves (video took over, page
        // changed). Only a stream that is still attached is retried, or it would run under the video.
        const attached = (cardImg.getAttribute('src') || '').includes('/stream');
        if (attached && cardImg.isConnected && this._streamWanted(name)) {
          cardImg.src = `${streamUrl}&retry=${Date.now()}`;
        }
      }, 1500);
    };
    cardImg.style.opacity = '1';
  },

  // ── Stream policy ─────────────────────────────────────────────
  MAX_LIVE_STREAMS: 6,
  _MODAL_IDS: ['cam-modal', 'alert-modal', 'modal-archive', 'modal-reports-explorer',
    'settings-panel', 'modal-vlm-inspector', 'modal-errors', 'modal-test-trigger', 'modal-admin-auth'],

  isAnyModalOpen() {
    if (this.activeCamModal || this.activeAlert) return true;
    for (const id of this._MODAL_IDS) {
      const el = document.getElementById(id);
      if (el && !el.hidden && getComputedStyle(el).display !== 'none') return true;
    }
    return false;
  },

  _visibleCamNames() {
    const eligible = Object.keys(this.cameras).filter(n => this._shouldShowCamCard(n));
    const start = (this.camCurrentPage - 1) * this.camsPerPage;
    return eligible
      .slice(start, start + this.camsPerPage)
      .filter(n => this.cameras[n]?.config?.enabled !== false)
      .slice(0, this.camsPerPage);
  },

  _streamWanted(name) {
    if (document.hidden || this.isAnyModalOpen()) return false;
    return this._visibleCamNames().includes(name);
  },

  _scheduleStreamSync() {
    if (this._syncPending) return;
    this._syncPending = true;
    setTimeout(() => { this._syncPending = false; this._syncStreams(); }, 30);
  },

  // Single source of truth: grid streams exist only for on-page cameras while the
  // tab is visible and no modal/panel is open. Everything else is torn down.
  _syncStreams(forceRefresh = false) {
    this._overlayOpen = this.isAnyModalOpen();
    const wanted = new Set((document.hidden || this._overlayOpen) ? [] : this._visibleCamNames());
    let stagger = 0;
    for (const name of Object.keys(this.cameras)) {
      if (wanted.has(name)) {
        const img = document.getElementById(`cam-card-img-${this._eid(name)}`);
        const key = `card:${name}`;
        // A grid re-render can replace the card; a session bound to a removed <video> is dead.
        if (this._rtc && this._rtc[key] && !this._rtc[key].video.isConnected) this._stopLiveVideo(key);
        const hasVideo = !!(this._rtc && this._rtc[key]);
        const hasMjpeg = (img?.getAttribute('src') || '').includes('/stream');
        // After a video failure the card runs on MJPEG; try video again once the back-off expires.
        const upgrade = hasMjpeg && !hasVideo && this._liveVideoFallback?.[name] && this._liveVideoAllowed(name);
        if ((hasVideo || hasMjpeg) && !forceRefresh && !upgrade) continue;
        // Stagger new connections so N encoders don't spin up in the same instant
        setTimeout(() => {
          if (this._streamWanted(name)) this._attachDirectStream(name, forceRefresh);
        }, stagger);
        stagger += 120;
      } else {
        this._detachDirectStream(name);
      }
    }
    // Free the modal's own stream when the tab is hidden; restore on return
    const modalImg = document.getElementById('modal-frame');
    if (modalImg && this.activeCamModal && this.modalViewMode === 'live') {
      const src = modalImg.getAttribute('src') || '';
      const streaming = src.includes('/stream') || !!(this._rtc && this._rtc.modal);
      if (document.hidden && (src || streaming)) {
        this._stopLiveVideo('modal');
        modalImg.removeAttribute('src');
      } else if (!document.hidden && !streaming) {
        this._updateModalFrameView(this.activeCamModal);
      }
    }
  },

  _initStreamPolicy() {
    if (this._streamPolicyReady) return;
    this._streamPolicyReady = true;
    const sync = () => this._scheduleStreamSync();
    const observer = new MutationObserver(sync);
    for (const id of this._MODAL_IDS) {
      const el = document.getElementById(id);
      if (el) observer.observe(el, { attributes: true, attributeFilter: ['hidden', 'style', 'class'] });
    }
    document.addEventListener('visibilitychange', sync);
  },

  resyncAllStreams() {
    const btn = document.getElementById('btn-resync-streams');
    if (btn) btn.classList.add('spinning');

    const eligibleCams = Object.keys(this.cameras).filter(n => this._shouldShowCamCard(n));
    const startIndex = (this.camCurrentPage - 1) * this.camsPerPage;
    const endIndex = Math.min(startIndex + this.camsPerPage, eligibleCams.length);
    const visibleOnPage = eligibleCams.slice(startIndex, endIndex);

    for (const name of visibleOnPage) {
      this._attachDirectStream(name, true);
    }

    this._showToast(`🔄 Resynced ${visibleOnPage.length} live camera stream(s)`, 'ok');

    setTimeout(() => {
      if (btn) btn.classList.remove('spinning');
    }, 800);
  },

  _startStreamWatchdog() {
    if (this._streamWatchdogTimer) clearInterval(this._streamWatchdogTimer);
    this._initStreamPolicy();

    // Safety net: re-run the policy to heal dropped streams / stray connections
    this._streamWatchdogTimer = setInterval(() => this._syncStreams(), 4000);
  },

  _detachDirectStream(name) {
    this._stopLiveVideo(`card:${name}`);
    const eid = this._eid(name);
    const videoEl = document.getElementById(`cam-card-video-${eid}`);
    const cardImg = document.getElementById(`cam-card-img-${eid}`);

    if (this._hlsInstances && this._hlsInstances[name]) {
      try { this._hlsInstances[name].destroy(); } catch (e) {}
      delete this._hlsInstances[name];
    }
    if (videoEl && videoEl.getAttribute('src')) {
      videoEl.removeAttribute('src');
      videoEl.load();
      videoEl.style.display = 'none';
    }
    // Closing the <img> src is what terminates the MJPEG HTTP request server-side.
    // Only touch it when a real stream is attached (keeps thumbnails, avoids churn).
    if (cardImg && (cardImg.getAttribute('src') || '').includes('/stream')) {
      cardImg.src = '';
      cardImg.removeAttribute('src');
    }
  },

  _renderPagination(totalCams, totalPages, startIndex, endIndex) {
    const pager = document.getElementById('cam-pagination-bar');
    const textEl = document.getElementById('cam-pagination-text');
    const pillsContainer = document.getElementById('cam-page-pills');
    const btnPrev = document.getElementById('btn-cam-prev-page');
    const btnNext = document.getElementById('btn-cam-next-page');

    if (!pager) return;

    if (totalCams <= this.camsPerPage) {
      pager.style.display = totalCams > 0 ? 'inline-flex' : 'none';
      if (textEl) textEl.textContent = `Page 1 of 1`;
      if (btnPrev) {
        btnPrev.disabled = true;
        btnPrev.style.opacity = '0.5';
      }
      if (btnNext) {
        btnNext.disabled = true;
        btnNext.style.opacity = '0.5';
      }
      if (pillsContainer) {
        pillsContainer.innerHTML = `<button class="cam-page-pill active" data-page="1">1</button>`;
      }
      return;
    }

    pager.style.display = 'inline-flex';
    if (textEl) {
      textEl.textContent = `Page ${this.camCurrentPage} of ${totalPages}`;
      textEl.title = `Showing cameras ${startIndex + 1}–${endIndex} of ${totalCams}`;
    }

    if (btnPrev) {
      btnPrev.disabled = (this.camCurrentPage <= 1);
      btnPrev.style.opacity = (this.camCurrentPage <= 1) ? '0.5' : '1';
    }
    if (btnNext) {
      btnNext.disabled = (this.camCurrentPage >= totalPages);
      btnNext.style.opacity = (this.camCurrentPage >= totalPages) ? '0.5' : '1';
    }

    if (pillsContainer) {
      let pillsHtml = '';
      for (let p = 1; p <= totalPages; p++) {
        pillsHtml += `<button class="cam-page-pill ${p === this.camCurrentPage ? 'active' : ''}" data-page="${p}">${p}</button>`;
      }
      pillsContainer.innerHTML = pillsHtml;
    }
  },

  changePage(delta) {
    const eligibleCams = Object.keys(this.cameras).filter(n => this._shouldShowCamCard(n));
    const totalPages = Math.max(1, Math.ceil(eligibleCams.length / this.camsPerPage));
    let target = this.camCurrentPage + delta;
    if (target < 1) target = 1;
    if (target > totalPages) target = totalPages;
    this.setCamPage(target);
  },

  setLayout(cams) {
    const num = parseInt(cams, 10) === 6 ? 6 : 4;
    this.camsPerPage = num;
    try {
      localStorage.setItem('rapidalert_layout_cams', String(num));
    } catch (e) {}
    this._updateLayoutUi();
    this.camCurrentPage = 1;
    this._renderCameraGrid();
  },

  _updateLayoutUi() {
    const grid = document.getElementById('camera-grid');
    if (grid) {
      grid.classList.remove('layout-4', 'layout-6');
      grid.classList.add(`layout-${this.camsPerPage}`);
    }
    const btn4 = document.getElementById('btn-layout-4');
    const btn6 = document.getElementById('btn-layout-6');
    if (btn4 && btn6) {
      btn4.classList.toggle('active', this.camsPerPage === 4);
      btn6.classList.toggle('active', this.camsPerPage === 6);
    }
  },

  setCamPage(page) {
    this.camCurrentPage = page;
    this._updateLayoutUi();
    this._renderCameraGrid(true);
  },

  _isCamOnCurrentPage(name) {
    if (!this._shouldShowCamCard(name)) return false;
    const eligibleCams = Object.keys(this.cameras).filter(n => this._shouldShowCamCard(n));
    const startIndex = (this.camCurrentPage - 1) * this.camsPerPage;
    const endIndex = startIndex + this.camsPerPage;
    const pageSlice = eligibleCams.slice(startIndex, endIndex);
    return pageSlice.includes(name);
  },

  _getCamPage(name) {
    const eligibleCams = Object.keys(this.cameras).filter(n => this._shouldShowCamCard(n));
    const idx = eligibleCams.indexOf(name);
    if (idx === -1) return 1;
    return Math.floor(idx / this.camsPerPage) + 1;
  },

  jumpToCamera(cam) {
    if (!cam) return;
    const targetPage = this._getCamPage(cam);
    if (this.camCurrentPage !== targetPage) {
      this.setCamPage(targetPage);
    }
    setTimeout(() => {
      const eid = this._eid(cam);
      const card = document.getElementById(`cam-card-${eid}`);
      if (card) {
        card.scrollIntoView({ behavior: 'smooth', block: 'center' });
        card.classList.remove('cam-card-targeted');
        void card.offsetWidth; // trigger reflow
        card.classList.add('cam-card-targeted');
        setTimeout(() => card.classList.remove('cam-card-targeted'), 4500);
      }
    }, 120);
  },

  _renderFollowupObservationBanner() {
    const banner = document.getElementById('followup-observation-banner');
    const container = document.getElementById('followup-chips-list');
    if (!banner || !container) return;

    if (!this.activeFollowups) this.activeFollowups = {};
    const now = Date.now();
    const activeCams = Object.entries(this.activeFollowups)
      .filter(([cam, fu]) => fu && fu.active && (now - fu.ts < 180000))
      .map(([cam, fu]) => ({ cam, ...fu }));

    if (activeCams.length === 0) {
      banner.style.display = 'none';
      container.innerHTML = '';
      return;
    }

    banner.style.display = 'block';
    container.innerHTML = activeCams.map(item => {
      const page = this._getCamPage(item.cam);
      const cycleText = item.cycle ? `Cycle #${item.cycle} Observation` : 'Follow-up Active';
      return `
        <div class="followup-flashing-chip" data-cam="${this._esc(item.cam)}" title="Click to navigate directly to ${this._esc(item.cam)} on Page ${page}">
          <span class="followup-chip-cam">🚨 ${this._esc(item.cam)}</span>
          <span class="followup-chip-page">PAGE ${page}</span>
          <span class="followup-chip-cycle">${cycleText}</span>
          <span class="followup-chip-jump">⚡ Focus Stream</span>
        </div>
      `;
    }).join('');
  },

  _shouldShowCamCard(name) {
    const filter = this.activeFilter || 'all';
    if (filter === 'all') return true;
    const cam = this.cameras[name];
    if (!cam) return false;

    const isEnabled = cam.config?.enabled !== false;
    if (filter === 'offline') return !isEnabled;

    const topResult = cam.results?.[0];
    const sev = (topResult?.severity || 'LOW').toUpperCase();
    const saf = (topResult?.safety || 'OK').toUpperCase();

    if (filter === 'incident') {
      return sev === 'HIGH' || saf === 'DANGER' || cam.is_incident;
    }
    if (filter === 'drift') {
      const thresh = cam.config?.threshold ?? (this.systemConfig?.default_threshold || 0.033);
      return (cam.drift !== undefined && cam.drift >= thresh) || cam.is_incident;
    }
    return true;
  },

  _renderCamCard(name) {
    const grid = document.getElementById('camera-grid');
    if (!grid) return;

    const cam = this.cameras[name];
    if (!cam) return;

    const eid = this._eid(name);
    let card = document.getElementById(`cam-card-${eid}`);
    const isEnabled = cam.config?.enabled !== false;
    const topResult = cam.results?.[0];
    const sev = (topResult?.severity || 'LOW').toUpperCase();
    const saf = (topResult?.safety || 'OK').toUpperCase();
    const driftVal = cam.drift !== undefined ? Number(cam.drift).toFixed(4) : '—';
    const thresh = cam.config?.threshold ?? (this.systemConfig?.default_threshold || 0.033);
    const hasOverride = !!(this.prompts.cameras?.[name]);

    const isVisible = this._isCamOnCurrentPage(name);

    let statusText = 'LIVE';
    let statusBadgeClass = 'badge-green';

    if (!isEnabled) {
      statusText = 'OFFLINE';
      statusBadgeClass = 'badge-muted';
    } else if (sev === 'HIGH' || saf === 'DANGER') {
      statusText = '🚨 INCIDENT';
      statusBadgeClass = 'badge-red';
    } else if (cam.is_incident || (cam.drift !== undefined && cam.drift >= thresh)) {
      statusText = '⚡ SCENE SHIFT';
      statusBadgeClass = 'badge-cyan';
    } else {
      statusText = '💓 HEALTHY';
      statusBadgeClass = 'badge-green';
    }

    const sevCls = { LOW: 'green', MEDIUM: 'amber', HIGH: 'red' }[sev] || 'muted';
    const safCls = { OK: 'green', WARNING: 'amber', DANGER: 'red' }[saf] || 'muted';
    const isWarmup = topResult?.verdict === 'WARMUP' || (topResult?.observation && topResult.observation.includes('Initializing'));
    const obsText = isWarmup ? '⏳ VLM Model Initializing (Loading weights into GPU memory)...' : (topResult?.observation || 'Awaiting VLM scene understanding analysis…');
    const latencyText = topResult?.latency ? `${Number(topResult.latency).toFixed(2)}s` : '—';
    const e2eText = topResult?.e2e_latency != null ? `${Number(topResult.e2e_latency).toFixed(2)}s` : '--';

    // ── Build Initial Card DOM Structure Once ─────────────────────
    if (!card) {
      card = document.createElement('div');
      card.className = 'cam-card';
      card.id = `cam-card-${eid}`;
      card.setAttribute('data-cam', name);
      card.style.cursor = 'pointer';

      card.innerHTML = `
        <div class="cam-card-header">
          <div class="cam-card-title-wrap">
            <span class="cam-live-dot" id="cam-dot-${eid}"></span>
            <span class="cam-card-title">${this._esc(name)}</span>
            <span id="cam-custom-badge-${eid}" style="display:none; color:var(--accent); font-size:0.7rem; font-weight:700; background:var(--accent-glow); padding:1px 5px; border-radius:3px;">✎ CUSTOM</span>
          </div>
          <div class="cam-card-header-tags">
            <span class="cam-drift-badge" id="cam-drift-${eid}" title="DINOv2 Drift Cosine Metric">⚡ —</span>
            <span class="badge badge-sm" id="cam-status-${eid}">LIVE</span>
          </div>
        </div>

        <div class="cam-card-video" id="cam-video-${eid}">
          <img id="cam-card-img-${eid}" class="cam-card-img" alt="${this._esc(name)}" onerror="this.style.opacity='0.4'">
          <div class="cam-live-indicator">
            <span class="cam-live-dot" id="cam-live-indicator-dot-${eid}"></span>
            <span id="cam-live-text-${eid}">LIVE RTSP</span>
          </div>
          <div class="cam-hover-overlay">
            <span>🔍 Inspect Live Feed &amp; Set Prompts</span>
          </div>
        </div>

        <div id="cam-event-strip-container-${eid}"></div>

        <div class="cam-card-info">
          <div class="cam-card-badges-row">
            <div style="display: flex; gap: 4px;">
              <span class="badge badge-sm" id="cam-badge-saf-${eid}">🛡 OK</span>
              <span class="badge badge-sm" id="cam-badge-sev-${eid}">⚠ LOW</span>
            </div>
            <span style="font-size: 0.68rem; color: var(--text-3); font-family: var(--font-mono);" id="cam-workers-${eid}"></span>
          </div>
          <p class="cam-card-obs" id="cam-obs-${eid}">Awaiting VLM scene understanding analysis…</p>
          <div class="cam-card-footer">
            <span id="cam-infer-${eid}">Infer: —</span>
            <span id="cam-e2e-${eid}" title="DINOv2 Trigger-to-post latency" style="color:var(--text-3); font-weight:600;">Trig→Post: --</span>
          </div>
        </div>
      `;

      grid.appendChild(card);
    }

    // ── Targeted DOM Updates (Never destroy img elements or streaming sockets) ──
    card.classList.remove('fault-danger', 'fault-drift', 'fault-offline');
    if (!isEnabled) {
      card.classList.add('fault-offline');
    } else if (sev === 'HIGH' || saf === 'DANGER') {
      card.classList.add('fault-danger');
    } else if (cam.is_incident || (cam.drift !== undefined && cam.drift >= thresh)) {
      card.classList.add('fault-drift');
    }

    card.style.display = isVisible ? 'flex' : 'none';

    const dotEl = document.getElementById(`cam-dot-${eid}`);
    if (dotEl) dotEl.style.background = !isEnabled ? 'var(--text-3)' : '';

    const customEl = document.getElementById(`cam-custom-badge-${eid}`);
    if (customEl) customEl.style.display = hasOverride ? 'inline-block' : 'none';

    const driftEl = document.getElementById(`cam-drift-${eid}`);
    if (driftEl) driftEl.textContent = `⚡ ${driftVal}`;

    const statusEl = document.getElementById(`cam-status-${eid}`);
    if (statusEl) {
      statusEl.className = `badge ${statusBadgeClass} badge-sm`;
      statusEl.textContent = statusText;
    }

    const liveDot = document.getElementById(`cam-live-indicator-dot-${eid}`);
    if (liveDot) liveDot.className = `cam-live-dot ${isEnabled ? 'pulsing' : 'offline'}`;

    const liveText = document.getElementById(`cam-live-text-${eid}`);
    if (liveText) liveText.textContent = isEnabled ? 'LIVE RTSP' : 'OFFLINE';

    // Event Photos Strip
    const eventContainer = document.getElementById(`cam-event-strip-container-${eid}`);
    if (eventContainer) {
      const hasEvents = cam.eventPhotos && cam.eventPhotos.length > 0;
      if (hasEvents) {
        const count = cam.eventPhotos.length;
        const isInc = (sev === 'HIGH' || saf === 'DANGER' || cam.is_incident);
        const isDrift = (cam.drift !== undefined && cam.drift >= thresh);
        const tagLabel = isInc ? '🚨 INCIDENT' : (isDrift ? '⚡ SHIFT' : '📸 CAPTURE');
        const tagCls = isInc ? 'tag-incident' : (isDrift ? 'tag-drift' : 'tag-periodic');

        eventContainer.innerHTML = `
          <div class="cam-event-strip">
            <div class="cam-event-strip-header">
              <div class="cam-event-title-wrap">
                <span class="cam-event-icon">📸</span>
                <span class="cam-event-title">Event Photos</span>
                <span class="cam-event-count">(${count} captured)</span>
              </div>
              <span class="cam-event-tag ${tagCls}">${tagLabel}</span>
            </div>
            <div class="cam-event-thumbs-grid">
              ${cam.eventPhotos.slice(0, 4).map((b64, idx) => `
                <div class="cam-event-thumb-item" data-cam="${this._esc(name)}" data-idx="${idx}" title="Event Frame #${idx + 1} (t-${count - 1 - idx}) — Click to view in Theater">
                  <img src="data:image/jpeg;base64,${b64}" alt="Event Frame ${idx + 1}" />
                  <span class="cam-event-thumb-badge">t-${count - 1 - idx}</span>
                </div>
              `).join('')}
            </div>
          </div>
        `;
      } else {
        eventContainer.innerHTML = `
          <div class="cam-card-no-events">
            <span>📸 Event Photos: No triggers recorded yet</span>
            <span class="cam-monitoring-pill">● Monitoring</span>
          </div>
        `;
      }
    }

    const safBadge = document.getElementById(`cam-badge-saf-${eid}`);
    if (safBadge) {
      safBadge.className = `badge badge-${safCls} badge-sm`;
      safBadge.textContent = `🛡 ${saf}`;
    }

    const sevBadge = document.getElementById(`cam-badge-sev-${eid}`);
    if (sevBadge) {
      sevBadge.className = `badge badge-${sevCls} badge-sm`;
      sevBadge.textContent = `⚠ ${sev}`;
    }

    const workersEl = document.getElementById(`cam-workers-${eid}`);
    if (workersEl) workersEl.textContent = topResult?.workers ? `👷 ${topResult.workers}` : '';

    const obsEl = document.getElementById(`cam-obs-${eid}`);
    if (obsEl) {
      obsEl.textContent = obsText;
      obsEl.title = obsText;
    }

    const inferEl = document.getElementById(`cam-infer-${eid}`);
    if (inferEl) inferEl.textContent = `Infer: ${latencyText}`;

    const e2eEl = document.getElementById(`cam-e2e-${eid}`);
    if (e2eEl) {
      e2eEl.textContent = `Trig→Post: ${e2eText}`;
      e2eEl.style.color = topResult?.e2e_latency != null ? 'var(--cyan)' : 'var(--text-3)';
    }

    // Stream attach/detach is decided centrally (debounced)
    if (isVisible && isEnabled) this._scheduleStreamSync();

    // If modal is open for this camera, refresh its live frame/stats
    if (this.activeCamModal === name) {
      this._updateModalLiveContent(name);
    }
  },

  // Legacy aliases for backward compatibility
  _renderTbRow(name) { this._renderCamCard(name); },
  _renderSidebar() { this._renderCameraGrid(); },

  _applyFilter() {
    this._renderCameraGrid();
  },

  // ════════════════════════════════════════════════════════════
  //  Alerts & Filtering
  // ════════════════════════════════════════════════════════════
  _matchesAlertFilter(alert, filter) {
    if (!alert) return false;

    // Keyword / Fulltext Search Filter
    if (this.alertSearchQuery && this.alertSearchQuery.trim()) {
      const q = this.alertSearchQuery.trim().toLowerCase();
      const match = (
        (alert.observation && alert.observation.toLowerCase().includes(q)) ||
        (alert.activity && alert.activity.toLowerCase().includes(q)) ||
        (alert.machinery && alert.machinery.toLowerCase().includes(q)) ||
        (alert.cam && alert.cam.toLowerCase().includes(q)) ||
        (alert.id && alert.id.toLowerCase().includes(q)) ||
        (alert.incident_id && alert.incident_id.toLowerCase().includes(q)) ||
        (alert.labels && alert.labels.some(l => String(l).toLowerCase().includes(q)))
      );
      if (!match) return false;
    }

    const af = filter || this.activeAlertFilter || 'medium';
    if (af === 'all') return true;

    const sev = String(alert.severity || 'low').trim().toLowerCase();
    const safety = String(alert.safety || '').trim().toLowerCase();
    const isHigh = sev === 'high' || sev === 'extreme' || sev === 'critical' || safety === 'danger';
    const isMedPlus = isHigh || sev === 'medium' || safety === 'warning';

    if (af === 'high') {
      return isHigh;
    }

    if (af === 'medium') {
      return isMedPlus;
    }

    if (af === 'trigger' || af === 'drift') {
      const triggerMode = String(alert.trigger_mode || '').toUpperCase();
      const isTrigger = triggerMode === 'TRIGGER' || Boolean(alert.is_incident);
      const isFollowup = triggerMode === 'FOLLOWUP' || Boolean(alert.is_followup);
      const isDrift = Boolean(alert.is_drift || (alert.drift != null && alert.drift > 0));
      return isTrigger || isFollowup || isDrift;
    }

    return true;
  },

  _createAlertElement(alert, animate = false) {
    const sev = (alert.severity || 'LOW').toLowerCase();
    const safety = (alert.safety || '').toLowerCase();
    const ts  = alert.ts ? new Date(alert.ts * 1000).toLocaleTimeString() : '—';
    const sevCls = { low: 'green', medium: 'amber', high: 'red', extreme: 'red' }[sev] || 'muted';

    const isFollowup = alert.trigger_mode === 'FOLLOWUP' || Boolean(alert.is_followup);
    const isIncident = Boolean(alert.is_incident || alert.trigger_mode === 'TRIGGER') && !isFollowup;
    let triggerTagHtml = '';
    if (alert.trigger_badge) {
      const tagClass = isFollowup ? 'trigger-tag-followup' : (isIncident ? 'trigger-tag-incident' : 'trigger-tag-periodic');
      const tagTitle = isFollowup ? `${alert.delay_sec || 10}s Temporal Follow-Up Outcome Evaluation` : (isIncident ? 'Triggered by DINOv2 Scene Drift Incident' : 'Scheduled Periodic AI Inspection');
      triggerTagHtml = `<span class="alert-trigger-tag ${tagClass}" title="${tagTitle}">${this._esc(alert.trigger_badge)}</span>`;
    } else if (isFollowup) {
      const delay = alert.delay_sec ? `+${Math.round(alert.delay_sec)}s` : '+10s';
      const cycle = alert.cycle && alert.cycle > 1 ? ` #${alert.cycle}` : '';
      triggerTagHtml = `<span class="alert-trigger-tag trigger-tag-followup" title="Temporal Follow-Up Outcome Evaluation">🔄 FOLLOW-UP${cycle} (${delay})</span>`;
    } else if (isIncident) {
      triggerTagHtml = `<span class="alert-trigger-tag trigger-tag-incident" title="Triggered by DINOv2 Scene Drift Incident">⚡ TRIGGER</span>`;
    } else {
      triggerTagHtml = `<span class="alert-trigger-tag trigger-tag-periodic" title="Scheduled Periodic AI Inspection">⏱️ PERIODIC</span>`;
    }

    if (alert.is_fault) {
      triggerTagHtml = `<span class="alert-trigger-tag trigger-tag-offline">FEED FAULT</span>`;
    }

    const eventIdShort = alert.id ? alert.id.replace(/^EVT-/, '') : '';
    const idBadgeHtml = eventIdShort ? `<span class="alert-id-chip" title="${this._esc(alert.id)}">${this._esc(eventIdShort.length > 18 ? '…' + eventIdShort.slice(-14) : eventIdShort)}</span>` : '';

    const item = document.createElement('div');
    item.className = `alert-item sev-${sev || 'low'}${animate ? ' alert-enter' : ''}`;
    item.setAttribute('data-id', alert.id || '');
    item.setAttribute('data-sev', sev);
    item.setAttribute('data-safety', safety);
    item.setAttribute('data-trigger', isFollowup ? 'followup' : (isIncident ? 'trigger' : 'periodic'));
    item.setAttribute('data-is-drift', (alert.is_drift || isIncident || (alert.drift != null && alert.drift > 0)) ? 'true' : 'false');
    item.title = 'Click to inspect this particular alert and incident history';
    item.innerHTML = `
      <div class="alert-header">
        <span class="alert-cam">${this._esc(alert.cam || 'System')}</span>
        ${triggerTagHtml}
        ${idBadgeHtml}
        <span class="badge badge-${sevCls} badge-sm">${sev.toUpperCase()}</span>
        <span class="alert-ts">${ts}</span>
      </div>
      ${alert.thumbnail_b64 ? `
        <div class="alert-thumb-wrap" style="position:relative; margin-bottom:6px;">
          <img class="alert-thumb" src="data:image/jpeg;base64,${alert.thumbnail_b64}" alt="Event photo" style="margin-bottom:0;">
          <span style="position:absolute; bottom:4px; right:4px; background:rgba(0,0,0,0.78); color:#f1f5f9; font-size:0.58rem; font-family:var(--font-mono); font-weight:600; padding:1px 5px; border-radius:3px;">📸 Event Photo</span>
        </div>
      ` : ''}
      <p class="alert-obs">${this._esc(alert.observation || '—')}</p>
    `;

    item.addEventListener('click', () => {
      this.openAlertModal(alert);
    });

    if (animate && (sev === 'high' || sev === 'extreme')) {
      item.classList.add('alert-shake');
      setTimeout(() => item.classList.remove('alert-shake'), 800);
    }

    return item;
  },

  _renderAlert(alert, animate = false) {
    const feed = document.getElementById('alerts-feed');
    if (!feed) return;

    const item = this._createAlertElement(alert, animate);
    const show = this._matchesAlertFilter(alert, this.activeAlertFilter);
    item.style.display = show ? '' : 'none';

    // Insert before the first alert card so empty state stays at the very top if ever needed
    const firstItem = feed.querySelector('.alert-item');
    if (firstItem) {
      feed.insertBefore(item, firstItem);
    } else {
      feed.appendChild(item);
    }

    // Trim feed to 100 alert items maximum without deleting #alerts-empty
    const allItems = feed.querySelectorAll('.alert-item');
    if (allItems.length > 100) {
      for (let i = 100; i < allItems.length; i++) {
        allItems[i].remove();
      }
    }

    this._applyAlertFilter();
  },

  _updateEmptyState(visibleCount) {
    const empty = document.getElementById('alerts-empty');
    if (!empty) return;
    const af = this.activeAlertFilter || 'medium';
    empty.style.display = visibleCount === 0 ? 'flex' : 'none';

    const p = empty.querySelector('p');
    const small = empty.querySelector('small');
    if (p && small) {
      if (this.alerts.length === 0) {
        p.textContent = 'System Normal';
        small.textContent = 'Real-time AI incidents and scene shifts will appear here.';
      } else {
        const labels = {
          all: 'Alerts',
          high: 'High Severity',
          medium: 'Med+ (Medium & High)',
          trigger: 'Trigger / Follow-Up'
        };
        p.textContent = `No ${labels[af] || af} Alerts`;
        small.textContent = `${this.alerts.length} total incident(s) in session. Switch to "All" to view full history.`;
      }
    }
  },

  _applyAlertFilter() {
    const af = this.activeAlertFilter || 'medium';
    const items = document.querySelectorAll('#alerts-feed .alert-item');
    let visibleCount = 0;

    items.forEach(item => {
      const alertId = item.getAttribute('data-id');
      const alert = this.alerts.find(a => a.id === alertId);
      let show = false;
      if (alert) {
        show = this._matchesAlertFilter(alert, af);
      } else {
        const sev = (item.getAttribute('data-sev') || 'low').toLowerCase();
        const safety = (item.getAttribute('data-safety') || '').toLowerCase();
        const trigger = item.getAttribute('data-trigger') || 'periodic';
        const isDrift = item.getAttribute('data-is-drift') === 'true';
        const isHigh = sev === 'high' || sev === 'extreme' || sev === 'critical' || safety === 'danger';
        const isMedPlus = isHigh || sev === 'medium' || safety === 'warning';
        if (af === 'all') show = true;
        else if (af === 'high') show = isHigh;
        else if (af === 'medium') show = isMedPlus;
        else if (af === 'trigger' || af === 'drift') show = (trigger === 'trigger' || trigger === 'followup' || isDrift);
      }

      item.style.display = show ? '' : 'none';
      if (show) visibleCount++;
    });

    this._updateEmptyState(visibleCount);
    this._syncAlertCount(visibleCount);
  },

  _timeAgo(epochTs) {
    if (!epochTs) return '';
    const sec = Math.max(1, Math.floor(Date.now() / 1000 - epochTs));
    if (sec < 60) return `${sec}s ago`;
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min}m ago`;
    const hrs = Math.floor(min / 60);
    if (hrs < 24) return `${hrs}h ago`;
    const days = Math.floor(hrs / 24);
    return `${days}d ago`;
  },

  openAlertModal(alert) {
    if (!alert) return;
    this.activeAlert = alert;

    const sev = (alert.severity || 'LOW').toLowerCase();
    const safety = (alert.safety || '').toLowerCase();
    const ts = alert.ts ? new Date(alert.ts * 1000).toLocaleTimeString() : '—';
    const fullDate = alert.ts ? new Date(alert.ts * 1000).toLocaleDateString() : '';
    const timeAgo = alert.ts ? this._timeAgo(alert.ts) : '';
    const sevCls = { low: 'green', medium: 'amber', high: 'red' }[sev] || 'muted';
    const safeCls = { danger: 'red', warning: 'amber', ok: 'green' }[safety] || 'muted';

    // Header info
    document.getElementById('alert-modal-cam').textContent = alert.cam || 'System Alert';
    document.getElementById('alert-modal-ts').textContent = `${fullDate} ${ts} • ${timeAgo}`;

    // Systematic Event ID Badge in Modal Header
    const eventIdEl = document.getElementById('alert-modal-event-id');
    if (eventIdEl) {
      eventIdEl.textContent = alert.id || 'EVENT';
      eventIdEl.title = `Systematic Event ID: ${alert.id || '—'}`;
    }

    const isFollowup = alert.trigger_mode === 'FOLLOWUP' || alert.is_followup;
    const isIncident = Boolean(alert.is_incident || alert.trigger_mode === 'TRIGGER') && !isFollowup;
    const typeBadge = document.getElementById('alert-modal-badge-type');
    if (typeBadge) {
      if (isFollowup) {
        typeBadge.textContent = '🔄 FOLLOW-UP (+10s)';
        typeBadge.className = 'badge trigger-tag-followup';
        typeBadge.title = '10-Second Post-Incident Temporal Follow-Up';
      } else if (isIncident) {
        typeBadge.textContent = '⚡ TRIGGER';
        typeBadge.className = 'badge badge-amber';
        typeBadge.title = 'Incident triggered by DINOv2 scene drift';
      } else {
        typeBadge.textContent = '⏱️ PERIODIC';
        typeBadge.className = 'badge badge-neutral';
        typeBadge.title = 'Scheduled periodic surveillance check';
      }
    }

    const sevBadge = document.getElementById('alert-modal-badge-sev');
    if (sevBadge) {
      sevBadge.textContent = `SEV: ${sev.toUpperCase()}`;
      sevBadge.className = `badge badge-${sevCls}`;
    }

    // Quick Pair Navigation Banner (Trigger <-> Follow-Up)
    this._renderPairBanner(alert);

    // Observation of THIS particular alert (clean scene analysis, fallback if legacy jargon)
    let obsText = alert.observation || 'No observation recorded for this alert.';
    if (obsText.startsWith('⚡ DINOv2 scene drift')) {
      const camRes = this.cameras[alert.cam]?.results?.[0];
      if (camRes?.observation) {
        obsText = camRes.observation;
      } else {
        obsText = `Scene movement and visual activity detected on ${alert.cam || 'camera feed'}.`;
      }
    }
    document.getElementById('alert-modal-obs').textContent = obsText;

    // Badges of THIS particular alert
    const badges = document.getElementById('alert-modal-badges');
    if (badges) {
      const modeBadge = isFollowup
        ? `<span class="badge trigger-tag-followup">🔄 FOLLOW-UP (+10s)</span>`
        : `<span class="badge badge-${isIncident ? 'amber' : 'neutral'}">${isIncident ? '⚡ TRIGGER' : '⏱️ PERIODIC'}</span>`;
      badges.innerHTML = [
        modeBadge,
        alert.id ? `<span class="badge badge-mono">${this._esc(alert.id)}</span>` : '',
        `<span class="badge badge-${sevCls}">⚠ ${sev.toUpperCase()}</span>`,
        alert.safety ? `<span class="badge badge-${safeCls}">🛡 ${this._esc(alert.safety)}</span>` : '',
        alert.activity && alert.activity !== 'UNKNOWN' && alert.activity !== 'SCENE_SHIFT' ? `<span class="badge badge-muted">⚡ ${this._esc(alert.activity)}</span>` : '',
        alert.workers && alert.workers !== '0' && alert.workers !== '—' ? `<span class="badge badge-neutral">👷 ${this._esc(alert.workers)} workers</span>` : '',
      ].filter(Boolean).join(' ');
    }

    // Metadata of THIS particular alert
    const meta = document.getElementById('alert-modal-meta');
    if (meta) {
      let modeDesc = '⏱️ Scheduled Periodic Inspection';
      if (isFollowup) modeDesc = `🔄 10-Second Post-Incident Follow-Up ${alert.parent_id ? `(Parent: ${alert.parent_id})` : ''}`;
      else if (isIncident) modeDesc = `⚡ DINOv2 Incident Trigger ${alert.drift ? `(Drift: ${Number(alert.drift).toFixed(4)})` : ''}`;

      const rows = [
        ['Event ID', alert.id || '—'],
        ['Incident Group', alert.incident_id || null],
        ['Trigger Mode', modeDesc],
        ['Camera Feed', alert.cam],
        ['Detected At', alert.ts ? new Date(alert.ts * 1000).toLocaleString() : '—'],
        ['Workers Present', alert.workers && alert.workers !== '0' && alert.workers !== '—' ? alert.workers : null],
        ['Machinery', alert.machinery && alert.machinery !== 'None' ? alert.machinery : null],
        ['Qwen Model', alert.model || 'Qwen/Qwen3.5-9B'],
        ['Evolution', alert.evolution && alert.evolution !== 'None' ? alert.evolution : null],
        ['Classification Reasoning', alert.reasoning && alert.reasoning !== 'None' ? alert.reasoning : null],
        ['🚨 Priority Flags (Checklist A)', alert.priority_flags && alert.priority_flags !== '[]' && alert.priority_flags !== '' ? alert.priority_flags : null],
        ['✅ Routine Flags (Checklist B)',  alert.routine_flags  && alert.routine_flags  !== '[]' && alert.routine_flags  !== '' ? alert.routine_flags  : null],
      ].filter(([, v]) => v != null);
      meta.innerHTML = rows.map(([k, v]) => `<div><strong>${k}:</strong> ${this._esc(String(v))}</div>`).join('');
    }

    // Diagnostic bar for THIS particular alert
    this._setText('alert-stat-drift', alert.drift != null ? Number(alert.drift).toFixed(4) : '—');
    this._setText('alert-stat-latency', alert.latency != null ? `${Number(alert.latency).toFixed(2)}s` : '—');
    this._setText('alert-stat-e2e', alert.e2e_latency != null ? `${Number(alert.e2e_latency).toFixed(2)}s` : '--');
    this._setText('alert-stat-safety', alert.safety || (alert.is_drift ? 'WARNING' : '—'));

    // Primary Image for THIS particular alert (full native resolution)
    const img = document.getElementById('alert-modal-img');
    const noThumb = document.getElementById('alert-modal-no-thumb');
    const indicator = document.getElementById('alert-modal-indicator');
    const frameWrap = document.getElementById('alert-modal-frame-wrap');
    if (frameWrap) {
      frameWrap.classList.remove('is-zoomed');
      const zoomBadge = document.getElementById('alert-modal-zoom-badge');
      if (zoomBadge) zoomBadge.textContent = '🔍 CLICK TO ZOOM (2x)';
    }
    if (indicator) {
      indicator.innerHTML = `📸 CAPTURED AT INCIDENT (${alert.cam || 'Camera'})`;
    }

    const primaryThumb = alert.thumbnail_b64 || (alert.thumbnails_b64 && alert.thumbnails_b64[alert.thumbnails_b64.length - 1]);
    if (primaryThumb) {
      img.src = `data:image/jpeg;base64,${primaryThumb}`;
      img.style.display = 'block';
      if (noThumb) noThumb.style.display = 'none';
    } else {
      img.style.display = 'none';
      if (noThumb) noThumb.style.display = 'flex';
    }

    // Set up click-to-zoom on the alert frame wrap
    if (frameWrap && !frameWrap._zoomWired) {
      frameWrap._zoomWired = true;
      frameWrap.addEventListener('click', (e) => {
        if (e.target.closest('.stream-live-indicator') || e.target.closest('button')) return;
        frameWrap.classList.toggle('is-zoomed');
        const isZoomed = frameWrap.classList.contains('is-zoomed');
        const zoomBadge = document.getElementById('alert-modal-zoom-badge');
        if (zoomBadge) {
          zoomBadge.textContent = isZoomed ? '🔍 2x ZOOM (Click to reset)' : '🔍 CLICK TO ZOOM (2x)';
        }
      });
    }

    // Multi-frame Sequence for THIS particular alert (if available)
    const framesWrap = document.getElementById('alert-modal-frames-wrap');
    const framesStrip = document.getElementById('alert-modal-frames-strip');
    if (framesWrap && framesStrip) {
      if (alert.thumbnails_b64 && alert.thumbnails_b64.length > 1) {
        framesWrap.style.display = 'block';
        framesStrip.innerHTML = '';
        const count = alert.thumbnails_b64.length;
        const defaultLabels = isFollowup
          ? ['t +2.5s', 't +5.0s', 't +7.5s', 't +10.0s (Outcome)']
          : ['t -5.0s (Pre-incident)', 't -2.0s (Onset)', 't 0.0s (Trigger)', 't +2.5s (After)', 't +5.0s (Latest)'];
        const labels = (alert.labels && alert.labels.length === count) ? alert.labels : defaultLabels;

        alert.thumbnails_b64.forEach((b64, idx) => {
          const isLatest = idx === count - 1;
          const thumbWrap = document.createElement('div');
          thumbWrap.className = `temporal-strip-thumb-wrap ${isLatest ? 'active' : ''}`;
          const labelText = labels[idx] || defaultLabels[idx] || `Frame ${idx + 1}`;
          thumbWrap.title = `${labelText} — Click to inspect`;
          thumbWrap.innerHTML = `
            <img src="data:image/jpeg;base64,${b64}" class="temporal-strip-thumb" alt="${labelText}">
            <span class="temporal-strip-label">${labelText}</span>
          `;
          thumbWrap.addEventListener('click', (e) => {
            e.stopPropagation();
            img.src = `data:image/jpeg;base64,${b64}`;
            framesStrip.querySelectorAll('.temporal-strip-thumb-wrap').forEach(w => w.classList.remove('active'));
            thumbWrap.classList.add('active');
            if (indicator) {
              indicator.innerHTML = `📸 INCIDENT FRAME #${idx + 1} • ${labelText}`;
            }
          });
          framesStrip.appendChild(thumbWrap);
        });
      } else {
        framesWrap.style.display = 'none';
      }
    }

    // Video Clip for THIS alert (if available)
    const videoWrap = document.getElementById('alert-modal-video-wrap');
    const videoEl = document.getElementById('alert-modal-video');
    if (videoWrap && videoEl) {
      if (alert.clip_path) {
        videoWrap.style.display = 'block';
        videoEl.src = alert.clip_path;
        videoEl.load();
        videoEl.play().catch(() => {});
      } else {
        videoWrap.style.display = 'none';
        videoEl.pause();
        videoEl.src = '';
      }
    }

    // Render RELATED ALERTS for this camera
    this._renderRelatedAlerts(alert);

    // Wire up "Switch to Live Feed" button
    const jumpBtn = document.getElementById('btn-alert-jump-live');
    if (jumpBtn) {
      jumpBtn.onclick = () => {
        this.closeAlertModal();
        if (alert.cam) this._openCamModal(alert.cam, null);
      };
    }

    document.getElementById('alert-modal-backdrop').hidden = false;
    document.getElementById('alert-modal').hidden = false;

    // If multi-frame sequence isn't loaded (e.g. from compact WebSocket summary), fetch full detail
    if (alert.id && (!alert.thumbnails_b64 || alert.thumbnails_b64.length <= 1)) {
      fetch(`/api/alerts/${encodeURIComponent(alert.id)}`)
        .then(r => r.ok ? r.json() : null)
        .then(full => {
          if (full && full.thumbnails_b64 && full.thumbnails_b64.length > 0) {
            alert.thumbnails_b64 = full.thumbnails_b64;
            if (full.thumbnail_b64) alert.thumbnail_b64 = full.thumbnail_b64;
            if (this.activeAlert && this.activeAlert.id === alert.id) {
              this.openAlertModal(alert);
            }
          }
        })
        .catch(err => console.warn('Failed to load full alert details:', err));
    }
  },

  _renderPairBanner(alert) {
    const banner = document.getElementById('alert-modal-pair-banner');
    if (!banner) return;

    const isFollowup = alert.trigger_mode === 'FOLLOWUP' || alert.is_followup;
    const isTrigger = alert.trigger_mode === 'TRIGGER' || (alert.is_incident && !isFollowup);

    if (isFollowup && alert.parent_id) {
      const parent = this.alerts.find(a => a.id === alert.parent_id);
      banner.style.display = 'block';
      banner.innerHTML = `
        <div class="alert-pair-nav-inner from-followup">
          <div class="pair-label">
            <span>⚡ Linked Trigger Event:</span>
            <span class="badge badge-mono">${this._esc(alert.parent_id)}</span>
          </div>
          <button type="button" class="btn-pair-jump btn-amber" id="btn-pair-jump-parent">
            ← View Initial Trigger
          </button>
        </div>
      `;
      const btn = document.getElementById('btn-pair-jump-parent');
      if (btn) {
        btn.onclick = () => {
          if (parent) {
            this.openAlertModal(parent);
          } else {
            this._showToast('Initial trigger event not found in current feed memory.', 'info');
          }
        };
      }
    } else if (isTrigger) {
      const followup = alert.followup_id
        ? this.alerts.find(a => a.id === alert.followup_id)
        : this.alerts.find(a => a.parent_id === alert.id || (alert.incident_id && a.incident_id === alert.incident_id && (a.is_followup || a.trigger_mode === 'FOLLOWUP')));

      if (followup) {
        banner.style.display = 'block';
        banner.innerHTML = `
          <div class="alert-pair-nav-inner">
            <div class="pair-label">
              <span>🔄 10s Follow-Up Outcome Available:</span>
              <span class="badge badge-mono">${this._esc(followup.id)}</span>
            </div>
            <button type="button" class="btn-pair-jump btn-cyan" id="btn-pair-jump-followup">
              View 10s Follow-Up →
            </button>
          </div>
        `;
        const btn = document.getElementById('btn-pair-jump-followup');
        if (btn) {
          btn.onclick = () => {
            this.openAlertModal(followup);
          };
        }
      } else {
        const ageSec = alert.ts ? (Date.now() / 1000 - alert.ts) : 999;
        if (ageSec < 25) {
          banner.style.display = 'block';
          banner.innerHTML = `
            <div class="alert-pair-nav-inner pending">
              <div class="pair-label">
                <span class="pulse-dot"></span>
                <span>🔄 10-Second Follow-Up scheduled & capturing temporal outcome...</span>
              </div>
            </div>
          `;
        } else {
          banner.style.display = 'none';
        }
      }
    } else {
      banner.style.display = 'none';
    }
  },

  _renderRelatedAlerts(currentAlert) {
    const listEl = document.getElementById('alert-related-list');
    const countBadge = document.getElementById('alert-related-count');
    if (!listEl) return;

    const related = this.alerts.filter(a =>
      a.cam === currentAlert.cam &&
      !a.is_drift &&
      !String(a.observation || '').startsWith('⚡ DINOv2') &&
      (a.id ? a.id !== currentAlert.id : (a.ts !== currentAlert.ts || a.observation !== currentAlert.observation))
    );

    if (countBadge) {
      countBadge.textContent = `${related.length} Related`;
    }

    if (related.length === 0) {
      listEl.innerHTML = `<div class="alert-related-empty">No other recorded alerts on ${this._esc(currentAlert.cam || 'this camera')}.</div>`;
      return;
    }

    listEl.innerHTML = '';
    for (const r of related) {
      const item = document.createElement('div');
      item.className = 'alert-related-item';
      const sev = (r.severity || 'LOW').toLowerCase();
      const rSevCls = { low: 'green', medium: 'amber', high: 'red' }[sev] || 'muted';
      const rTs = r.ts ? new Date(r.ts * 1000).toLocaleTimeString() : '—';
      const rIsFollowup = r.trigger_mode === 'FOLLOWUP' || r.is_followup;
      const rIsIncident = Boolean(r.is_incident || r.trigger_mode === 'TRIGGER') && !rIsFollowup;
      let tag = '⏱️ PERIODIC';
      let tagCls = 'neutral';
      if (rIsFollowup) {
        tag = '🔄 FOLLOW-UP (+10s)';
        tagCls = 'cyan';
      } else if (rIsIncident) {
        tag = '⚡ TRIGGER';
        tagCls = 'amber';
      }

      item.innerHTML = `
        ${r.thumbnail_b64 ? `<img src="data:image/jpeg;base64,${r.thumbnail_b64}" class="alert-related-thumb" alt="">` : ''}
        <div class="alert-related-info">
          <div class="alert-related-row">
            <span class="badge badge-${tagCls} badge-sm">${tag}</span>
            <span class="badge badge-${rSevCls} badge-sm">${sev.toUpperCase()}</span>
            <span class="alert-related-ts">${rTs}</span>
          </div>
          <span class="alert-related-obs" title="${this._esc(r.observation || '')}">${this._esc(r.observation || '—')}</span>
        </div>
      `;
      item.addEventListener('click', (e) => {
        e.stopPropagation();
        this.openAlertModal(r);
      });
      listEl.appendChild(item);
    }
  },

  closeAlertModal() {
    document.getElementById('alert-modal-backdrop').hidden = true;
    document.getElementById('alert-modal').hidden = true;
    const videoEl = document.getElementById('alert-modal-video');
    if (videoEl) {
      videoEl.pause();
      videoEl.src = '';
    }
    this.activeAlert = null;
  },

  _syncAlertCount(count) {
    const badge = document.getElementById('alert-count');
    if (!badge) return;
    const af = this.activeAlertFilter || 'medium';
    const vis = count !== undefined ? count : (
      this.alerts.filter(a => this._matchesAlertFilter(a, af)).length
    );
    badge.textContent = vis;
    badge.title = `${vis} visible alert(s) under "${af.toUpperCase()}" filter (${this.alerts.length} total in session)`;
    if (vis === 0) {
      badge.style.background = 'var(--bg-card-hover)';
      badge.style.color = 'var(--text-3)';
      badge.style.border = '1px solid var(--border)';
    } else if (af === 'high') {
      badge.style.background = 'var(--red)';
      badge.style.color = '#fff';
      badge.style.border = 'none';
    } else if (af === 'medium') {
      badge.style.background = 'var(--amber)';
      badge.style.color = '#000';
      badge.style.border = 'none';
    } else if (af === 'trigger') {
      badge.style.background = 'var(--cyan)';
      badge.style.color = '#000';
      badge.style.border = 'none';
    } else {
      badge.style.background = 'var(--accent)';
      badge.style.color = '#fff';
      badge.style.border = 'none';
    }
  },

  // ════════════════════════════════════════════════════════════
  //  Metrics
  // ════════════════════════════════════════════════════════════
  _applyMetrics(m) {
    this.metrics = m;
    this._setText('metric-aps',   m.analyses_per_sec != null ? m.analyses_per_sec.toFixed(1) : '—');
    this._setText('metric-p95',   m.p95_latency  != null ? `${m.p95_latency}s` : '—');
    this._setText('metric-conc',  m.concurrency  ?? '—');
    this._setText('metric-queue', m.queue_depth  ?? '0');

    // System tab
    this._setText('sys-workers', m.concurrency  ?? '—');
    this._setText('sys-total',   m.total_analyses ?? '—');
    this._setText('sys-p50',     m.p50_latency != null ? `${m.p50_latency}s` : '—');
    this._setText('sys-p95',     m.p95_latency != null ? `${m.p95_latency}s` : '—');
    this._setText('sys-aps',     m.analyses_per_sec != null ? `${m.analyses_per_sec.toFixed(1)}/s` : '—');

    if (m.vlm_shards) {
      this._updateVlmShardsUI({ shards: m.vlm_shards, is_mig: m.is_mig, mode: m.vlm_mode });
    }
  },

  _updateVlmShardsUI(data) {
    if (!data) return;
    const shards = Array.isArray(data) ? data : (data.shards || []);
    if (!shards.length) return;

    let isMig = false;
    if (typeof data.is_mig === 'boolean') {
      isMig = data.is_mig;
    } else if (typeof data.mode === 'string') {
      isMig = data.mode.toLowerCase() === 'mig';
    } else {
      isMig = shards.some(s => s.is_mig || (s.mig_uuid && s.mig_uuid.length > 0));
    }

    const modeLabel = document.getElementById('vlm-mode-label');
    if (modeLabel) {
      modeLabel.textContent = isMig ? 'MIG' : 'SHARED';
      modeLabel.title = isMig ? 'Multi-Instance GPU Partitioning Active' : 'Shared GPU Shards (Non-MIG)';
    }

    const pillDot = document.getElementById('vlm-pill-dot');
    if (pillDot) {
      const allHealthy = shards.every(s => s.healthy);
      const anyHealthy = shards.some(s => s.healthy);
      pillDot.className = 'vlm-pill-dot ' + (allHealthy ? '' : (anyHealthy ? 'dot-warming' : 'dot-offline'));
    }

    const container = document.getElementById('vlm-shards-list');
    if (container) {
      container.innerHTML = shards.map((s, idx) => {
        const inflight = (s.inflight !== undefined) ? s.inflight : (s.in_flight !== undefined ? s.in_flight : 0);
        const maxC = s.max_concurrent || 4;
        const port = s.port || (s.url ? s.url.split(':').pop() : idx);
        const queued = s.queued || 0;
        const isHealthy = Boolean(s.healthy);

        let badgeClass = 'badge-mono';
        let labelContent = '';
        if (!isHealthy) {
          badgeClass = 'badge-amber';
          labelContent = `${port}: ⏳ Warming`;
        } else if (inflight > 0) {
          badgeClass = 'badge-amber';
          const qText = queued > 0 ? ` +${queued}q` : '';
          labelContent = `⚡ ${port}: [${inflight}/${maxC}${qText}]`;
        } else {
          badgeClass = 'badge-green';
          const qText = queued > 0 ? ` +${queued}q` : '';
          labelContent = `✓ ${port}: [${inflight}/${maxC}${qText}]`;
        }

        const qText = queued > 0 ? ` +${queued}q` : '';
        const latText = s.avg_latency_ms ? ` (${s.avg_latency_ms}ms)` : '';
        const modelText = s.model ? ` | Model: ${s.model}` : '';
        const statusTitle = isHealthy ? `Online | In-flight: ${inflight}/${maxC}${qText}${latText}${modelText}` : 'Warming Up / Loading Weights into VRAM';
        return `<span id="shard-${idx}-gauge" class="badge ${badgeClass}" style="padding: 1px 6px; font-size: 0.68rem; transition: background 0.2s ease;" title="${this._esc(s.url)} | ${statusTitle} | Weight: ${s.weight ?? 1}">${labelContent}</span>`;
      }).join('');
    }

    // Also live-refresh inspector if currently open
    const modal = document.getElementById('modal-vlm-inspector');
    if (modal && modal.style.display !== 'none' && data.shards) {
      this._renderVlmInspector(data);
    }
  },

  _openVlmInspector() {
    const modal = document.getElementById('modal-vlm-inspector');
    if (!modal) return;
    modal.style.display = 'flex';
    this._fetchVlmContainers();
    if (this._vlmPollTimer) clearInterval(this._vlmPollTimer);
    this._vlmPollTimer = setInterval(() => {
      if (modal.style.display !== 'none') {
        this._fetchVlmContainers();
      } else {
        clearInterval(this._vlmPollTimer);
        this._vlmPollTimer = null;
      }
    }, 2000);
  },

  _closeVlmInspector() {
    const modal = document.getElementById('modal-vlm-inspector');
    if (modal) modal.style.display = 'none';
    if (this._vlmPollTimer) {
      clearInterval(this._vlmPollTimer);
      this._vlmPollTimer = null;
    }
  },

  async _fetchVlmContainers() {
    try {
      const res = await fetch('/api/vlm/containers');
      if (res.ok) {
        const data = await res.json();
        this._renderVlmInspector(data);
      }
    } catch (e) {
      console.warn('Error fetching VLM container telemetry:', e);
    }
  },

  async _probeVlmShards() {
    const btn = document.getElementById('btn-vlm-probe-now');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '⏳ Probing...';
    }
    try {
      const res = await this._authFetch('/api/vlm/probe', { method: 'POST' });
      if (res.ok) {
        const data = await res.json();
        this._showToast('⚡ Live vLLM shard latency probe complete', 'ok');
        this._fetchVlmContainers();
      } else {
        this._showToast('Failed to probe vLLM shards', 'err');
      }
    } catch (e) {
      this._showToast(`Probe error: ${e.message}`, 'err');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = '🔄 Live Probe';
      }
    }
  },

  _renderVlmInspector(data) {
    if (!data) return;
    const shards = data.shards || [];
    const isMig = Boolean(data.is_mig);

    // Summary banner
    const elMode = document.getElementById('vlm-sum-mode');
    const elCompleted = document.getElementById('vlm-sum-completed');
    const elErrors = document.getElementById('vlm-sum-errors');
    const elModel = document.getElementById('vlm-sum-model');

    if (elMode) elMode.textContent = isMig ? 'MIG Partitioned (A100)' : 'Shared GPU Shards';
    if (elCompleted) elCompleted.textContent = (data.total_inferences ?? shards.reduce((acc, s) => acc + (s.completed || 0), 0)).toLocaleString();
    if (elErrors) elErrors.textContent = (data.total_errors ?? shards.reduce((acc, s) => acc + (s.errors || 0), 0)).toLocaleString();
    if (elModel && shards.length > 0) elModel.textContent = shards[0].model || 'Qwen/Qwen3.5-9B';

    // Render shard cards
    const cardsWrap = document.getElementById('vlm-shards-cards');
    if (cardsWrap) {
      cardsWrap.innerHTML = shards.map((s, idx) => {
        const isHealthy = Boolean(s.healthy);
        const inflight = s.in_flight ?? s.inflight ?? 0;
        const maxC = s.max_concurrent || 4;
        const queued = s.queued || 0;
        const port = s.port || (s.url ? s.url.split(':').pop() : idx);
        const cName = s.container_name || `rapidalert_vllm_${port === '8000' ? 0 : 1}`;
        const dInfo = s.container || {};
        const dStatus = dInfo.status || (isHealthy ? 'Up (Running)' : 'Warming Up / Offline');
        const smCount = s.sm_count ? `${s.sm_count} SMs` : (s.mig_profile ? `${s.mig_profile}` : 'Shared');
        const gpuMem = s.gpu_utilization ? `${Math.round(s.gpu_utilization * 100)}% VRAM` : '—';
        const loadScore = s.load_score !== undefined ? s.load_score.toFixed(2) : ((inflight * 2) + queued).toFixed(2);
        const loadPercent = Math.min(100, Math.max(8, Math.round(((inflight + (queued * 0.5)) / maxC) * 100)));

        const activeJobs = s.active_jobs || [];

        // Concurrency slots HTML
        const slotsHtml = Array.from({ length: maxC }).map((_, slotIdx) => {
          const job = activeJobs[slotIdx];
          if (job) {
            return `
              <div class="vlm-slot-box slot-busy" title="Active inference for ${this._esc(job.cam)} (${job.elapsed_s}s elapsed)">
                <span class="vlm-slot-dot"></span>
                <span>⚡ ${this._esc(job.cam)}</span>
              </div>
            `;
          } else if (slotIdx < inflight) {
            return `
              <div class="vlm-slot-box slot-busy" title="Inference active in slot #${slotIdx + 1}">
                <span class="vlm-slot-dot"></span>
                <span>⚡ Slot #${slotIdx + 1}</span>
              </div>
            `;
          } else {
            return `
              <div class="vlm-slot-box slot-idle" title="Slot #${slotIdx + 1} is idle and ready for requests">
                <span class="vlm-slot-dot"></span>
                <span>⚪ Idle</span>
              </div>
            `;
          }
        }).join('');

        const cardCls = isHealthy ? 'shard-healthy' : 'shard-warning';
        const statusBadge = isHealthy
          ? `<span class="badge badge-green">🟢 Online</span>`
          : `<span class="badge badge-amber">⏳ Warming Up</span>`;

        return `
          <div class="vlm-shard-card ${cardCls}">
            <div class="vlm-shard-header">
              <div class="vlm-shard-title-wrap">
                <span class="vlm-shard-title">Shard ${idx}: Port ${port}</span>
                ${statusBadge}
              </div>
              <span class="vlm-shard-url">${this._esc(s.url)}</span>
            </div>

            <!-- Concurrency Slots -->
            <div class="vlm-slots-section">
              <div class="vlm-slots-header">
                <span>Concurrency Execution Slots (${inflight}/${maxC} Active)</span>
                <span>${queued > 0 ? `+${queued} Queued` : 'Queue Empty'}</span>
              </div>
              <div class="vlm-slots-list">
                ${slotsHtml}
              </div>
            </div>

            <!-- Dynamic Load Meter -->
            <div class="vlm-meter-wrap">
              <div class="vlm-meter-header">
                <span>Weighted Load Score: <strong>${loadScore}</strong></span>
                <span>Weight: ${s.weight ?? 1}x</span>
              </div>
              <div class="vlm-meter-bar">
                <div class="vlm-meter-fill ${loadPercent > 80 ? 'meter-warn' : ''}" style="width: ${loadPercent}%;"></div>
              </div>
            </div>

            <!-- Telemetry Metrics Grid -->
            <div class="vlm-metrics-mini">
              <div class="vlm-m-item">
                <span class="vlm-m-label">Hardware Partition</span>
                <span class="vlm-m-val">${smCount} (${gpuMem})</span>
              </div>
              <div class="vlm-m-item">
                <span class="vlm-m-label">Avg / P95 Latency</span>
                <span class="vlm-m-val">${s.avg_latency_ms ? s.avg_latency_ms + 'ms' : '—'} / ${s.p95_latency_ms ? s.p95_latency_ms + 'ms' : '—'}</span>
              </div>
              <div class="vlm-m-item">
                <span class="vlm-m-label">Completed / Errs</span>
                <span class="vlm-m-val" style="color: ${s.errors > 0 ? '#ef4444' : 'var(--text)'};">${(s.completed || 0).toLocaleString()} / ${(s.errors || 0).toLocaleString()}</span>
              </div>
            </div>
          </div>
        `;
      }).join('');
    }

    // Render Docker table
    const dockerTbody = document.getElementById('vlm-docker-tbody');
    if (dockerTbody) {
      dockerTbody.innerHTML = shards.map((s, idx) => {
        const port = s.port || (s.url ? s.url.split(':').pop() : idx);
        const cName = s.container_name || `rapidalert_vllm_${port === '8000' ? 0 : 1}`;
        const dInfo = s.container || {};
        const dStatus = dInfo.status || (s.healthy ? 'Up (Running)' : 'Warming up');
        const isUp = dStatus.toLowerCase().startsWith('up');
        const smInfo = s.sm_count ? `${s.sm_count} SMs (MIG ${s.mig_profile || 'slice'})` : 'Shared Full GPU';
        const modelImg = dInfo.image || 'vllm/vllm-openai:latest';

        return `
          <tr>
            <td style="font-weight: 600;">🐳 ${this._esc(cName)}</td>
            <td>
              <span class="badge ${isUp ? 'badge-green' : 'badge-amber'}" style="font-size: 0.68rem;">
                ${this._esc(dStatus)}
              </span>
            </td>
            <td>${port} (HTTP)</td>
            <td>${smInfo}</td>
            <td style="color: var(--text-muted); font-size: 0.7rem;">${this._esc(modelImg)}</td>
          </tr>
        `;
      }).join('');
    }
  },

  // ════════════════════════════════════════════════════════════
  //  Prompts
  // ════════════════════════════════════════════════════════════
  _applyPrompts(p) {
    this.prompts = p;
    const masterSceneTA = document.getElementById('master-scene-context-ta');
    const masterTA = document.getElementById('master-prompt-ta');
    const followupTA = document.getElementById('followup-prompt-ta');
    if (masterSceneTA && masterSceneTA !== document.activeElement) masterSceneTA.value = p.master_scene_context || '';
    if (masterTA && masterTA !== document.activeElement) masterTA.value = p.master || '';
    if (followupTA && followupTA !== document.activeElement) followupTA.value = p.followup || '';
    this._updatePromptUnsavedIndicators();
  },

  _updatePromptUnsavedIndicators() {
    const masterTA = document.getElementById('master-prompt-ta');
    const followupTA = document.getElementById('followup-prompt-ta');
    const masterBadge = document.getElementById('master-unsaved-badge');
    const followupBadge = document.getElementById('followup-unsaved-badge');
    
    if (masterTA && masterBadge) {
      masterBadge.style.display = (masterTA.value !== (this.prompts.master || '')) ? 'inline-block' : 'none';
    }
    if (followupTA && followupBadge) {
      followupBadge.style.display = (followupTA.value !== (this.prompts.followup || '')) ? 'inline-block' : 'none';
    }
  },

  // ════════════════════════════════════════════════════════════
  //  Camera Theater Modal & Prompt Controls
  // ════════════════════════════════════════════════════════════
  _openCamModal(name, selectedEventIdx = null) {
    const cam = this.cameras[name];
    if (!cam) return;

    this.activeCamModal = name;
    this.modalViewMode = (selectedEventIdx !== null) ? 'event' : 'live';
    this.selectedEventIdx = selectedEventIdx;

    const modal = document.getElementById('cam-modal');
    const backdrop = document.getElementById('modal-backdrop');
    if (!modal || !backdrop) return;

    try {
      const nameEl = document.getElementById('modal-cam-name');
      if (nameEl) nameEl.textContent = name;
      this._updateModalFrameView(name);
      this._updateModalLiveContent(name);

      // Populate Normal Context textareas (day / night) & Incident Rules
      const camCfgCtx = cam.config || {};
      const ctx = document.getElementById('modal-cam-ctx');
      const nightToggle = document.getElementById('modal-cam-night-enabled');
      const ctxNight = document.getElementById('modal-cam-ctx-night');
      const inpSevere = document.getElementById('modal-cam-severe');
      const inpLow = document.getElementById('modal-cam-low');

      if (ctx) ctx.value = camCfgCtx.normal_context || '';
      if (nightToggle) {
        nightToggle.checked = !!camCfgCtx.night_context_enabled;
        ctxNight.style.display = nightToggle.checked ? 'block' : 'none';
      }
      if (ctxNight) ctxNight.value = camCfgCtx.night_context || '';

      const formatRuleText = (val) => {
        if (!val) return '';
        if (Array.isArray(val)) return val.join('\n');
        return String(val);
      };

      if (inpSevere) inpSevere.value = formatRuleText(camCfgCtx.severe_incidents);
      if (inpLow) inpLow.value = formatRuleText(camCfgCtx.low_incidents);

      // Populate Quick Tune Fields
      const camCfg = cam.config || {};
      const inpMajor = document.getElementById('modal-cam-major-thresh');
      const inpMinor = document.getElementById('modal-cam-minor-thresh');
      const inpHb = document.getElementById('modal-cam-hb');

      const sysMajor = this.systemConfig?.dino_major_threshold || 0.060;
      const sysMinor = this.systemConfig?.dino_minor_threshold || 0.030;

      if (inpMajor) inpMajor.value = camCfg.major_threshold !== undefined ? camCfg.major_threshold : (camCfg.threshold !== undefined ? camCfg.threshold : sysMajor);
      if (inpMinor) inpMinor.value = camCfg.minor_threshold !== undefined ? camCfg.minor_threshold : (camCfg.threshold !== undefined ? Math.max(0.010, camCfg.threshold * 0.5) : sysMinor);
      if (inpHb) inpHb.value = camCfg.heartbeat_sec !== undefined ? camCfg.heartbeat_sec : (this.systemConfig?.default_heartbeat_sec || 35);
      // Compliance is deliberate: no VLM call until the user presses Check compliance.
      this.modalAuditResult = null;
      this.modalAuditState = 'DIRTY';
      this._bindCamContextAuditListeners(name);
      const auditBadge = document.getElementById('modal-cam-audit-status-badge');
      const auditSummary = document.getElementById('modal-cam-audit-summary');
      const auditButton = document.querySelector('#btn-modal-save-context span');
      if (auditBadge) { auditBadge.textContent = '○ Not checked'; auditBadge.className = 'badge badge-muted'; }
      if (auditSummary) { auditSummary.textContent = 'Review the three fields, then press Check compliance. No AI request has been made.'; auditSummary.style.color = 'var(--text-2)'; }
      if (auditButton) auditButton.textContent = '🔍 Check compliance';;
    } catch (err) {
      console.error('Error populating cam modal:', err);
    }

    backdrop.hidden = false;
    backdrop.removeAttribute('hidden');
    backdrop.style.display = 'block';

    modal.hidden = false;
    modal.removeAttribute('hidden');
    modal.style.display = 'flex';
  },

  _bindCamContextAuditListeners(name) {
    const fields = ['modal-cam-severe', 'modal-cam-low', 'modal-cam-ctx', 'modal-cam-ctx-night', 'modal-cam-night-enabled'];
    fields.forEach(id => {
      const el = document.getElementById(id);
      if (!el) return;
      el.oninput = () => this._onCamContextFieldChanged(name);
      el.onchange = () => this._onCamContextFieldChanged(name);
    });
  },

  _onCamContextFieldChanged(name) {
    this.modalAuditState = 'DIRTY';
    const badge = document.getElementById('modal-cam-audit-status-badge');
    const summary = document.getElementById('modal-cam-audit-summary');
    if (badge) {
      badge.textContent = '● Unsaved Changes (Auditing...)';
      badge.className = 'badge badge-amber';
    }
    this.modalAuditResult = null;
    const actionButton = document.querySelector('#btn-modal-save-context span');
    if (actionButton) actionButton.textContent = '🔍 Check compliance';
    if (summary) summary.textContent = 'Changes detected. Press Check compliance to run one AI audit.';
  },

  async _runCamContextAudit(name, immediate = false) {
    if (!name || name !== this.activeCamModal) return { valid: true };
    const severeText = document.getElementById('modal-cam-severe')?.value || '';
    const lowText = document.getElementById('modal-cam-low')?.value || '';
    const ctx = document.getElementById('modal-cam-ctx')?.value || '';
    const nightEnabled = document.getElementById('modal-cam-night-enabled')?.checked || false;
    const ctxNight = document.getElementById('modal-cam-ctx-night')?.value || '';

    const badge = document.getElementById('modal-cam-audit-status-badge');
    const summary = document.getElementById('modal-cam-audit-summary');
    const conflictsEl = document.getElementById('modal-cam-audit-conflicts');
    const rawBox = document.getElementById('modal-cam-audit-raw-box');
    const rawEl = document.getElementById('modal-cam-audit-raw');

    this.modalAuditState = 'VALIDATING';
    if (badge) {
      badge.textContent = '⏳ AI Auditing Checklists...';
      badge.className = 'badge badge-blue';
    }

    try {
      const res = await this._authFetch('/api/cameras/validate-context', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: name,
          severe_text: severeText,
          low_text: lowText,
          normal_context: ctx,
          night_context: ctxNight,
          night_context_enabled: nightEnabled,
        }),
      });

      if (!res.ok) throw new Error('Validation request failed');
      const data = await res.json();
      this.modalAuditResult = data;
      if (rawEl) rawEl.textContent = data.raw_vlm_response || '(No raw VLM response; heuristic fallback was used.)';
      if (rawBox) rawBox.style.display = data.raw_vlm_response ? 'block' : 'none';

      if (data.valid) {
        this.modalAuditState = 'APPROVED';
        if (badge) {
          badge.textContent = '✓ Checklists Harmonized';
          badge.className = 'badge badge-green';
        }
        if (summary) {
          summary.textContent = data.summary || 'No overlapping or contradictory conditions detected across all 3 checklists.';
          summary.style.color = 'var(--text-2)';
        }
        if (conflictsEl) {
          conflictsEl.style.display = 'none';
          conflictsEl.innerHTML = '';
        }
      } else {
        this.modalAuditState = 'CONFLICT';
        if (badge) {
          badge.textContent = '🚨 Contradiction Detected';
          badge.className = 'badge badge-red';
        }
        if (summary) {
          summary.textContent = data.summary || 'Contradictions or overlaps detected between checklists.';
          summary.style.color = '#ef4444';
        }
        if (conflictsEl) {
          conflictsEl.style.display = 'flex';
          const items = (data.conflicts || []).map(c => `
            <div style="background: rgba(239, 68, 68, 0.12); border-left: 3px solid #ef4444; padding: 6px 10px; border-radius: 4px;">
              <strong style="color: #ef4444;">⚠️ [${this._esc(c.type || (Array.isArray(c.fields) ? c.fields.join(' ↔ ') : 'Logical contradiction'))}]:</strong>
              ${this._esc(c.reason || c.issue || '')}
              ${c.severe_item ? `<div style="margin-top: 3px;"><strong>Severe:</strong> ${this._esc(c.severe_item)}</div>` : ''}
              ${c.related_item ? `<div><strong>Related:</strong> ${this._esc(c.related_item)}</div>` : ''}
              ${c.suggestion ? `<div style="margin-top: 3px; color: var(--text); opacity: 0.9;">💡 <em>Recommendation:</em> ${this._esc(c.suggestion)}</div>` : ''}
            </div>
          `).join('');
          conflictsEl.innerHTML = items || `<div style="color: #ef4444;">Contradictions detected. Please review checklists before saving.</div>`;
        }
      }
      return data;
    } catch (err) {
      this.modalAuditState = 'ERROR';
      this.modalAuditResult = { valid: false, unavailable: true };
      if (badge) {
        badge.textContent = '⚠ Audit Unavailable';
        badge.className = 'badge badge-amber';
      }
      if (summary) {
        summary.textContent = 'The AI audit could not be completed. Saving is disabled until validation succeeds.';
        summary.style.color = '#f59e0b';
      }
      return { valid: false, unavailable: true };
    }
  },


  _updateModalFrameView(name) {
    const cam = this.cameras[name];
    if (!cam) return;

    const img = document.getElementById('modal-frame');
    const loading = document.getElementById('modal-frame-loading');
    const liveIndicator = document.getElementById('modal-live-indicator');
    const btnReturnLive = document.getElementById('btn-modal-return-live');
    const btnLive = document.getElementById('modal-btn-live');
    const btnEvents = document.getElementById('modal-btn-events');

    if (this.modalViewMode === 'event' && cam.eventPhotos && cam.eventPhotos.length > 0) {
      this._stopLiveVideo('modal');
      const idx = (this.selectedEventIdx != null && this.selectedEventIdx < cam.eventPhotos.length)
        ? this.selectedEventIdx
        : (cam.eventPhotos.length - 1);
      const b64 = cam.eventPhotos[idx];
      if (img) {
        img.src = `data:image/jpeg;base64,${b64}`;
        img.style.display = 'block';
      }
      if (loading) loading.style.display = 'none';
      if (liveIndicator) {
        liveIndicator.innerHTML = `📸 EVENT FRAME #${idx + 1} (t-${cam.eventPhotos.length - 1 - idx})`;
        liveIndicator.className = 'stream-live-indicator event-mode';
      }
      if (btnReturnLive) btnReturnLive.style.display = 'inline-flex';
      if (btnLive) btnLive.classList.remove('active');
      if (btnEvents) btnEvents.classList.add('active');
    } else {
      this.modalViewMode = 'live';
      this.selectedEventIdx = null;
      if (img) {
        const streamSrc = `/api/cameras/${encodeURIComponent(name)}/stream?width=1280&quality=80`;
        const useMjpeg = () => {
          if (this.activeCamModal !== name || this.modalViewMode !== 'live') return;
          img.src = streamSrc;
          img.style.display = 'block';
          if (loading) loading.style.display = 'none';
        };
        img.style.display = 'block';
        if (this._liveVideoAllowed(name)) {
          let video = document.getElementById('modal-frame-video');
          if (!video) {
            video = document.createElement('video');
            video.id = 'modal-frame-video';
            video.muted = true;
            video.autoplay = true;
            video.playsInline = true;
            video.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#000;display:none;z-index:1;';
            img.insertAdjacentElement('afterend', video);
          }
          // Until the first video frame arrives the <img> keeps showing WS thumbnails.
          if ((img.getAttribute('src') || '').includes('/stream')) img.removeAttribute('src');
          this._startLiveVideo('modal', name, video,
            () => { if (loading) loading.style.display = 'none'; },
            useMjpeg);
        } else {
          useMjpeg();
        }
      }
      if (liveIndicator) {
        liveIndicator.innerHTML = `<span class="live-pulse-dot"></span> LIVE RTSP`;
        liveIndicator.className = 'stream-live-indicator';
      }
      if (btnReturnLive) btnReturnLive.style.display = 'none';
      if (btnLive) btnLive.classList.add('active');
      if (btnEvents) btnEvents.classList.remove('active');
    }
  },

  _updateModalLiveContent(name) {
    const cam = this.cameras[name];
    if (!cam) return;

    const isEnabled = cam.config?.enabled !== false;
    const topResult = cam.results?.[0] || cam.result;
    const sev = (topResult?.severity || 'LOW').toUpperCase();
    const saf = (topResult?.safety || 'OK').toUpperCase();
    const act = (topResult?.activity || 'UNKNOWN').toUpperCase();

    // Badges in title row
    const statusBadge = document.getElementById('modal-cam-status');
    if (statusBadge) {
      if (!isEnabled) {
        statusBadge.textContent = 'OFFLINE';
        statusBadge.className = 'badge badge-muted';
      } else if (cam.is_incident) {
        statusBadge.textContent = '⚡ SCENE TRIGGER';
        statusBadge.className = 'badge badge-red';
      } else {
        statusBadge.textContent = 'LIVE STREAM';
        statusBadge.className = 'badge badge-green';
      }
    }

    const driftBadge = document.getElementById('modal-cam-drift-badge');
    if (driftBadge) {
      driftBadge.textContent = `Drift: ${cam.drift !== undefined ? Number(cam.drift).toFixed(4) : '0.000'}`;
    }

    const ts = cam.lastTs ? new Date(cam.lastTs * 1000).toLocaleTimeString() : '—';
    const tsEl = document.getElementById('modal-cam-ts');
    if (tsEl) tsEl.textContent = `Last analysis: ${ts}`;

    // Event Photos counter
    const countBadge = document.getElementById('modal-event-photos-count');
    if (countBadge) {
      countBadge.textContent = `${cam.eventPhotos?.length || 0}`;
    }

    // Temporal / Event Photos Strip
    const strip = document.getElementById('modal-temporal-strip');
    if (strip) {
      strip.innerHTML = '';
      if (cam.eventPhotos && cam.eventPhotos.length > 0) {
        const count = cam.eventPhotos.length;
        cam.eventPhotos.forEach((b64, idx) => {
          const isSelected = (this.modalViewMode === 'event' && this.selectedEventIdx === idx);
          const thumbWrap = document.createElement('div');
          thumbWrap.className = `temporal-strip-thumb-wrap ${isSelected ? 'active' : ''}`;
          thumbWrap.title = `Event Photo #${idx + 1} (t-${count - 1 - idx}) — Click to inspect`;
          thumbWrap.innerHTML = `
            <img src="data:image/jpeg;base64,${b64}" class="temporal-strip-thumb" alt="Event Frame ${idx + 1}">
            <span class="temporal-strip-label">Frame ${idx + 1} (t-${count - 1 - idx})</span>
          `;
          thumbWrap.addEventListener('click', () => {
            this.modalViewMode = 'event';
            this.selectedEventIdx = idx;
            this._updateModalFrameView(name);
            this._updateModalLiveContent(name);
          });
          strip.appendChild(thumbWrap);
        });
      } else {
        strip.innerHTML = `<div class="temporal-strip-empty">No trigger event photos captured for this feed yet.</div>`;
      }
    }

    // Diagnostic bar
    this._setText('modal-stat-drift', cam.drift !== undefined ? Number(cam.drift).toFixed(4) : '—');
    this._setText('modal-stat-latency', topResult?.latency != null ? `${Number(topResult.latency).toFixed(2)}s` : '—');
    this._setText('modal-stat-e2e', topResult?.e2e_latency != null ? `${Number(topResult.e2e_latency).toFixed(2)}s` : '--');
    const totTok = topResult?.total_tokens ?? topResult?.tokens;
    this._setText('modal-stat-tokens', totTok ? `${Number(totTok).toLocaleString()} tok` : '—');
    this._setText('modal-stat-safety', saf);

    // Scene understanding badges
    const sevBadge = document.getElementById('modal-scene-sev');
    if (sevBadge) {
      const sevCls = { LOW: 'green', MEDIUM: 'amber', HIGH: 'red' }[sev] || 'muted';
      sevBadge.textContent = `⚠ ${sev}`;
      sevBadge.className = `badge badge-${sevCls}`;
    }

    const badgesEl = document.getElementById('modal-badges');
    if (badgesEl) {
      const actCls = { ACTIVE: 'green', IDLE: 'amber', UNKNOWN: 'muted' }[act] || 'muted';
      const safCls = { OK: 'green', WARNING: 'amber', DANGER: 'red' }[saf] || 'muted';
      badgesEl.innerHTML = `
        <span class="badge badge-${actCls}">⚡ ${act}</span>
        <span class="badge badge-neutral">👷 ${this._esc(topResult?.workers || '0')} workers</span>
        <span class="badge badge-${safCls}">🛡 ${saf}</span>
      `;
    }

    // Observation
    const obsEl = document.getElementById('modal-obs');
    if (obsEl) {
      obsEl.textContent = topResult?.observation || 'No VLM analysis received yet.';
    }

    // Meta
    const metaEl = document.getElementById('modal-meta');
    if (metaEl && topResult) {
      const _pf = topResult.priority_flags && topResult.priority_flags !== '[]' && topResult.priority_flags !== '' ? topResult.priority_flags : null;
        const _rf = topResult.routine_flags  && topResult.routine_flags  !== '[]' && topResult.routine_flags  !== '' ? topResult.routine_flags  : null;
        metaEl.innerHTML = `
        ${_pf ? `<span style="color:var(--red,#ef4444);font-weight:600">🚨 Flagged: ${this._esc(_pf)}</span>` : ''}
        ${_rf ? `<span style="opacity:0.75">✅ Routine: ${this._esc(_rf)}</span>` : ''}
        <span>Model: ${this._esc(topResult.model || 'Qwen3.5-9B')}</span>
        ${topResult.machinery && topResult.machinery !== 'None' ? `<span>Machinery: ${this._esc(topResult.machinery)}</span>` : ''}
        ${topResult.evolution && topResult.evolution !== 'None' ? `<span>Evolution: ${this._esc(topResult.evolution)}</span>` : ''}
        ${topResult.reasoning && topResult.reasoning !== 'None' ? `<span>Reasoning: ${this._esc(topResult.reasoning)}</span>` : ''}
        <span>Timestamp: ${topResult.ts ? new Date(topResult.ts * 1000).toLocaleString() : '—'}</span>
      `;
    }
  },

  _openModal(name) {
    this._openCamModal(name);
  },

  _closeModal() {
    this.activeCamModal = null;
    const backdrop = document.getElementById('modal-backdrop');
    if (backdrop) {
      backdrop.hidden = true;
      backdrop.setAttribute('hidden', '');
      backdrop.style.display = 'none';
    }
    const modal = document.getElementById('cam-modal');
    if (modal) {
      modal.hidden = true;
      modal.setAttribute('hidden', '');
      modal.style.display = 'none';
    }
    this._stopLiveVideo('modal');
    const img = document.getElementById('modal-frame');
    if (img && img.src.startsWith('blob:')) URL.revokeObjectURL(img.src);
    if (img) {
      img.src = '';
      img.removeAttribute('src');
    }
    // Reconnect ONLY active page cards cleanly
    this._renderCameraGrid(true);
  },

  // ════════════════════════════════════════════════════════════
  //  Settings Panel
  // ════════════════════════════════════════════════════════════
  // ════════════════════════════════════════════════════════════
  //  Authenticated API Helper
  // ════════════════════════════════════════════════════════════
  async _authFetch(url, options = {}) {
    const opts = { ...options };
    opts.headers = { ...(opts.headers || {}) };
    if (this.adminToken) {
      opts.headers['Authorization'] = `Bearer ${this.adminToken}`;
      opts.headers['X-Admin-Token'] = this.adminToken;
    }
    const res = await fetch(url, opts);
    if (res.status === 401) {
      this.adminToken = null;
      sessionStorage.removeItem('rapidalert_admin_token');
      sessionStorage.removeItem('rapidalert_admin_user');
      this._updateAuthBadge(false);
      this._closeSettings();
      this._openAuthModal('Administrator credentials required to perform this action.');
    }
    return res;
  },

  // ════════════════════════════════════════════════════════════
  //  Settings Panel & Security Lifecycle
  // ════════════════════════════════════════════════════════════
  async _openSettings() {
    if (this.adminToken) {
      try {
        const res = await fetch('/api/auth/status', {
          headers: { 'Authorization': `Bearer ${this.adminToken}` }
        });
        if (res.ok) {
          const data = await res.json();
          if (data.authenticated) {
            this.adminUser = data.username || this.adminUser;
            this._showSettingsPanel();
            return;
          }
        }
      } catch (e) {
        console.warn('Auth status check failed:', e);
      }
    }
    this._openAuthModal(null, () => {
      this._showSettingsPanel();
    });
  },

  _showSettingsPanel() {
    this._updateAuthBadge(true);
    const backdrop = document.getElementById('settings-backdrop');
    const panel = document.getElementById('settings-panel');
    if (backdrop) {
      backdrop.removeAttribute('hidden');
      backdrop.style.display = 'block';
    }
    if (panel) {
      panel.removeAttribute('hidden');
      panel.style.display = 'flex';
    }
    // Fully refresh and synchronize all settings data directly from backend
    this._refreshAllSettingsData();
    // Settings can open with the scanner tab still in front (tabs keep their place):
    // follow a running scan again, as a click on the tab would.
    if (document.getElementById('stab-scanner')?.classList.contains('active')) this._openScannerTab();
  },

  async _refreshAllSettingsData() {
    this._locLoad().catch(e => {
      console.error('Locations:', e);
      this._locStatus(`The locations could not be loaded: ${e.message}`, 'err');
    });
    try {
      // 1. Fetch system config & cameras
      const cfgRes = await fetch('/api/config');
      if (cfgRes.ok) {
        const cfgData = await cfgRes.json();
        if (cfgData.system) {
          this.systemConfig = cfgData.system;
          this._applySysConfigFields(cfgData.system);
        }
        if (cfgData.cameras) {
          for (const c of cfgData.cameras) {
            if (this.cameras[c.name]) this.cameras[c.name].config = c;
          }
          this._syncCamTable(cfgData.cameras);
        }
      }

      // 2. Fetch network status
      await this._fetchNetworkStatus();

      // 3. Fetch prompts
      const prRes = await fetch('/api/prompts');
      if (prRes.ok) {
        const prData = await prRes.json();
        this.prompts = prData;
        const masterSceneTA = document.getElementById('master-scene-context-ta');
        if (masterSceneTA) masterSceneTA.value = prData.master_scene_context || '';
        const masterTA = document.getElementById('master-prompt-ta');
        if (masterTA) masterTA.value = prData.master || '';
        const followupTA = document.getElementById('followup-prompt-ta');
        if (followupTA) followupTA.value = prData.followup || '';
      }

      // 4. Fetch VLM info
      await this._fetchVLMEndpoints();
    } catch (err) {
      console.warn('Error refreshing settings data:', err);
    }
  },

  _applySysConfigFields(sys) {
    if (!sys) return;
    const elMajor = document.getElementById('sys-input-dino-major');
    const elMinor = document.getElementById('sys-input-dino-minor');
    const elHb = document.getElementById('sys-input-hb');
    const elCooldown = document.getElementById('sys-input-cooldown');
    const elFollowup = document.getElementById('sys-input-followup-interval');
    const elPersistent = document.getElementById('sys-input-persistent-followup');
    const elClip = document.getElementById('sys-input-clip-enabled');
    const elRolling = document.getElementById('sys-input-clip-rolling');
    const elRetention = document.getElementById('sys-input-clip-retention');

    if (elMajor) elMajor.value = sys.dino_major_threshold ?? 0.060;
    if (elMinor) elMinor.value = sys.dino_minor_threshold ?? 0.030;
    if (elHb) elHb.value = sys.default_heartbeat_sec ?? 35;
    if (elCooldown) elCooldown.value = sys.event_cooldown ?? 15;
    if (elFollowup && sys.followup_interval_sec != null) elFollowup.value = sys.followup_interval_sec;
    if (elPersistent && sys.persistent_followup != null) elPersistent.checked = Boolean(sys.persistent_followup);
    if (elClip && sys.clip_recording_enabled != null) elClip.checked = Boolean(sys.clip_recording_enabled);
    if (elRolling && sys.clip_rolling_buffer_enabled != null) elRolling.checked = Boolean(sys.clip_rolling_buffer_enabled);
    if (elRetention && sys.clip_retention_hours != null) elRetention.value = sys.clip_retention_hours;
  },

  async _fetchNetworkStatus() {
    try {
      const res = await fetch('/api/network/status');
      if (res.ok) {
        const data = await res.json();
        this.onNetworkStatus(data);
      }
    } catch (e) {
      console.warn('Failed to fetch network status:', e);
    }
  },

  onNetworkStatus(data) {
    if (!data) return;
    this.networkStatus = data;

    // Ethernet Card
    const ethIface = document.getElementById('net-eth-iface');
    const ethBadge = document.getElementById('net-eth-badge');
    const ethIp = document.getElementById('net-eth-ip');
    const ethCarrier = document.getElementById('net-eth-carrier');
    const ethMac = document.getElementById('net-eth-mac');
    const ethUrl = document.getElementById('net-eth-url');

    if (ethIface) ethIface.textContent = `(${data.ethernet?.interface || 'enP2p1s0'})`;
    if (ethBadge) {
      const connected = Boolean(data.ethernet?.connected);
      ethBadge.textContent = connected ? '🟢 Connected' : '⚪ Disconnected';
      ethBadge.className = connected ? 'badge badge-green badge-sm' : 'badge badge-muted badge-sm';
    }
    if (ethIp) ethIp.textContent = data.ethernet?.ip || 'Disconnected';
    if (ethCarrier) ethCarrier.textContent = data.ethernet?.carrier ? '1 Gbps Carrier UP' : 'No Cable Detected';
    if (ethMac) ethMac.textContent = data.ethernet?.mac || '—';
    if (ethUrl) {
      if (data.ethernet?.ip) {
        ethUrl.href = `http://${data.ethernet.ip}:${data.dashboard_port || 7000}`;
        ethUrl.style.display = 'inline-flex';
      } else {
        ethUrl.style.display = 'none';
      }
    }

    // Wi-Fi & Hotspot Card
    const wifiIface = document.getElementById('net-wifi-iface');
    const wifiBadge = document.getElementById('net-wifi-badge');
    const wifiModeTag = document.getElementById('net-wifi-mode-tag');
    const wifiIp = document.getElementById('net-wifi-ip');
    const wifiConn = document.getElementById('net-wifi-conn');
    const hotspotClients = document.getElementById('net-hotspot-client-info');
    const hotspotUrl = document.getElementById('net-hotspot-url');

    if (wifiIface) wifiIface.textContent = `(${data.wifi?.interface || 'wlP1p1s0'})`;
    if (wifiBadge) {
      if (data.hotspot?.active) {
        wifiBadge.textContent = '⚡ Hotspot Active';
        wifiBadge.className = 'badge badge-accent badge-sm';
      } else if (data.wifi?.mode === 'client') {
        wifiBadge.textContent = '📶 Client Connected';
        wifiBadge.className = 'badge badge-green badge-sm';
      } else {
        wifiBadge.textContent = '⚪ Inactive';
        wifiBadge.className = 'badge badge-muted badge-sm';
      }
    }
    if (wifiModeTag) {
      if (data.hotspot?.active) {
        wifiModeTag.textContent = `AP Hotspot ("${data.hotspot?.ssid || 'godofthunder'}")`;
      } else if (data.wifi?.mode === 'client') {
        wifiModeTag.textContent = `Client Network ("${data.wifi?.connected_ssid || 'LAN'}")`;
      } else {
        wifiModeTag.textContent = 'Disconnected / Idle';
      }
    }
    if (wifiIp) wifiIp.textContent = data.wifi?.ip || (data.hotspot?.active ? '10.42.0.1' : 'None');
    if (wifiConn) wifiConn.textContent = data.hotspot?.active ? (data.hotspot?.ssid || 'godofthunder') : (data.wifi?.connected_ssid || 'None');
    if (hotspotClients) {
      hotspotClients.textContent = `${data.hotspot?.clients_connected || 0} phone/laptop clients`;
    }
    if (hotspotUrl) {
      if (data.hotspot?.active) {
        hotspotUrl.href = `http://${data.hotspot?.ip || '10.42.0.1'}:${data.dashboard_port || 7000}`;
        hotspotUrl.style.display = 'inline-flex';
      } else if (data.wifi?.mode === 'client' && data.wifi?.ip) {
        hotspotUrl.href = `http://${data.wifi.ip}:${data.dashboard_port || 7000}`;
        hotspotUrl.textContent = `http://${data.wifi.ip}:${data.dashboard_port || 7000} ↗`;
        hotspotUrl.style.display = 'inline-flex';
      } else {
        hotspotUrl.style.display = 'none';
      }
    }

    // Hotspot Settings Form Inputs
    const hsSsidInput = document.getElementById('net-hotspot-ssid-input');
    const hsPwdInput = document.getElementById('net-hotspot-pwd-input');
    const hsModeSelect = document.getElementById('net-hotspot-mode-select');
    const hsStatePill = document.getElementById('net-hotspot-state-pill');

    if (hsSsidInput && data.hotspot?.ssid) hsSsidInput.value = data.hotspot.ssid;
    if (hsPwdInput && data.hotspot?.password) hsPwdInput.value = data.hotspot.password;
    if (hsModeSelect && data.hotspot?.mode) hsModeSelect.value = data.hotspot.mode;
    if (hsStatePill) {
      hsStatePill.textContent = data.hotspot?.active ? '🟢 Hotspot Active' : '⚪ Hotspot Inactive';
      hsStatePill.className = data.hotspot?.active ? 'badge badge-green badge-sm' : 'badge badge-muted badge-sm';
    }
  },

  async _startHotspot() {
    try {
      const res = await this._authFetch('/api/network/hotspot/start', { method: 'POST' });
      const data = await res.json();
      if (res.ok) {
        this._showToast('⚡ Hotspot started (godofthunder)!', 'ok');
        this.onNetworkStatus(data.network);
      } else {
        this._showToast(data.detail || 'Failed to start hotspot', 'error');
      }
    } catch (e) {
      this._showToast(`Error: ${e.message}`, 'error');
    }
  },

  async _stopHotspot() {
    try {
      const res = await this._authFetch('/api/network/hotspot/stop', { method: 'POST' });
      const data = await res.json();
      if (res.ok) {
        this._showToast('Hotspot stopped', 'ok');
        this.onNetworkStatus(data.network);
      } else {
        this._showToast(data.detail || 'Failed to stop hotspot', 'error');
      }
    } catch (e) {
      this._showToast(`Error: ${e.message}`, 'error');
    }
  },

  async _saveHotspotConfig() {
    const ssid = document.getElementById('net-hotspot-ssid-input')?.value?.trim();
    const pwd = document.getElementById('net-hotspot-pwd-input')?.value?.trim();
    const mode = document.getElementById('net-hotspot-mode-select')?.value;

    if (!ssid) return this._showToast('Hotspot SSID cannot be empty', 'error');
    if (!pwd || pwd.length < 8) return this._showToast('Hotspot password must be at least 8 characters', 'error');

    try {
      const res = await this._authFetch('/api/network/hotspot/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          hotspot_ssid: ssid,
          hotspot_password: pwd,
          hotspot_mode: mode,
        })
      });
      const data = await res.json();
      if (res.ok) {
        this._showToast('Saved hotspot configuration!', 'ok');
        const msg = document.getElementById('net-hotspot-status-msg');
        if (msg) {
          msg.textContent = '✅ Saved & applied!';
          msg.style.display = 'inline';
          setTimeout(() => { msg.style.display = 'none'; }, 3000);
        }
        if (data.network) this.onNetworkStatus(data.network);
      } else {
        this._showToast(data.detail || 'Failed to save configuration', 'error');
      }
    } catch (e) {
      this._showToast(`Error: ${e.message}`, 'error');
    }
  },

  async _scanWifi() {
    const btn = document.getElementById('btn-wifi-scan-now');
    const summary = document.getElementById('wifi-scan-summary');
    const tbody = document.getElementById('wifi-networks-tbody');

    if (btn) btn.disabled = true;
    if (summary) summary.textContent = '⏳ Scanning nearby 2.4 GHz & 5 GHz wireless networks...';
    if (tbody) {
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center; padding:20px; color:var(--text-muted);">Scanning for networks...</td></tr>';
    }

    try {
      const res = await this._authFetch('/api/network/wifi/scan');
      const data = await res.json();
      if (res.ok && data.networks) {
        this._renderWifiList(data.networks);
        if (summary) summary.textContent = `Found ${data.networks.length} Wi-Fi networks.`;
      } else {
        if (tbody) tbody.innerHTML = '<tr><td colspan="5" style="text-align:center; color:var(--red);">Scan failed.</td></tr>';
      }
    } catch (e) {
      if (tbody) tbody.innerHTML = `<tr><td colspan="5" style="text-align:center; color:var(--red);">Scan error: ${this._esc(e.message)}</td></tr>`;
    } finally {
      if (btn) btn.disabled = false;
    }
  },

  _renderWifiList(networks) {
    const tbody = document.getElementById('wifi-networks-tbody');
    if (!tbody) return;
    if (!networks.length) {
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center; padding:20px; color:var(--text-muted);">No wireless networks found.</td></tr>';
      return;
    }

    tbody.innerHTML = '';
    for (const ap of networks) {
      const tr = document.createElement('tr');
      const isConnected = ap.in_use || (this.networkStatus?.wifi?.mode === 'client' && this.networkStatus?.wifi?.connected_ssid === ap.ssid);
      const isHotspot = ap.is_hotspot;

      tr.innerHTML = `
        <td>
          <div style="display:flex; align-items:center; gap:6px;">
            <strong>${this._esc(ap.ssid)}</strong>
            ${isHotspot ? '<span class="badge badge-accent badge-sm">Hotspot</span>' : ''}
            ${isConnected ? '<span class="badge badge-green badge-sm">Connected</span>' : ''}
          </div>
        </td>
        <td>
          <span style="font-family:var(--font-mono); font-size:0.75rem;">${ap.signal}%</span>
          <div style="width:50px; height:4px; background:var(--border); border-radius:2px; margin-top:2px; overflow:hidden;">
            <div style="width:${ap.signal}%; height:100%; background:${ap.signal > 60 ? 'var(--green)' : (ap.signal > 30 ? 'var(--amber)' : 'var(--red)')};"></div>
          </div>
        </td>
        <td><span class="badge badge-mono badge-sm">${this._esc(ap.security || 'Open')}</span></td>
        <td style="font-family:var(--font-mono); font-size:0.75rem;">${this._esc(ap.channel || '—')}</td>
        <td>
          ${isConnected
            ? `<button class="btn-danger btn-disconnect-wifi" style="font-size:0.72rem; padding:3px 8px;">Disconnect</button>`
            : `<button class="btn-ghost btn-select-wifi" data-ssid="${this._esc(ap.ssid)}" style="font-size:0.72rem; padding:3px 8px;">Connect</button>`
          }
        </td>
      `;
      tbody.appendChild(tr);
    }
  },

  _promptWifiConnect(ssid) {
    const box = document.getElementById('wifi-connect-box');
    const targetEl = document.getElementById('wifi-target-ssid');
    const pwdInput = document.getElementById('wifi-connect-pwd');
    const errEl = document.getElementById('wifi-connect-err');

    if (!box || !targetEl) return;
    targetEl.textContent = ssid;
    if (pwdInput) {
      pwdInput.value = '';
      pwdInput.focus();
    }
    if (errEl) errEl.style.display = 'none';
    box.style.display = 'block';
  },

  async _submitWifiConnect() {
    const ssid = document.getElementById('wifi-target-ssid')?.textContent;
    const pwd = document.getElementById('wifi-connect-pwd')?.value || '';
    const errEl = document.getElementById('wifi-connect-err');
    const btn = document.getElementById('btn-wifi-confirm-connect');

    if (!ssid || ssid === '—') return;
    if (btn) btn.disabled = true;
    // The Thor's radio is either the hotspot or a Wi-Fi client, never both. If this page was
    // opened through the hotspot, joining a network drops this very connection, so tell the
    // operator where the dashboard will be afterwards before the request is sent.
    const ns = this.networkStatus || {};
    const viaHotspot = !!(ns.hotspot && ns.hotspot.ip && location.hostname === ns.hotspot.ip);
    const whereNext = `Connect this device to "${ssid}" and open ${ns.mdns_url || 'the dashboard'} (or port ${ns.dashboard_port || 7000} on the address that network gives the Thor). `
      + `If the Thor cannot join, the "${ns.hotspot?.ssid || 'hotspot'}" hotspot comes back within about a minute.`;
    if (errEl) {
      errEl.textContent = viaHotspot
        ? `Joining ${ssid}… the hotspot is switching off now. ${whereNext}`
        : `Connecting to ${ssid}...`;
      errEl.style.color = 'var(--text-muted)';
      errEl.style.display = 'block';
    }

    try {
      const res = await this._authFetch('/api/network/wifi/connect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ssid, password: pwd })
      });
      const data = await res.json();
      if (res.ok) {
        this._showToast(`Connected to Wi-Fi: ${ssid}!`, 'ok');
        document.getElementById('wifi-connect-box').style.display = 'none';
        if (data.network) this.onNetworkStatus(data.network);
        this._scanWifi();
      } else {
        if (errEl) {
          errEl.textContent = `Error: ${data.detail || data.message || 'Connection failed'}`;
          errEl.style.color = 'var(--red)';
        }
      }
    } catch (e) {
      if (errEl) {
        // Over the hotspot a dropped request is the expected outcome of a join, not a failure.
        errEl.textContent = viaHotspot ? `Connection to the hotspot ended. ${whereNext}` : `Error: ${e.message}`;
        errEl.style.color = viaHotspot ? 'var(--text-muted)' : 'var(--red)';
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  },

  async _disconnectWifi() {
    try {
      const res = await this._authFetch('/api/network/wifi/disconnect', { method: 'POST' });
      const data = await res.json();
      if (res.ok) {
        this._showToast('Disconnected from Wi-Fi', 'ok');
        if (data.network) this.onNetworkStatus(data.network);
        this._scanWifi();
      }
    } catch (e) {
      this._showToast(`Error: ${e.message}`, 'error');
    }
  },

  _updateAuthBadge(isAuth) {
    const badge = document.getElementById('settings-auth-badge');
    const lockBtn = document.getElementById('btn-lock-settings');
    const sessInfo = document.getElementById('security-session-info');
    if (badge) {
      badge.textContent = isAuth ? `🔒 ${this.adminUser || 'Admin'}` : '🔒 Locked';
      badge.className = isAuth ? 'badge badge-green badge-sm' : 'badge badge-muted badge-sm';
    }
    if (lockBtn) {
      lockBtn.style.display = isAuth ? 'inline-flex' : 'none';
    }
    if (sessInfo) {
      sessInfo.textContent = isAuth ? `Logged in as ${this.adminUser || 'admin'} (PBKDF2-HMAC-SHA256)` : 'Session locked';
    }
  },

  async _openAuthModal(errMsg = null, onSuccess = null) {
    this._authSuccessCallback = onSuccess;
    const modal = document.getElementById('modal-admin-auth');
    if (!modal) return;
    modal.style.display = 'flex';
    const errBanner = document.getElementById('auth-error-banner');
    const errMsgEl = document.getElementById('auth-error-msg');
    const pwInput = document.getElementById('auth-input-password');
    const userInput = document.getElementById('auth-input-username');
    if (pwInput) pwInput.value = '';
    if (userInput && !userInput.value) userInput.value = 'admin';

    if (errMsg && errBanner && errMsgEl) {
      errMsgEl.textContent = errMsg;
      errBanner.style.display = 'flex';
    } else if (errBanner) {
      errBanner.style.display = 'none';
    }

    try {
      const res = await fetch('/api/auth/status');
      if (res.ok) {
        const data = await res.json();
        this.isAuthConfigured = data.configured !== false;
        const title = document.getElementById('auth-modal-title');
        const sub = document.getElementById('auth-modal-sub');
        const btnLabel = document.getElementById('btn-auth-label');
        if (!this.isAuthConfigured) {
          if (title) title.textContent = 'Setup Master Admin';
          if (sub) sub.textContent = 'Create your initial administrator credentials';
          if (btnLabel) btnLabel.textContent = 'Create Master Password';
        } else {
          if (title) title.textContent = 'Admin Unlock';
          if (sub) sub.textContent = 'Encrypted configuration control';
          if (btnLabel) btnLabel.textContent = '🔓 Unlock';
        }
      }
    } catch (e) {}

    setTimeout(() => { if (pwInput) pwInput.focus(); }, 50);
  },

  _closeAuthModal() {
    this._authSuccessCallback = null;
    const modal = document.getElementById('modal-admin-auth');
    if (modal) modal.style.display = 'none';
    this._renderCameraGrid();
  },

  async _submitAuth() {
    const userInput = document.getElementById('auth-input-username');
    const pwInput = document.getElementById('auth-input-password');
    const errBanner = document.getElementById('auth-error-banner');
    const errMsgEl = document.getElementById('auth-error-msg');
    const btnLabel = document.getElementById('btn-auth-label');

    const username = (userInput?.value || 'admin').trim();
    const password = pwInput?.value || '';

    if (!password) {
      if (errMsgEl) errMsgEl.textContent = 'Please enter password.';
      if (errBanner) errBanner.style.display = 'flex';
      return;
    }

    const endpoint = this.isAuthConfigured ? '/api/auth/login' : '/api/auth/setup';
    const submitBtn = document.getElementById('btn-submit-auth');
    const originalText = btnLabel ? btnLabel.textContent : 'Unlock';
    if (btnLabel) btnLabel.textContent = 'Verifying...';
    if (submitBtn) submitBtn.disabled = true;

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 6000);

    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
        signal: controller.signal,
      });
      clearTimeout(timeoutId);
      const data = await res.json();
      if (res.ok && data.token) {
        this.adminToken = data.token;
        this.adminUser = data.username || username;
        this.isAuthConfigured = true;
        sessionStorage.setItem('rapidalert_admin_token', data.token);
        sessionStorage.setItem('rapidalert_admin_user', this.adminUser);

        // Capture callback before closing modal
        const successCb = this._authSuccessCallback;
        this._authSuccessCallback = null;

        const modal = document.getElementById('modal-admin-auth');
        if (modal) modal.style.display = 'none';

        this._showToast('🔓 Administrator credentials verified.', 'ok');
        
        if (typeof successCb === 'function') {
          successCb();
        } else {
          this._showSettingsPanel();
        }
      } else {
        if (errMsgEl) errMsgEl.textContent = data.detail || 'Invalid username or password.';
        if (errBanner) errBanner.style.display = 'flex';
        if (pwInput) {
          pwInput.value = '';
          pwInput.focus();
        }
      }
    } catch (e) {
      clearTimeout(timeoutId);
      if (errMsgEl) errMsgEl.textContent = e.name === 'AbortError' ? 'Authentication timed out. Please try again.' : 'Network or server error during authentication.';
      if (errBanner) errBanner.style.display = 'flex';
    } finally {
      if (btnLabel) btnLabel.textContent = originalText;
      if (submitBtn) submitBtn.disabled = false;
    }
  },

  async _lockSettings() {
    if (this.adminToken) {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${this.adminToken}` }
      }).catch(() => {});
    }
    this.adminToken = null;
    sessionStorage.removeItem('rapidalert_admin_token');
    sessionStorage.removeItem('rapidalert_admin_user');
    this._updateAuthBadge(false);
    this._closeSettings();
    this._showToast('🔒 Settings locked. Admin session terminated.', 'ok');
  },

  async _submitPasswordChange() {
    const oldPw = document.getElementById('input-old-pw')?.value || '';
    const newPw = document.getElementById('input-new-pw')?.value || '';
    const confirmPw = document.getElementById('input-confirm-pw')?.value || '';
    const alertEl = document.getElementById('pw-change-alert');

    const showAlert = (msg, isErr) => {
      if (!alertEl) return;
      alertEl.style.display = 'block';
      alertEl.textContent = msg;
      alertEl.style.background = isErr ? 'rgba(239, 68, 68, 0.15)' : 'rgba(16, 185, 129, 0.15)';
      alertEl.style.border = isErr ? '1px solid rgba(239, 68, 68, 0.4)' : '1px solid rgba(16, 185, 129, 0.4)';
      alertEl.style.color = isErr ? '#f87171' : '#34d399';
    };

    if (!oldPw) return showAlert('Please enter your current password', true);
    if (!newPw || newPw.length < 4) return showAlert('New password must be at least 4 characters', true);
    if (newPw !== confirmPw) return showAlert('New passwords do not match', true);

    try {
      const res = await this._authFetch('/api/auth/change-password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ old_password: oldPw, new_password: newPw })
      });
      const data = await res.json();
      if (res.ok) {
        showAlert('✅ Master password successfully updated and encrypted in database.', false);
        const elOld = document.getElementById('input-old-pw');
        const elNew = document.getElementById('input-new-pw');
        const elConf = document.getElementById('input-confirm-pw');
        if (elOld) elOld.value = '';
        if (elNew) elNew.value = '';
        if (elConf) elConf.value = '';
        this._showToast('Master password successfully updated', 'ok');
      } else {
        showAlert(data.detail || 'Failed to update password', true);
      }
    } catch (e) {
      showAlert('Error updating password', true);
    }
  },

  _closeSettings() {
    const backdrop = document.getElementById('settings-backdrop');
    const panel = document.getElementById('settings-panel');
    if (backdrop) {
      backdrop.setAttribute('hidden', '');
      backdrop.style.display = 'none';
    }
    if (panel) {
      panel.setAttribute('hidden', '');
      panel.style.display = 'none';
    }
    // The camera scan page stops asking the server and drops a typed camera login.
    this._scanPanelClosed();

    // Auto-lock admin session every time Settings is closed
    if (this.adminToken) {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${this.adminToken}` }
      }).catch(() => {});
    }
    this.adminToken = null;
    sessionStorage.removeItem('rapidalert_admin_token');
    sessionStorage.removeItem('rapidalert_admin_user');
    this._updateAuthBadge(false);
    this._renderCameraGrid();
  },

  // ════════════════════════════════════════════════════════════
  //  Manual Test Incident Trigger Dialog
  // ════════════════════════════════════════════════════════════
  _openTestTriggerModal() {
    if (!this.adminToken) {
      this._openAuthModal('Administrator credentials required to trigger synthetic incident alert.', () => {
        this._openTestTriggerModal();
      });
      return;
    }

    const select = document.getElementById('test-trigger-cam-select');
    if (select) {
      const camNames = Object.keys(this.cameras || {});
      if (camNames.length > 0) {
        select.innerHTML = camNames.map(name => {
          const cam = this.cameras[name];
          const isEnabled = cam?.config?.enabled !== false;
          return `<option value="${this._esc(name)}">${this._esc(name)} ${isEnabled ? '(Active)' : '(Offline)'}</option>`;
        }).join('');
      } else {
        select.innerHTML = '<option value="">No cameras configured</option>';
      }
    }

    const modal = document.getElementById('modal-test-trigger');
    if (modal) modal.style.display = 'flex';
  },

  _closeTestTriggerModal() {
    const modal = document.getElementById('modal-test-trigger');
    if (modal) modal.style.display = 'none';

    // Auto-lock session after closing test trigger popup
    if (this.adminToken) {
      fetch('/api/auth/logout', {
        method: 'POST',
        headers: { 'Authorization': `Bearer ${this.adminToken}` }
      }).catch(() => {});
    }
    this.adminToken = null;
    sessionStorage.removeItem('rapidalert_admin_token');
    sessionStorage.removeItem('rapidalert_admin_user');
    this._updateAuthBadge(false);
  },

  async _submitTestTrigger() {
    const camSelect = document.getElementById('test-trigger-cam-select');
    const sevSelect = document.getElementById('test-trigger-sev-select');
    const modeSelect = document.getElementById('test-trigger-mode-select');

    const cam = camSelect?.value;
    const severity = sevSelect?.value || 'HIGH';
    const followup = modeSelect?.value === 'followup';

    if (!cam) {
      this._showToast('Please select a camera feed first.', 'err');
      return;
    }

    const btn = document.getElementById('btn-submit-test-trigger');
    if (btn) btn.disabled = true;

    try {
      const url = `/api/alerts/test?cam=${encodeURIComponent(cam)}&severity=${encodeURIComponent(severity)}&followup=${followup}`;
      const res = await this._authFetch(url, { method: 'POST' });
      if (res.ok) {
        const body = await res.json();
        this._showToast(`⚡ Dispatched test incident for ${cam} (${severity})!`, 'ok');
        if (body && body.alert) {
          this.onAlert({ alert: body.alert });
        }
        this._closeTestTriggerModal();
      } else {
        this._showToast('Failed to trigger test alert (Admin authentication required)', 'err');
      }
    } catch (e) {
      this._showToast(`Error: ${e.message}`, 'err');
    } finally {
      if (btn) btn.disabled = false;
    }
  },

  _syncCamTable(cams) {
    const tbody = document.getElementById('cam-table-body');
    if (!tbody) return;
    tbody.innerHTML = '';
    for (const cam of cams) {
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td><strong>${this._esc(cam.name)}</strong>&ensp;<span class="loc-facts"></span>
          <input type="text" class="input loc-pick" list="location-options" data-loc-cam="${this._esc(cam.name)}" autocomplete="off" aria-label="Location of ${this._esc(cam.name)}">
          <div class="loc-about"></div></td>
        <td><span class="url-truncate" title="${this._esc(cam.url || '')}">${this._esc((cam.url || '').slice(0, 35))}…</span></td>
        <td>
          <label class="toggle">
            <input type="checkbox" ${cam.enabled !== false ? 'checked' : ''}
                   data-cam="${this._esc(cam.name)}" class="toggle-enabled">
            <span class="toggle-slider"></span>
          </label>
        </td>
        <td><input type="number" step="0.005" min="0.005" max="0.5" class="input ctx-thresh" data-cam="${this._esc(cam.name)}"
                   value="${cam.threshold !== undefined ? cam.threshold : (this.systemConfig?.default_threshold || 0.033)}" style="width: 75px; font-family: var(--font-mono);"></td>
        <td><input type="number" step="5" min="5" max="600" class="input ctx-hb" data-cam="${this._esc(cam.name)}"
                   value="${cam.heartbeat_sec !== undefined ? cam.heartbeat_sec : (this.systemConfig?.default_heartbeat_sec || 30)}" style="width: 65px; font-family: var(--font-mono);"></td>
        <td><input type="text" class="input ctx" data-cam="${this._esc(cam.name)}"
                   value="${this._esc(cam.normal_context || '')}" placeholder="Routine context…"></td>
        <td><button class="btn-danger btn-del" data-cam="${this._esc(cam.name)}">🗑</button></td>
      `;
      this._locFillCameraInput(tr.querySelector('.loc-pick'));
      tbody.appendChild(tr);
    }
  },

  // ════════════════════════════════════════════════════════════
  //  API Calls
  // ════════════════════════════════════════════════════════════
  // Both throw when the server refuses or cannot be reached, with the server's own reason, so
  // callers can tell the operator instead of reporting success for a change that did not happen.
  async _apiCheck(res, what) {
    if (res && res.ok) return;
    let reason = res ? `server said ${res.status}` : 'no response';
    let duplicate = null;
    try { const d = await res.json(); if (d && d.detail) reason = d.detail; duplicate = d?.duplicate || null; } catch { /* keep status */ }
    throw Object.assign(new Error(`${what}: ${reason}`), { duplicate });
  },

  // isNew: only add. A camera that exists is then refused by the server instead of changed.
  async _apiUpsertCamera(cam, isNew = false) {
    let res;
    try {
      res = await this._authFetch(isNew ? '/api/cameras?new=true' : '/api/cameras', {
        method:  'POST',
        headers: { 'Content-Type': 'application/json' },
        body:    JSON.stringify(cam),
      });
    } catch (e) {
      throw new Error(`Could not save "${cam.name}": the dashboard server is not reachable (${e.message})`);
    }
    await this._apiCheck(res, `Could not save "${cam.name}"`);
  },

  async _apiDeleteCamera(name) {
    let res;
    try {
      res = await this._authFetch(`/api/cameras/${encodeURIComponent(name)}`, { method: 'DELETE' });
    } catch (e) {
      throw new Error(`Could not remove "${name}": the dashboard server is not reachable (${e.message})`);
    }
    await this._apiCheck(res, `Could not remove "${name}"`);
  },

  async _saveMasterSceneContext() {
    const text = document.getElementById('master-scene-context-ta')?.value;
    if (text == null) return;
    await this._authFetch('/api/prompts', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ master_scene_context: text }),
    });
    this._flashSaveFeedback('master-scene-save-fb', '✓ Saved');
  },

  async _saveMasterPrompt() {
    const text = document.getElementById('master-prompt-ta')?.value;
    if (text == null) return;
    await this._authFetch('/api/prompts', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ master: text }),
    });
    this._flashSaveFeedback('master-save-fb', '✓ Saved');
  },

  async _saveFollowupPrompt() {
    const text = document.getElementById('followup-prompt-ta')?.value;
    if (text == null) return;
    await this._authFetch('/api/prompts', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ followup: text }),
    });
    this._flashSaveFeedback('followup-save-fb', '✓ Saved');
  },

  async _saveModalContext() {
    const name = this.activeCamModal;
    if (!name) return;
    const ctx = document.getElementById('modal-cam-ctx')?.value ?? '';
    const nightEnabled = document.getElementById('modal-cam-night-enabled')?.checked ?? false;
    const ctxNight = document.getElementById('modal-cam-ctx-night')?.value ?? '';
    const fb = document.getElementById('modal-context-fb');
    const cam = this.cameras[name];
    if (!cam) return;
    const cfg = { ...(cam.config || {}), name, normal_context: ctx, night_context_enabled: nightEnabled, night_context: ctxNight };
    try {
      await this._apiUpsertCamera(cfg);
      if (fb) {
        fb.textContent = '✅ Context Saved!';
        fb.style.color = 'var(--green)';
        setTimeout(() => { if (fb) fb.textContent = ''; }, 3000);
      }
      this._showToast(`Saved scene context for ${name}`, 'ok');
    } catch (err) {
      if (fb) {
        fb.textContent = '❌ Failed to save';
        fb.style.color = 'var(--red)';
      }
    }
  },

  async _addCamera() {
    const name     = document.getElementById('new-cam-name')?.value.trim();
    const url      = document.getElementById('new-cam-url')?.value.trim();
    const ctx = document.getElementById('new-cam-ctx')?.value.trim() || '';
    if (!name || !url) { this._showToast('Enter a name and RTSP URL', 'warn'); return; }
    try {
      await this._apiUpsertCamera({ name, url, enabled: true, normal_context: ctx }, true);
    } catch (e) {
      // Keep what was typed so it can be retried.
      if (e.duplicate) this._showDuplicates([{ ...e.duplicate, name }]);
      else this._showToast(e.message, 'err');
      return;
    }
    document.getElementById('new-cam-name').value = '';
    document.getElementById('new-cam-url').value  = '';
    if (document.getElementById('new-cam-ctx')) document.getElementById('new-cam-ctx').value = '';
    this._showToast(`Camera "${name}" added`, 'ok');
    this._locLoad().catch(e => console.error('Locations:', e));
  },

  // Cameras that were not added because they are there already: [{ name, camera, reason, detail }].
  _showDuplicates(items) {
    try {
      window.DuplicateDialog.show(items, camera => this._pointAtCamera(camera));
    } catch (e) {
      console.error('Duplicate message:', e);
      this._toast(items.length === 1 ? items[0].detail : `${items.length} cameras are already there`);
    }
  },

  // Brings a camera's row of the table in Settings into view and marks it for a moment.
  _pointAtCamera(name) {
    document.querySelector('.stab[data-stab="cameras"]')?.click();
    const row = [...document.querySelectorAll('#cam-table-body .btn-del')].find(b => b.dataset.cam === name)?.closest('tr');
    if (!row) return;
    row.scrollIntoView({ block: 'center' });
    row.classList.add('is-pointed');
    setTimeout(() => row.classList.remove('is-pointed'), 4000);
  },

  async _fetchVLMEndpoints() {
    try {
      const [rHealth, rStats] = await Promise.all([
        fetch('/api/health/vlm').catch(() => null),
        fetch('/api/vlm/stats').catch(() => null),
      ]);
      if (rHealth && rHealth.ok) {
        const data = await rHealth.json();
        const container = document.getElementById('vlm-health-items');
        const sysEpEl   = document.getElementById('sys-endpoints');
        if (sysEpEl) sysEpEl.textContent = Object.keys(data).length;
        if (container) {
          container.innerHTML = Object.entries(data).map(([url, ok]) => `
            <div class="vlm-health-item vlm-health-${ok ? 'ok' : 'err'}">
              <span class="vlm-url">${this._esc(url)}</span>
              <span class="vlm-health-status">${ok ? '✓ Online' : '✗ Offline'}</span>
            </div>
          `).join('');
        }
      }
      if (rStats && rStats.ok) {
        const statsData = await rStats.json();
        this._updateVlmShardsUI(statsData);
      }
    } catch { /* ignore */ }
  },

  // ════════════════════════════════════════════════════════════
  //  Thumbnails (initial REST fetch)
  // ════════════════════════════════════════════════════════════
  _fetchAllThumbs() {
    for (const name of Object.keys(this.cameras)) {
      const eid = this._eid(name);
      const img = document.getElementById(`thumb-${eid}`);
      if (!img || img.src) continue;
      fetch(`/api/cameras/${encodeURIComponent(name)}/frame?width=320&quality=70`)
        .then(r => r.ok ? r.blob() : null)
        .then(blob => {
          if (!blob) return;
          img.src = URL.createObjectURL(blob);
          img.style.display = 'block';
          const ph = document.getElementById(`ph-${eid}`);
          if (ph) ph.style.display = 'none';
        })
        .catch(() => {});
    }
  },

  // ════════════════════════════════════════════════════════════
  //  Timestamp ticker
  // ════════════════════════════════════════════════════════════
  startTimestampTicker() {
    setInterval(() => {
      const now = Date.now() / 1000;
      for (const [name, cam] of Object.entries(this.cameras)) {
        const frameAgo = cam.lastFrameTs ? (now - cam.lastFrameTs) : (cam.lastTs ? (now - cam.lastTs) : 9999);
        const analysisAgo = cam.lastAnalysisTs ? (now - cam.lastAnalysisTs) : (cam.lastTs ? (now - cam.lastTs) : null);

        const el = document.getElementById(`ts-${this._eid(name)}`);
        if (el) {
          if (frameAgo < 10) {
            el.textContent = 'Live';
          } else if (analysisAgo !== null) {
            el.textContent = analysisAgo < 60
              ? `${Math.round(analysisAgo)}s ago`
              : analysisAgo < 3600
                ? `${Math.round(analysisAgo / 60)}m ago`
                : `${Math.round(analysisAgo / 3600)}h ago`;
          } else {
            el.textContent = 'Connecting…';
          }
        }

        // Live dot colour based on real-time frame arrival
        const dot = document.getElementById(`dot-${this._eid(name)}`);
        if (dot) {
          if      (frameAgo < 15)  dot.className = 'cam-live-dot live-ok';
          else if (frameAgo < 45)  dot.className = 'cam-live-dot live-warn';
          else                     dot.className = 'cam-live-dot';
        }
      }
    }, 1000);
  },

  // ════════════════════════════════════════════════════════════
  //  UI helpers
  // ════════════════════════════════════════════════════════════
  _wsStatus(ok) {
    const dot   = document.getElementById('ws-dot');
    const label = document.getElementById('ws-status');
    if (dot)   dot.className   = `ws-dot ${ok ? 'ws-ok' : 'ws-err'}`;
    if (label) label.textContent = ok ? 'Live' : 'Reconnecting…';
  },

  _updateCamCount() {
    this._setText('metric-cams', Object.keys(this.cameras).length);
  },

  _syncEmptyState() {
    const empty = document.getElementById('empty-camera-grid');
    if (!empty) return;
    empty.style.display = Object.keys(this.cameras).length === 0 ? 'flex' : 'none';
  },

  _flashSaveFeedback(id, msg) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = msg;
    el.style.animation = 'none';
    void el.offsetWidth;
    el.style.animation = 'fade-out 2s forwards';
  },

  // Most of the UI calls _showToast(msg, kind) and _escapeHtml(s), which were never defined, so
  // every such call threw and silently skipped whatever came after it (e.g. opening Settings
  // after a successful login, rendering the System Errors list). They delegate to the two
  // helpers that do exist; `kind` ('ok' | 'error' | 'warn' | 'info') is accepted for callers.
  _showToast(msg, kind) {
    this._toast(msg);
  },

  _escapeHtml(s) {
    return this._esc(s);
  },

  _toast(msg) {
    const c = document.getElementById('toast-container');
    if (!c) return;
    const t = document.createElement('div');
    t.className = 'toast';
    t.textContent = msg;
    c.appendChild(t);
    requestAnimationFrame(() => {
      t.classList.add('show');
      setTimeout(() => {
        t.classList.remove('show');
        setTimeout(() => t.remove(), 300);
      }, 2500);
    });
  },

  _setText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  },

  _esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  },

  // CSS ID-safe encoding for camera names
  _eid(name) {
    return name.replace(/[^a-zA-Z0-9_-]/g, '_');
  },

  // ════════════════════════════════════════════════════════════
  //  Site locations  (Settings → Locations, and the location of each camera)
  // ════════════════════════════════════════════════════════════
  // The list comes from uploaded Excel or CSV files and is kept by the server. A camera is given
  // a location in the camera table or in the scan results; both use one shared list of choices.
  // Text from a file is only ever set as text, never as HTML (the rule of the scanner section).

  LOC_MAX_ROWS: 300,          // rows drawn at once; the search narrows the rest
  LOC_CHANGES_SHOWN: 100,     // lines of a preview

  _loc: {
    list: [],                 // [{ location_id, name, type, description }]
    cameras: {},              // camera name -> location_id
    labels: new Map(),        // location_id -> text shown in the inputs
    ids: new Map(),           // that text, or the ID, in small letters -> location_id
    file: null,               // the chosen file, between the check and the save
    busy: false,
  },

  _locSetData(data) {
    const l = this._loc;
    l.list = Array.isArray(data?.locations) ? data.locations : [];
    l.list.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));     // A 101 before A 1001
    l.cameras = data?.cameras && typeof data.cameras === 'object' ? data.cameras : {};
    const count = new Map();
    for (const loc of l.list) count.set(loc.name.toLowerCase(), (count.get(loc.name.toLowerCase()) || 0) + 1);
    l.labels = new Map();
    l.ids = new Map();
    for (const loc of l.list) {
      const label = count.get(loc.name.toLowerCase()) > 1 ? `${loc.name} (${loc.location_id})` : loc.name;
      l.labels.set(loc.location_id, label);
      l.ids.set(label.toLowerCase(), loc.location_id);
    }
    for (const loc of l.list) {
      if (!l.ids.has(loc.location_id.toLowerCase())) l.ids.set(loc.location_id.toLowerCase(), loc.location_id);
    }
  },

  // null: no location. undefined: the text is not a location of the list.
  _locIdFrom(text) {
    const wanted = String(text ?? '').trim().toLowerCase();
    return wanted ? this._loc.ids.get(wanted) : null;
  },

  _locCamerasWithout() {
    return Object.keys(this.cameras).filter(cam => !this._loc.cameras[cam]);
  },

  _locLabel(id) { return (id && this._loc.labels.get(id)) || ''; },

  async _locLoad() {
    const res = await this._scanRequest('GET', '/api/locations');
    if (!res.ok) throw new Error(this._scanErrorText(res.body, res.status));
    this._locSetData(res.body);
    this._locRender();
  },

  _locRender() {
    const options = document.getElementById('location-options');
    if (options) {
      options.textContent = '';
      for (const loc of this._loc.list) {
        const option = document.createElement('option');
        option.value = this._locLabel(loc.location_id);
        option.label = loc.location_id;
        options.append(option);
      }
    }
    document.querySelectorAll('#cam-table-body .loc-pick').forEach(input => this._locFillCameraInput(input));
    this._locRenderList();
    if (this._scan.job) this._scanRenderResults(this._scan.job, true);
  },

  _locFillCameraInput(input) {
    input.value = this._locLabel(this._loc.cameras[input.dataset.locCam]);
    input.title = this._loc.cameras[input.dataset.locCam] || '';
    input.disabled = !this._loc.list.length;
    input.placeholder = this._loc.list.length ? 'Pick a location…' : 'Upload locations first';
    this._locShowFacts(input);
  },

  // The rest of what the list says about the camera's location: type and ID next to the camera's
  // name, the description below when it says more than the name.
  _locShowFacts(input) {
    const cell = input.parentNode;
    const facts = cell?.querySelector('.loc-facts');
    const about = cell?.querySelector('.loc-about');
    if (!facts || !about) return;
    const id = this._loc.cameras[input.dataset.locCam];
    const loc = id ? this._loc.list.find(l => l.location_id === id) : null;
    facts.textContent = loc ? [loc.type, loc.location_id].filter(Boolean).join(' · ') : (this._loc.list.length ? 'No location' : '');
    facts.classList.toggle('is-none', !loc);
    const description = (loc?.description || '').trim();
    about.textContent = description.toLowerCase() === (loc?.name || '').trim().toLowerCase() ? '' : description;
  },

  _locRenderList() {
    const body = document.getElementById('loc-table-body');
    if (!body) return;
    const users = new Map();
    for (const [cam, id] of Object.entries(this._loc.cameras)) users.set(id, [...(users.get(id) || []), cam]);
    const words = (document.getElementById('loc-filter')?.value || '').toLowerCase().split(/\s+/).filter(Boolean);
    const found = this._loc.list.filter(loc => {
      const text = [loc.name, loc.type, loc.description, loc.location_id, ...(users.get(loc.location_id) || [])].join(' ').toLowerCase();
      return words.every(word => text.includes(word));
    });
    body.textContent = '';
    for (const loc of found.slice(0, this.LOC_MAX_ROWS)) {
      const row = document.createElement('tr');
      const cams = users.get(loc.location_id) || [];
      row.append(this._scanEl('td', '', loc.name), this._scanEl('td', '', loc.type || '—'),
        this._scanEl('td', 'loc-id', loc.location_id), this._scanEl('td', '', cams.join(', ') || '—'));
      const remove = this._scanEl('button', 'btn-ghost scan-mini', 'Remove');
      remove.type = 'button';
      remove.dataset.locRemove = loc.location_id;
      remove.disabled = cams.length > 0;
      remove.title = cams.length ? 'A camera uses this location' : '';
      const cell = this._scanEl('td', '');
      cell.append(remove);
      row.append(cell);
      body.append(row);
    }
    const assigned = Object.keys(this._loc.cameras).length;
    let text = this._loc.list.length ? `${this._loc.list.length} locations, ${assigned} cameras have one.` : 'No locations yet. Upload an Excel or CSV file.';
    if (words.length) text += ` ${found.length} match the search.`;
    if (found.length > this.LOC_MAX_ROWS) text += ` The first ${this.LOC_MAX_ROWS} are shown; search to narrow the list.`;
    this._setText('loc-count', text);
  },

  _locStatus(text, kind) {
    const el = document.getElementById('loc-status');
    if (!el) return;
    el.textContent = text;
    el.className = `scan-status${kind === 'err' ? ' is-error' : kind === 'ok' ? ' is-ok' : ''}`;
  },

  // Sends the chosen file: first only to see what would change, then once more to save it.
  async _locSend(apply) {
    const l = this._loc;
    if (!l.file || l.busy) return;
    const button = document.getElementById('btn-loc-save');
    l.busy = true;
    if (button) button.disabled = true;
    this._locStatus(apply ? 'Saving…' : 'Checking the file…');
    try {
      const res = await this._authFetch(`/api/locations/import?apply=${apply}`, {
        method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: l.file,
      });
      const body = await res.json().catch(() => null);
      if (!res.ok || !body) throw new Error(this._scanErrorText(body, res.status));
      if (body.applied) {
        this._locClearPreview();
        const matched = Object.keys(body.matched || {}).length;
        await this._locLoad();
        const open = this._locCamerasWithout().length;
        this._locStatus(`Saved: ${body.added.length} added, ${body.changed.length} changed. ${matched} cameras matched by name${open ? `, ${open} have no location yet` : ''}.`, 'ok');
      } else {
        this._locRenderPreview(body);
      }
    } catch (e) {
      this._locClearPreview();
      this._locStatus(e.message, 'err');
    } finally {
      l.busy = false;
      if (button) button.disabled = false;
    }
  },

  _locClearPreview() {
    this._loc.file = null;
    const input = document.getElementById('loc-file');
    if (input) input.value = '';                      // the same file can be chosen again
    const box = document.getElementById('loc-preview');
    if (box) box.hidden = true;
    this._locStatus('');
  },

  _locRenderPreview(body) {
    const lines = document.getElementById('loc-preview-lines');
    const button = document.getElementById('btn-loc-save');
    const box = document.getElementById('loc-preview');
    if (!lines || !button || !box) return;
    const problems = body.problems || [];
    lines.textContent = '';
    const add = (cls, text) => lines.append(this._scanEl('div', cls, text));
    this._locStatus('');
    if (problems.length) {
      this._setText('loc-preview-title', `${this._loc.file.name}: nothing can be saved until these rows are put right`);
      problems.forEach(text => add('loc-line is-error', text));
      if (body.problems_left_out) add('loc-line is-error', `… and ${body.problems_left_out} more`);
      button.hidden = true;
    } else {
      const changes = body.added.length + body.changed.length;
      this._setText('loc-preview-title', `${this._loc.file.name}: ${body.added.length} new, ${body.changed.length} changed, ${body.unchanged} already stored`);
      (body.warnings || []).forEach(text => add('scan-warning', text));
      const shown = [
        ...body.changed.map(c => (c.old_name !== c.name ? `Changed: ${c.old_name} → ${c.name} (${c.location_id})` : `Changed: ${c.name} (${c.location_id})`)),
        ...body.added.map(a => `New: ${a.name} (${a.location_id})`),
      ];
      shown.slice(0, this.LOC_CHANGES_SHOWN).forEach(text => add('loc-line', text));
      if (shown.length > this.LOC_CHANGES_SHOWN) add('loc-line', `… and ${shown.length - this.LOC_CHANGES_SHOWN} more`);
      if (body.not_in_file) add('loc-line', `${body.not_in_file} stored locations are not in this file. They stay.`);
      button.hidden = !changes;
      button.textContent = `Save ${changes} location${changes === 1 ? '' : 's'}`;
    }
    box.hidden = false;
  },

  async _locDownloadModel() {
    const res = await this._authFetch('/api/locations/template');
    if (!res.ok) throw new Error(`the system answered ${res.status}`);
    const link = document.createElement('a');
    link.href = URL.createObjectURL(await res.blob());
    link.download = 'Locations_Model.xlsx';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  },

  async _locRemove(id) {
    if (!confirm(`Remove the location "${this._locLabel(id)}"?`)) return;
    const res = await this._scanRequest('DELETE', `/api/locations?location_id=${encodeURIComponent(id)}`);
    if (!res.ok) throw new Error(this._scanErrorText(res.body, res.status));
    await this._locLoad();
  },

  // { camera name: location ID or null }
  async _locAssign(cameras) {
    const res = await this._scanRequest('POST', '/api/locations/cameras', { cameras });
    if (!res.ok) throw new Error(this._scanErrorText(res.body, res.status));
    for (const [cam, id] of Object.entries(cameras)) {
      if (id) this._loc.cameras[cam] = id;
      else delete this._loc.cameras[cam];
    }
    this._locRenderList();
  },

  async _locOnCameraPick(input) {
    const cam = input.dataset.locCam;
    const id = this._locIdFrom(input.value);
    if (id === undefined) {
      this._toast(`"${input.value}" is not in the location list. Pick one from the list.`);
    } else if (id !== (this._loc.cameras[cam] || null)) {
      try {
        await this._locAssign({ [cam]: id });
        this._toast(id ? `${cam}: location saved` : `${cam}: location removed`);
      } catch (e) {
        this._toast(`Location not saved: ${e.message}`);
      }
    }
    this._locFillCameraInput(input);
  },

  _locBindEvents() {
    const guard = (promise, what) => promise.catch(e => { console.error(what, e); this._toast(`${what}: ${e.message}`); });
    const on = (id, type, fn) => document.getElementById(id)?.addEventListener(type, fn);
    on('btn-loc-model', 'click', () => guard(this._locDownloadModel(), 'The model file could not be downloaded'));
    on('btn-loc-choose', 'click', () => document.getElementById('loc-file')?.click());
    on('loc-file', 'change', e => {
      this._loc.file = e.target.files?.[0] || null;
      if (this._loc.file) guard(this._locSend(false), 'The file could not be checked');
    });
    on('btn-loc-save', 'click', () => guard(this._locSend(true), 'The locations could not be saved'));
    on('btn-loc-cancel', 'click', () => this._locClearPreview());
    on('loc-filter', 'input', () => this._locRenderList());
    on('loc-table-body', 'click', e => {
      const id = e.target?.dataset?.locRemove;
      if (id) guard(this._locRemove(id), 'The location could not be removed');
    });
    on('cam-table-body', 'change', e => {
      if (e.target?.dataset?.locCam) guard(this._locOnCameraPick(e.target), 'The location could not be saved');
    });
  },

  // ════════════════════════════════════════════════════════════
  //  Camera scanner  (Settings → Scan Cameras)
  // ════════════════════════════════════════════════════════════
  // The scan itself runs on the server as a job. This page starts a job, asks for its state
  // every 700 ms while it runs, and draws what has been found so far. The server never sends
  // a login and this page never builds an address: a camera is added by sending back
  // "this address, this channel, this name" and the server composes the rest.
  //
  // Rules kept by every function below:
  //  - text that comes from a device or the server is only ever set as text (textContent,
  //    input value, dataset), never as HTML, so a name like "<img ...>" cannot run anything;
  //  - every request has a time limit; a failure is shown on the page, not swallowed;
  //  - at most one timer exists (the next poll) and it is cleared when the scan ends, when
  //    the Settings panel closes, or when another tab is shown.

  SCAN_POLL_MS: 700,                // how often a running scan is asked for its state
  SCAN_REQUEST_TIMEOUT_MS: 10000,   // one request to the server (start, state, cancel, networks)
  SCAN_ADD_TIMEOUT_MS: 60000,       // adding many cameras writes the configuration: allow longer
  SCAN_MAX_POLL_FAILURES: 5,        // unanswered polls in a row before the page stops asking
  SCAN_BIG_GROUP: 12,               // a camera group with more rows than this starts folded
  SCAN_NAME_MAX_LEN: 64,
  SCAN_JOB_STORE_KEY: 'rapidalert_scan_job',
  SCAN_SELECT_HINT: 'Ticks every channel that is not offline and not yet added. Channels of a device that does not report whether they are online are ticked too.',

  // Device states that mean "the scan could not read this device; a person has to look".
  SCAN_ATTENTION_STATES: ['login_needed', 'login_rejected', 'unsupported', 'error', 'timeout'],

  SCAN_STATE_LABELS: {
    read: 'Read',
    found: 'Not read',
    login_needed: 'Login needed',
    login_rejected: 'Login rejected',
    unsupported: 'Not supported',
    error: 'Error',
    timeout: 'No answer in time',
  },

  SCAN_STATE_BADGES: {
    read: 'badge-green',
    found: 'badge-neutral',
    login_needed: 'badge-amber',
    login_rejected: 'badge-red',
    unsupported: 'badge-neutral',
    error: 'badge-red',
    timeout: 'badge-amber',
  },

  SCAN_PHASE_LABELS: {
    find: 'Looking for devices, reading those already found',
    identify: 'Working out what each device is',
    read: 'Reading names and channels',
    link: 'Matching cameras to recorder channels',
  },

  SCAN_SOURCE_LABELS: {
    interface: 'connected network',
    route: 'reachable through a route',
    cameras: 'network of cameras already added',
  },

  // Everything the scanner page remembers. The typed login is NOT kept here: it is read
  // from the two fields when a scan starts and goes only into that one request.
  _scan: {
    jobId: null,          // job shown on the page
    job: null,            // its last state from the server
    timer: null,          // the one pending poll, or null
    pollGen: 0,           // raised on every stop, so a late answer of an old poll is ignored
    polling: false,
    failures: 0,          // polls in a row without a usable answer
    starting: false,
    cancelling: false,
    adding: false,
    lastSig: null,        // text form of the device list last drawn (redraw only on change)
    pct: 0,               // progress bar position; never moves backwards within one job
    networks: [],
    limit: 0,
    netError: '',
    netChecked: new Map(),   // cidr -> ticked, as last set by the user
    index: new Map(),        // "ip|channel" -> { dev, ch } of the list last drawn
    selected: new Set(),     // ticked rows
    names: new Map(),        // "ip|channel" -> name as edited by the user
    locations: new Map(),    // "ip|channel" -> location ID picked for a camera to add
    results: new Map(),      // "ip|channel" -> answer of the last "Add selected"
    open: new Map(),         // group key -> unfolded, as last set by the user
  },

  // ── Small helpers without side effects ────────────────────────

  // A device or the server should never send an address that carries a login. If one slips
  // through anyway (a user name and password in front of the host of an address), the login
  // part is cut out before the text reaches the page.
  _scanText(value) {
    return String(value ?? '').replace(/([a-z][a-z0-9+.-]*:\/\/)[^\s\/]*@/gi, '$1');
  },

  _scanNum(value) {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? n : 0;
  },

  _scanPlural(n, one, many) {
    return `${n} ${n === 1 ? one : many}`;
  },

  _scanKey(ip, number) {
    return `${ip}|${number}`;
  },

  // Sort key that puts 10.9.8.9 before 10.9.8.10 (plain text order would not).
  _scanIpSortKey(ip) {
    const text = String(ip ?? '');
    const parts = text.split('.');
    if (parts.length !== 4 || parts.some(p => !/^\d{1,3}$/.test(p))) return text;
    return parts.map(p => p.padStart(3, '0')).join('.');
  },

  _scanByIp(a, b) {
    const ka = this._scanIpSortKey(a && a.ip);
    const kb = this._scanIpSortKey(b && b.ip);
    return ka < kb ? -1 : (ka > kb ? 1 : 0);
  },

  _scanSortedChannels(dev) {
    const list = Array.isArray(dev && dev.channels) ? dev.channels.filter(c => c && typeof c === 'object') : [];
    return list.slice().sort((a, b) => this._scanNum(a.number) - this._scanNum(b.number));
  },

  // The server's own words for a refused request, whatever shape the answer has
  // (a sentence, a list of field messages, or nothing readable at all).
  _scanErrorText(body, status) {
    const detail = body && body.detail;
    if (typeof detail === 'string' && detail) return this._scanText(detail);
    if (Array.isArray(detail)) {
      const msgs = detail.map(d => (d && typeof d.msg === 'string') ? d.msg : '').filter(Boolean);
      if (msgs.length) return this._scanText(msgs.join('; '));
    }
    if (detail && typeof detail === 'object' && typeof detail.detail === 'string' && detail.detail) {
      return this._scanText(detail.detail);
    }
    if (status === 401 || status === 403) return 'administrator sign-in is needed';
    return `the system answered with error ${status}`;
  },

  // Job id from a start answer; also accepts it one level down, inside "detail".
  _scanJobIdFrom(body) {
    if (!body || typeof body !== 'object') return null;
    const candidates = [body.job_id, body.detail && typeof body.detail === 'object' ? body.detail.job_id : null];
    for (const c of candidates) {
      if ((typeof c === 'string' || typeof c === 'number') && String(c)) return String(c);
    }
    return null;
  },

  // Targets for a scan: the ticked networks plus whatever was typed (commas, spaces or
  // new lines between entries), each once.
  _scanBuildTargets(checkedCidrs, freeText) {
    const typed = String(freeText ?? '').split(/[\s,;]+/).map(t => t.trim()).filter(Boolean);
    return Array.from(new Set([...(checkedCidrs || []), ...typed]));
  },

  // Request body for "start scan", or { error } when the form cannot be sent as it is.
  _scanStartBody(checkedCidrs, freeText, username, password, readCameras, networksKnown) {
    const targets = this._scanBuildTargets(checkedCidrs, freeText);
    const user = String(username ?? '').trim();
    const pass = String(password ?? '');
    if (pass && !user) return { error: 'Type the user name that belongs to this password.', field: 'scan-user' };
    // With a network list on the page an empty choice is a mistake. Without one (it could
    // not be loaded) no targets are sent and the server scans this machine's networks.
    if (!targets.length && networksKnown) return { error: 'Tick at least one network, or type an address.', field: 'scan-target' };
    const body = {};
    if (targets.length) body.targets = targets;
    if (user) body.username = user;
    if (pass) body.password = pass;
    // The chosen word is always sent, "auto" too: left out, the server would use the setting
    // in its own file, which need not be what this page shows as chosen.
    if (['auto', 'all', 'none'].includes(readCameras)) body.read_cameras = readCameras;
    return { body };
  },

  // A network in the form a.b.c.d/n as { start, end } (first and last address as numbers),
  // or null when the text is something else.
  _scanCidrRange(cidr) {
    const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\/(\d{1,2})$/.exec(String(cidr ?? '').trim());
    if (!m) return null;
    const parts = m.slice(1, 5).map(Number);
    const prefix = Number(m[5]);
    if (parts.some(v => v > 255) || prefix > 32) return null;
    const size = 2 ** (32 - prefix);
    const address = ((parts[0] * 256 + parts[1]) * 256 + parts[2]) * 256 + parts[3];
    const start = address - (address % size);
    return { start, end: start + size - 1 };
  },

  // How many addresses a scan of these networks touches. The server offers networks that
  // lie inside each other (the machine's own network and a route that contains it) and
  // counts every address once; adding up the networks would count those twice. Two networks
  // either lie inside each other or do not touch, so a network inside another one of the
  // list is simply left out.
  _scanAddressTotal(networks) {
    const list = (Array.isArray(networks) ? networks : []).filter(n => n && typeof n === 'object');
    const ranges = list.map(n => this._scanCidrRange(n.cidr));
    let total = 0;
    list.forEach((net, i) => {
      const mine = ranges[i];
      const covered = !!mine && ranges.some((other, j) => {
        if (!other || j === i || other.start > mine.start || other.end < mine.end) return false;
        // The same network listed twice counts once: the earlier one stays.
        return other.start < mine.start || other.end > mine.end || j < i;
      });
      if (!covered) total += this._scanNum(net.addresses);
    });
    return total;
  },

  _scanPhaseText(job) {
    if (!job) return '';
    if (job.state === 'done') return 'Scan finished';
    if (job.state === 'cancelled') return 'Scan cancelled';
    if (job.state === 'failed') return 'Scan failed';
    const known = this.SCAN_PHASE_LABELS[job.phase];
    if (known) return `${known}…`;
    return job.phase ? `Working (${this._scanText(job.phase)})…` : 'Working…';
  },

  _scanElapsedText(job) {
    if (!job) return '';
    const elapsed = Math.round(this._scanNum(job.elapsed_sec));
    const limit = Math.round(this._scanNum(job.deadline_sec));
    return limit ? `${elapsed} s of at most ${limit} s` : `${elapsed} s`;
  },

  // Position of the progress bar in percent. Each phase owns a slice of the bar; `floor`
  // is the last position shown, so the bar never jumps back when a phase changes.
  _scanProgressPct(job, floor) {
    const base = this._scanNum(floor);
    if (!job) return base;
    if (job.state === 'done') return 100;
    const p = job.progress || {};
    const part = (done, total) => {
      const t = this._scanNum(total);
      return t > 0 ? Math.min(1, this._scanNum(done) / t) : 0;
    };
    let pct = base;
    if (job.state === 'running') {
      if (job.phase === 'find') pct = 40 * part(p.hosts_swept, p.hosts_total);
      else if (job.phase === 'identify') pct = 40 + 20 * part(p.devices_identified, p.devices_found);
      else if (job.phase === 'read') pct = 60 + 35 * part(p.devices_read, p.devices_to_read);
      else if (job.phase === 'link') pct = 97;
    }
    return Math.min(100, Math.round(Math.max(base, pct)));
  },

  _scanCountsText(job) {
    const p = (job && job.progress) || {};
    const parts = [];
    const total = this._scanNum(p.hosts_total);
    if (total) parts.push(`${this._scanNum(p.hosts_swept)} of ${this._scanPlural(total, 'address', 'addresses')} checked`);
    parts.push(`${this._scanPlural(this._scanNum(p.devices_found), 'device', 'devices')} found`);
    const toRead = this._scanNum(p.devices_to_read);
    if (toRead) parts.push(`${this._scanNum(p.devices_read)} of ${toRead} read`);
    return parts.join(' · ');
  },

  _scanSummaryText(job) {
    const s = job && job.summary;
    if (!s || typeof s !== 'object') return '';
    const parts = [
      this._scanPlural(this._scanNum(s.recorders), 'recorder', 'recorders'),
      this._scanPlural(this._scanNum(s.cameras), 'camera', 'cameras'),
      this._scanPlural(this._scanNum(s.channels), 'channel', 'channels'),
      `${this._scanNum(s.online)} online`,
      `${this._scanNum(s.already_added)} already added`,
    ];
    const attention = this._scanNum(s.need_attention);
    if (attention) parts.push(attention === 1 ? '1 needs attention' : `${attention} need attention`);
    return parts.join(' · ');
  },

  // Sorts the found devices into the three lists of the page.
  //  recorders    – recorders that were read (their channels are the cameras to add)
  //  cameraGroups – single cameras, grouped by model
  //  folded       – cameras that are a channel of a found recorder: counted, not listed,
  //                 so the same camera is never offered twice
  //  attention    – devices the scan could not read, with the reason
  _scanGroupDevices(devices) {
    const list = (Array.isArray(devices) ? devices : []).filter(d => d && typeof d === 'object');
    const out = { recorders: [], cameraGroups: [], folded: [], attention: [] };
    const recorderNames = new Map();
    for (const dev of list) {
      if (dev.kind === 'recorder') recorderNames.set(String(dev.ip), dev.name || dev.model || '');
    }
    const byModel = new Map();
    const foldedBy = new Map();
    for (const dev of list) {
      const hasChannels = Array.isArray(dev.channels) && dev.channels.length > 0;
      const attention = this.SCAN_ATTENTION_STATES.includes(dev.state);
      if (dev.kind === 'recorder') {
        if (hasChannels || !attention) out.recorders.push(dev);
        if (attention) out.attention.push(dev);
        continue;
      }
      if (dev.behind_recorder && typeof dev.behind_recorder === 'object') {
        const recIp = String(dev.behind_recorder.ip ?? '');
        foldedBy.set(recIp, (foldedBy.get(recIp) || 0) + 1);
        continue;
      }
      if (hasChannels || (dev.kind === 'camera' && !attention)) {
        const model = String(dev.model || '');
        if (!byModel.has(model)) byModel.set(model, []);
        byModel.get(model).push(dev);
      }
      if (attention || (!hasChannels && dev.kind !== 'camera')) out.attention.push(dev);
    }
    out.recorders.sort((a, b) => this._scanByIp(a, b));
    out.attention.sort((a, b) => this._scanByIp(a, b));
    for (const model of Array.from(byModel.keys()).sort()) {
      out.cameraGroups.push({ model, devices: byModel.get(model).sort((a, b) => this._scanByIp(a, b)) });
    }
    for (const recIp of Array.from(foldedBy.keys()).sort((a, b) => this._scanByIp({ ip: a }, { ip: b }))) {
      out.folded.push({ recorderIp: recIp, recorderName: recorderNames.get(recIp) || '', count: foldedBy.get(recIp) });
    }
    return out;
  },

  // What the page says for one answer of "Add selected". `local_*` are set by this page
  // (nothing was sent, or the server left the row out of its answer).
  _scanResultView(result, ch) {
    if (!result) return null;
    const detail = this._scanText(result.detail || '');
    const withDetail = (lead, fallback) => (detail ? `${lead}: ${detail}` : fallback);
    switch (result.status) {
      case 'added':
        return { text: 'Added', kind: 'ok' };
      case 'exists': {
        const known = ch && ch.configured_as ? `Already added as ${this._scanText(ch.configured_as)}` : 'Already added';
        return { text: withDetail('Already added', known), kind: 'info' };
      }
      case 'name_taken':
        return { text: withDetail('Name taken', 'Name taken: another camera has this name. Change it and add again.'), kind: 'err' };
      case 'invalid':
        return { text: withDetail('Invalid', 'Invalid: this name or channel cannot be used.'), kind: 'err' };
      case 'not_found':
        return { text: withDetail('Not found', 'Not found in this scan. Scan again.'), kind: 'err' };
      case 'local_empty':
        return { text: 'Type a name first.', kind: 'err' };
      case 'local_missing':
        return { text: 'The system gave no answer for this camera.', kind: 'err' };
      default:
        return { text: withDetail('Not added', `Not added (${this._scanText(result.status)})`), kind: 'err' };
    }
  },

  // Everything one channel row shows, worked out from the scan result and from what the
  // user did on this page (ticked, renamed, added).
  _scanChannelView(dev, ch, label) {
    const s = this._scan;
    const key = this._scanKey(dev.ip, ch.number);
    const result = s.results.get(key) || null;
    const justAdded = result && result.status === 'added';
    const addedAs = justAdded ? (result.name || s.names.get(key) || ch.suggested_name || '') : (ch.configured_as || '');
    const hasStream = typeof ch.stream_path === 'string' && ch.stream_path !== '';
    const locked = !!addedAs || (result && result.status === 'exists');
    const selectable = !locked && hasStream;
    const badges = [];
    if (ch.online === true) badges.push({ text: 'Online', cls: 'badge-green' });
    else if (ch.online === false) badges.push({ text: 'Offline', cls: 'badge-red' });
    if (addedAs) badges.push({ text: `Already added as ${this._scanText(addedAs)}`, cls: 'badge-neutral' });
    if (ch.name_source === 'default' || ch.name_source === 'none') {
      badges.push({ text: dev.kind === 'recorder' ? 'No name on recorder' : 'No name on camera', cls: 'badge-amber' });
    }
    if (!hasStream && !addedAs) badges.push({ text: 'No stream read', cls: 'badge-neutral' });
    const details = [ch.camera_ip && ch.camera_ip !== dev.ip ? ch.camera_ip : '', ch.codec, ch.resolution]
      .filter(Boolean).map(v => this._scanText(v)).join(' · ');
    let inputValue = s.names.has(key) ? s.names.get(key) : (ch.suggested_name || '');
    if (addedAs) inputValue = addedAs;
    return {
      key,
      label,
      name: this._scanText(ch.name || ''),
      details,
      badges,
      selectable,
      online: ch.online === true,
      // Only a channel the device reports as offline. Many devices do not say whether a
      // channel is online (online is null): those are not "offline".
      offline: ch.online === false,
      checked: selectable && s.selected.has(key),
      inputValue: this._scanText(inputValue),
      location: this._locLabel(addedAs ? this._loc.cameras[addedAs] : s.locations.get(key)),
      result: this._scanResultView(result, ch),
      nameProblem: !!result && (result.status === 'name_taken' || result.status === 'invalid' || result.status === 'local_empty'),
      search: [label, ch.name, ch.suggested_name, addedAs, dev.ip, ch.camera_ip, dev.model, dev.name]
        .filter(Boolean).map(v => this._scanText(v)).join(' ').toLowerCase(),
    };
  },

  // Items for "Add selected": every ticked row that can still be added. A row without a
  // name is not sent; it is reported back so the row can say "Type a name first."
  _scanCollectItems() {
    const s = this._scan;
    const items = [];
    const emptyKeys = [];
    for (const key of s.selected) {
      const entry = s.index.get(key);
      if (!entry) continue;
      const view = this._scanChannelView(entry.dev, entry.ch, '');
      if (!view.selectable) continue;
      const name = String(s.names.has(key) ? s.names.get(key) : (entry.ch.suggested_name || '')).trim();
      if (!name) { emptyKeys.push(key); continue; }
      items.push({ ip: entry.dev.ip, channel: entry.ch.number, name });
    }
    return { items, emptyKeys };
  },

  // Stores the server's answer per row and counts it for the summary message.
  _scanApplyAddResults(sentItems, results) {
    const s = this._scan;
    const tally = { added: 0, exists: 0, failed: 0 };
    const answered = new Set();
    for (const r of (Array.isArray(results) ? results : [])) {
      if (!r || typeof r !== 'object') continue;
      const key = this._scanKey(r.ip, r.channel);
      answered.add(key);
      s.results.set(key, { status: String(r.status ?? ''), detail: r.detail || '', name: r.name || '' });
      if (r.status === 'added') { tally.added++; s.selected.delete(key); }
      else if (r.status === 'exists') { tally.exists++; s.selected.delete(key); }
      else tally.failed++;
    }
    for (const item of sentItems) {
      const key = this._scanKey(item.ip, item.channel);
      if (answered.has(key)) continue;
      s.results.set(key, { status: 'local_missing', detail: '', name: item.name });
      tally.failed++;
    }
    return tally;
  },

  // ── Talking to the server ─────────────────────────────────────

  // One request with a hard time limit that also covers reading the answer. Returns
  // { ok, status, body }; body is null when the answer is not JSON. Throws an Error with a
  // plain sentence when the server cannot be reached or does not answer in time.
  async _scanRequest(method, url, payload, timeoutMs) {
    const limit = timeoutMs || this.SCAN_REQUEST_TIMEOUT_MS;
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), limit);
    const options = { method, signal: ctl.signal };
    if (payload !== undefined) {
      options.headers = { 'Content-Type': 'application/json' };
      options.body = JSON.stringify(payload);
    }
    try {
      const res = await this._authFetch(url, options);
      let body = null;
      try {
        body = await res.json();
      } catch (e) {
        // An error page without JSON still has a status the caller reports; only a
        // time-out while reading must not be mistaken for an empty answer.
        if (e && e.name === 'AbortError') throw e;
      }
      return { ok: res.ok, status: res.status, body };
    } catch (e) {
      if (e && e.name === 'AbortError') throw new Error(`the system did not answer within ${Math.round(limit / 1000)} s`);
      throw new Error(e && e.message ? e.message : 'the system could not be reached');
    } finally {
      clearTimeout(timer);
    }
  },

  // True while the scanner tab is on screen. Checked before every poll, so the polling
  // ends by itself whichever way the panel or the tab was left.
  _scanTabVisible() {
    const panel = document.getElementById('settings-panel');
    const tab = document.getElementById('stab-scanner');
    if (!panel || !tab) return false;
    if (panel.hasAttribute('hidden') || panel.style.display === 'none') return false;
    return tab.classList.contains('active');
  },

  _scanStoreJobId(jobId) {
    try {
      if (jobId) sessionStorage.setItem(this.SCAN_JOB_STORE_KEY, jobId);
      else sessionStorage.removeItem(this.SCAN_JOB_STORE_KEY);
    } catch (e) {
      // Storage can be switched off in the browser. The scan still works; only finding
      // it again after a page reload then needs "Start scan" (the server answers with the
      // running job).
      console.warn('Scan: job id could not be stored:', e);
    }
  },

  _scanStoredJobId() {
    try {
      return sessionStorage.getItem(this.SCAN_JOB_STORE_KEY) || null;
    } catch (e) {
      console.warn('Scan: stored job id could not be read:', e);
      return null;
    }
  },

  // Forget what the user did with the previous job's rows (a new job has new rows).
  _scanResetRows() {
    const s = this._scan;
    s.job = null;
    s.lastSig = null;
    s.pct = 0;
    s.failures = 0;
    s.index = new Map();
    s.selected = new Set();
    s.names = new Map();
    s.locations = new Map();
    s.results = new Map();
    s.open = new Map();
  },

  // ── Live picture of one channel ───────────────────────────────
  // One picture at a time. The answer is a row of JPEGs, each with its length in front (four
  // bytes, big endian); it is read here and not by an <img>, because the request needs the
  // sign-in header and the server's reason has to be shown when no picture comes.

  _scanView: { ctl: null, key: null, src: null },

  _scanViewClose() {
    const v = this._scanView;
    if (v.ctl) v.ctl.abort();                    // the server then lets go of the camera
    if (v.src) URL.revokeObjectURL(v.src);
    this._scanView = { ctl: null, key: null, src: null };
    const box = document.getElementById('scan-view');
    if (box) box.hidden = true;
    document.getElementById('scan-view-img')?.removeAttribute('src');
  },

  _scanViewNote(text, again) {
    const note = document.getElementById('scan-view-note');
    if (note) { note.textContent = text; note.hidden = !text; }
    const btn = document.getElementById('btn-scan-view-again');
    if (btn) btn.hidden = !again;
  },

  async _scanViewOpen(key) {
    const s = this._scan;
    const entry = s.index.get(key);
    if (!entry || !s.jobId) return;
    this._scanViewClose();
    const { dev, ch } = entry;
    const v = { ctl: new AbortController(), key, src: null };
    this._scanView = v;
    const title = document.getElementById('scan-view-title');
    if (title) title.textContent = this._scanText(`${ch.name || ch.suggested_name || 'No name'} · ${dev.ip} · CH ${ch.number}`);
    this._scanViewNote('Connecting to the camera…', false);
    document.getElementById('scan-view').hidden = false;
    let message = '';
    try {
      const query = `ip=${encodeURIComponent(dev.ip)}&channel=${encodeURIComponent(ch.number)}`;
      const res = await this._authFetch(`/api/scanner/scans/${encodeURIComponent(s.jobId)}/preview?${query}`, { signal: v.ctl.signal });
      if (res.ok) {
        await this._scanViewRead(v, res.body.getReader());
        message = 'The live picture has stopped.';
      } else {
        const body = await res.json().catch(() => null);   // an error page without JSON: its status is shown
        message = this._scanErrorText(body, res.status);
      }
    } catch (e) {
      message = 'The live picture was interrupted.';
    }
    if (this._scanView === v) this._scanViewNote(message, true);
  },

  async _scanViewRead(v, reader) {
    let data = new Uint8Array(0);
    for (;;) {
      const { done, value } = await reader.read();
      if (done || this._scanView !== v) return;
      const joined = new Uint8Array(data.length + value.length);
      joined.set(data);
      joined.set(value, data.length);
      data = joined;
      let picture = null;                        // of several that came together only the newest is shown
      while (data.length >= 4) {
        const size = new DataView(data.buffer, data.byteOffset).getUint32(0);
        if (data.length < 4 + size) break;
        picture = data.slice(4, 4 + size);
        data = data.slice(4 + size);
      }
      if (picture) this._scanViewShow(v, picture);
    }
  },

  _scanViewShow(v, picture) {
    const img = document.getElementById('scan-view-img');
    if (!img) return;
    const old = v.src;
    v.src = URL.createObjectURL(new Blob([picture], { type: 'image/jpeg' }));
    img.src = v.src;
    if (old) URL.revokeObjectURL(old);
    this._scanViewNote('', false);
  },

  // Show the job with this id and follow it until it ends.
  _scanAttach(jobId) {
    const s = this._scan;
    if (jobId !== s.jobId) {
      this._scanViewClose();
      this._scanResetRows();
      const list = document.getElementById('scan-results');
      if (list) this._scanFill(list, []);
      const wrap = document.getElementById('scan-results-wrap');
      if (wrap) wrap.hidden = true;
    }
    s.jobId = jobId;
    this._scanStoreJobId(jobId);
    this._scanStartPolling();
  },

  _scanStartPolling() {
    const s = this._scan;
    this._scanStopPolling();
    s.polling = true;
    s.failures = 0;
    this._scanUpdateControls();
    this._scanPollOnce(s.pollGen);
  },

  _scanStopPolling() {
    const s = this._scan;
    s.pollGen++;
    s.polling = false;
    if (s.timer !== null) {
      clearTimeout(s.timer);
      s.timer = null;
    }
  },

  // One poll. `gen` is the polling round this call belongs to; when the round was stopped
  // while the request was on its way, the answer is dropped and nothing is scheduled.
  async _scanPollOnce(gen) {
    try {
      await this._scanPollStep(gen);
    } catch (e) {
      // A fault in this page's own code while drawing: stop cleanly and say so, instead
      // of leaving the page on "Scanning…" with nothing behind it.
      console.error('Scan: showing the scan state failed:', e);
      if (gen !== this._scan.pollGen) return;
      this._scanStopPolling();
      this._scanSetStatus(`The scan state could not be shown (${e && e.message ? e.message : e}).`, 'err');
      this._scanUpdateControls();
    }
  },

  async _scanPollStep(gen) {
    const s = this._scan;
    if (gen !== s.pollGen) return;
    s.timer = null;
    if (!s.jobId || !this._scanTabVisible()) {
      this._scanStopPolling();
      this._scanUpdateControls();
      return;
    }
    let res = null;
    let failure = '';
    try {
      res = await this._scanRequest('GET', `/api/scanner/scans/${encodeURIComponent(s.jobId)}`);
    } catch (e) {
      failure = e.message;
    }
    if (gen !== s.pollGen) return;
    if (res && res.status === 404) {
      this._scanJobGone();
      return;
    }
    if (res && (!res.ok || !res.body || typeof res.body !== 'object')) {
      failure = this._scanErrorText(res.body, res.status);
    }
    if (failure || !res) {
      this._scanPollFailed(gen, failure || 'no answer');
      return;
    }
    // Take away a "no answer, trying again" note once an answer is there; other notes
    // (for example after "Add selected") stay.
    if (s.failures > 0) this._scanSetStatus('');
    s.failures = 0;
    this._scanApplyJob(res.body);
    if (res.body.state === 'running') {
      s.timer = setTimeout(() => this._scanPollOnce(gen), this.SCAN_POLL_MS);
    } else {
      this._scanStopPolling();
      this._scanUpdateControls();
    }
  },

  // True when the page knows of a scan it is not following and that may still be running:
  // contact was lost, either while its rows were on the page or (after a reload) before
  // the first answer came. "Start scan" then shows that scan instead of starting another.
  _scanCanResume() {
    const s = this._scan;
    return !s.polling && !!s.jobId && (!s.job || s.job.state === 'running');
  },

  // A poll got no usable answer: try again a few times, then stop asking and say so.
  _scanPollFailed(gen, reason) {
    const s = this._scan;
    s.failures++;
    if (s.failures >= this.SCAN_MAX_POLL_FAILURES) {
      this._scanStopPolling();
      // _scanUpdateControls turns the start button into "Show scan again" (see _scanCanResume).
      this._scanSetStatus(`Lost contact with the scan (${reason}). Press "Show scan again" to retry.`, 'err');
      this._scanUpdateControls();
      return;
    }
    this._scanSetStatus(`No answer (${reason}); trying again…`, 'err');
    s.timer = setTimeout(() => this._scanPollOnce(gen), this.SCAN_POLL_MS);
  },

  // The server keeps finished scans only for a while; this one is no longer there.
  _scanJobGone() {
    const s = this._scan;
    const hadRows = !!s.job;
    this._scanStopPolling();
    s.jobId = null;
    this._scanStoreJobId(null);
    if (hadRows) {
      const wasRunning = s.job.state === 'running';
      s.job = { ...s.job, state: wasRunning ? 'failed' : s.job.state };
      // The progress block must stop saying "Reading names…" for a scan that is gone.
      if (wasRunning) this._scanRenderProgress(s.job);
      this._scanSetStatus('The system no longer keeps this scan. Start a new one to add cameras.', 'err');
    } else {
      this._scanSetStatus('');
    }
    this._scanUpdateControls();
  },

  _scanApplyJob(job) {
    const s = this._scan;
    s.job = job;
    this._scanRenderProgress(job);
    this._scanRenderResults(job, false);
    this._scanUpdateControls();
  },

  // ── Actions ───────────────────────────────────────────────────

  // Called when the "Scan Cameras" tab is shown (and when Settings opens on that tab).
  _openScannerTab() {
    const s = this._scan;
    this._scanUpdateControls();
    this._scanGuard(this._scanLoadNetworks(), 'Loading the networks');
    if (!s.jobId) s.jobId = this._scanStoredJobId();
    // A job that was running when the page was left (or reloaded) is followed again;
    // a finished one that is still on the page is left as it is.
    if (this._scanCanResume()) this._scanStartPolling();
  },

  // Called when the Settings panel closes: stop asking, and do not leave a typed login
  // sitting in the page.
  _scanPanelClosed() {
    this._scanStopPolling();
    this._scanViewClose();
    for (const id of ['scan-user', 'scan-pass']) {
      const el = document.getElementById(id);
      if (el) el.value = '';
    }
    this._scanUpdateControls();
  },

  async _scanLoadNetworks() {
    const s = this._scan;
    let res = null;
    let failure = '';
    try {
      res = await this._scanRequest('GET', '/api/scanner/networks');
    } catch (e) {
      failure = e.message;
    }
    if (res && (!res.ok || !res.body || !Array.isArray(res.body.networks))) {
      failure = this._scanErrorText(res.body, res.status);
    }
    if (failure) {
      s.networks = [];
      s.limit = 0;
      s.netError = failure;
    } else {
      s.networks = res.body.networks.filter(n => n && typeof n.cidr === 'string' && n.cidr);
      s.limit = this._scanNum(res.body.limit);
      s.netError = '';
    }
    this._scanRenderNetworks();
  },

  _scanNetIsChecked(net) {
    const s = this._scan;
    return s.netChecked.has(net.cidr) ? s.netChecked.get(net.cidr) : net.selected !== false;
  },

  _scanCheckedCidrs() {
    return this._scan.networks.filter(n => this._scanNetIsChecked(n)).map(n => n.cidr);
  },

  async _scanStart() {
    const s = this._scan;
    if (s.starting || s.polling) return;
    // The page lost contact with a scan that may still be running: show it again
    // instead of starting a second one.
    if (this._scanCanResume()) {
      this._scanSetStatus('');
      this._scanStartPolling();
      return;
    }
    const form = this._scanStartBody(
      this._scanCheckedCidrs(),
      document.getElementById('scan-target')?.value,
      document.getElementById('scan-user')?.value,
      document.getElementById('scan-pass')?.value,
      document.getElementById('scan-read-cameras')?.value,
      s.networks.length > 0,
    );
    if (form.error) {
      this._scanSetStatus(form.error, 'err');
      document.getElementById(form.field)?.focus();
      return;
    }
    s.starting = true;
    this._scanUpdateControls();
    this._scanSetStatus('Starting…');
    let res = null;
    let failure = '';
    try {
      res = await this._scanRequest('POST', '/api/scanner/scans', form.body);
    } catch (e) {
      failure = e.message;
    }
    s.starting = false;
    const jobId = res ? this._scanJobIdFrom(res.body) : null;
    if (res && res.ok && jobId) {
      this._scanSetStatus('');
      this._scanAttach(jobId);
    } else if (res && res.status === 409 && jobId) {
      // Only one scan runs at a time. Somebody (or this page before a reload) already
      // started one: show that one.
      this._toast('A scan is already running. Showing it.');
      this._scanSetStatus('');
      this._scanAttach(jobId);
    } else {
      let reason = failure || 'no answer';
      if (res && res.ok) reason = 'the answer of the system had no job number';
      else if (res) reason = this._scanErrorText(res.body, res.status);
      this._scanSetStatus(`Scan not started: ${reason}`, 'err');
      this._scanUpdateControls();
    }
  },

  async _scanCancel() {
    const s = this._scan;
    if (!s.jobId || s.cancelling) return;
    s.cancelling = true;
    this._scanUpdateControls();
    const gen = s.pollGen;
    let res = null;
    let failure = '';
    try {
      res = await this._scanRequest('POST', `/api/scanner/scans/${encodeURIComponent(s.jobId)}/cancel`, {});
    } catch (e) {
      failure = e.message;
    }
    s.cancelling = false;
    if (res && !res.ok) failure = this._scanErrorText(res.body, res.status);
    if (failure) {
      this._scanSetStatus(`Cancel failed: ${failure}`, 'err');
    } else if (gen === s.pollGen && res && res.body && typeof res.body === 'object' && res.body.state) {
      // Same polling round as when Cancel was pressed: show the answer at once. The
      // running poll then sees the ended job and stops itself.
      this._scanApplyJob(res.body);
    }
    this._scanUpdateControls();
  },

  // "Clear": take the result off the page and forget the job.
  _scanClear() {
    const s = this._scan;
    if (s.polling) return;
    this._scanViewClose();
    s.jobId = null;
    this._scanStoreJobId(null);
    this._scanResetRows();
    const list = document.getElementById('scan-results');
    if (list) this._scanFill(list, []);
    for (const id of ['scan-results-wrap', 'scan-progress-wrap']) {
      const el = document.getElementById(id);
      if (el) el.hidden = true;
    }
    const filter = document.getElementById('scan-filter');
    if (filter) filter.value = '';
    this._scanSetStatus('');
    this._scanUpdateControls();
  },

  // The rows a "select" button acts on: all of them, or with `scope` (one block) the rows
  // inside it. While a search text is typed only the rows it shows count: a button must
  // never tick rows the person cannot see.
  _scanSelectableKeys(scope) {
    const s = this._scan;
    const searching = (document.getElementById('scan-filter')?.value || '').trim() !== '';
    const root = scope || document.getElementById('scan-results');
    if ((!scope && !searching) || !root) return Array.from(s.index.keys());
    return Array.from(root.querySelectorAll('.scan-ch-row'))
      .filter(row => !(searching && row.hidden))
      .map(row => row.dataset.scanKey);
  },

  // Tick every row that is not offline and not yet a camera of this system. A channel whose
  // device does not report whether it is online is ticked too: for such a device (many
  // recorders) nothing would ever be ticked otherwise.
  _scanSelectNew(scope) {
    const s = this._scan;
    let ticked = 0;
    for (const key of this._scanSelectableKeys(scope)) {
      const entry = s.index.get(key);
      if (!entry) continue;
      const view = this._scanChannelView(entry.dev, entry.ch, '');
      if (view.selectable && !view.offline) { s.selected.add(key); ticked++; }
    }
    this._scanSyncChecks();
    if (!ticked) this._toast('Nothing to select: every channel shown is offline or already added.');
  },

  _scanSelectNone() {
    this._scan.selected = new Set();
    this._scanSyncChecks();
  },

  async _scanAddSelected() {
    const s = this._scan;
    if (s.adding || !s.jobId || !s.job) return;
    const { items, emptyKeys } = this._scanCollectItems();
    for (const key of emptyKeys) s.results.set(key, { status: 'local_empty', detail: '', name: '' });
    if (!items.length) {
      this._scanRenderResults(s.job, true);
      this._toast(emptyKeys.length ? 'Type a name for the ticked cameras first.' : 'Tick the cameras to add first.');
      return;
    }
    s.adding = true;
    this._scanUpdateControls();
    let res = null;
    let failure = '';
    try {
      res = await this._scanRequest('POST', `/api/scanner/scans/${encodeURIComponent(s.jobId)}/add`, { items }, this.SCAN_ADD_TIMEOUT_MS);
    } catch (e) {
      failure = e.message;
    }
    s.adding = false;
    if (res && res.status === 404) failure = 'the system no longer keeps this scan; scan again';
    else if (res && (!res.ok || !res.body || !Array.isArray(res.body.results))) failure = this._scanErrorText(res.body, res.status);
    if (failure || !res) {
      failure = failure || 'no answer';
      // Nothing is known about the single rows: say so once, leave the ticks as they are.
      this._scanSetStatus(`Cameras not added: ${failure}`, 'err');
      this._toast(`Cameras not added: ${failure}`);
    } else {
      const tally = this._scanApplyAddResults(items, res.body.results);
      const parts = [`${tally.added} added`];
      if (tally.exists) parts.push(`${tally.exists} already there`);
      if (tally.failed) parts.push(`${tally.failed} not added (see the rows)`);
      const locationFault = await this._scanSaveLocations();
      // The server matched the others by name; show what it found.
      if (tally.added && this._loc.list.length) await this._locLoad().catch(e => console.error('Locations:', e));
      if (locationFault) parts.push(`locations not saved (${locationFault}); set them in the Cameras tab`);
      this._scanSetStatus(parts.join(', ') + '.', tally.failed || locationFault ? 'err' : 'ok');
      this._toast(parts.join(', '));
      const twice = res.body.results.filter(r => r && (r.status === 'exists' || r.status === 'name_taken'))
        .map(r => ({ name: this._scanText(r.name), camera: this._scanText(r.configured_as), detail: this._scanText(r.detail),
                     reason: r.status === 'exists' ? 'stream' : 'name' }));
      if (twice.length) this._showDuplicates(twice);
    }
    if (s.job) this._scanRenderResults(s.job, true);
    this._scanUpdateControls();
    if (!failure && res) await this._scanRefreshJob();
  },

  // After "Add selected" the server's job knows which channels are cameras now. Fetch it
  // once, so the counts on the page ("N already added") follow. When this fails nothing on
  // the page changes: the rows already show the answer for each camera.
  async _scanRefreshJob() {
    const s = this._scan;
    if (!s.jobId || s.polling) return;
    const jobId = s.jobId;
    const gen = s.pollGen;
    let res = null;
    try {
      res = await this._scanRequest('GET', `/api/scanner/scans/${encodeURIComponent(jobId)}`);
    } catch (e) {
      console.warn('Scan: the counts could not be refreshed after adding:', e && e.message ? e.message : e);
      return;
    }
    if (gen !== s.pollGen || jobId !== s.jobId) return;
    if (res.status === 404) {
      this._scanJobGone();
      return;
    }
    if (!res.ok || !res.body || typeof res.body !== 'object' || !res.body.state) {
      console.warn('Scan: the counts could not be refreshed after adding:', this._scanErrorText(res.body, res.status));
      return;
    }
    this._scanApplyJob(res.body);
  },

  // "Scan this device with another login": put only this device in the form and move to
  // the login fields. The person types the login and presses Start; nothing is sent here.
  _scanPrefillDevice(ip) {
    const s = this._scan;
    for (const net of s.networks) s.netChecked.set(net.cidr, false);
    this._scanRenderNetworks();
    const target = document.getElementById('scan-target');
    if (target) target.value = ip;
    const pass = document.getElementById('scan-pass');
    if (pass) pass.value = '';
    const user = document.getElementById('scan-user');
    if (user) {
      user.value = '';
      user.scrollIntoView({ block: 'center' });
      user.focus();
    }
    this._scanSetStatus(`Type the login for ${this._scanText(ip)}, then press "Start scan". Only this device is scanned; the list below is replaced by the new result.`);
  },

  // ── Drawing ───────────────────────────────────────────────────

  // New element with its text set as text (never as HTML).
  _scanEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = this._scanText(text);
    return el;
  },

  // Empties `parent` and puts `children` in. Only elements built by this page go in.
  _scanFill(parent, children) {
    parent.textContent = '';
    for (const child of children) parent.appendChild(child);
  },

  // Starts one of the page's actions; a fault inside it is shown, not lost.
  _scanGuard(promise, what) {
    Promise.resolve(promise).catch(e => {
      console.error(`Scan: ${what} failed:`, e);
      this._scanSetStatus(`${what} failed on this page: ${e && e.message ? e.message : e}`, 'err');
    });
  },

  _scanSetStatus(text, kind) {
    const el = document.getElementById('scan-status');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('is-error', kind === 'err');
    el.classList.toggle('is-ok', kind === 'ok');
  },

  // Buttons follow the state: what can be pressed now, and what it will do.
  _scanUpdateControls() {
    const s = this._scan;
    const start = document.getElementById('btn-scan-start');
    const cancel = document.getElementById('btn-scan-cancel');
    const clear = document.getElementById('btn-scan-clear');
    const add = document.getElementById('btn-scan-add');
    if (start) {
      start.disabled = s.starting || s.polling;
      start.textContent = s.starting ? 'Starting…' : (s.polling ? 'Scanning…' : (this._scanCanResume() ? 'Show scan again' : 'Start scan'));
    }
    if (cancel) {
      cancel.hidden = !(s.polling && s.jobId);
      cancel.disabled = s.cancelling;
      cancel.textContent = s.cancelling ? 'Cancelling…' : 'Cancel';
    }
    if (clear) clear.disabled = s.polling;
    const count = this._scanSelectedCount();
    const countEl = document.getElementById('scan-selected-count');
    if (countEl) countEl.textContent = count ? `${count} selected` : '';
    if (add) {
      const running = !!s.job && s.job.state === 'running';
      add.disabled = s.adding || !s.jobId || !s.job || running || count === 0;
      add.textContent = s.adding ? 'Adding…' : (count ? `Add selected (${count})` : 'Add selected');
      add.title = running ? 'Cameras can be added when the scan has finished.' : '';
    }
  },

  _scanSelectedCount() {
    const s = this._scan;
    let count = 0;
    for (const key of s.selected) {
      const entry = s.index.get(key);
      if (entry && this._scanChannelView(entry.dev, entry.ch, '').selectable) count++;
    }
    return count;
  },

  // Make the tick boxes on the page match the remembered selection (no redraw needed).
  _scanSyncChecks() {
    const s = this._scan;
    const list = document.getElementById('scan-results');
    if (list) {
      for (const box of list.querySelectorAll('[data-scan-role="check"]')) {
        box.checked = !box.disabled && s.selected.has(box.dataset.scanKey);
      }
    }
    this._scanUpdateControls();
  },

  _scanRenderNetworks() {
    const s = this._scan;
    const list = document.getElementById('scan-net-list');
    if (!list) return;
    const rows = [];
    if (s.netError) {
      rows.push(this._scanEl('div', 'scan-net-note is-error',
        `The list of networks could not be loaded (${s.netError}). Type an address or range below, or start the scan to use this machine's networks.`));
    } else if (!s.networks.length) {
      rows.push(this._scanEl('div', 'scan-net-note', 'No network found on this machine. Type an address or range below.'));
    }
    for (const net of s.networks) {
      const row = this._scanEl('label', 'scan-net-item');
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.checked = this._scanNetIsChecked(net);
      box.dataset.scanNet = net.cidr;
      const source = this.SCAN_SOURCE_LABELS[net.source] || net.source || '';
      const meta = [net.interface, source, this._scanPlural(this._scanNum(net.addresses), 'address', 'addresses')]
        .filter(Boolean).map(v => this._scanText(v)).join(' · ');
      row.append(box, this._scanEl('span', 'scan-net-cidr', net.cidr), this._scanEl('span', 'scan-net-meta', meta));
      rows.push(row);
    }
    this._scanFill(list, rows);
    this._scanRenderNetTotal();
  },

  // Says how many addresses the ticked networks hold, and warns before the server has to
  // refuse a scan that is too large.
  _scanRenderNetTotal() {
    const s = this._scan;
    const el = document.getElementById('scan-net-total');
    if (!el) return;
    const total = this._scanAddressTotal(s.networks.filter(n => this._scanNetIsChecked(n)));
    const over = s.limit > 0 && total > s.limit;
    if (!s.networks.length) el.textContent = '';
    else if (over) el.textContent = `${total} addresses ticked: more than the ${s.limit} one scan may cover. Untick a network.`;
    else el.textContent = `${this._scanPlural(total, 'address', 'addresses')} ticked` + (s.limit ? ` (one scan may cover ${s.limit}).` : '.');
    el.classList.toggle('is-error', over);
  },

  _scanRenderProgress(job) {
    const s = this._scan;
    const wrap = document.getElementById('scan-progress-wrap');
    if (!wrap) return;
    wrap.hidden = false;
    wrap.classList.toggle('is-running', job.state === 'running');
    wrap.classList.toggle('is-failed', job.state === 'failed');
    this._setText('scan-phase', this._scanPhaseText(job));
    this._setText('scan-elapsed', this._scanElapsedText(job));
    this._setText('scan-counts', this._scanCountsText(job));
    s.pct = this._scanProgressPct(job, s.pct);
    const bar = document.getElementById('scan-progress-bar');
    if (bar) bar.style.width = `${s.pct}%`;
    document.getElementById('scan-progress')?.setAttribute('aria-valuenow', String(s.pct));
    const warnBox = document.getElementById('scan-warnings');
    if (warnBox) {
      const warnings = (Array.isArray(job.warnings) ? job.warnings : []).filter(w => typeof w === 'string' && w);
      this._scanFill(warnBox, warnings.map(w => this._scanEl('div', 'scan-warning', w)));
      warnBox.hidden = warnings.length === 0;
    }
  },

  // Draws the three groups. The list is rebuilt only when the devices changed (or `force`),
  // and what the user ticked, typed, unfolded and where the cursor was is put back.
  _scanRenderResults(job, force) {
    const s = this._scan;
    const list = document.getElementById('scan-results');
    const wrap = document.getElementById('scan-results-wrap');
    if (!list || !wrap) return;
    const devices = Array.isArray(job.devices) ? job.devices : [];
    this._setText('scan-count', this._scanSummaryText(job));
    const sig = JSON.stringify([job.state, devices]);
    if (!force && sig === s.lastSig) return;
    s.lastSig = sig;
    wrap.hidden = false;

    const groups = this._scanGroupDevices(devices);
    s.index = new Map();
    const sections = [];
    if (groups.recorders.length) {
      sections.push(this._scanBuildSection('Recorders', groups.recorders.length,
        groups.recorders.map(dev => this._scanBuildRecorder(dev))));
    }
    if (groups.cameraGroups.length || groups.folded.length) {
      const count = groups.cameraGroups.reduce((sum, g) => sum + g.devices.length, 0)
        + groups.folded.reduce((sum, f) => sum + f.count, 0);
      sections.push(this._scanBuildSection('Cameras', count, [
        ...groups.folded.map(f => this._scanBuildFoldedLine(f)),
        ...groups.cameraGroups.map(g => this._scanBuildCameraGroup(g)),
      ]));
    }
    if (groups.attention.length) {
      sections.push(this._scanBuildSection('Needs attention', groups.attention.length,
        groups.attention.map(dev => this._scanBuildAttentionRow(dev))));
    }
    if (!sections.length) {
      sections.push(this._scanEl('div', 'scan-empty', job.state === 'running'
        ? 'Nothing found yet…'
        : 'Nothing was found. Check the networks or the address, and that this machine can reach the cameras.'));
    }

    const focus = this._scanRememberFocus(list);
    const scrollTop = list.scrollTop;
    this._scanFill(list, sections);
    list.scrollTop = scrollTop;
    this._scanApplyFilter();
    this._scanRestoreFocus(list, focus);
    this._scanUpdateControls();
  },

  // Which row field has the cursor, so a redraw during typing does not take it away.
  _scanRememberFocus(list) {
    const el = document.activeElement;
    if (!el || !el.dataset || !el.dataset.scanRole || !list.contains(el)) return null;
    const focus = { key: el.dataset.scanKey, role: el.dataset.scanRole, start: null, end: null };
    if (focus.role === 'name') {
      focus.start = el.selectionStart;
      focus.end = el.selectionEnd;
    }
    return focus;
  },

  _scanRestoreFocus(list, focus) {
    if (!focus) return;
    for (const el of list.querySelectorAll('[data-scan-role]')) {
      if (el.dataset.scanKey !== focus.key || el.dataset.scanRole !== focus.role || el.disabled) continue;
      // Without scrolling: the list was just put back where the person had scrolled it to,
      // and focus() alone would jump back to this row on every redraw.
      el.focus({ preventScroll: true });
      if (focus.role === 'name' && focus.start !== null && typeof el.setSelectionRange === 'function') {
        el.setSelectionRange(focus.start, focus.end);
      }
      return;
    }
  },

  _scanBuildSection(title, count, children) {
    const section = this._scanEl('div', 'scan-group');
    section.append(this._scanEl('div', 'scan-group-title', `${title} (${count})`), ...children);
    return section;
  },

  // One block that can be folded: a header line and the rows under it.
  //  spec: { key, title, ip, meta: [text], badge: {text, cls} | null, message, rows: [el],
  //          defaultOpen, canSelect }
  _scanBuildItem(spec) {
    const s = this._scan;
    const open = s.open.has(spec.key) ? s.open.get(spec.key) : spec.defaultOpen;
    const item = this._scanEl('div', 'scan-item');
    item.dataset.scanItem = spec.key;
    item.dataset.scanOpen = open ? '1' : '0';

    const header = this._scanEl('div', 'scan-item-header');
    const toggle = this._scanEl('button', 'scan-toggle', open ? '▾' : '▸');
    toggle.type = 'button';
    toggle.dataset.scanAction = 'toggle';
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    toggle.setAttribute('aria-label', 'Show or hide the rows');
    header.append(toggle, this._scanEl('span', 'scan-dev-name', spec.title));
    if (spec.ip) header.append(this._scanEl('span', 'scan-ip', spec.ip));
    for (const text of spec.meta.filter(Boolean)) header.append(this._scanEl('span', 'scan-dev-meta', text));
    if (spec.badge) header.append(this._scanEl('span', `badge ${spec.badge.cls}`, spec.badge.text));
    if (spec.canSelect) {
      const pick = this._scanEl('button', 'btn-ghost scan-mini', 'Select online, not yet added');
      pick.type = 'button';
      pick.title = this.SCAN_SELECT_HINT;
      pick.dataset.scanAction = 'select-item';
      header.append(pick);
    }
    item.append(header);
    if (spec.message) item.append(this._scanEl('div', 'scan-dev-message', spec.message));

    const body = this._scanEl('div', 'scan-item-body');
    body.hidden = !open;
    body.append(...spec.rows);
    item.append(body);
    return item;
  },

  _scanBuildRecorder(dev) {
    const channels = this._scanSortedChannels(dev);
    const online = channels.filter(c => c.online === true).length;
    const added = channels.filter(c => c.configured_as).length;
    const counts = channels.length
      ? `${this._scanPlural(channels.length, 'channel', 'channels')} · ${online} online · ${added} already added`
      : 'no channels read';
    const rows = channels.map(ch => this._scanBuildChannelRow(dev, ch, `CH ${ch.number}`));
    return this._scanBuildItem({
      key: `rec:${dev.ip}`,
      title: dev.name || dev.model || 'Recorder',
      ip: dev.ip,
      meta: [[dev.vendor, dev.name ? dev.model : ''].filter(Boolean).join(' · '), counts,
        dev.login_label ? `read with ${dev.login_label}` : ''],
      badge: dev.state === 'read' ? null : this._scanStateBadge(dev.state),
      message: dev.state === 'read' ? '' : dev.message,
      rows,
      defaultOpen: true,
      canSelect: rows.length > 0,
    });
  },

  _scanBuildCameraGroup(group) {
    const rows = [];
    for (const dev of group.devices) {
      const channels = this._scanSortedChannels(dev);
      if (!channels.length) {
        rows.push(this._scanBuildUnreadCameraRow(dev));
        continue;
      }
      for (const ch of channels) {
        rows.push(this._scanBuildChannelRow(dev, ch, channels.length > 1 ? `${dev.ip} · CH ${ch.number}` : dev.ip));
      }
    }
    return this._scanBuildItem({
      key: `model:${group.model}`,
      title: group.model || 'Model not known',
      ip: '',
      meta: [this._scanPlural(group.devices.length, 'camera', 'cameras')],
      badge: null,
      message: '',
      rows,
      defaultOpen: rows.length <= this.SCAN_BIG_GROUP,
      canSelect: group.devices.some(d => Array.isArray(d.channels) && d.channels.length > 0),
    });
  },

  // A camera that was found but not read (too many single cameras for an automatic read,
  // or reading was switched off): shown with the reason, nothing to tick.
  _scanBuildUnreadCameraRow(dev) {
    const row = this._scanEl('div', 'scan-plain-row');
    row.dataset.search = [dev.ip, dev.name, dev.model].filter(Boolean).map(v => this._scanText(v)).join(' ').toLowerCase();
    row.append(this._scanEl('span', 'scan-ip', dev.ip));
    if (dev.name) row.append(this._scanEl('span', 'scan-ch-name', dev.name));
    row.append(this._scanStateBadgeEl(dev.state));
    row.append(this._scanEl('span', 'scan-dev-message',
      dev.message || 'Not read. Choose "Read the name of every camera" above and scan again.'));
    return row;
  },

  _scanBuildFoldedLine(folded) {
    const who = folded.recorderName ? `${folded.recorderName} (${folded.recorderIp})` : folded.recorderIp;
    const text = folded.count === 1
      ? `1 camera is a channel of recorder ${who}`
      : `${folded.count} cameras are channels of recorder ${who}`;
    return this._scanEl('div', 'scan-fold-line', `${text}. Add them from the recorder's channels above.`);
  },

  _scanStateBadge(state) {
    return {
      text: this.SCAN_STATE_LABELS[state] || this._scanText(state || 'Unknown'),
      cls: this.SCAN_STATE_BADGES[state] || 'badge-neutral',
    };
  },

  _scanStateBadgeEl(state) {
    const badge = this._scanStateBadge(state);
    return this._scanEl('span', `badge ${badge.cls}`, badge.text);
  },

  _scanBuildChannelRow(dev, ch, label) {
    const s = this._scan;
    const view = this._scanChannelView(dev, ch, label);
    s.index.set(view.key, { dev, ch });

    const row = this._scanEl('div', 'scan-ch-row');
    row.dataset.scanKey = view.key;
    row.dataset.search = view.search;

    const box = document.createElement('input');
    box.type = 'checkbox';
    box.className = 'scan-ch-check';
    box.dataset.scanRole = 'check';
    box.dataset.scanKey = view.key;
    box.disabled = !view.selectable;
    box.checked = view.checked;
    box.setAttribute('aria-label', `Select ${view.label}`);

    const main = this._scanEl('div', 'scan-ch-main');
    main.append(this._scanEl('span', view.name ? 'scan-ch-name' : 'scan-ch-name is-missing', view.name || 'No name'));
    for (const badge of view.badges) main.append(this._scanEl('span', `badge ${badge.cls}`, badge.text));
    if (typeof ch.stream_path === 'string' && ch.stream_path !== '') {
      const look = this._scanEl('button', 'btn-ghost scan-mini', '▶ View');
      look.type = 'button';
      look.dataset.scanRole = 'view';
      look.dataset.scanKey = view.key;
      look.setAttribute('aria-label', `View ${view.label} live`);
      main.append(look);
    }
    if (view.details) main.append(this._scanEl('span', 'scan-ch-details', view.details));

    const input = document.createElement('input');
    input.type = 'text';
    input.className = view.nameProblem ? 'input scan-ch-input is-error' : 'input scan-ch-input';
    input.dataset.scanRole = 'name';
    input.dataset.scanKey = view.key;
    input.value = view.inputValue;
    input.disabled = !view.selectable;
    input.maxLength = this.SCAN_NAME_MAX_LEN;
    input.autocomplete = 'off';
    input.spellcheck = false;
    input.setAttribute('aria-label', `Name to add ${view.label} under`);

    const result = this._scanEl('span', 'scan-ch-result', view.result ? view.result.text : '');
    if (view.result) result.classList.add(`is-${view.result.kind}`);

    const place = document.createElement('input');
    place.type = 'text';
    place.className = 'input scan-ch-input scan-ch-place';
    place.hidden = !this._loc.list.length;       // no list uploaded yet: nothing to choose
    place.dataset.scanRole = 'location';
    place.dataset.scanKey = view.key;
    place.value = view.location;
    place.disabled = !view.selectable || !this._loc.list.length;
    place.placeholder = view.selectable && this._loc.list.length ? 'Location…' : '';
    place.autocomplete = 'off';
    place.setAttribute('list', 'location-options');
    place.setAttribute('aria-label', `Location of ${view.label}`);

    row.append(box, this._scanEl('span', 'scan-ch-num', view.label), main, input, place, result);
    return row;
  },

  _scanBuildAttentionRow(dev) {
    const row = this._scanEl('div', 'scan-att-row');
    row.dataset.search = [dev.ip, dev.name, dev.model, dev.vendor, dev.state].filter(Boolean)
      .map(v => this._scanText(v)).join(' ').toLowerCase();
    const kind = dev.kind === 'recorder' ? 'Recorder' : (dev.kind === 'camera' ? 'Camera' : 'Device');
    const head = this._scanEl('div', 'scan-att-head');
    head.append(
      this._scanEl('span', 'scan-ip', dev.ip),
      this._scanEl('span', 'scan-dev-meta', [kind, dev.vendor, dev.model, dev.name].filter(Boolean).join(' · ')),
      this._scanStateBadgeEl(dev.state),
    );
    const tried = dev.login_label ? ` Tried with ${dev.login_label}.` : '';
    const message = this._scanEl('div', 'scan-dev-message', `${dev.message || 'No reason given.'}${tried}`);
    const again = this._scanEl('button', 'btn-ghost scan-mini', 'Scan this device with another login');
    again.type = 'button';
    again.dataset.scanAction = 'rescan';
    again.dataset.scanIp = String(dev.ip ?? '');
    row.append(head, message, again);
    return row;
  },

  // Search box: hide the rows that do not contain the text. While a search is typed every
  // block is unfolded so a hit is never hidden inside a folded block.
  _scanApplyFilter() {
    const list = document.getElementById('scan-results');
    if (!list) return;
    const q = (document.getElementById('scan-filter')?.value || '').trim().toLowerCase();
    for (const row of list.querySelectorAll('[data-search]')) {
      row.hidden = !!q && !(row.dataset.search || '').includes(q);
    }
    for (const item of list.querySelectorAll('.scan-item')) {
      const body = item.querySelector('.scan-item-body');
      const rows = Array.from(item.querySelectorAll('[data-search]'));
      const anyHit = rows.some(r => !r.hidden);
      if (body) body.hidden = q ? !anyHit : item.dataset.scanOpen !== '1';
      item.hidden = !!q && rows.length > 0 && !anyHit;
    }
  },

  // ── Events ────────────────────────────────────────────────────

  _scanBindEvents() {
    const on = (id, type, fn) => document.getElementById(id)?.addEventListener(type, fn);
    on('btn-scan-start', 'click', () => this._scanGuard(this._scanStart(), 'Starting the scan'));
    on('btn-scan-cancel', 'click', () => this._scanGuard(this._scanCancel(), 'Cancelling the scan'));
    on('btn-scan-clear', 'click', () => this._scanClear());
    on('btn-scan-select-new', 'click', () => this._scanSelectNew(null));
    on('btn-scan-select-none', 'click', () => this._scanSelectNone());
    on('btn-scan-add', 'click', () => this._scanGuard(this._scanAddSelected(), 'Adding the cameras'));
    on('scan-filter', 'input', () => this._scanApplyFilter());
    on('scan-net-list', 'change', e => this._scanOnNetChange(e));
    on('scan-results', 'change', e => this._scanOnListChange(e));
    on('scan-results', 'input', e => this._scanOnListInput(e));
    on('scan-results', 'click', e => this._scanOnListClick(e));
    on('btn-scan-view-close', 'click', () => this._scanViewClose());
    on('btn-scan-view-again', 'click', () => this._scanGuard(this._scanViewOpen(this._scanView.key), 'Showing the camera'));
    for (const id of ['scan-target', 'scan-user', 'scan-pass']) {
      on(id, 'keydown', e => { if (e.key === 'Enter') this._scanGuard(this._scanStart(), 'Starting the scan'); });
    }
  },

  _scanOnNetChange(e) {
    const box = e.target;
    if (!box || !box.dataset || box.dataset.scanNet === undefined) return;
    this._scan.netChecked.set(box.dataset.scanNet, !!box.checked);
    this._scanRenderNetTotal();
  },

  _scanOnListChange(e) {
    const box = e.target;
    if (box && box.dataset && box.dataset.scanRole === 'location') { this._scanOnLocationPick(box); return; }
    if (!box || !box.dataset || box.dataset.scanRole !== 'check') return;
    const s = this._scan;
    if (box.checked) s.selected.add(box.dataset.scanKey);
    else s.selected.delete(box.dataset.scanKey);
    this._scanUpdateControls();
  },

  _scanOnLocationPick(input) {
    const picked = this._scan.locations;
    const key = input.dataset.scanKey;
    const id = this._locIdFrom(input.value);
    if (id === undefined) this._toast(`"${input.value}" is not in the location list. Pick one from the list.`);
    else if (id) picked.set(key, id);
    else picked.delete(key);
    input.value = this._locLabel(picked.get(key));
  },

  // The locations picked for cameras that were just added. Returns what went wrong, or ''.
  async _scanSaveLocations() {
    const s = this._scan;
    const cameras = {};
    for (const [key, id] of s.locations) {
      const result = s.results.get(key);
      if (result && result.status === 'added' && result.name) cameras[result.name] = id;
    }
    if (!Object.keys(cameras).length) return '';
    try {
      await this._locAssign(cameras);
      s.locations = new Map([...s.locations].filter(([key]) => s.results.get(key)?.status !== 'added'));
      return '';
    } catch (e) {
      return e.message;
    }
  },

  // A name was edited: remember it (the list is redrawn while the scan runs) and take
  // away a "name taken / invalid" note that belonged to the old text.
  _scanOnListInput(e) {
    const input = e.target;
    if (!input || !input.dataset || input.dataset.scanRole !== 'name') return;
    const s = this._scan;
    const key = input.dataset.scanKey;
    s.names.set(key, input.value);
    const old = s.results.get(key);
    if (old && old.status !== 'added' && old.status !== 'exists') {
      s.results.delete(key);
      input.classList.remove('is-error');
      const note = input.closest('.scan-ch-row')?.querySelector('.scan-ch-result');
      if (note) {
        note.textContent = '';
        note.className = 'scan-ch-result';
      }
    }
  },

  _scanOnListClick(e) {
    const near = sel => (e.target && typeof e.target.closest === 'function' ? e.target.closest(sel) : null);
    const row = near('[data-scan-role="view"]') || near('.scan-ch-name') ? near('.scan-ch-row') : null;
    if (row) {
      this._scanGuard(this._scanViewOpen(row.dataset.scanKey), 'Showing the camera');
      return;
    }
    const btn = e.target && typeof e.target.closest === 'function' ? e.target.closest('[data-scan-action]') : null;
    if (!btn) return;
    const action = btn.dataset.scanAction;
    if (action === 'rescan') {
      this._scanPrefillDevice(btn.dataset.scanIp || '');
      return;
    }
    const item = btn.closest('.scan-item');
    if (!item) return;
    if (action === 'select-item') {
      this._scanSelectNew(item);
    } else if (action === 'toggle') {
      const open = item.dataset.scanOpen !== '1';
      item.dataset.scanOpen = open ? '1' : '0';
      this._scan.open.set(item.dataset.scanItem, open);
      btn.textContent = open ? '▾' : '▸';
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      this._scanApplyFilter();
    }
  },

  // ════════════════════════════════════════════════════════════
  //  Shift Reporting & Automated PDF Delivery
  // ════════════════════════════════════════════════════════════
  _cachedReports: [],
  _reportFilter: 'all',

  _openReportsModal() {
    const backdrop = document.getElementById('reports-modal-backdrop');
    const modal = document.getElementById('modal-reports-explorer');
    if (backdrop) backdrop.hidden = false;
    if (modal) modal.hidden = false;
    this._fetchReports();
    this._fetchReportingStats();
  },

  _closeReportsModal() {
    const backdrop = document.getElementById('reports-modal-backdrop');
    const modal = document.getElementById('modal-reports-explorer');
    if (backdrop) backdrop.hidden = true;
    if (modal) modal.hidden = true;
  },

  async _fetchReports() {
    try {
      const res = await fetch('/api/reports?limit=100');
      if (!res.ok) return;
      const reports = await res.json();
      this._cachedReports = reports || [];

      // Update Header badge count
      const headerCountEl = document.getElementById('header-reports-count');
      if (headerCountEl) {
        headerCountEl.textContent = this._cachedReports.length;
      }

      // Render into settings tab table if present
      const tbody = document.getElementById('reports-table-body');
      if (tbody) {
        if (!this._cachedReports.length) {
          tbody.innerHTML = '<tr><td colspan="5" style="text-align: center; color: var(--text-3); padding: 24px;">No reports generated yet. Click "Generate & Email Report Now" or wait for the next 6-hour slot.</td></tr>';
        } else {
          tbody.innerHTML = this._cachedReports.map(r => {
            const stats = r.summary?.stats || {};
            const isEmailSent = r.email_status === 'SENT';
            const emailBadge = isEmailSent
              ? `<span class="badge badge-green badge-sm">✅ Dispatched</span>`
              : (r.email_status === 'FAILED' ? `<span class="badge badge-red badge-sm" title="${this._esc(r.error_message || '')}">❌ Failed</span>` : `<span class="badge badge-muted badge-sm">${r.email_status}</span>`);
            
            const kind = this._reportKind(r);
            const shiftBadge = `<span class="badge ${kind.isNight ? 'badge-muted' : 'badge-green'} badge-sm">${kind.icon} ${this._esc(kind.name)} (${this._esc(kind.window)})</span>`;

            return `
              <tr>
                <td>
                  <div style="font-weight: 600; color: var(--text-1);">${r.generated_at_str}</div>
                  <div style="font-size: 0.72rem; color: var(--text-3); font-family: var(--font-mono);">${this._esc(r.pdf_name)} (${r.file_size_kb || 0} KB)</div>
                </td>
                <td>${shiftBadge}</td>
                <td>
                  <span style="font-weight: 600;">${stats.total_analyses || 0}</span> analyses
                  ${stats.high_count > 0 ? `<span style="color: #f87171; font-weight: 700; margin-left: 6px;">(${stats.high_count} HIGH)</span>` : '<span style="color: #34d399; margin-left: 6px;">(0 High)</span>'}
                </td>
                <td>
                  ${emailBadge}
                  <div style="font-size: 0.7rem; color: var(--text-3); margin-top: 2px;">${this._esc(r.email_recipients || '')}</div>
                </td>
                <td style="text-align: right;">
                  <a href="/api/reports/${r.id}/pdf" target="_blank" class="btn-ghost" style="padding: 4px 8px; font-size: 0.75rem; text-decoration: none; display: inline-flex; align-items: center; gap: 4px;">
                    📄 View PDF
                  </a>
                </td>
              </tr>
            `;
          }).join('');
        }
      }

      // Render Modal Cards
      this._renderReportsCards();

    } catch (e) {
      console.warn('Failed to fetch reports:', e);
    }
  },

  _renderReportsCards() {
    const container = document.getElementById('reports-cards-container');
    if (!container) return;

    let filtered = this._cachedReports || [];
    if (this._reportFilter === 'DAY') {
      filtered = filtered.filter(r => (r.shift_type || '').toUpperCase().includes('DAY'));
    } else if (this._reportFilter === 'NIGHT') {
      filtered = filtered.filter(r => (r.shift_type || '').toUpperCase().includes('NIGHT'));
    }

    if (!filtered.length) {
      container.innerHTML = `
        <div class="reports-empty-state">
          <div style="font-size: 2.2rem; line-height: 1;">📂</div>
          <div style="font-weight: 600; color: var(--text-secondary);">No shift reports found matching this filter</div>
          <small style="color: var(--text-tertiary);">Automatic reports are generated every 6 hours (00:00, 06:00, 12:00, 18:00 IST).</small>
        </div>
      `;
      return;
    }

    container.innerHTML = filtered.map(r => {
      const kind = this._reportKind(r);
      const isNight = kind.isNight;
      const cardClass = isNight ? 'report-card shift-night' : 'report-card shift-day';
      const badgeClass = isNight ? 'report-badge-shift night' : 'report-badge-shift day';

      const stats = r.summary?.stats || {};
      // Current reports store "med_count"; reports from before the rewrite stored "medium_count".
      const mediumCount = stats.med_count ?? stats.medium_count ?? 0;
      // Older reports carried a parking count and per-zone routines; current ones carry a
      // written summary instead. Show whichever this report actually has.
      const parking = r.summary?.parking_counts || '';
      const routines = r.summary?.zone_routines || {};
      const routineCams = Object.keys(routines);
      const written = (r.summary?.written_summary || '').trim();
      const snippetLabel = written ? 'Summary' : 'AI Shift Routine';
      const firstRoutine = written
        || (routineCams.length > 0 ? `${routineCams[0]}: ${routines[routineCams[0]]}` : 'No summary was stored for this report.');

      const isSent = r.email_status === 'SENT';
      const emailBadge = isSent
        ? `<span class="badge badge-green badge-sm">✅ Dispatched</span>`
        : (r.email_status === 'FAILED' ? `<span class="badge badge-red badge-sm" title="${this._esc(r.error_message || '')}">❌ Delivery Failed</span>` : `<span class="badge badge-muted badge-sm">${r.email_status}</span>`);

      return `
        <div class="${cardClass}">
          <div class="report-card-left">
            <div class="report-card-title">${r.title || 'Site Shift Report'}</div>
            <div class="report-shift-pills">
              <span class="${badgeClass}">${kind.icon} ${this._esc(kind.name)}</span>
              <span class="report-timeframe-badge">⏱️ ${this._esc(kind.window)}</span>
            </div>
            <div class="report-gen-time">Generated: <strong>${r.generated_at_str}</strong></div>
          </div>

          <div class="report-card-middle">
            <div class="report-kpi-chips">
              <span class="report-kpi-chip">📊 Analyses: <strong>${stats.total_analyses || 0}</strong></span>
              <span class="report-kpi-chip ${stats.high_count > 0 ? 'kpi-high' : 'kpi-ok'}">🚨 High Severity: <strong>${stats.high_count || 0}</strong></span>
              <span class="report-kpi-chip">⚠️ Medium: <strong>${mediumCount}</strong></span>
              ${parking ? `<span class="report-kpi-chip">🅿️ Parking: <strong>${this._esc(parking.replace(/\\n/g, ' · '))}</strong></span>` : ''}
            </div>
            <div class="report-routine-snippet" title="${this._esc(firstRoutine)}">
              🔍 <strong>${snippetLabel}:</strong> ${this._esc(firstRoutine)}
            </div>
          </div>

          <div class="report-card-right">
            <div class="report-status-wrap">
              ${emailBadge}
              <span class="report-file-size">${r.file_size_kb || 0} KB</span>
            </div>
            <div class="report-card-actions">
              <a href="/api/reports/${r.id}/pdf" target="_blank" class="btn btn-sm btn-ghost" title="Open compiled PDF in new browser tab">
                👁️ View PDF
              </a>
              <a href="/api/reports/${r.id}/pdf" download="${r.pdf_name}" class="btn btn-sm btn-primary" title="Download PDF document locally">
                📥 Download
              </a>
            </div>
          </div>
        </div>
      `;
    }).join('');
  },

  // What kind of report a row is, for the list and the cards: its own type ("6-HOUR",
  // "NIGHT 12-HOUR", "24-HOUR", "CUSTOM") without the "(18:00 – 06:00)" span, plus its time
  // window. Every report that was not a night report used to be labelled "DAY SHIFT".
  _reportKind(r) {
    const type = (r.shift_type || '').toUpperCase();
    const isNight = type.includes('NIGHT');
    const isDay = !isNight && type.includes('DAY');
    return {
      isNight,
      icon: isNight ? '🌙' : (isDay ? '☀️' : '🗓️'),
      name: (r.shift_type || 'REPORT').replace(/\s*\(.*?\)/g, '').trim() || 'REPORT',
      // summary.time_window carries the dates when a window crosses midnight ("20 Nov 06:00 – 21 Nov 06:00 IST")
      window: r.summary?.time_window || r.time_frame || '',
    };
  },

  async _fetchReportingStats() {
    try {
      const res = await this._authFetch('/api/reports/stats');   // the mail addresses only with a token
      if (res.ok) {
        const d = await res.json();
        
        // Header badge
        const headerCountEl = document.getElementById('header-reports-count');
        if (headerCountEl) headerCountEl.textContent = d.stored_count || 0;

        // Settings tab elements
        const nextEl = document.getElementById('reports-next-run');
        const recipEl = document.getElementById('reports-recipients-list');
        if (nextEl) nextEl.textContent = `Next Run: ${d.next_scheduled_run} (${d.next_shift} Shift)`;
        if (recipEl) recipEl.textContent = (d.recipients || []).join(', ') || 'None';

        // Modal buffer banner & KPI strip
        const bannerEl = document.getElementById('reports-buffer-banner');
        if (bannerEl) {
          bannerEl.textContent = `Rolling Buffer: ${d.stored_count} / ${d.max_buffer} Reports (${d.disk_usage_mb} MB on disk · ~${d.buffer_coverage_days} days retention)`;
        }

        const rmStored = document.getElementById('rm-stored-count');
        if (rmStored) rmStored.textContent = `${d.stored_count} / ${d.max_buffer}`;

        const rmDisk = document.getElementById('rm-disk-usage');
        if (rmDisk) rmDisk.textContent = `${d.disk_usage_mb} MB`;

        const rmCoverage = document.getElementById('rm-coverage-days');
        if (rmCoverage) rmCoverage.textContent = `${d.buffer_coverage_days} Days`;

        const badgeEl = document.getElementById('reports-badge-rolling');
        if (badgeEl) badgeEl.textContent = `Rolling Buffer: ${d.max_buffer} Max`;

        // Short forms so the values fit their boxes; the full text is in the tooltip.
        const hours = (d.schedule_hours || []).map(h => `${String(h).padStart(2, '0')}:00`);
        const rmSchedule = document.getElementById('rm-schedule-hours');
        if (rmSchedule) {
          rmSchedule.textContent = hours.length ? hours.map(h => h.slice(0, 2)).join(' · ') + ' h' : '—';
          rmSchedule.title = hours.join(', ') + ' IST';
        }

        const rmNext = document.getElementById('rm-next-run');
        if (rmNext) {
          const full = `${d.next_scheduled_run} (${d.next_shift})`;
          rmNext.textContent = String(d.next_scheduled_run).replace(/, \d{4}/, '').replace(/:00 IST$/, ' IST');
          rmNext.title = full;
        }

        const modalRecip = document.getElementById('reports-modal-recipients');
        if (modalRecip) modalRecip.textContent = `Recipients: ${(d.recipients || []).join(', ') || 'None'}`;
      }
    } catch (e) {}
  },

  // The two columns of mail addresses are in mail_recipients.js; the rest of the tab works without it.
  _openMailRecipients() {
    try {
      window.MailRecipients.open(document.getElementById('mail-recipients'), async (method, url, body) => {
        const res = await this._scanRequest(method, url, body);
        if (!res.ok || !res.body) throw new Error(this._scanErrorText(res.body, res.status));
        if (method !== 'GET') this._fetchReportingStats();
        return res.body;
      });
    } catch (e) {
      console.error('Mail recipients:', e);
    }
  },

  async _generateReportNow() {
    const btns = [
      document.getElementById('btn-generate-report-now'),
      document.getElementById('btn-modal-generate-report')
    ].filter(Boolean);

    btns.forEach(b => {
      b.dataset.origText = b.innerHTML;
      b.innerHTML = '<span>⏳ Compiling & Emailing...</span>';
      b.disabled = true;
    });

    this._showToast('📑 Compiling executive shift report & dispatching email...', 'info');

    try {
      const res = await this._authFetch('/api/reports/generate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ shift_type: 'AUTO', send_email: true })
      });
      const data = await res.json();
      if (res.ok) {
        this._showToast(`✅ Shift report generated (${data.pdf_name}) & email ${data.email_status}!`, 'ok');
        this._fetchReports();
        this._fetchReportingStats();
      } else {
        this._showToast(`Report generation failed: ${data.detail || 'Unknown error'}`, 'danger');
      }
    } catch (e) {
      this._showToast('Network error generating report', 'danger');
    } finally {
      btns.forEach(b => {
        if (b.dataset.origText) b.innerHTML = b.dataset.origText;
        b.disabled = false;
      });
    }
  },

  // ════════════════════════════════════════════════════════════
  //  History (persistent SQLite)
  // ════════════════════════════════════════════════════════════
  _histPage: 0,
  _histLimit: 50,

  async _loadHistory() {
    const search = document.getElementById('hist-search-input')?.value || '';
    const cam  = document.getElementById('hist-cam-sel')?.value  || '';
    const sev  = document.getElementById('hist-sev-sel')?.value  || '';
    const safe = document.getElementById('hist-safe-sel')?.value || '';
    const offset = this._histPage * this._histLimit;

    const params = new URLSearchParams({ limit: this._histLimit, offset });
    if (search.trim()) params.set('search', search.trim());
    if (cam)  params.set('cam', cam);
    if (sev)  params.set('severity', sev);
    if (safe) params.set('safety', safe);

    try {
      const r = await fetch(`/api/history?${params}`);
      const rows = await r.json();
      this._renderHistoryTable(rows);
      document.getElementById('hist-count').textContent = `${rows.length} rows`;
      document.getElementById('hist-page-label').textContent = `Page ${this._histPage + 1}`;
    } catch (e) {
      this._toast('History load failed: ' + e.message);
    }
  },

  _renderHistoryTable(rows) {
    const tbody = document.getElementById('hist-table-body');
    if (!tbody) return;
    tbody.innerHTML = '';
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--text-3);padding:20px;">No records</td></tr>';
      return;
    }
    for (const row of rows) {
      const ts = row.ts ? new Date(row.ts * 1000).toLocaleString() : '—';
      const sevCls = { HIGH: 'text-red', MEDIUM: 'text-amber', LOW: 'text-green' }[row.severity] || '';
      const safCls = { DANGER: 'text-red', WARNING: 'text-amber', OK: 'text-green' }[row.safety] || '';
      const shortId = row.id ? `#${row.id}` : (row.event_id || '—');
      const totalTok = row.total_tokens ?? row.tokens;
      const tokText = totalTok ? totalTok.toLocaleString() : '—';
      const tokTitle = (row.prompt_tokens || row.completion_tokens) ? `Prompt: ${row.prompt_tokens || 0} | Gen: ${row.completion_tokens || 0}` : 'Tokens';
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td style="white-space:nowrap;font-size:0.7rem;font-family:var(--font-mono);font-weight:600;color:var(--text-3);" title="Common ID: ${this._esc(row.incident_id || row.event_id || String(row.id))}">${this._esc(shortId)}</td>
        <td style="white-space:nowrap;font-size:0.7rem;font-family:var(--font-mono)">${ts}</td>
        <td style="font-weight:700">${this._esc(row.cam)}</td>
        <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:0.72rem" title="${this._esc(row.observation||'')}">${this._esc(row.observation||'—')}</td>
        <td>${this._esc(row.activity||'—')}</td>
        <td class="${safCls}">${this._esc(row.safety||'—')}</td>
        <td class="${sevCls}">${this._esc(row.severity||'—')}</td>
        <td style="font-family:var(--font-mono);font-size:0.7rem;color:${totalTok ? 'var(--cyan)' : 'var(--text-3)'};font-weight:600" title="${tokTitle}">${tokText}</td>
        <td style="font-family:var(--font-mono);font-size:0.7rem">${row.latency != null ? Number(row.latency).toFixed(2) + 's' : '—'}</td>
        <td style="font-family:var(--font-mono);font-size:0.7rem;color:${row.e2e_latency != null ? 'var(--cyan)' : 'var(--text-3)'};font-weight:500">${row.e2e_latency != null ? Number(row.e2e_latency).toFixed(2) + 's' : '--'}</td>
      `;
      tbody.appendChild(tr);
    }
  },

  async _loadStorageStats() {
    try {
      const r = await fetch('/api/storage/stats');
      const d = await r.json();
      const el = document.getElementById('storage-stats');
      if (!el) return;
      el.innerHTML = [
        ['Total Records', d.total ?? '—'],
        ['Cameras',       d.cameras ?? '—'],
        ['HIGH events',   d.high_count ?? '—'],
        ['DANGER events', d.danger_count ?? '—'],
        ['Avg Latency',   d.avg_latency != null ? `${d.avg_latency.toFixed(2)}s` : '—'],
      ].map(([label, val]) =>
        `<div class="stat-chip"><strong>${val}</strong>${label}</div>`
      ).join('');
    } catch { /* ignore */ }
  },

  _updateHistCamSel() {
    const sel = document.getElementById('hist-cam-sel');
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = '<option value="">All cameras</option>';
    for (const name of Object.keys(this.cameras)) {
      const o = document.createElement('option');
      o.value = name; o.textContent = name;
      sel.appendChild(o);
    }
    if (cur) sel.value = cur;
  },

  // ════════════════════════════════════════════════════════════
  //  Event binding
  // ════════════════════════════════════════════════════════════
  bindUIEvents() {
    // Theme toggle
    document.getElementById('btn-theme-toggle')?.addEventListener('click', () => this.toggleTheme());

    // Settings open/close
    document.getElementById('btn-settings')?.addEventListener('click', () => this._openSettings());
    document.getElementById('btn-close-settings')?.addEventListener('click', () => this._closeSettings());
    document.getElementById('settings-backdrop')?.addEventListener('click', () => this._closeSettings());

    // Diagnostics & Errors open/close
    document.getElementById('btn-errors')?.addEventListener('click', () => this._openErrorsModal());
    document.getElementById('btn-close-errors')?.addEventListener('click', () => this._closeErrorsModal());
    document.getElementById('btn-refresh-errors')?.addEventListener('click', () => this._fetchErrors());
    document.getElementById('btn-clear-errors')?.addEventListener('click', () => this._clearErrors());

    // VLM Container & Shards Inspector open/close
    document.getElementById('vlm-shards-pill')?.addEventListener('click', () => this._openVlmInspector());
    document.getElementById('btn-close-vlm-inspector')?.addEventListener('click', () => this._closeVlmInspector());
    document.getElementById('modal-vlm-inspector')?.addEventListener('click', (e) => {
      if (e.target.id === 'modal-vlm-inspector') this._closeVlmInspector();
    });
    document.getElementById('btn-vlm-probe-now')?.addEventListener('click', () => this._probeVlmShards());

    // Follow-up Observation Banner chip click delegation
    document.getElementById('followup-chips-list')?.addEventListener('click', (e) => {
      const chip = e.target.closest('.followup-flashing-chip');
      if (chip && chip.dataset.cam) {
        this.jumpToCamera(chip.dataset.cam);
      }
    });

    // Centralized Camera Grid Event Delegation (Robust click handling for cards, streams, and event thumbnails)
    const cameraGrid = document.getElementById('camera-grid');
    if (cameraGrid) {
      cameraGrid.addEventListener('click', (e) => {
        // 1. Check if user clicked a specific event thumbnail
        const thumb = e.target.closest('.cam-event-thumb-item');
        if (thumb) {
          e.stopPropagation();
          const camName = thumb.getAttribute('data-cam');
          const idx = parseInt(thumb.getAttribute('data-idx'), 10);
          if (camName) {
            this._openCamModal(camName, isNaN(idx) ? null : idx);
          }
          return;
        }

        // 2. Ignore buttons / inputs / forms
        if (e.target.closest('button') || e.target.closest('input') || e.target.closest('textarea') || e.target.closest('select')) {
          return;
        }

        // 3. Find parent camera card and open Live Stream Theater
        const card = e.target.closest('.cam-card');
        if (card) {
          const camName = card.getAttribute('data-cam') || Object.keys(this.cameras).find(c => `cam-card-${this._eid(c)}` === card.id);
          if (camName) {
            this._openCamModal(camName, null);
          }
        }
      });
    }

    // Alert filter tabs (All, High, Med+, Trigger)
    document.querySelectorAll('.alert-filter-tab').forEach(btn => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.alert-filter-tab').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        this.activeAlertFilter = btn.dataset.alertFilter || 'all';
        this._renderAllAlerts();
      });
    });

    // Camera filter chips
    document.querySelectorAll('.matrix-filters .filter-chip').forEach(btn => {
      btn.addEventListener('click', () => {
        document.querySelectorAll('.matrix-filters .filter-chip').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        this.activeFilter = btn.dataset.filter || 'all';
        this.camCurrentPage = 1;
        this._renderCameraGrid();
      });
    });

    // Grid layout switcher (2x2 vs 3x2)
    document.querySelectorAll('.btn-layout-toggle').forEach(btn => {
      btn.addEventListener('click', () => {
        const cams = parseInt(btn.dataset.cams, 10);
        this.setLayout(cams);
      });
    });

    // Quick Live Stream Resync Button
    document.getElementById('btn-resync-streams')?.addEventListener('click', () => {
      this.resyncAllStreams();
    });

    // Camera pagination navigation (multicam_behavior_test style)
    document.getElementById('btn-cam-prev-page')?.addEventListener('click', () => {
      this.changePage(-1);
    });

    document.getElementById('btn-cam-next-page')?.addEventListener('click', () => {
      this.changePage(1);
    });

    document.getElementById('cam-page-pills')?.addEventListener('click', (e) => {
      const pill = e.target.closest('.cam-page-pill');
      if (pill && pill.dataset.page) {
        const page = parseInt(pill.dataset.page, 10);
        if (!isNaN(page)) this.setCamPage(page);
      }
    });

    // Modal close
    document.getElementById('btn-close-modal')?.addEventListener('click', () => this._closeModal());
    document.getElementById('modal-backdrop')?.addEventListener('click', () => this._closeModal());

    // Settings tabs
    document.querySelectorAll('.stab').forEach(btn => {
      btn.addEventListener('click', () => {
        this._scanViewClose();
        document.querySelectorAll('.stab').forEach(b => b.classList.remove('active'));
        document.querySelectorAll('.stab-content').forEach(c => c.classList.remove('active'));
        btn.classList.add('active');
        document.getElementById(`stab-${btn.dataset.stab}`)?.classList.add('active');
        if (btn.dataset.stab === 'system') this._fetchVLMEndpoints();
        if (btn.dataset.stab === 'network') this._fetchNetworkStatus();
        if (btn.dataset.stab === 'reports') {
          this._fetchReports();
          this._fetchReportingStats();
          this._openMailRecipients();
        }
        if (btn.dataset.stab === 'history') {
          this._loadHistory();
          this._loadStorageStats();
          this._updateHistCamSel();
        }
        if (btn.dataset.stab === 'scanner') this._openScannerTab();
      });
    });

    // Camera actions
    document.getElementById('btn-add-camera')?.addEventListener('click', () => this._addCamera());
    document.getElementById('new-cam-url')?.addEventListener('keydown', e => {
      if (e.key === 'Enter') this._addCamera();
    });

    // Batch Camera actions in Settings (Enable All / Disable All)
    document.getElementById('btn-enable-all-cams')?.addEventListener('click', async () => {
      const cams = Object.values(this.cameras).map(c => ({
        ...(c.config || { name: c.name }),
        enabled: true
      }));
      try {
        await this._authFetch('/api/cameras/batch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(cams)
        });
        this._showToast('Enabled all cameras!', 'ok');
      } catch (err) {
        console.error('Failed to enable all cameras:', err);
      }
    });

    document.getElementById('btn-disable-all-cams')?.addEventListener('click', async () => {
      const cams = Object.values(this.cameras).map(c => ({
        ...(c.config || { name: c.name }),
        enabled: false
      }));
      try {
        await this._authFetch('/api/cameras/batch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(cams)
        });
        this._showToast('Disabled all cameras!', 'ok');
      } catch (err) {
        console.error('Failed to disable all cameras:', err);
      }
    });

    document.getElementById('btn-remove-all-cams')?.addEventListener('click', async () => {
      // The table rows are the configured cameras; remove exactly those, one by one,
      // through the same call the per-row bin uses.
      const names = [...document.querySelectorAll('#cam-table-body .btn-del')].map(b => b.dataset.cam).filter(Boolean);
      if (!names.length) { this._showToast('No cameras to remove', 'ok'); return; }
      if (!confirm(`Remove all ${names.length} cameras? Their past alerts and history are kept.`)) return;
      let removed = 0;
      for (const name of names) {
        try { await this._apiDeleteCamera(name); removed++; }
        catch (err) { console.error(`Failed to remove ${name}:`, err); }
      }
      this._showToast(`Removed ${removed} of ${names.length} cameras`, removed === names.length ? 'ok' : 'err');
    });

    // Delegated events for Settings Cameras Table
    const camTableBody = document.getElementById('cam-table-body');
    camTableBody?.addEventListener('change', async e => {
      const cam = e.target.dataset.cam;
      if (!cam) return;
      const cfg = { ...(this.cameras[cam]?.config || { name: cam, url: '' }) };
      if (e.target.classList.contains('toggle-enabled')) cfg.enabled = e.target.checked;
      if (e.target.classList.contains('ctx-thresh'))     cfg.threshold = parseFloat(e.target.value);
      if (e.target.classList.contains('ctx-hb'))         cfg.heartbeat_sec = parseFloat(e.target.value);
      if (e.target.classList.contains('ctx'))            cfg.normal_context = e.target.value;
      try {
        await this._apiUpsertCamera(cfg);
        this._showToast(`Updated ${cam}`, 'ok');
      } catch (err) {
        this._showToast(err.message, 'err');
      }
    });

    camTableBody?.addEventListener('click', async e => {
      const btn = e.target.closest('.btn-del');
      if (!btn) return;
      const cam = btn.dataset.cam;
      if (cam && confirm(`Remove camera "${cam}"?`)) {
        try { await this._apiDeleteCamera(cam); }
        catch (err) { this._showToast(err.message, 'err'); }
      }
    });

    // Prompt actions
    document.getElementById('btn-save-master-scene-context')?.addEventListener('click', () => this._saveMasterSceneContext());
    document.getElementById('btn-save-master')?.addEventListener('click', () => this._saveMasterPrompt());
    document.getElementById('btn-save-followup')?.addEventListener('click', () => this._saveFollowupPrompt());

    document.getElementById('master-prompt-ta')?.addEventListener('input', () => this._updatePromptUnsavedIndicators());
    document.getElementById('followup-prompt-ta')?.addEventListener('input', () => this._updatePromptUnsavedIndicators());

    // Save System Config
    document.getElementById('btn-save-sys-config')?.addEventListener('click', async () => {
      const dinoMajor = parseFloat(document.getElementById('sys-input-dino-major')?.value);
      const dinoMinor = parseFloat(document.getElementById('sys-input-dino-minor')?.value);
      const hb = parseFloat(document.getElementById('sys-input-hb')?.value);
      const cooldown = parseFloat(document.getElementById('sys-input-cooldown')?.value);
      const followup = parseFloat(document.getElementById('sys-input-followup-interval')?.value);
      const persistent = document.getElementById('sys-input-persistent-followup')?.checked;
      const clipEnabled = document.getElementById('sys-input-clip-enabled')?.checked;
      const clipRolling = document.getElementById('sys-input-clip-rolling')?.checked;
      const clipRetention = parseFloat(document.getElementById('sys-input-clip-retention')?.value);

      try {
        const res = await this._authFetch('/api/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            dino_major_threshold: isNaN(dinoMajor) ? undefined : dinoMajor,
            dino_minor_threshold: isNaN(dinoMinor) ? undefined : dinoMinor,
            default_threshold: isNaN(dinoMajor) ? undefined : dinoMajor,
            default_heartbeat_sec: isNaN(hb) ? undefined : hb,
            event_cooldown: isNaN(cooldown) ? undefined : cooldown,
            followup_interval_sec: isNaN(followup) ? undefined : followup,
            persistent_followup: persistent,
            clip_recording_enabled: clipEnabled,
            clip_rolling_buffer_enabled: clipRolling,
            clip_retention_hours: isNaN(clipRetention) ? undefined : clipRetention,
          })
        });
        if (res.ok) {
          const cfgJson = await res.json();
          if (cfgJson.system) {
            this.systemConfig = cfgJson.system;
            this._applySysConfigFields(cfgJson.system);
          }
          const ind = document.getElementById('sys-config-saved');
          if (ind) {
            ind.style.display = 'inline';
            setTimeout(() => { ind.style.display = 'none'; }, 2500);
          }
          this._showToast('System configuration hot-reloaded!', 'ok');
        }
      } catch (err) {
        console.error('Error saving system config:', err);
      }
    });

    // Network & Hotspot actions
    document.getElementById('btn-hotspot-start')?.addEventListener('click', () => this._startHotspot());
    document.getElementById('btn-hotspot-stop')?.addEventListener('click', () => this._stopHotspot());
    document.getElementById('btn-hotspot-save-cfg')?.addEventListener('click', () => this._saveHotspotConfig());
    document.getElementById('btn-toggle-hotspot-pwd')?.addEventListener('click', () => {
      const input = document.getElementById('net-hotspot-pwd-input');
      if (!input) return;
      input.type = (input.type === 'password') ? 'text' : 'password';
    });
    document.getElementById('btn-wifi-scan-now')?.addEventListener('click', () => this._scanWifi());
    document.getElementById('btn-wifi-confirm-connect')?.addEventListener('click', () => this._submitWifiConnect());
    document.getElementById('btn-wifi-cancel-connect')?.addEventListener('click', () => {
      const box = document.getElementById('wifi-connect-box');
      if (box) box.style.display = 'none';
    });

    // Delegated click for Scanned Wi-Fi table (Connect / Disconnect)
    const wifiTable = document.getElementById('wifi-networks-tbody');
    wifiTable?.addEventListener('click', e => {
      const connBtn = e.target.closest('.btn-select-wifi');
      if (connBtn) {
        const ssid = connBtn.dataset.ssid;
        if (ssid) this._promptWifiConnect(ssid);
        return;
      }
      const discBtn = e.target.closest('.btn-disconnect-wifi');
      if (discBtn) {
        this._disconnectWifi();
        return;
      }
    });

    // Theater Modal Save Context & Incident Rules
    document.getElementById('modal-cam-night-enabled')?.addEventListener('change', (e) => {
      const ctxNight = document.getElementById('modal-cam-ctx-night');
      if (ctxNight) ctxNight.style.display = e.target.checked ? 'block' : 'none';
    });

    document.getElementById('btn-modal-save-context')?.addEventListener('click', async () => {
      const name = this.activeCamModal;
      if (!name) return;
      const ctx = document.getElementById('modal-cam-ctx')?.value || '';
      const nightEnabled = document.getElementById('modal-cam-night-enabled')?.checked || false;
      const ctxNight = document.getElementById('modal-cam-ctx-night')?.value || '';
      const severeText = document.getElementById('modal-cam-severe')?.value || '';
      const lowText = document.getElementById('modal-cam-low')?.value || '';
      const fb = document.getElementById('modal-context-fb');

      // First click performs the one deliberate compliance check.
      // Saving is only available after that check has approved the unchanged fields.
      const approved = this.modalAuditState === 'APPROVED' && this.modalAuditResult?.valid === true;
      if (!approved) {
        const auditRes = await this._runCamContextAudit(name, true);
        const actionButton = document.querySelector('#btn-modal-save-context span');
        if (auditRes?.valid === true) {
          if (actionButton) actionButton.textContent = '💾 Save & hot-reload';
          if (fb) {
            fb.textContent = '✅ Compliance approved. Press Save & hot-reload.';
            fb.style.color = 'var(--green)';
          }
        } else {
          if (actionButton) actionButton.textContent = '🔍 Check compliance';
          if (fb) {
            fb.textContent = auditRes?.unavailable ? '⚠ Compliance check unavailable' : '❌ Resolve compliance issues first';
            fb.style.color = 'var(--red)';
          }
        }
        return;
      }

      this.modalAuditState = 'SAVING';
      if (fb) fb.textContent = '⏳ Saving...';
      const currentCfg = { ...(this.cameras[name]?.config || { name: name, url: '' }) };
      currentCfg.normal_context = ctx;
      currentCfg.night_context_enabled = nightEnabled;
      currentCfg.night_context = ctxNight;
      const parseRuleText = (val) => {
        if (!val) return [];
        return val.split('\n').map(s => s.trim()).filter(s => s.length > 0);
      };
      currentCfg.severe_incidents = parseRuleText(severeText);
      currentCfg.low_incidents = parseRuleText(lowText);

      if (!this.cameras[name]) this.cameras[name] = {};
      this.cameras[name].config = currentCfg;
      try {
        await this._apiUpsertCamera(currentCfg);
      } catch (err) {
        if (fb) { fb.textContent = '❌ Not saved'; fb.style.color = 'var(--red)'; }
        this._showToast(err.message, 'err');
        return;
      }
      if (fb) {
        fb.textContent = '✅ Saved & Hot-Reloaded';
        fb.style.color = 'var(--green)';
        setTimeout(() => { fb.textContent = ''; }, 2500);
      }
      this.modalAuditState = 'SAVED';
      this._showToast(`Updated context & incident rules for ${name}`, 'ok');
    });

    // Theater Modal Save Drift/Heartbeat Tune
    document.getElementById('btn-modal-save-tune')?.addEventListener('click', async () => {
      const name = this.activeCamModal;
      if (!name) return;
      const major = parseFloat(document.getElementById('modal-cam-major-thresh')?.value);
      const minor = parseFloat(document.getElementById('modal-cam-minor-thresh')?.value);
      const hb = parseFloat(document.getElementById('modal-cam-hb')?.value);
      const fb = document.getElementById('modal-tune-fb');
      const currentCfg = { ...(this.cameras[name]?.config || { name: name, url: '' }) };
      if (!isNaN(major)) currentCfg.major_threshold = major;
      if (!isNaN(minor)) currentCfg.minor_threshold = minor;
      if (!isNaN(major)) currentCfg.threshold = major;
      if (!isNaN(hb)) currentCfg.heartbeat_sec = hb;
      this.cameras[name].config = currentCfg;
      try {
        await this._apiUpsertCamera(currentCfg);
      } catch (err) {
        if (fb) { fb.textContent = '❌ Not applied'; fb.style.color = 'var(--red)'; }
        this._showToast(err.message, 'err');
        return;
      }
      if (fb) {
        fb.textContent = '✅ Applied';
        fb.style.color = 'var(--green)';
        setTimeout(() => { fb.textContent = ''; }, 2500);
      }
      this._showToast(`Updated tuning for ${name}`, 'ok');
      this._renderCamCard(name);
    });

    // Modal View Switcher handlers
    document.getElementById('modal-btn-live')?.addEventListener('click', () => {
      this.modalViewMode = 'live';
      this.selectedEventIdx = null;
      if (this.activeCamModal) {
        this._updateModalFrameView(this.activeCamModal);
        this._updateModalLiveContent(this.activeCamModal);
      }
    });

    document.getElementById('modal-btn-events')?.addEventListener('click', () => {
      const cam = this.cameras[this.activeCamModal];
      if (cam && cam.eventPhotos && cam.eventPhotos.length > 0) {
        this.modalViewMode = 'event';
        this.selectedEventIdx = 0;
        this._updateModalFrameView(this.activeCamModal);
        this._updateModalLiveContent(this.activeCamModal);
      } else {
        this._showToast('No event photos recorded for this feed yet', 'info');
      }
    });

    document.getElementById('btn-modal-return-live')?.addEventListener('click', () => {
      this.modalViewMode = 'live';
      this.selectedEventIdx = null;
      if (this.activeCamModal) {
        this._updateModalFrameView(this.activeCamModal);
        this._updateModalLiveContent(this.activeCamModal);
      }
    });

    // Scanner actions (all in the "Camera scanner" section)
    this._scanBindEvents();
    this._locBindEvents();

    // Search inputs
    const alertSearchInput = document.getElementById('alert-search-input');
    if (alertSearchInput) {
      let searchTimeout = null;
      alertSearchInput.addEventListener('input', (e) => {
        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(() => {
          this.alertSearchQuery = e.target.value;
          this._renderAllAlerts();
        }, 150);
      });
    }

    const histSearchInput = document.getElementById('hist-search-input');
    if (histSearchInput) {
      histSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          this._histPage = 0;
          this._loadHistory();
        }
      });
    }

    // History actions
    document.getElementById('btn-load-history')?.addEventListener('click', () => {
      this._histPage = 0;
      this._loadHistory();
    });
    document.getElementById('btn-hist-prev')?.addEventListener('click', () => {
      if (this._histPage > 0) { this._histPage--; this._loadHistory(); }
    });
    document.getElementById('btn-hist-next')?.addEventListener('click', () => {
      this._histPage++; this._loadHistory();
    });

    // Clear alerts
    document.getElementById('btn-clear-alerts')?.addEventListener('click', async () => {
      this.alerts = [];
      this.alertCount = 0;
      this._renderAllAlerts();
      await this._authFetch('/api/alerts', { method: 'DELETE' }).catch(() => {});
      this._showToast('Cleared alerts feed', 'ok');
    });

    // Trigger Test Alert Dialog
    document.getElementById('btn-test-alert')?.addEventListener('click', () => this._openTestTriggerModal());
    document.getElementById('btn-close-test-trigger')?.addEventListener('click', () => this._closeTestTriggerModal());
    document.getElementById('btn-cancel-test-trigger')?.addEventListener('click', () => this._closeTestTriggerModal());
    document.getElementById('modal-test-trigger')?.addEventListener('click', e => {
      if (e.target.id === 'modal-test-trigger') this._closeTestTriggerModal();
    });
    document.getElementById('form-test-trigger')?.addEventListener('submit', (e) => { e.preventDefault(); this._submitTestTrigger(); });
    document.getElementById('btn-submit-test-trigger')?.addEventListener('click', (e) => { e.preventDefault(); this._submitTestTrigger(); });

    // VLM health check button
    document.getElementById('btn-check-vlm')?.addEventListener('click', () => this._fetchVLMEndpoints());

    // Settings Security & Lock events
    document.getElementById('btn-lock-settings')?.addEventListener('click', () => this._lockSettings());
    document.getElementById('btn-close-auth')?.addEventListener('click', () => this._closeAuthModal());
    document.getElementById('btn-cancel-auth')?.addEventListener('click', () => this._closeAuthModal());
    document.getElementById('modal-admin-auth')?.addEventListener('click', e => {
      if (e.target.id === 'modal-admin-auth') this._closeAuthModal();
    });
    document.getElementById('form-admin-auth')?.addEventListener('submit', (e) => { e.preventDefault(); this._submitAuth(); });
    document.getElementById('btn-submit-auth')?.addEventListener('click', (e) => { e.preventDefault(); this._submitAuth(); });
    document.getElementById('btn-toggle-pw-vis')?.addEventListener('click', () => {
      const pwInput = document.getElementById('auth-input-password');
      if (pwInput) {
        pwInput.type = pwInput.type === 'password' ? 'text' : 'password';
      }
    });
    document.getElementById('form-change-password')?.addEventListener('submit', (e) => { e.preventDefault(); this._submitPasswordChange(); });
    document.getElementById('btn-submit-pw-change')?.addEventListener('click', (e) => { e.preventDefault(); this._submitPasswordChange(); });

    // Reports events
    document.getElementById('btn-header-reports')?.addEventListener('click', () => this._openReportsModal());
    document.getElementById('btn-close-reports-modal')?.addEventListener('click', () => this._closeReportsModal());
    document.getElementById('reports-modal-backdrop')?.addEventListener('click', () => this._closeReportsModal());
    document.getElementById('btn-modal-generate-report')?.addEventListener('click', () => this._generateReportNow());
    document.getElementById('btn-refresh-reports-modal')?.addEventListener('click', () => {
      this._fetchReports();
      this._fetchReportingStats();
    });
    document.getElementById('btn-generate-report-now')?.addEventListener('click', () => this._generateReportNow());
    document.getElementById('btn-refresh-reports')?.addEventListener('click', () => {
      this._fetchReports();
      this._fetchReportingStats();
    });

    // Shift report filter chips
    ['all', 'DAY', 'NIGHT'].forEach(f => {
      const btn = document.querySelector(`[data-report-filter="${f}"]`);
      btn?.addEventListener('click', () => {
        document.querySelectorAll('[data-report-filter]').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        this._reportFilter = f;
        this._renderReportsCards();
      });
    });

    // Alert modal close
    document.getElementById('btn-close-alert-modal')?.addEventListener('click', () => this.closeAlertModal());
    document.getElementById('alert-modal-backdrop')?.addEventListener('click', () => this.closeAlertModal());

    // Archive Explorer Modal handlers
    document.getElementById('btn-open-archive')?.addEventListener('click', () => this._openArchiveModal());
    document.getElementById('btn-close-archive')?.addEventListener('click', () => this._closeArchiveModal());
    document.getElementById('archive-modal-backdrop')?.addEventListener('click', () => this._closeArchiveModal());
    document.getElementById('btn-refresh-archive')?.addEventListener('click', () => {
      this._fetchArchiveStats();
      this._fetchArchiveRecords();
    });
    document.getElementById('btn-archive-apply-filter')?.addEventListener('click', () => this._fetchArchiveRecords());
    document.getElementById('btn-archive-reset-filters')?.addEventListener('click', () => this._resetArchiveFilters());

    // Keyword search bindings
    const searchInput = document.getElementById('archive-filter-search');
    const searchClear = document.getElementById('archive-search-clear');
    let searchDebounce = null;

    searchInput?.addEventListener('input', (e) => {
      const val = e.target.value.trim();
      if (searchClear) searchClear.style.display = val ? 'inline-block' : 'none';
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => this._fetchArchiveRecords(), 350);
    });

    searchInput?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        clearTimeout(searchDebounce);
        this._fetchArchiveRecords();
      }
    });

    searchClear?.addEventListener('click', () => {
      if (searchInput) {
        searchInput.value = '';
        searchClear.style.display = 'none';
        this._fetchArchiveRecords();
      }
    });

    // Auto query on dropdown changes
    document.getElementById('archive-filter-cam')?.addEventListener('change', () => this._fetchArchiveRecords());
    document.getElementById('archive-filter-sev')?.addEventListener('change', () => this._fetchArchiveRecords());

    document.getElementById('btn-archive-range-1h')?.addEventListener('click', () => {
      this._setArchiveDatePreset('1h');
      this._fetchArchiveRecords();
    });
    document.getElementById('btn-archive-range-today')?.addEventListener('click', () => {
      this._setArchiveDatePreset('today');
      this._fetchArchiveRecords();
    });
    document.getElementById('btn-archive-range-24h')?.addEventListener('click', () => {
      this._setArchiveDatePreset('24h');
      this._fetchArchiveRecords();
    });
    document.getElementById('btn-archive-range-all')?.addEventListener('click', () => {
      this._setArchiveDatePreset('all');
      this._fetchArchiveRecords();
    });

    // Keyboard shortcuts
    document.addEventListener('keydown', e => {
      if (e.key === 'Escape') {
        this.closeAlertModal();
        this._closeModal();
        this._closeSettings();
        this._closeTestTriggerModal();
        this._closeArchiveModal();
        this._closeReportsModal();
        this._closeErrorsModal();
        this._closeVlmInspector();
        this._closeAuthModal();
      }
    });
  },

  // ════════════════════════════════════════════════════════════
  //  System Diagnostics & Error Inspector
  // ════════════════════════════════════════════════════════════
  onSystemError(msg) {
    const err = msg.data;
    this.errorCount = (this.errorCount || 0) + 1;
    this._updateErrorBadge(this.errorCount);
    if (err && (err.severity === 'CRITICAL' || err.severity === 'ERROR')) {
      const target = err.camera ? `[${err.camera}]` : `[${err.component}]`;
      this._showToast(`⚠️ ${target} ${err.effect || err.message}`, 'err');
    }
    const modal = document.getElementById('modal-errors');
    if (modal && modal.style.display !== 'none') {
      this._fetchErrors();
    }
  },

  _updateErrorBadge(count) {
    this.errorCount = count;
    const badge = document.getElementById('error-badge');
    if (badge) {
      if (count > 0) {
        badge.textContent = count > 99 ? '99+' : String(count);
        badge.style.display = 'inline-block';
      } else {
        badge.style.display = 'none';
      }
    }
  },

  _openErrorsModal() {
    const modal = document.getElementById('modal-errors');
    if (!modal) return;
    modal.style.display = 'flex';
    this._fetchErrors();
  },

  _closeErrorsModal() {
    const modal = document.getElementById('modal-errors');
    if (modal) modal.style.display = 'none';
  },

  async _fetchErrors() {
    try {
      const [resList, resSum] = await Promise.all([
        fetch('/api/errors?limit=50'),
        fetch('/api/errors/summary')
      ]);
      if (resList.ok) {
        const data = await resList.json();
        const summary = resSum.ok ? await resSum.json() : null;
        this._renderErrors(data.errors || [], summary);
        this._updateErrorBadge(data.count || 0);
      }
    } catch (e) {
      console.error('Failed to fetch system errors:', e);
    }
  },

  _renderErrors(errors, summary) {
    const container = document.getElementById('errors-list');
    const empty = document.getElementById('empty-errors');
    const elTotal = document.getElementById('err-count-total');
    const elCrit = document.getElementById('err-count-critical');
    const elWarn = document.getElementById('err-count-warnings');

    if (summary) {
      if (elTotal) elTotal.textContent = summary.total_errors || 0;
      if (elCrit) elCrit.textContent = (summary.by_severity?.CRITICAL || 0) + (summary.by_severity?.ERROR || 0);
      if (elWarn) elWarn.textContent = summary.by_severity?.WARNING || 0;
    } else {
      if (elTotal) elTotal.textContent = errors.length;
    }

    if (!container) return;
    container.innerHTML = '';

    if (!errors || errors.length === 0) {
      if (empty) empty.style.display = 'block';
      return;
    }
    if (empty) empty.style.display = 'none';

    for (const err of errors) {
      const sevClass = err.severity === 'CRITICAL' ? 'sev-critical' : (err.severity === 'WARNING' ? 'sev-warning' : '');
      const card = document.createElement('div');
      card.className = `error-card ${sevClass}`;

      const camHtml = err.camera ? `<span class="error-cam-badge">📷 ${this._escapeHtml(err.camera)}</span>` : '';
      const traceId = `trace-${err.id}`;

      card.innerHTML = `
        <div class="error-card-header">
          <div class="error-meta-tags">
            <span class="error-comp-badge">${this._escapeHtml(err.component)}</span>
            ${camHtml}
            <span class="badge ${err.severity === 'WARNING' ? 'badge-warning' : 'badge-danger'} badge-sm">${err.severity}</span>
          </div>
          <span class="error-time">${this._escapeHtml(err.timestamp)}</span>
        </div>
        <div class="error-title">${this._escapeHtml(err.error_type)}: ${this._escapeHtml(err.message)}</div>
        <div class="error-effect-box">
          <span class="error-effect-label">↳ OPERATIONAL IMPACT:</span>
          <span>${this._escapeHtml(err.effect)}</span>
        </div>
        <div class="error-origin">Location: ${this._escapeHtml(err.file)} in ${this._escapeHtml(err.function || 'unknown')}()</div>
        ${err.stack_trace ? `
          <button class="error-trace-toggle" data-target="${traceId}">▶ View Traceback</button>
          <pre class="error-traceback" id="${traceId}">${this._escapeHtml(err.stack_trace)}</pre>
        ` : ''}
      `;

      // Accordion toggle
      const btnTrace = card.querySelector('.error-trace-toggle');
      if (btnTrace) {
        btnTrace.addEventListener('click', (e) => {
          e.stopPropagation();
          const target = document.getElementById(btnTrace.dataset.target);
          if (target) {
            const isHidden = target.style.display === 'none' || !target.style.display;
            target.style.display = isHidden ? 'block' : 'none';
            btnTrace.textContent = isHidden ? '▼ Hide Traceback' : '▶ View Traceback';
          }
        });
      }

      container.appendChild(card);
    }
  },

  async _clearErrors() {
    try {
      const res = await this._authFetch('/api/errors', { method: 'DELETE' });
      if (res.ok) {
        this._updateErrorBadge(0);
        this._showToast('Error log cleared', 'ok');
        this._fetchErrors();
      }
    } catch (e) {
      this._showToast(`Failed to clear errors: ${e.message}`, 'err');
    }
  },

  // ════════════════════════════════════════════════════════════
  //  Incident Archive & Timeline Explorer (3,000 Alert Sets)
  // ════════════════════════════════════════════════════════════
  // ════════════════════════════════════════════════════════════
  //  Incident Archive & Timeline Explorer (3,000 Alert Sets)
  // ════════════════════════════════════════════════════════════
  async _openArchiveModal() {
    const modal = document.getElementById('modal-archive');
    const backdrop = document.getElementById('archive-modal-backdrop');
    if (!modal) return;

    if (backdrop) backdrop.removeAttribute('hidden');
    modal.removeAttribute('hidden');

    // Populate camera dropdown
    const selCam = document.getElementById('archive-filter-cam');
    if (selCam) {
      const currentVal = selCam.value;
      const camNames = Object.keys(this.cameras || {});
      selCam.innerHTML = '<option value="">All Cameras</option>' + camNames.map(c => `<option value="${this._esc(c)}">${this._esc(c)}</option>`).join('');
      selCam.value = currentVal;
    }

    // Default to last 24 hours if empty
    const fromEl = document.getElementById('archive-filter-from');
    const toEl = document.getElementById('archive-filter-to');
    if (fromEl && !fromEl.value) {
      this._setArchiveDatePreset('24h');
    }

    await this._fetchArchiveStats();
    await this._fetchArchiveRecords();
  },

  _closeArchiveModal() {
    const modal = document.getElementById('modal-archive');
    const backdrop = document.getElementById('archive-modal-backdrop');
    if (modal) modal.setAttribute('hidden', '');
    if (backdrop) backdrop.setAttribute('hidden', '');
  },

  _resetArchiveFilters() {
    const searchInput = document.getElementById('archive-filter-search');
    const searchClear = document.getElementById('archive-search-clear');
    const selCam = document.getElementById('archive-filter-cam');
    const selSev = document.getElementById('archive-filter-sev');
    
    if (searchInput) searchInput.value = '';
    if (searchClear) searchClear.style.display = 'none';
    if (selCam) selCam.value = '';
    if (selSev) selSev.value = '';

    this._setArchiveDatePreset('24h');
    this._fetchArchiveRecords();
  },

  async _fetchArchiveStats() {
    const banner = document.getElementById('archive-stats-banner');
    try {
      const res = await fetch('/api/archive/stats');
      if (res.ok) {
        const stats = await res.json();
        const earliest = stats.earliest_ts ? new Date(stats.earliest_ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : 'None';
        const latest = stats.latest_ts ? new Date(stats.latest_ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : 'None';
        if (banner) {
          banner.textContent = `Rolling Buffer: ${stats.total_alert_sets || stats.total_analyses || 0} Alert Sets stored (${stats.total_frames || 0} frames) • Range: ${earliest} → ${latest}`;
        }
      }
    } catch (e) {
      if (banner) banner.textContent = 'Historical persistence active (analyses.db)';
    }
  },

  _setArchiveDatePreset(preset) {
    const now = new Date();
    const toEl = document.getElementById('archive-filter-to');
    const fromEl = document.getElementById('archive-filter-from');
    if (!toEl || !fromEl) return;

    // Highlight active preset pill
    const pills = document.querySelectorAll('.archive-preset-pills .preset-pill');
    pills.forEach(p => p.classList.remove('active'));
    const activePill = document.getElementById(`btn-archive-range-${preset}`);
    if (activePill) activePill.classList.add('active');

    const toStr = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    toEl.value = toStr;

    let fromDate = new Date();
    if (preset === '1h') {
      fromDate = new Date(now.getTime() - 3600000);
    } else if (preset === 'today') {
      fromDate = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0, 0);
    } else if (preset === '24h') {
      fromDate = new Date(now.getTime() - 86400000);
    } else if (preset === 'all') {
      fromEl.value = '';
      toEl.value = '';
      return;
    }
    const fromStr = new Date(fromDate.getTime() - fromDate.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    fromEl.value = fromStr;
  },

  async _fetchArchiveRecords() {
    const searchVal = document.getElementById('archive-filter-search')?.value.trim() || '';
    const cam = document.getElementById('archive-filter-cam')?.value || '';
    const sev = document.getElementById('archive-filter-sev')?.value || '';
    const fromVal = document.getElementById('archive-filter-from')?.value;
    const toVal = document.getElementById('archive-filter-to')?.value;

    let sinceTs = null;
    let untilTs = null;
    if (fromVal) sinceTs = new Date(fromVal).getTime() / 1000;
    if (toVal) untilTs = new Date(toVal).getTime() / 1000;

    const hasFilter = Boolean(searchVal || cam || sev || sinceTs || untilTs);
    const limitCount = hasFilter ? '500' : '200';
    const params = new URLSearchParams({ limit: limitCount, offset: '0' });
    if (searchVal) params.set('search', searchVal);
    if (cam) params.set('cam', cam);
    if (sev) {
      if (sev === 'TRIGGER' || sev === 'FOLLOWUP') {
        params.set('trigger_mode', sev);
      } else {
        params.set('severity', sev);
      }
    }
    if (sinceTs) params.set('since', sinceTs.toString());
    if (untilTs) params.set('until', untilTs.toString());

    try {
      const res = await fetch(`/api/history?${params.toString()}`);
      if (res.ok) {
        const records = await res.json();
        this._renderArchiveRecords(records);
      }
    } catch (e) {
      console.warn('Failed to query archive records:', e);
    }
  },

  _renderArchiveRecords(records = []) {
    const tbody = document.getElementById('archive-records-body');
    const countEl = document.getElementById('archive-matched-count');
    const emptyEl = document.getElementById('archive-empty');
    if (!tbody) return;

    if (countEl) countEl.textContent = records.length;
    tbody.innerHTML = '';

    if (!records || records.length === 0) {
      if (emptyEl) emptyEl.style.display = 'flex';
      return;
    }
    if (emptyEl) emptyEl.style.display = 'none';

    records.forEach((rec, idx) => {
      const tr = document.createElement('tr');
      tr.className = 'archive-record-row';
      const incId = rec.event_id || rec.incident_id || (rec.id ? `REC-${rec.id}` : '—');
      const shortId = rec.id ? `#${rec.id}` : (rec.event_id ? rec.event_id.slice(-6) : '—');
      const timeStr = rec.ts ? new Date(rec.ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '—';
      const sev = (rec.severity || 'LOW').toUpperCase();
      const sevColor = sev === 'HIGH' ? '#ef4444' : (sev === 'MEDIUM' ? '#f59e0b' : '#10b981');
      const obs = (rec.observation || 'Analysis recorded');
      const totalTok = rec.total_tokens ?? rec.tokens;
      const promptTok = rec.prompt_tokens;
      const compTok = rec.completion_tokens;
      const tokText = totalTok ? totalTok.toLocaleString() : '—';
      const tokTitle = (promptTok || compTok) ? `Prompt: ${promptTok || 0} tok | Generated: ${compTok || 0} tok` : 'Token usage';

      tr.innerHTML = `
        <td style="white-space: nowrap; font-family: var(--font-mono); font-size: 0.70rem; color: var(--text-tertiary); font-weight: 600;" title="Common ID: ${this._esc(incId)}">${this._esc(shortId)}</td>
        <td style="white-space: nowrap; font-family: var(--font-mono); font-size: 0.72rem; color: var(--text-tertiary);">${this._esc(timeStr)}</td>
        <td style="font-weight: 600; color: var(--text-primary);">${this._esc(rec.cam || '')}</td>
        <td><span class="badge" style="background: ${sevColor}20; color: ${sevColor}; font-size: 0.65rem; font-weight: 700;">${sev}</span></td>
        <td style="white-space: nowrap; font-family: var(--font-mono); font-size: 0.72rem; font-weight: 600; color: ${totalTok ? 'var(--cyan)' : 'var(--text-tertiary)'};" title="${tokTitle}"><span class="tok-pill" style="background: rgba(6,182,212,0.12); padding: 2px 6px; border-radius: 4px; border: 1px solid rgba(6,182,212,0.25);">${tokText}</span></td>
        <td style="color: var(--text-secondary); max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${this._esc(obs)}">${this._esc(obs)}</td>
      `;

      tr.addEventListener('click', () => {
        tbody.querySelectorAll('.archive-record-row').forEach(r => r.classList.remove('selected'));
        tr.classList.add('selected');
        this._selectArchiveRecord(rec);
      });

      tbody.appendChild(tr);

      // Auto-select first item
      if (idx === 0) {
        tr.classList.add('selected');
        this._selectArchiveRecord(rec);
      }
    });
  },

  async _selectArchiveRecord(rec) {
    const titleEl = document.getElementById('archive-ins-title');
    const idEl = document.getElementById('archive-ins-id');
    const obsEl = document.getElementById('archive-ins-obs');
    const badgeEl = document.getElementById('archive-ins-badge');
    const tokensEl = document.getElementById('archive-ins-tokens');
    const stripEl = document.getElementById('archive-frames-strip');
    const mainImg = document.getElementById('archive-main-preview');
    const phEl = document.getElementById('archive-preview-placeholder');
    const tagEl = document.getElementById('archive-frame-tag');

    const incId = rec.event_id || rec.incident_id || rec.id || `INC-${rec.cam}-${rec.id}`;
    const totalTok = rec.total_tokens ?? rec.tokens;
    const promptTok = rec.prompt_tokens;
    const compTok = rec.completion_tokens;
    const tokSummary = totalTok ? ` • ⚡ ${totalTok.toLocaleString()} tokens` : '';
    if (titleEl) titleEl.textContent = `${rec.cam} Alert Set Sequence`;
    if (idEl) idEl.textContent = `${incId} • ${rec.ts ? new Date(rec.ts * 1000).toLocaleString() : ''}${tokSummary}`;
    if (obsEl) obsEl.textContent = rec.observation || 'No visual anomalies reported.';

    if (tokensEl) {
      if (totalTok) {
        tokensEl.textContent = `⚡ ${totalTok.toLocaleString()} tok`;
        tokensEl.title = `Prompt: ${promptTok || 0} tokens | Output: ${compTok || 0} tokens`;
        tokensEl.style.display = 'inline-block';
      } else {
        tokensEl.style.display = 'none';
      }
    }

    const sev = (rec.severity || 'LOW').toUpperCase();
    if (badgeEl) {
      badgeEl.textContent = `${sev} SEVERITY`;
      badgeEl.className = `badge ${sev === 'HIGH' ? 'badge-red' : (sev === 'MEDIUM' ? 'badge-amber' : 'badge-green')}`;
      badgeEl.style.display = 'inline-block';
    }

    if (!stripEl) return;
    stripEl.innerHTML = `
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">Loading...</div></div>
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">Loading...</div></div>
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">Loading...</div></div>
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">Loading...</div></div>
    `;

    try {
      const res = await fetch(`/api/incidents/${encodeURIComponent(incId)}/frames`);
      if (res.ok) {
        const data = await res.json();
        const frames = data.frames || [];
        if (frames.length > 0) {
          const endTs = frames[frames.length - 1]?.ts;
          const frameLabel = (f, idx) => {
            if (typeof f.ts !== 'number' || typeof endTs !== 'number') return `Frame ${idx + 1}`;
            const delta = f.ts - endTs;
            return delta === 0 ? 't 0.0s' : `t ${delta.toFixed(1)}s`;
          };
          stripEl.innerHTML = frames.map((f, idx) => `
            <div class="archive-frame-thumb-box ${idx === frames.length - 1 ? 'active' : ''}" data-idx="${idx}" title="Frame #${idx + 1} (${frameLabel(f, idx)})">
              <img src="data:image/jpeg;base64,${f.b64}" alt="Frame ${idx + 1}" />
              <span class="cam-event-thumb-badge" style="position: absolute; bottom: 3px; right: 3px; background: rgba(0,0,0,0.7); font-size: 0.65rem; padding: 1px 4px; border-radius: 3px; font-family: var(--font-mono); color: #fff;">${frameLabel(f, idx)}</span>
            </div>
          `).join('');

          // Bind clicks on frame thumbnails
          const boxes = stripEl.querySelectorAll('.archive-frame-thumb-box');
          boxes.forEach((box, idx) => {
            box.addEventListener('click', () => {
              boxes.forEach(b => b.classList.remove('active'));
              box.classList.add('active');
              if (mainImg) {
                mainImg.src = `data:image/jpeg;base64,${frames[idx].b64}`;
                mainImg.style.display = 'block';
              }
              if (phEl) phEl.style.display = 'none';
              if (tagEl) {
                tagEl.textContent = `Frame #${idx + 1} (${frameLabel(frames[idx], idx)})`;
                tagEl.style.display = 'inline-block';
              }
            });
          });

          // Show trigger frame (last frame) by default
          const lastIdx = frames.length - 1;
          if (mainImg) {
            mainImg.src = `data:image/jpeg;base64,${frames[lastIdx].b64}`;
            mainImg.style.display = 'block';
          }
          if (phEl) phEl.style.display = 'none';
          if (tagEl) {
            tagEl.textContent = `Trigger Frame #${lastIdx + 1} (${frameLabel(frames[lastIdx], lastIdx)})`;
            tagEl.style.display = 'inline-block';
          }
          return;
        }
      }
    } catch (e) {
      console.warn('Could not load 4-frame set from DB:', e);
    }

    // Fallback if no frames were saved for this row
    stripEl.innerHTML = `
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">t-3</div></div>
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">t-2</div></div>
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">t-1</div></div>
      <div class="archive-frame-thumb-box"><div class="archive-frame-ph">t-0</div></div>
    `;
    if (mainImg) mainImg.style.display = 'none';
    if (phEl) {
      phEl.textContent = '📸 No stored frame sequence for this earlier record.';
      phEl.style.display = 'block';
    }
    if (tagEl) tagEl.style.display = 'none';
  },
};

// Global helper exports for inline handlers / external invocation (multicam_behavior_test style)
window.changePage = (delta) => App.changePage(delta);
window.setCamPage = (page) => App.setCamPage(page);
window.setLayout = (cams) => App.setLayout(cams);
window.jumpToCamera = (cam) => App.jumpToCamera(cam);

document.addEventListener('DOMContentLoaded', () => App.init());
