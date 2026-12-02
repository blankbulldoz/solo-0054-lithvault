import { api, post } from './api.js';
import { button, node, notice, run, size, table } from './components.js';

const DIRECTION_TEXT = { up: '前两位 → 前四位（升级）', down: '前四位 → 前两位（切回）' };
const PHASE_TEXT = { idle: '未开始', pending: '排队', running: '进行中', done: '已完成' };

function badge(text, bad) {
  const value = node('span', text, 'badge');
  if (bad) value.dataset.state = 'bad';
  return value;
}

export async function renderMigration() {
  const root = selectRoot();
  if (!root) return;
  const result = await api('/migration');
  root.replaceChildren();

  const campaign = result.campaign;
  const head = node('div', 'migration-head');
  if (campaign) {
    const finished = campaign.status === 'completed';
    head.append(
      node('strong', `当前战役：${DIRECTION_TEXT[campaign.direction] ?? campaign.direction}`),
      badge(finished ? '已完成' : '中断/进行中，可继续', !finished),
    );
  } else {
    head.append(node('strong', '尚未执行过布局迁移（当前为前两位目录）'), badge('旧布局'));
  }
  root.append(head);

  const rows = Object.entries(result.roles).map(([role, info]) => [
    role === 'primary' ? '主盘' : '镜像盘',
    PHASE_TEXT[info.phase] ?? info.phase,
    `${info.processed}/${info.total}`,
    info.unresolved > 0 ? badge(`${info.unresolved} 个未决`, true) : badge('无未决'),
    `${info.layout.legacy.files} 文件 / ${size(info.layout.legacy.bytes)}`,
    `${info.layout.new.files} 文件 / ${size(info.layout.new.bytes)}`,
    size(info.physical_bytes),
  ]);
  const listing = node('div');
  table(listing, ['盘位', '阶段', '条目进度', '可信状态', '前两位目录', '前四位目录', '实际占用'], rows, '暂无盘位');
  root.append(listing);

  const space = result.space;
  root.append(node('p', `空间口径：本批最大块 ${size(space.largest_block_bytes)}，每盘迁移峰值新增不得超过 ${space.slack_blocks} 个最大块（${size(space.slack_bytes)}）。迁移按盘原子改名，清理旧位置前先校验目标字节；中断后可继续或原地切回。`, 'muted'));

  const actions = node('div', 'actions');
  const upgrade = button('开始升级到前四位', (event) => run(event.currentTarget, async () => {
    if (!window.confirm('开始 前两位 → 前四位 布局迁移？迁移可中断、可切回。')) return;
    const report = await post('/migration/start', { direction: 'up' });
    notice(`升级完成：${summarize(report)}`);
    await renderMigration();
    await window.__lithvaultRefresh?.();
  }), 'primary');
  const resume = button('继续未完成战役', (event) => run(event.currentTarget, async () => {
    const report = await post('/migration/resume', {});
    notice(report.resume_note ? report.resume_note : `继续完成：${summarize(report)}`);
    await renderMigration();
    await window.__lithvaultRefresh?.();
  }));
  const rollback = button('原地切回前两位', (event) => run(event.currentTarget, async () => {
    if (!window.confirm('切回旧布局（前四位 → 前两位）？已迁移的块会原子改名回旧目录。')) return;
    const report = await post('/migration/rollback', {});
    notice(`切回完成：${summarize(report)}`);
    await renderMigration();
    await window.__lithvaultRefresh?.();
  }), 'secondary');
  actions.append(upgrade, resume, rollback);
  root.append(actions);
}

function summarize(report) {
  const unresolved = Object.values(report.roles).reduce((sum, role) => sum + role.unresolved, 0);
  return `战役 ${report.campaign?.direction ?? '?'} ${report.campaign?.status ?? '?'}，未决 ${unresolved} 条`;
}

function selectRoot() {
  return document.querySelector('#migration-status');
}

export function bindMigration(refresh) {
  window.__lithvaultRefresh = refresh;
  const container = selectRoot();
  if (container) {
    container.addEventListener('migration:refresh', () => renderMigration().catch((error) => notice(error.message, true)));
  }
}
