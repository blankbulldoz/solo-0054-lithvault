import { api, post, query } from './api.js';
import { actions, badge, button, download, node, notice, run, select, size, table } from './components.js';

const copyState = { valid: '有效', missing: '缺失', corrupt: '损坏', unreadable: '无法读取' };
const diffKind = { unchanged: '未变化', republished: '相同清单再发布', added: '新增', removed: '移除', changed: '内容清单变化' };

async function detail(id, refresh) {
  const row = await api(`/checkpoints/${id}`);
  const root = select('#point-detail');
  const result = node('div');
  const listing = node('div');
  root.hidden = false;
  const pointAction = (label, action) => button(label, (event) => run(event.currentTarget, action));
  const toolbar = actions(
    pointAction('补齐镜像', async () => {
      const blocks = await post(`/checkpoints/${id}/mirror`);
      notice(`复制 ${blocks.filter((b) => b.state === 'copied').length} 块，缺少可信来源 ${blocks.filter((b) => b.state === 'unavailable').length} 块`);
      await refresh();
    }),
    pointAction('校验副本', async () => {
      const report = await api(`/checkpoints/${id}/scrub`);
      const blocks = node('div');
      const objects = node('div');
      result.replaceChildren(node('h3', '校验结果'), blocks, objects);
      table(blocks, ['块 SHA-256', '主盘', '镜像盘', '大小'], report.blocks.map((b) => [node('span', b.digest, 'key'), copyState[b.primary], copyState[b.mirror], size(b.size)]), '该检查点没有数据块');
      table(objects, ['对象', '最少有效副本数', '可恢复'], report.objects.map((o) => [o.key, o.copies, o.readable ? '是' : '否']), '该检查点没有对象');
    }),
    download('恢复 ZIP', `/api/checkpoints/${id}/bundle`),
    pointAction('退役', async () => {
      if (!window.confirm(`退役检查点 ${row.name}？`)) return;
      await post(`/checkpoints/${id}/retire`);
      root.hidden = true;
      await refresh();
    }),
  );
  const form = node('form', undefined, 'inline');
  const input = node('input');
  input.required = true;
  input.maxLength = 80;
  input.placeholder = '保留锁名称';
  input.setAttribute('aria-label', '保留锁名称');
  const add = node('button', '添加保留锁', 'quiet');
  form.append(input, add);
  form.onsubmit = (event) => {
    event.preventDefault();
    run(add, async () => {
      await post(`/checkpoints/${id}/holds`, { name: input.value, enabled: true });
      await detail(id, refresh);
      await refresh();
    });
  };
  for (const name of row.locks) {
    form.append(pointAction(`解除 ${name}`, async () => {
      await post(`/checkpoints/${id}/holds`, { name, enabled: false });
      await detail(id, refresh);
      await refresh();
    }));
  }
  const requestForm = node('form', undefined, 'inline');
  const requester = node('input');
  requester.required = true;
  requester.maxLength = 80;
  requester.placeholder = '申请人或班组';
  requester.setAttribute('aria-label', '退役申请人');
  const reason = node('input');
  reason.maxLength = 240;
  reason.placeholder = '申请说明（可选）';
  reason.setAttribute('aria-label', '退役申请说明');
  const request = node('button', '提交退役申请', 'quiet');
  requestForm.append(requester, reason, request);
  requestForm.onsubmit = (event) => {
    event.preventDefault();
    run(request, async () => {
      await post(`/checkpoints/${id}/retire-requests`, { initiator: requester.value, reason: reason.value });
      notice('退役申请已登记；基于该检查点的合成预览需要重新生成');
      await detail(id, refresh);
      await refresh();
    });
  };
  const requestRows = (row.retire_requests ?? []).map((r) => [`${r.initiator}${r.reason ? ` · ${r.reason}` : ''}`, r.requested_at]);
  const requestTable = node('div');
  table(requestTable, ['退役申请', '提交时间'], requestRows, '尚无退役申请');
  root.replaceChildren(node('h3', row.name), node('p', `${row.objects.length} 个冻结对象 · ${row.locks.length} 个保留锁 · ${requestRows.length} 个退役申请`), toolbar, listing, form, requestForm, requestTable, result);
  table(listing, ['对象键', '冻结版本', '逻辑大小', '操作'], row.objects.map((o) => [o.key, `v${o.id}`, size(o.bytes), download('下载', query('/api/objects/content', { key: o.key, version: o.id }))]), '这个检查点没有可见对象');
}

export async function renderPoints(refresh) {
  const rows = await api('/checkpoints');
  table(select('#point-table'), ['名称', '状态', '对象版本数', '保留锁', '退役申请', '操作'], rows.map((row) => [
    row.name, badge(row.status === 'active' ? '生效' : '已退役', row.status !== 'active'), row.items, row.locks, row.requests ?? 0,
    row.status === 'active' ? button('打开', (e) => run(e.currentTarget, () => detail(row.id, refresh))) : '—',
  ]), '仓内还没有检查点。');
  for (const drop of document.querySelectorAll('#compare-form select')) {
    const value = drop.value;
    drop.replaceChildren(...rows.filter((r) => r.status === 'active').map((row) => new Option(row.name, row.id)));
    if ([...drop.options].some((o) => o.value === value)) drop.value = value;
  }
}

export function bindPoints(refresh) {
  select('#checkpoint-form').onsubmit = (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form.querySelector('button'), async () => {
      await post('/checkpoints', { name: form.elements.name.value });
      form.reset();
      await refresh();
      notice('检查点已冻结');
    });
  };
  select('#compare-form').onsubmit = (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form.querySelector('button'), async () => {
      const result = await api(query('/checkpoints/compare', new FormData(form)));
      table(select('#point-compare'), ['对象键', '差异分类', '起点版本', '终点版本'], result.map((r) => [r.key, diffKind[r.kind], r.before ?? '—', r.after ?? '—']), '两个检查点都没有对象');
    });
  };
}
