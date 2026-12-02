export async function api(path, options = {}) {
  const { method = 'GET', data, bytes } = options;
  const response = await fetch(`/api${path}`, {
    method,
    headers: data === undefined ? {} : { 'Content-Type': 'application/json' },
    body: data === undefined ? bytes : JSON.stringify(data),
  });
  if (!response.ok) {
    const error = await response.json();
    const failure = new Error(error.error || `请求失败（${response.status}）`);
    failure.status = response.status;
    failure.code = error.code;
    failure.details = error.details;
    throw failure;
  }
  return response.json();
}

export function post(path, data) {
  return api(path, { method: 'POST', data });
}

export function query(path, fields) {
  return `${path}?${new URLSearchParams(fields)}`;
}

export function describeOccupant(occupant) {
  if (!occupant) return '来源未知';
  const short = (id) => (id ? id.slice(0, 8) : '');
  if (occupant.kind === 'group') return `后来的发布组 ${short(occupant.id)}`;
  if (occupant.kind === 'upload') return `单对象发布会话 ${short(occupant.id)}`;
  if (occupant.kind === 'remove') return '删除标记';
  return occupant.kind;
}

export function formatGroupProblems(details) {
  const problems = details?.problems ?? [];
  return problems.map((problem) => {
    const key = problem.key ? `对象键「${problem.key}」：` : '';
    switch (problem.code) {
      case 'parts_incomplete':
        return `${key}会话仅收到 ${problem.received}/${problem.expected} 个块`;
      case 'session_closed':
        return `${key}会话已${problem.status === 'published' ? '发布' : '中止'}`;
      case 'block_unavailable':
        return `${key}块 ${String(problem.digest || '').slice(0, 12)} 在主盘状态为 ${problem.state}`;
      case 'head_changed':
        return `${key}对象头已由 v${problem.base} 换代到 v${problem.current}（${describeOccupant(problem.occupant)}）`;
      default:
        return `${key}${problem.code}`;
    }
  });
}
