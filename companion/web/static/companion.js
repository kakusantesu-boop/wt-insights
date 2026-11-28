(function () {
  'use strict';

  const app = document.getElementById('companion-app');
  if (!app) return;

  const diagnosticsEndpoint = app.dataset.diagnosticsEndpoint || '/api/diagnostics';
  const settingsEndpoint = app.dataset.settingsEndpoint || '';
  const remoteBaseUrl = app.dataset.remoteBaseUrl || '';
  const connection = document.getElementById('console-connection');
  const viewerLink = document.getElementById('viewer-link');
  const viewerHint = document.getElementById('viewer-hint');
  const language = document.documentElement.lang;
  const messages = JSON.parse(app.dataset.i18n);

  let controller = null;
  let generation = 0;

  function text(key, values = {}) {
    return messages[key].replace(/\{([a-z_]+)\}/g, (_, name) => values[name] ?? '');
  }

  function setText(id, value) {
    const element = document.getElementById(id);
    if (element) element.textContent = value;
  }

  function setStatus(name, state, label, detail) {
    const item = document.getElementById(`status-${name}`);
    if (item) item.dataset.state = state;
    setText(`${name}-state`, label);
    setText(`${name}-detail`, detail || '');
  }

  function clockText(value) {
    if (!value) return '';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '';
    return date.toLocaleTimeString(language, {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit'
    });
  }

  /* 服务器已经校验过一次，这里再校验一次：链接是拿本机 cookie 的页面上的，
     不能因为响应体被改写就把点击送到别的站点去。 */
  function safeViewerUrl(value) {
    if (!value || !remoteBaseUrl) return null;
    try {
      const remote = new URL(remoteBaseUrl);
      const target = new URL(value, remote.origin);
      if (
        target.origin !== remote.origin
        || !/^\/live\/m_[A-Za-z0-9_-]{8,64}$/.test(target.pathname)
        || target.search
        || target.hash
      ) return null;
      return target.href;
    } catch (_error) {
      return null;
    }
  }

  const TELEMETRY_LABELS = {
    offline: 'telemetry_idle',
    idle: 'telemetry_idle',
    candidate: 'telemetry_candidate',
    active: 'telemetry_active',
    ending: 'telemetry_ending'
  };

  function renderTelemetry(value) {
    const telemetry = value || {};
    if (!telemetry.accessible) {
      setStatus(
        'telemetry',
        'bad',
        text('telemetry_unavailable'),
        telemetry.last_error || text('telemetry_hint')
      );
      return;
    }
    const seen = clockText(telemetry.last_ok_at);
    setStatus(
      'telemetry',
      'ok',
      text(TELEMETRY_LABELS[telemetry.state] || 'unknown_status'),
      seen ? text('last_read', {time: seen}) : ''
    );
  }

  function renderRoster(value) {
    const roster = value || {};
    const recognized = Number(roster.recognized) || 0;
    if (roster.last_error) {
      setStatus('roster', 'warn', text('roster_unavailable'), roster.last_error);
      return;
    }
    if (!recognized) {
      setStatus(
        'roster',
        'idle',
        text('roster_waiting'),
        text('roster_hint')
      );
      return;
    }
    const updated = clockText(roster.updated_at);
    setStatus(
      'roster',
      'ok',
      text('recognized', {count: recognized}),
      text('teams', {friendly: Number(roster.friendly) || 0, enemy: Number(roster.enemy) || 0})
        + (updated ? ` · ${updated}` : '')
    );
  }

  const UPLOAD_VIEWS = {
    idle: ['idle', 'upload_idle'],
    ok: ['ok', 'upload_ok'],
    retrying: ['warn', 'upload_retrying'],
    failed: ['bad', 'upload_failed']
  };

  function renderUpload(value) {
    const upload = value || {};
    const view = UPLOAD_VIEWS[upload.state] || ['idle', 'unknown_status'];
    const parts = [];
    if (upload.last_error) parts.push(upload.last_error);
    const seen = clockText(upload.last_ok_at);
    if (seen) parts.push(text('last_upload', {time: seen}));
    setStatus('upload', view[0], text(view[1]), parts.join(' · '));

    const href = safeViewerUrl(upload.viewer_url);
    if (href) {
      viewerLink.href = href;
      viewerLink.hidden = false;
      viewerHint.textContent = text('viewer_session', {id: String(upload.session_id || '').slice(-6)});
    } else {
      viewerLink.hidden = true;
      viewerLink.removeAttribute('href');
      viewerHint.textContent = text('no_session');
    }
  }

  function renderCompanion(value) {
    const info = value || {};
    const resolution = Array.isArray(info.display_resolution)
      ? info.display_resolution.join(' × ')
      : info.display_resolution;
    const scale = info.ui_scale;
    setText('local-display-resolution', resolution || text('first_resolution'));
    setText(
      'local-ui-scale',
      scale === 'auto' || scale === null || scale === undefined
        ? text('auto')
        : `${scale}%`
    );
    setText('local-ocr-profile', info.ocr_profile || text('awaiting_profile'));
    setText(
      'local-monitor',
      info.monitor === 'auto' || info.monitor === null || info.monitor === undefined
        ? text('auto')
        : text('monitor_number', {number: info.monitor})
    );
    setText('local-scoreboard-key', info.scoreboard_key || 'Tab');
    setText(
      'local-selection-mode',
      text(info.selection_mode === 'manual' ? 'manual_selection' : 'auto_selection')
    );
    setText(
      'local-shows-userid',
      text(info.scoreboard_shows_userid ? 'scoreboard_userids' : 'nickname')
    );
  }

  function render(diagnostics) {
    renderTelemetry(diagnostics.telemetry);
    renderRoster(diagnostics.roster);
    renderUpload(diagnostics.upload);
    renderCompanion(diagnostics.companion);
    connection.dataset.state = 'online';
    const time = clockText(diagnostics.generated_at);
    connection.textContent = time ? text('connection_online', {time}) : text('connection_running');
  }

  async function fetchDiagnostics() {
    generation += 1;
    const current = generation;
    if (controller) controller.abort();
    controller = new AbortController();
    try {
      const response = await fetch(diagnosticsEndpoint, {
        cache: 'no-store',
        credentials: 'same-origin',
        signal: controller.signal
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const diagnostics = await response.json();
      if (current !== generation) return;
      render(diagnostics);
    } catch (error) {
      if (error.name === 'AbortError' || current !== generation) return;
      connection.dataset.state = 'offline';
      connection.textContent = text('connection_offline');
    } finally {
      if (current === generation) controller = null;
    }
  }

  /* ---------------------------------------------------------- 本机设置 */

  function setLocalSettingsMessage(text, state) {
    const output = document.getElementById('local-settings-result');
    if (!output) return;
    output.textContent = text;
    output.dataset.state = state || '';
  }

  function toggleResolutionFields() {
    const mode = document.getElementById('local-resolution-mode');
    const width = document.getElementById('local-resolution-width');
    const height = document.getElementById('local-resolution-height');
    if (!mode || !width || !height) return;
    const manual = mode.value === 'manual';
    width.disabled = !manual;
    height.disabled = !manual;
  }

  function applyLocalSettings(settings) {
    const values = settings && settings.values;
    if (!values) return;
    const resolutionMode = document.getElementById('local-resolution-mode');
    const width = document.getElementById('local-resolution-width');
    const height = document.getElementById('local-resolution-height');
    const scale = document.getElementById('local-setting-ui-scale');
    const monitor = document.getElementById('local-setting-monitor');
    const key = document.getElementById('local-setting-scoreboard-key');
    if (!resolutionMode || !width || !height || !scale || !monitor || !key) return;

    if (Array.isArray(values.resolution) && values.resolution.length === 2) {
      resolutionMode.value = 'manual';
      width.value = String(values.resolution[0]);
      height.value = String(values.resolution[1]);
    } else {
      resolutionMode.value = 'auto';
      width.value = '';
      height.value = '';
    }
    toggleResolutionFields();

    const scaleValue = String(values.ui_scale);
    const supportedScale = ['auto', '75', '100'].includes(scaleValue);
    const oldCustom = scale.querySelector('option[data-custom]');
    if (oldCustom) oldCustom.remove();
    if (supportedScale) {
      scale.value = scaleValue;
    } else {
      const custom = document.createElement('option');
      custom.dataset.custom = 'true';
      custom.value = scaleValue;
      custom.textContent = text('custom_scale', {value: scaleValue});
      custom.disabled = true;
      custom.selected = true;
      scale.appendChild(custom);
    }
    monitor.value = values.monitor === 'auto' ? 'auto' : String(values.monitor);
    key.value = values.scoreboard_key || 'tab';
    const showsUserid = document.getElementById('local-setting-shows-userid');
    if (showsUserid) showsUserid.checked = Boolean(values.scoreboard_shows_userid);
    setLocalSettingsMessage(
      text(settings.restart_required ? 'settings_saved' : 'settings_current'),
      settings.restart_required ? 'saved' : ''
    );
  }

  async function loadLocalSettings() {
    if (!settingsEndpoint) return;
    try {
      const response = await fetch(settingsEndpoint, {
        cache: 'no-store',
        credentials: 'same-origin'
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      applyLocalSettings(await response.json());
    } catch (_error) {
      setLocalSettingsMessage(text('settings_unavailable'), 'error');
    }
  }

  async function saveLocalSettings(event) {
    event.preventDefault();
    if (!settingsEndpoint) return;
    const form = event.currentTarget;
    const resolutionMode = document.getElementById('local-resolution-mode');
    const width = document.getElementById('local-resolution-width');
    const height = document.getElementById('local-resolution-height');
    const scale = document.getElementById('local-setting-ui-scale');
    const monitor = document.getElementById('local-setting-monitor');
    const key = document.getElementById('local-setting-scoreboard-key');
    const save = document.getElementById('local-settings-save');
    if (!resolutionMode || !width || !height || !scale || !monitor || !key || !save) return;

    let resolution = 'auto';
    if (resolutionMode.value === 'manual') {
      const manualWidth = Number(width.value);
      const manualHeight = Number(height.value);
      if (
        !Number.isInteger(manualWidth)
        || !Number.isInteger(manualHeight)
        || manualWidth < 640
        || manualWidth > 16384
        || manualHeight < 480
        || manualHeight > 8640
      ) {
        setLocalSettingsMessage(text('settings_bad_resolution'), 'error');
        return;
      }
      resolution = [manualWidth, manualHeight];
    }

    const scaleValue = scale.value;
    if (!['auto', '75', '100'].includes(scaleValue)) {
      setLocalSettingsMessage(text('settings_bad_scale'), 'error');
      return;
    }
    const monitorText = monitor.value.trim().toLowerCase();
    let monitorValue = 'auto';
    if (monitorText !== 'auto') {
      if (!/^[1-9]\d?$/.test(monitorText) || Number(monitorText) > 64) {
        setLocalSettingsMessage(text('settings_bad_monitor'), 'error');
        return;
      }
      monitorValue = Number(monitorText);
    }
    if (!key.value.trim()) {
      setLocalSettingsMessage(text('settings_bad_key'), 'error');
      return;
    }

    form.setAttribute('aria-busy', 'true');
    save.disabled = true;
    setLocalSettingsMessage(text('settings_saving'), '');
    try {
      const response = await fetch(settingsEndpoint, {
        method: 'PUT',
        cache: 'no-store',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          resolution,
          ui_scale: scaleValue === 'auto' ? 'auto' : Number(scaleValue),
          monitor: monitorValue,
          scoreboard_key: key.value.trim(),
          scoreboard_shows_userid: Boolean(
            (document.getElementById('local-setting-shows-userid') || {}).checked
          )
        })
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(body.detail || `HTTP ${response.status}`);
      }
      applyLocalSettings(body);
    } catch (error) {
      const summary = text('settings_save_error');
      setLocalSettingsMessage(error.message ? `${summary} (${error.message})` : summary, 'error');
    } finally {
      form.removeAttribute('aria-busy');
      save.disabled = false;
    }
  }

  const localSettingsForm = document.getElementById('local-settings-form');
  const localResolutionMode = document.getElementById('local-resolution-mode');
  if (localResolutionMode) {
    localResolutionMode.addEventListener('change', toggleResolutionFields);
  }
  if (localSettingsForm) {
    localSettingsForm.addEventListener('submit', saveLocalSettings);
    loadLocalSettings();
  }

  fetchDiagnostics();
  window.setInterval(fetchDiagnostics, 2000);
})();
