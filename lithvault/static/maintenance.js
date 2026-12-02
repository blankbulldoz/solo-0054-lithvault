import { api, post } from './api.js';
import { button, node, notice, run, select, size, table } from './components.js';

export async function renderUsage() {
  const result = await api('/usage');
  const cards = [
    ['当前对象', result.head_bytes, '可见对象的逻辑字节'],
    ['可达块', result.retained_block_bytes, '跨版本去重后的逻辑块字节'],
    ['主盘占用', result.physical_bytes.primary, '主盘当前落盘字节'],
    ['镜像盘占用', result.physical_bytes.mirror, '镜像盘当前落盘字节'],
  ];
  select('#usage').replaceChildren(...cards.map(([name, bytes, description]) => {
    const card = node('div', undefined, 'metric');
    card.append(node('span', name), node('strong', size(bytes)), node('small', description));
    return card;
  }));
}

export function bindMaintenance(refresh) {
  select('#plan').onclick = (event) => run(event.currentTarget, async () => {
    const plan = await post('/reclaim');
    const root = select('#reclaim-output');
    const listing = node('div');
    const submit = button('确认执行', (e) => run(e.currentTarget, async () => {
      if (!window.confirm('确认回收当前预览的版本和块？')) return;
      const result = await post(`/reclaim/${plan.id}/apply`);
      root.replaceChildren(node('p', `回收完成 · ${result.deleted_versions ?? 0} 个版本，${result.deleted_blocks ?? 0} 个块`));
      await refresh();
    }), 'primary');
    root.hidden = false;
    root.replaceChildren(node('p', `可回收 ${plan.versions.length} 个版本和 ${plan.blocks.length} 个块，预计释放 ${size(plan.bytes)}。`), submit, listing);
    if (plan.versions.length) root.append(node('p', `版本编号 · ${plan.versions.join('、')}`));
    table(listing, ['块 SHA-256', '主盘', '镜像盘'], plan.blocks.map((b) => [node('span', b.digest, 'key'), size(b.locations.primary ?? 0), size(b.locations.mirror ?? 0)]), '没有物理块待回收');
  });
  select('#heal-form').onsubmit = (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form.querySelector('button'), async () => {
      const result = await post('/heal', Object.fromEntries(new FormData(form)));
      await refresh();
      notice(result.state === 'healed' ? '指定位置已修复' : '指定位置原本有效');
    });
  };
}
