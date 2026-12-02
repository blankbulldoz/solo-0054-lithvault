export async function api(path, options = {}) {
  const { method = 'GET', data, bytes } = options;
  const response = await fetch(`/api${path}`, {
    method,
    headers: data === undefined ? {} : { 'Content-Type': 'application/json' },
    body: data === undefined ? bytes : JSON.stringify(data),
  });
  if (!response.ok) {
    const error = await response.json();
    throw new Error(error.error);
  }
  return response.json();
}

export function post(path, data) {
  return api(path, { method: 'POST', data });
}

export function query(path, fields) {
  return `${path}?${new URLSearchParams(fields)}`;
}
