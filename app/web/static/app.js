const websiteText = (() => {
  const catalog = JSON.parse(document.getElementById('website-messages').textContent);
  return (key, values = {}) =>
    (catalog[key] || key).replace(/\{(\w+)\}/g, (slot, name) => values[name] ?? slot);
})();

// 表格排序、多选筛选、主题切换。无依赖。

(function () {
  const root = document.documentElement;
  const toggle = document.getElementById('theme-toggle');
  document.querySelectorAll('.language-picker a').forEach((link) => {
    link.addEventListener('click', () => { link.hash = window.location.hash; });
  });
  if (toggle) {
    toggle.addEventListener('click', () => {
      const now = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
      root.setAttribute('data-theme', now);
      localStorage.setItem('theme', now);
    });
  }

  const table = document.getElementById('veh-table');
  if (!table) return;

  const tbody = table.tBodies[0];
  const rows = Array.from(tbody.rows);
  const counter = document.getElementById('row-count');

  // 每个维度一个集合。空集 = 该维度不过滤。
  // 同维度内多选取并集，维度之间取交集：选「地面+空中」再叠「苏联」，
  // 得到的是「苏联的地面或空中载具」。
  const selected = { mode: new Set(), type: new Set(), country: new Set(), rank: new Set() };
  let term = '';
  let matched = rows;          // 通过筛选的行，分页在它上面切
  let page = 1;
  let perPage = 50;

  function matches(row) {
    for (const [facet, chosen] of Object.entries(selected)) {
      if (chosen.size && !chosen.has(row.dataset[facet] || '')) return false;
    }
    return !term || row.dataset.unit.toLowerCase().includes(term);
  }

  function renderPager() {
    const pager = document.getElementById('pager');
    if (!pager) return;
    const box = document.getElementById('pager-pages');
    const total = perPage ? Math.max(1, Math.ceil(matched.length / perPage)) : 1;
    page = Math.min(page, total);

    pager.querySelector('[data-page="prev"]').disabled = page <= 1;
    pager.querySelector('[data-page="next"]').disabled = page >= total;

    // 页码：首尾各留一个，当前页左右各一个，中间用省略号
    const want = new Set([1, total, page - 1, page, page + 1]);
    box.innerHTML = '';
    let last = 0;
    for (let n = 1; n <= total; n++) {
      if (!want.has(n)) continue;
      if (n - last > 1) {
        const gap = document.createElement('span');
        gap.className = 'gap'; gap.textContent = '…';
        box.appendChild(gap);
      }
      const btn = document.createElement('button');
      btn.textContent = n;
      if (n === page) btn.classList.add('on');
      btn.addEventListener('click', () => { page = n; apply(false); });
      box.appendChild(btn);
      last = n;
    }
    pager.hidden = total <= 1 && matched.length <= perPage;
  }

  function apply(resetPage = true) {
    if (resetPage) page = 1;
    matched = rows.filter(matches);

    const from = perPage ? (page - 1) * perPage : 0;
    const to = perPage ? from + perPage : matched.length;
    const visible = new Set(matched.slice(from, to));
    for (const row of rows) row.hidden = !visible.has(row);

    if (counter) {
      counter.textContent = perPage && matched.length > perPage
        ? websiteText('vehicleRange', { start: from + 1, end: Math.min(to, matched.length), total: matched.length })
        : websiteText('vehicleCount', { count: matched.length, total: rows.length });
    }
    renderPager();
    updateFilterBadge();
  }

  function updateFilterBadge() {
    const n = Object.values(selected).reduce((sum, s) => sum + s.size, 0);
    const badge = document.getElementById('filter-count');
    const clear = document.getElementById('filter-clear');
    if (badge) { badge.textContent = n; badge.hidden = n === 0; }
    if (clear) clear.hidden = n === 0;
  }

  document.querySelectorAll('.fopt input[data-facet]').forEach(box => {
    box.addEventListener('change', () => {
      const set = selected[box.dataset.facet];
      if (!set) return;
      box.checked ? set.add(box.value) : set.delete(box.value);
      apply();
    });
  });

  const filterToggle = document.getElementById('filter-toggle');
  const drawer = document.getElementById('filters');
  if (filterToggle && drawer) {
    filterToggle.addEventListener('click', () => {
      const open = drawer.hidden;
      drawer.hidden = !open;
      filterToggle.setAttribute('aria-expanded', String(open));
    });
  }

  const clearBtn = document.getElementById('filter-clear');
  if (clearBtn) {
    clearBtn.addEventListener('click', () => {
      Object.values(selected).forEach(s => s.clear());
      document.querySelectorAll('.fopt input[data-facet]').forEach(b => (b.checked = false));
      apply();
    });
  }

  const pager = document.getElementById('pager');
  if (pager) {
    pager.querySelector('[data-page="prev"]').addEventListener('click', () => {
      if (page > 1) { page--; apply(false); }
    });
    pager.querySelector('[data-page="next"]').addEventListener('click', () => {
      page++; apply(false);
    });
    document.getElementById('per-page').addEventListener('change', (e) => {
      perPage = parseInt(e.target.value, 10) || 0;
      apply();
    });
  }

  const filter = document.getElementById('unit-filter');
  if (filter) {
    filter.addEventListener('input', (e) => {
      term = e.target.value.trim().toLowerCase();
      apply();
    });
  }

  // 排序：数值列读 data-v，文本列读 textContent。排完回到第一页。
  const headers = Array.from(table.tHead.rows[0].cells);
  headers.forEach((th, index) => {
    if (!th.dataset.sort) return;
    th.addEventListener('click', () => {
      const numeric = th.dataset.sort === 'num';
      const asc = th.classList.contains('sorted') ? !th.classList.contains('asc') : !numeric;
      headers.forEach(h => h.classList.remove('sorted', 'asc'));
      th.classList.add('sorted');
      if (asc) th.classList.add('asc');

      rows.sort((a, b) => {
        const pick = (row) => {
          const cell = row.cells[index];
          return numeric
            ? parseFloat(cell.dataset.v || cell.textContent.replace(/,/g, '')) || 0
            : cell.textContent.trim().toLowerCase();
        };
        const x = pick(a), y = pick(b);
        return x < y ? (asc ? -1 : 1) : x > y ? (asc ? 1 : -1) : 0;
      });
      const frag = document.createDocumentFragment();
      rows.forEach(r => frag.appendChild(r));
      tbody.appendChild(frag);
      apply();
    });
  });

  apply();
})();

// ═══════════════════ 三块切换 + 热力图上色 ═══════════════════

(function () {
  // ---- 分块切换。用 hash 记住位置，刷新/分享链接能回到同一块 ----
  const tabs = [...document.querySelectorAll('.tab[data-tab]')];
  if (tabs.length) {
    const show = (name) => {
      tabs.forEach(t => t.classList.toggle('on', t.dataset.tab === name));
      document.querySelectorAll('.tab-panel').forEach(p =>
        p.classList.toggle('on', p.id === 'panel-' + name));
    };
    tabs.forEach(t => t.addEventListener('click', () => {
      show(t.dataset.tab);
      history.replaceState(null, '', '#' + t.dataset.tab);
    }));
    const initial = location.hash.slice(1);
    if (initial && tabs.some(t => t.dataset.tab === initial)) show(initial);
  }

  // ---- 热力图 ----
  const table = document.getElementById('heat-table');
  if (!table) return;

  const ranges = JSON.parse(table.dataset.ranges || '{}');
  const cells = [...table.querySelectorAll('td.hc')];
  const scale = document.getElementById('heat-scale');
  const formula = document.getElementById('heat-formula');

  // 顺序型：单一色相由浅到深。发散型：双色相 + 中性中点（胜率的 50%）。
  // 用 color-mix 走 oklab，明度过渡比 sRGB 线性插值均匀。
  const SEQ = 'var(--mode-arcade)';
  const DIV_LO = 'var(--bad)', DIV_HI = 'var(--good)';

  const META = {
    kd:      { scale: 'sequential', decimals: 2, suffix: '' },
    winrate: { scale: 'diverging',  decimals: 1, suffix: '%', mid: 50 },
    kr:       { scale: 'sequential', decimals: 2, suffix: '' },
    missions: { scale: 'sequential', decimals: 0, suffix: '' },
  };

  function paint(metric) {
    const meta = META[metric];
    const range = ranges[metric];
    if (!meta || !range) return;

    for (const cell of cells) {
      const raw = cell.dataset[metric];
      const label = cell.querySelector('span');
      if (raw === undefined || raw === '') {
        cell.classList.add('empty');
        cell.style.background = '';
        label.textContent = '';
        continue;
      }
      cell.classList.remove('empty');
      const value = parseFloat(raw);
      label.textContent = value.toFixed(meta.decimals) + meta.suffix;

      let pct, color;
      if (meta.scale === 'diverging') {
        // 以中点为界，向两侧各自归一化 —— 50% 永远是中性色
        const span = Math.max(meta.mid - range.min, range.max - meta.mid) || 1;
        const off = (value - meta.mid) / span;             // -1 … 1
        pct = Math.min(Math.abs(off), 1) * 78;
        color = off >= 0 ? DIV_HI : DIV_LO;
      } else {
        const span = (range.max - range.min) || 1;
        pct = ((value - range.min) / span) * 82;
        color = SEQ;
      }
      cell.style.background =
        `color-mix(in oklab, ${color} ${pct.toFixed(1)}%, var(--surface-2))`;
      // 底色深到一定程度就把字翻白，保证可读
      cell.style.setProperty('--hc-ink', pct > 45 ? '#fff' : 'var(--ink-1)');
    }

    if (scale) {
      const bar = scale.querySelector('i');
      bar.style.background = meta.scale === 'diverging'
        ? `linear-gradient(90deg, ${DIV_LO}, var(--surface-3), ${DIV_HI})`
        : `linear-gradient(90deg, var(--surface-2), ${SEQ})`;
      scale.querySelector('.lo').textContent =
        range.min.toFixed(meta.decimals) + meta.suffix;
      scale.querySelector('.hi').textContent =
        range.max.toFixed(meta.decimals) + meta.suffix;
    }
  }

  const FORMULA = {
    kd: websiteText('heatKd'),
    winrate: websiteText('heatWinrate'),
    kr: websiteText('heatKr'),
    missions: websiteText('heatMissions'),
  };

  document.querySelectorAll('#heat-metric button').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#heat-metric button').forEach(b => b.classList.remove('on'));
      btn.classList.add('on');
      paint(btn.dataset.metric);
      if (formula) formula.textContent = FORMULA[btn.dataset.metric] || '';
    });
  });

  paint('kd');
})();
