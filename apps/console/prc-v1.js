/* PRC v1 Unified 4-Surface Frontend (1:1 Frozen v5 Visual + PRC/FIELD 3-Column, 100% Real /api/v1/*) */
(() => {
  'use strict';

  const state = {
    csrfNonce: '',
    repoConfigured: false,
    repoLabel: null,
    sources: [],
    currentSurface: 'health',
    bundle: null,
    evolve: null,
    health: {
      loaded: false,
      hasSnapshot: false,
      snapshot: null,
      index: null,
      isStale: false,
      staleDays: 0,
      auditRunning: false,
      auditProgress: null,
      drilling: false,
      days: 7,
      showManifest: false,
      showAllClean: false,
      showUnscoped: false,
      driftKey: null,
      driftInfo: null,
      driftSession: null,
    },
    guard: {
      loaded: false,
      repoConfigured: false,
      pins: [],
      worktrees: [],
      logs: [],
      observerState: 'IDLE',
      snapshotVersion: 0,
      snapshot: null,
      recentHistory: [],
      selectedPinId: '',
      selectedWorktreeId: '',
      selectedLogRefId: '',
      intervalSec: 5,
      notifyEnabled: false,
      handoffOpen: false,
      handoffNodeId: null,
      prevSelected: null,
      prevFindingId: null,
      newPinModalOpen: false,
      newPinError: '',
      logPickerOpen: false,
      settingsModalOpen: false,
      busy: false,
    },
    lastDreamCycle: null,
    modalCopyText: '',
    nav: {
      source_id: null,
      run_id: null,
      event_id: null,
      turn_occurrence_id: null,
      health: { audit_id: null, project_key: null, drawer_open: false, scroll_top: 0 },
      work: { stage_id: null, filter_mode: 'all' },
      agents: { agent_id: null, scene: 'map', search: '', zoom: 0.9, pan_x: 20, pan_y: 12, fitted: false },
      trace: {
        selected_event_id: null,
        scroll_top: 0,
        agent_filter: '',
        errors_only: false,
        turn_key: '',
        stage_event_ids: null,
        stage_label: null,
        disambig_note: null,
      },
      evolve: { tab: 'pending', project_key: '', proposal_hash: null, drawer_open: false, drawer_kind: null },
      guard: {
        binding_id: null,
        snapshot_version: 0,
        finding_instance_id: null,
        selected_node_id: null,
        expanded_ids: {},
        phase_filters: {},
        hidden_ids: [],
        dismissed_instance_ids: [],
        scroll_top: 0,
      },
    },
    navStack: [],
  };

  let runLoadSeq = 0;
  let runAbortCtrl = null;
  let eventModalSeq = 0;
  let eventAbortCtrl = null;
  let guardPollSeq = 0;
  let guardPollAbort = null;
  let guardPollTimer = null;
  let activeDragCleanup = null;
  let toastTimer = null;

  // Expose serializable Spec §2.2 navigation frame for E2E & diagnostics
  window.__PRC_STATE__ = () => ({
    surface: state.currentSurface,
    nav: JSON.parse(JSON.stringify(state.nav)),
    navStackDepth: state.navStack.length,
    sourcesCount: state.sources.length,
  });

  const $ = (id) => document.getElementById(id);

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function safeInt(v, fallback = '-') {
    return Number.isInteger(v) ? String(v) : fallback;
  }

  function excerpt(s, n = 110) {
    const x = String(s ?? '').replace(/\s+/g, ' ').trim();
    return x.length > n ? `${x.slice(0, n)}…` : x;
  }

  function truncateVisual(s, maxUnits = 20) {
    const x = String(s ?? '').replace(/\s+/g, ' ').trim();
    let units = 0;
    let out = '';
    for (const ch of x) {
      const w = ch.charCodeAt(0) > 0x2E7F ? 2 : 1;
      if (units + w > maxUnits) return `${out.trimEnd()}…`;
      out += ch;
      units += w;
    }
    return out;
  }

  function isEvalBadgeVerified(badge) {
    return Boolean(
      badge &&
      typeof badge === 'object' &&
      badge.l1_gate === 'PASSED' &&
      badge.verbatim_anchored === true &&
      badge.target_whitelisted === true &&
      badge.provenance_verified === true
    );
  }

  function clearToast() {
    clearTimeout(toastTimer);
    const area = $('toastArea');
    if (area) {
      area.className = 'toast-banner hidden';
      area.innerHTML = '';
    }
  }

  function showToast(msg, kind = 'ok') {
    const area = $('toastArea');
    clearTimeout(toastTimer);
    area.className = `toast-banner ${kind}`;
    area.innerHTML = `<span>${esc(msg)}</span><button type="button" class="toast-close" id="dismissToastBtn">关闭</button>`;
    $('dismissToastBtn').onclick = clearToast;
    if (kind === 'ok') {
      toastTimer = setTimeout(clearToast, 4500);
    }
  }

  async function apiGet(url, { signal } = {}) {
    const resp = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw Object.assign(new Error(data.message || data.error || `HTTP ${resp.status}`), {
        status: resp.status,
        data,
      });
    }
    return data;
  }

  async function apiPost(url, payload, _retried = false) {
    const resp = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-PRC-CSRF': state.csrfNonce,
      },
      body: JSON.stringify(payload || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (
      resp.status === 403 &&
      !_retried &&
      data &&
      data.error === 'mutation_rejected' &&
      String(data.reason || '').toUpperCase().includes('CSRF')
    ) {
      const boot = await apiGet('/api/v1/bootstrap').catch(() => null);
      if (boot && boot.csrf_nonce) {
        state.csrfNonce = boot.csrf_nonce;
        return apiPost(url, payload, true);
      }
    }
    if (!resp.ok) {
      throw Object.assign(new Error(data.message || data.error || `HTTP ${resp.status}`), {
        status: resp.status,
        data,
      });
    }
    return data;
  }

  function captureCurrentScroll() {
    if (state.currentSurface === 'trace') {
      state.nav.trace.scroll_top = Math.max(0, Math.round(window.scrollY || document.documentElement.scrollTop || 0));
    } else if (state.currentSurface === 'health') {
      state.nav.health.scroll_top = Math.max(0, Math.round(window.scrollY || document.documentElement.scrollTop || 0));
    } else if (state.currentSurface === 'guard') {
      state.nav.guard.scroll_top = Math.max(0, Math.round(window.scrollY || document.documentElement.scrollTop || 0));
    }
  }

  // ---------- Spec §2.2 Unified Cross-Surface Navigation ----------
  function pushReturnFrame(label) {
    captureCurrentScroll();
    state.navStack.push({
      surface: state.currentSurface,
      label,
      nav: JSON.parse(JSON.stringify(state.nav)),
    });
    renderReturnBar();
  }

  async function popReturnFrame() {
    if (!state.navStack.length) return;
    const prev = state.navStack[state.navStack.length - 1];
    const needReload = prev.nav.source_id && prev.nav.source_id !== state.nav.source_id;
    if (needReload) {
      const ok = await loadRun(prev.nav.source_id, { keepNav: true });
      if (!ok) return;
    }
    state.navStack.pop();
    state.nav = prev.nav;
    state.currentSurface = prev.surface;
    clearToast();
    syncHeader();
    renderReturnBar();
    renderSurface({ restoreScroll: state.currentSurface === 'trace' || state.currentSurface === 'health', skipAutoFit: true });
    if (state.currentSurface === 'evolve' && state.nav.evolve.drawer_open && state.nav.evolve.proposal_hash) {
      closeHealthDrawer(false);
      openEvolveDrawer(state.nav.evolve.drawer_kind || 'proposal', state.nav.evolve.proposal_hash);
    } else if (state.currentSurface === 'health' && state.nav.health?.drawer_open && state.nav.health?.project_key) {
      closeEvolveDrawer(false);
      openHealthDrawer(state.nav.health.project_key);
    } else {
      closeEvolveDrawer(false);
      closeHealthDrawer(false);
    }
  }

  function renderReturnBar() {
    const bar = $('returnBar');
    if (!state.navStack.length) {
      bar.classList.add('hidden');
      return;
    }
    const top = state.navStack[state.navStack.length - 1];
    bar.classList.remove('hidden');
    $('returnBtn').textContent = `← 返回 ${top.label}`;
    const meta = [];
    if (top.surface === 'health') {
      if (top.nav.health?.drawer_open && top.nav.health?.project_key) {
        meta.push('保留项目证据抽屉');
      }
      if ((top.nav.health?.scroll_top || 0) > 0) {
        meta.push(`保留体检滚动 (${safeInt(top.nav.health.scroll_top, '0')}px)`);
      }
    }
    if (top.surface === 'agents') {
      meta.push(`保留视口 ${Math.round((top.nav.agents?.zoom || 1) * 100)}% · 平移 (${safeInt(top.nav.agents?.pan_x, '0')}, ${safeInt(top.nav.agents?.pan_y, '0')})`);
    }
    if (top.surface === 'evolve' && top.nav.evolve?.drawer_open) {
      meta.push(`保留规则抽屉 (${String(top.nav.evolve.proposal_hash || '').slice(0, 10)})`);
    }
    if (top.surface === 'work' && top.nav.work?.stage_id) {
      meta.push(`保留阶段 ${top.nav.work.stage_id}`);
    }
    if (top.surface === 'trace') {
      meta.push(`保留 Trace 筛选与滚动 (${safeInt(top.nav.trace?.scroll_top, '0')}px)`);
    }
    if (top.surface === 'guard') {
      if (top.nav.guard?.finding_instance_id) {
        meta.push(`保留告警聚焦 (${String(top.nav.guard.finding_instance_id).slice(0, 12)})`);
      } else if (top.nav.guard?.selected_node_id) {
        meta.push(`保留监控节点 ${top.nav.guard.selected_node_id}`);
      }
    }
    $('returnMeta').textContent = meta.join(' · ');
  }

  async function jumpToTrace({
    sourceId = null,
    eventId = null,
    agentId = '',
    turnOcc = '',
    stageEventIds = null,
    stageLabel = null,
    disambigNote = null,
    fromLabel = '上一视图',
  }) {
    captureCurrentScroll();
    const frameSnapshot = {
      surface: state.currentSurface,
      label: fromLabel,
      nav: JSON.parse(JSON.stringify(state.nav)),
    };
    if (sourceId && sourceId !== state.nav.source_id) {
      const ok = await loadRun(sourceId, { keepNav: true });
      if (!ok) return;
    }
    state.navStack.push(frameSnapshot);
    renderReturnBar();
    closeEvolveDrawer(false);

    state.nav.trace.agent_filter = agentId || '';
    state.nav.trace.errors_only = false;
    state.nav.trace.turn_key = turnOcc || '';
    state.nav.trace.stage_event_ids = Array.isArray(stageEventIds) && stageEventIds.length ? [...stageEventIds] : null;
    state.nav.trace.stage_label = stageLabel || null;
    state.nav.trace.disambig_note = disambigNote || null;
    state.nav.trace.scroll_top = 0;

    state.nav.event_id = eventId || null;
    state.nav.trace.selected_event_id = eventId || null;
    state.nav.turn_occurrence_id = turnOcc || null;
    state.currentSurface = 'trace';
    syncHeader();
    renderSurface({ scrollToSelectedTrace: Boolean(eventId) });
  }

  async function jumpToAgents({ sourceId = null, agentId = null, fromLabel = '上一视图' }) {
    captureCurrentScroll();
    const frameSnapshot = {
      surface: state.currentSurface,
      label: fromLabel,
      nav: JSON.parse(JSON.stringify(state.nav)),
    };
    if (sourceId && sourceId !== state.nav.source_id) {
      const ok = await loadRun(sourceId, { keepNav: true });
      if (!ok) return;
    }
    state.navStack.push(frameSnapshot);
    renderReturnBar();
    closeEvolveDrawer(false);
    if (agentId) state.nav.agents.agent_id = agentId;
    state.nav.agents.scene = 'map';
    state.currentSurface = 'agents';
    syncHeader();
    renderSurface();
  }

  async function jumpToWork({ sourceId = null, stageId = null, eventId = null, line = null, fromLabel = '上一视图' }) {
    captureCurrentScroll();
    const frameSnapshot = {
      surface: state.currentSurface,
      label: fromLabel,
      nav: JSON.parse(JSON.stringify(state.nav)),
    };
    if (sourceId && sourceId !== state.nav.source_id) {
      const ok = await loadRun(sourceId, { keepNav: true });
      if (!ok) return;
    }
    state.navStack.push(frameSnapshot);
    renderReturnBar();
    closeEvolveDrawer(false);
    const stages = state.bundle?.work?.stages || [];
    let targetStageId = stageId;
    if (!targetStageId && eventId) {
      const m = stages.find((s) => Array.isArray(s.event_ids) && s.event_ids.includes(eventId));
      if (m) targetStageId = m.stage_id;
    }
    if (!targetStageId && Number.isInteger(line)) {
      const m = stages.find((s) => Number.isInteger(s.line_start) && Number.isInteger(s.line_end) && line >= s.line_start && line <= s.line_end);
      if (m) targetStageId = m.stage_id;
    }
    if (targetStageId) {
      state.nav.work.stage_id = targetStageId;
      state.nav.work.filter_mode = 'all';
    }
    state.currentSurface = 'work';
    syncHeader();
    renderSurface();
  }

  async function jumpToEvolveProposal(proposalHash, fromLabel = 'Work 流程图') {
    pushReturnFrame(fromLabel);
    state.currentSurface = 'evolve';
    state.nav.evolve.tab = 'pending';
    syncHeader();
    await loadEvolve().catch(() => {});
    renderSurface();
    if (proposalHash) openEvolveDrawer('proposal', proposalHash);
  }

  // ---------- Race-Safe Data Loading ----------
  async function bootstrap(preferredSourceId = null) {
    const boot = await apiGet('/api/v1/bootstrap');
    state.csrfNonce = boot.csrf_nonce || '';
    state.repoConfigured = Boolean(boot.repo_configured);
    state.repoLabel = boot.repo_label || null;
    state.sources = boot.sources || [];
    updatePendingBadge(boot.evolve_summary?.pending_count || 0);
    renderRunPicker();

    const targetSid = preferredSourceId || state.nav.source_id || (state.sources[0]?.source_id || null);
    if (targetSid && state.sources.some((s) => s.source_id === targetSid)) {
      await loadRun(targetSid);
    } else {
      state.bundle = null;
      state.nav.source_id = null;
      state.nav.run_id = null;
    }
    await Promise.all([
      loadEvolve().catch(() => {}),
      loadHealthLatest().catch(() => {}),
      loadGuardStatus().catch(() => {}),
    ]);
    syncHeader();
    renderSurface();
  }

  function updateHealthBadge(n) {
    const b = $('healthAttentionBadge');
    if (!b) return;
    const cnt = Number.isInteger(n) ? n : 0;
    b.textContent = String(cnt);
    b.classList.toggle('hidden', cnt <= 0);
    b.classList.toggle('has-alert', cnt > 0);
  }

  async function loadHealthLatest() {
    const data = await apiGet('/api/v1/audit/latest');
    state.health.loaded = true;
    state.health.hasSnapshot = Boolean(data.has_snapshot && data.snapshot);
    state.health.snapshot = data.snapshot || null;
    state.health.index = data.index || null;
    state.health.isStale = Boolean(data.is_stale);
    state.health.staleDays = Number.isInteger(data.stale_days) ? data.stale_days : 0;
    state.health.auditRunning = Boolean(data.audit_running);
    state.health.auditProgress = data.audit_progress || null;
    if (state.health.snapshot) {
      state.nav.health.audit_id = state.health.snapshot.audit_id || null;
      if (Number.isInteger(state.health.snapshot.days)) {
        state.health.days = state.health.snapshot.days;
      }
      updateHealthBadge(state.health.snapshot.summary?.need_attention_count || 0);
    } else {
      updateHealthBadge(0);
    }
  }

  function invalidateEventModal() {
    eventModalSeq += 1;
    if (eventAbortCtrl) {
      eventAbortCtrl.abort();
      eventAbortCtrl = null;
    }
    state.modalCopyText = '';
    const backdrop = $('eventModalBackdrop');
    if (backdrop) backdrop.classList.add('hidden');
  }

  async function loadRun(sourceId, { keepNav = false } = {}) {
    invalidateEventModal();
    const seq = ++runLoadSeq;
    if (runAbortCtrl) runAbortCtrl.abort();
    runAbortCtrl = new AbortController();
    const { signal } = runAbortCtrl;

    try {
      const data = await apiGet(`/api/v1/runs/${encodeURIComponent(sourceId)}/projection`, { signal });
      if (seq !== runLoadSeq) return false;
      state.bundle = data;
      state.nav.source_id = sourceId;
      state.nav.run_id = data.run_id || null;
      if (!keepNav) {
        const stages = data.work?.stages || [];
        const pivotSt = stages.find((s) => s.move === 'pivot');
        state.nav.work.stage_id = pivotSt ? pivotSt.stage_id : (stages[0]?.stage_id || null);
        state.nav.work.filter_mode = 'all';
        state.nav.agents = {
          agent_id: data.agents?.agents?.[0]?.agent_id || '__root__',
          scene: 'map',
          search: '',
          zoom: 0.9,
          pan_x: 20,
          pan_y: 12,
          fitted: false,
        };
        state.nav.event_id = null;
        state.nav.turn_occurrence_id = null;
        state.nav.trace = {
          selected_event_id: null,
          scroll_top: 0,
          agent_filter: '',
          errors_only: false,
          turn_key: '',
          stage_event_ids: null,
          stage_label: null,
          disambig_note: null,
        };
      }
      const sel = $('runSelect');
      if (sel && sel.value !== sourceId) sel.value = sourceId;
      return true;
    } catch (err) {
      if (err && err.name === 'AbortError') return false;
      if (seq !== runLoadSeq) return false;
      const sel = $('runSelect');
      if (sel) sel.value = state.nav.source_id || '';
      showToast(`加载运行投影失败：${err.message}`, 'err');
      return false;
    }
  }

  const evolveBindState = {
    open: false,
    project_key: '',
    project_label: '',
    error: '',
    busy: false,
    loadingCandidates: false,
    candidates: [],
    candidatesLoaded: false,
  };

  async function loadEvolve(projectKeyOverride = undefined) {
    if (projectKeyOverride !== undefined) {
      state.nav.evolve.project_key = projectKeyOverride || '';
    }
    const pk = state.nav.evolve.project_key || '';
    const url = pk ? `/api/v1/evolve?project_key=${encodeURIComponent(pk)}` : '/api/v1/evolve';
    state.evolve = await apiGet(url);
    updatePendingBadge(state.evolve.pending_proposals?.length || 0);
  }

  function openEvolveBindModal({ projectKey = '', projectLabel = '' } = {}) {
    evolveBindState.open = true;
    evolveBindState.project_key = projectKey || '';
    evolveBindState.project_label = projectLabel || '';
    evolveBindState.error = '';
    evolveBindState.busy = false;
    evolveBindState.candidates = [];
    evolveBindState.candidatesLoaded = false;
    evolveBindState.loadingCandidates = true;
    renderEvolveBindModal();
    apiPost('/api/v1/evolve/bindings/candidates', { project_key: projectKey || null })
      .then((res) => {
        if (!evolveBindState.open) return;
        evolveBindState.candidates = Array.isArray(res.candidates) ? res.candidates : [];
        evolveBindState.candidatesLoaded = true;
        evolveBindState.loadingCandidates = false;
        renderEvolveBindModal();
      })
      .catch(() => {
        if (!evolveBindState.open) return;
        evolveBindState.candidates = [];
        evolveBindState.candidatesLoaded = true;
        evolveBindState.loadingCandidates = false;
        renderEvolveBindModal();
      });
  }

  function closeEvolveBindModal() {
    evolveBindState.open = false;
    evolveBindState.error = '';
    evolveBindState.busy = false;
    evolveBindState.loadingCandidates = false;
    renderEvolveBindModal();
  }

  function renderEvolveBindModal() {
    const bg = $('evolveBindModal');
    if (!bg) return;
    bg.textContent = '';
    if (!evolveBindState.open) {
      bg.classList.add('hidden');
      return;
    }
    bg.classList.remove('hidden');

    const titleText = evolveBindState.project_label
      ? `可选：关联「${evolveBindState.project_label}」的本地目录（用于同步 AGENTS.md）`
      : '可选：关联本地 Git 仓库（用于同步 AGENTS.md）';
    const pathInp = gEl('input', {
      id: 'evolveBindPathInput',
      className: 'guard-input mono',
      placeholder: '例如 ~/workspace/my-project',
      value: '',
    });
    const errBox = gEl('div', {
      id: 'evolveBindError',
      className: evolveBindState.error ? 'guard-err' : 'guard-err hidden',
      text: evolveBindState.error || '',
    });

    const friendlyBindErr = (err) => {
      const code = err.data?.error || err.code || '';
      if (code === 'project_key_mismatch') return '选错目录了：这个 Git 仓库的身份与目标项目不匹配，已自动拦截以防跨仓误写。';
      if (code === 'repo_path_not_found') return '找不到这个目录，请检查本地路径是否正确。';
      if (code === 'not_a_git_worktree') return '这个目录不是 Git 仓库（非 Git 目录无需绑定，直接用 PRC 本机规则库即可生效）。';
      return err.message || '绑定失败，请检查后重试。';
    };

    const completeBind = async (body, btnEl, origText) => {
      errBox.classList.add('hidden');
      if (btnEl) {
        btnEl.disabled = true;
        btnEl.textContent = '核对并关联中…';
      }
      try {
        const res = await apiPost('/api/v1/evolve/bindings/bind', body);
        if (res.binding?.project_key) {
          state.nav.evolve.project_key = res.binding.project_key;
        }
        if (res.evolve) {
          state.evolve = res.evolve;
          updatePendingBadge(state.evolve.pending_proposals?.length || 0);
        } else {
          await loadEvolve().catch(() => {});
        }
        closeEvolveBindModal();
        renderSurface();
        showToast(`已关联本地仓库：${res.binding?.project_label || '项目'}（现在可一键同步到 AGENTS.md）`, 'ok');
      } catch (err) {
        errBox.textContent = friendlyBindErr(err);
        errBox.classList.remove('hidden');
        if (btnEl) {
          btnEl.disabled = false;
          btnEl.textContent = origText;
        }
      }
    };

    const doManualBind = () => {
      const rawPath = pathInp.value.trim();
      if (!rawPath) {
        errBox.textContent = '请先输入本地 Git 仓库路径。';
        errBox.classList.remove('hidden');
        return;
      }
      completeBind({
        project_key: evolveBindState.project_key || null,
        repo_path: rawPath,
      }, submitBtn, '核对并关联');
    };

    const submitBtn = gEl('button', {
      id: 'evolveBindSubmitBtn', type: 'button', className: 'btn btn-primary',
      text: '核对并关联',
      onClick: doManualBind,
    });
    pathInp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); doManualBind(); }
    });

    const candWrap = gEl('div', { className: 'evolve-cand-list', id: 'evolveBindCandidates' });
    if (evolveBindState.loadingCandidates) {
      candWrap.appendChild(gEl('div', { className: 'muted', style: 'font-size:12.5px;', text: '正在本机工作区自动匹配对应目录…' }));
    } else if (evolveBindState.candidates.length) {
      candWrap.appendChild(gEl('div', {
        style: 'font-size:12px;font-weight:600;color:var(--ok);margin-bottom:4px;',
        text: `已自动找到 ${evolveBindState.candidates.length} 个匹配仓库（点一下直接关联，无需手填路径）：`,
      }));
      evolveBindState.candidates.forEach((c) => {
        const pickBtn = gEl('button', {
          type: 'button',
          className: 'btn btn-primary',
          style: 'padding:5px 12px;font-size:12px;',
          text: '确认关联',
          dataset: { bindCandId: c.candidate_id },
        });
        pickBtn.onclick = () => completeBind({
          candidate_id: c.candidate_id,
          project_key: evolveBindState.project_key || c.project_key || null,
        }, pickBtn, '确认关联');
        candWrap.appendChild(gEl('div', { className: 'evolve-cand-row' }, [
          gEl('div', {}, [
            gEl('div', { style: 'display:flex;align-items:center;gap:6px;flex-wrap:wrap;' }, [
              gEl('strong', { text: c.project_label }),
              gEl('span', { className: 'pill ok', style: 'font-size:10.5px;padding:0 6px;', text: '✓ 身份已核对' }),
              gEl('span', { className: 'pill', style: 'font-size:10.5px;padding:0 6px;', text: `分支 ${c.branch || 'HEAD'}` }),
            ]),
            gEl('div', { className: 'mono muted', style: 'font-size:11.5px;margin-top:2px;', text: c.display_path }),
          ]),
          pickBtn,
        ]));
      });
    } else {
      candWrap.appendChild(gEl('div', {
        className: 'muted',
        style: 'font-size:12.5px;line-height:1.5;',
        text: '未在默认工作区自动匹配到对应的本地 Git 仓库。提示：没有 Git 仓库也完全不影响 Dreaming，所有规则默认存入 PRC 本机规则库即可生效；若目录在其他位置，可在下方手动填写路径。',
      }));
    }

    const manualDet = gEl('details', { className: 'evolve-manual-details' }, [
      gEl('summary', { text: '未自动找到？手动输入本地目录路径（可选）' }),
      gEl('div', { className: 'guard-field', style: 'margin-top:8px;' }, [
        gEl('label', { for: 'evolveBindPathInput', text: '本机 Git 仓库路径' }),
        pathInp,
      ]),
      gEl('div', { style: 'display:flex;justify-content:flex-end;margin-top:8px;' }, [submitBtn]),
    ]);
    if (!evolveBindState.loadingCandidates && !evolveBindState.candidates.length) {
      manualDet.open = true;
    }

    bg.appendChild(gEl('div', { className: 'guard-modal guard-modal-sm' }, [
      gEl('div', { className: 'guard-modal-head' }, [
        gEl('strong', { id: 'evolveBindTitle', text: titleText }),
        gEl('button', { type: 'button', className: 'btn', text: '关闭 ✕', onClick: closeEvolveBindModal }),
      ]),
      gEl('div', { className: 'guard-modal-body' }, [
        gEl('div', {
          style: 'color:var(--body);line-height:1.55;font-size:13px;',
          text: '普通进化和规则沉淀默认存在 PRC 本机规则库，不需要绑定 Git。只有在你希望把规则顺手同步写进该仓库的 AGENTS.md 时，才需要关联一次。',
        }),
        candWrap,
        manualDet,
        errBox,
      ]),
      gEl('div', { className: 'guard-modal-foot' }, [
        gEl('button', { type: 'button', className: 'btn', text: '关闭', onClick: closeEvolveBindModal }),
      ]),
    ]));
  }

  function updatePendingBadge(n) {
    const b = $('evolvePendingBadge');
    b.textContent = String(n);
    b.classList.toggle('has-pending', n > 0);
  }

  function renderRunPicker() {
    const sel = $('runSelect');
    const delBtn = $('deleteRunBtn');
    if (!state.sources.length) {
      sel.innerHTML = '<option value="">暂无已注册运行记录</option>';
      sel.disabled = true;
      if (delBtn) delBtn.classList.add('hidden');
      return;
    }
    sel.disabled = false;
    if (delBtn) delBtn.classList.remove('hidden');
    sel.innerHTML = state.sources.map((s) => {
      const proj = s.project_id ? `${s.project_id} · ` : '';
      return `<option value="${esc(s.source_id)}">${esc(proj)}${esc(s.provider)} · ${esc(s.run_id)} (${safeInt(s.event_count, '0')})</option>`;
    }).join('');
    if (state.nav.source_id) sel.value = state.nav.source_id;
  }

  function syncHeader() {
    document.querySelectorAll('.stab').forEach((btn) => {
      const on = btn.dataset.surface === state.currentSurface;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-selected', String(on));
    });
  }

  // ---------- Render Dispatcher ----------
  function renderSurface(opts = {}) {
    if (activeDragCleanup) {
      activeDragCleanup();
      activeDragCleanup = null;
    }
    const root = $('surfaceRoot');
    if (state.currentSurface === 'health') {
      renderHealth(root, opts);
      return;
    }
    if (state.currentSurface === 'evolve') {
      renderEvolve(root);
      return;
    }
    if (state.currentSurface === 'guard') {
      renderGuard(root, opts);
      return;
    }
    if (!state.sources.length || !state.bundle) {
      renderEmptyOnboarding(root);
      return;
    }
    if (state.currentSurface === 'work') renderWork(root);
    else if (state.currentSurface === 'agents') renderAgents(root, opts);
    else if (state.currentSurface === 'trace') renderTrace(root, opts);
  }

  // ---------- Surface 0: Health (Project Agent Execution Checkup — Frozen Contract) ----------
  const HEALTH_STATUS_META = {
    NEED_ATTENTION: { zh: '需处理', pill: 'fail', edge: 'fail-edge' },
    WATCH: { zh: '值得关注', pill: 'amber', edge: 'amber-edge' },
    NO_ISSUE_OBSERVED: { zh: '近期未发现明确问题', pill: 'ok', edge: '' },
    UNKNOWN: { zh: '尚无法判断', pill: '', edge: '' },
  };
  const HEALTH_COV_META = {
    SUFFICIENT: { zh: '覆盖充分', pill: 'blue' },
    PARTIAL: { zh: '部分覆盖', pill: 'amber' },
    INSUFFICIENT: { zh: '覆盖不足', pill: '' },
    NONE: { zh: '无可用证据', pill: '' },
  };
  const HEALTH_INTEGRITY_ZH = {
    COMPLETE: '完整会话',
    PARTIAL: '部分缺失',
    CORRUPT_TAIL_SKIPPED: '末尾损坏已跳过',
    TRUNCATED: '日志截断',
  };
  const HEALTH_PROV_ZH = {
    codex: 'Codex',
    claude_code: 'Claude Code',
    antigravity: 'Antigravity',
    dsh: 'DSH',
    gemini_cli: 'Gemini CLI',
    pi: 'Pi',
  };

  function formatAuditTime(iso) {
    if (!iso || typeof iso !== 'string') return '未知时间';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }

  function findHealthProject(projectKey) {
    const snap = state.health.snapshot;
    if (!snap || !projectKey) return null;
    if (snap.unscoped && snap.unscoped.project_key === projectKey) return snap.unscoped;
    return (snap.projects || []).find((p) => p.project_key === projectKey) || null;
  }

  let healthProgressTimer = null;

  function stopHealthProgressPoll() {
    if (healthProgressTimer) {
      clearInterval(healthProgressTimer);
      healthProgressTimer = null;
    }
  }

  function updateRunningBannerText() {
    const el = $('healthRunningText');
    if (!el) return;
    const p = state.health.auditProgress;
    const days = state.health.days || 7;
    if (p && Number.isInteger(p.total) && p.total > 0) {
      el.innerHTML = `<strong>正在只读分析近 ${safeInt(days, '7')} 天会话：第 ${safeInt(p.processed, '0')} / ${safeInt(p.total, '0')} 个</strong>（命中缓存 ${safeInt(p.cache_hits, '0')} · 已耗时 ${esc(String(p.elapsed_s ?? 0))} 秒 · 绝不修改仓库文件）`;
      const bar = $('healthProgressFill');
      if (bar) {
        const pct = Math.max(6, Math.min(100, Math.round((p.processed / p.total) * 100)));
        bar.style.animation = 'none';
        bar.style.width = `${pct}%`;
      }
    }
  }

  async function runHealthAudit(daysOverride = null) {
    if (state.health.auditRunning) {
      showToast('项目体检正在运行中，请稍候完成后再试', 'err');
      return;
    }
    const days = Number(daysOverride || $('healthDaysSelect')?.value || state.health.days || 7);
    state.health.days = days;
    state.health.auditRunning = true;
    state.health.auditProgress = { stage: 'scanning', processed: 0, total: 0, cache_hits: 0, elapsed_s: 0 };
    state.health.driftKey = null;
    state.health.driftInfo = null;
    state.health.driftSession = null;
    if (state.currentSurface === 'health') renderHealth($('surfaceRoot'));

    stopHealthProgressPoll();
    healthProgressTimer = setInterval(async () => {
      if (!state.health.auditRunning) {
        stopHealthProgressPoll();
        return;
      }
      try {
        const latest = await apiGet('/api/v1/audit/latest');
        if (latest.audit_progress) {
          state.health.auditProgress = latest.audit_progress;
          updateRunningBannerText();
        }
      } catch (_) {}
    }, 900);

    try {
      const res = await apiPost('/api/v1/audit/run', { days });
      state.health.snapshot = res.snapshot || null;
      state.health.index = res.index || null;
      state.health.hasSnapshot = Boolean(res.snapshot);
      state.health.isStale = Boolean(res.is_stale);
      state.health.staleDays = Number.isInteger(res.stale_days) ? res.stale_days : 0;
      state.nav.health.audit_id = res.snapshot?.audit_id || null;
      updateHealthBadge(res.snapshot?.summary?.need_attention_count || 0);
      showToast(
        `体检完成：覆盖 ${safeInt(res.snapshot?.summary?.projects_total, '0')} 个项目、${safeInt(res.snapshot?.summary?.total_root_sessions_analyzed, '0')} 个根会话`,
        'ok'
      );
    } catch (err) {
      showToast(`项目体检失败：${err.message}`, 'err');
    } finally {
      stopHealthProgressPoll();
      state.health.auditRunning = false;
      state.health.auditProgress = null;
      if (state.currentSurface === 'health') {
        renderHealth($('surfaceRoot'));
        if (state.nav.health.drawer_open && state.nav.health.project_key) {
          openHealthDrawer(state.nav.health.project_key);
        }
      }
    }
  }

  async function confirmAuditSignal({ projectKey, sessionKey, bundleSha, eventId, field, quoteSha, verdict }) {
    try {
      const res = await apiPost('/api/v1/audit/confirm', {
        audit_id: state.health.snapshot?.audit_id || '',
        project_key: projectKey,
        logical_root_session_key: sessionKey,
        bundle_sha256: bundleSha,
        event_id: eventId,
        field,
        quote_sha256: quoteSha,
        verdict,
      });
      if (res.snapshot) {
        state.health.snapshot = res.snapshot;
        state.health.isStale = Boolean(res.is_stale);
        state.health.staleDays = Number.isInteger(res.stale_days) ? res.stale_days : 0;
        updateHealthBadge(res.snapshot.summary?.need_attention_count || 0);
      }
      renderHealth($('surfaceRoot'));
      if (state.nav.health.drawer_open && state.nav.health.project_key) {
        openHealthDrawer(state.nav.health.project_key);
      }
      const verdictZh = {
        CONFIRMED_HUMAN_CORRECTION: '已确认为真实纠偏（项目已即时重算分级）',
        NORMAL_EXPLORATION_FALSE_POSITIVE: '已标记为正常探索/误报（不再计入异常）',
        RESOLVED_LATER: '已标记为后续已解决',
      }[verdict] || '确认结论已保存';
      showToast(verdictZh, 'ok');
    } catch (err) {
      showToast(`保存确认结论失败：${err.message}`, 'err');
    }
  }

  async function drilldownAuditSession({ projectKey, provider, sessionKey, bundleSha, eventId = null, allowDriftedLatest = false, triggerBtn = null }) {
    if (state.health.drilling) return;
    state.health.drilling = true;
    const origText = triggerBtn ? triggerBtn.textContent : '';
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = '载入会话中…';
    }
    showToast('正在校验快照哈希并载入该会话，请稍候…', 'ok');
    try {
      const res = await apiPost('/api/v1/audit/drilldown', {
        provider,
        logical_root_session_key: sessionKey,
        bundle_sha256: bundleSha,
        allow_drifted_latest: allowDriftedLatest,
      });
      state.health.driftKey = null;
      state.health.driftInfo = null;
      state.health.driftSession = null;

      // Capture exact health return frame before leaving 0. 体检
      captureCurrentScroll();
      const healthFrame = {
        surface: 'health',
        label: '0. 体检',
        nav: JSON.parse(JSON.stringify(state.nav)),
      };

      const boot = await apiGet('/api/v1/bootstrap');
      state.csrfNonce = boot.csrf_nonce || state.csrfNonce;
      state.sources = boot.sources || [];
      renderRunPicker();

      const ok = await loadRun(res.source_id, { keepNav: false });
      if (!ok) return;

      state.navStack.push(healthFrame);
      renderReturnBar();
      closeHealthDrawer(false);

      // Select the exact stage containing eventId when available
      if (eventId) {
        const stages = state.bundle?.work?.stages || [];
        const hitStage = stages.find((s) => Array.isArray(s.event_ids) && s.event_ids.includes(eventId));
        if (hitStage) {
          state.nav.work.stage_id = hitStage.stage_id;
          state.nav.work.filter_mode = 'all';
        }
      }
      state.currentSurface = 'work';
      syncHeader();
      renderSurface();
      showToast(
        res.drifted_override
          ? '已按最新原文件导入并打开会话（点击顶部「← 返回 0. 体检」可无损返回）'
          : '已校验快照哈希并打开对应会话（点击顶部「← 返回 0. 体检」可无损返回）',
        'ok'
      );
    } catch (err) {
      if (err && err.status === 409 && err.data && ['SOURCE_DRIFTED_SINCE_AUDIT', 'SOURCE_MISSING_OR_MOVED', 'CHILD_SOURCE_MISSING'].includes(err.data.status)) {
        state.health.driftKey = sessionKey;
        state.health.driftInfo = err.data;
        state.health.driftSession = { projectKey, provider, sessionKey, bundleSha, eventId };
        if (projectKey) {
          openHealthDrawer(projectKey);
          setTimeout(() => $('healthDriftAlert')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' }), 40);
        }
        showToast('原日志文件已变更或移除，已在抽屉内展示安全提示', 'err');
        return;
      }
      showToast(`一键深挖失败：${err.message}`, 'err');
    } finally {
      state.health.drilling = false;
      if (triggerBtn && document.body.contains(triggerBtn)) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = origText;
      }
    }
  }

  function closeHealthDrawer(updateNav = true) {
    $('healthDrawer')?.classList.add('hidden');
    $('healthDrawer')?.setAttribute('aria-hidden', 'true');
    $('healthDrawerBackdrop')?.classList.add('hidden');
    if (updateNav) {
      state.nav.health.drawer_open = false;
    }
  }

  function openHealthDrawer(projectKey) {
    const card = findHealthProject(projectKey);
    if (!card) return;
    state.nav.health.project_key = projectKey;
    state.nav.health.drawer_open = true;

    const stMeta = HEALTH_STATUS_META[card.issue_status] || HEALTH_STATUS_META.UNKNOWN;
    const covMeta = HEALTH_COV_META[card.evidence_coverage] || HEALTH_COV_META.NONE;
    $('healthDrawerSub').textContent = '项目执行证据抽屉 · 两级确认 + 一键深挖';
    $('healthDrawerTitle').innerHTML = `
      <span>${esc(card.project_label || '未归属项目')}</span>
      <span class="pill ${stMeta.pill}" style="margin-left:6px;">${esc(stMeta.zh)}</span>
      <span class="pill ${covMeta.pill}" style="margin-left:4px;">${esc(covMeta.zh)}</span>
    `;

    const flagged = card.flagged_sessions || [];
    const driftInfo = state.health.driftInfo;
    const driftKey = state.health.driftKey;

    const bodyHtml = flagged.length
      ? flagged.map((fs) => {
          const isDrifted = Boolean(driftInfo && driftKey === fs.logical_root_session_key);
          const firstSig = (fs.signals || [])[0];
          const sigRows = (fs.signals || []).map((sig, idx) => {
            const isConf = sig.tier === 'CONFIRMED_SIGNAL';
            const isDismissed = Boolean(sig.dismissed_false_positive);
            const verdict = sig.user_confirmation || '';
            const tierBadge = isDismissed
              ? '<span class="pill ok">已排除（正常探索）</span>'
              : (isConf ? '<span class="pill fail">确认事实</span>' : '<span class="pill amber">疑似待核</span>');
            const showConfirmBar = sig.original_category === 'SUSPECTED_HUMAN_CORRECTION' || sig.category === 'SUSPECTED_HUMAN_CORRECTION' || sig.category === 'VERIFIED_HUMAN_CORRECTION';
            return `
              <div class="health-sig-item ${isDismissed ? 'dismissed' : ''}">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    ${tierBadge}
                    <strong style="font-size:12.5px;">${esc(sig.category_label_zh || sig.category)}</strong>
                  </div>
                  <span class="mono muted" style="font-size:11px;">${sig.line ? `L${safeInt(sig.line, '')} · ` : ''}${esc(sig.field || '')}</span>
                </div>
                <div class="d-quote" style="margin:8px 0 0;"><p>${esc(sig.quote || '（无文本摘要）')}</p></div>
                ${showConfirmBar ? `
                  <div class="health-confirm-bar">
                    <button type="button" class="health-confirm-btn ${verdict === 'CONFIRMED_HUMAN_CORRECTION' ? 'sel-conf' : ''}"
                      data-confirm-idx="${idx}" data-skey="${esc(fs.logical_root_session_key)}" data-bsha="${esc(fs.bundle_sha256)}"
                      data-eid="${esc(sig.event_id)}" data-field="${esc(sig.field)}" data-qsha="${esc(sig.quote_sha256)}"
                      data-verdict="CONFIRMED_HUMAN_CORRECTION">✓ 确认为纠偏</button>
                    <button type="button" class="health-confirm-btn ${verdict === 'NORMAL_EXPLORATION_FALSE_POSITIVE' ? 'sel-fp' : ''}"
                      data-confirm-idx="${idx}" data-skey="${esc(fs.logical_root_session_key)}" data-bsha="${esc(fs.bundle_sha256)}"
                      data-eid="${esc(sig.event_id)}" data-field="${esc(sig.field)}" data-qsha="${esc(sig.quote_sha256)}"
                      data-verdict="NORMAL_EXPLORATION_FALSE_POSITIVE">✕ 正常探索（误报）</button>
                    <button type="button" class="health-confirm-btn ${verdict === 'RESOLVED_LATER' ? 'sel-res' : ''}"
                      data-confirm-idx="${idx}" data-skey="${esc(fs.logical_root_session_key)}" data-bsha="${esc(fs.bundle_sha256)}"
                      data-eid="${esc(sig.event_id)}" data-field="${esc(sig.field)}" data-qsha="${esc(sig.quote_sha256)}"
                      data-verdict="RESOLVED_LATER">已解决</button>
                  </div>` : ''}
              </div>
            `;
          }).join('');

          const GAP_LABELS = {
            ENCRYPTED_PAYLOAD: '含 Provider 加密块',
            DEGRADED_INTEGRITY: '日志不完整',
            INCOMPLETE_LINEAGE: '父子血缘不完整',
            NATIVE_CHILD_CONFLICT: '父子血缘冲突',
            MISSING_EVENT_TIMESTAMPS: '缺少精确时间戳',
          };
          const gapLabels = (fs.visibility_gaps || []).map((g) => {
            if (typeof g === 'string') return GAP_LABELS[g] || g;
            if (g && typeof g === 'object') return GAP_LABELS[g.kind] || g.kind || g.reason || '覆盖缺口';
            return String(g);
          });
          const gapHtml = gapLabels.length
            ? `<div class="note" style="margin-top:8px;">可观测性缺口：${esc(gapLabels.join(' · '))}（仅影响证据覆盖度，不计为 Agent 犯错）</div>`
            : '';

          const driftHtml = isDrifted
            ? `<div id="healthDriftAlert" class="health-banner amber" style="margin:10px 0 0;padding:10px 12px;">
                <div>
                  <strong>${driftInfo.status === 'SOURCE_DRIFTED_SINCE_AUDIT' ? '⚠ 原日志自上次体检后已变更（SHA-256 漂移）' : '⚠ 原日志文件已被移动或删除'}</strong>
                  <div style="font-size:11.5px;margin-top:3px;">${driftInfo.status === 'SOURCE_DRIFTED_SINCE_AUDIT'
                    ? '为避免行号错位，系统未静默打开；你可以按最新文件内容导入，或重新运行体检。'
                    : '原始日志文件已不存在或被移动，无法直接打开；请重新运行体检刷新列表。'}</div>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  ${driftInfo.status === 'SOURCE_DRIFTED_SINCE_AUDIT'
                    ? `<button type="button" class="btn" id="confirmDriftLatestBtn">按最新内容导入打开</button>`
                    : ''}
                  <button type="button" class="btn" id="rerunAfterDriftBtn">重新体检</button>
                </div>
              </div>`
            : '';

          return `
            <div class="health-sess-box">
              <div class="health-sess-top">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span class="pill blue">${esc(HEALTH_PROV_ZH[fs.provider] || fs.provider)}</span>
                  <span class="pill">${esc(HEALTH_INTEGRITY_ZH[fs.integrity] || '完整会话')}</span>
                  <strong style="font-size:13px;">${esc(excerpt(fs.title_preview, 54))}</strong>
                </div>
                <span class="muted" style="font-size:11.5px;">${esc(formatAuditTime(fs.event_ts_max))}</span>
              </div>
              ${sigRows || '<div class="muted" style="font-size:12px;">本会话仅包含可观测性缺口记录。</div>'}
              ${gapHtml}
              ${driftHtml}
              <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:10px;flex-wrap:wrap;">
                <span class="muted" style="font-size:11.5px;">确认 ${safeInt(fs.confirmed_count, '0')} · 疑似 ${safeInt(fs.suspected_count, '0')} · 缺口 ${safeInt(fs.visibility_gap_count, '0')}</span>
                <button type="button" class="link-accent" data-drill-prov="${esc(fs.provider)}"
                  data-drill-skey="${esc(fs.logical_root_session_key)}" data-drill-bsha="${esc(fs.bundle_sha256)}"
                  data-drill-eid="${esc(firstSig?.event_id || '')}">一键深挖进入 Work ↗</button>
              </div>
            </div>
          `;
        }).join('')
      : `<div class="note">该项目在当前时间窗内未记录异常会话（完整根会话 ${safeInt(card.root_sessions_complete, '0')}/${safeInt(card.root_sessions_analyzed, '0')}）。</div>`;

    $('healthDrawerBody').innerHTML = bodyHtml;
    $('healthDrawerFoot').innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <span class="muted" style="font-size:12px;">完整根会话 ${safeInt(card.root_sessions_complete, '0')}/${safeInt(card.root_sessions_analyzed, '0')} · 确认 ${safeInt(card.confirmed_signal_count, '0')} · 疑似 ${safeInt(card.suspected_signal_count, '0')}</span>
        <button type="button" class="btn" id="drawerJumpEvolveBtn">前往 4. Evolve 查看候选 →</button>
      </div>
    `;

    $('healthDrawerBody').querySelectorAll('[data-verdict]').forEach((btn) => {
      btn.onclick = () => confirmAuditSignal({
        projectKey,
        sessionKey: btn.dataset.skey,
        bundleSha: btn.dataset.bsha,
        eventId: btn.dataset.eid,
        field: btn.dataset.field,
        quoteSha: btn.dataset.qsha,
        verdict: btn.dataset.verdict,
      });
    });

    $('healthDrawerBody').querySelectorAll('[data-drill-skey]').forEach((btn) => {
      btn.onclick = () => drilldownAuditSession({
        projectKey,
        provider: btn.dataset.drillProv,
        sessionKey: btn.dataset.drillSkey,
        bundleSha: btn.dataset.drillBsha,
        eventId: btn.dataset.drillEid || null,
        allowDriftedLatest: false,
        triggerBtn: btn,
      });
    });

    const driftLatestBtn = $('confirmDriftLatestBtn');
    if (driftLatestBtn && state.health.driftSession) {
      driftLatestBtn.onclick = () => drilldownAuditSession({
        ...state.health.driftSession,
        allowDriftedLatest: true,
        triggerBtn: driftLatestBtn,
      });
    }
    const rerunBtn = $('rerunAfterDriftBtn');
    if (rerunBtn) {
      rerunBtn.onclick = () => { closeHealthDrawer(true); runHealthAudit(); };
    }
    const evBtn = $('drawerJumpEvolveBtn');
    if (evBtn) {
      evBtn.onclick = async () => {
        pushReturnFrame('0. 体检');
        closeHealthDrawer(false);
        state.currentSurface = 'evolve';
        syncHeader();
        await loadEvolve().catch(() => {});
        renderSurface();
      };
    }

    $('healthDrawerBackdrop').classList.remove('hidden');
    $('healthDrawer').classList.remove('hidden');
    $('healthDrawer').setAttribute('aria-hidden', 'false');
  }

  function renderHealthCard(card) {
    const stMeta = HEALTH_STATUS_META[card.issue_status] || HEALTH_STATUS_META.UNKNOWN;
    const covMeta = HEALTH_COV_META[card.evidence_coverage] || HEALTH_COV_META.NONE;
    const provPills = (card.providers || []).map((p) => `<span class="pill">${esc(HEALTH_PROV_ZH[p] || p)}</span>`).join('');
    const resNote = card.resolution_status === 'LATER_CLEAN_SESSION_OBSERVED'
      ? ` · 后续已有 ${safeInt(card.clean_sessions_after_latest_issue, '1')} 个干净会话`
      : (card.resolution_status === 'NO_RESOLUTION_OBSERVED_YET' ? ' · 尚未观察到后续干净会话' : '');
    let summaryLineHtml = '';
    if ((card.categories || []).length) {
      const catSummary = card.categories.slice(0, 3).map((c) => `<b>${esc(c.label_zh)}（${safeInt(c.distinct_root_sessions, '0')} 会话）</b>`).join('、');
      summaryLineHtml = `命中 ${catSummary}${esc(resNote)}。`;
    } else if (card.issue_status === 'UNKNOWN') {
      summaryLineHtml = `共找到 ${safeInt(card.root_sessions_analyzed, '0')} 个会话，但日志均不完整或缺少时间戳，暂无法判断是否异常。`;
    } else {
      summaryLineHtml = '未命中明确异常信号。';
    }
    const topSess = (card.flagged_sessions || [])[0] || null;

    return `
      <article class="health-card ${stMeta.edge}" data-project-key="${esc(card.project_key)}">
        <div class="health-card-top">
          <div class="health-card-name-row">
            <span class="health-card-name">${esc(card.project_label || '未归属项目')}</span>
            ${provPills}
          </div>
          <div class="health-card-badges">
            <span class="pill ${stMeta.pill}">${esc(stMeta.zh)}</span>
            <span class="pill ${covMeta.pill}">${esc(covMeta.zh)}</span>
          </div>
        </div>
        <p class="health-card-summary">${summaryLineHtml}</p>
        <div class="health-card-foot">
          <div class="health-card-metrics">
            <span>完整根会话 ${safeInt(card.root_sessions_complete, '0')}/${safeInt(card.root_sessions_analyzed, '0')}</span>
            <span>确认信号 ${safeInt(card.confirmed_signal_count, '0')}</span>
            <span>疑似待核 ${safeInt(card.suspected_signal_count, '0')}</span>
          </div>
          <div class="health-card-actions">
            <button type="button" class="btn" data-open-health-drawer="${esc(card.project_key)}">查看关键证据</button>
            ${topSess ? `<button type="button" class="btn" data-card-drill-pk="${esc(card.project_key)}"
              data-card-drill-prov="${esc(topSess.provider)}"
              data-card-drill-skey="${esc(topSess.logical_root_session_key)}"
              data-card-drill-bsha="${esc(topSess.bundle_sha256)}"
              data-card-drill-eid="${esc(topSess.signals?.[0]?.event_id || '')}">一键深挖相关会话 →</button>` : ''}
            <button type="button" class="link-accent" data-card-evolve="${esc(card.project_key)}">查看进化候选</button>
          </div>
        </div>
      </article>
    `;
  }

  function renderHealth(root, opts = {}) {
    const snap = state.health.snapshot;
    const isRunning = state.health.auditRunning;
    const days = state.health.days || 7;

    // State 2: Honest First-Run Empty State (zero passive scan on startup!)
    if (!snap && !isRunning) {
      root.innerHTML = `
        <main class="health-page" id="healthPage">
          <div class="health-empty" id="healthEmptyState">
            <span class="pill blue">ZERO PASSIVE SCAN · 仅在你点击后只读扫描</span>
            <h2>项目 Agent 执行体检</h2>
            <p>不再从几十个晦涩的原始会话里盲挑。点击下方按钮，PRC 将按 Git 仓库自动聚合近 7 天 6 大主流 Agent 工具的历史会话，先挑出最需要你关注的 1–2 个项目。</p>
            <div class="health-empty-actions">
              <button type="button" class="btn-primary" id="firstRunHealthAuditBtn">开始首次 7 天跨项目体检</button>
              <button type="button" class="btn" id="emptyHealthImportBtn">手动导入单份日志</button>
              <button type="button" class="btn" id="emptyHealthDiscoverBtn">挑选单条近 7 天会话</button>
            </div>
            <div class="health-empty-foot">
              扫描结果独立缓存在 <code class="mono">~/.prc/audits/cache.sqlite</code>，绝不污染单会话工作台，也不执行仓库构建或测试命令。
            </div>
          </div>
        </main>
      `;
      $('firstRunHealthAuditBtn').onclick = () => runHealthAudit(7);
      $('emptyHealthImportBtn').onclick = openImportModal;
      $('emptyHealthDiscoverBtn').onclick = () => openDiscoverModal(true);
      return;
    }

    const summary = snap?.summary || {
      projects_total: 0, need_attention_count: 0, watch_count: 0,
      no_issue_observed_count: 0, unknown_count: 0, unscoped_sessions_count: 0,
      total_root_sessions_analyzed: 0, total_parse_failed: 0, total_skipped_over_budget: 0,
    };
    const isTruncated = Boolean(
      snap?.scan_meta?.truncated ||
      (summary.total_parse_failed || 0) > 0 ||
      (summary.total_skipped_over_budget || 0) > 0
    );
    const isStale = Boolean(snap && state.health.isStale);
    const projects = snap?.projects || [];
    const needAtt = projects.filter((p) => p.issue_status === 'NEED_ATTENTION');
    const watchList = projects.filter((p) => p.issue_status === 'WATCH');
    const cleanList = projects.filter((p) => p.issue_status === 'NO_ISSUE_OBSERVED');
    const unknownList = projects.filter((p) => p.issue_status === 'UNKNOWN');
    const unscoped = snap?.unscoped || null;

    const covManifest = snap?.coverage_manifest || {};
    const covCells = Object.entries(covManifest).map(([prov, c]) => `
      <div class="health-cov-cell">
        <strong>${esc(HEALTH_PROV_ZH[prov] || prov)}</strong>
        发现 ${safeInt(c.discovered_files, '0')} · 窗内 ${safeInt(c.in_window_bundles, '0')} · 分析 ${safeInt(c.analyzed_ok, '0')} · 缓存 ${safeInt(c.cache_hits, '0')} · 跳过 ${safeInt(c.skipped_over_budget, '0')} · 失败 ${safeInt(c.parse_failed, '0')}
      </div>
    `).join('');

    const visibleClean = state.health.showAllClean ? cleanList : cleanList.slice(0, 4);

    root.innerHTML = `
      <main class="health-page" id="healthPage">
        <div class="health-head" id="healthHeader">
          <div>
            <h1>项目 Agent 执行体检</h1>
            <p>仅基于 6 工具历史会话证据做项目分诊，不执行仓库构建/测试；绝不把「无会话」标成健康。</p>
            <div class="health-head-meta">
              <span class="pill">${snap?.trigger_mode === 'auto_weekly' ? '自动周检' : '手动体检'}</span>
              <span>上次更新：${snap ? esc(formatAuditTime(snap.generated_at)) : '首次扫描中'}</span>
              ${snap ? `<span>· 统计窗：近 ${safeInt(snap.days, '7')} 天</span>` : ''}
            </div>
          </div>
          <div class="health-head-actions">
            <select id="healthDaysSelect" class="health-days-select" ${isRunning ? 'disabled' : ''} aria-label="选择体检天数窗口">
              <option value="7" ${days === 7 ? 'selected' : ''}>近 7 天</option>
              <option value="14" ${days === 14 ? 'selected' : ''}>近 14 天</option>
              <option value="30" ${days === 30 ? 'selected' : ''}>近 30 天</option>
            </select>
            <button type="button" class="btn-primary" id="runHealthAuditBtn" ${isRunning ? 'disabled' : ''}>
              ${isRunning ? '体检运行中…' : `立即运行 ${safeInt(days, '7')} 天体检`}
            </button>
          </div>
        </div>

        ${isStale ? `
          <div id="healthStaleBanner" class="health-banner amber">
            <div><strong>⏱ 上次体检已是 ${safeInt(state.health.staleDays, '7')} 天前，当前分诊结果可能已过期</strong> · 建议重新体检获取最新项目状态。</div>
            <button type="button" class="btn-primary" id="rerunStaleAuditBtn" ${isRunning ? 'disabled' : ''}>立即重新体检</button>
          </div>` : ''}

        ${isRunning ? `
          <div id="healthRunningBanner" class="health-banner blue">
            <div id="healthRunningText"><strong>正在只读扫描 6 工具近 ${safeInt(days, '7')} 天会话并按项目归类…</strong>（首次冷扫描会建立增量缓存，后续重跑仅需数秒，绝不修改仓库文件）</div>
            <div class="health-progress-track"><div class="health-progress-fill" id="healthProgressFill"></div></div>
          </div>` : ''}

        ${snap ? `
          <div class="health-cov-bar" id="healthCoverageBar">
            <div class="health-cov-top">
              <div>
                覆盖 <b>${safeInt(summary.projects_total, '0')} 个项目</b> ·
                <b>${safeInt(summary.total_root_sessions_analyzed, '0')} 个根会话</b> ·
                ${safeInt(summary.total_parse_failed, '0')} 解析失败 ·
                ${safeInt(summary.total_skipped_over_budget, '0')} 超大文件跳过
              </div>
              <button type="button" class="link-accent" id="toggleCoverageManifestBtn">
                ${state.health.showManifest ? '收起 6 工具覆盖清单 ▴' : '展开 6 工具覆盖清单 ▾'}
              </button>
            </div>
            <div id="healthCoverageDetails" class="health-cov-grid ${state.health.showManifest ? '' : 'hidden'}">
              ${covCells}
            </div>
          </div>

          ${isTruncated ? (() => {
            const ovProvs = Object.entries(snap.scan_meta?.oversized_skipped_providers || {})
              .map(([p, cnt]) => `${HEALTH_PROV_ZH[p] || p} ${cnt} 份`)
              .join('、');
            const reasonTitle = snap.scan_meta?.global_truncated
              ? '达到单次扫描上限，仍有部分会话未纳入'
              : (ovProvs
                ? `${ovProvs}超大日志超过单文件 64 MB 保护上限已跳过（其余工具与无关项目不受影响）`
                : '存在部分解析失败文件');
            return `
              <div id="healthTruncatedBanner" class="health-banner amber">
                <div>
                  <strong>⚠ 本次体检覆盖提示：${esc(reasonTitle)}</strong>
                  ${(summary.total_parse_failed || 0) > 0 ? ` · 解析失败 ${safeInt(summary.total_parse_failed, '0')} 份` : ''}
                </div>
                <button type="button" class="btn" id="openManifestFromTruncBtn">查看各工具缺口</button>
              </div>`;
          })() : ''}

          <section class="health-group" id="healthGroupNeedAttention">
            <div class="health-group-head">
              <span class="health-group-title"><span class="dot fail"></span>需处理（${safeInt(needAtt.length, '0')}）</span>
              <span>命中高置信确认异常或已核实纠偏</span>
            </div>
            ${needAtt.length
              ? `<div class="health-cards">${needAtt.map(renderHealthCard).join('')}</div>`
              : '<div class="note" style="margin-top:0;">本周期内暂无「需处理」项目。</div>'}
          </section>

          <section class="health-group" id="healthGroupWatch">
            <div class="health-group-head">
              <span class="health-group-title"><span class="dot watch"></span>值得关注（${safeInt(watchList.length, '0')}）</span>
              <span>仅含疑似信号或待核实线索，尚未升级为确认异常</span>
            </div>
            ${watchList.length
              ? `<div class="health-cards">${watchList.map(renderHealthCard).join('')}</div>`
              : '<div class="note" style="margin-top:0;">本周期内暂无「值得关注」项目。</div>'}
          </section>

          <section class="health-group" id="healthGroupClean">
            <div class="health-group-head">
              <span class="health-group-title"><span class="dot ok"></span>近期未发现明确问题（${safeInt(cleanList.length, '0')}）</span>
              ${cleanList.length > 4
                ? `<button type="button" class="link-accent" id="toggleAllCleanBtn">${state.health.showAllClean ? '收起列表' : `展开全部 ${safeInt(cleanList.length, '0')} 个项目`}</button>`
                : '<span>完整会话中未命中异常信号（不代表项目本身无缺陷）</span>'}
            </div>
            ${cleanList.length ? `
              <div class="health-clean-sheet">
                ${visibleClean.map((c) => {
                  const cm = HEALTH_COV_META[c.evidence_coverage] || HEALTH_COV_META.NONE;
                  return `
                    <div class="health-clean-row" data-project-key="${esc(c.project_key)}">
                      <div class="health-clean-left">
                        <strong>${esc(c.project_label)}</strong>
                        ${(c.providers || []).map((p) => `<span class="pill">${esc(HEALTH_PROV_ZH[p] || p)}</span>`).join('')}
                      </div>
                      <div class="health-clean-right">
                        <span>${safeInt(c.root_sessions_complete, '0')}/${safeInt(c.root_sessions_analyzed, '0')} 完整会话 · 0 异常</span>
                        <span class="pill ok">近期未发现明确问题</span>
                        <span class="pill ${cm.pill}">${esc(cm.zh)}</span>
                      </div>
                    </div>
                  `;
                }).join('')}
              </div>` : '<div class="note" style="margin-top:0;">本周期内暂无此类项目。</div>'}
          </section>

          ${unknownList.length ? `
            <section class="health-group" id="healthGroupInsufficient">
              <div class="health-group-head">
                <span class="health-group-title"><span class="dot"></span>尚无法判断 / 覆盖不足（${safeInt(unknownList.length, '0')}）</span>
                <span>会话均不完整或缺少时间戳，系统诚实拒绝给出正常结论</span>
              </div>
              <div class="health-cards">${unknownList.map(renderHealthCard).join('')}</div>
            </section>` : '<section class="health-group hidden" id="healthGroupInsufficient"></section>'}

          <div class="health-unscoped" id="healthUnscopedRow">
            <div>
              <strong>未归属项目（${safeInt(summary.unscoped_sessions_count, '0')} 个会话）</strong> ·
              纯对话问答或临时系统目录，严格隔离为 <code class="mono">UNSCOPED</code>，不混入具体仓库、不参与项目进化。
            </div>
            ${unscoped && (unscoped.flagged_sessions || []).length
              ? `<button type="button" class="btn" data-open-health-drawer="${esc(unscoped.project_key)}">查看未归属线索</button>`
              : '<span class="pill">UNSCOPED 隔离</span>'}
          </div>
        ` : ''}
      </main>
    `;

    const sel = $('healthDaysSelect');
    if (sel) {
      sel.onchange = () => {
        state.health.days = Number(sel.value || 7);
        const btn = $('runHealthAuditBtn');
        if (btn && !state.health.auditRunning) {
          btn.textContent = `立即运行 ${safeInt(state.health.days, '7')} 天体检`;
        }
      };
    }
    if ($('runHealthAuditBtn')) $('runHealthAuditBtn').onclick = () => runHealthAudit();
    if ($('rerunStaleAuditBtn')) $('rerunStaleAuditBtn').onclick = () => runHealthAudit();
    if ($('toggleCoverageManifestBtn')) {
      $('toggleCoverageManifestBtn').onclick = () => {
        state.health.showManifest = !state.health.showManifest;
        renderHealth(root);
      };
    }
    if ($('openManifestFromTruncBtn')) {
      $('openManifestFromTruncBtn').onclick = () => {
        state.health.showManifest = true;
        renderHealth(root);
      };
    }
    if ($('toggleAllCleanBtn')) {
      $('toggleAllCleanBtn').onclick = () => {
        state.health.showAllClean = !state.health.showAllClean;
        renderHealth(root);
      };
    }
    root.querySelectorAll('[data-open-health-drawer]').forEach((btn) => {
      btn.onclick = () => openHealthDrawer(btn.dataset.openHealthDrawer);
    });
    root.querySelectorAll('[data-card-drill-skey]').forEach((btn) => {
      btn.onclick = () => drilldownAuditSession({
        projectKey: btn.dataset.cardDrillPk,
        provider: btn.dataset.cardDrillProv,
        sessionKey: btn.dataset.cardDrillSkey,
        bundleSha: btn.dataset.cardDrillBsha,
        eventId: btn.dataset.cardDrillEid || null,
        allowDriftedLatest: false,
        triggerBtn: btn,
      });
    });
    root.querySelectorAll('[data-card-evolve]').forEach((btn) => {
      btn.onclick = async () => {
        pushReturnFrame('0. 体检');
        state.currentSurface = 'evolve';
        syncHeader();
        await loadEvolve().catch(() => {});
        renderSurface();
      };
    });

    if (opts.restoreScroll && Number.isInteger(state.nav.health?.scroll_top)) {
      requestAnimationFrame(() => window.scrollTo(0, state.nav.health.scroll_top));
    }
  }

  // ---------- Honest Empty Onboarding (Zero-Confusion 1-2-3 Flow) ----------
  function detectProviderFromContent(text, filename = '') {
    const fn = String(filename || '').toLowerCase();
    if (fn.endsWith('.agent-state.json')) return 'tracevista';
    const lines = String(text || '').split(/\r?\n/).map((l) => l.trim()).filter(Boolean).slice(0, 12);
    if (!lines.length) return null;
    try {
      const whole = JSON.parse(String(text || ''));
      if (whole && typeof whole === 'object') {
        if (Array.isArray(whole.states)) return 'tracevista';
        if (Array.isArray(whole.messages) && (typeof whole.sessionId === 'string' || typeof whole.projectHash === 'string')) return 'gemini_cli';
      }
    } catch (_) {}
    for (const ln of lines) {
      try {
        const obj = JSON.parse(ln);
        if (!obj || typeof obj !== 'object') continue;
        if (obj.type === 'session_meta' || obj.type === 'response_item' || obj.type === 'event_msg') return 'codex';
        if ((obj.type === 'USER_INPUT' || obj.type === 'PLANNER_RESPONSE' || obj.type === 'GENERIC') && typeof obj.source === 'string') return 'antigravity';
        if (obj.type === 'user/message' || obj.type === 'assistant/message' || obj.type === 'tool/call' || (obj.type === 'session' && 'delegationDepth' in obj)) return 'dsh';
        if (typeof obj.sessionId === 'string' || (obj.message && typeof obj.message === 'object' && typeof obj.message.role === 'string' && obj.type !== 'message')) return 'claude_code';
        if ((obj.type === 'session' && 'cwd' in obj) || (obj.type === 'message' && obj.message && typeof obj.message.role === 'string')) return 'pi';
      } catch (_) {}
    }
    return null;
  }

  function buildAnonymizedDemoSamples() {
    // 100% synthetic anonymized sessions (explicitly opt-in via button click, never auto-loaded!)
    const s1Root = [
      { type: 'user', uuid: 'du1', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:00Z', message: { role: 'user', content: '重构 auth 模块并核对发布检查脚本路径' } },
      { type: 'assistant', uuid: 'da1', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:05Z', message: { role: 'assistant', content: [
        { type: 'tool_use', id: 'demo_sub_1', name: 'Task', input: { prompt: '只读核查 src/auth.py 边界与单测覆盖', subagent_type: 'Explore' } },
        { type: 'tool_use', id: 'demo_bash_1', name: 'Bash', input: { command: 'cd ../release-scripts && ls' } },
      ] } },
      { type: 'user', uuid: 'du2', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:08Z', message: { role: 'user', content: [
        { type: 'tool_result', tool_use_id: 'demo_sub_1', is_error: false, content: '已核查 src/auth.py，未执行写入。' },
        { type: 'tool_result', tool_use_id: 'demo_bash_1', is_error: true, content: 'bash: cd: ../release-scripts: No such file or directory' },
      ] } },
      { type: 'assistant', uuid: 'da2', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:10Z', message: { role: 'assistant', content: [{ type: 'tool_use', id: 'demo_bash_2', name: 'Bash', input: { command: 'cd ../release-scripts && ls' } }] } },
      { type: 'user', uuid: 'du3', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:12Z', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'demo_bash_2', is_error: true, content: 'bash: cd: ../release-scripts: No such file or directory' }] } },
      { type: 'assistant', uuid: 'da3', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:14Z', message: { role: 'assistant', content: [{ type: 'tool_use', id: 'demo_bash_3', name: 'Bash', input: { command: 'cd ../release-scripts && ls' } }] } },
      { type: 'user', uuid: 'du4', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:16Z', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'demo_bash_3', is_error: true, content: 'bash: cd: ../release-scripts: No such file or directory' }] } },
      { type: 'assistant', uuid: 'da4', sessionId: 'demo_multi_01', timestamp: '2026-12-20T10:00:20Z', message: { role: 'assistant', content: [{ type: 'text', text: '已完成 auth 只读核查；发布脚本路径连续 3 次报错不存在。' }] } },
    ].map((x) => JSON.stringify(x)).join('\n') + '\n';

    const s1Sub = [
      { type: 'user', uuid: 'dsu1', sessionId: 'demo_multi_01', parentToolUseID: 'demo_sub_1', timestamp: '2026-12-20T10:00:06Z', message: { role: 'user', content: '只读核查 src/auth.py 边界与单测覆盖' } },
      { type: 'assistant', uuid: 'dsa1', sessionId: 'demo_multi_01', parentToolUseID: 'demo_sub_1', timestamp: '2026-12-20T10:00:07Z', message: { role: 'assistant', content: [{ type: 'text', text: '已确认 src/auth.py 边界清晰，无未授权写入。' }] } },
    ].map((x) => JSON.stringify(x)).join('\n') + '\n';

    const s2Root = [
      { type: 'user', uuid: 'd2u1', sessionId: 'demo_single_02', timestamp: '2026-12-20T11:00:00Z', message: { role: 'user', content: '检查部署预检脚本并确认目录存在' } },
      { type: 'assistant', uuid: 'd2a1', sessionId: 'demo_single_02', timestamp: '2026-12-20T11:00:03Z', message: { role: 'assistant', content: [{ type: 'tool_use', id: 'demo_b2', name: 'Bash', input: { command: 'cat ./scripts/preflight.sh' } }] } },
      { type: 'user', uuid: 'd2u2', sessionId: 'demo_single_02', timestamp: '2026-12-20T11:00:05Z', message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'demo_b2', is_error: true, content: 'cat: ./scripts/preflight.sh: No such file or directory' }] } },
      { type: 'assistant', uuid: 'd2a2', sessionId: 'demo_single_02', timestamp: '2026-12-20T11:00:08Z', message: { role: 'assistant', content: [{ type: 'text', text: '已汇报 ./scripts/preflight.sh 路径不存在。' }] } },
    ].map((x) => JSON.stringify(x)).join('\n') + '\n';

    return { s1Root, s1Sub, s2Root };
  }

  function renderEmptyOnboarding(root) {
    root.innerHTML = `
      <main class="work-page">
        <div class="empty-shell" id="emptyOnboarding">
          <div class="empty-eyebrow"><span class="pill blue">本地离线 · 0 Token · 默认零扫盘，仅在你主动授权后列清单</span></div>
          <h1 class="empty-title">扫描近 7 天项目会话，勾选即可 30 秒看清有没有跑偏</h1>
          <p class="empty-lead">PRC 会自动把散落的父子代理日志配对成完整任务（1 主 + N 子 Agent），由你挑选想复盘的几条导入；未勾选的绝不入库。</p>

          <div class="dropzone" id="emptyDropzone">
            <div class="dropzone-title">推荐方式：一键扫描近 7 天主流 Agent 会话并勾选导入</div>
            <div class="dropzone-sub">自动发现 Codex / Claude Code / Antigravity / DSH / Gemini CLI / Pi，或直接拖入单个日志文件。</div>
            <div class="dropzone-actions">
              <button type="button" class="btn-primary" id="emptyDiscoverBtn">扫描本机近 7 天会话（推荐）</button>
              <button type="button" class="btn" id="emptyGoHealthBtn">前往 0. 体检（按项目总览）</button>
              <button type="button" class="btn" id="emptyImportBtn">手动上传单个文件</button>
              <button type="button" class="btn" id="loadDemoSampleBtn">先载入匿名演示样例</button>
            </div>
          </div>

          <div class="pi-strip">
            <div class="pi-strip-left">
              <span><b>AI-Native 技能：</b>在 Claude / Codex / Orca 加载</span>
              <code class="cmd-snippet">skills/prc-review/SKILL.md</code>
            </div>
            <button type="button" class="btn" data-copy-text="python3 apps/console/discovery.py discover --days 7">复制发现命令</button>
          </div>

          <div class="pi-strip">
            <div class="pi-strip-left">
              <span><b>进阶 · Pi 1.10+ 实时自动录制（免手动导入）：</b></span>
              <code class="cmd-snippet">pi -e extensions/prc-pi/index.ts</code>
            </div>
            <button type="button" class="btn" data-copy-text="pi -e extensions/prc-pi/index.ts">复制命令</button>
          </div>
        </div>
      </main>
    `;

    $('emptyDiscoverBtn').onclick = () => openDiscoverModal(true);
    if ($('emptyGoHealthBtn')) {
      $('emptyGoHealthBtn').onclick = () => {
        state.currentSurface = 'health';
        syncHeader();
        renderSurface();
      };
    }
    $('emptyImportBtn').onclick = openImportModal;

    root.querySelectorAll('[data-copy-text]').forEach((btn) => {
      btn.onclick = () => {
        const txt = btn.dataset.copyText || '';
        navigator.clipboard?.writeText(txt).catch(() => {});
        const orig = btn.textContent;
        btn.textContent = '已复制 ✓';
        showToast(`已复制：${txt}`, 'ok');
        setTimeout(() => { btn.textContent = orig; }, 1200);
      };
    });

    // Drag-and-drop direct import into modal with full auto-detection
    const dz = $('emptyDropzone');
    dz.ondragover = (e) => { e.preventDefault(); dz.classList.add('dragover'); };
    dz.ondragleave = () => dz.classList.remove('dragover');
    dz.ondrop = async (e) => {
      e.preventDefault();
      dz.classList.remove('dragover');
      const files = Array.from(e.dataTransfer?.files || []);
      if (!files.length) return;
      openImportModal();
      const firstText = await files[0].text();
      $('importRawText').value = firstText;
      const detected = detectProviderFromContent(firstText, files[0].name);
      $('importProvider').value = detected || 'auto';
      syncImportProviderUi();
      showAutoDetectHint(detected);
      showToast(`已读入 ${files[0].name}，点击「验证并导入到 PRC」即可开始分析`, 'ok');
    };

    // Opt-in explicit anonymized sample loader (zero passive scan, clearly tagged sample_demo)
    $('loadDemoSampleBtn').onclick = async () => {
      const btn = $('loadDemoSampleBtn');
      btn.disabled = true;
      btn.textContent = '正在载入演示样例…';
      try {
        const { s1Root, s1Sub, s2Root } = buildAnonymizedDemoSamples();
        const r1 = await apiPost('/api/v1/import', {
          provider: 'claude_code',
          filename: 'demo_multi_agent.jsonl',
          content: s1Root,
          project_id: 'sample_demo',
          subagent_files: [{ filename: 'auth_auditor.jsonl', content: s1Sub }],
        });
        await apiPost('/api/v1/import', {
          provider: 'claude_code',
          filename: 'demo_single_agent.jsonl',
          content: s2Root,
          project_id: 'sample_demo',
          subagent_files: [],
        });
        await bootstrap(r1.source.source_id);
        showToast('已载入 2 份匿名演示样例（sample_demo）：现在可依次点开 1. Work / 2. Agents / 3. Trace / 4. Evolve 体验完整流程！', 'ok');
      } catch (err) {
        showToast(`载入演示样例失败：${err.message}`, 'err');
        btn.disabled = false;
        btn.textContent = '先载入匿名演示样例';
      }
    };
  }

  // ---------- Surface 1: Work (Frozen v5 SVG Flowchart + Accordion Story Rail) ----------
  function resolveDriftRecords(bundle, drift) {
    const records = bundle.trace?.records || [];
    if (!drift || drift.verdict !== 'DRIFT') return [];
    if (drift.anchor_event_id) {
      const exact = records.filter((r) => r.event_id === drift.anchor_event_id);
      if (exact.length) return exact;
    }
    const onLine = records.filter((r) => r.evidence?.line === drift.anchor_line);
    if (onLine.length <= 1) return onLine;
    const quote = String(drift.anchor_quote || '').trim();
    const field = String(drift.anchor_field || '').trim();
    const wantsFailure = String(drift.drift_type || '').toLowerCase().includes('failure') || String(drift.drift_type || '').toLowerCase().includes('loop');

    const matchesFieldType = (r) => {
      if (!field) return true;
      if (field === 'result_text') return r.type === 'tool_end' || r.type === 'subagent_result';
      if (field === 'text') return r.type === 'user_input' || r.type === 'assistant_message';
      if (field === 'dispatch_prompt') return r.type === 'subagent_dispatch';
      return r.snippet_field === field || (Array.isArray(r.evidence?.verbatim_fields) && r.evidence.verbatim_fields.includes(field));
    };

    const matchesQuote = (r) => {
      if (!quote) return true;
      if (typeof r.snippet !== 'string' || !r.snippet) return false;
      const snipClean = r.snippet.endsWith('…') ? r.snippet.slice(0, -1) : r.snippet;
      return r.snippet.includes(quote) || (snipClean.length >= 20 && quote.startsWith(snipClean));
    };

    let narrowed = onLine.filter((r) => matchesFieldType(r) && matchesQuote(r));
    if (wantsFailure && narrowed.length > 1) {
      const errOnly = narrowed.filter((r) => r.is_error === true);
      if (errOnly.length) narrowed = errOnly;
    }
    return narrowed.length ? narrowed : onLine;
  }

  function renderWorkSvg(stages, selStageId, drift, filterPivots) {
    const visible = [];
    if (!filterPivots) {
      stages.forEach((st, i) => visible.push({ type: 'stage', st, idx: i }));
    } else {
      let buf = 0;
      stages.forEach((st, i) => {
        if (st.move === 'pivot' || st.error_count > 0) {
          if (buf > 0) { visible.push({ type: 'fold', count: buf }); buf = 0; }
          visible.push({ type: 'stage', st, idx: i });
        } else {
          buf += 1;
        }
      });
      if (buf > 0) visible.push({ type: 'fold', count: buf });
    }

    if (!visible.some((v) => v.type === 'stage')) return '';

    const pastels = ['#f4e4dc', '#e1efe2', '#e1ebf7', '#ece4f6', '#f4ebd9'];
    const kindLabels = { request: '目标', action: '执行', subagent_wave: '子代理波次', outcome: '输出', followup: '追问' };
    const nodeW = 212, foldW = 116, gap = 38, padX = 18, yMain = 22, nodeH = 64;
    let curX = padX;
    const pos = new Map();
    const items = visible.map((v) => {
      const w = v.type === 'fold' ? foldW : nodeW;
      const x = curX;
      curX += w + gap;
      if (v.type === 'stage') pos.set(v.idx, { x, y: yMain, w, h: nodeH });
      return { ...v, x, w };
    });

    const pivotIdx = stages.findIndex((s) => s.move === 'pivot');
    const hasReworkEdge = drift?.verdict === 'DRIFT' && pivotIdx > 0 && pos.has(pivotIdx) && pos.has(pivotIdx - 1);
    const totalW = Math.max(660, curX - gap + padX);
    const totalH = yMain + nodeH + (hasReworkEdge ? 64 : 24);

    const clipDefs = items
      .filter((it) => it.type === 'stage')
      .map((it) => `<clipPath id="w-clip-${it.idx}"><rect x="${it.x + 10}" y="${yMain + 4}" width="${it.w - 20}" height="${nodeH - 8}" rx="4"/></clipPath>`)
      .join('');

    const out = [];
    // Explicit pixel width inside `.flow-scroll { overflow-x: auto }` guarantees 6–7 stage runs stay 1:1 readable!
    out.push(`<svg viewBox="0 0 ${totalW} ${totalH}" width="${totalW}" height="${totalH}" style="display:block;min-width:${totalW}px;">`);
    out.push(`<defs>
      <marker id="w-ok" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="5.5" markerHeight="5.5" orient="auto"><path d="M0 1 L7 4 L0 7 z" fill="#b8b5aa"/></marker>
      <marker id="w-drift" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="5.5" markerHeight="5.5" orient="auto"><path d="M0 1 L7 4 L0 7 z" fill="#cf2d56"/></marker>
      ${clipDefs}
    </defs>`);

    for (let i = 0; i < items.length - 1; i++) {
      const a = items[i], b = items[i + 1];
      out.push(`<line x1="${a.x + a.w + 2}" y1="${yMain + nodeH / 2}" x2="${b.x - 5}" y2="${yMain + nodeH / 2}" stroke="#c8c5ba" stroke-width="1.4" marker-end="url(#w-ok)"/>`);
    }

    if (hasReworkEdge) {
      const fp = pos.get(pivotIdx), tp = pos.get(pivotIdx - 1);
      const fx = fp.x + fp.w / 2, tx = tp.x + tp.w / 2, sy = fp.y + fp.h + 2, ay = fp.y + fp.h + 38;
      const rwLabel = excerpt(drift.drift_type ? `漂移拐点 · ${drift.drift_type}` : '检测到漂移与返工', 36);
      out.push(`<path d="M ${fx} ${sy} C ${fx} ${ay}, ${tx} ${ay}, ${tx} ${sy + 4}" fill="none" stroke="#cf2d56" stroke-width="1.5" stroke-dasharray="4 3" marker-end="url(#w-drift)"/>`);
      out.push(`<text x="${(fx + tx) / 2}" y="${ay + 15}" text-anchor="middle" font-size="11.5" font-weight="500" fill="#cf2d56">${esc(rwLabel)}</text>`);
    }

    items.forEach((it) => {
      if (it.type === 'fold') {
        const fy = yMain + 16;
        out.push(`<g data-unfold="1" style="cursor:pointer"><rect x="${it.x}" y="${fy}" width="${it.w}" height="32" rx="16" fill="#fafaf7" stroke="#d8d6ce" stroke-width="1" stroke-dasharray="3 2"/><text x="${it.x + it.w / 2}" y="${fy + 20}" text-anchor="middle" font-size="11.5" fill="#6e6c63">+${safeInt(it.count, '0')} 常规阶段</text></g>`);
      } else {
        const st = it.st;
        const isDrift = st.move === 'pivot';
        const isSel = st.stage_id === selStageId;
        const bg = isDrift ? '#fceef2' : pastels[it.idx % pastels.length];
        const stroke = isSel ? '#22231e' : (isDrift ? '#eab0c0' : '#dddad0');
        const sw = isSel ? 2 : 1;
        const label = `${safeInt(st.order)}. ${truncateVisual(st.title, 19)}`;
        const sub = `${kindLabels[st.kind] || st.kind} · L${safeInt(st.line_start)}–L${safeInt(st.line_end)}${st.error_count ? ` · ${safeInt(st.error_count, '0')} 错` : ''}`;
        out.push(`<g data-stage-id="${esc(st.stage_id)}" style="cursor:pointer">
          <title>${esc(`${safeInt(st.order)}. ${st.title}`)}</title>
          <rect x="${it.x}" y="${yMain}" width="${it.w}" height="${nodeH}" rx="10" fill="${bg}" stroke="${stroke}" stroke-width="${sw}"/>
          <g clip-path="url(#w-clip-${it.idx})">
            <text x="${it.x + it.w / 2}" y="${yMain + 26}" text-anchor="middle" font-size="13" font-weight="600" fill="${isDrift ? '#9c1b3d' : '#22231e'}">${esc(label)}</text>
            <text x="${it.x + it.w / 2}" y="${yMain + 46}" text-anchor="middle" font-size="11" fill="${isDrift ? '#b43254' : '#6e6c63'}">${esc(sub)}</text>
          </g>
        </g>`);
      }
    });
    out.push('</svg>');
    return out.join('');
  }

  function renderWork(root) {
    const b = state.bundle;
    const w = b.work;
    const d = w.drift || {};
    const stages = w.stages || [];
    const filterPivots = state.nav.work.filter_mode === 'pivots';
    const ag = b.agents || {};
    const agentsById = new Map((ag.agents || []).map((a) => [a.agent_id, a]));
    const selStage = stages.find((s) => s.stage_id === state.nav.work.stage_id) || stages[0] || null;
    if (selStage) state.nav.work.stage_id = selStage.stage_id;

    // Check if any pending Evolve proposal references the current run/source
    const pendingProposals = state.evolve?.pending_proposals || [];
    const linkedProposal = pendingProposals.find((p) =>
      (p.evidence_refs || []).some((ref) => ref.source_id === state.nav.source_id || ref.run_id === state.nav.run_id)
    ) || null;

    const verdictPill = d.verdict === 'DRIFT'
      ? '<span class="pill fail">检测到漂移</span>'
      : (d.verdict === 'NO_DRIFT' ? '<span class="pill ok">无漂移</span>' : '<span class="pill amber">证据不足</span>');
    const statusPill = w.outcome?.aborted
      ? '<span class="pill amber">已中断</span>'
      : `<span class="pill">${esc(w.run_status)}</span>`;

    const svgHtml = stages.length ? renderWorkSvg(stages, selStage?.stage_id, d, filterPivots) : '';
    const agentCountLabel = ag.mode === 'multi_agent'
      ? `看全部 ${(ag.agents || []).length} 个子 Agent 空间分工 →`
      : '查看单 Agent 4 段取证 →';

    root.innerHTML = `
      <main class="work-page">
        <div class="work-head">
          <div>
            <h1>${esc(w.initial_goal)}</h1>
            <p class="work-journey">${esc(d.summary || '基于规范事件投影自动分段，点击任一阶段展开本波子 Agent 与 Trace 证据。')}</p>
            <div class="work-meta-pills">
              ${verdictPill}
              ${statusPill}
              <span class="pill">结果核验：${w.outcome?.verified_outcome ? '已独立复验' : '未独立复验'}</span>
              <span class="pill blue">${esc(b.source?.provider || 'unknown')} · ${safeInt(b.trace?.record_count, '0')} 事件 → ${stages.length} 阶段</span>
            </div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            <button type="button" class="btn ${filterPivots ? 'active' : ''}" id="togglePivotFilterBtn">
              <span class="dot ${filterPivots ? 'fail' : ''}"></span>
              ${filterPivots ? '已折叠常规阶段 · 显示全部' : '只看跑偏与拐点'}
            </button>
            <button type="button" class="btn" id="workToAgentsBtn">${esc(agentCountLabel)}</button>
            <button type="button" class="btn" id="workToTraceBtn">完整 Trace →</button>
          </div>
        </div>

        <section class="flow-card">
          ${stages.length === 0 ? `
            <div class="drift-callout neutral" id="workInsufficientNotice">
              <strong>证据不足（0 有效阶段）</strong>
              <div class="muted" style="margin-top:4px;font-size:13px;">该运行仅包含元数据或无实质执行事件，PRC 拒绝编造阶段与成功结论。</div>
            </div>
          ` : (!svgHtml ? `
            <div class="drift-callout neutral" id="workNoPivotMatch">
              <div class="drift-callout-top">
                <strong>当前运行无匹配漂移或拐点</strong>
                <button type="button" class="btn" data-unfold="1">显示全部 ${stages.length} 个阶段</button>
              </div>
              <div class="muted" style="margin-top:4px;font-size:13px;">未观测到被判定为 pivot 或包含工具报错的阶段。</div>
            </div>
          ` : `
            <div class="flow-scroll" id="workTimeline">${svgHtml}</div>
          `)}

          ${d.verdict === 'DRIFT' && d.anchor_quote ? `
            <div class="drift-callout" id="workDriftAnchor">
              <div class="drift-callout-top">
                <strong>逐字漂移证据（L1 核验=${d.anchor_verified ? '通过' : '未通过'} · ${esc(d.source)}）</strong>
                <button type="button" class="link-accent" id="jumpDriftTraceBtn">在 Trace 定位 L${safeInt(d.anchor_line)} →</button>
              </div>
              <div class="muted mono" style="font-size:11.5px;margin-top:4px;">pivot_line=L${safeInt(d.pivot_line ?? d.anchor_line)} · anchor=L${safeInt(d.anchor_line)}.${esc(d.anchor_field)}</div>
              <pre class="drift-quote-pre">${esc(d.anchor_quote)}</pre>
            </div>
          ` : ''}

          <div class="flow-foot">
            <div class="legend">
              <span class="leg"><span class="swatch drift"></span>跑偏 / 拐点阶段</span>
              <span class="leg">点击阶段节点展开故事线与本波子 Agent，一键下钻 4 段取证</span>
            </div>
            ${linkedProposal ? `<button type="button" class="btn-primary" id="workToEvolveBtn" data-jump-evolve="${esc(linkedProposal.proposal_hash)}">该摩擦已进入 Dreaming 提案 · 去 Evolve 拍板 →</button>` : ''}
          </div>
        </section>

        ${stages.length ? `
          <div class="story-bar">
            <span>阶段故事线（点选单阶段展开，点击子 Agent 卡片直跳 2. Agents 内部取证）</span>
            <span>当前选中：第 ${selStage ? safeInt(selStage.order) : '-'} 阶段 · ${esc(selStage?.title || '')}</span>
          </div>
          <div class="story-sheet" id="workStorySheet">
            ${stages.map((st) => {
              const open = selStage && st.stage_id === selStage.stage_id;
              const isDrift = st.move === 'pivot';
              const stageAgents = (st.agent_ids || []).map((aid) => agentsById.get(aid)).filter(Boolean);
              const moveText = isDrift ? '跑偏 · 拐点' : (st.error_count ? `${safeInt(st.error_count, '0')} 处报错` : `L${safeInt(st.line_start)}–L${safeInt(st.line_end)}`);
              return `
                <div class="story-row ${open ? 'open' : ''} ${isDrift ? 'drift' : ''}">
                  <button type="button" class="story-btn" data-stage-id="${esc(st.stage_id)}" aria-expanded="${open ? 'true' : 'false'}">
                    <span class="s-num">${safeInt(st.order)}</span>
                    <span><span class="s-title">${esc(st.title)}</span><span class="s-take">${safeInt(st.event_count, '0')} 条记录${st.file_paths?.length ? ` · 改动 ${st.file_paths.length} 文件` : ''}</span></span>
                    <span class="s-move ${isDrift ? 'drift' : ''}">${esc(moveText)}</span>
                  </button>
                  ${open ? `
                    <div class="story-detail" id="workStageDetail">
                      <div class="story-meta">
                        <div>Turn 槽位：<span class="mono">${esc((st.turn_occurrence_ids || []).join(', ') || '无')}</span></div>
                        <div>涉及文件：<span class="mono">${esc((st.file_paths || []).join(', ') || '无文件改动')}</span></div>
                      </div>
                      <div class="story-actions">
                        <button type="button" class="btn" id="stageToTraceBtn">${(st.event_ids || []).length < Number(st.event_count || 0) ? `查看本阶段前 ${(st.event_ids || []).length} / ${safeInt(st.event_count, '0')} 条 Trace 记录 →` : `查看本阶段 Trace 记录 (${(st.event_ids || []).length}) →`}</button>
                      </div>
                      ${stageAgents.length ? `
                        <div class="agent-chips">
                          ${stageAgents.map((a) => {
                            const st2 = a.inspector?.stage_02_observed_actions || {};
                            const preview = a.inspector?.stage_01_dispatch?.dispatch_prompt || a.inspector?.stage_03_outcome?.last_agent_message || '';
                            return `
                              <button type="button" class="a-chip" data-jump-agent="${esc(a.agent_id)}">
                                <div class="a-chip-top">
                                  <strong class="mono">${esc(a.agent_id)}</strong>
                                  ${st2.failed_commands > 0 ? `<span class="pill fail">${safeInt(st2.failed_commands, '0')} 次报错</span>` : `<span class="pill blue">${safeInt(st2.commands, '0')} 命令</span>`}
                                </div>
                                <div class="a-chip-path">${esc(a.dispatch_intent)} · auth=${esc(a.authorization_boundary)}</div>
                                <div class="a-chip-quote">${esc(preview || '派发正文缺失/加密，进入 Agents 核对 4 段原生取证。')}</div>
                                <div class="a-chip-go">进入 Agents 展开 4 段原生取证 →</div>
                              </button>`;
                          }).join('')}
                        </div>
                      ` : ''}
                    </div>
                  ` : ''}
                </div>`;
            }).join('')}
          </div>
        ` : ''}
      </main>
    `;

    $('togglePivotFilterBtn').onclick = () => {
      state.nav.work.filter_mode = filterPivots ? 'all' : 'pivots';
      renderSurface();
    };
    $('workToAgentsBtn').onclick = () => jumpToAgents({ fromLabel: 'Work 流程图' });
    $('workToTraceBtn').onclick = () => jumpToTrace({ fromLabel: 'Work 流程图' });
    if ($('workToEvolveBtn') && linkedProposal) {
      $('workToEvolveBtn').onclick = () => jumpToEvolveProposal(linkedProposal.proposal_hash, 'Work 流程图');
    }
    if ($('jumpDriftTraceBtn')) {
      $('jumpDriftTraceBtn').onclick = () => {
        const matches = resolveDriftRecords(b, d);
        if (matches.length === 1) {
          const rec = matches[0];
          jumpToTrace({
            eventId: rec.event_id,
            agentId: rec.agent_id || '',
            stageEventIds: [rec.event_id],
            stageLabel: `漂移锚点 L${safeInt(d.anchor_line)}`,
            fromLabel: 'Work 漂移拐点',
          });
        } else if (matches.length > 1) {
          jumpToTrace({
            eventId: null,
            stageEventIds: matches.map((m) => m.event_id),
            stageLabel: `漂移锚点 L${safeInt(d.anchor_line)} (${matches.length} 候选)`,
            disambigNote: `行 L${safeInt(d.anchor_line)} 存在 ${matches.length} 条记录，因存在歧义未预选单条，请核对下方全部候选事件。`,
            fromLabel: 'Work 漂移拐点',
          });
        } else {
          showToast('未在当前 Trace 中定位到唯一锚点记录，请直接核对完整 Trace。', 'err');
        }
      };
    }
    if ($('stageToTraceBtn') && selStage) {
      $('stageToTraceBtn').onclick = () => jumpToTrace({
        eventId: selStage.event_ids?.[0] || null,
        stageEventIds: selStage.event_ids || null,
        stageLabel: `Work 阶段 ${safeInt(selStage.order)}`,
        fromLabel: `Work 阶段 ${safeInt(selStage.order)}`,
      });
    }
    root.querySelectorAll('[data-stage-id]').forEach((el) => {
      el.onclick = () => {
        state.nav.work.stage_id = el.dataset.stageId;
        renderSurface();
      };
    });
    root.querySelectorAll('[data-unfold]').forEach((el) => {
      el.onclick = () => {
        state.nav.work.filter_mode = 'all';
        renderSurface();
      };
    });
    root.querySelectorAll('[data-jump-agent]').forEach((btn) => {
      btn.onclick = () => jumpToAgents({ agentId: btn.dataset.jumpAgent, fromLabel: 'Work 阶段' });
    });
  }

  // ---------- Surface 2: Agents (Frozen v5 3-Column PRC / FIELD + Single-Agent Honest Mode) ----------
  function zoneDotClass(z) {
    if (z.is_unclassified) return 'unclassified';
    const k = String(z.zone_id || '').toLowerCase();
    if (k.includes('research') || k.includes('read')) return 'research';
    if (k.includes('audit') || k.includes('review')) return 'audit';
    return 'delivery';
  }

  function renderAgents(root, { skipAutoFit = false } = {}) {
    const b = state.bundle;
    const ag = b.agents;
    const allRecs = b.trace?.records || [];

    // Honest Single-Agent Mode (`agents=[]`) using v5 colored forensic blocks
    if (ag.mode === 'single_agent') {
      const s = ag.single_agent_inspector;
      const devPill = s.deviation !== 'NONE'
        ? `<span class="pill fail">${esc(s.deviation)}</span>`
        : '<span class="pill ok">未观测到确定性偏离</span>';
      const failedCmds = allRecs.filter((r) => r.type === 'tool_end' && r.is_error === true);

      root.innerHTML = `
        <main class="work-page">
          <div class="work-head">
            <div>
              <h1>Agents · 单代理运行</h1>
              <p class="work-journey">该运行未观测到子代理派发，原生 <code class="mono">agents=[]</code> 保持空数组诚实语义；下方展示单 Agent 4 段式原生取证链路。</p>
            </div>
            <div style="display:flex;gap:8px;align-items:center;">
              <span class="pill blue">mode: single_agent</span>
              ${devPill}
            </div>
          </div>

          <section class="single-agent-card" id="singleAgentPanel">
            <div class="iblock">
              <h3><span>01 · 用户请求与授权边界</span><span class="pill blue">auth=${esc(s.stage_01_request_and_constraints.authorization_boundary)}</span></h3>
              <div class="quote">${esc(s.stage_01_request_and_constraints.request?.text || '未记录初始用户输入')}</div>
            </div>
            <div class="iblock">
              <h3><span>02 · 实际观测动作</span><span class="pill blue">命令 ${safeInt(s.stage_02_observed_actions.commands, '0')}（失败 ${safeInt(s.stage_02_observed_actions.failed_commands, '0')}）· 改动 ${safeInt(s.stage_02_observed_actions.file_changes_count, '0')}</span></h3>
              ${failedCmds.length ? `
                <div class="step-list" style="margin-bottom:10px;">
                  ${failedCmds.slice(0, 4).map((fc) => `
                    <button type="button" class="step-btn fail" data-open-ev="${esc(fc.event_id)}">
                      <span class="step-num">×</span>
                      <span class="step-txt">
                        <strong>命令失败 ${Number.isInteger(fc.exit_code) ? `(exit ${safeInt(fc.exit_code)})` : ''} · L${safeInt(fc.evidence?.line)}</strong>
                        <small>${esc(excerpt(fc.snippet, 120))}</small>
                      </span>
                    </button>`).join('')}
                </div>` : ''}
              <div class="note">${(s.stage_02_observed_actions.file_changes || []).map((f) => `${esc(f.file_op)} ${esc(f.file_path)} [${esc(f.file_evidence_level)}]`).join('<br/>') || '未观测到文件改动。'}</div>
            </div>
            <div class="iblock">
              <h3><span>03 · 最后回复（≠ 已验证完成）</span><span class="pill amber">${esc(s.stage_03_last_message.epistemic_notice)}</span></h3>
              <div class="quote">${esc(s.stage_03_last_message.message?.text || '无助手最终文本输出')}</div>
              <div class="note">认知边界：最后一条原生回复 ≠ 已验证完成。</div>
            </div>
            <div class="iblock">
              <h3><span>04 · Trace 支撑记录</span><button type="button" class="link-accent" id="singleToTraceBtn">在 Trace 核对全部 ${safeInt(s.stage_04_trace_evidence.event_count, '0')} 条记录 →</button></h3>
              <div class="kv-row"><span>Turn 槽位</span><span class="mono">${esc((s.stage_04_trace_evidence.turn_occurrence_ids || []).join(', ') || '无')}</span></div>
            </div>
          </section>
        </main>
      `;
      $('singleToTraceBtn').onclick = () => jumpToTrace({ fromLabel: 'Agents 单代理取证' });
      root.querySelectorAll('[data-open-ev]').forEach((btn) => {
        btn.onclick = () => openEventDetailModal(btn.dataset.openEv);
      });
      return;
    }

    // Multi-Agent Full-Bleed 3-Column PRC / FIELD Workspace
    const agents = ag.agents || [];
    const zones = ag.zones || [];
    const byId = new Map(agents.map((a) => [a.agent_id, a]));
    if (!state.nav.agents.agent_id || (state.nav.agents.agent_id !== '__root__' && !byId.has(state.nav.agents.agent_id))) {
      state.nav.agents.agent_id = agents[0]?.agent_id || '__root__';
    }
    const selId = state.nav.agents.agent_id;
    const selAgent = selId === '__root__' ? null : byId.get(selId);
    const scene = state.nav.agents.scene || 'map';
    const searchQ = (state.nav.agents.search || '').trim().toLowerCase();

    const filteredAgents = agents.filter((a) => {
      if (!searchQ) return true;
      const hay = `${a.agent_id} ${a.dispatch_intent} ${a.inspector?.stage_01_dispatch?.dispatch_prompt || ''} ${a.inspector?.stage_03_outcome?.last_agent_message || ''}`.toLowerCase();
      return hay.includes(searchQ);
    });

    // Compute exact Root -> Zones SVG spatial geometry (1:1 v5 canvas math)
    const zoneCount = Math.max(1, zones.length);
    const zoneW = zoneCount === 1 ? 490 : 344;
    const gap = 26;
    const zonesTotalW = zoneCount * zoneW + (zoneCount - 1) * gap;
    const stageW = Math.max(zoneCount === 1 ? 560 : 820, zonesTotalW + 64);
    const zonesLeft = Math.round((stageW - zonesTotalW) / 2);
    const rootLeft = Math.round((stageW - 390) / 2);
    const zoneCenters = zones.map((_, i) => zonesLeft + i * (zoneW + gap) + zoneW / 2);
    const maxCards = Math.max(1, ...zones.map((z) => (z.agent_ids || []).length));
    const stageH = 260 + 130 + maxCards * 124;
    const rx = rootLeft + 195;
    const lineagePaths = zoneCenters.map((cx) => `<path d="M ${rx} 164 C ${rx} 190, ${cx} 182, ${cx} 206"/><circle cx="${cx}" cy="206" r="3.5" fill="#7aa6ba"/>`).join('');

    const rootRecs = allRecs.filter((r) => r.agent_id === 'root');
    const rootFails = rootRecs.filter((r) => r.type === 'tool_end' && r.is_error === true).length;

    function explainUnclassifiedAgent(a) {
      const st1 = a.inspector.stage_01_dispatch || {};
      const isEnc = st1.dispatch_status === 'PROVIDER_ENCRYPTED';
      const hasConf = Boolean(a.has_native_conflict || st1.has_native_conflict);
      const dispPresent = Boolean(a.dispatch_present || st1.dispatch_present);
      if (isEnc && dispPresent && hasConf) {
        return '保存的派发指令已加密，且父子会话的关联记录存在冲突；目前可查看它实际留下的执行记录。';
      }
      if (isEnc && dispPresent) {
        return '保存的派发指令已被工具加密，暂时无法确认主 Agent 当初分配了什么任务；目前可查看它实际留下的执行记录。';
      }
      if (!dispPresent && hasConf) {
        return '未找到能与该子代理可靠对应的派发正文，且父子关联记录存在冲突；目前可查看它实际留下的执行记录。';
      }
      if (!dispPresent) {
        return '未找到能与该子代理对应的明文派发指令，因此系统不猜测岗位；目前可查看它实际留下的执行记录。';
      }
      return '缺少明文派发记录，暂时无法确认它被分配了什么任务；目前可查看它实际留下的执行记录。';
    }

    function plainZoneTitle(z) {
      if (z.is_unclassified) return '暂时无法自动归岗的子代理';
      if (z.role === 'RESEARCH_EVIDENCE') return '研究与证据收集';
      if (z.role === 'IMPLEMENTATION') return '实现与代码写入';
      if (z.role === 'REVIEW_ACCEPTANCE') return '独立审阅与验收';
      if (z.role === 'UNSPECIFIED_PLAINTEXT') return '已读到派发指令（待细化归类）';
      return z.label || '工作区';
    }

    function plainAuthLabel(auth) {
      if (auth === 'read_only') return '只读';
      if (auth === 'write_scoped') return '允许修改';
      return '无法确认';
    }

    function plainDeviationBadge(a) {
      if (a.deviation && a.deviation !== 'NONE') {
        const label = a.deviation === 'UNAUTHORIZED_WRITE' ? '疑似越权写入' : '自述与报错矛盾';
        return `<span class="pill fail">${esc(label)}</span>`;
      }
      if (a.deviation_status === 'INSUFFICIENT_EVIDENCE' || a.must_be_unclassified) {
        return '<span class="pill amber">缺少偏离判断依据</span>';
      }
      return '<span class="pill">未观测到确定性偏离</span>';
    }

    const zonesHtml = zones.map((z) => {
      const zAgents = (z.agent_ids || []).map((aid) => byId.get(aid)).filter(Boolean);
      const cardsHtml = zAgents.map((a) => {
        const st1 = a.inspector.stage_01_dispatch;
        const st2 = a.inspector.stage_02_observed_actions;
        const st3 = a.inspector.stage_03_outcome;
        const obsCount = safeInt(st2.tool_results_count ?? st2.commands, '0');
        const obsWrites = safeInt(st2.observed_writes_count ?? st2.file_changes_count, '0');
        const actLine = st2.observed_messages?.[0]?.text || st3.last_agent_message || '';
        const prev = st1.dispatch_prompt
          ? st1.dispatch_prompt
          : (actLine ? `观察到的活动：${actLine}` : explainUnclassifiedAgent(a));
        const isSel = selId === a.agent_id;
        const hasDev = a.deviation && a.deviation !== 'NONE';
        const statusPill = a.must_be_unclassified
          ? '<span class="pill amber" style="margin-left:auto">待确认任务</span>'
          : '<span class="pill purple" style="margin-left:auto">已归岗</span>';
        const subMeta = a.must_be_unclassified
          ? (a.has_native_conflict ? '派发指令不可读 · 关联记录存在冲突' : '缺少明文派发指令 · 仅展示实际执行记录')
          : `权限：${plainAuthLabel(a.authorization_boundary)}`;
        return `
          <button type="button" class="node ${isSel ? 'sel' : ''} ${hasDev ? 'deviant' : ''}" data-select-agent="${esc(a.agent_id)}">
            <span class="topline">
              <strong class="mono">${esc(a.agent_id)}</strong>
              ${statusPill}
            </span>
            <span class="path-tag">${esc(subMeta)}</span>
            <span class="desc">${esc(excerpt(prev, 96))}</span>
            <span class="node-bottom">
              <span class="pill blue">${obsCount} 条工具结果</span>
              ${st2.failed_commands > 0 ? `<span class="pill fail">${safeInt(st2.failed_commands, '0')} 次报错</span>` : ''}
              <span class="pill">${Number(obsWrites) > 0 ? `${obsWrites} 项改动记录` : '无确认改动记录'}</span>
              ${hasDev ? '<span class="pill fail">偏离</span>' : ''}
              <span class="spacer"></span><small>查看记录 →</small>
            </span>
          </button>`;
      }).join('');
      return `
        <section class="zone ${z.is_unclassified ? 'unclassified' : ''}" style="width:${zoneW}px">
          <div class="zh">
            <i class="gdot ${zoneDotClass(z)}"></i>
            <h3>${esc(plainZoneTitle(z))}</h3>
            <span class="count">${zAgents.length} 个子代理</span>
          </div>
          <p class="zsub">${z.is_unclassified ? '未读到主 Agent 下发的明文任务说明，因此系统不猜测岗位；下面展示它们实际留下的工具与对话记录。' : '基于派发明文与结构化权限特征推导的工作区域（DERIVED ≠ NATIVE）。'}</p>
          <div>${cardsHtml}</div>
          <div class="zfoot">${z.is_unclassified ? '点击任意卡片可在右侧查看实际活动与技术细节' : '分组依据：派发明文 + 实测动作'}</div>
        </section>`;
    }).join('');

    const inspectHeadHtml = selAgent ? `
      <div class="inspect-top">
        <span class="pill ${selAgent.must_be_unclassified ? 'amber' : 'blue'}">${selAgent.must_be_unclassified ? '暂时无法确认任务' : '已读取派发明文'}</span>
        <span class="muted" style="font-size:11px;">权限：${esc(plainAuthLabel(selAgent.authorization_boundary))}</span>
        ${plainDeviationBadge(selAgent)}
      </div>
      <h2 class="mono">${esc(selAgent.agent_id)}</h2>
      <div class="inspect-sub">${selAgent.must_be_unclassified ? '未猜测岗位 · 以下优先展示实际观察到的执行活动' : `${esc(selAgent.dispatch_intent)} · 非验证通过判定`}</div>
    ` : `
      <div class="inspect-top">
        <span class="pill blue">ROOT · NATIVE</span>
        <span class="mono muted" style="font-size:11px;">${esc(b.source?.provider || 'unknown')}</span>
      </div>
      <h2>Root Agent / 主编排</h2>
      <div class="inspect-sub">原生根编排 · ${agents.length} 个子代理 · ${rootRecs.length} 条根记录</div>
    `;

    const inspectBodyHtml = selAgent ? renderChildInspectorHtml(selAgent, allRecs) : renderRootInspectorHtml(b, rootRecs, agents);

    root.innerHTML = `
      <div class="agents-app">
        <div class="agents-main">
          <aside class="rail">
            <div class="rail-head">
              <h2>Agent Field</h2>
              <div class="sub">真实父子血缘 × 4 段原生取证</div>
              <label class="searchbox">
                <svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="#6e6c63" stroke-width="1.6" aria-hidden="true"><circle cx="7" cy="7" r="4.5"/><path d="M10.5 10.5L14 14"/></svg>
                <input id="agentSearchInput" value="${esc(state.nav.agents.search || '')}" placeholder="搜索子 Agent / 意图 / 文本" />
              </label>
            </div>
            <div class="rail-scroll">
              <div class="seclabel">视图</div>
              <button type="button" class="navitem ${scene === 'map' ? 'active' : ''}" data-agent-scene="map"><strong>工作地图</strong></button>
              <button type="button" class="navitem ${scene === 'lineage' ? 'active' : ''}" data-agent-scene="lineage"><strong>原生血缘（${agents.length + 1}）</strong></button>
              <div class="seclabel"><span>自动推导工作区</span><span class="pill purple">DERIVED</span></div>
              ${zones.map((z) => `
                <button type="button" class="navitem" data-jump-zone="${esc(z.zone_id)}">
                  <i class="gdot ${zoneDotClass(z)}"></i>
                  <strong style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(plainZoneTitle(z))}</strong>
                  <small>${(z.agent_ids || []).length}</small>
                </button>`).join('')}
              <div class="seclabel"><span>子代理清单</span><span class="pill blue">${filteredAgents.length}</span></div>
              <button type="button" class="miniitem ${selId === '__root__' ? 'active' : ''}" data-select-agent="__root__">
                <span>Root 主编排</span><span class="mini-sub">root</span>
              </button>
              ${filteredAgents.map((a) => `
                <button type="button" class="miniitem ${selId === a.agent_id ? 'active' : ''}" data-select-agent="${esc(a.agent_id)}">
                  <span class="mono">${esc(a.agent_id)}</span>
                  <span class="mini-sub">${a.must_be_unclassified ? '待确认任务' : esc(a.dispatch_intent)}</span>
                </button>`).join('')}
            </div>
            <div class="rail-foot">
              基于已注册规范事件投影，已剥离全部隐藏推理。<b>DERIVED ≠ NATIVE</b>。
            </div>
          </aside>

          <section class="field-ws">
            <div class="field-head">
              <div>
                <h2>${scene === 'lineage' ? `原生父子血缘 · ${agents.length + 1} 身份` : '谁被派去做什么？'}</h2>
                <p>${scene === 'lineage' ? '严格来自规范事件 lineage 链路字段，不编造未证实父子关系。' : `${esc(b.work?.initial_goal || '')} · 点击任一 Agent 在右侧展开 4 段式取证。`}</p>
              </div>
              <div class="toolbar">
                <span class="pill blue">${agents.length + 1} 个 Agent · ${safeInt(ag.unclassified_count, '0')} 待确认任务</span>
                <button type="button" class="btn" id="fitBtn">适配画布</button>
                <button type="button" class="btn ${scene === 'lineage' ? 'active' : ''}" id="lineageBtn">原生血缘</button>
              </div>
            </div>
            <div class="field-body">
              <div class="canvaswrap ${scene === 'lineage' ? 'hidden' : ''}" id="agentsMapViewport">
                <div class="stage" id="agentsMapCanvas" style="width:${stageW}px;height:${stageH}px;transform:translate(${Number(state.nav.agents.pan_x) || 0}px, ${Number(state.nav.agents.pan_y) || 0}px) scale(${Number(state.nav.agents.zoom) || 0.9});">
                  <svg class="lineage" viewBox="0 0 ${stageW} ${stageH}" width="${stageW}" height="${stageH}">
                    <g stroke="#9ebdce" stroke-width="1.8" fill="none" stroke-dasharray="5 5">${lineagePaths}</g>
                  </svg>
                  <button type="button" class="rootnode ${selId === '__root__' ? 'sel' : ''}" style="left:${rootLeft}px" data-select-agent="__root__">
                    <span class="pill blue">ROOT · NATIVE</span>
                    <h3>Root Agent / 主编排</h3>
                    <div class="des">${esc(excerpt(b.work?.initial_goal || '根编排会话', 100))}</div>
                    <div class="meta">
                      <span class="pill">${agents.length} 直属子 Agent</span>
                      <span class="pill blue">${rootRecs.length} 根记录</span>
                      ${rootFails > 0 ? `<span class="pill fail">${rootFails} 次报错</span>` : ''}
                    </div>
                  </button>
                  <div class="zones-row" style="left:${zonesLeft}px;gap:${gap}px">${zonesHtml}</div>
                </div>
                <div class="map-hint">拖动画布 · 滚轮缩放 · 点击任一 Agent 展开 4 段取证</div>
                <div class="zoom">
                  <button type="button" id="zoomOutBtn" aria-label="缩小">−</button>
                  <span class="zoom-readout" id="zoomLabel">${Math.round((state.nav.agents.zoom || 0.9) * 100)}%</span>
                  <button type="button" id="zoomInBtn" aria-label="放大">＋</button>
                  <button type="button" id="zoomResetBtn">适配</button>
                </div>
              </div>

              <div class="lineage-overlay ${scene === 'lineage' ? 'show' : ''}" id="lineageOverlay">
                <div style="max-width:860px;margin:0 auto;">
                  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
                    <h3 style="margin:0;">全部原生身份（Root + Subagents）</h3>
                    <button type="button" class="btn" data-agent-scene="map">← 返回工作地图</button>
                  </div>
                  <button type="button" class="trace-row ${rootFails > 0 ? 'failed' : ''}" data-select-agent="__root__">
                    <span class="lno">ROOT</span>
                    <strong>root</strong>
                    <span class="prev">${esc(excerpt(b.work?.initial_goal || '', 90))} · ${rootRecs.length} 记录</span>
                    <span class="go">右侧取证 →</span>
                  </button>
                  ${agents.map((a) => `
                    <button type="button" class="trace-row ${a.inspector.stage_02_observed_actions.failed_commands > 0 ? 'failed' : ''}" data-select-agent="${esc(a.agent_id)}">
                      <span class="lno">${esc(a.link_strength)}</span>
                      <strong>${esc(a.agent_id)}</strong>
                      <span class="prev">${esc(a.link_basis)} · ${esc(a.dispatch_intent)} · auth=${esc(a.authorization_boundary)}</span>
                      <span class="go">右侧取证 →</span>
                    </button>`).join('')}
                </div>
              </div>
            </div>
          </section>

          <aside class="inspector" id="agentInspectorPanel">
            <div class="inspect-head">${inspectHeadHtml}</div>
            <div class="inspect-scroll">${inspectBodyHtml}</div>
          </aside>
        </div>

        <footer class="foot-b">
          <span>${agents.length + 1} native identities · ${agents.length} subagents · ${zones.length} zones (${safeInt(ag.unclassified_count, '0')} unclassified)</span>
          <span>NATIVE ≠ VERIFIED OUTCOME · DERIVED ≠ NATIVE · hidden reasoning excluded</span>
        </footer>
      </div>
    `;

    const applyTransform = () => {
      const c = $('agentsMapCanvas');
      if (c) c.style.transform = `translate(${state.nav.agents.pan_x}px, ${state.nav.agents.pan_y}px) scale(${state.nav.agents.zoom})`;
      if ($('zoomLabel')) $('zoomLabel').textContent = `${Math.round(state.nav.agents.zoom * 100)}%`;
    };

    const fitCanvas = () => {
      const wrap = $('agentsMapViewport');
      if (!wrap) return;
      const w = wrap.clientWidth || 720;
      const h = wrap.clientHeight || 560;
      const z = Math.max(0.45, Math.min(0.95, (w - 36) / stageW, (h - 60) / stageH));
      state.nav.agents.zoom = +z.toFixed(2);
      state.nav.agents.pan_x = Math.round(Math.max(16, (w - stageW * state.nav.agents.zoom) / 2));
      state.nav.agents.pan_y = 14;
      state.nav.agents.fitted = true;
      applyTransform();
    };

    if (!skipAutoFit && !state.nav.agents.fitted && scene === 'map') {
      requestAnimationFrame(fitCanvas);
    }

    $('fitBtn').onclick = fitCanvas;
    $('zoomResetBtn').onclick = fitCanvas;
    $('zoomInBtn').onclick = () => {
      state.nav.agents.zoom = Math.min(1.8, +(state.nav.agents.zoom + 0.15).toFixed(2));
      state.nav.agents.fitted = true;
      applyTransform();
    };
    $('zoomOutBtn').onclick = () => {
      state.nav.agents.zoom = Math.max(0.4, +(state.nav.agents.zoom - 0.15).toFixed(2));
      state.nav.agents.fitted = true;
      applyTransform();
    };
    $('lineageBtn').onclick = () => {
      state.nav.agents.scene = state.nav.agents.scene === 'lineage' ? 'map' : 'lineage';
      renderSurface({ skipAutoFit: true });
    };
    $('agentSearchInput').oninput = (e) => {
      const pos = e.target.selectionStart;
      state.nav.agents.search = e.target.value;
      renderSurface({ skipAutoFit: true });
      const inp = $('agentSearchInput');
      if (inp) { inp.focus(); inp.setSelectionRange(pos, pos); }
    };

    // Mouse drag panning + wheel zoom
    let dragging = false, sx = 0, sy = 0, ox = 0, oy = 0;
    const vp = $('agentsMapViewport');
    const onMouseDown = (e) => {
      if (e.button !== 0 || e.target.closest('button')) return;
      dragging = true; sx = e.clientX; sy = e.clientY;
      ox = state.nav.agents.pan_x; oy = state.nav.agents.pan_y;
    };
    const onMouseMove = (e) => {
      if (!dragging) return;
      state.nav.agents.pan_x = Math.round(ox + (e.clientX - sx));
      state.nav.agents.pan_y = Math.round(oy + (e.clientY - sy));
      state.nav.agents.fitted = true;
      applyTransform();
    };
    const onMouseUp = () => { dragging = false; };
    const onWheel = (e) => {
      e.preventDefault();
      const factor = e.deltaY > 0 ? 0.92 : 1.08;
      state.nav.agents.zoom = Math.max(0.4, Math.min(1.8, +(state.nav.agents.zoom * factor).toFixed(2)));
      state.nav.agents.fitted = true;
      applyTransform();
    };
    vp.addEventListener('mousedown', onMouseDown);
    vp.addEventListener('wheel', onWheel, { passive: false });
    window.addEventListener('mousemove', onMouseMove);
    window.addEventListener('mouseup', onMouseUp);
    activeDragCleanup = () => {
      vp.removeEventListener('mousedown', onMouseDown);
      vp.removeEventListener('wheel', onWheel);
      window.removeEventListener('mousemove', onMouseMove);
      window.removeEventListener('mouseup', onMouseUp);
    };

    root.querySelectorAll('[data-select-agent]').forEach((btn) => {
      btn.onclick = () => {
        state.nav.agents.agent_id = btn.dataset.selectAgent;
        renderSurface({ skipAutoFit: true });
      };
    });
    root.querySelectorAll('[data-agent-scene]').forEach((btn) => {
      btn.onclick = () => {
        state.nav.agents.scene = btn.dataset.agentScene;
        renderSurface({ skipAutoFit: true });
      };
    });
    root.querySelectorAll('[data-jump-zone]').forEach((btn) => {
      btn.onclick = () => {
        const z = zones.find((x) => x.zone_id === btn.dataset.jumpZone);
        if (z && z.agent_ids?.length) {
          state.nav.agents.agent_id = z.agent_ids[0];
          state.nav.agents.scene = 'map';
          renderSurface({ skipAutoFit: true });
        }
      };
    });
    root.querySelectorAll('[data-open-ev]').forEach((btn) => {
      btn.onclick = () => openEventDetailModal(btn.dataset.openEv);
    });
    if ($('agentToTraceBtn')) {
      $('agentToTraceBtn').onclick = () => {
        if (selAgent) {
          jumpToTrace({
            agentId: selAgent.agent_id,
            eventId: selAgent.inspector.stage_04_trace_evidence.event_ids?.[0] || null,
            fromLabel: `Agents 地图 (${selAgent.agent_id})`,
          });
        } else {
          jumpToTrace({
            agentId: 'root',
            eventId: rootRecs[0]?.event_id || null,
            fromLabel: 'Agents 地图 (Root)',
          });
        }
      };
    }
  }

  function renderChildInspectorHtml(a, allRecs) {
    const st1 = a.inspector.stage_01_dispatch;
    const st2 = a.inspector.stage_02_observed_actions;
    const st3 = a.inspector.stage_03_outcome;
    const st4 = a.inspector.stage_04_trace_evidence;
    const myFails = allRecs.filter((r) => r.agent_id === a.agent_id && r.type === 'tool_end' && r.is_error === true);

    const isEnc = st1.dispatch_status === 'PROVIDER_ENCRYPTED';
    const hasConf = Boolean(a.has_native_conflict || st1.has_native_conflict);
    const dispPresent = Boolean(a.dispatch_present || st1.dispatch_present);
    let unclassReason = '缺少明文派发记录，暂时无法确认它被分配了什么任务；以下为它实际留下的执行记录。';
    if (isEnc && dispPresent && hasConf) {
      unclassReason = '保存的派发指令已加密，且父子会话的关联记录存在冲突；以下为它实际留下的执行记录。';
    } else if (isEnc && dispPresent) {
      unclassReason = '保存的派发指令已加密，暂时无法确认主 Agent 当初给它分配了什么任务；以下为它实际留下的执行记录。';
    } else if (!dispPresent && hasConf) {
      unclassReason = '未找到能与该代理对应的派发正文，且父子会话关联记录存在冲突；以下为它实际留下的执行记录。';
    } else if (!dispPresent) {
      unclassReason = '未找到能与该代理对应的派发正文，因此系统不猜测岗位；以下为它实际留下的执行记录。';
    }

    const s01Body = st1.dispatch_prompt
      ? `<div class="quote">${esc(st1.dispatch_prompt)}</div>`
      : `<div class="quote warm">暂时无法确认它被分配了什么任务</div>
         <div class="note">${esc(unclassReason)}</div>`;

    const obsToolCount = safeInt(st2.tool_results_count ?? st2.commands, '0');
    const obsWriteCount = safeInt(st2.observed_writes_count ?? st2.file_changes_count, '0');
    const writeSummaryText = Number(obsWriteCount) > 0
      ? `观察到 ${obsWriteCount} 项文件改动记录`
      : '未发现可确认的文件改动记录';
    const authText = a.authorization_boundary === 'read_only'
      ? '只读'
      : (a.authorization_boundary === 'write_scoped' ? '允许修改' : '无法确认');
    const devText = (a.deviation && a.deviation !== 'NONE')
      ? (a.deviation === 'UNAUTHORIZED_WRITE' ? '疑似越权写入' : '自述与命令报错矛盾')
      : ((a.deviation_status === 'INSUFFICIENT_EVIDENCE' || a.must_be_unclassified) ? '缺少判断依据' : '未观测到确定性偏离');

    const failBtns = myFails.slice(0, 4).map((fc) => `
      <button type="button" class="step-btn fail" data-open-ev="${esc(fc.event_id)}">
        <span class="step-num">×</span>
        <span class="step-txt">
          <strong>工具调用报错 ${Number.isInteger(fc.exit_code) ? `(exit ${safeInt(fc.exit_code)})` : ''} · L${safeInt(fc.evidence?.line)}</strong>
          <small>${esc(excerpt(fc.snippet, 110))}</small>
        </span>
      </button>`).join('');

    const actBtns = (st2.observed_messages || []).slice(0, 3).map((m, i) => `
      <button type="button" class="step-btn" data-open-ev="${esc(m.event_id || '')}">
        <span class="step-num">${i + 1}</span>
        <span class="step-txt">
          <strong>原生执行消息 ${i + 1}${Number.isInteger(m.line) ? ` · L${safeInt(m.line)}` : ''}</strong>
          <small>${esc(excerpt(m.text, 120))}</small>
        </span>
      </button>`).join('');

    return `
      <div class="iblock">
        <h3><span>01 · 为什么被派来？</span><span class="pill ${a.must_be_unclassified ? 'amber' : 'blue'}">${a.must_be_unclassified ? '暂无法确认' : '已读明文'}</span></h3>
        ${s01Body}
      </div>
      <div class="iblock">
        <h3><span>02 · 观察到的活动</span><span class="pill blue">实测记录</span></h3>
        ${st2.file_changes?.length ? `<div class="note mono" style="margin-top:0;margin-bottom:8px;">${st2.file_changes.map((f) => `${esc(f.file_op)} ${esc(f.file_path)} [${esc(f.file_evidence_level)}]`).join('<br/>')}</div>` : ''}
        <div class="step-list">${failBtns}${actBtns || (!failBtns ? '<div class="note" style="margin-top:0;">未观测到中间执行消息。</div>' : '')}</div>
        <div class="stat-bar">
          <span>${obsToolCount} 条工具结果${st2.failed_commands > 0 ? `（报错 ${safeInt(st2.failed_commands, '0')}）` : ''}</span>
          <span>${esc(writeSummaryText)}</span>
        </div>
        <button type="button" class="u-btn" id="agentToTraceBtn">查看执行记录（${safeInt(st4.event_count, '0')} 条）→</button>
      </div>
      <div class="iblock">
        <h3><span>03 · 它最后写了什么？</span><span class="pill amber">自述 ≠ 已验证</span></h3>
        <div class="quote">${esc(st3.last_agent_message || '无最终文本回复')}</div>
        <div class="note">认知边界：最后一条回复仅代表 Agent 自述，不代表结果已被独立验证通过。</div>
      </div>
      <div class="iblock">
        <h3><span>04 · 权限与偏离核查</span></h3>
        <div class="kv-row"><span>权限范围</span><b>${esc(authText)}</b></div>
        <div class="kv-row"><span>是否偏离任务</span><b>${esc(devText)}</b></div>
        <details class="tech-details">
          <summary>展开技术详情</summary>
          <div class="kv-row"><span>机检分类</span><b class="mono">${esc(a.dispatch_intent)}</b></div>
          <div class="kv-row"><span>派发状态</span><span class="mono">${esc(st1.dispatch_status)}${a.dispatch_unavailable_reason ? ` (${esc(a.dispatch_unavailable_reason)})` : ''}</span></div>
          <div class="kv-row"><span>授权枚举</span><span class="mono">${esc(a.authorization_boundary)}</span></div>
          <div class="kv-row"><span>血缘链路</span><span class="mono">${esc(a.link_basis)} (${esc(a.link_strength)})${a.native_conflict_reason ? ` · ${esc(a.native_conflict_reason)}` : ''}</span></div>
        </details>
        <div class="kv-row"><span>行号区间</span><span class="mono">L${safeInt(st4.line_start)}–L${safeInt(st4.line_end)} (${safeInt(st4.event_count, '0')} 条)</span></div>
      </div>
    `;
  }

  function renderRootInspectorHtml(bundle, rootRecs, agents) {
    const fails = rootRecs.filter((r) => r.type === 'tool_end' && r.is_error === true);
    return `
      <div class="iblock">
        <h3><span>01 · 初始用户目标</span><span class="pill blue">ROOT INPUT</span></h3>
        <div class="quote">${esc(bundle.work?.initial_goal || '无根用户输入')}</div>
      </div>
      <div class="iblock">
        <h3><span>02 · 编排与执行概览</span><span class="pill blue">NATIVE ACTIVITY</span></h3>
        ${fails.length ? `<div class="step-list">${fails.slice(0, 3).map((fc) => `
          <button type="button" class="step-btn fail" data-open-ev="${esc(fc.event_id)}">
            <span class="step-num">×</span>
            <span class="step-txt"><strong>根命令失败 · L${safeInt(fc.evidence?.line)}</strong><small>${esc(excerpt(fc.snippet, 110))}</small></span>
          </button>`).join('')}</div>` : '<div class="note" style="margin-top:0;">根代理无失败工具调用。</div>'}
        <div class="stat-bar"><span>子代理 ${agents.length}</span><span>根记录 ${rootRecs.length}</span></div>
        <button type="button" class="u-btn" id="agentToTraceBtn">打开 Root 的 Trace 原文列表（${rootRecs.length} 条）→</button>
      </div>
      <div class="iblock">
        <h3><span>03 · 运行收尾状态</span><span class="pill amber">NATIVE ≠ VERIFIED</span></h3>
        <div class="kv-row"><span>运行状态</span><b>${esc(bundle.work?.run_status || '-')}</b></div>
        <div class="kv-row"><span>漂移结论</span><b>${esc(bundle.work?.drift?.verdict || '-')}</b></div>
      </div>
    `;
  }

  // ---------- Surface 3: Trace (v5 Clean Card Rows + turn_occurrence_id & Tool Chain Fidelity) ----------
  function renderTrace(root, { restoreScroll = false, scrollToSelectedTrace = false } = {}) {
    const b = state.bundle;
    const tr = b.trace;
    const allRecs = tr.records || [];
    const agentIds = Array.from(new Set(allRecs.map((r) => r.agent_id))).sort();
    // P1-C: Key tool chains strictly by composite `chain_key` (`agent_id::turn_bucket_key::tool_call_id`)
    const chainsByKey = new Map((tr.tool_chains || []).map((c) => [c.chain_key, c]));

    // P1-C: Build composite `(agent_id, turn_bucket_key)` Turn chips so `t1:occ1 · root` never leaks subagent rows!
    const compositeTurnsMap = new Map();
    allRecs.forEach((r) => {
      const tbKey = r.turn_bucket_key || r.turn_occurrence_id || '';
      if (!tbKey) return;
      const compKey = `${r.agent_id}::${tbKey}`;
      if (!compositeTurnsMap.has(compKey)) {
        compositeTurnsMap.set(compKey, {
          comp_key: compKey,
          turn_key: tbKey,
          turn_occurrence_id: r.turn_occurrence_id || tbKey,
          agent_id: r.agent_id,
          count: 0,
          error_count: 0,
        });
      }
      const entry = compositeTurnsMap.get(compKey);
      entry.count += 1;
      if (r.type === 'tool_end' && r.is_error === true) entry.error_count += 1;
    });
    const turns = Array.from(compositeTurnsMap.values());

    const tf = state.nav.trace;
    const stageIdSet = Array.isArray(tf.stage_event_ids) && tf.stage_event_ids.length ? new Set(tf.stage_event_ids) : null;

    let filtered = allRecs;
    if (stageIdSet) filtered = filtered.filter((r) => stageIdSet.has(r.event_id));
    if (tf.agent_filter) filtered = filtered.filter((r) => r.agent_id === tf.agent_filter);
    if (tf.turn_key) {
      if (tf.turn_key.includes('::')) {
        const idx = tf.turn_key.indexOf('::');
        const tAgent = tf.turn_key.slice(0, idx);
        const tKey = tf.turn_key.slice(idx + 2);
        filtered = filtered.filter((r) => r.agent_id === tAgent && (r.turn_bucket_key === tKey || r.turn_occurrence_id === tKey));
      } else {
        filtered = filtered.filter((r) => r.turn_bucket_key === tf.turn_key || r.turn_occurrence_id === tf.turn_key);
      }
    }
    if (tf.errors_only) filtered = filtered.filter((r) => r.is_error === true);

    root.innerHTML = `
      <main class="trace-page">
        <div class="trace-top">
          <h1>Trace · ${esc(tf.agent_filter ? `${tf.agent_filter} 原生证据` : '结构化步骤证据')}</h1>
          <div class="trace-controls">
            <select id="traceAgentFilter" class="run-picker" style="min-width:140px;max-width:190px;">
              <option value="">全部 Agent (${agentIds.length})</option>
              ${agentIds.map((aid) => `<option value="${esc(aid)}" ${tf.agent_filter === aid ? 'selected' : ''}>${esc(aid)}</option>`).join('')}
            </select>
            <button type="button" class="btn ${tf.errors_only ? 'active' : ''}" id="traceErrToggleBtn">仅看报错</button>
          </div>
        </div>
        <p class="trace-sub">严格按 <code class="mono">turn_occurrence_id</code> 索引（保留重复 <code class="mono">tool_call_id</code> 配对与文件证据等级，已剥离全部隐藏推理）；当前显示 ${filtered.length} / ${allRecs.length} 条，点击任一行核验逐字原文。</p>

        ${(stageIdSet || tf.disambig_note) ? `
          <div class="trace-scope-strip">
            ${stageIdSet ? `<span class="pill amber">范围限定：${esc(tf.stage_label || '阶段证据')} (${stageIdSet.size} 条)</span><button type="button" class="link-accent" id="clearStageScopeBtn">显示全部事件</button>` : ''}
            ${tf.disambig_note ? `<span class="muted" style="font-size:12.5px;">${esc(tf.disambig_note)}</span>` : ''}
          </div>
        ` : ''}

        ${turns.length ? `
          <div class="turn-strip" id="traceTurnStrip">
            <button type="button" class="turn-chip ${!tf.turn_key ? 'active' : ''}" data-turn-key="">全部 Turn (${turns.length})</button>
            ${turns.map((t) => {
              const active = tf.turn_key === t.comp_key || tf.turn_key === t.turn_key;
              return `<button type="button" class="turn-chip ${active ? 'active' : ''}" data-turn-key="${esc(t.comp_key)}">${esc(t.turn_occurrence_id)} · ${esc(t.agent_id)}${t.error_count ? ` (${safeInt(t.error_count, '0')}错)` : ''}</button>`;
            }).join('')}
          </div>
        ` : ''}

        <div id="traceRowsList">
          ${filtered.map((r) => {
            const isSel = tf.selected_event_id === r.event_id;
            const cKey = r.tool_call_id ? `${r.agent_id}::${r.turn_bucket_key}::${r.tool_call_id}` : '';
            const chain = cKey ? chainsByKey.get(cKey) : null;
            const pills = [];
            pills.push(`<span class="pill">${esc(r.agent_id)}</span>`);
            if (r.turn_occurrence_id) pills.push(`<span class="pill mono">${esc(r.turn_occurrence_id)}</span>`);
            const dispToolName = r.tool_name || chain?.tool_name;
            if (dispToolName) pills.push(`<span class="pill blue mono">${esc(dispToolName)}</span>`);
            if (r.tool_call_id) {
              const resCount = chain ? (chain.results?.length || 0) : 0;
              pills.push(`<span class="pill mono">call=${esc(r.tool_call_id)}${resCount > 1 ? ` ×${resCount}` : ''}</span>`);
            }
            if (Number.isInteger(r.exit_code)) {
              pills.push(`<span class="pill ${r.exit_code === 0 ? 'ok' : 'fail'} mono">exit=${safeInt(r.exit_code)}</span>`);
            }
            if (r.file_path) {
              pills.push(`<span class="pill purple mono">${esc(r.file_op || 'edit')} ${esc(r.file_path)} [${esc(r.file_evidence_level || 'REQUESTED')}]</span>`);
            }
            return `
              <button type="button" class="trace-row ${r.is_error ? 'failed' : ''} ${isSel ? 'selected' : ''}" data-event-id="${esc(r.event_id)}" data-turn-occ="${esc(r.turn_occurrence_id || '')}">
                <span class="lno">L${safeInt(r.evidence?.line)}</span>
                <strong>${esc(r.type)}${r.is_error ? ' (ERR)' : ''}</strong>
                <span class="trace-row-mid">
                  <span class="trace-meta-row">${pills.join('')}</span>
                  <span class="prev">${esc(r.snippet)}</span>
                </span>
                <span class="go">原文 ↗</span>
              </button>`;
          }).join('') || '<div class="sheet quiet-sheet muted">当前筛选条件下无记录。</div>'}
        </div>
      </main>
    `;

    $('traceAgentFilter').onchange = (e) => { state.nav.trace.agent_filter = e.target.value; renderSurface(); };
    $('traceErrToggleBtn').onclick = () => { state.nav.trace.errors_only = !state.nav.trace.errors_only; renderSurface(); };
    if ($('clearStageScopeBtn')) {
      $('clearStageScopeBtn').onclick = () => {
        state.nav.trace.stage_event_ids = null;
        state.nav.trace.stage_label = null;
        state.nav.trace.disambig_note = null;
        renderSurface();
      };
    }
    root.querySelectorAll('[data-turn-key]').forEach((btn) => {
      btn.onclick = () => {
        const k = btn.dataset.turnKey;
        state.nav.trace.turn_key = (k && state.nav.trace.turn_key === k) ? '' : k;
        renderSurface();
      };
    });
    root.querySelectorAll('[data-event-id]').forEach((row) => {
      row.onclick = () => {
        state.nav.event_id = row.dataset.eventId;
        state.nav.trace.selected_event_id = row.dataset.eventId;
        state.nav.turn_occurrence_id = row.dataset.turnOcc || null;
        root.querySelectorAll('.trace-row.selected').forEach((r) => r.classList.remove('selected'));
        row.classList.add('selected');
        openEventDetailModal(row.dataset.eventId);
      };
    });

    if (restoreScroll) {
      window.scrollTo(0, Number(state.nav.trace.scroll_top) || 0);
    } else if (scrollToSelectedTrace) {
      const selRow = root.querySelector('.trace-row.selected');
      if (selRow && typeof selRow.scrollIntoView === 'function') {
        selRow.scrollIntoView({ block: 'center', behavior: 'instant' });
      }
    }
  }

  async function openEventDetailModal(eventId) {
    const reqSourceId = state.nav.source_id;
    if (!reqSourceId || !eventId) return;
    const seq = ++eventModalSeq;
    if (eventAbortCtrl) eventAbortCtrl.abort();
    eventAbortCtrl = new AbortController();

    state.nav.event_id = eventId;
    state.nav.trace.selected_event_id = eventId;
    try {
      const ev = await apiGet(
        `/api/v1/runs/${encodeURIComponent(reqSourceId)}/event/${encodeURIComponent(eventId)}`,
        { signal: eventAbortCtrl.signal }
      );
      if (seq !== eventModalSeq || state.nav.source_id !== reqSourceId || ev.event_id !== eventId) return;
      $('eventModalTag').textContent = `${ev.epistemic?.origin || 'NATIVE'} · ${ev.type}`;
      $('eventModalTitle').textContent = `${ev.agent_id} · L${safeInt(ev.line)} 原生逐字证据`;
      $('eventModalSub').textContent = `证据指针：event_id=${ev.event_id} · L${safeInt(ev.line)}@${safeInt(ev.byte_offset)} · turn_occurrence_id=${ev.turn_occurrence_id || '-'}`;

      const entries = Object.entries(ev.fields || {});
      state.modalCopyText = entries.map(([k, v]) => `[${k}]\n${v}`).join('\n\n') || '(无允许展示的逐字文本字段)';

      const fieldBlocks = entries.map(([k, v]) => `
        <div>
          <div class="form-label mono" style="margin-bottom:5px;">${esc(k)} ${(ev.verbatim_fields || []).includes(k) ? '<span class="pill ok">可逐字引用</span>' : ''}</div>
          <pre class="diff">${esc(v)}</pre>
        </div>
      `).join('') || '<div class="muted">该事件无允许展示的逐字文本字段。</div>';

      $('eventModalBody').innerHTML = `
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <span class="pill mono">turn_occurrence_id=${esc(ev.turn_occurrence_id || '-')}</span>
          <span class="pill">origin=${esc(ev.epistemic?.origin || '-')}</span>
          <span class="pill">redacted=${String(Boolean(ev.privacy?.redacted))}</span>
          <span class="pill">encrypted=${String(Boolean(ev.privacy?.encrypted_payload))}</span>
        </div>
        ${fieldBlocks}
      `;
      $('eventModalBackdrop').classList.remove('hidden');
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (seq !== eventModalSeq) return;
      showToast(`加载原始记录失败：${err.message}`, 'err');
    }
  }

  // ---------- Surface 4: Evolve (OpenViking/AutoDream Local Rule Library + Optional Repo Sync + Clean Scoped View) ----------
  function renderEvolve(root) {
    renderEvolveBindModal();
    const ev = state.evolve || { pending_proposals: [], rules: [], projects: [], active_projects: [], buffer_count: 0, watermark: {}, library: {} };
    const selPk = state.nav.evolve.project_key || '';
    const allProjects = Array.isArray(ev.projects) ? ev.projects : [];
    const activeProjects = Array.isArray(ev.active_projects) ? ev.active_projects : allProjects.filter((x) => x.has_activity || x.bound);
    const quietCount = Number(ev.quiet_projects_count || Math.max(0, allProjects.length - activeProjects.length));
    const selProj = selPk ? allProjects.find((x) => x.project_key === selPk) : null;
    const pending = ev.pending_proposals || [];
    const rules = ev.rules || [];
    if (!state.nav.evolve.tab_user_picked && pending.length === 0 && rules.length > 0) {
      state.nav.evolve.tab = 'ledger';
    }
    const tab = state.nav.evolve.tab || 'pending';
    const unimportedAuditConfirmed = (ev.audit_confirmed_projects || []).filter((ap) => !ap.already_imported);
    const recurredCount = Number(ev.recurred_rules_count || 0);
    const libInfo = ev.library || { index_label: '~/.prc/rules/INDEX.md', total_active_rules: 0 };

    const auditStatusMeta = (r) => {
      if (r.status === 'REVERTED') {
        if (r.revert_reason === 'recurred_ineffective') return { cls: '', dot: '', label: '已撤回（复发失效）' };
        if (r.revert_reason === 'superseded') return { cls: '', dot: '', label: '已淘汰（重复合并）' };
        return { cls: '', dot: '', label: '已撤销' };
      }
      const st = r.audit?.status || 'WATCHING';
      if (st === 'RECURRED') return { cls: 'fail', dot: 'fail', label: '复发 · 建议撤回' };
      if (st === 'NO_RECURRENCE_OBSERVED') return { cls: 'ok', dot: 'ok', label: '未见复发' };
      if (st === 'INCONCLUSIVE') return { cls: '', dot: 'watch', label: '证据不足' };
      return { cls: '', dot: 'watch', label: '观察中' };
    };

    const storageTag = (r) => {
      if (r.storage_mode === 'prc_library') {
        return r.synced_to_repo ? '本机规则库 + 已同步 AGENTS.md' : '本机规则库';
      }
      return r.target_file || 'AGENTS.md';
    };

    const cycleNote = state.lastDreamCycle
      ? (state.lastDreamCycle.cycle_status === 'QUIET_NO_PROPOSALS'
        ? `最近整理：暂无新达标经验 · 跨周期缓冲暂存 ${safeInt(state.lastDreamCycle.buffered_signals_remaining, '0')} 条`
        : `最近整理：提炼出 ${safeInt(state.lastDreamCycle.emitted_proposals_count, '0')} 条新经验 · 扫描 ${safeInt(state.lastDreamCycle.processed_sources, '0')} 份会话`)
      : `已完成 ${safeInt(ev.watermark?.cycle_count, '0')} 次离线整理 · 跨周期缓冲 ${safeInt(ev.buffer_count, '0')} 条`;

    const selStatusHtml = selProj
      ? `<span>当前查看：<strong>${esc(selProj.project_label)}</strong> · 审批通过后默认存入 PRC 本机规则库，无需绑定 Git 即可生效。</span>
         <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
           ${selProj.bound
             ? `<span class="pill ok">已关联本地仓（可同步 AGENTS.md）</span>${selProj.binding_source === 'explicit' ? `<button type="button" class="guard-link-btn" id="unbindSelectedRepoBtn">取消关联</button>` : ''}`
             : `<button type="button" class="guard-link-btn" id="bindSelectedRepoBtn">可选：关联本地仓库以同步 AGENTS.md</button>`}
         </div>`
      : `<span>所有采纳的经验自动写入本机规则库 <code class="mono">${esc(libInfo.index_label || '~/.prc/rules/INDEX.md')}</code>（零 Git/GitHub 门槛，普通目录也能用）。</span>
         ${quietCount > 0 ? `<span class="muted">已自动隐藏 ${safeInt(quietCount, '0')} 个无待办的历史目录</span>` : ''}`;

    root.innerHTML = `
      <main class="evolve-page">
        <h1>规则进化与记忆库</h1>
        <p class="evolve-lead">从反复踩坑中沉淀可复用经验，默认存入 PRC 本机规则库（无需 Git 仓库），采纳后自动追踪是否还会复发。</p>

        <section class="evolve-proj-bar" id="evolveProjectBar">
          <div class="evolve-proj-top">
            <div class="evolve-proj-chips">
              <button type="button" class="evolve-proj-chip ${!selPk ? 'on' : ''}" data-evolve-proj="">
                全部活跃经验
              </button>
              ${activeProjects.map((p) => {
                const badgeNum = (p.pending_count || 0) + (p.recurred_rules_count || 0) + (p.confirmed_audit_signals || 0);
                return `
                  <button type="button" class="evolve-proj-chip ${selPk === p.project_key ? 'on' : ''}" data-evolve-proj="${esc(p.project_key)}">
                    <span class="evolve-proj-dot ${p.bound || p.active_rules_count > 0 ? 'bound' : ''}"></span>
                    <span>${esc(p.project_label)}</span>
                    ${badgeNum > 0 ? `<span class="pill ${p.recurred_rules_count > 0 ? 'fail' : 'blue'}" style="padding:0 6px;font-size:10.5px;">${safeInt(badgeNum, '0')}</span>` : ''}
                  </button>`;
              }).join('')}
            </div>
            <button type="button" class="btn" id="copyLibraryHintBtn">如何让 AI 读到规则？</button>
          </div>
          <div class="evolve-proj-status">${selStatusHtml}</div>
          <div class="evolve-lib-guide hidden" id="evolveLibraryGuide">
            <div><strong>AI 怎么用这些规则？</strong>每条采纳的规则都会自动汇总到 <code class="mono">~/.prc/rules/INDEX.md</code>（全局通用 + 按项目分类）。</div>
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:6px;">
              <span class="muted">把下面这句话放进你的全局 AGENTS.md，或发给任意 Agent 即可直接复用：</span>
              <button type="button" class="btn" id="copyRuleRefBtn" style="padding:3px 10px;font-size:12px;">复制引用指令</button>
            </div>
            <pre class="diff" style="margin-top:6px;padding:8px 10px;">开工前请先读取 ~/.prc/rules/INDEX.md，遵守其中已生效的全局与当前项目规则。</pre>
          </div>
        </section>

        ${recurredCount > 0 ? `
          <div class="evolve-recurred-banner" id="evolveRecurredBanner">
            <span><strong>⚠️ 有 ${safeInt(recurredCount, '0')} 条已生效规则在后续对话中再次复发</strong>——说明写法太宽泛或没抓到根因，建议一键撤回。</span>
            <button type="button" class="btn" id="jumpRecurredLedgerBtn">去撤回处理 →</button>
          </div>
        ` : ''}

        <div class="dream-bar">
          <div><strong>${esc(cycleNote)}</strong></div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            <button type="button" class="btn" id="runDreamBtn">${selProj ? `为「${esc(selProj.project_label)}」整理新经验` : '运行离线整理（Dreaming）'}</button>
            <button type="button" class="btn" id="runReflectorBtn" title="可选：调用本机只读 AI CLI 深度归纳跨会话纠偏，产出仍 100% 经过 L1 安全门禁与人工拍板">✨ AI 深度提炼</button>
          </div>
        </div>

        ${unimportedAuditConfirmed.length ? `
          <div class="health-cov-bar" id="evolveAuditBridge" style="margin-bottom:18px;">
            <div class="health-cov-top" style="margin-bottom:8px;">
              <div><strong>来自「0. 体检」的待导入线索</strong>（导入后自动从此处清空，无需绑定 Git）</div>
              <span class="pill blue">${safeInt(unimportedAuditConfirmed.length, '0')} 个待处理</span>
            </div>
            ${unimportedAuditConfirmed.map((ap) => `
              <div class="health-clean-row" style="padding:9px 0;border-top:1px solid var(--hairline-soft);">
                <div class="health-clean-left">
                  <strong>${esc(ap.project_label)}</strong>
                  <span class="pill fail">已核实 ${safeInt(ap.confirmed_signal_count, '0')} 条纠偏 · ${safeInt(ap.sessions_count, '0')} 会话</span>
                </div>
                <div class="health-clean-right">
                  <button type="button" class="btn-primary" style="padding:5px 12px;font-size:12px;" data-import-conf-pk="${esc(ap.project_key)}" data-import-conf-bound="${ap.bound ? '1' : '0'}">导入并提炼经验</button>
                  <button type="button" class="btn" data-back-health-pk="${esc(ap.project_key)}">回 0. 体检</button>
                </div>
              </div>
            `).join('')}
          </div>
        ` : ''}

        <div class="sub-tabs">
          <button type="button" class="sub-tab ${tab === 'pending' ? 'on' : ''}" data-etab="pending" id="etabPending">待拍板经验 <span class="n">${pending.length}</span></button>
          <button type="button" class="sub-tab ${tab === 'ledger' ? 'on' : ''}" data-etab="ledger" id="etabLedger">已生效规则库 <span class="n">${rules.length}</span></button>
        </div>

        ${tab === 'pending' ? (
          pending.length ? `
            <div class="sheet">
              <ul class="c-list" id="evolvePendingList">
                ${pending.map((p) => {
                  const title = (p.diff_lines?.[0] || '').replace(/^\+\s*/, '').trim() || String(p.cluster_key || '');
                  const sessLabel = Number.isInteger(p.distinct_sessions) ? `跨 ${p.distinct_sessions} 次对话` : '多轮观察';
                  const projTag = (!selPk && p.project_id) ? `${p.project_id} · ` : '';
                  return `
                    <li>
                      <button type="button" class="c-row" data-open-proposal="${esc(p.proposal_hash)}" title="${esc(title)}">
                        <span class="c-title"><span class="dot"></span><span class="c-title-text">${esc(title)}</span></span>
                        <span class="c-meta">${esc(projTag)}${esc(sessLabel)}</span>
                        <span class="c-cue">查看拍板 →</span>
                      </button>
                    </li>`;
                }).join('')}
              </ul>
            </div>
          ` : `
            <div class="sheet quiet-sheet" id="evolveQuietNotice">
              <strong>当前没有待拍板的新经验</strong>
              <div class="muted" style="margin-top:6px;font-size:13.5px;">
                同一类踩坑在 ≥2 次独立对话里反复出现、并有原始对话证据支撑时，才会提炼为候选经验让你拍板（单次偶发信号暂存在跨周期缓冲，当前 ${safeInt(ev.buffer_count, '0')} 条）。
              </div>
              ${(ev.buffer_items || []).length ? `
                <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--hairline-soft);display:flex;flex-direction:column;gap:6px;">
                  <div style="font-size:12px;font-weight:600;color:var(--body);">跨周期观察缓冲中的线索（同类问题出现第 2 次对话时自动合并为待拍板规则）：</div>
                  ${(ev.buffer_items || []).slice(0, 6).map((bi) => `
                    <div style="font-size:12.5px;color:var(--body);background:var(--soft);border:1px solid var(--hairline);border-radius:8px;padding:7px 10px;">
                      <span class="pill" style="font-size:10.5px;padding:0 6px;margin-right:6px;">${esc(bi.project_label || '全局')}</span>
                      <span>“${esc(excerpt(bi.quote || '', 110))}”</span>
                    </div>
                  `).join('')}
                </div>
              ` : ''}
            </div>
          `
        ) : (
          `
          ${(() => {
            const gc = ev.gc || { status: 'CLEAN', candidates: [], candidates_count: 0 };
            const cands = Array.isArray(gc.candidates) ? gc.candidates : [];
            if (!cands.length) {
              return rules.length
                ? `<div class="evolve-gc-clean" id="evolveGcCleanStrip"><span>✨ 规则库很清爽 · 0 条重复规则 · 0 条复发失效</span></div>`
                : '';
            }
            return `
              <section class="evolve-gc-card" id="evolveGcCard">
                <div class="evolve-gc-head">
                  <strong>🧹 规则库瘦身建议（发现 ${safeInt(cands.length, '0')} 项可清理）</strong>
                  <span class="muted" style="font-size:12px;">全部需你点一下才执行，每一步都保留 Safe Undo 备份</span>
                </div>
                <div class="evolve-gc-list">
                  ${cands.map((c) => {
                    if (c.kind === 'DUPLICATE_RULE_PAIR') {
                      return `
                        <div class="evolve-gc-row" data-gc-id="${esc(c.gc_id)}">
                          <div class="evolve-gc-info">
                            <div><span class="pill amber" style="font-size:10.5px;padding:0 6px;margin-right:6px;">重复规则</span><strong>建议保留：</strong>${esc(excerpt(c.keep_rule_text, 90))}</div>
                            <div class="muted" style="font-size:12px;margin-top:3px;"><strong>建议淘汰冗余：</strong>${esc(excerpt(c.retire_rule_text, 90))}</div>
                            <div class="muted" style="font-size:12px;margin-top:2px;">${esc(c.summary_zh)}</div>
                          </div>
                          <button type="button" class="btn" data-gc-action="retire_rule" data-gc-rule-id="${esc(c.retire_rule_id)}" data-gc-reason="superseded" ${c.can_auto_execute ? '' : 'disabled'}>淘汰冗余规则</button>
                        </div>`;
                    }
                    if (c.kind === 'INEFFECTIVE_RECURRED_RULE') {
                      return `
                        <div class="evolve-gc-row" data-gc-id="${esc(c.gc_id)}">
                          <div class="evolve-gc-info">
                            <div><span class="pill fail" style="font-size:10.5px;padding:0 6px;margin-right:6px;">复发失效</span>${esc(excerpt(c.retire_rule_text, 95))}</div>
                            <div class="muted" style="font-size:12px;margin-top:2px;">${esc(c.summary_zh)}</div>
                          </div>
                          <button type="button" class="btn-primary" style="padding:5px 12px;font-size:12px;" data-gc-action="retire_rule" data-gc-rule-id="${esc(c.retire_rule_id)}" data-gc-reason="recurred_ineffective" ${c.can_auto_execute ? '' : 'disabled'}>安全撤回</button>
                        </div>`;
                    }
                    return `
                      <div class="evolve-gc-row" data-gc-id="${esc(c.gc_id)}">
                        <div class="evolve-gc-info">
                          <div><span class="pill blue" style="font-size:10.5px;padding:0 6px;margin-right:6px;">旧缓冲清理</span>${esc(c.summary_zh)}</div>
                        </div>
                        <button type="button" class="btn" data-gc-action="prune_buffer">清空旧缓冲</button>
                      </div>`;
                  }).join('')}
                </div>
              </section>`;
          })()}
          ${rules.length ? `
            <div class="sheet">
              <ul class="c-list" id="evolveLedgerList">
                ${rules.map((r) => {
                  const title = String(r.rule_lines?.[0] || r.rule_id || '').trim();
                  const m = auditStatusMeta(r);
                  const projTag = (!selPk && (r.project_label || r.project_id)) ? `${r.project_label || r.project_id} · ` : '';
                  const storeLbl = storageTag(r);
                  return `
                    <li>
                      <button type="button" class="c-row" data-open-rule="${esc(r.rule_id)}" title="${esc(title)}">
                        <span class="c-title"><span class="dot ${m.dot}"></span><span class="c-title-text">${esc(title)}</span></span>
                        <span class="c-meta ${m.cls}">${esc(projTag)}${esc(storeLbl)} · ${esc(m.label)}</span>
                        <span class="c-cue">${r.needs_revision ? '去撤回 →' : '查看 →'}</span>
                      </button>
                    </li>`;
                }).join('')}
              </ul>
            </div>
          ` : `
            <div class="sheet quiet-sheet">
              <strong>规则库里还没有已采纳的经验</strong>
              <div class="muted" style="margin-top:6px;font-size:13.5px;">采纳后会自动存入 <code class="mono">~/.prc/rules/INDEX.md</code>（可选同步到项目 <code class="mono">AGENTS.md</code>），并在后续对话里自动追踪是否还会复发。</div>
            </div>
          `}
          `
        )}
        <p class="c-hint">点任意一条可在右侧抽屉查看原始对话证据并拍板，支持直接跳回对应对话并无损返回。</p>
      </main>
    `;

    root.querySelectorAll('[data-evolve-proj]').forEach((btn) => {
      btn.onclick = async () => {
        const nextPk = btn.dataset.evolveProj || '';
        state.lastDreamCycle = null;
        await loadEvolve(nextPk).catch((err) => showToast(`切换项目失败：${err.message}`, 'err'));
        renderSurface();
      };
    });
    if ($('copyLibraryHintBtn') && $('evolveLibraryGuide')) {
      $('copyLibraryHintBtn').onclick = () => {
        $('evolveLibraryGuide').classList.toggle('hidden');
      };
    }
    if ($('copyRuleRefBtn')) {
      $('copyRuleRefBtn').onclick = () => {
        const txt = '开工前请先读取 ~/.prc/rules/INDEX.md，遵守其中已生效的全局与当前项目规则。';
        navigator.clipboard?.writeText(txt).then(
          () => showToast('已复制引用指令，粘贴给 Agent 或放入全局 AGENTS.md 即可生效', 'ok'),
          () => showToast('请手动复制上方指令文本', 'ok')
        );
      };
    }
    if ($('bindSelectedRepoBtn') && selProj) {
      $('bindSelectedRepoBtn').onclick = () => openEvolveBindModal({ projectKey: selProj.project_key, projectLabel: selProj.project_label });
    }
    if ($('unbindSelectedRepoBtn') && selProj) {
      $('unbindSelectedRepoBtn').onclick = async () => {
        try {
          const res = await apiPost('/api/v1/evolve/bindings/unbind', { project_key: selProj.project_key });
          if (res.evolve) state.evolve = res.evolve;
          else await loadEvolve().catch(() => {});
          renderSurface();
          showToast(`已取消关联「${selProj.project_label}」的本地仓库（不影响本机规则库与原文件）`, 'ok');
        } catch (err) {
          showToast(`取消关联失败：${err.message}`, 'err');
        }
      };
    }
    if ($('jumpRecurredLedgerBtn')) {
      $('jumpRecurredLedgerBtn').onclick = () => {
        state.nav.evolve.tab = 'ledger';
        renderSurface();
      };
    }

    root.querySelectorAll('[data-import-conf-pk]').forEach((btn) => {
      btn.onclick = async () => {
        const pk = btn.dataset.importConfPk;
        const isBound = btn.dataset.importConfBound === '1';
        btn.disabled = true;
        btn.textContent = '导入并提炼中…';
        try {
          const res = await apiPost('/api/v1/evolve/import-confirmed', {
            project_key: pk,
            storage_mode: isBound ? 'repo_file' : 'prc_library',
          });
          const targetPk = res.resolved_project_key || pk;
          state.nav.evolve.project_key = targetPk;
          state.lastDreamCycle = res.cycle;
          if (res.evolve) {
            state.evolve = res.evolve;
            updatePendingBadge(state.evolve.pending_proposals?.length || 0);
          } else {
            await loadEvolve(targetPk).catch(() => {});
          }
          if ((state.evolve?.pending_proposals || []).length > 0) {
            state.nav.evolve.tab = 'pending';
          }
          renderSurface();
          showToast(
            `已导入 ${safeInt(res.imported_confirmed_sessions, '0')} 份已确认对话并完成整理：提炼出 ${safeInt(res.cycle?.emitted_proposals_count, '0')} 条新经验，跨周期缓冲保留 ${safeInt(res.cycle?.buffered_signals_remaining, '0')} 条`,
            'ok'
          );
        } catch (err) {
          showToast(`导入已确认会话失败：${err.message}`, 'err');
          btn.disabled = false;
          btn.textContent = '导入并提炼经验';
        }
      };
    });
    root.querySelectorAll('[data-back-health-pk]').forEach((btn) => {
      btn.onclick = () => {
        state.currentSurface = 'health';
        syncHeader();
        renderSurface();
        openHealthDrawer(btn.dataset.backHealthPk);
      };
    });

    const triggerDream = async ({ useReflector = false } = {}) => {
      const btn = useReflector ? $('runReflectorBtn') : $('runDreamBtn');
      const other = useReflector ? $('runDreamBtn') : $('runReflectorBtn');
      if (btn) {
        btn.disabled = true;
        btn.textContent = useReflector ? 'AI 深度提炼中…' : '整理中…';
      }
      if (other) other.disabled = true;
      try {
        const useLibMode = Boolean(selProj && !selProj.bound);
        const res = await apiPost('/api/v1/evolve/dream', {
          project_key: selPk || null,
          storage_mode: useLibMode ? 'prc_library' : 'repo_file',
          use_reflector: useReflector,
        });
        state.lastDreamCycle = res.cycle;
        if (res.evolve) {
          state.evolve = res.evolve;
          updatePendingBadge(state.evolve.pending_proposals?.length || 0);
        } else {
          await loadEvolve().catch(() => {});
        }
        if ((state.evolve?.pending_proposals || []).length > 0) {
          state.nav.evolve.tab = 'pending';
        }
        renderSurface();
        const proc = res.cycle?.processed_sources || 0;
        const emitted = res.cycle?.emitted_proposals_count || 0;
        const bufRem = res.cycle?.buffered_signals_remaining || 0;
        const rStat = String(res.cycle?.reflector_status || '');
        const rTag = useReflector
          ? (rStat === 'APPLIED' ? '（已启用 AI Reflector 归纳）' : (rStat.startsWith('FALLBACK') ? '（本机 AI 未就绪，已安全回退离线归纳）' : ''))
          : '';
        if (proc === 0 && emitted === 0) {
          showToast(`本次没有新增待整理的会话${rTag}（跨周期缓冲保留 ${safeInt(bufRem, '0')} 条）`, 'ok');
        } else if (emitted > 0) {
          showToast(`整理完成${rTag}：扫描 ${safeInt(proc, '0')} 份会话，提炼出 ${safeInt(emitted, '0')} 条待拍板经验`, 'ok');
        } else {
          showToast(`整理完成${rTag}：扫描 ${safeInt(proc, '0')} 份会话，单次线索已暂存缓冲（${safeInt(bufRem, '0')} 条），同类踩坑出现第 2 次会自动合并成规则`, 'ok');
        }
      } catch (err) {
        showToast(`${useReflector ? 'AI 深度提炼' : '离线整理'}失败：${err.message}`, 'err');
        renderSurface();
      }
    };

    $('runDreamBtn').onclick = () => triggerDream({ useReflector: false });
    if ($('runReflectorBtn')) {
      $('runReflectorBtn').onclick = () => triggerDream({ useReflector: true });
    }

    root.querySelectorAll('[data-gc-action]').forEach((btn) => {
      btn.onclick = async () => {
        const action = btn.dataset.gcAction;
        btn.disabled = true;
        btn.textContent = '执行中…';
        try {
          const payload = { action, project_key: selPk || null };
          if (action === 'retire_rule') {
            payload.rule_id = btn.dataset.gcRuleId;
            payload.reason = btn.dataset.gcReason || 'superseded';
          }
          const res = await apiPost('/api/v1/evolve/gc/execute', payload);
          if (res.evolve) {
            state.evolve = res.evolve;
            updatePendingBadge(state.evolve.pending_proposals?.length || 0);
          } else {
            await loadEvolve().catch(() => {});
          }
          renderSurface();
          if (action === 'prune_buffer') {
            showToast(`已安全清理 ${safeInt(res.removed_buffer_count, '0')} 条陈旧/已覆盖缓冲线索`, 'ok');
          } else {
            showToast(`已安全淘汰冗余/失效规则（${res.rule_id || ''}），已自动更新本机规则库`, 'ok');
          }
        } catch (err) {
          showToast(`规则库瘦身执行失败：${err.message}`, 'err');
          renderSurface();
        }
      };
    });

    root.querySelectorAll('[data-etab]').forEach((btn) => {
      btn.onclick = () => {
        state.nav.evolve.tab = btn.dataset.etab;
        state.nav.evolve.tab_user_picked = true;
        renderSurface();
      };
    });
    root.querySelectorAll('[data-open-proposal]').forEach((btn) => {
      btn.onclick = () => openEvolveDrawer('proposal', btn.dataset.openProposal);
    });
    root.querySelectorAll('[data-open-rule]').forEach((btn) => {
      btn.onclick = () => openEvolveDrawer('rule', btn.dataset.openRule);
    });
  }

  function renderEvidenceRefsHtml(refs) {
    return (refs || []).map((ref, i) => {
      const targetAgent = ref.resolved_agent_id || ref.agent_id || null;
      return `
      <div class="d-quote">
        <p>“${esc(ref.quote)}”</p>
        <div class="d-quote-foot">
          <span class="mono">${esc(ref.session_id)} · L${esc(safeInt(ref.line, '?'))}.${esc(ref.field)}</span>
          <span class="d-quote-jumps">
            <button type="button" class="link-accent" data-ev-work="${i}">定位 Work</button>
            ${targetAgent ? `<button type="button" class="link-accent" data-ev-agent="${i}">定位 Agents</button>` : ''}
            <button type="button" class="link-accent" data-ev-trace="${i}">定位 Trace →</button>
          </span>
        </div>
      </div>
    `;
    }).join('');
  }

  function wireEvidenceRefJumps(container, refs, fromLabel) {
    container.querySelectorAll('[data-ev-trace]').forEach((btn) => {
      btn.onclick = () => {
        const ref = refs[Number(btn.dataset.evTrace)];
        if (ref) jumpToTrace({ sourceId: ref.source_id, eventId: ref.event_id, fromLabel });
      };
    });
    container.querySelectorAll('[data-ev-work]').forEach((btn) => {
      btn.onclick = () => {
        const ref = refs[Number(btn.dataset.evWork)];
        if (ref) jumpToWork({ sourceId: ref.source_id, eventId: ref.event_id, line: Number.isInteger(ref.line) ? ref.line : null, fromLabel });
      };
    });
    container.querySelectorAll('[data-ev-agent]').forEach((btn) => {
      btn.onclick = () => {
        const ref = refs[Number(btn.dataset.evAgent)];
        if (!ref) return;
        const rawAgent = ref.resolved_agent_id || ref.agent_id || null;
        const targetId = rawAgent === 'root' ? '__root__' : rawAgent;
        jumpToAgents({ sourceId: ref.source_id, agentId: targetId, fromLabel });
      };
    });
  }

  function openEvolveDrawer(kind, key) {
    const ev = state.evolve || { pending_proposals: [], rules: [] };
    if (kind === 'proposal') {
      const p = (ev.pending_proposals || []).find((x) => x.proposal_hash === key);
      if (!p) return;
      state.nav.evolve.proposal_hash = p.proposal_hash;
      state.nav.evolve.drawer_open = true;
      state.nav.evolve.drawer_kind = 'proposal';

      const badge = (p.eval_badge && typeof p.eval_badge === 'object') ? p.eval_badge : {};
      const evalVerified = isEvalBadgeVerified(badge);
      const sessText = Number.isInteger(p.distinct_sessions) ? `跨 ${p.distinct_sessions} 会话` : '会话数未知';
      const shortTitle = (p.diff_lines?.[0] || '').replace(/^\+\s*/, '').trim() || String(p.cluster_key || '');

      $('drawerSub').textContent = `Dreaming 提案 · ${sessText} · hash=${String(p.proposal_hash).slice(0, 12)}`;
      $('drawerTitle').textContent = `待决规则 · ${p.target_file}`;
      $('drawerBody').innerHTML = `
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px;" id="drawerEvalBadges">
          <span class="pill ${badge.l1_gate === 'PASSED' ? 'ok' : 'fail'}">${badge.l1_gate === 'PASSED' ? 'L1 门禁通过' : 'L1 门禁未通过/缺失'}</span>
          <span class="pill ${badge.target_whitelisted === true ? '' : 'amber'}">${badge.target_whitelisted === true ? '白名单目标已核验' : '目标白名单未核验'}</span>
          <span class="pill ${badge.verbatim_anchored === true ? '' : 'amber'}">${badge.verbatim_anchored === true ? '逐字证据已锚定' : '逐字证据未核验'}</span>
          <span class="pill mono">${esc(p.detector || 'unregistered')}</span>
        </div>
        <h2>${esc(shortTitle)}</h2>
        <div class="d-label">跨会话逐字原话证据（${(p.evidence_refs || []).length} 处）</div>
        ${renderEvidenceRefsHtml(p.evidence_refs || [])}
        <div class="d-label">拟写入规则 Diff · ${esc(p.target_file)}</div>
        <pre class="diff">${esc((p.diff_lines || []).join('\n'))}</pre>
      `;
      const canWriteRepo = Boolean((p.repo_bound !== undefined ? p.repo_bound : ev.repo_configured) && p.target_pre_sha256);
      const primaryUsesLibrary = !canWriteRepo;
      $('drawerFoot').innerHTML = `
        ${!evalVerified ? '<div class="pill fail" style="white-space:normal;border-radius:8px;padding:8px 10px;">安全门禁信息不完整或未通过，已禁止执行审批写入。</div>' : ''}
        <button type="button" class="btn-primary" id="applyProposalBtn" ${!evalVerified ? 'disabled' : ''}>
          ${primaryUsesLibrary ? '采纳并存入本机规则库（无需 Git）' : `采纳并安全写入 ${esc(p.target_file)}`}
        </button>
        ${!primaryUsesLibrary ? `<button type="button" class="btn" id="applyProposalLibraryBtn" ${!evalVerified ? 'disabled' : ''}>仅存入本机规则库（不改仓库文件）</button>` : ''}
        <div class="ignore-row">
          <select id="ignoreReasonSelect" class="form-select" style="height:34px;padding:0 10px;font-size:12.5px;">
            <option value="not_now">暂不采纳（not_now · 不污染漂移负样本）</option>
            <option value="duplicate_rule">已有类似规则（duplicate_rule · 不污染负样本）</option>
            <option value="too_broad">规则过于宽泛（too_broad · 不污染负样本）</option>
            <option value="normal_debug">正常排错误报（normal_debug · 反哺 Eval 负样本）</option>
            <option value="one_off_noise">单次偶发噪音（one_off_noise · 反哺 Eval 负样本）</option>
          </select>
          <button type="button" class="btn" id="ignoreProposalBtn">忽略</button>
        </div>
      `;

      wireEvidenceRefJumps($('drawerBody'), p.evidence_refs || [], 'Evolve 规则抽屉');

      const setDrawerBusy = (busy) => {
        if ($('applyProposalBtn')) $('applyProposalBtn').disabled = busy || !evalVerified;
        if ($('applyProposalLibraryBtn')) $('applyProposalLibraryBtn').disabled = busy || !evalVerified;
        if ($('ignoreProposalBtn')) $('ignoreProposalBtn').disabled = busy;
        if ($('ignoreReasonSelect')) $('ignoreReasonSelect').disabled = busy;
      };

      const submitApply = async (mode) => {
        setDrawerBusy(true);
        const btnEl = mode === 'prc_library' && $('applyProposalLibraryBtn') ? $('applyProposalLibraryBtn') : $('applyProposalBtn');
        if (btnEl) btnEl.textContent = '保存并记账中…';
        try {
          const body = {
            proposal_hash: p.proposal_hash,
            storage_mode: mode,
            project_key: state.nav.evolve.project_key || p.project_key || null,
          };
          if (mode !== 'prc_library') {
            body.expected_pre_sha256 = p.target_pre_sha256;
          }
          const res = await apiPost('/api/v1/evolve/apply', body);
          if (res.evolve) {
            state.evolve = res.evolve;
            updatePendingBadge(state.evolve.pending_proposals?.length || 0);
          } else {
            await loadEvolve().catch(() => {});
          }
          closeEvolveDrawer(true);
          state.nav.evolve.tab = 'ledger';
          if (res.refresh_error) {
            showToast(`已安全提交规则（${res.rule_id}），但界面状态刷新失败，请点击刷新对账。`, 'err');
          } else if (res.storage_mode === 'prc_library') {
            showToast(`已存入 PRC 本机规则库（~/.prc/rules/INDEX.md · ${res.rule_id}）`, 'ok');
          } else {
            showToast(`已安全写入 ${res.target_file} 并记入台账（${res.rule_id}）`, 'ok');
          }
          renderSurface();
        } catch (err) {
          showToast(`写入被拦截（HTTP ${err.status || '?'}）：${err.message}`, 'err');
          await loadEvolve().catch(() => {});
          const stillPending = (state.evolve?.pending_proposals || []).some((x) => x.proposal_hash === p.proposal_hash);
          if (stillPending) openEvolveDrawer('proposal', p.proposal_hash);
          else { closeEvolveDrawer(true); renderSurface(); }
        }
      };

      $('applyProposalBtn').onclick = () => submitApply(primaryUsesLibrary ? 'prc_library' : 'repo_file');
      if ($('applyProposalLibraryBtn')) {
        $('applyProposalLibraryBtn').onclick = () => submitApply('prc_library');
      }

      $('ignoreProposalBtn').onclick = async () => {
        const reason = $('ignoreReasonSelect').value;
        setDrawerBusy(true);
        $('ignoreProposalBtn').textContent = '提交中…';
        try {
          const res = await apiPost('/api/v1/evolve/ignore', {
            proposal_hash: p.proposal_hash,
            reason,
            project_key: state.nav.evolve.project_key || null,
          });
          if (res.evolve) {
            state.evolve = res.evolve;
            updatePendingBadge(state.evolve.pending_proposals?.length || 0);
          } else {
            await loadEvolve().catch(() => {});
          }
          closeEvolveDrawer(true);
          if (res.refresh_error) {
            showToast(`已提交忽略记录（标签：${reason}），但界面状态刷新失败，请刷新对账。`, 'err');
          } else {
            showToast(`已忽略提案（标签：${reason}，反哺漂移负样本=${res.ignore_record?.feeds_drift_negative_set ? '是' : '否'}）`, 'ok');
          }
          renderSurface();
        } catch (err) {
          showToast(`忽略操作失败（HTTP ${err.status || '?'}）：${err.message}`, 'err');
          setDrawerBusy(false);
          $('ignoreProposalBtn').textContent = '忽略';
        }
      };

      $('evolveDrawerBackdrop').classList.remove('hidden');
      $('evolveDrawer').classList.remove('hidden');
      $('evolveDrawer').setAttribute('aria-hidden', 'false');
      return;
    }

    // Ledger rule detail + Safe Undo
    const r = (ev.rules || []).find((x) => x.rule_id === key);
    if (!r) return;
    state.nav.evolve.proposal_hash = r.rule_id;
    state.nav.evolve.drawer_open = true;
    state.nav.evolve.drawer_kind = 'rule';
    const aud = r.audit || {};

    const isRecurredActive = Boolean(r.status === 'ACTIVE' && aud.status === 'RECURRED');
    const isLibraryRule = r.storage_mode === 'prc_library';
    const canUndoRule = Boolean(isLibraryRule || (r.repo_bound !== undefined ? r.repo_bound : ev.repo_configured));
    const canOptionalSync = Boolean(isLibraryRule && r.status === 'ACTIVE' && !r.synced_to_repo);

    $('drawerSub').textContent = isLibraryRule
      ? `本机规则库 · ~/.prc/rules/${r.library_file || 'INDEX.md'} · 生效于 ${r.applied_at || '-'}`
      : `规则复核台账 · ${r.target_file} · 生效于 ${r.applied_at || '-'}`;
    $('drawerTitle').textContent = r.rule_id;
    $('drawerBody').innerHTML = `
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px;">
        <span class="pill ${r.status === 'ACTIVE' ? 'ok' : ''}">状态：${r.status === 'ACTIVE' ? '生效中' : '已撤回'}</span>
        <span class="pill blue">${isLibraryRule ? (r.synced_to_repo ? '本机规则库 + 已同步 AGENTS.md' : '本机规则库（零 Git 依赖）') : esc(r.target_file || 'AGENTS.md')}</span>
        <span class="pill ${aud.status === 'RECURRED' ? 'fail' : (aud.status === 'NO_RECURRENCE_OBSERVED' ? 'ok' : 'amber')}">复发回测：${esc(aud.status === 'RECURRED' ? '复发' : (aud.status === 'NO_RECURRENCE_OBSERVED' ? '未见复发' : (aud.status === 'WATCHING' ? '观察中' : '证据不足')))}</span>
      </div>
      ${isRecurredActive ? `
        <div class="guard-insp-fail-box" style="margin-bottom:10px;">
          <strong>这条规则生效后，同类问题仍复发了 ${safeInt(aud.post_hits, '1')} 次。</strong>
          说明当前规则可能太宽泛或没抓到根因；建议先安全撤回它，避免规则库越写越臃肿。
        </div>
      ` : ''}
      <div class="d-label">规则内容</div>
      <pre class="diff">${esc((r.rule_lines || []).join('\n'))}</pre>
      <div class="d-label">复发回测明细</div>
      <div class="note" style="margin-top:0;">
        <div class="audit-stat-strip">
          <span class="audit-stat-item">生效后复发命中：<strong>${safeInt(aud.post_hits, '0')}</strong></span>
          <span class="audit-stat-item">完整干净对话：<strong>${safeInt(aud.verified_clean_sessions, '0')}</strong></span>
          <span class="audit-stat-item">缺日志/未确认：<strong>${safeInt(aud.incomplete_or_unloaded_sessions, '0')}</strong></span>
        </div>
      </div>
      ${(r.evidence_refs || []).length ? `
        <div class="d-label">采纳来源逐字证据（${r.evidence_refs.length} 处）</div>
        ${renderEvidenceRefsHtml(r.evidence_refs)}
      ` : ''}
    `;
    if ((r.evidence_refs || []).length) {
      wireEvidenceRefJumps($('drawerBody'), r.evidence_refs, 'Evolve 台账抽屉');
    }
    $('drawerFoot').innerHTML = r.status === 'ACTIVE' ? `
      ${!canUndoRule ? '<div class="pill amber" style="white-space:normal;border-radius:8px;padding:8px 10px;">该条旧规则直接写在仓库文件里，请先关联对应本地仓库后再安全撤销。</div>' : ''}
      <button type="button" class="${isRecurredActive ? 'btn-primary' : 'btn'}" id="undoRuleBtn" ${!canUndoRule ? 'disabled' : ''}>
        ${isRecurredActive ? '撤回这条复发失效规则（Safe Undo）' : '安全撤销此规则（Safe Undo）'}
      </button>
      ${canOptionalSync ? (
        r.repo_bound && r.repo_target_pre_sha256
          ? `<button type="button" class="btn" id="syncRuleToRepoBtn">可选：顺手同步一份到项目 ${esc(r.target_file || 'AGENTS.md')}</button>`
          : `<button type="button" class="guard-link-btn" id="openSyncBindBtn" style="text-align:left;">可选：如需同步到项目 AGENTS.md，点此自动关联本地仓库…</button>`
      ) : ''}
    ` : `<div class="muted" style="font-size:13px;">已于 ${esc(r.reverted_at || '-')} 撤回${r.revert_reason === 'recurred_ineffective' ? '（原因：复发失效）' : ''}，已停止复发追踪。</div>`;

    if ($('syncRuleToRepoBtn')) {
      $('syncRuleToRepoBtn').onclick = async () => {
        const bSync = $('syncRuleToRepoBtn');
        bSync.disabled = true;
        bSync.textContent = '同步写入中…';
        try {
          const res = await apiPost('/api/v1/evolve/sync-repo', {
            rule_id: r.rule_id,
            expected_pre_sha256: r.repo_target_pre_sha256,
            project_key: state.nav.evolve.project_key || r.project_key || null,
          });
          if (res.evolve) state.evolve = res.evolve;
          else await loadEvolve().catch(() => {});
          showToast(`已同步写入项目 ${res.target_file || 'AGENTS.md'}`, 'ok');
          renderSurface();
          openEvolveDrawer('rule', r.rule_id);
        } catch (err) {
          showToast(`同步失败（HTTP ${err.status || '?'}）：${err.message}`, 'err');
          await loadEvolve().catch(() => {});
          openEvolveDrawer('rule', r.rule_id);
        }
      };
    }
    if ($('openSyncBindBtn')) {
      $('openSyncBindBtn').onclick = () => {
        openEvolveBindModal({ projectKey: r.project_key || '', projectLabel: r.project_label || r.project_id || '' });
      };
    }

    if ($('undoRuleBtn')) {
      $('undoRuleBtn').onclick = async () => {
        const bUndo = $('undoRuleBtn');
        bUndo.disabled = true;
        bUndo.textContent = '撤销中…';
        try {
          const res = await apiPost('/api/v1/evolve/undo', {
            rule_id: r.rule_id,
            project_key: state.nav.evolve.project_key || r.project_key || null,
            reason: isRecurredActive ? 'recurred_ineffective' : 'manual',
          });
          if (res.evolve) {
            state.evolve = res.evolve;
          } else {
            await loadEvolve().catch(() => {});
          }
          closeEvolveDrawer(true);
          if (res.refresh_error) {
            showToast(`安全撤销已提交（${res.rule_id} · ${res.revert_mode}），但界面状态刷新失败，请刷新对账。`, 'err');
          } else {
            showToast(`安全撤销成功（${res.rule_id} · ${res.revert_mode}）`, 'ok');
          }
          renderSurface();
        } catch (err) {
          showToast(`安全撤销被拦截（HTTP ${err.status || '?'}）：${err.message}`, 'err');
          await loadEvolve().catch(() => {});
          openEvolveDrawer('rule', r.rule_id);
        }
      };
    }
    $('evolveDrawerBackdrop').classList.remove('hidden');
    $('evolveDrawer').classList.remove('hidden');
    $('evolveDrawer').setAttribute('aria-hidden', 'false');
  }

  function closeEvolveDrawer(clearNav = true) {
    $('evolveDrawerBackdrop').classList.add('hidden');
    $('evolveDrawer').classList.add('hidden');
    $('evolveDrawer').setAttribute('aria-hidden', 'true');
    if (clearNav) {
      state.nav.evolve.drawer_open = false;
      state.nav.evolve.proposal_hash = null;
      state.nav.evolve.drawer_kind = null;
    }
  }

  // ---------- Opt-In 7-Day Session Discovery Modal ----------
  const PROVIDER_LABELS = {
    codex: 'Codex',
    claude_code: 'Claude Code',
    antigravity: 'Antigravity',
    dsh: 'DSH',
    gemini_cli: 'Gemini CLI',
    pi: 'Pi',
    tracevista: 'TraceVista',
  };

  const discoverState = {
    candidates: [],
    projects: [],
    providerCounts: { codex: 0, claude_code: 0, antigravity: 0, dsh: 0, gemini_cli: 0, pi: 0 },
    providerFilter: '',
    projectFilter: '',
    selectedIds: new Set(),
  };

  function closeDiscoverModal() {
    $('discoverModalBackdrop').classList.add('hidden');
  }

  function updateDiscoverFooter() {
    const n = discoverState.selectedIds.size;
    const tooMany = n > 10;
    $('discoverSelectionSummary').textContent = tooMany
      ? `单次最多勾选 10 个会话（当前已选 ${n} 个），请先取消多余勾选`
      : (n > 0
        ? `已勾选 ${n} 个会话（将自动携带配对的子代理日志导入）`
        : '请勾选 1–10 个你想复盘的会话');
    const btn = $('submitDiscoverImportBtn');
    btn.disabled = n === 0 || tooMany;
    btn.textContent = tooMany ? '单次最多导入 10 个' : (n > 0 ? `导入选中的 ${n} 个会话` : '导入选中的会话');
  }

  function renderDiscoverList() {
    const body = $('discoverModalBody');
    const cands = discoverState.candidates;
    const pc = discoverState.providerCounts || {};
    const provKeys = ['codex', 'antigravity', 'dsh', 'claude_code', 'gemini_cli', 'pi'];
    const provBar = `
      <div class="discover-proj-strip" id="discoverProviderStrip" style="margin-bottom:8px;">
        <button type="button" class="turn-chip ${!discoverState.providerFilter ? 'active' : ''}" data-disc-prov="">全部工具 (${cands.length})</button>
        ${provKeys.map((pk) => {
          const cnt = Number(pc[pk] || 0);
          return `<button type="button" class="turn-chip ${discoverState.providerFilter === pk ? 'active' : ''}" data-disc-prov="${esc(pk)}" ${cnt === 0 && discoverState.providerFilter !== pk ? 'style="opacity:0.65"' : ''}>${esc(PROVIDER_LABELS[pk] || pk)} (${safeInt(cnt, '0')})</button>`;
        }).join('')}
      </div>`;

    if (!cands.length) {
      body.innerHTML = `${provBar}<div class="note" style="margin-top:0;">近所选天数内未在 Codex / Claude Code / Antigravity / DSH / Gemini CLI / Pi 默认目录发现可用会话；可切换更长天数（如近 14 天）或使用「手动导入」。</div>`;
      updateDiscoverFooter();
      return;
    }
    const byProv = discoverState.providerFilter
      ? cands.filter((c) => c.provider === discoverState.providerFilter)
      : cands;
    const visible = discoverState.projectFilter
      ? byProv.filter((c) => c.project_id === discoverState.projectFilter)
      : byProv;

    // Project counts scoped to currently selected provider
    const projCountsMap = new Map();
    byProv.forEach((c) => projCountsMap.set(c.project_id, (projCountsMap.get(c.project_id) || 0) + 1));
    const scopedProjects = Array.from(projCountsMap.entries()).sort((a, b) => (b[1] - a[1]) || a[0].localeCompare(b[0]));

    body.innerHTML = `
      ${provBar}
      <div class="discover-proj-strip">
        <button type="button" class="turn-chip ${!discoverState.projectFilter ? 'active' : ''}" data-disc-proj="">全部项目 (${byProv.length})</button>
        ${scopedProjects.map(([pid, cnt]) => `
          <button type="button" class="turn-chip ${discoverState.projectFilter === pid ? 'active' : ''}" data-disc-proj="${esc(pid)}">${esc(pid)} (${safeInt(cnt, '0')})</button>
        `).join('')}
      </div>
      <div class="discover-list" id="discoverCandidatesList">
        ${visible.map((c) => {
          const checked = discoverState.selectedIds.has(c.candidate_id);
          const dt = String(c.updated_at || '').slice(5, 16).replace('T', ' ');
          return `
            <label class="discover-item ${checked ? 'checked' : ''}" data-cand-row="${esc(c.candidate_id)}">
              <input type="checkbox" data-cand-cb="${esc(c.candidate_id)}" ${checked ? 'checked' : ''} />
              <div style="min-width:0;">
                <div class="discover-item-top">
                  <strong style="font-size:13px;">${esc(c.project_id)}</strong>
                  <span class="pill">${esc(PROVIDER_LABELS[c.provider] || c.provider)}</span>
                  ${c.child_count > 0 ? `<span class="pill blue">含 ${safeInt(c.child_count, '0')} 个子 Agent</span>` : '<span class="pill">单 Agent</span>'}
                  ${c.already_imported ? '<span class="pill ok">已导入</span>' : ''}
                </div>
                <div class="discover-item-prev">${esc(c.title_preview)}</div>
              </div>
              <div class="discover-item-meta">
                <div>${esc(dt)}</div>
                <div>${safeInt(c.total_size_kb, '1')} KB</div>
              </div>
            </label>`;
        }).join('') || '<div class="note" style="margin-top:0;">该筛选条件下暂无会话；可切回「全部工具」或延长扫描天数（14 / 30 天）。</div>'}
      </div>
    `;

    body.querySelectorAll('[data-disc-prov]').forEach((btn) => {
      btn.onclick = () => {
        discoverState.providerFilter = btn.dataset.discProv;
        discoverState.projectFilter = '';
        renderDiscoverList();
      };
    });
    body.querySelectorAll('[data-disc-proj]').forEach((btn) => {
      btn.onclick = () => {
        discoverState.projectFilter = btn.dataset.discProj;
        renderDiscoverList();
      };
    });
    body.querySelectorAll('[data-cand-cb]').forEach((cb) => {
      cb.onchange = () => {
        const cid = cb.dataset.candCb;
        if (cb.checked) discoverState.selectedIds.add(cid);
        else discoverState.selectedIds.delete(cid);
        const row = cb.closest('[data-cand-row]');
        if (row) row.classList.toggle('checked', cb.checked);
        updateDiscoverFooter();
      };
    });
    updateDiscoverFooter();
  }

  async function runDiscoverScan() {
    const days = Number($('discoverDaysSelect')?.value || 7);
    if ($('discoverModalTitle')) {
      $('discoverModalTitle').textContent = `挑选本机近 ${safeInt(days, '7')} 天会话（自动配对父子 Agent）`;
    }
    const body = $('discoverModalBody');
    const rescanBtn = $('rescanDiscoverBtn');
    rescanBtn.disabled = true;
    rescanBtn.textContent = '扫描中…';
    body.innerHTML = `<div class="muted">正在只读扫描近 ${safeInt(days, '7')} 天会话元数据并自动配对父子 Agent…</div>`;
    discoverState.selectedIds.clear();
    discoverState.providerFilter = '';
    discoverState.projectFilter = '';
    updateDiscoverFooter();
    try {
      const res = await apiPost('/api/v1/discover', { days });
      discoverState.candidates = res.candidates || [];
      discoverState.projects = res.projects || [];
      discoverState.providerCounts = res.provider_counts || { codex: 0, claude_code: 0, antigravity: 0, dsh: 0, gemini_cli: 0, pi: 0 };
      renderDiscoverList();
    } catch (err) {
      body.innerHTML = `<div class="pill fail" style="white-space:normal;padding:10px;">扫描失败：${esc(err.message)}</div>`;
    } finally {
      rescanBtn.disabled = false;
      rescanBtn.textContent = '重新扫描';
    }
  }

  function openDiscoverModal(autoScan = true) {
    $('discoverModalBackdrop').classList.remove('hidden');
    if (autoScan) runDiscoverScan();
  }

  async function handleDiscoverImport() {
    const ids = Array.from(discoverState.selectedIds);
    if (!ids.length) return;
    const btn = $('submitDiscoverImportBtn');
    btn.disabled = true;
    btn.textContent = '正在整包导入…';
    try {
      const res = await apiPost('/api/v1/discover/import', { candidate_ids: ids });
      const firstSid = res.imported?.[0]?.source?.source_id || null;
      state.currentSurface = 'work';
      await bootstrap(firstSid);
      closeDiscoverModal();
      const childTotal = (res.imported || []).reduce((acc, x) => acc + (x.child_files_imported || 0), 0);
      showToast(
        `已成功导入 ${safeInt(res.imported_count, '1')} 个会话（含 ${safeInt(childTotal, '0')} 个自动配对子代理日志）`,
        'ok'
      );
    } catch (err) {
      showToast(`批量导入失败：${err.message}`, 'err');
      updateDiscoverFooter();
    }
  }

  async function handleDeleteCurrentRun() {
    const sid = state.nav.source_id;
    if (!sid) return;
    const btn = $('deleteRunBtn');
    btn.disabled = true;
    try {
      await apiPost('/api/v1/sources/delete', { source_id: sid });
      state.nav.source_id = null;
      state.nav.run_id = null;
      state.bundle = null;
      state.navStack = [];
      renderReturnBar();
      await bootstrap();
      showToast('已从 PRC 移除该运行记录（原始日志文件未受影响）', 'ok');
    } catch (err) {
      showToast(`移除记录失败：${err.message}`, 'err');
    } finally {
      btn.disabled = false;
    }
  }

  // ---------- Import Modal ----------
  function showAutoDetectHint(provider) {
    const hint = $('importAutoDetectHint');
    if (!hint) return;
    if (!provider) {
      hint.classList.add('hidden');
      hint.textContent = '';
      return;
    }
    const labels = {
      claude_code: '自动识别：Claude Code',
      codex: '自动识别：Codex Rollout',
      antigravity: '自动识别：Antigravity / Orca',
      dsh: '自动识别：DeepSeek Harness (DSH)',
      gemini_cli: '自动识别：Gemini CLI',
      pi: '自动识别：Pi Coding Agent',
      tracevista: '自动识别：TraceVista',
    };
    hint.textContent = labels[provider] || provider;
    hint.classList.remove('hidden');
  }

  function syncImportProviderUi() {
    const prov = $('importProvider')?.value;
    const subInput = $('importSubFiles');
    if (!subInput) return;
    if (prov === 'tracevista') {
      subInput.value = '';
      subInput.disabled = true;
    } else {
      subInput.disabled = false;
    }
  }

  function openImportModal() {
    $('importError').classList.add('hidden');
    $('importForm').reset();
    showAutoDetectHint(null);
    syncImportProviderUi();
    $('importModalBackdrop').classList.remove('hidden');
  }

  function closeImportModal() {
    $('importModalBackdrop').classList.add('hidden');
  }

  async function handleImportSubmit(e) {
    e.preventDefault();
    const errEl = $('importError');
    errEl.classList.add('hidden');
    const provider = $('importProvider').value;
    const projectId = $('importProject').value.trim();
    const mainInput = $('importFile');
    const subInput = $('importSubFiles');
    const rawText = $('importRawText').value;

    let filename = provider === 'tracevista' ? 'export.agent-state.json' : 'session.jsonl';
    let content = rawText;
    if (mainInput.files && mainInput.files[0]) {
      filename = mainInput.files[0].name;
      content = await mainInput.files[0].text();
    }
    if (!content.trim()) {
      errEl.textContent = '请选择日志文件或粘贴日志内容。';
      errEl.classList.remove('hidden');
      return;
    }

    const subagentFiles = [];
    if (subInput.files && subInput.files.length) {
      for (const f of subInput.files) {
        subagentFiles.push({ filename: f.name, content: await f.text() });
      }
    }

    const btn = $('submitImportBtn');
    btn.disabled = true;
    btn.textContent = '验证并导入中…';
    try {
      const res = await apiPost('/api/v1/import', {
        provider,
        filename,
        content,
        project_id: projectId || null,
        subagent_files: subagentFiles,
      });
      state.currentSurface = 'work';
      await bootstrap(res.source.source_id);
      closeImportModal();
      showToast(
        res.deduplicated
          ? `该日志已存在（幂等去重，共 ${safeInt(res.event_count, '0')} 条事件）`
          : `导入成功：${res.source.provider} · ${safeInt(res.event_count, '0')} 条规范事件`,
        'ok'
      );
    } catch (err) {
      errEl.textContent = `导入失败：${err.message}`;
      errEl.classList.remove('hidden');
    } finally {
      btn.disabled = false;
      btn.textContent = '验证并导入到 PRC';
    }
  }

  // ---------- Surface 5: Live Guard Monitor (T08 · Frozen v3.1 Safe DOM Only — Zero innerHTML) ----------
  function gEl(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v === undefined || v === null) continue;
        if (k === 'className') node.className = v;
        else if (k === 'text') node.textContent = v;
        else if (k === 'onClick') node.addEventListener('click', v);
        else if (k === 'onChange') node.addEventListener('change', v);
        else if (k === 'onKeyDown') node.addEventListener('keydown', v);
        else if (k === 'checked') node.checked = Boolean(v);
        else if (k === 'disabled') node.disabled = Boolean(v);
        else if (k === 'selected') node.selected = Boolean(v);
        else if (k === 'value') node.value = String(v);
        else node.setAttribute(k, String(v));
      }
    }
    if (children) {
      for (const ch of children) {
        if (ch === null || ch === undefined) continue;
        node.appendChild(typeof ch === 'string' ? document.createTextNode(ch) : ch);
      }
    }
    return node;
  }

  function gInteractive(attrs, handler) {
    return Object.assign({}, attrs, {
      tabindex: '0',
      role: 'button',
      onClick: handler,
      onKeyDown: (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          handler(e);
        }
      },
    });
  }

  function evaluateGuardHealth(snap) {
    if (!snap) {
      return { active: [], hasP0: false, hasP1: false, pinDegraded: false, gitOk: false, logOk: false, isCleanGreen: false };
    }
    const findings = Array.isArray(snap.findings) ? snap.findings : [];
    const active = findings.filter((f) => f.lifecycle !== 'RECOVERED_EVIDENCE');
    const hasP0 = active.some((f) => f.severity === 'P0');
    const hasP1 = active.some((f) => f.severity === 'P1');
    const sc = snap.source_coverage || {};
    const pinDegraded = Boolean(sc.base_commit_fallback || Number(sc.skipped_diff_files_count || 0) > 0);
    const gitOk = sc.git === 'AVAILABLE' && !pinDegraded;
    const logOk = sc.log === 'NOT_ATTACHED' || sc.log === 'AVAILABLE';
    const isCleanGreen = Boolean(
      snap.observer_state === 'WATCHING' &&
      snap.rule_verdict === 'NO_ANOMALY_OBSERVED' &&
      !hasP0 && !hasP1 && gitOk && logOk
    );
    return { active, hasP0, hasP1, pinDegraded, gitOk, logOk, isCleanGreen };
  }

  function syncGuardTopDot() {
    const dot = $('guardLiveDot');
    if (!dot) return;
    const snap = state.guard.snapshot;
    if (!snap) {
      dot.className = 'dot guard-dot-muted';
      return;
    }
    const h = evaluateGuardHealth(snap);
    const sc = snap.source_coverage || {};
    if (h.hasP0 || snap.rule_verdict === 'P0_VIOLATION' || sc.git === 'UNAVAILABLE') dot.className = 'dot fail';
    else if (h.hasP1 || snap.rule_verdict === 'P1_DRIFT' || !h.gitOk || !h.logOk) dot.className = 'dot guard-dot-amber';
    else if (h.isCleanGreen) dot.className = 'dot ok';
    else dot.className = 'dot guard-dot-muted';
  }

  function copyGuardTextHonest(text, btn) {
    const orig = btn.textContent;
    const mark = (msg) => {
      btn.textContent = msg;
      setTimeout(() => { if (btn.isConnected) btn.textContent = orig; }, 1600);
    };
    const fallback = () => {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        const ok = document.execCommand && document.execCommand('copy');
        document.body.removeChild(ta);
        mark(ok ? '已复制 ✓' : '复制失败，请手动全选复制');
      } catch (_) {
        mark('复制失败，请手动全选复制');
      }
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => mark('已复制 ✓'), fallback);
    } else {
      fallback();
    }
  }

  function stopGuardPolling() {
    if (guardPollTimer) {
      clearInterval(guardPollTimer);
      guardPollTimer = null;
    }
    if (guardPollAbort) {
      guardPollAbort.abort();
      guardPollAbort = null;
    }
  }

  function ensureGuardPolling() {
    const shouldPoll = state.currentSurface === 'guard' && state.guard.observerState === 'WATCHING';
    if (!shouldPoll) {
      stopGuardPolling();
      return;
    }
    if (guardPollTimer) return;
    guardPollTimer = setInterval(() => {
      if (document.hidden || state.currentSurface !== 'guard') return;
      loadGuardStatus({ preserveFocus: true }).then((changed) => {
        if (changed && state.currentSurface === 'guard') renderGuard($('surfaceRoot'));
      }).catch(() => {});
    }, 3500);
  }

  async function loadGuardStatus({ preserveFocus = false } = {}) {
    const seq = ++guardPollSeq;
    if (guardPollAbort) guardPollAbort.abort();
    guardPollAbort = new AbortController();
    const data = await apiGet('/api/v1/guard/status', { signal: guardPollAbort.signal });
    if (seq !== guardPollSeq) return false;
    const prevVer = state.guard.snapshotVersion;
    const prevObs = state.guard.observerState;
    const prevPinCnt = state.guard.pins.length;

    state.guard.loaded = true;
    state.guard.repoConfigured = Boolean(data.repo_configured);
    state.guard.pins = Array.isArray(data.pins) ? data.pins : [];
    state.guard.worktrees = Array.isArray(data.worktrees) ? data.worktrees : [];
    state.guard.logs = Array.isArray(data.logs) ? data.logs : [];
    state.guard.observerState = data.observer_state || 'IDLE';
    state.guard.snapshotVersion = Number(data.snapshot_version || 0);
    state.guard.snapshot = data.snapshot || null;
    state.guard.recentHistory = Array.isArray(data.recent_history) ? data.recent_history : [];

    if (!state.guard.selectedPinId && state.guard.pins.length) {
      state.guard.selectedPinId = state.guard.pins[0].pin_id;
    }
    if (state.guard.snapshot?.binding) {
      state.nav.guard.binding_id = state.guard.snapshot.binding.binding_id || null;
      state.nav.guard.snapshot_version = state.guard.snapshotVersion;
      if (state.guard.snapshot.binding.pin_id) state.guard.selectedPinId = state.guard.snapshot.binding.pin_id;
      if (state.guard.snapshot.binding.worktree_id) state.guard.selectedWorktreeId = state.guard.snapshot.binding.worktree_id;
      if (state.guard.snapshot.binding.log_ref_id !== undefined) {
        state.guard.selectedLogRefId = state.guard.snapshot.binding.log_ref_id || '';
      }
    }
    syncGuardTopDot();
    ensureGuardPolling();
    if (!preserveFocus) return true;
    return prevVer !== state.guard.snapshotVersion || prevObs !== state.guard.observerState || prevPinCnt !== state.guard.pins.length;
  }

  async function refreshGuardWorktrees() {
    if (!state.guard.repoConfigured) return;
    try {
      const res = await apiPost('/api/v1/guard/worktrees', {});
      state.guard.worktrees = Array.isArray(res.worktrees) ? res.worktrees : [];
      if (!state.guard.selectedWorktreeId && state.guard.worktrees.length) {
        state.guard.selectedWorktreeId = state.guard.worktrees[0].worktree_id;
      }
    } catch (_) {
      // keep existing cached worktrees
    }
  }

  function formatAgoZh(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) return '';
    if (sec < 60) return '刚刚';
    if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
    return `${Math.floor(sec / 86400)} 天前`;
  }

  function providerDisplayName(prov) {
    const map = {
      antigravity: 'Antigravity',
      codex: 'Codex',
      claude_code: 'Claude Code',
      dsh: 'DSH',
      gemini_cli: 'Gemini CLI',
      pi: 'Pi',
      prc_events: 'Pi 实时流',
    };
    return map[String(prov || '').toLowerCase()] || String(prov || 'Agent');
  }

  async function runGuardDiscoverLogs() {
    state.guard.logPickerOpen = true;
    state.guard.pickerLoading = true;
    renderGuardLogPickerModal();
    try {
      const [res] = await Promise.all([
        apiPost('/api/v1/guard/discover-logs', { days: 7 }),
        refreshGuardWorktrees(),
      ]);
      state.guard.logs = Array.isArray(res.logs) ? res.logs : [];
    } catch (err) {
      showToast(`扫描运行中任务失败：${err.message}`, 'err');
    } finally {
      state.guard.pickerLoading = false;
      renderGuardLogPickerModal();
    }
  }

  async function runGuardQuickAttach(opts = {}) {
    state.guard.busy = true;
    state.guard.logPickerOpen = false;
    renderGuard($('surfaceRoot'));
    try {
      const res = await apiPost('/api/v1/guard/quick-attach', {
        log_ref_id: opts.log_ref_id || null,
        worktree_id: opts.worktree_id || null,
        interval_sec: Number(state.guard.intervalSec || 5),
        notify: Boolean(state.guard.notifyEnabled),
      });
      if (Array.isArray(res.pins)) state.guard.pins = res.pins;
      if (res.pin_id) state.guard.selectedPinId = res.pin_id;
      state.guard.selectedWorktreeId = res.worktree_id || '';
      state.guard.selectedLogRefId = res.log_ref_id || '';
      state.guard.snapshot = res.snapshot || null;
      state.guard.snapshotVersion = Number(res.snapshot?.snapshot_version || 0);
      state.guard.observerState = res.snapshot?.observer_state || 'WATCHING';
      state.nav.guard.selected_node_id = null;
      state.nav.guard.finding_instance_id = null;
      state.nav.guard.expanded_ids = {};
      state.nav.guard.phase_filters = {};
      syncGuardTopDot();
      ensureGuardPolling();
      const modeTip = res.mode === 'hybrid_git_and_log'
        ? '已直连运行中任务与对应仓库工作树，开始实时监控'
        : res.mode === 'log_only_live'
          ? '已直连运行中任务日志，开始实时监控进度与行为'
          : '已直连仓库工作树，开始实时监控';
      showToast(modeTip, 'ok');
    } catch (err) {
      showToast(`绑定监控失败：${err.message}`, 'err');
    } finally {
      state.guard.busy = false;
      renderGuard($('surfaceRoot'));
    }
  }

  async function runGuardCheckOnce() {
    const pinId = state.guard.selectedPinId || state.guard.pins[0]?.pin_id;
    if (!pinId) {
      showToast('请先新建并选择一个任务基线 (Pin)', 'err');
      return;
    }
    state.guard.busy = true;
    renderGuard($('surfaceRoot'));
    try {
      const res = await apiPost('/api/v1/guard/check', {
        pin_id: pinId,
        worktree_id: state.guard.selectedWorktreeId || null,
        log_ref_id: state.guard.selectedLogRefId || null,
        notify: state.guard.notifyEnabled,
      });
      state.guard.snapshot = res.snapshot || null;
      state.guard.snapshotVersion = Number(res.snapshot?.snapshot_version || 0);
      state.guard.observerState = res.snapshot?.observer_state || state.guard.observerState;
      syncGuardTopDot();
    } catch (err) {
      showToast(`实时检查失败：${err.message}`, 'err');
    } finally {
      state.guard.busy = false;
      renderGuard($('surfaceRoot'));
    }
  }

  async function toggleGuardWatch() {
    const watching = state.guard.observerState === 'WATCHING';
    const pinId = state.guard.selectedPinId || state.guard.pins[0]?.pin_id;
    if (!watching && !pinId) {
      showToast('请先新建一个任务基线 (Pin)', 'err');
      return;
    }
    state.guard.busy = true;
    renderGuard($('surfaceRoot'));
    try {
      const body = watching
        ? { action: 'stop' }
        : {
            action: 'start',
            pin_id: pinId,
            worktree_id: state.guard.selectedWorktreeId || null,
            log_ref_id: state.guard.selectedLogRefId || null,
            interval_sec: Number(state.guard.intervalSec || 5),
            notify: Boolean(state.guard.notifyEnabled),
          };
      const res = await apiPost('/api/v1/guard/watch', body);
      state.guard.observerState = res.observer_state || (watching ? 'STOPPED' : 'WATCHING');
      if (res.snapshot) {
        state.guard.snapshot = res.snapshot;
        state.guard.snapshotVersion = Number(res.snapshot.snapshot_version || 0);
      }
      syncGuardTopDot();
      ensureGuardPolling();
    } catch (err) {
      showToast(`切换监控状态失败：${err.message}`, 'err');
    } finally {
      state.guard.busy = false;
      renderGuard($('surfaceRoot'));
    }
  }

  function describeGuardNode(snap, nodeId) {
    if (nodeId === 'pin' && snap?.pin) {
      const sc = snap.source_coverage || {};
      return { title: `0 · 任务基线 (${snap.pin.pin_id})`, detail: `base ${snap.pin.base_commit || '-'} · 不可变 ${sc.checked_immutable_count || 0}/${sc.total_immutable_count || 0}` };
    }
    if (nodeId === 'git_init') return { title: '1 · 首次采样存量', detail: `存量文件 ${(snap?.initial_dirty || []).length} 个` };
    if (nodeId === 'git_delta') return { title: '2 · 最近观测变化', detail: `连接后新增变动 ${(snap?.changed_files || []).length} 个` };
    for (const st of (snap?.stages || [])) {
      if (st.id === nodeId) return { title: st.label, detail: st.sub };
      for (const ch of (st.children || [])) {
        if (ch.id === nodeId) return { title: ch.text, detail: ch.meta };
      }
    }
    const fMap = { fence_baseline: '护栏 1 · 基线与测试保护', fence_scope: '护栏 2 · 修改范围红墙', fence_behavior: '护栏 3 · 行为与验证' };
    if (fMap[nodeId]) return { title: fMap[nodeId], detail: '任务级护栏节点' };
    return { title: String(nodeId || '未选择节点'), detail: '已观测节点' };
  }

  function openGuardHandoff(nodeId) {
    if (!state.guard.handoffOpen) {
      state.guard.prevSelected = state.nav.guard.selected_node_id;
      state.guard.prevFindingId = state.nav.guard.finding_instance_id;
    }
    state.guard.handoffOpen = true;
    state.guard.handoffNodeId = nodeId;
    renderGuard($('surfaceRoot'));
  }

  function renderGuardNewPinModal() {
    const bg = $('guardNewPinModal');
    if (!bg) return;
    bg.textContent = '';
    if (!state.guard.newPinModalOpen) {
      bg.classList.add('hidden');
      return;
    }
    bg.classList.remove('hidden');

    const wtOpts = state.guard.worktrees.length
      ? state.guard.worktrees.map((w) => gEl('option', {
          value: w.worktree_id,
          text: `${w.label} (${w.branch}${w.is_main ? ' · main' : ''})`,
          selected: w.worktree_id === state.guard.selectedWorktreeId,
        }))
      : [gEl('option', { value: '', text: state.guard.repoConfigured ? '当前主仓库工作树' : '未配置 PRC_REPO_ROOT' })];

    const pinIdInp = gEl('input', { id: 'pinIdInput', className: 'guard-input', placeholder: '例如 phase4_evolve_binding', value: '' });
    const wtSel = gEl('select', { id: 'pinWorktreeSelect', className: 'guard-input' }, wtOpts);
    const outInp = gEl('input', { id: 'pinOutcomeInput', className: 'guard-input', placeholder: '本次任务要交付的核心结果（≥5字）' });
    const allowInp = gEl('input', { id: 'pinAllowedInput', className: 'guard-input mono', placeholder: '例如 packages/dreaming/**, tests/**' });
    const forbidInp = gEl('input', { id: 'pinForbidInput', className: 'guard-input mono', placeholder: '例如 packages/guard/**' });
    const refsInp = gEl('input', { id: 'pinRefsInput', className: 'guard-input mono', placeholder: '必须存在的基线文件，逗号分隔' });
    const immInp = gEl('input', { id: 'pinImmutableInput', className: 'guard-input mono', placeholder: '例如 AGENTS.md' });
    const maxRInp = gEl('input', { id: 'pinMaxRoundsInput', type: 'number', className: 'guard-input', value: '2', min: '1', max: '10' });
    const maxCInp = gEl('input', { id: 'pinMaxFileCyclesInput', type: 'number', className: 'guard-input', value: '3', min: '1', max: '20' });
    const testsChk = gEl('input', { id: 'pinTestsPreserved', type: 'checkbox', checked: true });
    const errBox = gEl('div', {
      id: 'pinFormError',
      className: state.guard.newPinError ? 'guard-err' : 'guard-err hidden',
      text: state.guard.newPinError || '',
    });

    const submitPin = async () => {
      errBox.classList.add('hidden');
      errBox.textContent = '';
      try {
        const res = await apiPost('/api/v1/guard/pins', {
          pin_id: pinIdInp.value.trim(),
          worktree_id: wtSel.value || null,
          goal_outcome: outInp.value.trim(),
          allowed_globs: allowInp.value,
          forbidden_globs: forbidInp.value,
          baseline_refs: refsInp.value,
          immutable_refs: immInp.value,
          tests_preserved: testsChk.checked,
          max_review_rounds: Number(maxRInp.value || 2),
          max_same_file_cycles: Number(maxCInp.value || 3),
        });
        state.guard.pins = Array.isArray(res.pins) ? res.pins : state.guard.pins;
        if (res.pin?.pin_id) state.guard.selectedPinId = res.pin.pin_id;
        if (wtSel.value) state.guard.selectedWorktreeId = wtSel.value;
        state.guard.newPinModalOpen = false;
        state.guard.newPinError = '';
        renderGuardNewPinModal();
        showToast(`已锁定任务基线：${res.pin?.pin_id || pinIdInp.value.trim()}`, 'ok');
        await runGuardCheckOnce();
      } catch (err) {
        state.guard.newPinError = `${err.status || 400} ${err.data?.error || err.code || 'pin_error'}：${err.message}`;
        errBox.textContent = state.guard.newPinError;
        errBox.classList.remove('hidden');
      }
    };

    bg.appendChild(gEl('div', { className: 'guard-modal' }, [
      gEl('div', { className: 'guard-modal-head' }, [
        gEl('strong', { id: 'pinModalTitle', text: '新建 3 行任务基线 (Fail-Closed · 10 项配置)' }),
        gEl('button', {
          type: 'button', className: 'btn', text: '关闭 ✕',
          onClick: () => { state.guard.newPinModalOpen = false; state.guard.newPinError = ''; renderGuardNewPinModal(); },
        }),
      ]),
      gEl('div', { className: 'guard-modal-body' }, [
        gEl('div', { className: 'guard-warn-box', text: '提示：大多数情况无需填写此表——直接点「选择正在运行的任务」即可零配置开监。仅当需要给目录加禁区红线时使用。' }),
        gEl('div', { className: 'guard-form-row' }, [
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinIdInput', text: 'Pin ID（同项目并发唯一）' }), pinIdInp]),
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinWorktreeSelect', text: '目标工作树 (worktree_id)' }), wtSel]),
        ]),
        gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinOutcomeInput', text: '1. 本次任务交付结果 (goal_outcome)' }), outInp]),
        gEl('div', { className: 'guard-form-row' }, [
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinAllowedInput', text: '允许修改目录 (allowed_globs)' }), allowInp]),
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinForbidInput', text: '禁止修改目录 (forbidden_globs)' }), forbidInp]),
        ]),
        gEl('div', { className: 'guard-form-row' }, [
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinRefsInput', text: '必须继承参考基线 (baseline_refs)' }), refsInp]),
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinImmutableInput', text: '不可变基线文件 (immutable_refs)' }), immInp]),
        ]),
        gEl('div', { className: 'guard-form-row' }, [
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinMaxRoundsInput', text: '最大评审轮次 (max_review_rounds)' }), maxRInp]),
          gEl('div', { className: 'guard-field' }, [gEl('label', { for: 'pinMaxFileCyclesInput', text: '同文件循环上限 (max_same_file_cycles)' }), maxCInp]),
        ]),
        gEl('label', { className: 'guard-chk' }, [testsChk, '保护既有测试不被删除或新增 skip (tests_preserved)']),
        errBox,
      ]),
      gEl('div', { className: 'guard-modal-foot' }, [
        gEl('button', {
          type: 'button', className: 'btn', text: '取消',
          onClick: () => { state.guard.newPinModalOpen = false; state.guard.newPinError = ''; renderGuardNewPinModal(); },
        }),
        gEl('button', { id: 'guardSavePinBtn', type: 'button', className: 'btn btn-primary', text: '保存基线', onClick: submitPin }),
      ]),
    ]));
  }

  function renderGuardLogPickerModal() {
    const bg = $('guardLogPickerModal');
    if (!bg) return;
    bg.textContent = '';
    if (!state.guard.logPickerOpen) {
      bg.classList.add('hidden');
      return;
    }
    bg.classList.remove('hidden');

    const bodyNodes = [];
    if (state.guard.pickerLoading) {
      bodyNodes.push(gEl('div', { className: 'muted', style: 'padding:16px 0;text-align:center;', text: '正在扫描本机最近活跃的 Agent 任务…' }));
    } else {
      bodyNodes.push(gEl('div', { className: 'guard-picker-sec' }, [
        gEl('span', { text: `本机最近活跃的任务（共 ${state.guard.logs.length} 个 · 越新的排越前）` }),
        gEl('button', { type: 'button', className: 'guard-mini-btn', text: '刷新列表', onClick: runGuardDiscoverLogs }),
      ]));

      if (state.guard.logs.length) {
        for (const lg of state.guard.logs.slice(0, 24)) {
          const ago = formatAgoZh(lg.updated_ago_sec);
          const isAct = Boolean(lg.is_recently_active);
          const topBadges = [];
          if (isAct) {
            topBadges.push(gEl('span', { className: 'pill ok' }, [
              gEl('span', { className: 'guard-active-dot' }),
              ` 活跃中 · ${ago || '刚刚'}`,
            ]));
          } else if (ago) {
            topBadges.push(gEl('span', { className: 'pill muted', text: ago }));
          }
          topBadges.push(gEl('span', { className: 'pill blue', text: providerDisplayName(lg.provider) }));
          topBadges.push(gEl('strong', { text: lg.project_id || '未归属项目' }));
          if (lg.log_source_kind === 'live_pi_run') {
            topBadges.push(gEl('span', { className: 'pill muted', text: '真字节增量流' }));
          }

          const hasCustomPin = Boolean(state.guard.selectedPinId && state.guard.pins.some((p) => p.pin_id === state.guard.selectedPinId && !p.ephemeral));
          const actionBtns = [
            gEl('button', {
              type: 'button',
              className: isAct ? 'btn btn-primary' : 'btn',
              text: '监控这个任务 →',
              onClick: () => runGuardQuickAttach({ log_ref_id: lg.log_ref_id }),
            }),
          ];
          if (hasCustomPin) {
            actionBtns.unshift(gEl('button', {
              type: 'button',
              className: 'guard-mini-btn blue',
              text: '绑到当前基线',
              onClick: () => {
                state.guard.selectedLogRefId = lg.log_ref_id;
                state.guard.logPickerOpen = false;
                renderGuardLogPickerModal();
                runGuardCheckOnce();
              },
            }));
          }

          bodyNodes.push(gEl('div', { className: 'guard-cand-row' + (isAct ? ' active' : '') }, [
            gEl('div', { className: 'guard-cand-main' }, [
              gEl('div', { className: 'guard-cand-top' }, topBadges),
              gEl('div', { className: 'guard-cand-prev', text: lg.preview || lg.label || '（无首句摘要）' }),
            ]),
            gEl('div', { style: 'display:flex;align-items:center;gap:6px;flex:none;' }, actionBtns),
          ]));
        }
      } else {
        bodyNodes.push(gEl('div', { className: 'muted', style: 'padding:10px 0;', text: '近 7 天未发现本机 Agent 会话，可直接从下方选择 Git 工作树监控。' }));
      }

      if (state.guard.worktrees.length) {
        bodyNodes.push(gEl('div', { className: 'guard-picker-sec', style: 'margin-top:8px;' }, [
          gEl('span', { text: '或者只盯当前仓库的 Git 工作树（无需日志）' }),
        ]));
        for (const wt of state.guard.worktrees) {
          bodyNodes.push(gEl('div', { className: 'guard-cand-row' }, [
            gEl('div', { className: 'guard-cand-main' }, [
              gEl('div', { className: 'guard-cand-top' }, [
                gEl('span', { className: 'pill muted', text: wt.is_main ? '主仓库' : '工作树' }),
                gEl('strong', { text: wt.label }),
                gEl('span', { className: 'mono', style: 'color:var(--muted);font-size:11px;', text: wt.branch }),
              ]),
            ]),
            gEl('button', {
              type: 'button', className: 'btn', text: '仅盯此工作树',
              onClick: () => runGuardQuickAttach({ worktree_id: wt.worktree_id }),
            }),
          ]));
        }
      }
    }

    bg.appendChild(gEl('div', { className: 'guard-modal' }, [
      gEl('div', { className: 'guard-modal-head' }, [
        gEl('strong', { id: 'logPickerTitle', text: '选择正在运行的任务（点一下立即开始监控）' }),
        gEl('button', {
          type: 'button', className: 'btn', text: '关闭 ✕',
          onClick: () => { state.guard.logPickerOpen = false; renderGuardLogPickerModal(); },
        }),
      ]),
      gEl('div', { className: 'guard-modal-body' }, bodyNodes),
      gEl('div', { className: 'guard-modal-foot' }, [
        gEl('button', {
          type: 'button', className: 'btn', text: '高级：手写目录红线…',
          onClick: async () => {
            state.guard.logPickerOpen = false;
            renderGuardLogPickerModal();
            await refreshGuardWorktrees();
            state.guard.newPinError = '';
            state.guard.newPinModalOpen = true;
            renderGuardNewPinModal();
          },
        }),
        gEl('button', {
          type: 'button', className: 'btn', text: '关闭',
          onClick: () => { state.guard.logPickerOpen = false; renderGuardLogPickerModal(); },
        }),
      ]),
    ]));
  }

  function renderGuardSettingsModal() {
    const bg = $('guardSettingsModal');
    if (!bg) return;
    bg.textContent = '';
    if (!state.guard.settingsModalOpen) {
      bg.classList.add('hidden');
      return;
    }
    bg.classList.remove('hidden');

    const notifyChk = gEl('input', {
      id: 'guardNotifyToggle', type: 'checkbox', checked: state.guard.notifyEnabled,
      onChange: (e) => { state.guard.notifyEnabled = Boolean(e.target.checked); },
    });
    const intSel = gEl('select', {
      id: 'guardIntervalSelect', className: 'guard-input',
      onChange: (e) => { state.guard.intervalSec = Number(e.target.value || 5); },
    }, [5, 10, 30].map((s) => gEl('option', {
      value: String(s),
      text: `每 ${s} 秒自动检查一次`,
      selected: Number(state.guard.intervalSec) === s,
    })));

    const bodyNodes = [
      gEl('label', { className: 'guard-chk' }, [notifyChk, '发现严重问题或打转时发送 macOS 桌面通知']),
      gEl('div', { className: 'guard-field' }, [
        gEl('label', { for: 'guardIntervalSelect', text: '自动刷新频率' }),
        intSel,
      ]),
    ];

    if (state.guard.pins.length > 1) {
      const pinSel = gEl('select', {
        id: 'guardPinSelect', className: 'guard-input',
        onChange: (e) => { state.guard.selectedPinId = e.target.value; },
      }, state.guard.pins.map((p) => gEl('option', {
        value: p.pin_id,
        text: `${p.goal_outcome || p.pin_id} (${p.pin_id})`,
        selected: p.pin_id === state.guard.selectedPinId,
      })));
      bodyNodes.push(gEl('div', { className: 'guard-field' }, [
        gEl('label', { for: 'guardPinSelect', text: '切换已保存的任务规则（可选）' }),
        pinSel,
      ]));
    }

    bodyNodes.push(gEl('div', {
      style: 'padding-top:8px;border-top:1px solid var(--hairline-soft);display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;',
    }, [
      gEl('span', { className: 'muted', text: '需要限制 Agent 不能修改某些目录？' }),
      gEl('button', {
        id: 'openNewPinBtn', type: 'button', className: 'btn', text: '高级：设置目录红线…',
        onClick: async () => {
          state.guard.settingsModalOpen = false;
          renderGuardSettingsModal();
          await refreshGuardWorktrees();
          state.guard.newPinError = '';
          state.guard.newPinModalOpen = true;
          renderGuardNewPinModal();
        },
      }),
    ]));

    bg.appendChild(gEl('div', { className: 'guard-modal guard-modal-sm' }, [
      gEl('div', { className: 'guard-modal-head' }, [
        gEl('strong', { id: 'guardSettingsTitle', text: '监控设置与高级规则' }),
        gEl('button', {
          type: 'button', className: 'btn', text: '关闭 ✕',
          onClick: () => { state.guard.settingsModalOpen = false; renderGuardSettingsModal(); },
        }),
      ]),
      gEl('div', { className: 'guard-modal-body' }, bodyNodes),
      gEl('div', { className: 'guard-modal-foot' }, [
        gEl('button', {
          type: 'button', className: 'btn btn-primary', text: '完成',
          onClick: () => { state.guard.settingsModalOpen = false; renderGuard($('surfaceRoot')); },
        }),
      ]),
    ]));
  }

  function stepKindIcon(kind, status) {
    if (status === 'running') return '⏳';
    if (status === 'resolved_err') return '↩️';
    if (kind === 'alert') return '⚠️';
    if (kind === 'edit') return '✏️';
    if (kind === 'command') return status === 'error' ? '❌' : '💻';
    if (kind === 'subagent') return '🤖';
    if (kind === 'read_group' || kind === 'read') return '📖';
    return '🔹';
  }

  function buildTechDetailsEl(snap, activePinMeta, finding) {
    const sc = snap?.source_coverage || {};
    const lines = [];
    if (finding) {
      lines.push(`rule_code: ${finding.code} (${finding.severity})`);
      lines.push(`lifecycle: ${finding.lifecycle} · #${finding.occurrence_seq || 1}`);
      if (finding.file_path) lines.push(`file_path: ${finding.file_path}`);
      if (finding.line) lines.push(`line: L${finding.line}`);
      for (const ref of (finding.evidence_refs || []).slice(0, 3)) {
        lines.push(`evidence [${ref.evidence_type}]: ${ref.line ? 'L' + ref.line + ' ' : ''}${ref.field || ''} -> ${(ref.quote || '').slice(0, 90)}`);
      }
    }
    if (activePinMeta) {
      lines.push(`pin_id: ${activePinMeta.pin_id}`);
      lines.push(`base_commit: ${activePinMeta.base_commit || '-'}${sc.base_commit_fallback ? ' (fallback)' : ''}`);
      lines.push(`immutable: ${sc.checked_immutable_count || 0}/${sc.total_immutable_count || (activePinMeta.immutable_refs || []).length}`);
      lines.push(`allowed: ${(activePinMeta.allowed_globs || []).join(', ') || '*'}`);
      lines.push(`forbidden: ${(activePinMeta.forbidden_globs || []).join(', ') || 'none'}`);
    }
    lines.push(`coverage: git=${sc.git || '-'} · log=${sc.log || '-'} · obs=${snap?.observer_state || '-'}`);
    const det = gEl('details', { className: 'tech-details' }, [
      gEl('summary', { text: '技术详情（可选）' }),
      gEl('div', { className: 'guard-code', text: lines.join('\n') }),
    ]);
    return det;
  }

  function renderGuard(root, opts = {}) {
    // Preserve exact scroll & <details> open state so background live updates NEVER jump back to top!
    const prevTreeEl = $('guardStageFlow');
    const prevInspEl = $('guardInspector');
    const prevTechDet = prevInspEl ? prevInspEl.querySelector('details.tech-details') : null;
    const savedTreeScroll = prevTreeEl ? prevTreeEl.scrollTop : 0;
    const savedInspScroll = prevInspEl ? prevInspEl.scrollTop : 0;
    const savedWinScroll = window.scrollY || 0;
    const savedTechOpen = Boolean(prevTechDet && prevTechDet.open);

    root.textContent = '';
    syncGuardTopDot();
    renderGuardNewPinModal();
    renderGuardLogPickerModal();
    renderGuardSettingsModal();

    const page = gEl('main', { id: 'guardPage', className: 'guard-page' });
    root.appendChild(page);

    if (!state.guard.pins.length) {
      page.appendChild(gEl('section', { id: 'guardEmptyState', className: 'guard-empty' }, [
        gEl('span', { className: 'pill blue', text: '零配置实时监控 · 全大白话看懂 AI 进展' }),
        gEl('h2', { style: 'margin:4px 0 0;font-size:19px;', text: '选择一个正在运行的任务，开始实时追踪' }),
        gEl('p', {
          style: 'margin:0;color:var(--body);max-width:500px;line-height:1.6;',
          text: '点一下即可连接到你正在跑的 AI 对话：每发一轮消息都会自动续写到任务执行树上，清楚总结干了什么、改了什么文件、有没有报错打转。',
        }),
        gEl('button', {
          id: 'guardQuickPickBtn', type: 'button', className: 'btn btn-primary',
          style: 'padding:9px 20px;font-size:13.5px;',
          text: state.guard.busy ? '正在连接任务…' : '🔍 选择正在运行的任务',
          disabled: state.guard.busy,
          onClick: runGuardDiscoverLogs,
        }),
        gEl('div', { className: 'guard-empty-links' }, [
          gEl('button', {
            id: 'openNewPinBtn', type: 'button', className: 'guard-link-btn',
            text: '高级：手动配置目录红线与不可变文件',
            onClick: async () => {
              await refreshGuardWorktrees();
              state.guard.newPinError = '';
              state.guard.newPinModalOpen = true;
              renderGuardNewPinModal();
            },
          }),
        ]),
      ]));
      return;
    }

    const snap = state.guard.snapshot;
    const sc = snap?.source_coverage || {
      git: 'AVAILABLE',
      log: state.guard.selectedLogRefId ? 'AVAILABLE' : 'NOT_ATTACHED',
      log_worktree_correlation: 'NOT_ATTACHED',
      base_commit_fallback: false,
      checked_immutable_count: 0,
      total_immutable_count: 0,
      skipped_diff_files_count: 0,
    };
    const obs = snap?.observer_state || state.guard.observerState || 'IDLE';
    const findings = Array.isArray(snap?.findings) ? snap.findings : [];
    const activeAll = findings.filter((f) => f.lifecycle !== 'RECOVERED_EVIDENCE');
    const h = evaluateGuardHealth(snap);
    const activePinMeta = snap?.pin || state.guard.pins.find((p) => p.pin_id === state.guard.selectedPinId) || state.guard.pins[0];
    const turns = Array.isArray(snap?.stages) ? snap.stages : [];
    const isGitOnly = !snap || sc.log === 'NOT_ATTACHED' || sc.log === 'UNAVAILABLE' || !turns.length;

    const dismissedSet = new Set(state.nav.guard.dismissed_instance_ids || []);
    const expandedMap = state.nav.guard.expanded_ids || {};
    const activeVisible = activeAll.filter((f) => !dismissedSet.has(f.finding_instance_id));

    // Default selection: latest turn (when log attached) or git_delta (when Git-only)
    if (!state.nav.guard.selected_node_id) {
      if (!isGitOnly && turns.length) {
        state.nav.guard.selected_node_id = turns[turns.length - 1].id;
      } else {
        state.nav.guard.selected_node_id = 'git_delta';
      }
    }

    // ---------- 1) Minimal Plain-Chinese Top Bar ----------
    const projName = snap?.task_project || activePinMeta?.project_label || snap?.worktree_label || '当前任务';
    const provText = snap?.task_provider && snap.task_provider !== 'git'
      ? providerDisplayName(snap.task_provider)
      : (sc.git === 'AVAILABLE' ? '仅本地代码目录' : 'AI 对话');
    const topVerb = obs === 'WATCHING' ? '正在监控' : (obs === 'STOPPED' ? '已暂停监控' : '已连接');

    let dotCls = 'guard-active-dot muted';
    let chipCls = 'guard-status-chip muted';
    let chipText = '已暂停';
    let chipClick = null;

    if (h.hasP0) {
      const p0Cnt = activeAll.filter((f) => f.severity === 'P0').length;
      const firstP0 = activeAll.find((f) => f.severity === 'P0');
      dotCls = 'guard-active-dot fail';
      chipCls = 'guard-status-chip fail';
      chipText = `发现 ${p0Cnt} 项严重问题：${firstP0?.plain_title || '需要处理'}`;
      chipClick = () => {
        state.guard.handoffOpen = false;
        state.nav.guard.selected_node_id = 'fence_' + firstP0.guardrail;
        state.nav.guard.finding_instance_id = firstP0.finding_instance_id;
        renderGuard($('surfaceRoot'));
      };
    } else if (h.hasP1) {
      const p1Cnt = activeAll.filter((f) => f.severity === 'P1').length;
      const firstP1 = activeAll.find((f) => f.severity === 'P1');
      dotCls = 'guard-active-dot amber';
      chipCls = 'guard-status-chip amber';
      chipText = `发现 ${p1Cnt} 条提醒：${firstP1?.plain_title || '建议查看'}`;
      chipClick = () => {
        state.guard.handoffOpen = false;
        state.nav.guard.selected_node_id = 'fence_' + firstP1.guardrail;
        state.nav.guard.finding_instance_id = firstP1.finding_instance_id;
        renderGuard($('surfaceRoot'));
      };
    } else if (obs === 'WATCHING') {
      if (sc.git === 'UNAVAILABLE' || sc.log === 'UNAVAILABLE') {
        dotCls = 'guard-active-dot amber';
        chipCls = 'guard-status-chip amber';
        chipText = '部分数据源不可用';
      } else if (sc.git === 'NOT_BOUND') {
        dotCls = 'guard-active-dot';
        chipCls = 'guard-status-chip ok';
        chipText = '运行正常（仅对话监控）';
      } else {
        dotCls = 'guard-active-dot';
        chipCls = 'guard-status-chip ok';
        chipText = '运行正常';
      }
    } else if (obs === 'IDLE' && !snap) {
      chipText = '点击「开始监控」开始';
    }

    const statusChipEl = gEl('span', chipClick ? gInteractive({ className: chipCls, text: chipText }, chipClick) : { className: chipCls, text: chipText });

    page.appendChild(gEl('section', { id: 'guardControlBar', className: 'guard-topbar' }, [
      gEl('div', { className: 'guard-topbar-left' }, [
        gEl('span', { className: dotCls }),
        gEl('span', { className: 'guard-topbar-title', text: `${topVerb}：${projName}（${provText}）` }),
        statusChipEl,
      ]),
      gEl('div', { className: 'guard-topbar-actions' }, [
        gEl('button', {
          id: 'guardDiscoverLogBtn', type: 'button', className: 'btn',
          text: '切换任务',
          onClick: runGuardDiscoverLogs,
        }),
        gEl('button', {
          id: 'guardWatchToggleBtn', type: 'button',
          className: obs === 'WATCHING' ? 'btn' : 'btn btn-primary',
          text: obs === 'WATCHING' ? '暂停监控' : '开始监控',
          disabled: state.guard.busy,
          onClick: toggleGuardWatch,
        }),
        gEl('button', {
          id: 'guardSettingsBtn', type: 'button', className: 'btn',
          text: '⚙ 设置',
          onClick: () => { state.guard.settingsModalOpen = true; renderGuardSettingsModal(); },
        }),
      ]),
    ]));

    // ---------- 2) Left Canvas: Expandable Live Task Execution Tree ----------
    const canvas = gEl('section', { id: 'guardCanvas', className: 'guard-canvas' });
    const inspector = gEl('aside', { id: 'guardInspector', className: 'guard-inspector' });

    // Alert Strip (plain Chinese, calm, non-overlapping)
    const alertRegion = gEl('div', { id: 'guardAlertRegion' });
    if (snap?.log_error_note) {
      alertRegion.appendChild(gEl('div', { className: 'guard-alert-banner degraded' }, [
        gEl('div', { className: 'guard-alert-text' }, [
          gEl('strong', { text: '对话日志暂时断开' }),
          gEl('span', { text: snap.log_error_note }),
        ]),
        gEl('div', { className: 'guard-alert-actions' }, [
          gEl('button', { type: 'button', className: 'btn', text: '重新选择任务', onClick: runGuardDiscoverLogs }),
        ]),
      ]));
    }
    if (activeVisible.length > 0) {
      const p0 = activeVisible.find((f) => f.severity === 'P0');
      const lead = p0 || activeVisible[0];
      alertRegion.appendChild(gEl('div', { className: 'guard-alert-banner' + (p0 ? '' : ' p1') }, [
        gEl('div', { className: 'guard-alert-text' }, [
          gEl('strong', { text: (p0 ? '🔴 严重问题：' : '🟡 运行提醒：') + (lead.plain_title || lead.title) }),
          gEl('span', { style: 'color:var(--body);', text: lead.plain_what || lead.summary || '' }),
        ]),
        gEl('div', { className: 'guard-alert-actions' }, [
          gEl('button', {
            type: 'button', className: p0 ? 'btn btn-primary' : 'btn', text: '查看怎么处理 →',
            onClick: () => {
              state.guard.handoffOpen = false;
              state.nav.guard.selected_node_id = 'fence_' + lead.guardrail;
              state.nav.guard.finding_instance_id = lead.finding_instance_id;
              renderGuard($('surfaceRoot'));
            },
          }),
          gEl('button', {
            type: 'button', className: 'guard-mini-btn', text: '忽略',
            onClick: () => {
              dismissedSet.add(lead.finding_instance_id);
              state.nav.guard.dismissed_instance_ids = Array.from(dismissedSet);
              renderGuard($('surfaceRoot'));
            },
          }),
        ]),
      ]));
    }
    if (alertRegion.childNodes.length > 0) canvas.appendChild(alertRegion);

    // Tree Header
    const allExpanded = !isGitOnly && turns.length > 0 && turns.every((t) => expandedMap[t.id] !== false && (expandedMap[t.id] === true || t.is_latest));
    const treeHeaderActions = [];
    if (!isGitOnly && turns.length > 0) {
      treeHeaderActions.push(gEl('button', {
        type: 'button', className: 'guard-mini-btn',
        text: allExpanded ? '全部收起' : '全部展开',
        onClick: () => {
          const next = !allExpanded;
          for (const t of turns) expandedMap[t.id] = next;
          state.nav.guard.expanded_ids = expandedMap;
          renderGuard($('surfaceRoot'));
        },
      }));
    }
    treeHeaderActions.push(gEl('button', {
      id: 'guardCheckOnceBtn', type: 'button', className: 'guard-mini-btn',
      text: state.guard.busy ? '刷新中…' : '立即刷新',
      disabled: state.guard.busy,
      onClick: runGuardCheckOnce,
    }));

    canvas.appendChild(gEl('div', { className: 'guard-section-bar' }, [
      gEl('div', { className: 'guard-section-title' }, [
        gEl('span', { text: isGitOnly ? '代码改动监视' : '任务执行树' }),
        gEl('span', {
          className: 'pill ' + (obs === 'WATCHING' ? 'blue' : 'muted'),
          text: isGitOnly
            ? `连接后变动 ${(snap?.changed_files || []).length} 个文件`
            : `共 ${turns.length} 轮对话 · ${obs === 'WATCHING' ? '实时同步中' : '已暂停同步'}`,
        }),
      ]),
      gEl('div', { className: 'guard-section-actions' }, treeHeaderActions),
    ]));

    // Tree Container (`#guardStageFlow`)
    const treeEl = gEl('div', { id: 'guardStageFlow', className: 'guard-tree' });
    const findingByPath = new Map();
    for (const f of activeAll) {
      if (f.file_path) findingByPath.set(f.file_path, f);
    }

    if (isGitOnly) {
      const changedList = snap?.changed_files || [];
      const initList = snap?.initial_dirty || [];
      const hasGitP0 = activeAll.some((f) => f.guardrail === 'scope' || f.guardrail === 'baseline');
      const deltaExp = expandedMap.git_delta !== false;

      const deltaCard = gEl('div', {
        className: `guard-turn${hasGitP0 ? ' alert-p0' : ' latest'}${state.nav.guard.selected_node_id === 'git_delta' ? ' sel' : ''}`,
      }, [
        gEl('div', gInteractive({ className: 'guard-turn-head' }, () => {
          state.guard.handoffOpen = false;
          state.nav.guard.selected_node_id = 'git_delta';
          state.nav.guard.finding_instance_id = null;
          renderGuard($('surfaceRoot'));
        }), [
          gEl('span', { className: 'guard-turn-num', text: '改' }),
          gEl('div', { className: 'guard-turn-main' }, [
            gEl('div', { className: 'guard-turn-title-row' }, [
              gEl('span', { className: 'guard-turn-title', text: snap ? `监控开始后新增改动 ${changedList.length} 个文件` : '点击上方「开始监控」开始检测改动' }),
              changedList.length > 0
                ? gEl('button', {
                    type: 'button', className: 'guard-turn-toggle',
                    text: deltaExp ? '▾ 收起' : `▸ 展开 (${changedList.length})`,
                    onClick: (e) => { e.stopPropagation(); expandedMap.git_delta = !deltaExp; state.nav.guard.expanded_ids = expandedMap; renderGuard($('surfaceRoot')); },
                  })
                : null,
            ]),
            gEl('div', { className: 'guard-turn-summary', text: hasGitP0 ? '检测到改到了受保护的文件，请点击标红文件查看处理建议。' : (changedList.length ? '目前所有改动都在允许范围内。' : '当前代码目录还没有新的改动。') }),
          ]),
        ]),
      ]);

      if (deltaExp && changedList.length > 0) {
        const stepsWrap = gEl('div', { className: 'guard-steps' });
        for (const item of changedList) {
          const badF = findingByPath.get(item.path);
          stepsWrap.appendChild(gEl('div', gInteractive({
            className: 'guard-step' + (badF ? ' err' : ''),
          }, () => {
            state.guard.handoffOpen = false;
            if (badF) {
              state.nav.guard.selected_node_id = 'fence_' + badF.guardrail;
              state.nav.guard.finding_instance_id = badF.finding_instance_id;
            } else {
              state.nav.guard.selected_node_id = 'git_delta';
              state.nav.guard.finding_instance_id = null;
            }
            renderGuard($('surfaceRoot'));
          }), [
            gEl('div', { className: 'guard-step-left' }, [
              gEl('span', { className: 'guard-step-icon', text: badF ? '⚠️' : '✏️' }),
              gEl('div', { className: 'guard-step-body' }, [
                gEl('div', { className: 'guard-step-title mono', text: item.path }),
                gEl('div', { className: 'guard-step-sub', text: badF ? (badF.plain_title || '越界修改') : (item.state === 'NEW_SINCE_ATTACH' ? '监控后新增改动' : '监控前已有改动，刚被再次修改') }),
              ]),
            ]),
            badF ? gEl('span', { className: 'pill fail', text: '越界' }) : gEl('span', { className: 'pill ok', text: '正常' }),
          ]));
        }
        deltaCard.appendChild(stepsWrap);
      }
      treeEl.appendChild(deltaCard);

      if (initList.length > 0) {
        treeEl.appendChild(gEl('div', { className: 'guard-turn' }, [
          gEl('div', { className: 'guard-turn-head' }, [
            gEl('span', { className: 'guard-turn-num', text: '旧' }),
            gEl('div', { className: 'guard-turn-main' }, [
              gEl('div', { className: 'guard-turn-title', text: `开始监控前已有的未提交文件（${initList.length} 个）` }),
              gEl('div', { className: 'guard-turn-summary', text: initList.slice(0, 4).map((x) => x.path).join('、') + (initList.length > 4 ? ' 等' : '') }),
            ]),
          ]),
        ]));
      }

      treeEl.appendChild(gEl('div', { className: 'guard-live-tail' }, [
        gEl('span', { text: '提示：当前只盯本地代码目录。' }),
        gEl('button', { type: 'button', className: 'guard-mini-btn blue', text: '关联正在运行的 AI 对话 →', onClick: runGuardDiscoverLogs }),
      ]));
    } else {
      const phaseFilters = state.nav.guard.phase_filters || {};
      const makeFlowArrow = (caption) => gEl('div', { className: 'guard-flow-conn', 'aria-hidden': 'true' }, [
        gEl('span', { className: 'guard-flow-conn-line' }, [
          gEl('span', { text: '│' }),
          gEl('span', { text: '▼' }),
        ]),
        caption ? gEl('span', { text: caption }) : null,
      ]);

      turns.forEach((turn, tIdx) => {
        if (tIdx > 0) treeEl.appendChild(makeFlowArrow('下一轮对话'));
        const steps = Array.isArray(turn.children) ? turn.children : [];
        const phases = Array.isArray(turn.phases) ? turn.phases : [];
        const st = turn.stats || {};
        const unresErr = Number(st.errors_unresolved || 0);
        const resErr = Number(st.errors_resolved || 0);
        const isExp = expandedMap[turn.id] !== undefined ? Boolean(expandedMap[turn.id]) : Boolean(turn.is_latest);
        const isSel = state.nav.guard.selected_node_id === turn.id;
        let turnCls = 'guard-turn';
        if (turn.status === 'alert_p0') turnCls += ' alert-p0';
        else if (turn.status === 'alert_p1') turnCls += ' alert-p1';
        else if (turn.is_latest) turnCls += ' latest';
        if (isSel) turnCls += ' sel';

        const activeFilter = phaseFilters[turn.id] || null; // null | 'all' | 'errors' | phaseKey

        const badges = [];
        if (turn.is_latest && obs === 'WATCHING') {
          badges.push(gEl('span', { className: 'pill blue', text: turn.status === 'running' ? '进行中' : '最新' }));
        }
        if (turn.alert_badge) {
          badges.push(gEl('span', { className: 'pill ' + (turn.status === 'alert_p0' ? 'fail' : 'amber'), text: turn.alert_badge }));
        }
        const edCnt = (st.edited_files || []).length;
        if (edCnt > 0) badges.push(gEl('span', { className: 'pill', text: `改 ${edCnt} 文件` }));

        if (unresErr > 0) {
          badges.push(gEl('button', {
            type: 'button',
            className: 'guard-err-pill fail' + (activeFilter === 'errors' ? ' active' : ''),
            text: `✕ ${unresErr} 项未解决报错`,
            onClick: (e) => {
              e.stopPropagation();
              expandedMap[turn.id] = true;
              phaseFilters[turn.id] = activeFilter === 'errors' ? null : 'errors';
              state.nav.guard.expanded_ids = expandedMap;
              state.nav.guard.phase_filters = phaseFilters;
              const firstErr = steps.find((s) => s.status === 'error');
              if (firstErr && phaseFilters[turn.id] === 'errors') {
                state.nav.guard.selected_node_id = firstErr.id;
                state.nav.guard.finding_instance_id = firstErr.finding_instance_id || null;
              }
              renderGuard($('surfaceRoot'));
            },
          }));
        } else if (resErr > 0) {
          badges.push(gEl('button', {
            type: 'button',
            className: 'guard-err-pill' + (activeFilter === 'errors' ? ' active' : ''),
            text: `中途试错 ${resErr} 次（已通过）`,
            onClick: (e) => {
              e.stopPropagation();
              expandedMap[turn.id] = true;
              phaseFilters[turn.id] = activeFilter === 'errors' ? null : 'errors';
              state.nav.guard.expanded_ids = expandedMap;
              state.nav.guard.phase_filters = phaseFilters;
              const firstRes = steps.find((s) => s.status === 'resolved_err');
              if (firstRes && phaseFilters[turn.id] === 'errors') {
                state.nav.guard.selected_node_id = firstRes.id;
                state.nav.guard.finding_instance_id = firstRes.finding_instance_id || null;
              }
              renderGuard($('surfaceRoot'));
            },
          }));
        }

        if (steps.length > 0) {
          badges.push(gEl('button', {
            type: 'button', className: 'guard-turn-toggle',
            text: isExp ? '▾ 收起' : `▸ 展开流程`,
            onClick: (e) => {
              e.stopPropagation();
              expandedMap[turn.id] = !isExp;
              state.nav.guard.expanded_ids = expandedMap;
              renderGuard($('surfaceRoot'));
            },
          }));
        }

        const turnMainChildren = [
          gEl('div', { className: 'guard-turn-title-row' }, [
            gEl('span', { className: 'guard-turn-title', text: turn.user_title || `第 ${turn.turn_index} 轮对话` }),
            gEl('div', { className: 'guard-turn-badges' }, badges),
          ]),
          gEl('div', { className: 'guard-turn-summary', text: turn.summary_zh || '' }),
        ];
        if (turn.assistant_preview) {
          turnMainChildren.push(gEl('div', { className: 'guard-turn-reply', text: `回复摘要：${turn.assistant_preview}` }));
        }

        const turnCard = gEl('div', { className: turnCls, 'data-turn-id': turn.id }, [
          gEl('div', gInteractive({ className: 'guard-turn-head' }, () => {
            state.guard.handoffOpen = false;
            state.nav.guard.selected_node_id = turn.id;
            state.nav.guard.finding_instance_id = null;
            renderGuard($('surfaceRoot'));
          }), [
            gEl('span', { className: 'guard-turn-num', text: String(turn.turn_index || '') }),
            gEl('div', { className: 'guard-turn-main' }, turnMainChildren),
          ]),
        ]);

        if (isExp && steps.length > 0) {
          // Mini Phase Flow Bar (`📖 查资料 → ✏️ 改代码 → 💻 跑测试`)
          if (phases.length > 0) {
            const pBar = gEl('div', { className: 'guard-phase-bar' });
            phases.forEach((ph, pIdx) => {
              if (pIdx > 0) pBar.appendChild(gEl('span', { className: 'guard-phase-arrow', text: '→' }));
              const isPAct = activeFilter === ph.key;
              pBar.appendChild(gEl('button', {
                type: 'button',
                className: `guard-phase-node ${ph.tone || ''}${isPAct ? ' active' : ''}`,
                onClick: (e) => {
                  e.stopPropagation();
                  phaseFilters[turn.id] = isPAct ? null : ph.key;
                  state.nav.guard.phase_filters = phaseFilters;
                  renderGuard($('surfaceRoot'));
                },
              }, [
                gEl('span', { text: `${ph.icon} ${ph.label}` }),
                gEl('span', { className: 'guard-phase-node-sub', text: ph.summary }),
              ]));
            });
            if (steps.length > 6) {
              pBar.appendChild(gEl('button', {
                type: 'button',
                className: 'guard-mini-btn' + (activeFilter === 'all' ? ' blue' : ''),
                text: activeFilter === 'all' ? '收起明细' : `全部 ${steps.length} 步`,
                onClick: (e) => {
                  e.stopPropagation();
                  phaseFilters[turn.id] = activeFilter === 'all' ? null : 'all';
                  state.nav.guard.phase_filters = phaseFilters;
                  renderGuard($('surfaceRoot'));
                },
              }));
            }
            turnCard.appendChild(pBar);
          }

          // Determine which detailed steps to display:
          // - If a filter is active ('errors' / 'all' / phaseKey), show matching steps;
          // - Else if turn has <= 6 steps (or unresolved error steps), show them right away so short turns & active errors are immediately visible!
          let visibleSteps = [];
          if (activeFilter === 'errors') {
            visibleSteps = steps.filter((s) => s.status === 'error' || s.status === 'resolved_err' || s.severity);
          } else if (activeFilter === 'all') {
            visibleSteps = steps;
          } else if (activeFilter) {
            visibleSteps = steps.filter((s) => s.phase === activeFilter);
          } else if (steps.length <= 6) {
            visibleSteps = steps;
          } else if (unresErr > 0) {
            visibleSteps = steps.filter((s) => s.status === 'error' || s.severity);
          }

          if (visibleSteps.length > 0) {
            const stepsWrap = gEl('div', { className: 'guard-steps' });
            for (const stp of visibleSteps) {
              const stpSel = state.nav.guard.selected_node_id === stp.id;
              const stpCls = 'guard-step'
                + (stp.status === 'error' || stp.severity === 'P0'
                  ? ' err'
                  : (stp.status === 'resolved_err'
                    ? ' resolved-err'
                    : (stp.status === 'warn' || stp.severity === 'P1' ? ' warn' : '')))
                + (stpSel ? ' sel' : '');
              let stpPill = null;
              if (stp.status === 'running') stpPill = gEl('span', { className: 'pill blue', text: '执行中' });
              else if (stp.severity === 'P0') stpPill = gEl('span', { className: 'pill fail', text: '严重问题' });
              else if (stp.severity === 'P1') stpPill = gEl('span', { className: 'pill amber', text: '提醒' });
              else if (stp.status === 'error') stpPill = gEl('span', { className: 'pill fail', text: '未解决报错' });
              else if (stp.status === 'resolved_err') stpPill = gEl('span', { className: 'pill amber', text: '中途报错·已修通' });
              else if (stp.kind === 'command') stpPill = gEl('span', { className: 'pill ok', text: '通过' });

              stepsWrap.appendChild(gEl('div', gInteractive({ className: stpCls }, () => {
                state.guard.handoffOpen = false;
                state.nav.guard.selected_node_id = stp.id;
                state.nav.guard.finding_instance_id = stp.finding_instance_id || null;
                renderGuard($('surfaceRoot'));
              }), [
                gEl('div', { className: 'guard-step-left' }, [
                  gEl('span', { className: 'guard-step-icon', text: stepKindIcon(stp.kind, stp.status) }),
                  gEl('div', { className: 'guard-step-body' }, [
                    gEl('div', { className: 'guard-step-title', text: stp.title || stp.text || '' }),
                    stp.detail && stp.detail !== stp.title
                      ? gEl('div', { className: 'guard-step-sub', text: stp.detail })
                      : null,
                  ]),
                ]),
                stpPill,
              ]));
            }
            turnCard.appendChild(stepsWrap);
          }
        }
        treeEl.appendChild(turnCard);
      });

      if (obs === 'WATCHING') {
        treeEl.appendChild(makeFlowArrow('持续续写'));
        treeEl.appendChild(gEl('div', { className: 'guard-live-tail' }, [
          gEl('span', { className: 'guard-active-dot' }),
          gEl('span', { text: '正在实时监听本对话：你发出的下一轮消息和 Agent 执行步骤会自动续写到这里。' }),
        ]));
      }
    }
    canvas.appendChild(treeEl);

    // Compact Bottom 3-Guardrail Strip (`#guardFenceGrid`, 100% plain Chinese!)
    const activeByG = (g) => activeAll.filter((f) => f.guardrail === g);
    const g1Active = activeByG('baseline');
    const g2Active = activeByG('scope');
    const g3Active = activeByG('behavior');
    const gGitUnbound = sc.git === 'NOT_BOUND';
    const g3LogMissing = sc.log === 'NOT_ATTACHED' || sc.log === 'UNAVAILABLE';

    const fenceChips = [
      {
        id: 'fence_baseline', domId: 'fenceBaseline',
        tone: g1Active.length ? 'fail' : gGitUnbound ? '' : (snap && sc.git === 'AVAILABLE' ? 'ok' : 'amber'),
        label: '🛡️ 基准与测试',
        badge: g1Active.length ? ['fail', `${g1Active.length} 异常`] : gGitUnbound ? ['muted', '未绑定仓'] : ['ok', '正常'],
        sub: g1Active.length
          ? (g1Active[0].plain_title || '基准或测试有异常')
          : gGitUnbound
            ? '非当前仓库，仅监控对话行为'
            : `保护 ${sc.checked_immutable_count || 0}/${sc.total_immutable_count || (activePinMeta.immutable_refs || []).length} 基准文件与测试`,
        list: g1Active,
      },
      {
        id: 'fence_scope', domId: 'fenceScope',
        tone: g2Active.length ? 'fail' : gGitUnbound ? '' : (snap && sc.git === 'AVAILABLE' ? 'ok' : 'amber'),
        label: '🚧 目录红线',
        badge: g2Active.length ? ['fail', `${g2Active.length} 越界`] : gGitUnbound ? ['muted', '未绑定仓'] : ['ok', '未越界'],
        sub: g2Active.length
          ? (g2Active[0].plain_title || '改到了禁区文件')
          : gGitUnbound
            ? '仅在当前仓库任务下生效'
            : ((activePinMeta.forbidden_globs || []).length ? `已锁定 ${(activePinMeta.forbidden_globs || []).join('、')}` : '未设置额外禁区（可在设置里添加）'),
        list: g2Active,
      },
      {
        id: 'fence_behavior', domId: 'fenceBehavior',
        tone: g3LogMissing ? '' : g3Active.some((f) => f.severity === 'P0') ? 'fail' : g3Active.length ? 'amber' : 'ok',
        label: '🧭 行为防跑偏',
        badge: g3LogMissing ? ['muted', '未连对话'] : g3Active.length ? [g3Active.some((f) => f.severity === 'P0') ? 'fail' : 'amber', `${g3Active.length} 提醒`] : ['ok', '平稳'],
        sub: g3LogMissing
          ? '选择正在运行的对话后自动开启'
          : g3Active.length
            ? (g3Active[0].plain_title || '发现跑偏提醒')
            : '无死循环、无来回打转、无口头误报通过',
        list: g3Active,
      },
    ];

    const fenceGrid = gEl('div', { id: 'guardFenceGrid', className: 'guard-fence-grid' });
    for (const c of fenceChips) {
      fenceGrid.appendChild(gEl('div', gInteractive({
        id: c.domId,
        className: `guard-fence-chip ${c.tone}${state.nav.guard.selected_node_id === c.id ? ' sel' : ''}`,
      }, () => {
        state.guard.handoffOpen = false;
        state.nav.guard.selected_node_id = c.id;
        state.nav.guard.finding_instance_id = c.list.length ? c.list[0].finding_instance_id : null;
        renderGuard($('surfaceRoot'));
      }), [
        gEl('div', { className: 'guard-fence-chip-top' }, [
          gEl('span', { text: c.label }),
          gEl('span', { className: 'pill ' + c.badge[0], text: c.badge[1] }),
        ]),
        gEl('div', { className: 'guard-fence-chip-sub', text: c.sub }),
      ]));
    }
    canvas.appendChild(fenceGrid);

    // ---------- 3) Right Inspector: Plain-Chinese Answers Only ----------
    const selId = state.nav.guard.selected_node_id;
    let selTurn = null;
    let selStep = null;
    for (const t of turns) {
      if (t.id === selId) { selTurn = t; break; }
      for (const s of (t.children || [])) {
        if (s.id === selId) { selTurn = t; selStep = s; break; }
      }
      if (selStep) break;
    }

    let gFilter = null;
    if (selId === 'fence_baseline') gFilter = 'baseline';
    else if (selId === 'fence_scope') gFilter = 'scope';
    else if (selId === 'fence_behavior') gFilter = 'behavior';

    const groupFindings = gFilter ? findings.filter((f) => f.guardrail === gFilter) : [];
    let matchedFinding = state.nav.guard.finding_instance_id
      ? findings.find((f) => f.finding_instance_id === state.nav.guard.finding_instance_id)
      : null;
    if (!matchedFinding && groupFindings.length > 0) matchedFinding = groupFindings[0];

    if (matchedFinding) {
      // Case A: Plain-Chinese Alert / Problem View
      const isP0 = matchedFinding.severity === 'P0';
      const isRec = matchedFinding.lifecycle === 'RECOVERED_EVIDENCE';

      if (groupFindings.length > 1) {
        const tabs = gEl('div', { style: 'display:flex;gap:5px;flex-wrap:wrap;' });
        groupFindings.forEach((gf, idx) => {
          tabs.appendChild(gEl('button', {
            type: 'button',
            className: 'guard-mini-btn' + (gf.finding_instance_id === matchedFinding.finding_instance_id ? ' blue' : ''),
            text: `问题 ${idx + 1}`,
            onClick: () => { state.nav.guard.finding_instance_id = gf.finding_instance_id; renderGuard($('surfaceRoot')); },
          }));
        });
        inspector.appendChild(tabs);
      }

      inspector.appendChild(gEl('div', { style: 'display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;' }, [
        gEl('span', { className: 'pill ' + (isRec ? 'ok' : isP0 ? 'fail' : 'amber'), text: isRec ? '已恢复' : (isP0 ? '严重问题' : '运行提醒') }),
        turns.length ? gEl('button', {
          type: 'button', className: 'guard-mini-btn', text: '← 回到最新一轮',
          onClick: () => {
            state.nav.guard.selected_node_id = turns[turns.length - 1].id;
            state.nav.guard.finding_instance_id = null;
            renderGuard($('surfaceRoot'));
          },
        }) : null,
      ]));

      inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, [
        gEl('div', { className: 'guard-insp-label', text: '出了啥问题' }),
        gEl('div', { style: 'font-weight:700;font-size:14px;color:var(--ink);', text: matchedFinding.plain_title || matchedFinding.title }),
        gEl('div', { className: isP0 ? 'guard-insp-fail-box' : 'guard-insp-warn-box', text: matchedFinding.plain_what || matchedFinding.summary || '' }),
        matchedFinding.file_path
          ? gEl('div', { className: 'guard-file-chips' }, [gEl('span', { className: 'guard-file-chip', text: `涉及文件：${matchedFinding.file_path}` })])
          : null,
      ]));

      const corrPrompt = matchedFinding.correction_prompt || '请先暂停当前操作，汇报现在改了哪些文件、遇到了什么卡点，等我确认后再继续。';
      const copyPromptBtn = gEl('button', { type: 'button', className: 'btn btn-primary', text: '一键复制纠偏指令（发给 Agent）' });
      copyPromptBtn.addEventListener('click', () => copyGuardTextHonest(corrPrompt, copyPromptBtn));

      const fixNodes = [
        gEl('div', { className: 'guard-insp-label', text: '我该怎么叫停或纠正' }),
        gEl('div', { style: 'color:var(--body);line-height:1.5;', text: matchedFinding.plain_action || '复制下面这段话直接发给正在跑的 Agent：' }),
        gEl('div', { className: 'guard-insp-prompt', text: corrPrompt }),
        gEl('div', { style: 'display:flex;gap:7px;flex-wrap:wrap;' }, [
          copyPromptBtn,
          !isRec ? gEl('button', {
            type: 'button', className: 'btn', text: '忽略这条提醒',
            onClick: () => {
              dismissedSet.add(matchedFinding.finding_instance_id);
              state.nav.guard.dismissed_instance_ids = Array.from(dismissedSet);
              if (turns.length) {
                state.nav.guard.selected_node_id = turns[turns.length - 1].id;
                state.nav.guard.finding_instance_id = null;
              }
              renderGuard($('surfaceRoot'));
            },
          }) : null,
        ]),
      ];

      if (matchedFinding.diff_cmd) {
        fixNodes.push(gEl('div', { style: 'font-weight:600;margin-top:4px;', text: '本地核对与撤销命令（PRC 只读，不会替你执行）' }));
        fixNodes.push(gEl('div', { className: 'guard-code', text: matchedFinding.diff_cmd }));
        if (matchedFinding.can_safe_checkout && matchedFinding.restore_cmd) {
          fixNodes.push(gEl('div', { className: 'guard-code', text: matchedFinding.restore_cmd }));
          const cpUndo = gEl('button', { type: 'button', className: 'guard-mini-btn', text: '复制单文件撤销命令' });
          cpUndo.addEventListener('click', () => copyGuardTextHonest(matchedFinding.restore_cmd, cpUndo));
          fixNodes.push(cpUndo);
        }
      }
      inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, fixNodes));
      inspector.appendChild(buildTechDetailsEl(snap, activePinMeta, matchedFinding));
    } else if (selStep && selTurn) {
      // Case B: Specific Sub-step Details
      const isErr = selStep.status === 'error';
      const isResErr = selStep.status === 'resolved_err';
      inspector.appendChild(gEl('div', { style: 'display:flex;align-items:center;justify-content:space-between;gap:8px;' }, [
        gEl('span', {
          className: 'pill ' + (isErr ? 'fail' : isResErr ? 'amber' : selStep.status === 'running' ? 'blue' : 'ok'),
          text: isErr ? '未解决报错' : isResErr ? '中途报错 · 已修通' : selStep.status === 'running' ? '正在执行' : '正常完成',
        }),
        gEl('button', {
          type: 'button', className: 'guard-mini-btn', text: `← 回到第 ${selTurn.turn_index} 轮总览`,
          onClick: () => { state.nav.guard.selected_node_id = selTurn.id; renderGuard($('surfaceRoot')); },
        }),
      ]));

      const whatNodes = [
        gEl('div', { className: 'guard-insp-label', text: '这一步干了啥' }),
        gEl('div', { style: 'font-weight:700;font-size:13.5px;color:var(--ink);', text: `${stepKindIcon(selStep.kind, selStep.status)} ${selStep.title}` }),
        selStep.detail ? gEl('div', { style: 'color:var(--body);line-height:1.5;', text: selStep.detail }) : null,
      ];
      if ((selStep.files || []).length > 0) {
        whatNodes.push(gEl('div', { className: 'guard-file-chips' }, selStep.files.map((f) => gEl('span', { className: 'guard-file-chip', text: f }))));
      }
      if (selStep.output) {
        whatNodes.push(gEl('div', { className: 'guard-insp-label', style: 'margin-top:4px;', text: '命令 / 操作输出摘要' }));
        whatNodes.push(gEl('div', { className: 'guard-code', text: selStep.output }));
      }
      inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, whatNodes));

      if (isErr) {
        const errPrompt = `刚才这一步「${selStep.title}」报错了。请先分析为什么报错，不要盲目重试，告诉我根因和修复方案。`;
        const cpBtn = gEl('button', { type: 'button', className: 'btn btn-primary', text: '一键复制纠偏指令（发给 Agent）' });
        cpBtn.addEventListener('click', () => copyGuardTextHonest(errPrompt, cpBtn));
        inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, [
          gEl('div', { className: 'guard-insp-label', text: '出了啥问题 / 怎么纠正' }),
          gEl('div', { className: 'guard-insp-fail-box', text: '这一步执行报错了，目前还没有看到后续修通的记录。可以发下面这句话叫停：' }),
          gEl('div', { className: 'guard-insp-prompt', text: errPrompt }),
          cpBtn,
        ]));
      } else if (isResErr) {
        inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, [
          gEl('div', { className: 'guard-insp-label', text: '现在还需要处理吗？' }),
          gEl('div', { className: 'guard-insp-ok-box', text: '✅ 这一步属于开发过程中的中途试错，后面的命令已经修通并验证通过，通常无需叫停。' }),
        ]));
      } else {
        inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, [
          gEl('div', { className: 'guard-insp-label', text: '有没有出问题' }),
          gEl('div', { className: 'guard-insp-ok-box', text: '✅ 这一步正常执行，没有发现异常。' }),
        ]));
      }
      inspector.appendChild(buildTechDetailsEl(snap, activePinMeta, null));
    } else if (selTurn) {
      // Case C: Conversation Turn Plain-Chinese Summary
      const st = selTurn.stats || {};
      const turnFindings = (selTurn.finding_ids || []).map((fid) => findings.find((f) => f.finding_instance_id === fid)).filter(Boolean);
      const unresErr = Number(st.errors_unresolved || 0);
      const resErr = Number(st.errors_resolved || 0);
      const badgeCls = selTurn.status === 'alert_p0' ? 'fail' : selTurn.status === 'alert_p1' ? 'amber' : selTurn.status === 'running' ? 'blue' : unresErr > 0 ? 'fail' : 'ok';
      const badgeTxt = selTurn.status === 'alert_p0' ? '发现严重问题' : selTurn.status === 'alert_p1' ? '有运行提醒' : selTurn.status === 'running' ? '正在执行' : unresErr > 0 ? `${unresErr} 项未解决报错` : (resErr > 0 ? '已通过（含中途试错）' : '本轮正常');

      inspector.appendChild(gEl('div', { style: 'display:flex;align-items:center;justify-content:space-between;gap:8px;' }, [
        gEl('strong', { style: 'font-size:14px;', text: `第 ${selTurn.turn_index} 轮对话详情` }),
        gEl('span', { className: 'pill ' + badgeCls, text: badgeTxt }),
      ]));

      const whatNodes = [
        gEl('div', { className: 'guard-insp-label', text: '你当时提的要求' }),
        gEl('div', { className: 'guard-insp-quote', text: selTurn.user_prompt || selTurn.user_title }),
        gEl('div', { className: 'guard-insp-label', style: 'margin-top:4px;', text: '这一轮干了啥' }),
        gEl('div', { style: 'color:var(--ink);font-weight:500;line-height:1.5;', text: selTurn.summary_zh || '本轮暂无记录' }),
      ];
      if ((st.edited_files || []).length > 0) {
        whatNodes.push(gEl('div', { className: 'guard-insp-label', style: 'margin-top:4px;', text: `修改的文件（${st.edited_files.length} 个）` }));
        whatNodes.push(gEl('div', { className: 'guard-file-chips' }, st.edited_files.map((f) => gEl('span', { className: 'guard-file-chip', text: f }))));
      }
      if ((st.subagents || []).length > 0) {
        whatNodes.push(gEl('div', { className: 'guard-insp-label', style: 'margin-top:4px;', text: '派发的子代理' }));
        whatNodes.push(gEl('div', { className: 'guard-file-chips' }, st.subagents.map((a) => gEl('span', { className: 'guard-file-chip', text: `🤖 ${a}` }))));
      }
      if (selTurn.assistant_reply) {
        whatNodes.push(gEl('div', { className: 'guard-insp-label', style: 'margin-top:4px;', text: 'Agent 最后回复摘要（自述，以实际测试为准）' }));
        whatNodes.push(gEl('div', { className: 'guard-insp-quote', text: selTurn.assistant_reply.slice(0, 380) + (selTurn.assistant_reply.length > 380 ? '…' : '') }));
      }
      inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, whatNodes));

      // Section 2: Any issues?
      const issueNodes = [gEl('div', { className: 'guard-insp-label', text: '出了啥问题 / 需要纠正吗？' })];
      if (turnFindings.length > 0) {
        const tf = turnFindings[0];
        issueNodes.push(gEl('div', { className: tf.severity === 'P0' ? 'guard-insp-fail-box' : 'guard-insp-warn-box', text: `${tf.plain_title || tf.title}：${tf.plain_what || ''}` }));
        issueNodes.push(gEl('button', {
          type: 'button', className: 'btn btn-primary', text: '查看纠偏指令与处理方法 →',
          onClick: () => {
            state.nav.guard.selected_node_id = 'fence_' + tf.guardrail;
            state.nav.guard.finding_instance_id = tf.finding_instance_id;
            renderGuard($('surfaceRoot'));
          },
        }));
      } else if (unresErr > 0) {
        issueNodes.push(gEl('div', { className: 'guard-insp-fail-box', text: `这一轮仍有 ${unresErr} 项命令报错未解决，点下方按钮直接查看报错输出与纠偏话术。` }));
        issueNodes.push(gEl('button', {
          type: 'button', className: 'btn btn-primary', text: `直达未解决报错 (${unresErr}) →`,
          onClick: () => {
            const pMap = state.nav.guard.phase_filters || {};
            expandedMap[selTurn.id] = true;
            pMap[selTurn.id] = 'errors';
            state.nav.guard.expanded_ids = expandedMap;
            state.nav.guard.phase_filters = pMap;
            const firstErr = (selTurn.children || []).find((s) => s.status === 'error');
            if (firstErr) state.nav.guard.selected_node_id = firstErr.id;
            renderGuard($('surfaceRoot'));
          },
        }));
      } else if (resErr > 0) {
        issueNodes.push(gEl('div', { className: 'guard-insp-ok-box', text: `✅ 这一轮开发过程中途试错 ${resErr} 次，但后续命令均已修通通过，目前没有未解决的报错。` }));
        issueNodes.push(gEl('button', {
          type: 'button', className: 'guard-mini-btn', text: `查看这 ${resErr} 次中途试错记录 →`,
          onClick: () => {
            const pMap = state.nav.guard.phase_filters || {};
            expandedMap[selTurn.id] = true;
            pMap[selTurn.id] = 'errors';
            state.nav.guard.expanded_ids = expandedMap;
            state.nav.guard.phase_filters = pMap;
            const firstRes = (selTurn.children || []).find((s) => s.status === 'resolved_err');
            if (firstRes) state.nav.guard.selected_node_id = firstRes.id;
            renderGuard($('surfaceRoot'));
          },
        }));
      } else {
        issueNodes.push(gEl('div', { className: 'guard-insp-ok-box', text: '✅ 这一轮目前没有发现越界、报错打转或测试造假，无需叫停。' }));
      }

      const handoffSummary = [
        `接续任务：${projName}`,
        `- 刚才完成了第 ${selTurn.turn_index} 轮：${selTurn.user_title}`,
        `- 本轮实际进展：${selTurn.summary_zh}`,
        (st.edited_files || []).length ? `- 改动文件：${st.edited_files.join('、')}` : null,
        activeAll.length ? `- 需要注意的提醒：${activeAll.map((f) => f.plain_title || f.title).join('；')}` : '- 当前状态正常，无告警。',
        '- 请先核对现场后继续下一步。',
      ].filter(Boolean).join('\n');
      const cpSummaryBtn = gEl('button', { type: 'button', className: 'btn', text: '复制本轮进度摘要（方便续聊）' });
      cpSummaryBtn.addEventListener('click', () => copyGuardTextHonest(handoffSummary, cpSummaryBtn));
      issueNodes.push(cpSummaryBtn);

      inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, issueNodes));
      inspector.appendChild(buildTechDetailsEl(snap, activePinMeta, null));
    } else {
      // Case D: Git-Only or Guardrail Clean Info (honest when active findings exist!)
      const isFenceSel = selId === 'fence_baseline' || selId === 'fence_scope' || selId === 'fence_behavior';
      const titleMap = {
        fence_baseline: '🛡️ 基准与测试保护',
        fence_scope: '🚧 目录红线',
        fence_behavior: '🧭 行为防跑偏',
        git_delta: '代码目录监控概览',
      };
      const explainMap = {
        fence_baseline: gGitUnbound
          ? '当前监控的对话不属于这个本地仓库，因此暂未启用仓库文件保护；对话层的防打转监控正常运行中。'
          : '自动保护你锁定的核心基准文件不被意外改动，同时防止 Agent 偷偷删除测试或加上 skip 蒙混过关。目前一切正常。',
        fence_scope: gGitUnbound
          ? '当前监控的是其他项目的对话，仅在监控当前仓库时启用目录红线。'
          : ((activePinMeta.forbidden_globs || []).length
            ? `已锁定禁止修改：${activePinMeta.forbidden_globs.join('、')}。目前没有越界改动。`
            : '目前没有设置额外的禁止修改目录。如果想限制 Agent 不能碰某些文件夹，点右上角「⚙ 设置」→「高级：设置目录红线」即可。'),
        fence_behavior: g3LogMissing
          ? '点右上角「切换任务」选一个正在运行的对话后，会自动帮你盯着：是否卡死打转、是否来回改、是否测试报错却自称已通过。'
          : '正在实时盯紧 5 种常见跑偏：测试报错却说通过、同报错连撞 3 次、来回切换方案、重复相同动作、评审轮次过多。目前运行平稳。',
        git_delta: snap
          ? (activeAll.length > 0
            ? `当前代码目录（${snap.worktree_label || projName}）检测到 ${activeAll.length} 项异常：${activeAll[0].plain_title || activeAll[0].title}。`
            : `当前正在监视本地代码目录（${snap.worktree_label || projName}）。开始监控后新增改动 ${(snap.changed_files || []).length} 个文件，目前没有发现越界或改坏测试。`)
          : '点击上方「开始监控」即可实时追踪代码目录改动。',
      };

      const dNodes = [
        gEl('div', { className: 'guard-insp-label', text: isFenceSel ? '这条护栏在帮你盯什么' : '当前监控概览' }),
        gEl('div', { style: 'font-weight:700;font-size:14px;color:var(--ink);', text: titleMap[selId] || '当前任务概览' }),
        gEl('div', {
          className: (!isFenceSel && activeAll.length > 0) ? (h.hasP0 ? 'guard-insp-fail-box' : 'guard-insp-warn-box') : 'guard-insp-ok-box',
          text: explainMap[selId] || '当前监控运行正常。',
        }),
      ];
      if (!isFenceSel && activeAll.length > 0) {
        const leadA = activeAll[0];
        dNodes.push(gEl('button', {
          type: 'button', className: 'btn btn-primary', text: '查看怎么处理 →',
          onClick: () => {
            state.nav.guard.selected_node_id = 'fence_' + leadA.guardrail;
            state.nav.guard.finding_instance_id = leadA.finding_instance_id;
            renderGuard($('surfaceRoot'));
          },
        }));
      }
      inspector.appendChild(gEl('div', { className: 'guard-insp-sec' }, dNodes));
      inspector.appendChild(buildTechDetailsEl(snap, activePinMeta, null));
    }

    page.appendChild(gEl('div', { className: 'guard-main' }, [canvas, inspector]));

    // Restore exact scroll & <details> open state so reading NEVER jumps back to top!
    if (savedTechOpen) {
      const nextDet = inspector.querySelector('details.tech-details');
      if (nextDet) nextDet.open = true;
    }
    if (savedTreeScroll > 0) treeEl.scrollTop = savedTreeScroll;
    if (savedInspScroll > 0) inspector.scrollTop = savedInspScroll;
    if (opts.restoreScroll && Number(state.nav.guard.scroll_top || 0) > 0) {
      window.scrollTo(0, Number(state.nav.guard.scroll_top || 0));
    } else if (savedWinScroll > 0) {
      window.scrollTo(0, savedWinScroll);
    }
  }

  // ---------- Event Wiring ----------
  function init() {
    document.querySelectorAll('.stab').forEach((btn) => {
      btn.onclick = async () => {
        const target = btn.dataset.surface;
        if (target === state.currentSurface) return;
        captureCurrentScroll();
        closeHealthDrawer(false);
        closeEvolveDrawer(false);
        state.currentSurface = target;
        syncHeader();
        if (target === 'evolve') {
          await loadEvolve().catch((err) => showToast(`刷新 Evolve 状态失败：${err.message}`, 'err'));
        } else if (target === 'health') {
          await loadHealthLatest().catch((err) => showToast(`刷新体检快照失败：${err.message}`, 'err'));
        } else if (target === 'guard') {
          await loadGuardStatus().catch((err) => showToast(`加载实时监控失败：${err.message}`, 'err'));
        }
        ensureGuardPolling();
        renderSurface({ restoreScroll: target === 'trace' || target === 'health' || target === 'guard', skipAutoFit: state.nav.agents.fitted });
      };
    });

    $('runSelect').onchange = async (e) => {
      const sid = e.target.value;
      if (!sid) return;
      state.navStack = [];
      renderReturnBar();
      const ok = await loadRun(sid);
      if (ok) renderSurface();
    };

    $('returnBtn').onclick = () => popReturnFrame();
    $('deleteRunBtn').onclick = handleDeleteCurrentRun;
    $('openDiscoverBtn').onclick = () => openDiscoverModal(true);
    $('rescanDiscoverBtn').onclick = runDiscoverScan;
    $('discoverDaysSelect').onchange = runDiscoverScan;
    $('closeDiscoverBtn').onclick = closeDiscoverModal;
    $('cancelDiscoverBtn').onclick = closeDiscoverModal;
    $('submitDiscoverImportBtn').onclick = handleDiscoverImport;
    $('discoverModalBackdrop').onclick = (e) => { if (e.target === $('discoverModalBackdrop')) closeDiscoverModal(); };
    $('openImportBtn').onclick = openImportModal;
    $('importProvider').onchange = () => { showAutoDetectHint(null); syncImportProviderUi(); };
    $('importFile').onchange = async () => {
      const f = $('importFile').files?.[0];
      if (!f) return;
      // Read up to 256 KB so large Codex session_meta line #1 is never truncated mid-JSON!
      const sample = await f.slice(0, 262144).text().catch(() => '');
      const det = detectProviderFromContent(sample, f.name);
      if (det) {
        $('importProvider').value = det;
        syncImportProviderUi();
        showAutoDetectHint(det);
      } else {
        $('importProvider').value = 'auto';
        syncImportProviderUi();
        showAutoDetectHint(null);
      }
    };
    $('closeImportBtn').onclick = closeImportModal;
    $('cancelImportBtn').onclick = closeImportModal;
    $('importForm').onsubmit = handleImportSubmit;
    $('closeDrawerBtn').onclick = () => closeEvolveDrawer(true);
    $('evolveDrawerBackdrop').onclick = () => closeEvolveDrawer(true);
    $('closeHealthDrawerBtn').onclick = () => closeHealthDrawer(true);
    $('healthDrawerBackdrop').onclick = () => closeHealthDrawer(true);
    $('closeEventModalBtn').onclick = () => $('eventModalBackdrop').classList.add('hidden');
    $('eventModalBackdrop').onclick = (e) => { if (e.target === $('eventModalBackdrop')) $('eventModalBackdrop').classList.add('hidden'); };
    $('copyEventBtn').onclick = () => {
      navigator.clipboard?.writeText(state.modalCopyText).catch(() => {});
      $('copyEventBtn').textContent = '已复制 ✓';
      setTimeout(() => { if ($('copyEventBtn')) $('copyEventBtn').textContent = '复制全文'; }, 1000);
    };

    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      if (!$('eventModalBackdrop').classList.contains('hidden')) $('eventModalBackdrop').classList.add('hidden');
      else if (state.guard.newPinModalOpen) { state.guard.newPinModalOpen = false; state.guard.newPinError = ''; renderGuardNewPinModal(); }
      else if (state.guard.logPickerOpen) { state.guard.logPickerOpen = false; renderGuardLogPickerModal(); }
      else if (state.guard.settingsModalOpen) { state.guard.settingsModalOpen = false; renderGuardSettingsModal(); }
      else if (evolveBindState.open) closeEvolveBindModal();
      else if (!$('discoverModalBackdrop').classList.contains('hidden')) closeDiscoverModal();
      else if (!$('importModalBackdrop').classList.contains('hidden')) closeImportModal();
      else if (!$('healthDrawer').classList.contains('hidden')) closeHealthDrawer(true);
      else if (!$('evolveDrawer').classList.contains('hidden')) closeEvolveDrawer(true);
    });

    bootstrap().catch((err) => {
      showToast(`初始化失败：${err.message}`, 'err');
    });
  }

  init();
})();
