// 续传工作台：开放会话列表、逐块状态、文件清单比对、补传记账与换代引导。
import { api, post, query } from './api.js';
import { actions, badge, button, download, node, notice, select, size } from './components.js';
import {
  CHUNK_SIZE, compareManifest, fileChunkDigests, formatDuration, formatRate,
  rememberSession, shortDigest, trafficPlan,
} from './resume-core.js';

const listRoot = () => select('#resume-list');
const detailRoot = () => select('#resume-detail');
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let refreshWorkspace = async () => {};

export function bindResumeBoard(refresh) {
  refreshWorkspace = refresh || refreshWorkspace;
}

export async function renderResumeList() {
  const root = listRoot();
  if (!root) return;
  const sessions = await api('/uploads?status=open');
  root.replaceChildren();
  if (!sessions.length) {
    root.append(node('p', '没有未完成的上传。点右上角“上传对象”选择文件；断网或关闭页面后，开放会话会列在这里，可接回原会话，已验真的块不会重发。', 'empty'));
    return;
  }
  const wrap = node('div', undefined, 'resume-cards');
  for (const session of sessions) wrap.append(renderCard(session));
  root.append(wrap);
}

function progressWrap(done, total, receivedBytes, totalBytes) {
  const wrap = node('div', undefined, 'progress-wrap');
  const bar = node('div', undefined, 'progress');
  const fill = node('i');
  fill.style.width = `${total ? Math.round((done / total) * 100) : 100}%`;
  bar.append(fill);
  const label = node('div', undefined, 'progress-label');
  label.textContent = `${done}/${total} 块已验真 · 已收 ${size(receivedBytes)}`
    + (totalBytes ? ` / 申报 ${size(totalBytes)}` : '');
  wrap.append(bar, label);
  return wrap;
}

function gapDescriptions(session) {
  const ranges = [];
  let offset = 0;
  for (const chunk of session.chunks || []) {
    const start = offset;
    const end = offset + (chunk.size || 0);
    offset = end;
    ranges.push({ ordinal: chunk.ordinal, start, end, size: chunk.size || 0 });
  }
  return session.missing_ordinals.map((ordinal) => {
    const range = ranges[ordinal];
    return range
      ? `第 ${ordinal + 1} 块待补：字节 [${range.start}, ${range.end}) · ${size(range.size)}`
      : `第 ${ordinal + 1} 块待补`;
  });
}

function renderCard(session) {
  const card = node('article', undefined, 'resume-card');
  if (session.head_changed) card.classList.add('is-stale');
  const title = node('div', undefined, 'resume-card-title');
  title.append(node('strong', session.key, 'key'));
  title.append(badge(
    session.head_changed
      ? `对象头已换代 v${session.base || '无'} → v${session.head_current}`
      : `对象头基线 v${session.base || '无'}`,
    session.head_changed));
  card.append(title);
  card.append(node('p',
    `${session.file_name ? `${session.file_name} · ` : ''}会话 ${session.id.slice(0, 12)}… · ${session.count} 块`
    + (session.inherited_ordinals?.length ? ` · 已继承 ${session.inherited_ordinals.length} 块` : ''),
    'resume-meta'));
  card.append(progressWrap(session.verified_ordinals.length, session.count,
    session.received_bytes, session.total_bytes));
  const gaps = gapDescriptions(session);
  card.append(node('p', gaps.length ? gaps.join('；') : '块已齐备，可发布', 'resume-gaps'));
  card.append(actions(
    button('继续续传', (event) => {
      event.currentTarget.disabled = true;
      openResumeDetail(session.id)
        .catch((error) => notice(error.message, true))
        .finally(() => { event.currentTarget.disabled = false; });
    }, 'primary'),
    button('中止会话', (event) => {
      event.currentTarget.disabled = true;
      (async () => {
        if (!window.confirm(`中止会话 ${session.id.slice(0, 8)}？其独有暂存块之后可被回收。`)) return;
        await post(`/uploads/${session.id}/abort`);
        notice('会话已中止');
        listRoot().hidden = false;
        detailRoot().hidden = true;
        await renderResumeList();
        await refreshWorkspace();
      })().catch((error) => notice(error.message, true))
        .finally(() => { event.currentTarget.disabled = false; });
    }),
  ));
  return card;
}

export async function openResumeDetail(sessionId, options = {}) {
  const root = detailRoot();
  root.hidden = false;
  listRoot().hidden = true;
  root.replaceChildren(node('p', '正在读取会话接收情况…'));
  const session = await api(`/uploads/${sessionId}`);
  rememberSession(session);
  const view = {
    session,
    file: options.file || null,
    fileChunks: null,
    comparison: null,
    sending: false,
    autoStart: Boolean(options.autoStart),
    autoPublish: Boolean(options.autoPublish),
    wireBytes: 0,
    attempts: 0,
    startedAt: 0,
  };
  renderDetail(root, view);
  if (options.file) await attachFile(view, options.file);
  return view;
}

function log(view, message) {
  const line = node('div', undefined, 'log-line');
  line.textContent = `[${new Date().toLocaleTimeString('zh-CN', { hour12: false })}] ${message}`;
  view.log.append(line);
  view.log.parentElement.scrollTop = view.log.parentElement.scrollHeight;
}

function renderDetail(root, view) {
  const session = view.session;
  root.replaceChildren();

  const head = node('div', undefined, 'resume-detail-head');
  const back = button('← 会话列表', () => {
    detailRoot().hidden = true;
    listRoot().hidden = false;
    renderResumeList().catch((error) => notice(error.message, true));
  });
  const heading = node('div', undefined, 'resume-detail-heading');
  heading.append(node('h3', `续传 ${session.key}`));
  heading.append(node('p', `${session.file_name ? `${session.file_name} · ` : ''}会话 ${session.id} · ${session.count} 块`));
  const badges = node('div', undefined, 'actions');
  badges.append(badge(session.status === 'open' ? '开放中' : session.status, session.status !== 'open'));
  head.append(back, heading, badges);
  root.append(head);

  view.staleBox = node('div', undefined, 'stale-banner');
  root.append(view.staleBox);
  renderStaleBanner(view);

  view.stats = node('div', undefined, 'resume-stats');
  root.append(view.stats);
  renderStats(view);

  const gridPanel = node('div', undefined, 'subpanel');
  gridPanel.append(node('h4', '逐块验真状态'));
  view.grid = node('div', undefined, 'chunk-grid');
  gridPanel.append(view.grid);
  root.append(gridPanel);
  renderGrid(view);

  view.gapBox = node('div', undefined, 'resume-gaps-detail');
  root.append(view.gapBox);
  renderGaps(view);

  const filePanel = node('div', undefined, 'subpanel resume-filebox');
  filePanel.append(node('h4', '重选文件并核对内容'));
  filePanel.append(node('p', '页面重开后浏览器不再持有原文件，请重新选择；同名同大小也会逐块比对 SHA-256，清单不符的块不会进入原会话。'));
  const fileLabel = node('label', undefined, 'resume-file-label');
  fileLabel.append(node('span', '选择要续传的本地文件'));
  view.fileInput = document.createElement('input');
  view.fileInput.type = 'file';
  view.fileInput.className = 'resume-file-input';
  view.fileInput.addEventListener('change', () => {
    const file = view.fileInput.files?.[0];
    if (!file) return;
    if (view.sending) {
      notice('补传正在进行，请等当前批次结束后再更换文件', true);
      view.fileInput.value = '';
      return;
    }
    attachFile(view, file).catch((error) => notice(error.message, true));
  });
  fileLabel.append(view.fileInput);
  filePanel.append(fileLabel);
  view.fileStatus = node('p', undefined, 'resume-file-status');
  filePanel.append(view.fileStatus);
  view.mismatchBox = node('div', undefined, 'mismatch-box');
  view.mismatchBox.hidden = true;
  filePanel.append(view.mismatchBox);
  root.append(filePanel);

  const actionPanel = node('div', undefined, 'subpanel');
  view.planLine = node('p', undefined, 'cost-line');
  actionPanel.append(view.planLine);
  view.liveLine = node('p', undefined, 'cost-line live');
  actionPanel.append(view.liveLine);
  view.resultBox = node('div', undefined, 'resume-result');
  view.resultBox.hidden = true;
  actionPanel.append(view.resultBox);

  view.resumeBtn = button('补传缺失块', (event) => {
    runWithButton(event.currentTarget, () => runResume(view));
  }, 'primary');
  view.publishBtn = button('发布版本', (event) => {
    runWithButton(event.currentTarget, () => publish(view));
  });
  view.rebaseBtn = button('基于最新对象头新开会话并继承已验真块', (event) => {
    runWithButton(event.currentTarget, () => rebaseAndOpen(view));
  });
  view.abortBtn = button('中止会话', (event) => {
    runWithButton(event.currentTarget, async () => {
      if (!window.confirm(`中止会话 ${view.session.id.slice(0, 8)}？`)) return;
      await post(`/uploads/${view.session.id}/abort`);
      notice('会话已中止');
      detailRoot().hidden = true;
      listRoot().hidden = false;
      await renderResumeList();
      await refreshWorkspace();
    });
  });
  actionPanel.append(actions(view.resumeBtn, view.publishBtn, view.rebaseBtn, view.abortBtn));
  view.log = node('div', undefined, 'resume-log');
  actionPanel.append(view.log);
  root.append(actionPanel);

  renderPlan(view);
  updateActions(view);
  log(view, `已接回会话：${session.verified_ordinals.length}/${session.count} 块验真，`
    + `缺口 [${session.missing_ordinals.join(', ') || '无'}]；对象头 ${session.head_changed ? '已换代' : '一致'}。`);
}

function runWithButton(control, action) {
  control.disabled = true;
  Promise.resolve()
    .then(action)
    .catch((error) => notice(error.message, true))
    .finally(() => { control.disabled = false; updateActions(null); });
}

function renderStaleBanner(view) {
  const s = view.session;
  if (!s.head_changed) {
    view.staleBox.hidden = true;
    view.staleBox.replaceChildren();
    return;
  }
  view.staleBox.hidden = false;
  view.staleBox.replaceChildren();
  view.staleBox.append(node('strong',
    `对象头已被同事发布换代：会话基线 v${s.base || '无'}，当前 v${s.head_current}。`));
  view.staleBox.append(node('span',
    '旧会话发布只会得到 409，不能盖过新对象头。请重新选择与本会话清单一致的原文件，然后点“基于最新对象头新开会话并继承已验真块”；已验真字节仍在块盘上，新会话不会重发。'));
}

function renderStats(view) {
  const s = view.session;
  const pendingBytes = s.chunks
    .filter((chunk) => chunk.state === 'pending')
    .reduce((total, chunk) => total + (chunk.size || 0), 0);
  const chips = [
    ['已验真块', `${s.verified_ordinals.length}/${s.count}`],
    ['已验真字节', size(s.received_bytes)],
    ['待补块', String(s.missing_ordinals.length)],
    ['待补字节（按清单）', size(pendingBytes)],
    ['当前对象头', s.head_current ? `v${s.head_current}` : '无'],
  ];
  view.stats.replaceChildren(...chips.map(([label, value]) => {
    const chip = node('div', undefined, 'stat-chip');
    chip.append(node('span', label), node('strong', value));
    return chip;
  }));
}

function renderGrid(view) {
  const mismatchSet = new Set((view.comparison?.mismatches || []).map((item) => item.ordinal));
  view.grid.replaceChildren();
  for (const chunk of view.session.chunks) {
    const cell = node('div', undefined, 'chunk-cell');
    const state = chunk.state === 'verified'
      ? 'verified'
      : (mismatchSet.has(chunk.ordinal) ? 'mismatch' : 'pending');
    cell.classList.add(`is-${state}`);
    cell.append(node('span', String(chunk.ordinal + 1), 'chunk-num'));
    const digest = chunk.digest || chunk.expected_digest;
    cell.title = `第 ${chunk.ordinal + 1} 块 · ${state} · ${shortDigest(digest)}`;
    view.grid.append(cell);
  }
}

function renderGaps(view) {
  const descriptions = gapDescriptions(view.session);
  view.gapBox.replaceChildren();
  if (!descriptions.length) {
    view.gapBox.append(node('p', '全部块已验真，补齐字节为 0，可以发布。', 'resume-gap-ok'));
    return;
  }
  for (const line of descriptions) view.gapBox.append(node('span', `· ${line}`));
}

function renderPlan(view) {
  if (!view.fileChunks) {
    view.planLine.textContent = '选择原文件并通过清单比对后，这里会列出还要补哪些字节、跳过多少已验真流量。';
    return;
  }
  const plan = trafficPlan(view.session, view.fileChunks);
  view.planLine.innerHTML = '';
  view.planLine.append(
    node('span', `流量计划：跳过已验真 ${plan.skipOrdinals.length} 块 / ${size(plan.skipBytes)}（不重发）；`),
    node('strong', `本次补传 ${plan.sendOrdinals.length} 块 / ${size(plan.sendBytes)}`),
    node('span', `；整文件 ${size(plan.totalBytes)}。`),
  );
}

function updateLive(view) {
  if (!view.startedAt) return;
  const elapsed = performance.now() - view.startedAt;
  const netBytes = view.session.received_bytes;
  view.liveLine.textContent = `实际代价：请求体已发送 ${size(view.wireBytes)}（含失败重试）· `
    + `会话已验真 ${size(netBytes)} · 尝试 ${view.attempts} 次 · 等待 ${formatDuration(elapsed)} · `
    + `速率约 ${formatRate(view.wireBytes, elapsed)}`;
}

function updateActions(view) {
  if (!view || !view.resumeBtn) return;
  const ready = Boolean(view.fileChunks && view.comparison?.same);
  const complete = view.session.missing_ordinals.length === 0 && view.session.status === 'open';
  view.resumeBtn.disabled = view.sending || !ready;
  view.publishBtn.disabled = view.sending || !complete;
  view.rebaseBtn.disabled = view.sending || !ready;
  view.abortBtn.disabled = view.sending;
  if (view.fileInput) view.fileInput.disabled = view.sending;
  view.resumeBtn.textContent = view.sending ? '补传中…' : '补传缺失块';
}

async function attachFile(view, file) {
  view.file = file;
  view.fileStatus.dataset.state = 'working';
  view.fileStatus.textContent = `正在计算 ${file.name}（${size(file.size)}）的逐块 SHA-256…`;
  view.mismatchBox.hidden = true;
  const chunks = await fileChunkDigests(file, CHUNK_SIZE, (done, total) => {
    view.fileStatus.textContent = `正在校验块摘要 ${done}/${total}…`;
  });
  view.fileChunks = chunks;
  const comparison = compareManifest(view.session.chunks, chunks);
  view.comparison = comparison;
  renderGrid(view);
  renderPlan(view);
  updateActions(view);
  if (comparison.same) {
    view.fileStatus.dataset.state = 'ok';
    const plan = trafficPlan(view.session, chunks);
    view.fileStatus.textContent = `文件 ${file.name} 与会话清单逐块一致（${chunks.length} 块）；`
      + `已验真跳过 ${plan.skipBytes} B，待补 ${plan.sendBytes} B。`;
    log(view, `本地清单比对一致：${chunks.length} 块；可补序号 [${plan.sendOrdinals.join(', ') || '无'}]。`);
    if (view.autoStart) {
      const completed = await runResume(view);
      if (completed && view.autoPublish && view.session.status === 'open') await publish(view);
    }
    return;
  }
  view.fileStatus.dataset.state = 'bad';
  view.fileStatus.textContent = `文件 ${file.name}（同名同大小）与会话清单不一致：`
    + `${comparison.mismatches.length} 个块摘要不同${comparison.countMismatch ? '，块数也不同' : ''}。`
    + '该文件不能接入本会话，原会话进度不会被写入。';
  renderMismatch(view, comparison);
  log(view, `清单比对拒绝接入：差异块 [${comparison.mismatches.map((m) => m.ordinal + 1).join(', ')}]；未发送任何块。`);
  notice('所选文件与会话清单不一致，已阻止污染原会话', true);
}

function renderMismatch(view, comparison) {
  view.mismatchBox.replaceChildren();
  view.mismatchBox.hidden = false;
  view.mismatchBox.append(node('strong', '差异块（本地文件摘要 ≠ 会话清单）'));
  for (const item of comparison.mismatches) {
    view.mismatchBox.append(node('span',
      `第 ${item.ordinal + 1} 块：会话清单 ${shortDigest(item.expected)}，当前文件 ${shortDigest(item.actual)}`));
  }
  if (comparison.countMismatch) {
    view.mismatchBox.append(node('span', `块数量不同：会话 ${view.session.count}，当前文件 ${view.fileChunks.length}`));
  }
  const choices = node('div', undefined, 'actions');
  choices.append(
    button('重新选择与清单一致的原文件', () => view.fileInput.click(), 'primary'),
    button('为当前文件另开新会话', (event) => {
      runWithButton(event.currentTarget, () => createFreshSession(view));
    }),
  );
  view.mismatchBox.append(choices);
}

async function createFreshSession(view) {
  const created = await post('/uploads', {
    key: view.session.key,
    count: view.fileChunks.length,
    size: view.file.size,
    file_name: view.file.name,
    chunks: view.fileChunks,
  });
  rememberSession(created);
  notice('已为当前选择的文件创建新会话；原会话保持不变');
  await openResumeDetail(created.id, { file: view.file, autoStart: true, autoPublish: true });
  await renderResumeList();
  await refreshWorkspace();
}

async function runResume(view) {
  if (view.sending) return false;
  if (!view.fileChunks || !view.comparison?.same) {
    notice('请先重新选择与本会话清单一致的文件', true);
    return false;
  }
  view.sending = true;
  view.wireBytes = 0;
  view.attempts = 0;
  view.startedAt = performance.now();
  // 捕获本次补传绑定的文件与清单，避免进行中更换选择导致切片来源漂移。
  const file = view.file;
  const fileChunks = view.fileChunks;
  updateActions(view);
  try {
    // 以服务端最新接收情况为准：应答可能丢失但块已落盘，已验真序号一律不重发。
    view.session = await api(`/uploads/${view.session.id}`);
    rememberSession(view.session);
    renderStats(view);
    renderGrid(view);
    renderGaps(view);
    const plan = trafficPlan(view.session, fileChunks);
    for (const ordinal of plan.sendOrdinals) {
      const start = ordinal * CHUNK_SIZE;
      const end = Math.min(file.size, start + CHUNK_SIZE);
      const blob = file.slice(start, end);
      let delivered = false;
      for (let attempt = 0; attempt < 3 && !delivered; attempt += 1) {
        view.attempts += 1;
        view.wireBytes += blob.size;
        updateLive(view);
        try {
          const result = await api(`/uploads/${view.session.id}/parts/${ordinal}`, {
            method: 'PUT', bytes: blob,
          });
          log(view, `第 ${ordinal + 1}/${view.session.count} 块回执到达${result.duplicate ? '（服务端去重）' : ''} · ${shortDigest(result.digest)}`);
          delivered = true;
        } catch (error) {
          log(view, `第 ${ordinal + 1} 块第 ${attempt + 1} 次请求异常：${error.message}；先查会话确认是否已写入…`);
          const fresh = await api(`/uploads/${view.session.id}`).catch(() => null);
          if (fresh && fresh.verified_ordinals.includes(ordinal)) {
            view.session = fresh;
            delivered = true;
            log(view, '响应虽丢失，服务端已验真该块；按续传规则跳过，不重发。');
          } else if (attempt === 2) {
            throw error;
          } else {
            await delay(400 * (attempt + 1));
          }
        }
      }
      view.session = await api(`/uploads/${view.session.id}`);
      rememberSession(view.session);
      renderStats(view);
      renderGrid(view);
      renderGaps(view);
      renderPlan(view);
      updateLive(view);
    }
    const elapsed = performance.now() - view.startedAt;
    log(view, `补传阶段结束：请求体发送 ${size(view.wireBytes)}、尝试 ${view.attempts} 次、等待 ${formatDuration(elapsed)}`
      + `、约 ${formatRate(view.wireBytes, elapsed)}。`);
    if (view.session.missing_ordinals.length === 0) {
      notice('缺失块已全部验真，可以发布');
      return true;
    }
    notice('仍有块未确认，可再次点击“补传缺失块”', true);
    return false;
  } catch (error) {
    log(view, `补传中断：${error.message}。恢复网络后点“补传缺失块”即可，已验真块不会重发。`);
    notice(error.message, true);
    return false;
  } finally {
    view.sending = false;
    updateActions(view);
  }
}

async function publish(view) {
  if (view.session.missing_ordinals.length !== 0) {
    notice('块尚未齐备，不能发布', true);
    return;
  }
  try {
    const result = await post(`/uploads/${view.session.id}/publish`);
    view.session = await api(`/uploads/${view.session.id}`);
    renderStaleBanner(view);
    renderStats(view);
    updateActions(view);
    view.resultBox.hidden = false;
    view.resultBox.replaceChildren();
    view.resultBox.append(node('strong', `已发布 ${result.key} · 版本 v${result.version}`));
    view.resultBox.append(download('下载有序字节（该版本）',
      query('/api/objects/content', { key: result.key, version: result.version })));
    log(view, `发布成功：v${result.version}，对象头已替换；旧版本仍可在“对象版本”中查看。`);
    notice(`已发布 ${result.key} · v${result.version}`);
    await renderResumeList();
    await refreshWorkspace();
  } catch (error) {
    view.session = await api(`/uploads/${view.session.id}`).catch(() => view.session);
    renderStaleBanner(view);
    renderStats(view);
    updateActions(view);
    log(view, `发布被拒：${error.message}`);
    notice(error.message, true);
  }
}

async function rebaseAndOpen(view) {
  if (!view.fileChunks || !view.comparison?.same) {
    notice('请先选择与原会话清单一致的文件，再继承进度新开会话', true);
    return;
  }
  const created = await post('/uploads', {
    key: view.session.key,
    count: view.session.count,
    size: view.file.size,
    file_name: view.file.name,
    chunks: view.fileChunks,
    inherit: view.session.id,
  });
  rememberSession(created);
  notice(`已基于当前对象头 v${created.base} 新开会话，继承 ${created.inherited_ordinals.length} 个已验真块`);
  await openResumeDetail(created.id, { file: view.file });
  await renderResumeList();
}

// 上传对话框入口：计算清单后优先接回同键同清单的开放会话，否则新建。
export async function startUpload(key, file, refresh) {
  if (!(file instanceof File)) throw new Error('请选择二进制文件');
  if (file.size > 8 * 1024 * 1024) throw new Error('对象超过 8 MiB');
  const chunks = await fileChunkDigests(file, CHUNK_SIZE);
  const sessions = await api('/uploads?status=open');
  const match = sessions.find((session) => session.key === key
    && session.count === chunks.length
    && compareManifest(session.chunks, chunks).same);
  if (match) {
    rememberSession(match);
    notice(`接回原会话 ${match.id.slice(0, 8)}…：已验真 ${match.verified_ordinals.length} 块，不会重发`);
    await openResumeDetail(match.id, { file, autoStart: true, autoPublish: true });
  } else {
    const created = await post('/uploads', {
      key, count: chunks.length, size: file.size, file_name: file.name, chunks,
    });
    rememberSession(created);
    await openResumeDetail(created.id, { file, autoStart: true, autoPublish: true });
  }
  await renderResumeList();
  if (refresh) await refresh();
}
