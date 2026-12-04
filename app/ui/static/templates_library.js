/* Clipper Studio — Biblioteca de Templates (layout, legenda, efeitos, trilhas, lote) */
(function () {
  'use strict';

  const KIND_LABEL = { combo: 'Combo', layout: 'Layout', caption: 'Legenda', effects: 'Efeitos', audio: 'Trilha' };
  const SECTION_LABEL = { layout: 'Layout', caption: 'Legenda', effects: 'Efeitos', audio: 'Trilha sonora' };
  const MOTION_LABEL = { none: '', 'punch-in': 'Punch-in', 'slow-push': 'Zoom lento', 'auto-zoom': 'Auto-zoom' };
  const TIN_LABEL = { 'hard-cut': '', 'dip-to-black': 'Fade preto', 'white-flash': 'Flash branco', defocus: 'Desfoque', 'signal-glitch': 'Glitch' };
  const TOUT_LABEL = { none: '', 'dip-to-black': 'Sai em preto', 'white-flash': 'Sai em branco' };
  const SHAKE_LABEL = { none: '', hook: 'Tremida no gancho', full: 'Tremida forte', category: 'Tremida auto' };

  const st = {
    templates: [],
    counts: {},
    filter: 'all',
    captionPresets: [],
    audio: null,
    applyClips: [],
    applyChecked: new Set(),
    builderCustom: new Set(),
  };

  const $ = (id) => document.getElementById(id);
  const escH = (v) => (typeof esc === 'function' ? esc(v) : String(v ?? ''));
  const toast = (m, t) => (typeof showToast === 'function' ? showToast(m, t) : null);

  async function api(url, opts) {
    const res = await fetch(url, opts);
    let data = {};
    try { data = await res.json(); } catch (e) { /* sem corpo */ }
    if (!res.ok) throw new Error(data.detail || `Erro ${res.status}`);
    return data;
  }
  const jsonOpts = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });

  /* ---------------- carregamento ---------------- */

  async function loadTemplates() {
    const data = await api('/api/templates');
    st.templates = data.templates || [];
    st.counts = data.counts || {};
    const nav = $('navCountTemplates');
    if (nav) nav.textContent = String(st.templates.length);
  }

  async function loadCaptionPresets() {
    if (st.captionPresets.length) return;
    try {
      const data = await api('/api/caption-presets');
      st.captionPresets = data.presets || [];
    } catch (e) { /* ignora */ }
  }

  async function loadAudio() {
    try { st.audio = await api('/api/audio-library'); } catch (e) { st.audio = null; }
  }

  window.tplLoadView = async function () {
    try {
      await Promise.all([loadTemplates(), loadCaptionPresets(), loadAudio()]);
    } catch (e) {
      toast(`Erro ao carregar templates: ${e.message}`, 'error');
    }
    tplRender();
    renderAudio();
  };

  /* ---------------- filtros e grade ---------------- */

  window.tplSetFilter = function (f) {
    st.filter = f;
    document.querySelectorAll('[data-tpl-filter]').forEach((b) => b.classList.toggle('active', b.dataset.tplFilter === f));
    tplRender();
  };

  function visibleTemplates() {
    const q = ($('tplSearch')?.value || '').trim().toLowerCase();
    return st.templates.filter((t) => {
      if (st.filter === 'favorites' && !t.favorite) return false;
      if (st.filter === 'mine' && t.builtin) return false;
      if (!['all', 'favorites', 'mine'].includes(st.filter) && t.kind !== st.filter) return false;
      if (q && !(`${t.name} ${t.description || ''}`.toLowerCase().includes(q))) return false;
      return true;
    }).sort((a, b) => Number(b.favorite) - Number(a.favorite));
  }

  function tplRender() {
    document.querySelectorAll('.tpl-count').forEach((el) => {
      const k = el.dataset.count;
      el.textContent = k === 'all' ? String(st.templates.length) : String(st.counts[k] ?? '');
    });
    const grid = $('tplGrid');
    if (!grid) return;
    const items = visibleTemplates();
    if (!items.length) {
      grid.innerHTML = `<div class="tpl-empty">${st.filter === 'mine'
        ? 'Você ainda não salvou templates. Use "+ Criar template" ou "Salvar como template" no editor de um clipe.'
        : st.filter === 'favorites' ? 'Nenhum favorito ainda. Toque na ★ de um template para guardar aqui.' : 'Nenhum template encontrado.'}</div>`;
      return;
    }
    grid.innerHTML = items.map(cardHtml).join('');
  }
  window.tplRender = tplRender;

  function cardHtml(t) {
    const id = escH(t.id);
    const sourceTag = t.source === 'layout_editor' ? 'Editor visual' : (t.builtin ? 'Pronto' : 'Meu');
    return `
      <article class="tpl-card ${t.favorite ? 'is-fav' : ''}">
        ${thumbHtml(t)}
        <div class="tpl-meta">
          <div class="tpl-name-row">
            <span class="tpl-name" title="${escH(t.name)}">${escH(t.name)}</span>
            <span class="tpl-kind">${escH(KIND_LABEL[t.kind] || t.kind)}</span>
          </div>
          <span class="tpl-desc">${escH(t.description || sourceTag)}</span>
          ${comboChipsHtml(t)}
        </div>
        <div class="tpl-actions">
          <button class="btn btn-primary btn-sm" onclick="tplOpenApply('${id}')">Aplicar</button>
          <button class="btn btn-sm tpl-star ${t.favorite ? 'on' : ''}" onclick="tplToggleFavorite('${id}')"
            aria-pressed="${t.favorite ? 'true' : 'false'}" title="${t.favorite ? 'Tirar dos favoritos' : 'Favoritar'}">${t.favorite ? '★' : '☆'}</button>
          ${t.builtin || t.source === 'layout_editor'
            ? `<button class="btn btn-ghost btn-sm" onclick="tplDuplicate('${id}')" title="Copiar para Meus templates e editar">Duplicar</button>`
            : `<button class="btn btn-ghost btn-sm" onclick="tplEdit('${id}')">Editar</button>
               <button class="btn btn-danger btn-sm" onclick="tplDelete('${id}')">Excluir</button>`}
        </div>
      </article>`;
  }

  function comboChipsHtml(t) {
    const cfg = t.config || {};
    if (!cfg.layout || (!cfg.effects && !cfg.audio)) return '';
    const fx = fxChips(cfg.effects).filter((c) => c !== 'Sem efeitos').map((c) => `<span class="tpl-fx-chip">${escH(c)}</span>`);
    const au = cfg.audio ? audioChips(cfg.audio).filter((c) => c !== 'Sem música').map((c) => `<span class="tpl-fx-chip is-audio">${escH(c)}</span>`) : [];
    const all = fx.concat(au);
    return all.length ? `<div class="tpl-chip-row">${all.join('')}</div>` : '';
  }

  /* ---------------- miniaturas ---------------- */

  function pct(v, total) { return `${((Number(v) || 0) / total * 100).toFixed(2)}%`; }

  function boxStyle(b) {
    return `left:${pct(b.x, 1080)};top:${pct(b.y, 1920)};width:${pct(b.w, 1080)};height:${pct(b.h, 1920)};`;
  }

  function captionStyle(cap) {
    const cfg = (cap && cap.caption_config) || {};
    const p = st.captionPresets.find((x) => x.id === (cap && cap.caption_preset)) || {};
    const primary = cfg.primary_color || p.primary || '#FFFFFF';
    const hl = cfg.highlight_color || p.highlight || '#FACC15';
    const outline = cfg.outline_color || p.outline || '#000000';
    const upper = cfg.uppercase !== undefined ? cfg.uppercase : (p.upper !== undefined ? p.upper : true);
    const isBox = cfg.style_mode === 'box_caption' || cfg.border_style === 3 || p.borderStyle === 3;
    const back = cfg.back_color || p.back || '#000000';
    const ow = Math.min(4, Math.max(1, Math.round((cfg.outline_width ?? p.outlinePx ?? 5) / 2)));
    const shadow = `-${ow}px -${ow}px 0 ${outline}, ${ow}px -${ow}px 0 ${outline}, -${ow}px ${ow}px 0 ${outline}, ${ow}px ${ow}px 0 ${outline}`;
    const words = cfg.style_mode === 'single_word' || (cfg.words_per_line || p.wordsPerLine) === 1 ? 1 : 2;
    return { primary, hl, upper, isBox, back, shadow, words, font: cfg.font_name || '' };
  }

  function captionSampleHtml(cap, extraClass) {
    const s = captionStyle(cap);
    const w1 = s.upper ? 'OLHA' : 'Olha';
    const w2 = s.upper ? 'ISSO' : 'isso';
    const boxCss = s.isBox ? `background:${escH(s.back)};` : '';
    const fontCss = s.font ? `font-family:'${escH(s.font)}', Inter, sans-serif;` : '';
    const inner = s.words === 1
      ? `<span style="color:${escH(s.hl)}">${w2}</span>`
      : `${w1} <span style="color:${escH(s.hl)}">${w2}</span>`;
    return `<span class="tpl-cap-sample ${s.isBox ? 'is-box' : ''} ${extraClass || ''}" style="color:${escH(s.primary)};text-shadow:${s.isBox ? 'none' : s.shadow};${boxCss}${fontCss}">${inner}</span>`;
  }

  function fxChips(eff) {
    if (!eff) return [];
    const chips = [MOTION_LABEL[eff.motion_type], TIN_LABEL[eff.transition_type], TOUT_LABEL[eff.transition_out], SHAKE_LABEL[eff.shake_mode]];
    if (eff.progress_bar) chips.push('Barra de progresso');
    if (eff.auto_color && eff.auto_color.enabled) chips.push(eff.auto_color.glow ? 'Cor + brilho' : 'AutoColor');
    const out = chips.filter(Boolean);
    return out.length ? out : ['Sem efeitos'];
  }

  function audioTitle(fn) {
    if (!fn) return '';
    const cat = (st.audio && st.audio.catalog) || [];
    const hit = cat.find((c) => c.filename === fn);
    return hit ? hit.title : fn;
  }

  function audioChips(aud) {
    if (!aud) return [];
    const out = [];
    if (aud.bgm_file) out.push(`♪ ${audioTitle(aud.bgm_file)}`);
    if (aud.sfx_intro) out.push(`🔊 ${audioTitle(aud.sfx_intro)}`);
    return out.length ? out : ['Sem música'];
  }

  function thumbHtml(t) {
    const cfg = t.config || {};
    const lay = cfg.layout && cfg.layout.layout;
    const eff = cfg.effects;
    const fxCls = eff ? `${eff.shake_mode && eff.shake_mode !== 'none' ? 'fx-shake' : ''} ${eff.motion_type && eff.motion_type !== 'none' ? 'fx-zoom' : ''}` : '';

    if (lay || cfg.layout) {
      let inner = '';
      if (lay) {
        if (lay.background !== 'black') inner += '<div class="tpl-bg-blur"></div>';
        inner += `<div class="tpl-box tpl-box-game" style="${boxStyle(lay.game.dst)}">Game</div>`;
        if (lay.has_cam) inner += `<div class="tpl-box tpl-box-cam" style="${boxStyle(lay.cam.dst)}">Cam</div>`;
        const capCss = boxStyle(lay.caption);
        inner += `<div class="tpl-box tpl-box-cap" style="${capCss}">${cfg.caption ? captionSampleHtml(cfg.caption, 'is-small') : 'Legenda'}</div>`;
      } else {
        inner += `<div class="tpl-box tpl-box-game" style="left:0;top:0;width:100%;height:100%">${escH(cfg.layout.crop_mode || '')}</div>`;
      }
      return `<div class="tpl-thumb ${fxCls}" aria-hidden="true">${inner}</div>`;
    }
    if (cfg.caption) {
      return `<div class="tpl-thumb tpl-thumb-wide" aria-hidden="true" style="background:repeating-linear-gradient(135deg,#1f4d3a 0 10px,#1a4232 10px 20px)">${captionSampleHtml(cfg.caption)}</div>`;
    }
    if (eff) {
      return `<div class="tpl-thumb tpl-thumb-wide ${fxCls}" aria-hidden="true"><div class="tpl-fx">${fxChips(eff).map((c) => `<span class="tpl-fx-chip">${escH(c)}</span>`).join('')}</div></div>`;
    }
    if (cfg.audio) {
      return `<div class="tpl-thumb tpl-thumb-wide" aria-hidden="true"><div class="tpl-fx">${audioChips(cfg.audio).map((c) => `<span class="tpl-fx-chip is-audio">${escH(c)}</span>`).join('')}</div></div>`;
    }
    return '<div class="tpl-thumb tpl-thumb-wide" aria-hidden="true"></div>';
  }

  /* ---------------- favoritos / excluir / duplicar ---------------- */

  window.tplToggleFavorite = async function (id) {
    const t = st.templates.find((x) => x.id === id);
    if (!t) return;
    try {
      const data = await api(`/api/templates/${encodeURIComponent(id)}/favorite`, jsonOpts('POST', { favorite: !t.favorite }));
      t.favorite = data.favorite;
      tplRender();
    } catch (e) { toast(e.message, 'error'); }
  };

  window.tplDelete = async function (id) {
    const t = st.templates.find((x) => x.id === id);
    if (!t || !confirm(`Excluir o template "${t.name}"? Os clipes que já usam ele não mudam.`)) return;
    try {
      await api(`/api/templates/${encodeURIComponent(id)}`, { method: 'DELETE' });
      toast('Template excluído.', 'success');
      await loadTemplates();
      tplRender();
    } catch (e) { toast(e.message, 'error'); }
  };

  window.tplDuplicate = function (id) {
    const t = st.templates.find((x) => x.id === id);
    if (!t) return;
    tplOpenBuilder(t, true);
  };

  window.tplEdit = function (id) {
    const t = st.templates.find((x) => x.id === id);
    if (t) tplOpenBuilder(t, false);
  };

  /* ---------------- aplicar em lote ---------------- */

  function templateOptionsHtml(selectedId, placeholder) {
    const groups = ['combo', 'layout', 'caption', 'effects', 'audio'];
    let html = placeholder ? `<option value="">${escH(placeholder)}</option>` : '';
    const favs = st.templates.filter((t) => t.favorite);
    if (favs.length) {
      html += `<optgroup label="★ Favoritos">${favs.map((t) => `<option value="${escH(t.id)}">${escH(t.name)}</option>`).join('')}</optgroup>`;
    }
    groups.forEach((k) => {
      const list = st.templates.filter((t) => t.kind === k);
      if (!list.length) return;
      html += `<optgroup label="${escH(KIND_LABEL[k])}">${list.map((t) => `<option value="${escH(t.id)}">${escH(t.name)}${t.builtin ? '' : ' (meu)'}</option>`).join('')}</optgroup>`;
    });
    return html;
  }

  async function fetchAllClips() {
    try {
      const res = await fetch('/api/clips');
      const data = await res.json();
      return Array.isArray(data) ? data : (data.clips || []);
    } catch (e) {
      return (typeof clipsCache !== 'undefined' && clipsCache) || [];
    }
  }

  window.tplOpenApply = async function (templateId) {
    if (!st.templates.length) {
      try { await Promise.all([loadTemplates(), loadCaptionPresets()]); } catch (e) { toast(e.message, 'error'); return; }
    }
    const sel = $('tplApplySelect');
    sel.innerHTML = templateOptionsHtml(templateId, templateId ? '' : 'Escolha um template...');
    sel.value = templateId || '';
    $('tplApplySearch').value = '';
    $('tplApplyRender').checked = false;
    $('tplApplyMsg').textContent = 'Carregando clipes...';
    st.applyChecked = new Set(typeof selectedClipIds !== 'undefined' ? Array.from(selectedClipIds) : []);
    tplApplyRefreshSections();
    openModal('tplApplyModal');
    const clips = await fetchAllClips();
    st.applyClips = clips.filter((c) => c.status !== 'discarded' && c.status !== 'published');
    $('tplApplyMsg').textContent = '';
    tplRenderApplyClips();
  };

  window.tplApplyRefreshSections = function () {
    const t = st.templates.find((x) => x.id === $('tplApplySelect').value);
    const box = $('tplApplySections');
    $('tplApplyTitle').textContent = t ? `Aplicar "${t.name}"` : 'Aplicar template';
    if (!t) { box.innerHTML = ''; return; }
    const secs = Object.keys(t.config || {});
    box.innerHTML = secs.length > 1
      ? secs.map((s) => `<label><input type="checkbox" data-tpl-section="${s}" checked> ${escH(SECTION_LABEL[s] || s)}</label>`).join('')
      : '';
  };

  function clipLabel(c) {
    const title = c.title || `Clipe #${c.id}`;
    return { title, meta: `#${c.id} · ${Math.round(c.duration || ((c.end || 0) - (c.start || 0)))}s · ${c.status || ''}` };
  }

  window.tplRenderApplyClips = function () {
    const q = ($('tplApplySearch').value || '').trim().toLowerCase();
    const list = st.applyClips.filter((c) => !q || `${c.title || ''} ${c.id}`.toLowerCase().includes(q));
    const box = $('tplApplyClips');
    if (!list.length) {
      box.innerHTML = '<div class="tpl-muted" style="padding:8px;">Nenhum clipe disponível.</div>';
    } else {
      box.innerHTML = list.map((c) => {
        const l = clipLabel(c);
        return `<label class="tpl-apply-clip">
          <input type="checkbox" data-clip-id="${c.id}" ${st.applyChecked.has(c.id) ? 'checked' : ''} onchange="tplApplyToggleClip(${c.id}, this.checked)">
          <span class="tpl-apply-clip-name" title="${escH(l.title)}">${escH(l.title)}</span>
          <span class="tpl-apply-clip-meta">${escH(l.meta)}</span>
        </label>`;
      }).join('');
    }
    $('tplApplyCount').textContent = `(${st.applyChecked.size} selecionado${st.applyChecked.size === 1 ? '' : 's'})`;
  };

  window.tplApplyToggleClip = function (id, on) {
    if (on) st.applyChecked.add(id); else st.applyChecked.delete(id);
    $('tplApplyCount').textContent = `(${st.applyChecked.size} selecionado${st.applyChecked.size === 1 ? '' : 's'})`;
  };

  window.tplApplySelectAll = function (on) {
    const q = ($('tplApplySearch').value || '').trim().toLowerCase();
    st.applyClips.filter((c) => !q || `${c.title || ''} ${c.id}`.toLowerCase().includes(q))
      .forEach((c) => { if (on) st.applyChecked.add(c.id); else st.applyChecked.delete(c.id); });
    tplRenderApplyClips();
  };

  window.tplSubmitApply = async function () {
    const templateId = $('tplApplySelect').value;
    if (!templateId) { $('tplApplyMsg').textContent = 'Escolha um template.'; return; }
    if (!st.applyChecked.size) { $('tplApplyMsg').textContent = 'Marque pelo menos um clipe.'; return; }
    const secBoxes = Array.from(document.querySelectorAll('#tplApplySections [data-tpl-section]'));
    const sections = secBoxes.length ? secBoxes.filter((b) => b.checked).map((b) => b.dataset.tplSection) : null;
    if (sections && !sections.length) { $('tplApplyMsg').textContent = 'Marque pelo menos uma parte do template.'; return; }
    const btn = $('tplApplyBtn');
    btn.disabled = true;
    $('tplApplyMsg').textContent = 'Aplicando...';
    try {
      const data = await api('/api/templates/apply', jsonOpts('POST', {
        template_id: templateId,
        clip_ids: Array.from(st.applyChecked),
        sections,
        re_render: $('tplApplyRender').checked,
      }));
      closeModal('tplApplyModal');
      let msg = `Template aplicado em ${data.applied.length} clipe(s).`;
      if (data.render_queued) msg += ` Renderizando ${data.render_queued} em segundo plano.`;
      toast(msg, 'success');
      (data.warnings || []).forEach((w) => toast(w, 'info'));
      if (typeof loadClips === 'function' && typeof currentView !== 'undefined' && currentView === 'clips') loadClips();
      if (data.render_queued) watchBatch();
    } catch (e) {
      $('tplApplyMsg').textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  };

  let batchTimer = null;
  function watchBatch() {
    clearInterval(batchTimer);
    batchTimer = setInterval(async () => {
      try {
        const s = await api('/api/templates/batch-status');
        if (!s.running) {
          clearInterval(batchTimer);
          const failed = (s.failed || []).length;
          toast(failed ? `Render em lote terminou com ${failed} falha(s).` : 'Render em lote concluído!', failed ? 'error' : 'success');
          if (typeof loadClips === 'function' && currentView === 'clips') loadClips();
        }
      } catch (e) { clearInterval(batchTimer); }
    }, 5000);
  }

  /* ---------------- criar / editar template ---------------- */

  function audioOptions(kind, placeholder) {
    const files = (st.audio && (kind === 'sfx' ? st.audio.sfx_files : st.audio.bgm_files)) || [];
    const cat = ((st.audio && st.audio.catalog) || []).filter((c) => c.kind === kind);
    const seen = new Set();
    let html = `<option value="">${escH(placeholder)}</option>`;
    if (cat.length) {
      html += `<optgroup label="Livres (geradas no seu PC)">${cat.map((c) => { seen.add(c.filename); return `<option value="${escH(c.filename)}">${escH(c.title)}</option>`; }).join('')}</optgroup>`;
    }
    const own = files.filter((f) => !seen.has(f.filename));
    if (own.length) html += `<optgroup label="Enviadas por você">${own.map((f) => `<option value="${escH(f.filename)}">${escH(f.filename)}</option>`).join('')}</optgroup>`;
    return html;
  }

  function setFieldsetState() {
    [['tplBIncLayout'], ['tplBIncCaption'], ['tplBIncEffects'], ['tplBIncAudio']].forEach(([id]) => {
      const cb = $(id);
      const fs = cb && cb.closest('fieldset');
      if (fs) fs.classList.toggle('is-off', !cb.checked);
    });
  }

  window.tplBuilderMarkCustom = function (el) {
    st.builderCustom.add(el.id);
    tplBuilderCaptionPreview();
  };

  function builderCaptionConfig() {
    const cc = {};
    const v = (id) => ($(id) ? $(id).value : '');
    if (v('tplBStyleMode')) cc.style_mode = v('tplBStyleMode');
    if (v('tplBFont')) cc.font_name = v('tplBFont');
    if (v('tplBFontSize')) cc.font_size = Number(v('tplBFontSize'));
    if (v('tplBOutlineW') !== '') cc.outline_width = Number(v('tplBOutlineW'));
    if (v('tplBWords')) cc.words_per_line = Number(v('tplBWords'));
    if (v('tplBUpper')) cc.uppercase = v('tplBUpper') === '1';
    if (st.builderCustom.has('tplBPrimary')) cc.primary_color = v('tplBPrimary').toUpperCase();
    if (st.builderCustom.has('tplBHighlight')) cc.highlight_color = v('tplBHighlight').toUpperCase();
    if (st.builderCustom.has('tplBOutline')) cc.outline_color = v('tplBOutline').toUpperCase();
    if (cc.style_mode === 'box_caption') cc.border_style = 3;
    return cc;
  }

  function builderCaptionSection() {
    const base = st.templates.find((t) => t.id === $('tplBCaption').value);
    const baseCap = (base && base.config.caption) || { caption_preset: '', caption_config: {} };
    return {
      caption_enabled: $('tplBCaptionOn').checked,
      caption_preset: baseCap.caption_preset || '',
      caption_config: Object.assign({}, baseCap.caption_config || {}, builderCaptionConfig()),
    };
  }

  window.tplBuilderCaptionPreview = function () {
    const box = $('tplBCaptionPreview');
    if (box) box.innerHTML = captionSampleHtml(builderCaptionSection());
  };

  function fillBuilderFromConfig(cfg) {
    const lay = cfg.layout;
    const cap = cfg.caption;
    const eff = cfg.effects || {};
    const aud = cfg.audio || {};
    $('tplBIncLayout').checked = Boolean(lay);
    $('tplBIncCaption').checked = Boolean(cap);
    $('tplBIncEffects').checked = Boolean(cfg.effects);
    $('tplBIncAudio').checked = Boolean(cfg.audio);

    // Layout: escolhe o template de layout com o mesmo nome, senão guarda o layout como "atual"
    const laySel = $('tplBLayout');
    const opt = laySel.querySelector('option[value="__current__"]');
    if (opt) opt.remove();
    if (lay) {
      const name = lay.layout ? lay.layout.name : null;
      const match = st.templates.find((t) => t.kind === 'layout' && t.config.layout.layout && t.config.layout.layout.name === name);
      if (match) laySel.value = match.id;
      else {
        laySel.insertAdjacentHTML('afterbegin', `<option value="__current__">Layout atual${name ? ` (${escH(name)})` : ''}</option>`);
        laySel.value = '__current__';
      }
      st.builderCurrentLayout = lay;
    }

    // Legenda
    st.builderCustom = new Set();
    $('tplBCaption').value = '';
    ['tplBStyleMode', 'tplBFont', 'tplBFontSize', 'tplBOutlineW', 'tplBWords', 'tplBUpper'].forEach((id) => { $(id).value = ''; });
    if (cap) {
      const match = st.templates.find((t) => t.kind === 'caption' && t.config.caption.caption_preset === (cap.caption_preset || '')
        && JSON.stringify(t.config.caption.caption_config || {}) === JSON.stringify(cap.caption_config || {}));
      $('tplBCaptionOn').checked = cap.caption_enabled !== false;
      if (match) {
        $('tplBCaption').value = match.id;
      } else {
        const presetMatch = st.templates.find((t) => t.kind === 'caption' && cap.caption_preset && t.config.caption.caption_preset === cap.caption_preset);
        $('tplBCaption').value = presetMatch ? presetMatch.id : '';
        const cc = cap.caption_config || {};
        if (cc.style_mode) $('tplBStyleMode').value = cc.style_mode;
        if (cc.font_name) $('tplBFont').value = cc.font_name;
        if (cc.font_size) $('tplBFontSize').value = cc.font_size;
        if (cc.outline_width !== undefined) $('tplBOutlineW').value = cc.outline_width;
        if (cc.words_per_line) $('tplBWords').value = String(cc.words_per_line);
        if (cc.uppercase !== undefined) $('tplBUpper').value = cc.uppercase ? '1' : '0';
        [['primary_color', 'tplBPrimary'], ['highlight_color', 'tplBHighlight'], ['outline_color', 'tplBOutline']].forEach(([k, id]) => {
          if (cc[k]) { $(id).value = cc[k]; st.builderCustom.add(id); }
        });
      }
    }

    $('tplBMotion').value = eff.motion_type || 'none';
    $('tplBTransIn').value = eff.transition_type || 'hard-cut';
    $('tplBTransOut').value = eff.transition_out || 'none';
    $('tplBShake').value = eff.shake_mode || 'none';
    $('tplBShakeI').value = eff.shake_intensity || 6;
    $('tplBProgress').checked = Boolean(eff.progress_bar);
    $('tplBAutoColor').checked = Boolean(eff.auto_color && eff.auto_color.enabled);

    $('tplBBgm').value = aud.bgm_file || '';
    $('tplBBgmVol').value = aud.bgm_volume ?? 0.15;
    $('tplBSfx').value = aud.sfx_intro || '';
    $('tplBSfxVol').value = aud.sfx_volume ?? 0.8;
    $('tplBDucking').checked = aud.bgm_ducking !== false;
    setFieldsetState();
    tplBuilderCaptionPreview();
  }

  window.tplOpenBuilder = async function (fromTemplate, asCopy) {
    try { await Promise.all([st.templates.length ? null : loadTemplates(), loadCaptionPresets(), st.audio ? null : loadAudio()]); } catch (e) { /* segue */ }
    st.builderCurrentLayout = null;
    $('tplBuilderMsg').textContent = '';
    $('tplBLayout').innerHTML = st.templates.filter((t) => t.kind === 'layout')
      .map((t) => `<option value="${escH(t.id)}">${escH(t.name)}</option>`).join('');
    $('tplBCaption').innerHTML = '<option value="">Personalizada (só as opções abaixo)</option>' + st.templates.filter((t) => t.kind === 'caption')
      .map((t) => `<option value="${escH(t.id)}">${escH(t.name)}</option>`).join('');
    $('tplBBgm').innerHTML = audioOptions('bgm', 'Sem música de fundo');
    $('tplBSfx').innerHTML = audioOptions('sfx', 'Sem efeito de entrada');
    ['tplBIncLayout', 'tplBIncCaption', 'tplBIncEffects', 'tplBIncAudio'].forEach((id) => { $(id).onchange = setFieldsetState; });

    const editing = fromTemplate && !asCopy && !fromTemplate.builtin;
    $('tplBuilderEditId').value = editing ? fromTemplate.id : '';
    $('tplBuilderTitle').textContent = editing ? `Editar "${fromTemplate.name}"` : (fromTemplate ? 'Duplicar como meu template' : 'Criar template');
    $('tplBuilderName').value = fromTemplate ? (asCopy ? `${fromTemplate.name} (cópia)` : fromTemplate.name) : '';
    $('tplBuilderDesc').value = fromTemplate ? (fromTemplate.description || '') : '';
    fillBuilderFromConfig(fromTemplate ? fromTemplate.config : {
      caption: { caption_preset: 'think-media', caption_config: {} }, effects: { motion_type: 'punch-in' },
    });
    if (!fromTemplate) {
      $('tplBIncLayout').checked = true;
      setFieldsetState();
      $('tplBLayout').selectedIndex = 0;
      const tm = st.templates.find((t) => t.id === 'builtin:caption:think-media');
      if (tm) $('tplBCaption').value = tm.id;
      tplBuilderCaptionPreview();
    }
    openModal('tplBuilderModal');
  };

  function builderConfig() {
    const cfg = {};
    if ($('tplBIncLayout').checked) {
      const v = $('tplBLayout').value;
      if (v === '__current__' && st.builderCurrentLayout) cfg.layout = st.builderCurrentLayout;
      else {
        const t = st.templates.find((x) => x.id === v);
        if (t) cfg.layout = t.config.layout;
      }
    }
    if ($('tplBIncCaption').checked) cfg.caption = builderCaptionSection();
    if ($('tplBIncEffects').checked) {
      cfg.effects = {
        motion_type: $('tplBMotion').value,
        transition_type: $('tplBTransIn').value,
        transition_out: $('tplBTransOut').value,
        shake_mode: $('tplBShake').value,
        shake_intensity: Number($('tplBShakeI').value) || 6,
        progress_bar: $('tplBProgress').checked,
        auto_color: $('tplBAutoColor').checked ? { enabled: true, sharpen: 0.5, denoise: 0.3, deblock: true, glow: false } : { enabled: false },
      };
    }
    if ($('tplBIncAudio').checked) {
      cfg.audio = {
        bgm_file: $('tplBBgm').value,
        bgm_volume: Number($('tplBBgmVol').value) || 0.15,
        bgm_ducking: $('tplBDucking').checked,
        sfx_intro: $('tplBSfx').value,
        sfx_volume: Number($('tplBSfxVol').value) || 0.8,
      };
    }
    return cfg;
  }

  window.tplSubmitBuilder = async function () {
    const name = $('tplBuilderName').value.trim();
    if (!name) { $('tplBuilderMsg').textContent = 'Dê um nome ao template.'; $('tplBuilderName').focus(); return; }
    const config = builderConfig();
    if (!Object.keys(config).length) { $('tplBuilderMsg').textContent = 'Marque pelo menos uma parte (layout, legenda, efeitos ou trilha).'; return; }
    const editId = $('tplBuilderEditId').value;
    const body = { name, description: $('tplBuilderDesc').value.trim(), config };
    try {
      if (editId) await api(`/api/templates/${encodeURIComponent(editId)}`, jsonOpts('PATCH', body));
      else await api('/api/templates', jsonOpts('POST', body));
      closeModal('tplBuilderModal');
      toast(editId ? 'Template atualizado!' : `Template "${name}" salvo em Meus templates!`, 'success');
      await loadTemplates();
      tplRender();
    } catch (e) {
      $('tplBuilderMsg').textContent = e.message;
    }
  };

  /* ---------------- editor do clipe ---------------- */

  window.tplFillEditClipModal = async function (ed) {
    try {
      await Promise.all([st.templates.length ? null : loadTemplates(), st.audio ? null : loadAudio()]);
    } catch (e) { /* ignora */ }
    const sel = $('editClipTemplate');
    if (sel) sel.innerHTML = templateOptionsHtml('', ed && ed.template_name ? `Aplicar um template... (atual: ${ed.template_name})` : 'Aplicar um template...');
    const sfx = $('editClipSfxIntro');
    if (sfx) {
      sfx.innerHTML = audioOptions('sfx', 'Nenhum');
      sfx.value = (ed && ed.sfx_intro) || '';
    }
    const bgm = $('editClipBgmFile');
    if (bgm && st.audio) {
      bgm.innerHTML = audioOptions('bgm', 'Sem música de fundo');
      bgm.value = (ed && ed.bgm_file) || '';
    }
  };

  window.tplApplyToEditClip = async function () {
    const clipId = Number($('editClipId').value);
    const templateId = $('editClipTemplate').value;
    if (!clipId || !templateId) { toast('Escolha um template na lista.', 'info'); return; }
    try {
      await api('/api/templates/apply', jsonOpts('POST', { template_id: templateId, clip_ids: [clipId] }));
      const fresh = await api(`/api/clips/${clipId}`);
      if (typeof clipsCache !== 'undefined') {
        const i = clipsCache.findIndex((c) => c.id === clipId);
        if (i >= 0) clipsCache[i] = fresh; else clipsCache.push(fresh);
      }
      const t = st.templates.find((x) => x.id === templateId);
      toast(`Template "${t ? t.name : ''}" aplicado. Revise e clique em Salvar e renderizar.`, 'success');
      if (typeof openEditClipModal === 'function') await openEditClipModal(clipId);
    } catch (e) { toast(e.message, 'error'); }
  };

  window.tplSaveEditClipAsTemplate = async function () {
    const clipId = Number($('editClipId').value);
    if (!clipId) return;
    const name = (prompt('Nome do template (salva layout, legenda, efeitos e trilha deste clipe):') || '').trim();
    if (!name) return;
    const g = (id) => $(id);
    const editorConfig = {
      caption_preset: g('editClipCaptionPreset')?.value || '',
      motion_type: g('editClipMotion')?.value || 'none',
      transition_type: g('editClipTransition')?.value || 'hard-cut',
      transition_out: g('editClipTransitionOut')?.value || 'none',
      shake_mode: g('editClipShake')?.value || 'none',
      shake_intensity: Number(g('editClipShakeIntensity')?.value) || 6,
      progress_bar: Boolean(g('editClipProgressBar')?.checked),
      bgm_file: g('editClipBgmFile')?.value || '',
      bgm_volume: Number(g('editClipBgmVolume')?.value) || 0.18,
      bgm_ducking: Boolean(g('editClipBgmDucking')?.checked),
      sfx_intro: g('editClipSfxIntro')?.value || '',
      sfx_volume: Number(g('editClipSfxVolume')?.value) || 0.8,
    };
    if (!g('editClipAutoColor')?.checked) editorConfig.auto_color = { enabled: false };
    else editorConfig.auto_color = { enabled: true, sharpen: 0.5, denoise: 0.3, deblock: true, glow: false };
    try {
      await api('/api/templates', jsonOpts('POST', {
        name,
        from_clip_id: clipId,
        crop_mode: g('editClipCrop')?.value,
        editor_config: editorConfig,
      }));
      toast(`Template "${name}" salvo! Ele aparece em Templates → Meus.`, 'success');
      await loadTemplates();
      window.tplFillEditClipModal(editorConfig);
    } catch (e) { toast(e.message, 'error'); }
  };

  /* ---------------- áudio ---------------- */

  function renderAudio() {
    const list = $('tplAudioList');
    if (!list) return;
    const a = st.audio;
    if (!a) { list.innerHTML = '<div class="tpl-muted">Não foi possível carregar a biblioteca de áudio.</div>'; return; }
    const btn = $('tplGenAudioBtn');
    const missing = a.catalog.filter((c) => !c.generated).length;
    if (btn) {
      btn.textContent = missing ? `Gerar trilhas livres (${missing})` : 'Trilhas livres prontas ✓';
      btn.disabled = !missing || !a.ffmpeg;
      btn.title = a.ffmpeg ? '' : 'Instale o FFmpeg para gerar as trilhas.';
    }
    const items = [
      ...a.catalog.map((c) => ({ kind: c.kind, filename: c.filename, title: c.title, sub: `${c.kind === 'sfx' ? 'Efeito' : 'Música'} · ${c.mood}`, ready: c.generated, builtin: true, id: c.id })),
      ...a.bgm_files.filter((f) => !f.builtin).map((f) => ({ kind: 'bgm', filename: f.filename, title: f.filename, sub: `Música enviada · ${f.size_kb} KB`, ready: true })),
      ...a.sfx_files.filter((f) => !f.builtin).map((f) => ({ kind: 'sfx', filename: f.filename, title: f.filename, sub: `Efeito enviado · ${f.size_kb} KB`, ready: true })),
    ];
    list.innerHTML = items.map((it) => `
      <div class="tpl-audio-item">
        <div class="tpl-audio-item-head">
          <strong style="font-size:12.5px; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${escH(it.title)}">${escH(it.title)}</strong>
          ${it.builtin
            ? (it.ready ? '' : `<button class="btn btn-sm" onclick="tplGenerateAudio(['${escH(it.id)}'])">Gerar</button>`)
            : `<button class="btn btn-danger btn-sm" onclick="tplDeleteAudio('${it.kind}', '${escH(it.filename)}')">Excluir</button>`}
        </div>
        <span class="tpl-muted">${escH(it.sub)}</span>
        ${it.ready ? `<audio controls preload="none" src="/api/audio-library/file/${it.kind}/${encodeURIComponent(it.filename)}"></audio>` : ''}
      </div>`).join('');
    const src = $('tplAudioSources');
    if (src) {
      src.innerHTML = 'Quer mais músicas? Baixe faixas livres e envie aqui: ' + (a.free_sources || [])
        .map((s) => `<a href="${escH(s.url)}" target="_blank" rel="noopener noreferrer" title="${escH(s.note)}">${escH(s.name)}</a>`).join(' · ');
    }
  }

  window.tplGenerateAudio = async function (ids) {
    const btn = $('tplGenAudioBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Gerando...'; }
    try {
      const data = await api('/api/audio-library/generate', jsonOpts('POST', ids ? { ids } : {}));
      st.audio = data.library;
      toast(data.failed.length ? `Falhou: ${data.failed.join(', ')}` : `${data.generated.length} trilha(s) prontas!`, data.failed.length ? 'error' : 'success');
    } catch (e) { toast(e.message, 'error'); }
    renderAudio();
    tplRender();
  };

  window.tplUploadAudio = async function (input, kind) {
    const file = input.files && input.files[0];
    if (!file) return;
    const fd = new FormData();
    fd.append('kind', kind);
    fd.append('file', file);
    try {
      await api('/api/audio-library/upload', { method: 'POST', body: fd });
      toast(`${kind === 'sfx' ? 'Efeito' : 'Música'} "${file.name}" enviado!`, 'success');
      await loadAudio();
      renderAudio();
    } catch (e) { toast(e.message, 'error'); }
    input.value = '';
  };

  window.tplDeleteAudio = async function (kind, filename) {
    if (!confirm(`Excluir "${filename}"?`)) return;
    try {
      await api(`/api/audio-library/${kind}/${encodeURIComponent(filename)}`, { method: 'DELETE' });
      await loadAudio();
      renderAudio();
    } catch (e) { toast(e.message, 'error'); }
  };

  // Contador do menu logo ao abrir o painel
  document.addEventListener('DOMContentLoaded', () => { loadTemplates().catch(() => {}); });
})();
