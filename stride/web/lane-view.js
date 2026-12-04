import {byId, request, text} from './transport.js';
import {makeViewport} from './canvas-view.js';

const CODE_TEXT = {
  'lane-cap': '超过分段跨步上限',
  bound: '越出过道边界',
  'goal-miss': '未踩上指定位置',
  'unknown-candidate': '候选不在表中',
  'missing-selection': '该拍缺少选择',
  'no-complete-path': '不存在全程可行解',
  continuity: '链不连续'
};

const pad = (value, size) => String(value).padStart(size, '0');

function notify(copy, failure = false) {
  const notice = byId('notice');
  notice.textContent = copy;
  notice.hidden = false;
  notice.toggleAttribute('data-error', failure);
}

function downloadJson(pack, name) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(pack)], {type: 'application/json'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function createLaneView() {
  let mainState = null;
  let result = null;
  let activePlanId = 'steady';
  let customSelection = null;
  let running = false;
  let baseTick = 0;
  let baseTimer = null;
  let wired = false;
  const baseViewport = makeViewport('lane-base-canvas');

  const laneCanvas = byId('lane-canvas');
  const ctx = laneCanvas.getContext('2d');

  function guard(fn) {
    return async () => {
      if (running) return;
      running = true;
      try { await fn(); }
      catch (failure) {
        notify(failure instanceof SyntaxError ? '脚步包不是有效的 JSON' : failure.message, true);
      } finally { running = false; }
    };
  }

  function laneScenes() {
    return (mainState?.doc?.scenes ?? []).filter(scene => scene.lane);
  }

  function laneSceneId() {
    return byId('lane-scene').value;
  }

  function activePlan() {
    return result?.plans.find(plan => plan.id === activePlanId)
      ?? result?.plans.find(plan => plan.id === result.recommendation)
      ?? result?.plans[1]
      ?? result?.plans[0]
      ?? null;
  }

  function fillSceneChoices(selected) {
    const select = byId('lane-scene');
    const scenes = laneScenes();
    select.replaceChildren(...scenes.map(scene => {
      const option = text('option', scene.label);
      option.value = scene.id;
      return option;
    }));
    if (selected && scenes.some(scene => scene.id === selected)) select.value = selected;
    else if (!scenes.some(scene => scene.id === select.value)) select.value = scenes[0]?.id ?? '';
  }

  async function runLane(selection = null) {
    if (!mainState?.doc) throw new Error('动作图尚未载入');
    const sceneId = laneSceneId();
    if (!sceneId) throw new Error('当前动作图没有带过道约束的场景');
    const payload = {document: mainState.doc, scene: sceneId};
    if (selection) payload.selection = selection;
    const answer = await request('lane', payload);
    result = answer;
    customSelection = selection;
    if (selection) activePlanId = 'custom';
    else if (!answer.plans.some(plan => plan.id === activePlanId)) {
      activePlanId = answer.recommendation ?? 'steady';
    }
    baseTick = 0;
    render();
    notify(`过道求值完成 · ${answer.lane.label} · ${answer.ticks} 个落脚拍`);
  }

  function showPackReport(report) {
    const pick = report.lane;
    const plan = pick.report;
    result = {
      scene: report.scene.id, sceneLabel: report.scene.label,
      mirror: report.scene.mirror, speed: report.scene.speed,
      direction: report.scene.mirror ? -1 : 1,
      lane: pick.lane, ticks: plan.beats.length,
      source: plan.beats.map(beat => ({
        index: beat.index, tick: beat.tick, clip: report.scene.id, frame: beat.frame,
        crossed: beat.crossed, events: beat.events, delta: beat.baseDelta, world: null
      })),
      base: report.trace, plans: [plan], recommendation: plan.feasible ? plan.id : null
    };
    activePlanId = plan.id;
    customSelection = plan.id === 'custom' ? pick.selection : null;
    fillSceneChoices(report.scene.id);
    baseTick = 0;
    render();
    notify(`脚步交接包复验通过 · 方案「${plan.label}」· ${plan.feasible ? '全程可接受' : '存在失败拍'}`);
  }

  /* ---------------- 过道根轨画布 ---------------- */

  function drawLane() {
    const width = laneCanvas.clientWidth;
    const height = laneCanvas.clientHeight;
    if (width <= 0 || height <= 0 || !result) return;
    const dpi = window.devicePixelRatio || 1;
    laneCanvas.width = Math.round(width * dpi);
    laneCanvas.height = Math.round(height * dpi);
    ctx.setTransform(dpi, 0, 0, dpi, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = '#101a1f';
    ctx.fillRect(0, 0, width, height);

    const lane = result.lane;
    const allWorlds = [lane.bounds.low, lane.bounds.high, lane.goal.at];
    for (const plan of result.plans) {
      for (const beat of plan.beats) {
        if (Number.isInteger(beat.world)) allWorlds.push(beat.world);
      }
    }
    for (const item of result.source) if (item.world != null) allWorlds.push(item.world);
    const minW = Math.min(...allWorlds) - 4;
    const maxW = Math.max(...allWorlds) + 4;
    const padX = 46;
    const xOf = world => padX + (world - minW) / Math.max(1, maxW - minW) * (width - padX * 2);

    // 网格与边界墙
    ctx.strokeStyle = '#22323a';
    ctx.lineWidth = 1;
    for (let x = padX; x < width - padX; x += 34) {
      ctx.beginPath(); ctx.moveTo(x, 10); ctx.lineTo(x, height - 12); ctx.stroke();
    }
    for (const bound of [lane.bounds.low, lane.bounds.high]) {
      const x = xOf(bound);
      ctx.setLineDash([5, 5]);
      ctx.strokeStyle = '#7a4a44';
      ctx.beginPath(); ctx.moveTo(x, 14); ctx.lineTo(x, height - 14); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = '#d98b82';
      ctx.font = '10px ui-monospace, monospace';
      ctx.fillText(`边界 ${bound}`, x - 20, 12);
    }

    // 过道分段带
    const bandTop = 26, bandH = 46;
    const segmentTint = {entry: 'rgba(164,238,210,0.10)', narrow: 'rgba(255,201,131,0.16)', hall: 'rgba(124,155,150,0.12)'};
    for (const seg of lane.segments) {
      const x1 = xOf(seg.low), x2 = xOf(seg.high);
      ctx.fillStyle = segmentTint[seg.id] ?? 'rgba(124,155,150,0.10)';
      ctx.strokeStyle = seg.id === 'narrow' ? '#c98d4f' : '#3c555c';
      ctx.lineWidth = 1.2;
      roundRect(x1, bandTop, Math.max(3, x2 - x1), bandH, 7);
      ctx.fill(); ctx.stroke();
      ctx.fillStyle = seg.id === 'narrow' ? '#ffc983' : '#a9babd';
      ctx.font = '11px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(`${seg.label} · 跨步≤${seg.maxStride}`, (x1 + x2) / 2, bandTop + 19);
      ctx.fillStyle = '#7d9299';
      ctx.font = '10px ui-monospace, monospace';
      ctx.fillText(`[${seg.low} … ${seg.high}]`, (x1 + x2) / 2, bandTop + 36);
    }
    ctx.textAlign = 'left';

    // 目标标记（目标落脚拍的引导线）
    const goalX = xOf(lane.goal.at);
    ctx.setLineDash([3, 4]);
    ctx.strokeStyle = '#ffd396';
    ctx.lineWidth = 1.4;
    ctx.beginPath(); ctx.moveTo(goalX, bandTop + bandH + 6); ctx.lineTo(goalX, height - 18); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = '#ffd396';
    ctx.beginPath();
    ctx.moveTo(goalX, bandTop + bandH + 4); ctx.lineTo(goalX - 6, bandTop + bandH + 14);
    ctx.lineTo(goalX + 6, bandTop + bandH + 14); ctx.closePath(); ctx.fill();
    ctx.font = 'bold 11px system-ui, sans-serif';
    ctx.fillText(`${lane.goal.label} ${lane.goal.at} · 第 ${result.source[lane.goal.beat]?.tick ?? lane.goal.beat} 拍`,
      Math.min(goalX + 8, width - 190), bandTop + bandH + 26);

    // 源片段根轨（ faint dashed 参考）
    const sourceY = bandTop + bandH + 40;
    ctx.strokeStyle = 'rgba(169,186,189,0.55)';
    ctx.lineWidth = 1.2;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    result.source.forEach((item, i) => {
      const x = xOf(item.world);
      if (i === 0) ctx.moveTo(x, sourceY); else ctx.lineTo(x, sourceY);
    });
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = '#8fa3a8';
    ctx.font = '10px system-ui, sans-serif';
    ctx.fillText('源片段镜像快进根轨（不修改）', padX, sourceY - 7);

    // 每条方案一行轨迹
    const rowGap = 52;
    result.plans.forEach((plan, k) => {
      const y = sourceY + 34 + k * rowGap;
      const active = plan.id === activePlanId;
      if (active) {
        ctx.fillStyle = 'rgba(164,238,210,0.06)';
        roundRect(8, y - 22, width - 16, 44, 8); ctx.fill();
      }
      ctx.fillStyle = active ? '#edf3ef' : '#8fa3a8';
      ctx.font = `${active ? 'bold ' : ''}11px system-ui, sans-serif`;
      ctx.fillText(plan.id === 'greedy' ? '贪心走法' : plan.id === 'steady' ? '全程可接受' : '自定义试选',
        12, y - 12);

      const color = plan.feasible ? '#a4eed2' : '#ffaba3';
      ctx.globalAlpha = active ? 1 : 0.55;
      ctx.strokeStyle = color;
      ctx.lineWidth = active ? 2.6 : 1.8;
      ctx.beginPath();
      plan.beats.forEach((beat, i) => {
        if (!Number.isInteger(beat.world)) return;
        const x = xOf(beat.world);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();
      plan.beats.forEach(beat => {
        if (!Number.isInteger(beat.world)) return;
        const x = xOf(beat.world);
        const failed = !beat.applied || beat.verdict === 'rejected';
        ctx.fillStyle = failed ? '#ff7d72' : color;
        ctx.beginPath(); ctx.arc(x, y, active ? 4 : 3, 0, Math.PI * 2); ctx.fill();
        if (failed) {
          ctx.strokeStyle = '#ff7d72'; ctx.lineWidth = 1.6;
          ctx.beginPath(); ctx.moveTo(x - 5, y - 5); ctx.lineTo(x + 5, y + 5);
          ctx.moveTo(x + 5, y - 5); ctx.lineTo(x - 5, y + 5); ctx.stroke();
        }
        ctx.fillStyle = active ? '#cfe3dd' : '#7d9299';
        ctx.font = '9px ui-monospace, monospace';
        ctx.textAlign = 'center';
        ctx.fillText(String(beat.tick), x, y + 15);
      });
      ctx.textAlign = 'left';
      ctx.globalAlpha = 1;

      const goalFailure = plan.failures.find(failure => failure.code === 'goal-miss');
      if (goalFailure) {
        const beat = plan.beats[lane.goal.beat];
        if (beat && Number.isInteger(beat.world)) {
          const x = xOf(beat.world);
          ctx.strokeStyle = '#ff7d72'; ctx.lineWidth = 2;
          ctx.beginPath(); ctx.arc(x, y, 9, 0, Math.PI * 2); ctx.stroke();
        }
      }
    });
  }

  function roundRect(x, y, w, h, r) {
    const radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + w, y, x + w, y + h, radius);
    ctx.arcTo(x + w, y + h, x, y + h, radius);
    ctx.arcTo(x, y + h, x, y, radius);
    ctx.arcTo(x, y, x + w, y, radius);
    ctx.closePath();
  }

  /* ---------------- 摘要与失败清单 ---------------- */

  function renderSummary(plan) {
    const box = byId('lane-plan-summary');
    box.replaceChildren();
    const status = text('div', '', `plan-status ${plan.feasible ? 'ok' : 'bad'}`);
    const goal = plan.goal;
    status.append(text('b', plan.feasible ? '全程可接受' : '存在失败拍'),
      text('span', `${plan.label}｜目标第 ${goal.tick} 拍（求值第 ${goal.beat + 1} 步）要到 ${goal.at}：实际 ${goal.actual ?? '—'}（${goal.met ? '达成' : '未达成'}）`));
    box.append(status);

    const failures = byId('lane-failures');
    failures.replaceChildren();
    if (!plan.failures.length) {
      failures.append(text('p', '本方案每个拍的候选都满足链连续与过道约束，并在目标拍踩上指定位置。', 'lane-ok'));
      return;
    }
    for (const failure of plan.failures) {
      const row = text('div', '', 'failure-row');
      const head = text('div', '', 'failure-head');
      head.append(text('span', `第 ${failure.tick} 拍 · 求值第 ${failure.beat + 1} 步`),
        text('code', failure.candidate ?? '—'),
        text('em', CODE_TEXT[failure.code] ?? failure.code));
      row.append(head, text('p', failure.message));
      if (failure.repairCandidates?.length) {
        const repairs = text('div', '', 'repair-row');
        repairs.append(text('span', '同前缀下可达成目标的候选：'));
        for (const cid of failure.repairCandidates) {
          const chip = text('button', cid, 'repair-chip');
          chip.onclick = guard(async () => {
            const selection = (activePlan()?.selection ?? []).slice();
            selection[failure.beat] = cid;
            await runLane(selection);
          });
          repairs.append(chip);
        }
        row.append(repairs);
      }
      failures.append(row);
    }
  }

  /* ---------------- 逐拍候选表 ---------------- */

  function renderBeatTable(plan) {
    const table = byId('lane-beat-table');
    table.replaceChildren();
    byId('lane-table-hint').textContent = '点击候选可把该拍替换为自定义选择并立即重算';
    result.source.forEach((sourceItem, i) => {
      const beat = plan.beats[i];
      const card = text('section', '', 'beat-card');
      const head = text('header', '', 'beat-card-head');
      head.append(text('b', `第 ${i + 1} 步`), text('span', `工作台拍 ${sourceItem.tick}`));
      card.append(head);

      const sourceLine = text('div', '', 'source-line');
      sourceLine.append(text('span', `源帧 ${sourceItem.crossed.join('、') || '尾停'}`));
      for (const event of sourceItem.events) {
        sourceLine.append(text('i', `${event.at}·${event.tag}`, 'event-tag'));
      }
      sourceLine.append(text('code', `源位移 ${sourceItem.delta}`));
      card.append(sourceLine);

      const options = text('div', '', 'option-list');
      for (const option of beat.options) {
        const button = text('button', '', `option-btn ${option.verdict}`);
        if (plan.candidate === option.candidate) button.classList.add('selected');
        button.append(text('span', option.label), text('code', `${option.delta > 0 ? '+' : ''}${option.delta}`));
        button.title = option.reasons.map(reason => reason.message).join('\n') || '链连续且满足本拍全部边界';
        button.onclick = guard(() => chooseCandidate(i, option.candidate));
        options.append(button);
      }
      card.append(options);

      const chosen = beat.options.find(option => option.candidate === plan.candidate);
      if (chosen && chosen.verdict === 'rejected') {
        card.append(text('small', chosen.reasons.map(reason => reason.message).join('；'), 'option-reject'));
      } else if (beat.applied) {
        card.append(text('small', `已生效 · 落脚世界坐标 ${beat.world}`, 'option-applied'));
      }
      table.append(card);
    });
  }

  async function chooseCandidate(beatIndex, candidateId) {
    const current = activePlan();
    const selection = (current?.selection ?? result.plans[1]?.selection ?? []).slice();
    while (selection.length < result.ticks) selection.push(null);
    selection[beatIndex] = candidateId;
    await runLane(selection);
  }

  /* ---------------- 普通预演侧画布与走带 ---------------- */

  function renderBase() {
    const rows = result.base.rows;
    baseTick = Math.min(baseTick, rows.length - 1);
    baseViewport(rows, baseTick);
    const row = rows[baseTick];
    byId('lane-base-tag').textContent = `拍 ${baseTick} · ${row.clip} · 源帧 ${row.frame} · 世界 ${row.world}`;
    byId('lane-base-playhead').max = rows.length - 1;
    byId('lane-base-playhead').value = baseTick;
    byId('lane-base-beat').textContent = `${pad(baseTick, 2)} / ${pad(rows.length - 1, 2)}`;
  }

  function pauseBase() {
    clearInterval(baseTimer);
    baseTimer = null;
    byId('lane-base-play').textContent = '播放';
  }

  function seekBase(value) {
    if (!result) return;
    const rows = result.base.rows;
    baseTick = Math.min(rows.length - 1, Math.max(0, value));
    renderBase();
  }

  function renderTabs() {
    for (const button of document.querySelectorAll('[data-lane-plan]')) {
      const id = button.dataset.lanePlan;
      button.hidden = id === 'custom' && !result.plans.some(plan => plan.id === 'custom');
      button.classList.toggle('active', id === activePlanId);
      button.setAttribute('aria-pressed', id === activePlanId ? 'true' : 'false');
    }
  }

  function render() {
    if (!result) return;
    if (!result.plans.some(plan => plan.id === activePlanId)) activePlanId = result.recommendation ?? result.plans[0].id;
    renderTabs();
    const plan = activePlan();
    renderSummary(plan);
    renderBeatTable(plan);
    renderBase();
    drawLane();
  }

  /* ---------------- 交接包 ---------------- */

  async function selectedPack() {
    const file = byId('lane-upload').files[0];
    if (!file) throw new Error('请先选择本地脚步交接包');
    if (file.size > 16 * 1024 * 1024) throw new Error('交接包超出大小上限');
    try { return JSON.parse(await file.text()); }
    catch { throw new Error('脚步交接包不是有效的 JSON 文件'); }
  }

  function ensureWired() {
    if (wired) return;
    wired = true;
    byId('lane-scene').onchange = guard(() => runLane());
    byId('lane-run').onclick = guard(() => runLane());
    for (const button of document.querySelectorAll('[data-lane-plan]')) {
      button.onclick = () => { activePlanId = button.dataset.lanePlan; render(); };
    }
    byId('lane-freeze').onclick = guard(async () => {
      if (!mainState?.revision) throw new Error('请先在「修订与交接」保存修订，再冻结选择');
      const plan = activePlan();
      const payload = {revision: mainState.revision, scene: laneSceneId()};
      if (activePlanId === 'custom') payload.selection = customSelection;
      else payload.plan = activePlanId;
      const pack = await request('lane-pack', payload);
      downloadJson(pack, `stride-lane-${laneSceneId()}-${activePlanId}-${mainState.revision.slice(0, 10)}.json`);
      notify(`已下载脚步选择交接包 · ${plan.label} · 可在修订与交接页复验重播`);
    });
    byId('lane-verify-pack').onclick = guard(async () => {
      const report = await request('verify', {pack: await selectedPack()});
      const lane = report.laneFeasible === undefined ? '' : ` · 脚步选择${report.laneFeasible ? '全程可接受' : '含失败拍'}`;
      notify(`交接包复验通过 · ${report.ticks} 拍${lane} · ${report.revision.slice(0, 10)}`);
    });
    byId('lane-replay-pack').onclick = guard(async () => {
      const report = await request('rehearse', {pack: await selectedPack()});
      if (!report.lane) throw new Error('该交接包不包含脚步选择');
      mainState = mainState ?? {};
      showPackReport(report);
    });

    byId('lane-base-play').onclick = () => {
      if (baseTimer) { pauseBase(); return; }
      if (!result) return;
      if (baseTick >= result.base.rows.length - 1) seekBase(0);
      byId('lane-base-play').textContent = '暂停';
      baseTimer = setInterval(() => {
        if (baseTick >= result.base.rows.length - 1) pauseBase();
        else seekBase(baseTick + 1);
      }, 150);
    };
    byId('lane-base-prev').onclick = () => { pauseBase(); seekBase(baseTick - 1); };
    byId('lane-base-next').onclick = () => { pauseBase(); seekBase(baseTick + 1); };
    byId('lane-base-playhead').oninput = event => { pauseBase(); seekBase(Number(event.currentTarget.value)); };
    new ResizeObserver(() => drawLane()).observe(laneCanvas);
  }

  return {
    async activate(state) {
      mainState = state;
      ensureWired();
      fillSceneChoices(state.scene && laneScenes().some(s => s.id === state.scene) ? state.scene : undefined);
      if (!laneScenes().length) {
        result = null;
        byId('lane-plan-summary').replaceChildren(text('p', '当前动作图没有过道约束场景；可在源资料中为场景添加 lane 定义。', 'lane-empty'));
        byId('lane-beat-table').replaceChildren();
        return;
      }
      await runLane();
    },
    showRehearsed(report, state) {
      if (state) mainState = state;
      ensureWired();
      showPackReport(report);
    }
  };
}
