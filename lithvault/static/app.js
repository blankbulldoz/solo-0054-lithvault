import { notice, run, select } from './components.js';
import { bindUpload, renderObjects } from './objects.js';
import { bindPoints, renderPoints } from './points.js';
import { bindMaintenance, renderUsage } from './maintenance.js';
import { bindMigration, renderMigration } from './migration.js';

async function refresh() {
  const connection = select('#connection');
  try {
    await Promise.all([renderUsage(), renderObjects(refresh), renderPoints(refresh), renderMigration()]);
    connection.textContent = '归档仓在线';
    delete connection.dataset.offline;
  } catch (error) {
    connection.textContent = '无法读取归档仓';
    connection.dataset.offline = 'true';
    throw error;
  }
}

const tabs = [...document.querySelectorAll('[role=tab]')];
function activate(target) {
  for (const tab of tabs) {
    const active = tab === target;
    tab.setAttribute('aria-selected', active);
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
  }
}
for (const [index, tab] of tabs.entries()) {
  tab.onclick = () => activate(tab);
  tab.onkeydown = (event) => {
    const direction = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!direction) return;
    event.preventDefault();
    const target = tabs[(index + direction + tabs.length) % tabs.length];
    activate(target);
    target.focus();
  };
}
select('#refresh').onclick = (event) => run(event.currentTarget, refresh);
bindUpload(refresh);
bindPoints(refresh);
bindMaintenance(refresh);
bindMigration(refresh);
refresh().catch((error) => notice(error.message, true));
