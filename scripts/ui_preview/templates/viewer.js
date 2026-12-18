"use strict";
const byId = id => document.getElementById(id);
const deck = JSON.parse(byId('sheets').textContent);
const foundation = location.search === '?foundation' ? JSON.parse(byId('foundation').textContent) : null;
const keys = Object.keys(foundation || deck);
if (foundation) {
  document.title = 'Proposal C · Shared foundation';
  byId('route').textContent = 'All screens';
}
const selector = byId('state');
const groups = new Map();
let current;
let visible;

function fragment({key, size, theme}) {
  return `#${key}-${size}-${theme}`;
}

function navigate(change) {
  location.hash = fragment({...current, ...change});
}

function selectButton(id, value) {
  for (const button of byId(id).children) {
    button.setAttribute('aria-pressed', String(button.dataset.value === value));
  }
}

for (const key of keys) {
  const sheet = deck[key];
  const section = foundation ? foundation[key] : sheet.group;
  if (!groups.has(section)) {
    const group = document.createElement('optgroup');
    group.label = section;
    selector.append(group);
    groups.set(section, group);
    const tab = document.createElement('button');
    tab.textContent = section;
    tab.dataset.value = section;
    tab.onclick = () => navigate({key});
    byId('groups').append(tab);
  }
  const suffix = sheet.scope === 'MVP' ? '' : ' · Post-MVP';
  groups.get(section).append(new Option(`${key}   ${sheet.title}${suffix}`, key));
}

function display() {
  const [id, width, mode] = location.hash.slice(1).split('-');
  const key = keys.includes(id) ? id : keys[0];
  const sheet = deck[key];
  const size = ['80', '120', '160'].includes(width) ? width : '120';
  const theme = ['dark', 'light', 'mono'].includes(mode) ? mode : 'dark';
  current = {key, size, theme};
  if (visible) visible.hidden = true;
  visible = byId(`C-${key}-${size}`);
  visible.className = `w${size} ${theme}`;
  visible.hidden = false;
  const index = keys.indexOf(key);
  selector.value = key;
  byId('tag').textContent = `${key} · ${foundation ? 'Foundation' : sheet.scope}`;
  if (foundation) byId('route').href = `index.html${fragment(current)}`;
  byId('heading').textContent = sheet.title;
  byId('count').textContent = `${index + 1}/${keys.length}`;
  byId('prev').disabled = index === 0;
  byId('next').disabled = index === keys.length - 1;
  selectButton('groups', foundation ? foundation[key] : sheet.group);
  selectButton('sizes', size);
  selectButton('themes', theme);
  byId('note').textContent = sheet.note;
  byId('links').replaceChildren();
  for (const id of sheet.features) {
    const link = document.createElement('a');
    link.textContent = `Matrix · ${id}`;
    link.href = `matrix.html#${id}`;
    byId('links').append(link);
  }
  for (const related of sheet.related) {
    const link = document.createElement('a');
    link.textContent = `${related} · ${deck[related].title}`;
    const outside = foundation && !foundation[related];
    link.href = (outside ? 'index.html' : '') + fragment({...current, key: related});
    if (outside) link.textContent += ' · All screens';
    byId('links').append(link);
  }
}

function step(offset) {
  const key = keys[keys.indexOf(current.key) + offset];
  if (key) navigate({key});
}

byId('prev').onclick = () => step(-1);
byId('next').onclick = () => step(1);
selector.onchange = () => navigate({key: selector.value});
for (const field of ['size', 'theme']) {
  for (const button of byId(`${field}s`).children) {
    button.onclick = () => navigate({[field]: button.dataset.value});
  }
}
byId('zoom').onclick = () => {
  const fixed = byId('stage').dataset.zoom !== 'true';
  byId('stage').dataset.zoom = String(fixed);
  byId('zoom').setAttribute('aria-pressed', String(fixed));
};
window.addEventListener('hashchange', display);
window.addEventListener('keydown', event => {
  if (event.target === selector || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
  if (event.target === byId('stage') && event.key.startsWith('Arrow')) return;
  if (event.key === 'ArrowLeft') step(-1);
  else if (event.key === 'ArrowRight') step(1);
  else return;
  event.preventDefault();
});
display();
