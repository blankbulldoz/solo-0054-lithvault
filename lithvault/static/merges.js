import { api, post, query } from './api.js';
import { actions, badge, button, download, node, notice, run, select, size, table } from './components.js';

const kind = {
  unchanged: '未变化',
  left_change: '仅左侧变化',
  right_change: '仅右侧变化',
  added_left: '仅左侧新增',
  added_right: '仅右侧新增',
  converged: '两侧同一改动',
  equivalent: '内容相同（版本或分块不同）',
  deleted: '两侧删除',
  conflict: '未决冲突',
};
const conflictKind = { delete_modify: '删除与修改', content: '两侧内容不同' };
const statusLabel = { open: '预览中', applied: '已确认', expired: '已失效' };

function sideCell(entry) {
  if (!entry || entry.state !== 'present') return '—';
  return `${entry.version} · ${size(entry.bytes)} · ${entry.chunks} 块 · ${entry.content.slice(0, 10)}…`;
}

async function detail(id, refresh) {
  const row = await api(`/merges/${id}`);
  const root = select('#merge-detail');
  root.hidden = false;
  const listing = node('div');
  const conflictBox = node('div');
  const choiceRows = row.items.filter((i) => i.conflict).map((item) => {
    const choose = (side) => button(`选择${side === 'left' ? '左侧' : '右侧'}`, (event) => run(event.currentTarget, async () => {
      await post(`/merges/${id}/resolve`, { key: item.key, side, reason: `值班员在预览中对比两侧后选择${side === 'left' ? '左侧' : '右侧'}` });
      await detail(id, refresh);
    }), 'quiet');
    return [node('span', item.key, 'key'), conflictKind[item.conflict_kind] ?? item.conflict_kind,
      item.left.state === 'absent' ? '已删除' : sideCell(item.left), item.right.state === 'absent' ? '已删除' : sideCell(item.right),
      item.resolution ? (item.resolution === 'left' ? '保留左侧' : '保留右侧') : '未决', actions(choose('left'), choose('right'))];
  });
  const ready = row.status === 'open' && row.unresolved === 0 && !row.stale;
  const confirm = button(ready ? '确认生成检查点' : (row.stale ? '前置条件已变化，请重新预览' : '仍有未决冲突，不能确认'), (event) => run(event.currentTarget, async () => {
    if (!window.confirm(`确认合成并生成检查点 ${row.name}？`)) return;
    const result = await post(`/merges/${id}/confirm`, { confirmed_by: '值班员' });
    notice(`已生成检查点 ${result.checkpoint.name}（${result.objects} 个对象，未新建版本）`);
    root.hidden = true;
    await refresh();
  }), ready ? 'primary' : 'quiet');
  if (!ready) confirm.disabled = true;

  const toolbar = actions(
    download('导出预览清单', `/api/merges/${id}/report`),
    confirm,
  );
  const sourceTable = [
    ['基础', row.base.name, row.base.status],
    ['左侧', row.left.name, row.left.status],
    ['右侧', row.right.name, row.right.status],
  ];
  root.replaceChildren(
    node('h3', `合成预览 · ${row.name}`),
    node('p', `${statusLabel[row.status] ?? row.status} · 依据 ${row.basis.slice(0, 12)}… · ${row.conflicts} 个冲突，${row.unresolved} 个未决 · 预览人 ${row.created_by}`),
    table(node('div'), ['来源', '检查点', '状态'], sourceTable),
    toolbar,
    node('h3', '人工选择'),
    table(conflictBox, ['对象键', '冲突类型', '左侧版本', '右侧版本', '选择状态', '操作'], choiceRows, '没有未决冲突'),
    node('h3', '逐键预览'),
    listing,
  );
  table(listing, ['对象键', '分类', '基础', '左侧', '右侧', '选择版本', '版本依据'],
    row.items.map((item) => [node('span', item.key, 'key'), kind[item.category] ?? item.category,
      sideCell(item.base), sideCell(item.left), sideCell(item.right),
      item.chosen_version === null || item.chosen_version === undefined ? '不保留' : `v${item.chosen_version}`,
      item.reason]), '没有可合成的键');
}

async function renderMerges(refresh) {
  const rows = await api('/merges').catch(() => []);
  table(select('#merge-list'), ['名称', '状态', '冲突/未决', '基础-左-右', '操作'], rows.map((row) => [
    row.name, badge(row.stale ? '前置条件已变化' : (statusLabel[row.status] ?? row.status), row.stale || row.status === 'expired'),
    `${row.conflicts} / ${row.unresolved}`, `${row.base} · ${row.left} · ${row.right}`,
    button('查看', (event) => run(event.currentTarget, () => detail(row.id, refresh))),
  ]), '还没有合成预览。选择三个检查点后生成离线预览。');
  const points = await api('/checkpoints');
  const active = points.filter((row) => row.status === 'active');
  for (const drop of document.querySelectorAll('#merge-form select')) {
    const value = drop.value;
    drop.replaceChildren(...active.map((row) => new Option(row.name, row.id)));
    if ([...drop.options].some((o) => o.value === value)) drop.value = value;
  }
  return active;
}

export function bindMerges(refresh) {
  select('#merge-form').onsubmit = (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form.querySelector('button'), async () => {
      const data = Object.fromEntries(new FormData(form));
      const preview = await post('/merges', { ...data, created_by: data.created_by || '值班员' });
      form.reset();
      await refresh();
      await detail(preview.id, refresh);
      notice(`已生成合成预览，${preview.unresolved} 个冲突待人工选择`);
    });
  };
}

export { detail as showMergeDetail, renderMerges };
