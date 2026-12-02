import { api, post, query } from './api.js';
import { actions, badge, button, download, node, notice, run, select, size, table } from './components.js';

const chunkSize = 256 * 1024;

function fileLink(row) {
  return download('下载', query('/api/objects/content', { key: row.key, version: row.id }));
}

function countdown(expiresAt) {
  const remain = Math.max(0, expiresAt * 1000 - Date.now());
  const minutes = Math.floor(remain / 60000);
  const seconds = Math.floor((remain % 60000) / 1000);
  return `${minutes}:${String(seconds).padStart(2, '0')}`;
}

async function showVersions(key, refresh) {
  const [rows, grants] = await Promise.all([
    api(query('/objects/history', { key })),
    api(query('/objects/undo-grants', { key })),
  ]);
  const target = select('#version-detail');
  target.hidden = false;
  const listing = node('div');
  target.replaceChildren(node('h3', key), listing);
  table(listing, ['历史版本', '字节数', '状态', '操作'], rows.map((row) => [
    `v${row.id}`, size(row.bytes), badge(row.deleted ? '删除标记' : '已发布', row.deleted), row.deleted ? '—' : fileLink(row),
  ]), '还没有历史版本');
  if (grants.length) {
    const grantPanel = node('div', undefined, 'subpanel');
    grantPanel.append(node('h4', '可撤销的删除标记'));
    const timers = [];
    table(grantPanel, ['删除标记', '恢复版本', '剩余窗口', '操作'], grants.map((grant) => {
      const timer = node('span', countdown(grant.expires_at));
      const interval = setInterval(() => {
        if (!document.body.contains(timer)) return clearInterval(interval);
        timer.textContent = countdown(grant.expires_at);
      }, 1000);
      timers.push(interval);
      const undo = button('撤销删除', (event) => run(event.currentTarget, async () => {
        if (!window.confirm(`撤销 ${key} 的删除标记，恢复到 v${grant.restore_version}？`)) return;
        await post('/objects/undo', { token: grant.token });
        timers.forEach(clearInterval);
        notice(`已恢复 ${key} 的删除前版本 v${grant.restore_version}`);
        await showVersions(key, refresh);
        await refresh();
      }), 'primary');
      return [`v${grant.marker_version}`, `v${grant.restore_version}`, timer, undo];
    }), '撤销窗口内没有凭据');
    target.append(grantPanel);
  }
}

export async function renderObjects(refresh) {
  const rows = await api('/objects');
  table(select('#object-table'), ['对象键', '当前版本', '逻辑大小', '状态', '操作'], rows.map((row) => {
    const history = button('历史', (event) => run(event.currentTarget, () => showVersions(row.key, refresh)));
    const remove = button('标记删除', (event) => run(event.currentTarget, async () => {
      if (!window.confirm(`标记删除 ${row.key}？已冻结的版本仍受保护，删除标记可在撤销窗口内恢复。`)) return;
      const result = await post('/objects/remove', { key: row.key, version: row.id });
      await refresh();
      const remain = result.undo ? countdown(result.undo.expires_at) : '';
      notice(`当前对象已标记删除，撤销窗口剩余 ${remain}`);
    }));
    return [node('span', row.key, 'key'), `v${row.id}`, size(row.bytes), badge(row.deleted ? '删除标记' : '可见', row.deleted),
      row.deleted ? actions(history) : actions(history, fileLink(row), remove)];
  }), '仓内还没有对象。上传一个文件，即可查看版本与占用。');
}

export function bindUpload(refresh) {
  const dialog = select('#upload-dialog');
  const form = select('#upload-form');
  select('#show-upload').onclick = () => dialog.showModal();
  select('#close-upload').onclick = () => dialog.close();
  form.onsubmit = (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const file = data.get('file');
    const key = data.get('key');
    dialog.close();
    run(select('#show-upload'), async () => {
      if (file.size > 8 * 1024 * 1024) throw new Error('对象超过 8 MiB');
      const count = Math.ceil(file.size / chunkSize);
      const session = await post('/uploads', { key, count });
      const label = select('#upload-session');
      label.hidden = false;
      try {
        for (let index = 0; index < count; index++) {
          label.textContent = `上传 ${key} · ${index + 1}/${count}`;
          await api(`/uploads/${session.id}/parts/${index}`, { method: 'PUT', bytes: file.slice(index * chunkSize, (index + 1) * chunkSize) });
        }
        await post(`/uploads/${session.id}/publish`);
      } catch (error) {
        const abort = button('中止会话', (e) => run(e.currentTarget, async () => {
          await post(`/uploads/${session.id}/abort`);
          label.hidden = true;
          await refresh();
        }));
        label.replaceChildren(node('span', `上传中断，会话 ${session.id}。 `), abort);
        throw error;
      }
      form.reset();
      label.hidden = true;
      await refresh();
      notice(`已发布 ${key}`);
    });
  };
}
