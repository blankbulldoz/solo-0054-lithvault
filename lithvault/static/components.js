export const select = (name) => document.querySelector(name);

export function node(tag, text, className) {
  const result = document.createElement(tag);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}

export function button(text, onClick, className = 'quiet') {
  const result = node('button', text, className);
  result.type = 'button';
  result.addEventListener('click', onClick);
  return result;
}

export function download(label, href) {
  const link = node('a', label, 'download');
  link.href = href;
  return link;
}

export function actions(...controls) {
  const result = node('div', undefined, 'actions');
  result.append(...controls);
  return result;
}

export function table(target, headers, rows, empty) {
  target.replaceChildren();
  if (!rows.length) {
    target.append(node('p', empty, 'empty'));
    return;
  }
  const scroll = node('div', undefined, 'scroll');
  const grid = node('table');
  const title = grid.createTHead().insertRow();
  for (const heading of headers) title.append(node('th', heading));
  const body = grid.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const value of row) {
      const cell = tr.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value;
    }
  }
  scroll.append(grid);
  target.append(scroll);
}

export function badge(text, bad = false) {
  const value = node('span', text, 'badge');
  if (bad) value.dataset.state = 'bad';
  return value;
}

export function size(value) {
  if (value >= 2 ** 20) return `${(value / 2 ** 20).toFixed(2)} MiB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${value} B`;
}

let feedbackTimer;
export function notice(text, error = false) {
  const status = select('#feedback');
  status.textContent = text;
  status.dataset.error = error;
  status.hidden = false;
  clearTimeout(feedbackTimer);
  if (!error) feedbackTimer = setTimeout(() => { status.hidden = true; }, 6000);
}

export async function run(control, action) {
  control.disabled = true;
  try {
    return await action();
  } catch (error) {
    notice(error.message, true);
  } finally {
    control.disabled = false;
  }
}
