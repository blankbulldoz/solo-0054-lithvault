import { api, post, formatGroupProblems } from './api.js';
import { button, node, notice, run, select } from './components.js';

const chunkSize = 256 * 1024;
const maxMembers = 64;

function groupRow(keyPlaceholder) {
  const wrap = node('div', undefined, 'group-row');
  const keyLabel = node('label');
  keyLabel.append('对象键');
  const keyInput = node('input');
  keyInput.name = 'key';
  keyInput.required = true;
  keyInput.maxLength = 240;
  keyInput.placeholder = keyPlaceholder || '例如 测绘/空间索引.geojson';
  keyLabel.append(keyInput);

  const fileLabel = node('label');
  fileLabel.append('数据文件');
  const fileInput = node('input');
  fileInput.type = 'file';
  fileInput.required = true;
  fileLabel.append(fileInput);

  const remove = button('移除', (event) => {
    event.currentTarget.closest('.group-row').remove();
  }, 'quiet');
  remove.type = 'button';

  wrap.append(keyLabel, fileLabel, remove);
  return wrap;
}

function renderReport(target, { gid, result, error }) {
  target.hidden = false;
  target.dataset.bad = error ? 'true' : 'false';
  target.replaceChildren();
  if (result) {
    target.append(node('p', `成组已同批发布，组 ${gid.slice(0, 8)} 回执包含 ${result.members.length} 个对象：`));
    const list = node('ul', undefined, 'group-result');
    for (const member of result.members) {
      list.append(node('li', `${member.key} → v${member.version}`));
    }
    target.append(list);
    return;
  }
  target.append(node('p', error?.message || '组发布被拒绝，整组未生效'));
  const lines = formatGroupProblems(error?.details);
  if (lines.length) {
    const list = node('ul', undefined, 'group-problems');
    for (const line of lines) list.append(node('li', line));
    target.append(list);
  }
  if (gid) {
    target.append(node('p', `组标识 ${gid}：各会话已接收内容与原对象头均保留，排除冲突后可重试同一组。`));
    const retry = button('重试发布该组', async (event) => {
      const control = event.currentTarget;
      control.disabled = true;
      try {
        const body = await post(`/groups/${gid}/publish`);
        renderReport(target, { gid, result: body });
        notice('成组已同批发布');
        await refresh();
      } catch (failure) {
        renderReport(target, { gid, error: failure });
        notice(failure.message, true);
      } finally {
        control.disabled = false;
      }
    }, 'secondary');
    retry.type = 'button';
    target.append(retry);
  }
}

export function bindGroupPublish(refresh) {
  const dialog = select('#group-dialog');
  const form = select('#group-form');
  const rows = select('#group-rows');
  const report = select('#group-report');
  const progress = select('#group-progress');
  const nameInput = select('#group-name');

  select('#show-group').onclick = () => {
    report.hidden = true;
    report.replaceChildren();
    if (!rows.children.length) {
      rows.append(groupRow('测绘/空间索引.geojson'), groupRow('测绘/片区数据.bin'));
    }
    dialog.showModal();
  };
  select('#close-group').onclick = () => dialog.close();
  select('#add-group-row').onclick = () => {
    if (rows.children.length >= maxMembers) {
      notice(`每组最多包含 ${maxMembers} 个对象`, true);
      return;
    }
    rows.append(groupRow());
  };

  form.onsubmit = (event) => {
    event.preventDefault();
    const entries = [...rows.children].map((wrap) => ({
      key: wrap.querySelector('input[name=key]').value.trim(),
      file: wrap.querySelector('input[type=file]').files[0],
    }));
    run(select('#group-submit'), async () => {
      report.hidden = true;
      report.replaceChildren();
      if (!entries.length || entries.some((entry) => !entry.key || !entry.file)) {
        throw new Error('每个对象都需要填写对象键并选择数据文件');
      }
      if (entries.some((entry) => entry.file.size > 8 * 1024 * 1024)) {
        throw new Error('单个对象超过 8 MiB 上限');
      }
      if (new Set(entries.map((entry) => entry.key)).size !== entries.length) {
        throw new Error('组内对象键不能重复');
      }
      const sessionIds = [];
      let groupId = null;
      try {
        for (let i = 0; i < entries.length; i += 1) {
          const { key, file } = entries[i];
          const count = Math.ceil(file.size / chunkSize);
          progress.hidden = false;
          progress.textContent = `正在建立会话 ${key}（${i + 1}/${entries.length}）…`;
          const session = await post('/uploads', { key, count });
          sessionIds.push(session.id);
          for (let index = 0; index < count; index += 1) {
            progress.textContent = `正在分块接收 ${key} · ${index + 1}/${count}`;
            await api(`/uploads/${session.id}/parts/${index}`, {
              method: 'PUT',
              bytes: file.slice(index * chunkSize, (index + 1) * chunkSize),
            });
          }
        }
        progress.textContent = '正在组成发布组…';
        const group = await post('/groups', {
          sessions: sessionIds,
          name: nameInput.value.trim() || undefined,
        });
        groupId = group.id;
        progress.textContent = '正在同批发布整组…';
        const result = await post(`/groups/${groupId}/publish`);
        progress.hidden = true;
        form.reset();
        rows.replaceChildren(groupRow('测绘/空间索引.geojson'), groupRow('测绘/片区数据.bin'));
        renderReport(report, { gid: groupId, result });
        notice(`成组已同批发布 ${result.members.length} 个对象`);
        await refresh();
      } catch (error) {
        progress.hidden = true;
        renderReport(report, { gid: groupId, error });
        throw error;
      }
    });
  };
}
