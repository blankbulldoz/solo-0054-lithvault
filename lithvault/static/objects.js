import { api, post, query } from './api.js';
import { actions, badge, button, download, node, notice, select, size, table } from './components.js';
import { startUpload } from './resume.js';

function fileLink(row) {
  return download('下载', query('/api/objects/content', { key: row.key, version: row.id }));
}

async function showVersions(key) {
  const rows = await api(query('/objects/history', { key }));
  const target = select('#version-detail');
  target.hidden = false;
  const listing = node('div');
  target.replaceChildren(node('h3', key), listing);
  table(listing, ['历史版本', '字节数', '状态', '操作'], rows.map((row) => [
    `v${row.id}`, size(row.bytes), badge(row.deleted ? '删除标记' : '已发布', row.deleted), row.deleted ? '—' : fileLink(row),
  ]), '还没有历史版本');
}

export async function renderObjects(refresh) {
  const rows = await api('/objects');
  table(select('#object-table'), ['对象键', '当前版本', '逻辑大小', '状态', '操作'], rows.map((row) => {
    const history = button('历史', (event) => {
      event.currentTarget.disabled = true;
      showVersions(row.key)
        .catch((error) => notice(error.message, true))
        .finally(() => { event.currentTarget.disabled = false; });
    });
    const remove = button('标记删除', (event) => {
      event.currentTarget.disabled = true;
      (async () => {
        if (!window.confirm(`标记删除 ${row.key}？已冻结的版本仍受保护。`)) return;
        await post('/objects/remove', { key: row.key, version: row.id });
        await refresh();
        notice('当前对象已标记删除');
      })().catch((error) => notice(error.message, true))
        .finally(() => { event.currentTarget.disabled = false; });
    });
    return [node('span', row.key, 'key'), `v${row.id}`, size(row.bytes), badge(row.deleted ? '删除标记' : '可见', row.deleted),
      row.deleted ? actions(history) : actions(history, fileLink(row), remove)];
  }), '仓内还没有对象。上传一个文件，即可查看版本与占用。');
}

export function bindUpload(refresh) {
  const dialog = select('#upload-dialog');
  const form = select('#upload-form');
  const submit = form.querySelector('button[type=submit]');
  select('#show-upload').onclick = () => dialog.showModal();
  select('#close-upload').onclick = () => dialog.close();
  form.onsubmit = (event) => {
    event.preventDefault();
    const data = new FormData(form);
    const file = data.get('file');
    const key = String(data.get('key') || '').trim();
    if (!key) {
      notice('请填写对象键', true);
      return;
    }
    if (!(file instanceof File)) {
      notice('请选择要上传的文件', true);
      return;
    }
    if (file.size > 8 * 1024 * 1024) {
      notice('对象超过 8 MiB', true);
      return;
    }
    submit.disabled = true;
    dialog.close();
    form.reset();
    startUpload(key, file, refresh)
      .catch((error) => notice(error.message, true))
      .finally(() => { submit.disabled = false; });
  };
}
