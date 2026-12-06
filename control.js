// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Auteur : Cyril Mazouer, pour le compte de BOBI SAS
// Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

// ── Logique pure (sans DOM) ────────────────────────────────────────────────────────────────
// Extraite par tests/verif_recorder_presets.py (marqueurs <pure> / </pure>) : une garde qui
// exécute le VRAI code plutôt qu'une copie. Ne rien y mettre qui touche au DOM ou au réseau.
// <pure>
// Plus de DOSSIER (2026-10-29) : en local, les clips sont dans la base des médias et se rangent dans
// des bins ; un `folder` d'un ancien préréglage est simplement ignoré.
const RC_SETTING_KEYS = ['profile', 'segment_duration', 'loop_minutes', 'growing',
                         'audio_layout', 'audio_channels', 'tc_source'];

// Bins où un recorder du projet `pid` peut ranger ses clips : bins ordinaires (pas les bins
// intelligents, dont le contenu vient d'une recherche), globaux ou de CE projet — la même règle que
// la base à l'import (app/media_registry.py:_producer_bins). Libellé = chemin « Parent / Enfant ».
function rcBinChoices(list, pid) {
  const all = list || [], byId = {};
  all.forEach(b => { byId[b.id] = b; });
  const path = b => { const n = []; let x = b, d = 0;
    while (x && d++ < 64) { n.unshift(x.name); x = x.parent_id != null ? byId[x.parent_id] : null; }
    return n.join(' / '); };
  return all.filter(b => !b.smart && (b.project_id == null || (pid != null && b.project_id === pid)))
    .map(b => ({id: b.id, project_id: b.project_id == null ? null : b.project_id, label: path(b)}))
    .sort((a, b) => a.label.localeCompare(b.label));
}

// Les réglages d'un préréglage / d'un état, ramenés à une forme comparable. Une clé absente
// reste ABSENTE (un préréglage partiel ne dit rien des autres réglages).
function rcPick(src) {
  const o = {};
  const s = src || {};
  for (const k of RC_SETTING_KEYS) {
    if (s[k] === undefined || s[k] === null) continue;
    if (k === 'segment_duration' || k === 'audio_channels') o[k] = Math.round(Number(s[k]) || 0);
    else if (k === 'loop_minutes') o[k] = Number(s[k]) || 0;
    else o[k] = String(s[k]);
  }
  return o;
}

// Écart entre l'état d'un recorder et un préréglage : clés du préréglage dont la valeur diffère.
function rcPresetDiff(current, presetValue) {
  const c = rcPick(current), p = rcPick(presetValue);
  return Object.keys(p).filter(k => c[k] !== p[k]);
}

// « Interview {n} » → « Interview 3 ». Sans {n} dans le modèle, le numéro est AJOUTÉ : deux
// recorders ne doivent jamais recevoir le même nom par oubli du marqueur.
function rcExpand(model, n) {
  const m = String(model || '').trim();
  return m.includes('{n}') ? m.split('{n}').join(String(n)) : (m ? m + ' ' + n : String(n));
}

// Plan de création en série : count recorders, hostnames libres (insensible à la casse), noms de
// prochain enregistrement numérotés 1..count, sources lues ligne à ligne (« vidéo[, audio] »).
// Rend [{hostname, name_template, video_shm, audio_shm}] — les lignes de sources en trop sont ignorées,
// les manquantes laissent le recorder non câblé.
function rcPlanCreation(o) {
  const count = Math.max(0, Math.min(50, Math.round(Number(o.count) || 0)));
  const taken = new Set((o.existing || []).map(h => String(h).toLowerCase()));
  const sources = (o.sources || []).map(l => String(l).trim()).filter(Boolean);
  const plan = [];
  let hn = Number(o.hostStart) || 1;
  for (let i = 0; i < count; i++) {
    let host;
    do { host = rcExpand(o.hostModel || 'recorder-{n}', hn++).replace(/[^A-Za-z0-9-]+/g, '-'); }
    while (taken.has(host.toLowerCase()));
    taken.add(host.toLowerCase());
    const [v, a] = (sources[i] || '').split(',').map(x => x.trim());
    plan.push({hostname: host, name_template: rcExpand(o.nameModel || 'Source {n}', (Number(o.nameStart) || 1) + i),
               video_shm: v || '', audio_shm: a || ''});
  }
  return plan;
}
// </pure>

window.MXLPlugins = window.MXLPlugins || {};
window.MXLPlugins["recorder"] = {
  mount(el, vmid, ctx) {
    const toast = (ctx && ctx.toast) || (() => {});
    const inst  = (ctx && ctx.instance) || {};

    /* i18n (catalogue plugin.recorder.*) — repli sur le français du 2e argument si la clé manque. */
    const T = (k, repli) => {
      const v = window.t ? window.t(k) : k;
      return (v && v !== k) ? v : (repli !== undefined ? repli : k);
    };
    if (window.t) {
      el.querySelectorAll('[data-i18n]').forEach(n => { n.textContent = T(n.dataset.i18n, n.textContent); });
      el.querySelectorAll('[data-i18n-title]').forEach(n => { n.title = T(n.dataset.i18nTitle, n.title); });
      el.querySelectorAll('[data-i18n-ph]').forEach(n => { n.placeholder = T(n.dataset.i18nPh, n.placeholder); });
      el.querySelectorAll('[data-i18n-aria]').forEach(n => n.setAttribute('aria-label', T(n.dataset.i18nAria, n.getAttribute('aria-label'))));
    }
    // State attribute on .rc-ctl, where the CSS reads it (`.rc-ctl[data-rec="true"]`): it was set on
    // the host, so no recording style ever applied — no red, « Enregistrer » not dimmed (2026-12-06).
    const ctlEl = el.querySelector('.rc-ctl') || el;
    const fmtT = (k, repli, vars) => { let s = T(k, repli); for (const x in (vars || {})) s = s.split('{' + x + '}').join(vars[x]); return s; };

    // Bannière projet
    const _pb = el.querySelector('.rc-project-banner'), _npb = el.querySelector('.rc-noproject-banner');
    if (inst.project) { if (_pb) { _pb.style.display=''; _pb.querySelector('.rc-project-name').textContent=inst.project.name; } }
    else              { if (_npb) _npb.style.display=''; }

    const api = (path, body, v) => fetch(`/api/containers/${v || vmid}/plugin${path}`, {
      method:  body === undefined ? 'GET' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    body === undefined ? undefined : JSON.stringify(body || {}),
    });
    const $ = s => el.querySelector(s);
    const $$ = s => Array.from(el.querySelectorAll(s));

    // ── BINS de la base des médias : où ranger les clips (propre à chaque recorder) ──
    const _pid = inst.project && inst.project.id != null ? inst.project.id : null;
    let bins = [];
    const binLabel = id => { const b = bins.find(x => x.id === Number(id)); return b ? b.label : (id ? '#' + id : ''); };
    function fillBinSelects(cur) {
      const opts = list => `<option value="">${esc(T('plugin.recorder.bin_none', '— aucun bin —'))}</option>`
        + list.map(b => `<option value="${b.id}">${esc(b.label)}</option>`).join('');
      [['.rc-bin', cur], ['.rc-bulk-bin', null]].forEach(([sel, want]) => {
        const n = $(sel); if (!n) return;
        const keep = want != null ? String(want || '') : n.value;
        // Bin réglé mais plus proposé (supprimé, autre projet) : montré tel quel, pas remplacé en silence.
        const extra = keep && !bins.some(b => String(b.id) === keep)
          ? [{id: keep, label: fmtT('plugin.recorder.bin_gone', 'bin #{id} (introuvable)', {id: keep})}] : [];
        n.innerHTML = opts(bins.concat(extra));
        n.value = keep;
      });
    }
    async function loadBins() {
      try {
        const j = await (await fetch('/api/media/bins' + (_pid != null ? '?project=' + _pid : ''))).json();
        bins = rcBinChoices(j.bins || [], _pid);
      } catch (_) { bins = []; }
      fillBinSelects();
    }
    let lastStatus = {};
    let _initialSyncDone = false;

    // ── Onglets ──────────────────────────────────────────────────────────
    let _tab = 'one';
    function setTab(t) {
      _tab = t;
      $$('.rc-tab').forEach(b => { const on = b.dataset.tab === t; b.classList.toggle('active', on); b.setAttribute('aria-selected', on ? 'true' : 'false'); });
      $$('.rc-pane').forEach(p => { p.hidden = p.dataset.pane !== t; });
      if (t === 'all') refreshAll();
    }
    // `data-label` (translated text): the theme reserves the bold width, the tabs do not shift.
    $$('.rc-tab').forEach(b => { b.dataset.label = b.textContent.trim(); b.onclick = () => setTab(b.dataset.tab); });

    // ── Fenêtres ─────────────────────────────────────────────────────────
    $$('dialog [data-close]').forEach(b => { b.onclick = () => b.closest('dialog').close(); });

    // ── Profil : boutons segmentés ───────────────────────────────────────
    let _profile = 'proxy';
    function setProfile(val) {
      _profile = val;
      $$('.rc-profile-btn').forEach(b => b.classList.toggle('active', b.dataset.val === val));
      syncGrowing();
    }

    // ── Fichier lisible pendant l'enregistrement : formats permis PAR PROFIL ──
    // La règle fait foi côté recorder (/status.growing_allowed) ; celle-ci n'est que le repli
    // avant le premier état : x264 → MOV, FFV1 → MXF, ProRes/DNx → les deux.
    let _growing = '';
    let _growAllowed = null;
    function growAllowed(p) {
      if (_growAllowed && _growAllowed[p]) return _growAllowed[p];
      if (p === 'proxy' || p === 'mezzanine') return ['mov'];
      if (p === 'archive') return ['mxf'];
      if (p === 'dnxhd_sq' || p === 'dnxhd_hq') return ['mov', 'mxf', 'avid'];
      return ['mov', 'mxf'];
    }
    function syncGrowing() {
      if (typeof syncAudio === 'function') try { syncAudio(); } catch (e) {}
      const ok = growAllowed(_profile);
      // Le profil change et n'admet plus le format choisi : on garde l'INTENTION (un fichier
      // lisible en cours) dans le format que ce profil permet, et on le dit.
      let note = '';
      if (_growing && !ok.includes(_growing)) {
        note = fmtT('plugin.recorder.growing_switched', '{a} impossible avec ce profil : {b}',
          {a: _growing.toUpperCase(), b: ok[0].toUpperCase()});
        _growing = ok[0];
      }
      $$('.rc-grow-btn').forEach(b => {
        const v = b.dataset.val;
        b.disabled = !!v && !ok.includes(v);
        b.classList.toggle('active', v === _growing);
      });
      const n = $('.rc-section .rc-grow-note');
      if (n) n.textContent = note;
    }
    function setGrowing(val) { _growing = val || ''; syncGrowing(); }

    // ── Pistes audio : disposition + canaux utilisés par entrée ──────────
    let _alay = 'multi', _ach = 8, _ain = 1;
    function syncAudio() {
      $$('.rc-alay-btn').forEach(b => b.classList.toggle('active', b.dataset.val === _alay));
      const sel = $('.rc-ach'); if (sel) sel.value = String(_ach);
      // Aperçu des pistes du fichier (Avid : toujours mono).
      const lay = _growing === 'avid' ? 'mono' : _alay;
      const per = lay === 'mono' ? _ach : lay === 'stereo' ? Math.ceil(_ach / 2) : 1;
      const n = $('.rc-atracks');
      if (n) n.textContent = fmtT('plugin.recorder.audio_tracks_n', '{n} piste(s) dans le fichier', {n: per * _ain})
        + (_growing === 'avid' ? ' · ' + T('plugin.recorder.audio_avid_mono', 'Avid : mono') : '');
    }
    $$('.rc-alay-btn').forEach(b => { b.onclick = () => { _alay = b.dataset.val; syncAudio(); }; });
    const _achSel = $('.rc-ach');
    if (_achSel) _achSel.onchange = () => { _ach = parseInt(_achSel.value, 10) || 8; syncAudio(); };
    $$('.rc-grow-btn').forEach(b => { b.onclick = () => setGrowing(b.dataset.val); });
    $$('.rc-profile-btn').forEach(b => { b.onclick = () => setProfile(b.dataset.val); });
    setProfile('proxy');

    // ── Segmentation / boucle ────────────────────────────────────────────
    let _seg = 0;
    function setSeg(val) {
      _seg = parseInt(val, 10) || 0;
      $$('.rc-seg-btn').forEach(b => b.classList.toggle('active', b.dataset.val === String(_seg)));
    }
    $$('.rc-seg-btn').forEach(b => { b.onclick = () => setSeg(b.dataset.val); });
    setSeg(0);
    let _loop = 0;
    function setLoop(val) {
      _loop = parseFloat(val) || 0;
      $$('.rc-loop-btn').forEach(b => b.classList.toggle('active', parseFloat(b.dataset.val) === _loop));
    }
    $$('.rc-loop-btn').forEach(b => { b.onclick = () => setLoop(b.dataset.val); });
    setLoop(0);

    // ── Template de nommage (fenêtre) : chips ────────────────────────────
    function insertAtCursor(input, text) {
      const s = input.selectionStart, e = input.selectionEnd;
      input.value = input.value.slice(0, s) + text + input.value.slice(e);
      input.selectionStart = input.selectionEnd = s + text.length;
      input.focus();
    }
    $$('.rc-tpl-chip').forEach(chip => { chip.onclick = () => insertAtCursor($('.rc-tpl'), chip.dataset.var); });

    // ── Formatters ───────────────────────────────────────────────────────
    function fmtDur(s) {
      s = Math.floor(s || 0);
      const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
      return h > 0
        ? `${h}:${String(m).padStart(2,'0')}:${String(sec).padStart(2,'0')}`
        : `${m}:${String(sec).padStart(2,'0')}`;
    }
    function fmtSize(b) {
      if (!b) return '0 Mo';
      return b < 1073741824
        ? (b / 1048576).toFixed(1) + ' Mo'
        : (b / 1073741824).toFixed(2) + ' Go';
    }
    function fmtFree(b) {
      if (b == null) return '—';
      return b < 1099511627776 ? (b / 1073741824).toFixed(1) + ' Go' : (b / 1099511627776).toFixed(2) + ' To';
    }
    const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

    // ── Préréglages (store générique du cœur : /api/plugins/recorder/store, portée globale) ──
    let presets = [];   // [{id, name, value}]
    async function loadPresets() {
      try {
        const r = await fetch('/api/plugins/recorder/store?scope=');
        const j = await r.json();
        presets = Array.isArray(j) ? j : [];
      } catch (_) { presets = []; }
      fillPresetSelects();
    }
    function presetByName(n) { return presets.find(p => p.name === n); }
    function fillPresetSelects() {
      const opts = presets.map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join('');
      ['.rc-p-select', '.rc-bulk-preset', '.rc-c-preset'].forEach(sel => {
        const n = $(sel); if (!n) return;
        const keep = n.value;
        n.innerHTML = (sel === '.rc-p-select' ? '' : '') + (opts || `<option value="">${esc(T('plugin.recorder.p_none', '— aucun préréglage —'))}</option>`);
        if (keep && presets.some(p => String(p.id) === keep)) n.value = keep;
      });
      renderPresetLine();
    }

    // Réglages du recorder tels qu'il les annonce (/status).
    const settingsOfStatus = s => rcPick({profile: s.profile, segment_duration: s.segment_duration,
      loop_minutes: s.loop_minutes, growing: s.growing, audio_layout: s.audio_layout,
      audio_channels: s.audio_channels, tc_source: s.tc_source});

    function renderPresetLine() {
      const s = lastStatus || {};
      const nm = s.preset || '';
      const p = nm ? presetByName(nm) : null;
      $('.rc-preset-name').textContent = nm || T('plugin.recorder.preset_none', 'aucun');
      const diff = p ? rcPresetDiff(settingsOfStatus(s), p.value) : [];
      const mod = $('.rc-preset-mod');
      mod.hidden = !diff.length;
      mod.title = diff.length ? fmtT('plugin.recorder.preset_diff_tip', 'Différences avec le préréglage : {k}', {k: diff.join(', ')}) : '';
      if (nm && !p) { mod.hidden = false; mod.textContent = T('plugin.recorder.preset_gone', 'supprimé'); }
      else mod.textContent = T('plugin.recorder.preset_modified', 'modifié');
      const st = settingsOfStatus(s);
      $('.rc-summary').textContent = st.profile ? [st.profile, st.growing ? st.growing.toUpperCase() : '',
        s.bin ? fmtT('plugin.recorder.bin_summary', 'bin {b}', {b: binLabel(s.bin)}) : ''].filter(Boolean).join(' · ') : '';
    }

    // ── Appliquer des réglages à un recorder : à chaud (/config) + persistance (deploy_config) ──
    // Sans redéploiement (les clés sont `redeploiement:false` au manifeste) : un enregistrement en
    // cours n'est jamais coupé, le nouveau réglage vaut pour le suivant.
    async function applySettings(v, settings, extra) {
      const body = Object.assign({}, rcPick(settings), extra || {});
      const r = await api('/config', body, v);
      const j = await r.json().catch(() => ({}));
      if (!r.ok || j.ok === false) throw new Error(j.error || ('HTTP ' + r.status));
      try {
        await fetch(`/api/containers/${v}/plugin_config`, {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({params: body})});
      } catch (_) { /* la persistance échoue sans gravité : le recorder garde le réglage tant qu'il tourne */ }
      return j;
    }

    // ── Fenêtre des réglages : brouillon ↔ état ──────────────────────────
    function loadDraft(s) {
      if (s.growing_allowed) _growAllowed = s.growing_allowed;
      _growing = s.growing || '';
      _alay = s.audio_layout || 'multi'; _ach = s.audio_channels || 8;
      if (s.profile) setProfile(s.profile); else syncGrowing();
      setSeg(String(s.segment_duration || 0));
      setLoop(s.loop_minutes || 0);
      $('.rc-tpl').value = s.name_template || '';
      fillBinSelects(s.bin || '');
      $('.rc-tc').value = s.tc_source || 'zero';
      syncAudio();
    }
    function draftSettings() {
      return {profile: _profile, segment_duration: _seg, loop_minutes: _loop, growing: _growing,
              audio_layout: _alay, audio_channels: _ach, tc_source: $('.rc-tc').value};
    }
    $('.rc-open-settings').onclick = () => {
      loadDraft(lastStatus || {});
      const sel = $('.rc-p-select'), p = presetByName((lastStatus || {}).preset);
      if (p) sel.value = String(p.id);
      $('.rc-p-name').value = p ? p.name : '';
      $('.rc-dlg-note').textContent = '';
      $('.rc-settings').showModal();
    };
    $('.rc-apply').onclick = async () => {
      try {
        const j = await applySettings(vmid, draftSettings(), {name_template: $('.rc-tpl').value.trim() || 'rec_%date%_%heure%',
                                                              bin: Number($('.rc-bin').value) || 0});
        toast(j.pending ? T('plugin.recorder.applied_next', 'Réglages appliqués — valables au prochain enregistrement')
                        : T('plugin.recorder.applied', 'Réglages appliqués'), 'info');
        $('.rc-settings').close();
        _nameDirty = false;
      } catch (e) { toast(fmtT('plugin.recorder.err_apply', 'Réglages refusés : {err}', {err: e.message}), 'error'); }
      refresh();
    };

    // Préréglages : appliquer à CE recorder / enregistrer le brouillon / supprimer / importer
    $('.rc-p-select').onchange = () => {
      const p = presets.find(x => String(x.id) === $('.rc-p-select').value);
      if (p) $('.rc-p-name').value = p.name;
    };
    $('.rc-p-apply').onclick = async () => {
      const p = presets.find(x => String(x.id) === $('.rc-p-select').value);
      if (!p) return;
      try {
        const j = await applySettings(vmid, p.value, {preset: p.name});
        toast(fmtT('plugin.recorder.preset_applied', 'Préréglage « {n} » appliqué', {n: p.name}) +
              (j.pending ? ' — ' + T('plugin.recorder.applied_next_short', 'au prochain enregistrement') : ''), 'info');
        await refresh(); loadDraft(lastStatus);
      } catch (e) { toast(fmtT('plugin.recorder.err_apply', 'Réglages refusés : {err}', {err: e.message}), 'error'); }
    };
    $('.rc-p-save').onclick = async () => {
      const name = $('.rc-p-name').value.trim();
      if (!name) { toast(T('plugin.recorder.p_need_name', 'Donne un nom au préréglage'), 'warning'); return; }
      const value = rcPick(draftSettings());
      const ex = presetByName(name);
      try {
        const r = ex
          ? await fetch(`/api/plugins/recorder/store/${ex.id}`, {method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({value})})
          : await fetch('/api/plugins/recorder/store', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({scope: '', name, value})});
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) throw new Error(j.error || r.status);
        toast(fmtT('plugin.recorder.p_saved', 'Préréglage « {n} » enregistré', {n: name}), 'info');
        await loadPresets();
        const p = presetByName(name); if (p) $('.rc-p-select').value = String(p.id);
        // Le recorder qui a servi de modèle PORTE ce préréglage : sinon l'indicateur d'écart n'aurait
        // jamais de référence. Il reçoit les mêmes valeurs, pas d'autres.
        await applySettings(vmid, draftSettings(), {preset: name});
        refresh();
      } catch (e) { toast(fmtT('plugin.recorder.err_apply', 'Réglages refusés : {err}', {err: e.message}), 'error'); }
    };
    $('.rc-p-delete').onclick = async () => {
      const p = presets.find(x => String(x.id) === $('.rc-p-select').value);
      if (!p) return;
      const btn = $('.rc-p-delete');
      if (btn.dataset.armed !== '1') {   // confirmation en deux temps (pas de confirm() : il est neutralisé dans le viewer)
        btn.dataset.armed = '1'; btn.textContent = T('plugin.recorder.p_confirm', 'Confirmer ?');
        setTimeout(() => { btn.dataset.armed = ''; btn.textContent = T('plugin.recorder.p_delete', 'Supprimer'); }, 3000);
        return;
      }
      btn.dataset.armed = ''; btn.textContent = T('plugin.recorder.p_delete', 'Supprimer');
      await fetch(`/api/plugins/recorder/store/${p.id}`, {method: 'DELETE'});
      toast(fmtT('plugin.recorder.p_deleted', 'Préréglage « {n} » supprimé', {n: p.name}), 'info');
      loadPresets();
    };
    const _imp = $('.rc-p-import input');
    if (_imp) _imp.onchange = async () => {
      const f = _imp.files && _imp.files[0]; _imp.value = '';
      if (!f) return;
      try {
        const doc = JSON.parse(await f.text());
        const r = await fetch('/api/plugins/recorder/presets-import?mode=overwrite', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(doc)});
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || r.status);
        toast(fmtT('plugin.recorder.p_imported', '{n} préréglage(s) importé(s)', {n: (j.counts || {}).imported || 0}), 'info');
        loadPresets();
      } catch (e) { toast(fmtT('plugin.recorder.p_import_err', 'Import refusé : {err}', {err: e.message}), 'error'); }
    };

    // ── Nom du prochain enregistrement (exploitation) ────────────────────
    let _nameDirty = false;
    const nameInput = $('.rc-name');
    nameInput.oninput = () => { _nameDirty = true; };
    async function commitName() {
      const v = nameInput.value.trim();
      if (!v) return;
      try { await applySettings(vmid, {}, {name_template: v}); _nameDirty = false; }
      catch (e) { toast(fmtT('plugin.recorder.err_apply', 'Réglages refusés : {err}', {err: e.message}), 'error'); }
    }
    nameInput.onchange = commitName;
    nameInput.onkeydown = e => { if (e.key === 'Enter') { nameInput.blur(); } };

    // ── Refresh état ─────────────────────────────────────────────────────
    function renderSource(s) {
      const item = $('.rc-source-video');
      const shmEl = item.querySelector('.rc-source-shm'), fmtEl = item.querySelector('.rc-source-fmt');
      const sv = s.source_video, shm = sv ? sv.shm : (s.video_shm || null);
      if (!shm) {
        shmEl.textContent = T('plugin.recorder.no_wire', '— aucun câble'); shmEl.classList.add('rc-source-none'); fmtEl.textContent = '';
      } else {
        shmEl.textContent = shm; shmEl.classList.remove('rc-source-none');
        fmtEl.textContent = sv ? `${sv.width}×${sv.height} · ${sv.fps} fps · 4:${sv.chroma}` : '';
      }
      const auds = (s.source_audios || []).filter(a => a && a.shm);
      $('.rc-source-aud').textContent = auds.length
        ? fmtT('plugin.recorder.n_audio', '{n} audio', {n: auds.length}) + ' · ' + auds.map(a => a.shm).filter((x, i, l) => l.indexOf(x) === i).join(', ')
        : T('plugin.recorder.no_audio', 'pas d\'audio câblé');
    }

    // Running timecode HH:MM:SS:FF: computed here from the session start, re-anchored on each
    // /status only when it drifted more than 1/4 s (duration_s is rounded to 0.1 s: re-anchoring on
    // every poll made the frames jump back and forth). Drawn every 40 ms at most.
    let _tcAnchor = null, _tcFps = 25, _tcT = null;
    const tcText = (sec, fps) => {
      const f = Math.max(1, Math.round(fps)), tot = Math.max(0, Math.floor(sec * f)), ss = Math.floor(tot / f);
      return [Math.floor(ss / 3600), Math.floor(ss / 60) % 60, ss % 60, tot % f].map(n => String(n).padStart(2, '0')).join(':');
    };
    const tcEl = $('.rc-tc-val');
    function tcDraw() {
      _tcT = null;
      if (!el.isConnected || _tcAnchor == null) return;
      const v = tcText((performance.now() - _tcAnchor) / 1000, _tcFps);
      if (tcEl.textContent !== v) tcEl.textContent = v;
      _tcT = setTimeout(() => requestAnimationFrame(tcDraw), 40);
    }
    function tcSync(s, rec) {
      if (!rec) { _tcAnchor = null; tcEl.textContent = '--:--:--:--'; return; }
      _tcFps = Number((s.source_video || {}).fps) || Number(s.fps) || 25;
      const a = performance.now() - (Number(s.duration_s) || 0) * 1000;
      if (_tcAnchor == null || Math.abs(a - _tcAnchor) > 250) _tcAnchor = a;
      if (!_tcT) tcDraw();
    }

    async function refresh() {
      try {
        const s = await (await api('/status')).json();
        lastStatus = s;
        const rec = !!s.recording;
        scanAfterTransition(rec);
        ctlEl.dataset.rec = rec ? 'true' : 'false';
        $('.rc-state-label').textContent = rec ? 'REC' : T('plugin.recorder.st_stopped','Arrêté');
        tcSync(s, rec);
        $('.rc-size').textContent = rec ? fmtSize(s.size_bytes) : '—';
        $('.rc-fps').textContent  = rec ? (s.fps || 0) + ' fps'  : '—';
        $('.rc-free').textContent = fmtT('plugin.recorder.free', 'Espace restant : {v}', {v: fmtFree(s.free_bytes)});

        const clipInfo = rec && s.clip_counter > 0
          ? `clip ${s.clip_counter}${s.segment_duration > 0 ? ' · seg ' + fmtDur(s.segment_duration) : ''}${s.loop_minutes ? ' · ' + T('plugin.recorder.loop','Boucle') + ' ' + s.loop_minutes + ' min' : ''}`
          : '';
        $('.rc-clip-info').textContent = clipInfo;
        $('.rc-filename').textContent  = rec && s.file ? (s.file_name || s.file.split('/').pop()) : '';
        $('.rc-filename').title = rec && s.file ? s.file.split('/').pop() : '';

        // Ce que la capture a dû remplacer, et l'arrêt anormal d'ffmpeg (reste affiché après l'arrêt)
        const lines = [];
        if (s.record_error) lines.push(s.record_error);
        if (s.dropped_frames) lines.push(fmtT('plugin.recorder.alert_dropped','{n} trame(s) jetée(s)', {n: s.dropped_frames}));
        if (s.video_repeated) lines.push(fmtT('plugin.recorder.alert_repeated','{n} trame(s) répétée(s)', {n: s.video_repeated}));
        (s.audio_silence_ms || []).forEach((ms, i) => {
          if (ms) lines.push(fmtT('plugin.recorder.alert_silence','piste {t} : {s} s de silence', {t: i + 1, s: (ms / 1000).toFixed(1)}));
        });
        const al = $('.rc-alert');
        al.hidden = !lines.length;
        al.dataset.level = s.record_error ? 'error' : 'warning';
        al.textContent = lines.join('\n');

        if (s.growing_allowed) _growAllowed = s.growing_allowed;
        _ain = (s.source_audios || []).length || 0;
        if (!nameInput.matches(':focus') && !_nameDirty) nameInput.value = s.name_template || '';
        if (!_initialSyncDone) { loadDraft(s); _initialSyncDone = true; }

        renderSource(s);
        renderPresetLine();
        $('.rc-version').textContent = 'v' + (s.plugin_version || '?');
      } catch (e) {
        ctlEl.dataset.rec = 'false';
        $('.rc-state-label').textContent = 'indisponible';
      }
    }

    // ── Transport ────────────────────────────────────────────────────────
    $('.rc-start').onclick = async () => {
      if (lastStatus.recording) { toast(T('plugin.recorder.already_running','Déjà en cours'), 'warning'); return; }
      // Seul le NOM part avec REC : tous les autres réglages sont déjà dans le recorder.
      const body = {}; const nm = nameInput.value.trim(); if (nm) body.name_template = nm;
      const r = await api('/start', body);
      const j = await r.json().catch(() => ({}));
      if (!r.ok || j.ok === false) {
        toast(fmtT('plugin.recorder.err_start','Enregistrement refusé : {err}', {err: j.error || r.status}), 'error');
      } else {
        _nameDirty = false;
        toast(T('plugin.recorder.rec_started','Enregistrement démarré'), 'info');
      }
      setTimeout(refresh, 500);
    };
    $('.rc-stop').onclick = async () => {
      await api('/stop', {});
      toast(T('plugin.recorder.rec_stopped','Enregistrement arrêté'), 'info');
      setTimeout(refresh, 800);
    };
    // Coupe SANS TROU (/cut) : l'ancien enchaînement /stop puis /start perdait ~0,5 s.
    $('.rc-newclip').onclick = async () => {
      if (!lastStatus.recording) { toast(T('plugin.recorder.not_recording','Pas d\'enregistrement en cours'), 'warning'); return; }
      const j = await (await api('/cut', {})).json().catch(() => ({}));
      toast(fmtT('plugin.recorder.cut_done','Nouveau fichier : {name}', {name: (j.file || '').split('/').pop()}), 'info');
      setTimeout(refresh, 500);
    };
    $('.rc-loop-save').onclick = async () => {
      const r = await api('/loop_save', {});
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) { toast(j.error || T('plugin.recorder.loop_none','Pas de boucle en cours'), 'warning'); return; }
      toast(fmtT('plugin.recorder.loop_saved','{n} fichier(s) sauvegardé(s) dans {folder}', {n: (j.files || []).length, folder: j.folder}), 'info');
      // Boucle sauvegardée : ses segments (dossier boucle_…) entrent dans la base à l'analyse.
      try { await fetch('/api/media/scan', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({vmid})}); } catch (_) {}
      setTimeout(() => ml.reload(), 4000);
    };
    $('.rc-monitor').onclick = () => {
      const v = lastStatus.video_shm, a = lastStatus.audio_shm;
      if (!v) { toast(T('plugin.recorder.no_video_src','Aucune source vidéo liée'), 'warning'); return; }
      if (window.MXLMonitor) window.MXLMonitor.send(v, (inst.hostname || 'recorder') + ' (source)', a);
      else toast('Moniteur indisponible', 'warning');
    };

    // ── Bibliothèque : composant commun, ouvert sur les clips de CE recorder ──────────────
    // Les clips entrent d'eux-mêmes dans la base (le recorder écrit leur identité dans le sidecar) ;
    // à chaque démarrage / arrêt, on demande l'analyse du nœud pour qu'ils apparaissent tout de
    // suite plutôt qu'à l'analyse périodique. Supprimer un clip : fiche « Infos » → Emplacements.
    if (this._ml) { try { this._ml.destroy(); } catch (_) {} }
    const ml = this._ml = window.MediaLibrary.mount($('.rc-lib-host'), {
      vmid, T, toast, kinds: ['video', 'audio'], view: 'table', network: false,
      filters: inst.hostname ? [{field: 'producer', op: 'eq', value: inst.hostname}] : [],
      actions: [],
      hint: T('plugin.recorder.lib_hint', 'Les clips de ce recorder (filtre « Producteur », à retirer pour toute la base). « Infos… » : métadonnées, copies, suppression.'),
    });
    let _wasRec = null;
    async function scanAfterTransition(rec) {
      if (_wasRec !== null && rec !== _wasRec) {
        try { await fetch('/api/media/scan', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({vmid})}); } catch (_) {}
        setTimeout(() => ml.reload(), 4000);
      }
      _wasRec = rec;
    }

    // ═════════════ Vue « Tous les recorders » ═════════════
    let rows = [];            // [{vmid, hostname, status, st}]
    const selected = new Set();
    let _allBusy = false;
    async function refreshAll() {
      if (_allBusy) return; _allBusy = true;
      try {
        const list = await (await fetch('/api/plugins/instances?type=recorder')).json();
        const sts = await Promise.all(list.map(async r => {
          try { return await (await api('/status', undefined, r.vmid)).json(); } catch (_) { return null; }
        }));
        rows = list.map((r, i) => ({vmid: r.vmid, hostname: r.hostname, status: r.status, project: r.project, st: sts[i]}));
        renderAll();
      } catch (_) {} finally { _allBusy = false; }
    }
    function renderAll() {
      const body = $('.rc-tbl-body');
      // Un champ nom en cours de frappe n'est jamais écrasé par le rafraîchissement.
      const typing = el.querySelector('.rc-tbl-body input:focus');
      if (typing) return;
      body.innerHTML = rows.map(r => {
        const s = r.st || {};
        const p = s.preset ? presetByName(s.preset) : null;
        const diff = p ? rcPresetDiff(settingsOfStatus(s), p.value) : [];
        const src = s.video_shm || '';
        return `<tr data-vmid="${r.vmid}" class="${s.recording ? 'rc-row-rec' : ''}">
          <td><input type="checkbox" class="rc-row-sel" ${selected.has(r.vmid) ? 'checked' : ''}></td>
          <td><strong>${esc(r.hostname)}</strong></td>
          <td class="${src ? '' : 'rc-source-none'}">${esc(src || T('plugin.recorder.no_wire', '— aucun câble'))}</td>
          <td><input class="rc-row-name" value="${esc(s.name_template || '')}" spellcheck="false"></td>
          <td>${esc(s.preset || '—')}${diff.length ? ` <span class="rc-preset-mod" title="${esc(diff.join(', '))}">${esc(T('plugin.recorder.preset_modified', 'modifié'))}</span>` : ''}</td>
          <td>${r.st ? (s.recording ? '<span class="rc-row-recdot">REC</span>' : esc(T('plugin.recorder.st_stopped', 'Arrêté'))) : esc(T('plugin.recorder.unavailable', 'indisponible'))}${s.record_error ? ' ⚠' : ''}</td>
          <td>${s.recording ? fmtDur(s.duration_s) : '—'}</td>
          <td>${fmtFree(s.free_bytes)}</td></tr>`;
      }).join('');
      $('.rc-tbl-empty').hidden = rows.length > 0;
      $('.rc-tbl').hidden = rows.length === 0;
      $('.rc-bulk-n').textContent = fmtT('plugin.recorder.n_selected', '{n} sélectionné(s)', {n: selected.size});
      $$('.rc-row-sel').forEach(c => { c.onchange = () => {
        const v = Number(c.closest('tr').dataset.vmid);
        c.checked ? selected.add(v) : selected.delete(v);
        $('.rc-bulk-n').textContent = fmtT('plugin.recorder.n_selected', '{n} sélectionné(s)', {n: selected.size});
      }; });
      $$('.rc-row-name').forEach(inp => { inp.onchange = async () => {
        const v = Number(inp.closest('tr').dataset.vmid);
        try { await applySettings(v, {}, {name_template: inp.value.trim()}); }
        catch (e) { toast(fmtT('plugin.recorder.err_apply', 'Réglages refusés : {err}', {err: e.message}), 'error'); }
        refreshAll();
      }; inp.onkeydown = e => { if (e.key === 'Enter') inp.blur(); }; });
    }
    $('.rc-all-sel').onchange = () => {
      selected.clear();
      if ($('.rc-all-sel').checked) rows.forEach(r => selected.add(r.vmid));
      renderAll();
    };
    // Opération groupée : une requête par recorder, le bilan dit combien ont réussi.
    async function bulk(label, fn) {
      const targets = rows.filter(r => selected.has(r.vmid));
      if (!targets.length) { toast(T('plugin.recorder.none_selected', 'Aucun recorder sélectionné'), 'warning'); return; }
      const res = await Promise.allSettled(targets.map(r => fn(r)));
      const ok = res.filter(x => x.status === 'fulfilled').length;
      const fails = res.map((x, i) => x.status === 'rejected' ? `${targets[i].hostname} : ${x.reason && x.reason.message}` : null).filter(Boolean);
      toast(fmtT('plugin.recorder.bulk_done', '{l} : {ok}/{n}', {l: label, ok, n: targets.length}) + (fails.length ? ' — ' + fails.join(' ; ') : ''),
            fails.length ? 'warning' : 'info');
      setTimeout(refreshAll, 600);
    }
    $('.rc-bulk-apply').onclick = () => {
      const p = presets.find(x => String(x.id) === $('.rc-bulk-preset').value);
      if (!p) return;
      bulk(fmtT('plugin.recorder.preset_applied', 'Préréglage « {n} » appliqué', {n: p.name}), r => applySettings(r.vmid, p.value, {preset: p.name}));
    };
    // Bins proposés : ceux du projet de CE recorder (et les globaux). Un recorder d'un autre projet
    // est refusé ici plutôt que réglé sur un bin où la base ne rangerait rien.
    $('.rc-bulk-setbin').onclick = () => {
      const b = Number($('.rc-bulk-bin').value) || 0, bb = bins.find(x => x.id === b);
      bulk(T('plugin.recorder.bulk_bin', 'Changer le bin'), async r => {
        if (bb && bb.project_id != null && (!r.project || r.project.id !== bb.project_id))
          throw new Error(T('plugin.recorder.bin_other_project', 'bin d\'un autre projet'));
        return applySettings(r.vmid, {}, {bin: b});
      });
    };
    $('.rc-bulk-rec').onclick = () => bulk('REC', async r => {
      const x = await api('/start', r.st && r.st.name_template ? {name_template: r.st.name_template} : {}, r.vmid);
      const j = await x.json().catch(() => ({}));
      if (!x.ok || j.ok === false) throw new Error(j.error || x.status);
    });
    $('.rc-bulk-stop').onclick = () => bulk('STOP', async r => {
      const x = await api('/stop', {}, r.vmid);
      // 502 = le proxy a abandonné l'attente (2 s) alors que le conteneur finit encore d'écrire son
      // fichier : l'arrêt est engagé, l'état suivant dira s'il est effectif. Autre échec = vrai refus.
      if (!x.ok && x.status !== 502) throw new Error(x.status);
    });

    // ── Création en série ────────────────────────────────────────────────
    let nodes = [];
    async function openCreate() {
      try {
        const j = await (await fetch('/api/nodes')).json();
        nodes = (j.nodes || []).filter(n => { let c = n.capabilities; try { c = typeof c === 'string' ? JSON.parse(c) : c; } catch (_) { c = []; } return (c || []).includes('media'); });
      } catch (_) { nodes = []; }
      $('.rc-c-node').innerHTML = nodes.map(n => `<option value="${n.id}">${esc(n.name)}</option>`).join('');
      fillPresetSelects();
      renderPlan();
      $('.rc-create').showModal();
    }
    function currentPlan() {
      return rcPlanCreation({count: $('.rc-c-count').value, hostModel: $('.rc-c-host').value, nameModel: $('.rc-c-name').value,
        sources: $('.rc-c-sources').value.split('\n'), existing: rows.map(r => r.hostname)});
    }
    function renderPlan() {
      $('.rc-c-plan').innerHTML = currentPlan().map(p =>
        `<div class="rc-c-line"><strong>${esc(p.hostname)}</strong> <span>« ${esc(p.name_template)} »</span> <span class="${p.video_shm ? '' : 'rc-source-none'}">${esc(p.video_shm || T('plugin.recorder.no_wire', '— aucun câble'))}</span></div>`).join('');
    }
    ['.rc-c-count', '.rc-c-host', '.rc-c-name', '.rc-c-sources'].forEach(s => { $(s).oninput = renderPlan; });
    $('.rc-create-open').onclick = openCreate;
    $('.rc-c-go').onclick = async () => {
      const p = presets.find(x => String(x.id) === $('.rc-c-preset').value);
      const nodeId = Number($('.rc-c-node').value);
      if (!nodeId) { $('.rc-c-note').textContent = T('plugin.recorder.c_no_node', 'Aucun nœud média disponible'); return; }
      const go = $('.rc-c-go'); go.disabled = true;
      let ok = 0; const errs = [];
      for (const it of currentPlan()) {
        const params = Object.assign({}, p ? rcPick(p.value) : {}, {name_template: it.name_template, preset: p ? p.name : ''});
        if (it.video_shm) params.video_shm = it.video_shm;
        if (it.audio_shm) { params.audio_shm = it.audio_shm; for (let i = 1; i <= 8; i++) params['audio_shm_' + i] = it.audio_shm; }
        const body = {node_id: nodeId, deploy_type: 'recorder', hostname: it.hostname, deploy_params: params};
        if (inst.project && inst.project.id) body.project_id = inst.project.id;
        try {
          const r = await fetch('/api/containers', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
          const j = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(j.error || r.status);
          ok++;
        } catch (e) { errs.push(`${it.hostname} : ${e.message}`); }
        $('.rc-c-note').textContent = `${ok}/${currentPlan().length}`;
        await new Promise(res => setTimeout(res, 400));   // un par un : l'allocation d'IP/vmid est sérialisée côté cœur
      }
      go.disabled = false;
      toast(fmtT('plugin.recorder.c_done', '{ok} recorder(s) en cours de création', {ok}) + (errs.length ? ' — ' + errs.join(' ; ') : ''), errs.length ? 'warning' : 'info');
      if (!errs.length) $('.rc-create').close();
      setTab('all');
    };

    // ── Init ─────────────────────────────────────────────────────────────
    loadBins();
    loadPresets().then(refresh);
    if (this._timer) clearInterval(this._timer);
    // Pendant un enregistrement, la durée du clip en cours grandit : la liste suit toutes les 5 s.
    let _tick = 0;
    this._timer = setInterval(() => {
      if (_tab === 'all') refreshAll(); else refresh();
      if (lastStatus.recording && (++_tick % 3 === 0)) ml.reload();
    }, 2000);
  },
};
