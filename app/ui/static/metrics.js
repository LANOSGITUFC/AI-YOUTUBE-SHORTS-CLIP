/* Clipper Studio — Painel de métricas pós-publicação (sem dependências externas) */
(function () {
  'use strict';

  const SERIES_COLOR = '#338ced';
  const METRIC_META = {
    views: { label: 'Views ganhas', kind: 'count' },
    likes: { label: 'Likes', kind: 'count' },
    comments: { label: 'Comentários', kind: 'count' },
    subs: { label: 'Inscritos ganhos', kind: 'count' },
    retention: { label: 'Retenção média', kind: 'pct' },
    ctr: { label: 'CTR', kind: 'pct' },
  };

  const state = { topLimit: 10, period: 'day', data: null, loading: false, resizeObs: null, channelsLoaded: false };

  const escape = (v) => (typeof esc === 'function' ? esc(v) : String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));
  const toast = (msg, type) => (typeof showToast === 'function' ? showToast(msg, type) : console.log(msg));

  const nfCompact = new Intl.NumberFormat('pt-BR', { notation: 'compact', maximumFractionDigits: 1 });
  const nfFull = new Intl.NumberFormat('pt-BR');
  const fmtN = (n) => (n == null ? '—' : Math.abs(n) >= 10000 ? nfCompact.format(n) : nfFull.format(n));
  const fmtPct = (n, d = 1) => (n == null ? '—' : `${Number(n).toFixed(d).replace('.', ',')}%`);

  function fmtBucket(iso, period, long) {
    const d = new Date(`${iso}T00:00:00`);
    if (period === 'month') return d.toLocaleDateString('pt-BR', { month: long ? 'long' : 'short', year: '2-digit' });
    if (period === 'week') return (long ? 'Semana de ' : '') + d.toLocaleDateString('pt-BR', { day: '2-digit', month: '2-digit' });
    return d.toLocaleDateString('pt-BR', long ? { weekday: 'short', day: '2-digit', month: '2-digit' } : { day: '2-digit', month: '2-digit' });
  }

  function fmtDate(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    return d.toLocaleDateString('pt-BR', { day: '2-digit', month: '2-digit', year: '2-digit' });
  }

  function changeBadge(pct) {
    if (pct == null) return '<span class="mx-delta neutral">sem base anterior</span>';
    const up = pct >= 0;
    return `<span class="mx-delta ${up ? 'up' : 'down'}">${up ? '▲' : '▼'} ${fmtPct(Math.abs(pct))} <span class="mx-delta-sub">vs período anterior</span></span>`;
  }

  /* ------------------------------------------------------------------ dados */
  async function loadMetricsView() {
    if (state.loading) return;
    state.loading = true;
    const range = document.getElementById('mxRange')?.value || '30';
    const channel = document.getElementById('mxChannel')?.value || '';
    const params = new URLSearchParams({ period: state.period, range_days: range });
    if (channel) params.set('channel_id', channel);
    try {
      const res = await fetch(`/api/metrics/dashboard?${params}`);
      if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
      state.data = await res.json();
      if (!state.channelsLoaded || !channel) fillChannelFilter(state.data.channels);
      renderAll();
    } catch (err) {
      const k = document.getElementById('mxKpis');
      if (k) k.innerHTML = `<div class="mx-empty">Não foi possível carregar as métricas: ${escape(err.message)}</div>`;
    } finally {
      state.loading = false;
    }
  }

  function fillChannelFilter(channels) {
    const sel = document.getElementById('mxChannel');
    if (!sel || !channels) return;
    const cur = sel.value;
    sel.innerHTML = '<option value="">Todos os canais</option>' + channels
      .slice()
      .sort((a, b) => a.name.localeCompare(b.name))
      .map((c) => `<option value="${c.channel_id}">${escape(c.name)}${c.is_active ? '' : ' (pausado)'}</option>`)
      .join('');
    sel.value = cur;
    state.channelsLoaded = true;
  }

  function metricsSetPeriod(p) {
    state.period = p;
    document.querySelectorAll('.mx-seg button').forEach((b) => {
      const on = b.dataset.period === p;
      b.classList.toggle('active', on);
      b.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    loadMetricsView();
  }

  async function metricsSync() {
    const btn = document.getElementById('mxSyncBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Atualizando…'; }
    try {
      const res = await fetch('/api/metrics/sync', { method: 'POST' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Falha ao sincronizar');
      const errs = (data.real && data.real.errors) || [];
      toast(data.message + (errs.length ? ` (${errs.length} erro(s): ${errs[0]})` : ''), errs.length ? 'error' : 'success');
      await loadMetricsView();
    } catch (err) {
      toast(`Erro ao atualizar métricas: ${err.message}`, 'error');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = 'Atualizar métricas'; }
    }
  }

  async function saveSettings(patch) {
    try {
      const res = await fetch('/api/metrics/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      });
      if (!res.ok) throw new Error('Falha ao salvar');
      return await res.json();
    } catch (err) {
      toast(`Erro ao salvar configuração: ${err.message}`, 'error');
      return null;
    }
  }

  async function metricsToggleAuto(el) {
    const s = await saveSettings({ auto_weights: el.checked });
    if (s) {
      toast(s.auto_weights ? 'Realimentação automática ligada: os pesos seguem o desempenho (no máx. 1x por dia).' : 'Realimentação automática desligada.', 'success');
      if (s.auto_weights) await metricsSync(); else loadMetricsView();
    }
  }

  async function metricsToggleDemo(el) {
    const s = await saveSettings({ demo_mode: el.checked });
    if (!s) return;
    if (s.demo_mode) {
      await metricsSync();
    } else {
      await fetch('/api/metrics/simulated', { method: 'DELETE' });
      toast('Modo demonstração desligado e dados simulados apagados.', 'success');
      loadMetricsView();
    }
  }

  let tuneTimer = null;
  function metricsTune(field, el) {
    const out = document.getElementById(`mxOut_${field}`);
    if (out) out.textContent = field === 'lookback_days' ? `${el.value} dias` : `${el.value}%`;
    clearTimeout(tuneTimer);
    tuneTimer = setTimeout(async () => {
      const s = await saveSettings({ [field]: Number(el.value) });
      if (s) loadMetricsView();
    }, 450);
  }

  async function metricsApplyWeights() {
    try {
      const res = await fetch('/api/metrics/weights/apply', { method: 'POST' });
      const data = await res.json();
      toast(data.applied ? 'Pesos atualizados conforme o desempenho dos canais.' : (data.reason || 'Nada a mudar.'), data.applied ? 'success' : 'info');
      loadMetricsView();
    } catch (err) {
      toast(`Erro ao aplicar pesos: ${err.message}`, 'error');
    }
  }

  /* ------------------------------------------------------------------ render */
  function renderAll() {
    renderBanner();
    renderKpis();
    renderMetricsChart();
    renderChannels();
    renderWeights();
    renderMetricsTop();
  }

  function renderBanner() {
    const el = document.getElementById('mxBanner');
    const d = state.data;
    if (!el || !d) return;
    const demo = d.settings.demo_mode;
    const anyReal = (d.data_sources.youtube || 0) > 0;
    let msg = '';
    if (d.has_simulated) {
      msg = `<strong>Dados simulados.</strong> Enquanto o upload real não estiver conectado, os Shorts publicados recebem números de demonstração. Assim que um canal tiver OAuth do YouTube, os dados reais substituem os simulados automaticamente.`;
    } else if (!anyReal) {
      msg = `<strong>Ainda sem métricas.</strong> Elas aparecem quando houver Shorts publicados (ou com horário de publicação já passado no modo demonstração). Clique em “Atualizar métricas”.`;
    }
    const last = d.settings.last_sync ? `Última coleta: ${new Date(d.settings.last_sync).toLocaleString('pt-BR')}` : 'Nenhuma coleta ainda';
    el.innerHTML = `
      <div class="mx-banner ${d.has_simulated ? 'sim' : ''}">
        <div class="mx-banner-text">${msg || `<strong>Dados reais do YouTube.</strong> Retenção, CTR e inscritos vêm da YouTube Analytics API.`} <span class="mx-muted">${last}.</span></div>
        <label class="mx-switch">
          <input type="checkbox" ${demo ? 'checked' : ''} onchange="metricsToggleDemo(this)">
          <span class="mx-switch-track" aria-hidden="true"></span>
          <span>Modo demonstração</span>
        </label>
      </div>`;
  }

  function renderKpis() {
    const el = document.getElementById('mxKpis');
    const k = state.data?.kpis;
    if (!el || !k) return;
    const tile = (label, value, sub, delta = '') => `
      <div class="mx-kpi">
        <div class="mx-kpi-label">${label}</div>
        <div class="mx-kpi-value">${value}</div>
        ${delta}
        <div class="mx-kpi-sub">${sub}</div>
      </div>`;
    el.innerHTML = [
      tile('Views no período', fmtN(k.views.period), `${fmtN(k.views.lifetime)} no total`, changeBadge(k.views.change_pct)),
      tile('Likes no período', fmtN(k.likes.period), `${fmtN(k.likes.lifetime)} no total`, changeBadge(k.likes.change_pct)),
      tile('Comentários no período', fmtN(k.comments.period), `${fmtN(k.comments.lifetime)} no total`, changeBadge(k.comments.change_pct)),
      tile('Inscritos ganhos', fmtN(k.subs.period), `${fmtN(k.subs.lifetime)} no total`, changeBadge(k.subs.change_pct)),
      tile('Retenção média', fmtPct(k.retention.value), 'média ponderada por views'),
      tile('CTR médio', fmtPct(k.ctr.value, 2), 'impressões → views'),
      tile('Shorts publicados', fmtN(k.posts.period), `${fmtN(k.posts.lifetime)} no total`),
    ].join('');
  }

  /* ---------- gráfico temporal (SVG, um eixo, uma série) ---------- */
  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    const m = v / p;
    return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 2.5 ? 2.5 : m <= 5 ? 5 : 10) * p;
  }

  function renderMetricsChart() {
    const host = document.getElementById('mxChart');
    const d = state.data;
    if (!host || !d) return;
    const metric = document.getElementById('mxMetric')?.value || 'views';
    const meta = METRIC_META[metric];
    const pts = d.timeseries.map((r) => ({ b: r.bucket, v: r[metric] }));
    const hasAny = pts.some((p) => p.v != null && p.v > 0);

    renderChartTable(pts, meta);
    if (!hasAny) {
      host.innerHTML = `<div class="mx-empty">Sem dados de ${meta.label.toLowerCase()} neste período.</div>`;
      return;
    }

    const W = Math.max(280, host.clientWidth || 600);
    const H = W < 520 ? 200 : 260;
    const pad = { l: 46, r: 12, t: 12, b: 26 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;
    const vals = pts.map((p) => p.v || 0);
    const maxV = niceMax(Math.max(...vals));
    const n = pts.length;
    const step = iw / n;
    const x = (i) => pad.l + step * i + step / 2;
    const y = (v) => pad.t + ih - (v / maxV) * ih;
    const fmtAxis = (v) => (meta.kind === 'pct' ? `${Math.round(v)}%` : nfCompact.format(v));

    let grid = '';
    for (let i = 0; i <= 4; i++) {
      const gv = (maxV / 4) * i;
      const gy = y(gv);
      grid += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${gy}" y2="${gy}" class="mx-grid${i === 0 ? ' base' : ''}"/>`;
      grid += `<text x="${pad.l - 6}" y="${gy + 4}" class="mx-axis" text-anchor="end">${fmtAxis(gv)}</text>`;
    }
    const labelEvery = Math.max(1, Math.ceil(n / Math.floor(iw / 58)));
    let xl = '';
    pts.forEach((p, i) => {
      if (i % labelEvery === 0 || i === n - 1) {
        if (i === n - 1 && i % labelEvery !== 0 && (i % labelEvery) < labelEvery / 2) return;
        xl += `<text x="${x(i)}" y="${H - 8}" class="mx-axis" text-anchor="middle">${fmtBucket(p.b, d.period)}</text>`;
      }
    });

    let marks = '';
    if (meta.kind === 'count') {
      const bw = Math.max(2, Math.min(28, step - 2));
      pts.forEach((p, i) => {
        const v = p.v || 0;
        if (v <= 0) return;
        const top = y(v);
        const h = Math.max(1, pad.t + ih - top);
        const r = Math.min(4, bw / 2, h);
        const x0 = x(i) - bw / 2;
        const yb = pad.t + ih;
        marks += `<path d="M${x0},${yb} V${top + r} Q${x0},${top} ${x0 + r},${top} H${x0 + bw - r} Q${x0 + bw},${top} ${x0 + bw},${top + r} V${yb} Z" fill="${SERIES_COLOR}"/>`;
      });
    } else {
      let path = '';
      let pen = false;
      pts.forEach((p, i) => {
        if (p.v == null) { pen = false; return; }
        path += `${pen ? 'L' : 'M'}${x(i)},${y(p.v)} `;
        pen = true;
      });
      marks += `<path d="${path}" fill="none" stroke="${SERIES_COLOR}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
      pts.forEach((p, i) => {
        if (p.v == null) return;
        marks += `<circle cx="${x(i)}" cy="${y(p.v)}" r="${n > 60 ? 2.5 : 4}" fill="${SERIES_COLOR}" stroke="var(--bg-surface)" stroke-width="2"/>`;
      });
    }

    host.innerHTML = `
      <svg class="mx-svg" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${escape(meta.label)} por ${d.period === 'day' ? 'dia' : d.period === 'week' ? 'semana' : 'mês'}">
        ${grid}${xl}${marks}
        <line class="mx-cross" x1="0" x2="0" y1="${pad.t}" y2="${pad.t + ih}" visibility="hidden"/>
        <rect class="mx-hit" x="${pad.l}" y="${pad.t}" width="${iw}" height="${ih}" fill="transparent"/>
      </svg>
      <div class="mx-tip" hidden></div>`;

    const svg = host.querySelector('svg');
    const tip = host.querySelector('.mx-tip');
    const cross = host.querySelector('.mx-cross');
    const hit = host.querySelector('.mx-hit');
    const show = (clientX) => {
      const rect = svg.getBoundingClientRect();
      const sx = ((clientX - rect.left) / rect.width) * W;
      const i = Math.max(0, Math.min(n - 1, Math.floor((sx - pad.l) / step)));
      const p = pts[i];
      cross.setAttribute('x1', x(i));
      cross.setAttribute('x2', x(i));
      cross.setAttribute('visibility', 'visible');
      const val = p.v == null ? 'sem dado' : meta.kind === 'pct' ? fmtPct(p.v, metric === 'ctr' ? 2 : 1) : nfFull.format(p.v);
      tip.innerHTML = `<div class="mx-tip-head">${fmtBucket(p.b, d.period, true)}</div><div class="mx-tip-row"><span class="mx-sw" style="background:${SERIES_COLOR}"></span>${meta.label}<strong>${val}</strong></div>`;
      tip.hidden = false;
      const px = (x(i) / W) * rect.width;
      const tw = tip.offsetWidth;
      tip.style.left = `${Math.max(0, Math.min(rect.width - tw, px + 12 > rect.width - tw ? px - tw - 12 : px + 12))}px`;
      tip.style.top = '8px';
    };
    const hide = () => { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); };
    hit.addEventListener('pointermove', (e) => show(e.clientX));
    hit.addEventListener('pointerdown', (e) => show(e.clientX));
    hit.addEventListener('pointerleave', hide);

    if (!state.resizeObs && 'ResizeObserver' in window) {
      let lastW = host.clientWidth;
      state.resizeObs = new ResizeObserver(() => {
        if (Math.abs(host.clientWidth - lastW) > 8) {
          lastW = host.clientWidth;
          renderMetricsChart();
          renderChannels();
        }
      });
      state.resizeObs.observe(host);
    }
  }

  function renderChartTable(pts, meta) {
    const el = document.getElementById('mxChartTable');
    if (!el) return;
    const p = state.data.period;
    el.innerHTML = `<div class="mx-table-wrap"><table class="mx-table"><thead><tr><th>${p === 'day' ? 'Dia' : p === 'week' ? 'Semana' : 'Mês'}</th><th class="num">${meta.label}</th></tr></thead><tbody>${
      pts.slice().reverse().map((r) => `<tr><td>${fmtBucket(r.b, p, true)}</td><td class="num">${r.v == null ? '—' : meta.kind === 'pct' ? fmtPct(r.v) : nfFull.format(r.v)}</td></tr>`).join('')
    }</tbody></table></div>`;
  }

  function spark(values) {
    const max = Math.max(...values, 0);
    if (!values.length || max <= 0) return '<span class="mx-muted">sem views no período</span>';
    const W = 120;
    const H = 26;
    const bw = W / values.length;
    const bars = values.map((v, i) => {
      if (v <= 0) return '';
      const h = Math.max(1.5, (v / max) * H);
      return `<rect x="${(i * bw + 0.5).toFixed(1)}" y="${(H - h).toFixed(1)}" width="${Math.max(1, bw - 1).toFixed(1)}" height="${h.toFixed(1)}" rx="1" fill="${SERIES_COLOR}"/>`;
    }).join('');
    return `<svg class="mx-spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">${bars}</svg>`;
  }

  function scoreBadge(s) {
    if (s == null) return '<span class="mx-score none" title="Poucos Shorts medidos para dar nota">—</span>';
    return `<span class="mx-score" title="Nota de desempenho (0-100)">${Math.round(s)}</span>`;
  }

  function renderChannels() {
    const el = document.getElementById('mxChannels');
    const d = state.data;
    if (!el || !d) return;
    const rows = d.channels.filter((c) => c.posts > 0 || c.is_active);
    if (!rows.length) {
      el.innerHTML = '<div class="mx-empty">Nenhum canal de destino cadastrado.</div>';
      return;
    }
    const maxViews = Math.max(...rows.map((c) => c.views_period), 1);
    el.innerHTML = `<div class="mx-ch-list">${rows.map((c, i) => `
      <div class="mx-ch">
        <div class="mx-ch-head">
          <span class="mx-rank">${i + 1}</span>
          <div class="mx-ch-name">
            <strong>${escape(c.name)}</strong>
            <span class="mx-muted">${c.is_active ? '' : 'pausado · '}${c.posts} Short(s)${c.simulated ? ' · simulado' : c.oauth_connected ? ' · YouTube' : ''}</span>
          </div>
          ${scoreBadge(c.score)}
        </div>
        <div class="mx-ch-bar" title="Views no período"><span style="width:${(c.views_period / maxViews) * 100}%"></span><em>${fmtN(c.views_period)} views no período</em></div>
        <div class="mx-ch-stats">
          <div><span>Média/Short</span><strong>${fmtN(c.avg_views)}</strong></div>
          <div><span>Engajamento</span><strong>${fmtPct(c.engagement_pct, 2)}</strong></div>
          <div><span>Retenção</span><strong>${fmtPct(c.retention)}</strong></div>
          <div><span>CTR</span><strong>${fmtPct(c.ctr, 2)}</strong></div>
          <div><span>Inscritos</span><strong>${fmtN(c.subs)}</strong></div>
        </div>
        <div class="mx-ch-spark">${spark(c.spark || [])}</div>
      </div>`).join('')}</div>`;
  }

  function renderWeights() {
    const el = document.getElementById('mxWeights');
    const d = state.data;
    if (!el || !d) return;
    const s = d.settings;
    const sug = d.weight_suggestion || { weights: {} };
    const active = d.channels.filter((c) => c.is_active).sort((a, b) => (b.suggested_weight ?? b.weight) - (a.suggested_weight ?? a.weight));
    const nameOf = (id) => (d.channels.find((c) => c.channel_id === Number(id)) || {}).name || `Canal #${id}`;

    const rows = active.map((c) => {
      const cur = c.weight;
      const nw = c.suggested_weight ?? cur;
      const diff = nw - cur;
      return `
        <div class="mx-w-row">
          <div class="mx-w-top">
            <span class="mx-w-name">${escape(c.name)}</span>
            <span class="mx-w-val">${cur}%${diff ? ` → <strong>${nw}%</strong> <span class="mx-delta ${diff > 0 ? 'up' : 'down'}">${diff > 0 ? '▲' : '▼'}${Math.abs(diff)}</span>` : ''}</span>
          </div>
          <div class="mx-w-bar"><span class="mx-w-fill" style="width:${nw}%"></span><span class="mx-w-cur" style="left:${cur}%" title="Peso atual ${cur}%"></span></div>
        </div>`;
    }).join('');

    const hist = (d.weight_history || []).slice(0, 4).map((h) => `
      <li><span class="mx-muted">${new Date(h.at).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })} · ${h.mode === 'auto' ? 'automático' : 'manual'}</span>
      ${(h.changes || []).map((ch) => `${escape(nameOf(ch.channel_id))} ${ch.from}%→${ch.to}%`).join(', ') || 'sem mudanças'}</li>`).join('');

    el.innerHTML = `
      <label class="mx-switch mx-switch-block">
        <input type="checkbox" ${s.auto_weights ? 'checked' : ''} onchange="metricsToggleAuto(this)">
        <span class="mx-switch-track" aria-hidden="true"></span>
        <span><strong>Realimentar pesos automaticamente</strong><br><span class="mx-muted">Canal com melhor desempenho ganha mais peso na distribuição (no máximo 1 ajuste por dia; canais pausados não mudam).</span></span>
      </label>

      <div class="mx-tune">
        <label><span>Força do ajuste <output id="mxOut_strength">${s.strength}%</output></span>
          <input type="range" min="0" max="100" step="5" value="${s.strength}" oninput="metricsTune('strength', this)"></label>
        <label><span>Peso mínimo por canal <output id="mxOut_min_weight">${s.min_weight}%</output></span>
          <input type="range" min="0" max="30" step="1" value="${s.min_weight}" oninput="metricsTune('min_weight', this)"></label>
        <label><span>Janela da nota <output id="mxOut_lookback_days">${s.lookback_days} dias</output></span>
          <input type="range" min="7" max="90" step="7" value="${s.lookback_days}" oninput="metricsTune('lookback_days', this)"></label>
      </div>

      ${active.length ? `<div class="mx-w-legend"><span><i class="mx-w-key fill"></i>sugerido</span><span><i class="mx-w-key cur"></i>atual</span></div><div class="mx-w-list">${rows}</div>` : '<div class="mx-empty">Nenhum canal ativo.</div>'}
      ${sug.reason ? `<p class="mx-muted mx-w-reason">${escape(sug.reason)}</p>` : ''}
      <div class="mx-w-actions">
        <button class="btn btn-secondary btn-sm" onclick="metricsApplyWeights()" ${sug.changed ? '' : 'disabled'}>Aplicar sugestão agora</button>
        ${s.last_weight_update ? `<span class="mx-muted">Último ajuste: ${new Date(s.last_weight_update).toLocaleString('pt-BR')}</span>` : ''}
      </div>
      ${hist ? `<details class="mx-w-hist"><summary>Histórico de ajustes</summary><ul>${hist}</ul></details>` : ''}`;
  }

  function renderMetricsTop() {
    const el = document.getElementById('mxTop');
    const d = state.data;
    if (!el || !d) return;
    const key = document.getElementById('mxTopSort')?.value || 'score';
    const val = (c) => (key === 'engagement' ? (c.likes + c.comments) / Math.max(1, c.views) : c[key] ?? -1);
    const sorted = d.top_clips.slice().sort((a, b) => val(b) - val(a));
    const list = sorted.slice(0, state.topLimit);
    if (!list.length) {
      el.innerHTML = '<div class="mx-empty">Nenhum Short com métricas ainda.</div>';
      return;
    }
    el.innerHTML = `<ol class="mx-top">${list.map((c, i) => {
      const thumb = c.thumbnail_url ? `<img src="${escape(c.thumbnail_url)}" alt="" loading="lazy">` : '<div class="mx-thumb-ph" aria-hidden="true">▶</div>';
      const title = c.youtube_url ? `<a href="${escape(c.youtube_url)}" target="_blank" rel="noopener">${escape(c.title)}</a>` : escape(c.title);
      return `
        <li class="mx-top-item">
          <span class="mx-rank">${i + 1}</span>
          <div class="mx-thumb">${thumb}</div>
          <div class="mx-top-body">
            <div class="mx-top-title">${title}</div>
            <div class="mx-muted">${escape(c.channel_name)}${c.streamer ? ` · ${escape(c.streamer)}` : ''} · ${fmtDate(c.published_at)}${c.source === 'simulated' ? ' · simulado' : ''}</div>
            <div class="mx-chips">
              <span><b>${fmtN(c.views)}</b> views</span>
              <span><b>${fmtN(c.likes)}</b> likes</span>
              <span><b>${fmtN(c.comments)}</b> coment.</span>
              <span><b>${fmtPct(c.retention)}</b> retenção</span>
              <span><b>${fmtPct(c.ctr, 2)}</b> CTR</span>
              <span><b>${fmtN(c.subs)}</b> inscritos</span>
            </div>
          </div>
          ${scoreBadge(c.score)}
        </li>`;
    }).join('')}</ol>${sorted.length > list.length ? `<button class="btn btn-ghost btn-sm mx-more" onclick="metricsMoreTop()">Mostrar mais (${sorted.length - list.length} restantes)</button>` : ''}`;
  }

  function metricsMoreTop() {
    state.topLimit += 10;
    renderMetricsTop();
  }

  window.loadMetricsView = loadMetricsView;
  window.metricsSetPeriod = metricsSetPeriod;
  window.metricsSync = metricsSync;
  window.metricsToggleAuto = metricsToggleAuto;
  window.metricsToggleDemo = metricsToggleDemo;
  window.metricsTune = metricsTune;
  window.metricsApplyWeights = metricsApplyWeights;
  window.renderMetricsChart = renderMetricsChart;
  window.renderMetricsTop = renderMetricsTop;
  window.metricsMoreTop = metricsMoreTop;
})();
