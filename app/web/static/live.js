(function () {
  'use strict';

  const app = document.getElementById('live-app');
  if (!app) return;

  const sessionId = app.dataset.sessionId;
  const endpoint = `/api/v1/live/sessions/${encodeURIComponent(sessionId)}`;
  const connection = document.getElementById('live-connection');
  const writer = document.getElementById('live-writer');
  const progress = document.getElementById('live-progress');
  const progressbar = document.getElementById('live-progressbar');
  const title = document.getElementById('live-title');
  const sessionState = document.getElementById('live-session-state');
  const mapName = document.getElementById('live-map');
  const updated = document.getElementById('live-updated');
  const analysisPanel = document.getElementById('live-analysis');
  const analysisPlaceholder = document.getElementById('live-analysis-placeholder');
  const analysisContent = document.getElementById('live-analysis-content');
  const analysisState = document.getElementById('live-analysis-state');
  let latestVersion = -1;
  let latestSnapshot = null;
  let source = null;
  let pollTimer = null;
  let snapshotController = null;
  let snapshotGeneration = 0;
  let streamOnline = false;
  let sort = { key: 'threat_score', direction: 'desc' };

  const SORT_LABELS = {
    threat_score: websiteText('threat'),
    winrate: websiteText('winrate'),
    kd: 'KD',
    kr: 'KR',
    average_score: websiteText('avgScore'),
    battles: websiteText('missions')
  };

  const PLAYER_STATES = {
    unresolved: { label: websiteText('unresolved'), tone: 'pending' },
    resolving: { label: websiteText('resolving'), tone: 'pending' },
    pending: { label: websiteText('fetching'), tone: 'pending' },
    no_stats: { label: websiteText('noStats'), tone: 'no-stats' },
    not_found: { label: websiteText('playerNotFound'), tone: 'failed' },
    ambiguous: { label: websiteText('ambiguous'), tone: 'failed' },
    failed: { label: websiteText('failed'), tone: 'failed' },
    refresh_failed: { label: websiteText('refreshFailed'), tone: 'warning' },
    ready: { label: websiteText('dataReady'), tone: 'ready' }
  };

  const SESSION_STATES = {
    connecting: websiteText('connecting'),
    waiting_roster: websiteText('waitingRoster'),
    processing: websiteText('processing'),
    ready: websiteText('statsReady'),
    ended: websiteText('matchEnded')
  };

  function setText(id, value) {
    const element = document.getElementById(id);
    if (element) element.textContent = value;
  }

  function setConnection(text, state) {
    connection.textContent = text;
    connection.dataset.state = state || '';
  }

  function setWriter(text, state) {
    writer.textContent = text;
    writer.dataset.state = state || '';
  }

  function metricText(key, value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return '—';
    const digits = key === 'winrate' ? 1 : (key === 'kd' || key === 'kr' ? 2 : 0);
    const formatted = Number(value).toLocaleString(document.documentElement.lang, {
      minimumFractionDigits: digits, maximumFractionDigits: digits
    });
    return key === 'winrate' ? formatted + '%' : formatted;
  }

  function appendMetricCell(row, key, value, level, className) {
    const cell = document.createElement('td');
    const missing = value === null || value === undefined;
    const classes = [
      level ? `metric-${level}` : '',
      missing ? 'metric-missing' : '',
      className || ''
    ].filter(Boolean);
    cell.className = classes.join(' ');
    cell.dataset.label = SORT_LABELS[key] || key;

    const metric = document.createElement('span');
    metric.className = 'metric-value';
    metric.textContent = metricText(key, value);
    cell.appendChild(metric);
    row.appendChild(cell);
    return cell;
  }

  function comparePlayers(a, b) {
    const av = a[sort.key];
    const bv = b[sort.key];
    const aMissing = av === null || av === undefined;
    const bMissing = bv === null || bv === undefined;
    if (aMissing !== bMissing) return aMissing ? 1 : -1;
    if (!aMissing && av !== bv) {
      const result = av < bv ? -1 : 1;
      return sort.direction === 'asc' ? result : -result;
    }
    return Number(a.row) - Number(b.row);
  }

  function visiblePlayerState(player) {
    return player.refresh_state === 'refresh_failed'
      ? 'refresh_failed'
      : (player.stats_state || player.resolution_state || 'pending');
  }

  function safePlayerDetailUrl(value) {
    return value || null;
  }

  function renderPlayer(player) {
    const visibleState = visiblePlayerState(player);
    const stateMeta = PLAYER_STATES[visibleState] || PLAYER_STATES.pending;
    const row = document.createElement('tr');
    row.className = `live-player is-${stateMeta.tone}`;
    row.dataset.playerState = visibleState;
    if (player.threat_grade) row.dataset.grade = player.threat_grade;

    const detailUrl = safePlayerDetailUrl(player.detail_url);
    if (detailUrl) {
      row.dataset.detailUrl = detailUrl;
    }

    const gradeCell = document.createElement('td');
    gradeCell.className = 'grade-cell';
    const badge = document.createElement('span');
    badge.className = `threat-badge grade-${player.threat_grade || 'pending'}`;
    badge.textContent = player.threat_grade || '…';
    badge.title = player.threat_grade
      ? websiteText('threatGrade', { grade: player.threat_grade })
      : websiteText('waitingThreat');
    gradeCell.appendChild(badge);
    row.appendChild(gradeCell);

    const nameCell = document.createElement('td');
    nameCell.className = 'player-cell';
    const nameLine = document.createElement('div');
    nameLine.className = 'player-name-line';
    const name = detailUrl ? document.createElement('a') : document.createElement('span');
    name.className = 'player-name';
    if (detailUrl) {
      name.href = detailUrl;
      name.target = '_blank';
      name.rel = 'noopener noreferrer';
    }
    name.textContent = player.name || player.raw_name || websiteText('unknownPlayer');
    nameLine.appendChild(name);
    if (detailUrl) {
      const arrow = document.createElement('span');
      arrow.className = 'player-arrow';
      arrow.setAttribute('aria-hidden', 'true');
      arrow.textContent = '↗';
      nameLine.appendChild(arrow);
    }
    nameCell.appendChild(nameLine);

    const metaLine = document.createElement('div');
    metaLine.className = 'player-meta-line';
    if (player.userid) {
      const id = document.createElement('span');
      id.className = 'player-id';
      id.textContent = `#${player.userid}`;
      metaLine.appendChild(id);
    }
    if (visibleState !== 'ready') {
      const state = document.createElement('span');
      state.className = 'player-status';
      state.dataset.state = visibleState;
      state.textContent = stateMeta.label;
      if (player.last_error && visibleState === 'failed') {
        state.title = websiteText('playerUnavailable');
      }
      metaLine.appendChild(state);
    }
    if (metaLine.children.length) nameCell.appendChild(metaLine);
    row.appendChild(nameCell);

    for (const key of ['winrate', 'kd', 'kr', 'average_score']) {
      const level = player.metric_levels && player.metric_levels[key];
      appendMetricCell(row, key, player[key], level);
    }
    appendMetricCell(row, 'battles', player.battles, null, 'muted-number');
    return row;
  }

  function renderTeam(side, players) {
    const section = document.querySelector(`.live-team[data-side="${side}"]`);
    if (!section) return;
    const body = section.querySelector('tbody');
    const empty = section.querySelector('.live-empty');
    const count = section.querySelector('[data-team-count]');
    const ready = section.querySelector('[data-team-ready]');
    const ordered = Array.from(players || []).sort(comparePlayers);
    body.replaceChildren(...ordered.map(renderPlayer));
    empty.hidden = ordered.length > 0;
    count.textContent = websiteText('playerCount', { count: ordered.length });
    const readyCount = ordered.filter((player) => player.stats_state === 'ready').length;
    const highThreatCount = ordered.filter(
      (player) => player.threat_grade === 'S' || player.threat_grade === 'A'
    ).length;
    ready.textContent = highThreatCount
      ? websiteText('readyAndThreats', { ready: readyCount, high: highThreatCount })
      : websiteText('readyCount', { ready: readyCount });
  }

  function appendInlineText(parent, tagName, className, text) {
    const element = document.createElement(tagName);
    element.className = className;
    element.textContent = text;
    parent.appendChild(element);
    return element;
  }

  function renderThreat(threat) {
    const item = document.createElement('li');
    item.className = 'live-threat-card';
    item.dataset.risk = threat.risk || 'unknown';

    const head = document.createElement('div');
    head.className = 'threat-card-head';
    const identityUrl = threat.userid
      ? safePlayerDetailUrl(`/p/${encodeURIComponent(threat.userid)}`)
      : null;
    const identity = identityUrl
      ? document.createElement('a')
      : document.createElement('strong');
    if (identityUrl) {
      identity.href = identityUrl;
      identity.target = '_blank';
      identity.rel = 'noopener noreferrer';
    }
    identity.textContent = threat.name || threat.userid || websiteText('unknownPlayer');
    head.appendChild(identity);
    const riskLabels = {
      critical: websiteText('criticalRisk'),
      high: websiteText('highRisk'),
      medium: websiteText('mediumRisk'),
      low: websiteText('lowRisk'),
      unknown: websiteText('unknownRisk')
    };
    appendInlineText(
      head,
      'span',
      'threat-risk',
      riskLabels[threat.risk] || riskLabels.unknown
    );
    item.appendChild(head);

    if ((threat.reasons || []).length) {
      appendInlineText(item, 'p', 'threat-reasons', threat.reasons.join('；'));
    }

    if ((threat.notable_vehicles || []).length) {
      const vehicles = document.createElement('div');
      vehicles.className = 'threat-vehicles';
      vehicles.setAttribute('aria-label', websiteText('keyVehicles'));
      for (const vehicle of threat.notable_vehicles) {
        const details = vehicle.reason ? `${vehicle.name} · ${vehicle.reason}` : vehicle.name;
        appendInlineText(vehicles, 'span', 'threat-vehicle', details);
      }
      item.appendChild(vehicles);
    }

    if (threat.advice) {
      appendInlineText(item, 'p', 'threat-advice', websiteText('advice', { text: threat.advice }));
    }
    return item;
  }

  function renderAnalysis(analysis, snapshotState) {
    if (!analysis) {
      analysisPanel.dataset.state = 'waiting';
      analysisPlaceholder.hidden = false;
      analysisContent.hidden = true;
      analysisState.textContent = snapshotState === 'ended' ? websiteText('noSummary') : websiteText('awaitingData');
      const placeholderTitle = analysisPlaceholder.querySelector('strong');
      const placeholderCopy = analysisPlaceholder.querySelector('p');
      if (snapshotState === 'ended') {
        placeholderTitle.textContent = websiteText('noAiSummary');
        placeholderCopy.textContent = websiteText('originalStats');
      } else {
        placeholderTitle.textContent = websiteText('summaryPlaceholder');
        placeholderCopy.textContent = websiteText('summaryHelp');
      }
      return;
    }

    analysisPanel.dataset.state = 'ready';
    analysisPlaceholder.hidden = true;
    analysisContent.hidden = false;
    analysisState.textContent = websiteText('analysisComplete');
    document.getElementById('live-analysis-summary').textContent =
      analysis.summary || websiteText('noOverview');

    const list = document.getElementById('live-analysis-threats');
    list.replaceChildren(...(analysis.enemy_threats || []).map(renderThreat));
    list.hidden = list.children.length === 0;

    const warnings = document.getElementById('live-analysis-warnings');
    warnings.replaceChildren();
    for (const warning of analysis.data_warnings || []) {
      const item = document.createElement('li');
      item.textContent = websiteText('warning', { text: warning });
      warnings.appendChild(item);
    }
    warnings.hidden = warnings.children.length === 0;
  }

  function renderWriter(snapshot) {
    const writerState = snapshot && snapshot.writer && snapshot.writer.state;
    const age = snapshot && snapshot.writer && snapshot.writer.age_seconds;
    if (snapshot && snapshot.state === 'ended') {
      setWriter(websiteText('uploadEnded'), 'ended');
    } else if (writerState === 'offline') {
      setWriter(websiteText('uploadOffline'), 'offline');
    } else if (writerState === 'stale') {
      setWriter(
        Number.isFinite(Number(age)) ? websiteText('uploadDelayedBy', { seconds: Number(age) }) : websiteText('uploadDelayed'),
        'stale'
      );
    } else if (writerState === 'online') {
      setWriter(websiteText('uploadOnline'), 'online');
    } else {
      setWriter(websiteText('waitingCompanion'), 'unknown');
    }
  }

  function renderConnection(snapshot) {
    if (snapshot && snapshot.state === 'ended') {
      setConnection(websiteText('streamEnded'), 'ended');
    } else if (streamOnline) {
      setConnection(websiteText('streamOnline'), 'online');
    } else if (pollTimer) {
      setConnection(websiteText('streamPolling'), 'polling');
    } else {
      setConnection(websiteText('streamConnecting'), 'connecting');
    }
  }

  function updateSortButtons() {
    document.querySelectorAll('[data-sort]').forEach((button) => {
      const active = button.dataset.sort === sort.key;
      button.classList.toggle('on', active);
      button.dataset.direction = active ? sort.direction : '';
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
      const header = button.closest('th');
      if (header) {
        if (active) {
          header.setAttribute(
            'aria-sort',
            sort.direction === 'asc' ? 'ascending' : 'descending'
          );
        } else {
          header.removeAttribute('aria-sort');
        }
      }
    });
    const direction = sort.direction === 'asc' ? 'sortAscending' : 'sortDescending';
    setText('live-sort-description', websiteText(direction, { metric: SORT_LABELS[sort.key] }));
  }

  function renderProgress(snapshot) {
    const values = snapshot.progress || {};
    const recognized = Number(values.recognized) || 0;
    const resolved = Number(values.resolved) || 0;
    const ready = Number(values.ready) || 0;
    const total = Math.max(recognized, 0);
    const denominator = Math.max(total, 1);
    progress.textContent = websiteText('progress', { ready, total });
    setText('live-recognized', recognized);
    setText('live-resolved', resolved);
    setText('live-ready', ready);
    document.getElementById('live-progress-resolved').style.width =
      `${Math.min(100, (resolved / denominator) * 100)}%`;
    document.getElementById('live-progress-ready').style.width =
      `${Math.min(100, (ready / denominator) * 100)}%`;
    progressbar.setAttribute('aria-valuemax', String(total));
    progressbar.setAttribute('aria-valuenow', String(Math.min(ready, total)));
    progressbar.setAttribute(
      'aria-valuetext',
      websiteText('progressDescription', { recognized, resolved, ready })
    );
  }

  function formatUpdatedAt(value) {
    if (!value) return websiteText('awaitingPacket');
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return websiteText('justUpdated');
    return websiteText('updatedAt', { time: date.toLocaleTimeString(document.documentElement.lang, {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit'
    }) });
  }

  function battleTitle(battle) {
    const domain = { air: 'battleAir', ground: 'battleGround', naval: 'battleNaval' }[battle.domain];
    const mode = { arcade: 'modeArcade', historical: 'modeRealistic', simulation: 'modeSimulator' }[battle.mode];
    if (!domain || !mode) return websiteText('unknownBattleMode');
    return websiteText('battleTitle', { domain: websiteText(domain), mode: websiteText(mode) });
  }

  function render(snapshot) {
    if (!snapshot || Number(snapshot.version) < latestVersion) return;
    latestVersion = Number(snapshot.version);
    latestSnapshot = snapshot;

    const battle = snapshot.battle || {};
    title.textContent = battleTitle(battle);
    mapName.textContent = battle.map_name || websiteText('unknownMap');
    updated.textContent = formatUpdatedAt(snapshot.updated_at);
    sessionState.textContent = SESSION_STATES[snapshot.state] || snapshot.state || websiteText('connecting');
    sessionState.dataset.state = snapshot.state || 'connecting';

    renderProgress(snapshot);
    renderTeam('friendly', snapshot.teams && snapshot.teams.friendly);
    renderTeam('enemy', snapshot.teams && snapshot.teams.enemy);
    renderAnalysis(snapshot.analysis, snapshot.state);
    renderWriter(snapshot);

    if (snapshot.state === 'ended') {
      stopPolling();
      if (source) source.close();
    }
    renderConnection(snapshot);
  }

  function cancelSnapshotRequest() {
    snapshotGeneration += 1;
    if (snapshotController) snapshotController.abort();
    snapshotController = null;
  }

  async function fetchSnapshot() {
    cancelSnapshotRequest();
    const generation = snapshotGeneration;
    const controller = new AbortController();
    snapshotController = controller;
    try {
      const response = await fetch(endpoint, {
        cache: 'no-store',
        signal: controller.signal
      });
      if (!response.ok) {
        throw new Error(response.status === 404 ? websiteText('matchNotFound') : `HTTP ${response.status}`);
      }
      const snapshot = await response.json();
      if (generation !== snapshotGeneration || streamOnline) return;
      render(snapshot);
      renderConnection(latestSnapshot);
    } catch (error) {
      if (
        error.name === 'AbortError' ||
        generation !== snapshotGeneration ||
        streamOnline
      ) return;
      streamOnline = false;
      setConnection(error.message || websiteText('connectionFailed'), 'offline');
    } finally {
      if (generation === snapshotGeneration) snapshotController = null;
    }
  }

  function startPolling() {
    if (pollTimer) return;
    pollTimer = window.setInterval(fetchSnapshot, 5000);
    renderConnection(latestSnapshot);
  }

  function stopPolling() {
    if (!pollTimer) return;
    window.clearInterval(pollTimer);
    pollTimer = null;
  }

  function connectEvents() {
    source = new EventSource(`${endpoint}/events`);
    source.addEventListener('snapshot', (event) => {
      streamOnline = true;
      stopPolling();
      cancelSnapshotRequest();
      render(JSON.parse(event.data));
    });
    source.addEventListener('ended', (event) => {
      streamOnline = true;
      cancelSnapshotRequest();
      render(JSON.parse(event.data));
    });
    source.onopen = () => {
      streamOnline = true;
      stopPolling();
      cancelSnapshotRequest();
      renderConnection(latestSnapshot);
    };
    source.onerror = () => {
      if (latestSnapshot && latestSnapshot.state === 'ended') return;
      streamOnline = false;
      startPolling();
    };
  }

  function applySort(key) {
    if (!Object.prototype.hasOwnProperty.call(SORT_LABELS, key)) return;
    if (sort.key === key) {
      sort.direction = sort.direction === 'desc' ? 'asc' : 'desc';
    } else {
      sort = { key, direction: 'desc' };
    }
    updateSortButtons();
    if (latestSnapshot) {
      renderTeam('friendly', latestSnapshot.teams && latestSnapshot.teams.friendly);
      renderTeam('enemy', latestSnapshot.teams && latestSnapshot.teams.enemy);
    }
  }

  document.addEventListener('click', (event) => {
    const sortButton = event.target.closest('#live-app [data-sort]');
    if (sortButton) {
      applySort(sortButton.dataset.sort);
      return;
    }

    const row = event.target.closest('.live-player[data-detail-url]');
    if (!row || event.target.closest('a')) return;
    window.open(row.dataset.detailUrl, '_blank', 'noopener,noreferrer');
  });

  updateSortButtons();
  fetchSnapshot();
  connectEvents();
})();
