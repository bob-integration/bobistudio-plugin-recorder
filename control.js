// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Auteur : Cyril Mazouer, pour le compte de BOBI SAS
// Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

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
      el.querySelectorAll('[data-i18n-aria]').forEach(n => n.setAttribute('aria-label', T(n.dataset.i18nAria, n.getAttribute('aria-label'))));
    }

    // Bannière projet
    const _pb = el.querySelector('.rc-project-banner'), _npb = el.querySelector('.rc-noproject-banner');
    if (inst.project) { if (_pb) { _pb.style.display=''; _pb.querySelector('.rc-project-name').textContent=inst.project.name; } }
    else              { if (_npb) _npb.style.display=''; }

    const api = (path, body) => fetch(`/api/containers/${vmid}/plugin${path}`, {
      method:  body === undefined ? 'GET' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    body === undefined ? undefined : JSON.stringify(body || {}),
    });
    const $ = s => el.querySelector(s);
    let lastStatus = {};
    let _initialSyncDone = false;

    // ── Affichage sources (lecture seule, depuis /status) ────────────────
    function renderSourceInto(item, shm, fmt) {
      item.innerHTML =
        `<span class="rc-source-shm${shm ? '' : ' rc-source-none'}">${shm || T('plugin.recorder.no_wire','— aucun câble')}</span>` +
        `<span class="rc-source-fmt">${fmt || ''}</span>`;
    }
    function renderSource(item, shm, fmt) {
      const shmEl = item.querySelector('.rc-source-shm');
      const fmtEl = item.querySelector('.rc-source-fmt');
      if (!shm) {
        shmEl.textContent = T('plugin.recorder.no_wire','— aucun câble');
        shmEl.classList.add('rc-source-none');
        fmtEl.textContent = '';
      } else {
        shmEl.textContent = shm;
        shmEl.classList.remove('rc-source-none');
        fmtEl.textContent = fmt || '';
      }
    }

    // ── Profil : boutons segmentés ───────────────────────────────────────
    let _profile = 'proxy';
    function setProfile(val) {
      _profile = val;
      el.querySelectorAll('.rc-profile-btn').forEach(b => b.classList.toggle('active', b.dataset.val === val));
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
        note = T('plugin.recorder.growing_switched', '{a} impossible avec ce profil : {b}')
          .replace('{a}', _growing.toUpperCase()).replace('{b}', ok[0].toUpperCase());
        _growing = ok[0];
      }
      el.querySelectorAll('.rc-grow-btn').forEach(b => {
        const v = b.dataset.val;
        b.disabled = !!v && !ok.includes(v);
        b.classList.toggle('active', v === _growing);
      });
      const n = el.querySelector('.rc-grow-note');
      if (n) n.textContent = note;
    }
    function setGrowing(val) { _growing = val || ''; syncGrowing(); }

    // ── Pistes audio : disposition + canaux utilisés par entrée ──────────
    let _alay = 'multi', _ach = 8, _ain = 1;
    function syncAudio() {
      el.querySelectorAll('.rc-alay-btn').forEach(b => b.classList.toggle('active', b.dataset.val === _alay));
      const sel = el.querySelector('.rc-ach'); if (sel) sel.value = String(_ach);
      // Aperçu des pistes du fichier (Avid : toujours mono).
      const lay = _growing === 'avid' ? 'mono' : _alay;
      const per = lay === 'mono' ? _ach : lay === 'stereo' ? Math.ceil(_ach / 2) : 1;
      const n = el.querySelector('.rc-atracks');
      if (n) n.textContent = T('plugin.recorder.audio_tracks_n', '{n} piste(s) dans le fichier').replace('{n}', per * _ain)
        + (_growing === 'avid' ? ' · ' + T('plugin.recorder.audio_avid_mono', 'Avid : mono') : '');
    }
    el.querySelectorAll('.rc-alay-btn').forEach(b => { b.onclick = () => { _alay = b.dataset.val; syncAudio(); }; });
    const _achSel = el.querySelector('.rc-ach');
    if (_achSel) _achSel.onchange = () => { _ach = parseInt(_achSel.value, 10) || 8; syncAudio(); };
    el.querySelectorAll('.rc-grow-btn').forEach(b => { b.onclick = () => setGrowing(b.dataset.val); });
    el.querySelectorAll('.rc-profile-btn').forEach(b => {
      b.onclick = () => setProfile(b.dataset.val);
    });
    setProfile('proxy');

    // ── Segmentation : boutons segmentés ────────────────────────────────
    let _seg = 0;
    function setSeg(val) {
      _seg = parseInt(val, 10);
      el.querySelectorAll('.rc-seg-btn').forEach(b => b.classList.toggle('active', b.dataset.val === String(val)));
    }
    el.querySelectorAll('.rc-seg-btn').forEach(b => {
      b.onclick = () => setSeg(b.dataset.val);
    });
    setSeg(0);

    // ── Boucle : ne garder que les N dernières minutes ───────────────────
    let _loop = 0;
    function setLoop(val) {
      _loop = parseFloat(val) || 0;
      el.querySelectorAll('.rc-loop-btn').forEach(b => b.classList.toggle('active', parseFloat(b.dataset.val) === _loop));
    }
    el.querySelectorAll('.rc-loop-btn').forEach(b => { b.onclick = () => setLoop(b.dataset.val); });
    setLoop(0);

    // ── Template de nommage ──────────────────────────────────────────────
    function insertAtCursor(input, text) {
      const s = input.selectionStart, e = input.selectionEnd;
      input.value = input.value.slice(0, s) + text + input.value.slice(e);
      input.selectionStart = input.selectionEnd = s + text.length;
      input.focus();
    }
    el.querySelectorAll('.rc-tpl-chip').forEach(chip => {
      chip.onclick = () => insertAtCursor($('.rc-tpl'), chip.dataset.var);
    });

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

    // ── Refresh état ─────────────────────────────────────────────────────
    async function refresh() {
      try {
        const s = await (await api('/status')).json();
        lastStatus = s;
        const rec = !!s.recording;

        // Classe d'état sur le root
        el.dataset.rec = rec ? 'true' : 'false';

        // Statut
        $('.rc-state-label').textContent = rec ? 'REC' : T('plugin.recorder.st_stopped','Arrêté');

        // Stats
        $('.rc-dur').textContent  = rec ? fmtDur(s.duration_s) : '—';
        $('.rc-size').textContent = rec ? fmtSize(s.size_bytes) : '—';
        $('.rc-fps').textContent  = rec ? (s.fps || 0) + ' fps'  : '—';

        // Meta
        const clipInfo = rec && s.clip_counter > 0
          ? `clip ${s.clip_counter}${_seg > 0 ? ' · seg ' + fmtDur(_seg) : ''}${s.loop_minutes ? ' · ' + T('plugin.recorder.loop','Boucle') + ' ' + s.loop_minutes + ' min' : ''}`
          : '';
        $('.rc-clip-info').textContent = clipInfo;
        $('.rc-filename').textContent  = rec && s.file ? s.file.split('/').pop() : '';

        // Ce que la capture a dû remplacer, et l'arrêt anormal d'ffmpeg (reste affiché après l'arrêt)
        const lines = [];
        if (s.record_error) lines.push(s.record_error);
        if (s.dropped_frames) lines.push(T('plugin.recorder.alert_dropped','{n} trame(s) jetée(s)').replace('{n}', s.dropped_frames));
        if (s.video_repeated) lines.push(T('plugin.recorder.alert_repeated','{n} trame(s) répétée(s)').replace('{n}', s.video_repeated));
        (s.audio_silence_ms || []).forEach((ms, i) => {
          if (ms) lines.push(T('plugin.recorder.alert_silence','piste {t} : {s} s de silence')
            .replace('{t}', i + 1).replace('{s}', (ms / 1000).toFixed(1)));
        });
        const al = $('.rc-alert');
        al.hidden = !lines.length;
        al.dataset.level = s.record_error ? 'error' : 'warning';
        al.textContent = lines.join('\n');

        // Sync sélecteurs au premier chargement uniquement (évite d'écraser les choix utilisateur)
        if (!rec && !_initialSyncDone) {
          if (s.growing_allowed) _growAllowed = s.growing_allowed;
          _growing = s.growing || '';
          _alay = s.audio_layout || 'multi'; _ach = s.audio_channels || 8;
          if (s.profile) setProfile(s.profile); else syncGrowing();
          const segVal = String(s.segment_duration || 0);
          if (['0','600','1800','3600'].includes(segVal)) setSeg(segVal);
          setLoop(s.loop_minutes || 0);
          const tplInput = $('.rc-tpl');
          if (!tplInput.matches(':focus')) tplInput.value = s.name_template || '';
          _initialSyncDone = true;
        } else if (!rec) {
          const tplInput = $('.rc-tpl');
          if (!tplInput.matches(':focus')) tplInput.value = s.name_template || '';
        }

        // Sources
        const sv = s.source_video;
        renderSource(
          el.querySelector('.rc-source-video'),
          sv ? sv.shm : (s.video_shm || null),
          sv ? `${sv.width}×${sv.height} · ${sv.fps} fps · 4:${sv.chroma}` : ''
        );
        // Flux audio dynamiques
        _ain = (s.source_audios || []).length || 0; syncAudio();
        const audios = s.source_audios ||
          (s.source_audio ? [s.source_audio] : [{shm: s.audio_shm||'', channels: 8, sample_rate: 48000, track: 1}]);
        const audioContainer = el.querySelector('.rc-sources-audio');
        audioContainer.innerHTML = '';
        audios.forEach((sa, i) => {
          const sep = document.createElement('div');
          sep.className = 'rc-source-sep'; sep.setAttribute('aria-hidden', 'true');
          audioContainer.appendChild(sep);
          const item = document.createElement('div');
          item.className = 'rc-source-item';
          const label = document.createElement('span');
          label.className = 'rc-source-label';
          label.textContent = audios.length > 1 ? `Audio ${i + 1}` : 'Audio';
          item.appendChild(label);
          renderSourceInto(item, sa && sa.shm ? sa.shm : null,
            sa && sa.shm ? `${sa.channels} ch · ${(sa.sample_rate/1000).toFixed(1)} kHz · piste ${sa.track}` : '');
          audioContainer.appendChild(item);
        });

        $('.rc-version').textContent = 'v' + (s.plugin_version || '?');

      } catch (e) {
        el.dataset.rec = 'false';
        $('.rc-state-label').textContent = 'indisponible';
      }
    }

    function buildPayload() {
      return {
        profile:          _profile,
        segment_duration: _seg,
        loop_minutes:     _loop,
        growing:          _growing,
        audio_layout:     _alay,
        audio_channels:   _ach,
        name_template:    $('.rc-tpl').value.trim() || 'rec_%date%_%heure%',
      };
    }


    // ── Transport ────────────────────────────────────────────────────────
    $('.rc-start').onclick = async () => {
      if (lastStatus.recording) { toast(T('plugin.recorder.already_running','Déjà en cours'), 'warning'); return; }
      const r = await api('/start', buildPayload());
      const j = await r.json().catch(() => ({}));
      if (!r.ok || j.ok === false) {
        toast(T('plugin.recorder.err_start','Enregistrement refusé : {err}').replace('{err}', j.error || r.status), 'error');
      } else {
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
      toast(T('plugin.recorder.cut_done','Nouveau fichier : {name}').replace('{name}', (j.file || '').split('/').pop()), 'info');
      setTimeout(refresh, 500);
    };

    $('.rc-loop-save').onclick = async () => {
      const r = await api('/loop_save', {});
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) { toast(j.error || T('plugin.recorder.loop_none','Pas de boucle en cours'), 'warning'); return; }
      toast(T('plugin.recorder.loop_saved','{n} fichier(s) sauvegardé(s) dans {folder}')
        .replace('{n}', (j.files || []).length).replace('{folder}', j.folder), 'info');
      loadClips();
    };

    $('.rc-monitor').onclick = () => {
      const v = lastStatus.video_shm;
      const a = lastStatus.audio_shm;
      if (!v) { toast(T('plugin.recorder.no_video_src','Aucune source vidéo liée'), 'warning'); return; }
      if (window.MXLMonitor) window.MXLMonitor.send(v, (inst.hostname || 'recorder') + ' (source)', a);
      else toast('Moniteur indisponible', 'warning');
    };

    // ── Bibliothèque ─────────────────────────────────────────────────────
    async function loadClips() {
      const list  = $('.rc-clips-list');
      const count = $('.rc-library-count');
      try {
        const { clips } = await (await api('/clips')).json();
        count.textContent = clips.length ? T('plugin.recorder.clips_n','{n} clip(s)').replace('{n}', clips.length) : '';
        if (!clips.length) {
          list.innerHTML = ('<div class="rc-clips-empty">' + T('plugin.recorder.no_clip','Aucun clip enregistré') + '</div>');
          return;
        }
        const liveFile = lastStatus.file ? lastStatus.file.split('/').pop() : '';
        list.innerHTML = clips.map(c => {
          const live = c.name === liveFile && lastStatus.recording;
          const date = new Date(c.mtime * 1000);
          const dateStr = date.toLocaleDateString('fr-FR', { day:'2-digit', month:'2-digit', year:'2-digit' })
            + ' ' + date.toLocaleTimeString('fr-FR', { hour:'2-digit', minute:'2-digit' });
          const dur = c.duration_s != null ? fmtDur(c.duration_s) : (live ? '…' : '—');
          return `<div class="rc-clip-row" data-live="${live}" data-name="${c.name}">
            <span class="rc-clip-name" title="${c.name}">${c.name}</span>
            <span class="rc-clip-meta">${dur}</span>
            <span class="rc-clip-meta">${fmtSize(c.size_bytes)}</span>
            <span class="rc-clip-meta" style="opacity:0.65">${dateStr}</span>
            ${live ? '<span class="rc-clip-live-badge">live</span>' : '<span></span>'}
            <button class="rc-clip-del" data-name="${live ? '' : c.name}">${live ? '' : T('plugin.recorder.delete','Supprimer')}</button>
          </div>`;
        }).join('');

        list.querySelectorAll('.rc-clip-del[data-name]').forEach(btn => {
          if (!btn.dataset.name) return;
          btn.onclick = async (e) => {
            e.stopPropagation();
            if (!confirm(T('plugin.recorder.delete_confirm','Supprimer « {name} » ?').replace('{name}', btn.dataset.name))) return;
            const r = await api('/clips/delete', { name: btn.dataset.name });
            const j = await r.json();
            if (j.ok) { toast(T('plugin.recorder.clip_deleted','Clip supprimé'), 'info'); loadClips(); }
            else toast(j.error || T('plugin.recorder.err_delete','Erreur suppression'), 'error');
          };
        });
      } catch (e) {
        list.innerHTML = ('<div class="rc-clips-empty">' + T('plugin.recorder.err_load','Erreur de chargement') + '</div>');
      }
    }

    $('.rc-refresh-clips').onclick = loadClips;

    // ── Init ─────────────────────────────────────────────────────────────
    refresh();
    loadClips();
    if (this._timer) clearInterval(this._timer);
    this._timer = setInterval(() => { refresh(); if (lastStatus.recording) loadClips(); }, 2000);
  },
};
