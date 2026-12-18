"use strict";
// A single offline scenario. All files, devices, costs and service events are fixtures.
const el = id => document.getElementById(id);
const val = id => el(id).value;
const selected = id => el(id).selectedOptions[0].text;
const families = {
  strata: {name: 'Strata', versions: ['v0.2.33', 'v0.2.28'], context: 8192,
    reason: 'Qwen3.8-Flash-Next · Complete GGUF v3 shards. Optional vision and MTP sources are local.'},
  tabby: {name: 'TabbyAPI', versions: ['v1.7.4', 'v1.6.7'], context: 4096,
    reason: 'Dense Qwen3 · Verified EXL3 weights. Choose the ExLlamaV3 release used by TabbyAPI.'},
  radiance: {name: 'Radiance', versions: ['v2.10.1', 'v2.9.0'], context: 32768,
    reason: 'The pinned RAD file matches by size and hash. One text slot. 32 GiB GPU recommended.'},
};
const devices = {
  rx: {name: 'RX 9070 XT', vram: 16},
  pro: {name: 'AI PRO R9700', vram: 32},
};
let chosenGpu = '';
const contexts = [4096, 8192, 16384, 32768];
const savedContexts = new Map();
const prepared = new Set();
let family = '';
let saved;
let back;

function chooseModel() {
  if (family) savedContexts.set(family, val('context'));
  family = val('model');
  const runtime = families[family];
  el('release').disabled = !runtime;
  el('release').replaceChildren(new Option(runtime ? 'Choose a release…' : 'Choose a model first', ''));
  el('library').hidden = Boolean(runtime);
  el('settings').textContent = runtime ? `${runtime.name} settings` : 'Local library';
  if (!runtime) return;
  for (const version of runtime.versions) {
    const label = family === 'tabby' ? `TabbyAPI · ExLlamaV3 ${version}` : `${runtime.name} ${version}`;
    el('release').add(new Option(label, version));
  }
  el('context').replaceChildren(...contexts.map(n => new Option(`${n.toLocaleString('en-US')} tokens`, n)));
  el('context').value = savedContexts.get(family) || runtime.context;
  el('compatibility').textContent = runtime.reason;
}

function updateDevices() {
  const picker = el('gpu');
  const available = Object.keys(devices).filter(id => val('hardware') === 'both' || id === val('hardware'));
  // Only a new draft can adopt a sole device. A saved or explicit choice has an identity.
  const preferred = chosenGpu || (available.length === 1 ? available[0] : picker.value);
  picker.replaceChildren(new Option('Choose a GPU…', ''));
  picker.options[0].disabled = true;
  for (const id of available) {
    const device = devices[id];
    picker.add(new Option(`${device.name} · ${device.vram} GiB`, id));
  }
  picker.value = available.includes(preferred) ? preferred : '';
}

function blocker() {
  if (el('gpu').options.length === 1) return 'No compatible GPU detected. A gfx1201 device is required.';
  if (!val('gpu')) return chosenGpu ? `${devices[chosenGpu].name} is unavailable. Choose a replacement.` : 'Choose a GPU.';
  if (!family) return 'Choose a model to see compatible releases.';
  if (!val('release')) return 'Choose a compatible runtime release.';
  if (!val('name').trim() || val('name') !== val('name').trim()) return 'Enter a profile name without leading or trailing spaces.';
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$/.test(val('api'))) return 'API ID: start with a letter or number. Use letters, numbers, dots, dashes or underscores.';
  if (family === 'radiance' && !/^[a-z0-9][a-z0-9_-]*$/.test(val('api'))) return 'Radiance API ID: use lowercase letters, numbers, dashes or underscores.';
  if (!/^[1-9][0-9]{0,4}$/.test(val('port')) || +val('port') > 65535) return 'Enter a host port from 1 to 65,535.';
  if (val('port') === '8089') return 'Another service owns port 8089. Choose a free port.';
  if (family === 'strata') {
    if (val('vision') === 'On' && !val('projector')) return 'Choose a matching BF16 projector or turn CPU vision off.';
    if (val('mtp') === 'On' && !val('tensors')) return 'Choose the pinned BF16 tensors or turn MTP drafting off.';
  }
  if (family === 'tabby' && val('draft') === 'On' && !val('source')) return 'Choose a compatible draft or turn Draft model off.';
  return '';
}

function capacity() {
  const index = el('context').selectedIndex;
  let gib;
  if (family === 'radiance') gib = [25.3, 25.5, 26, 26.9][index];
  if (family === 'strata') gib = [9, 10, 11.5, 13][index] + (val('mtp') === 'On' ? 2 : 0);
  if (family === 'tabby') gib = 6 + [0.5, 1, 2, 3][index] * +val('cache') / 4 + (val('draft') === 'On' ? 1 : 0);
  const {vram} = devices[val('gpu')];
  const estimate = `Estimated VRAM ${gib} / ${vram} GiB`;
  const warning = gib > vram ? 'Warning: estimated use exceeds GPU memory. Consider a 32 GiB GPU.' : '';
  return {estimate, warning};
}

function updateEditor() {
  const enabled = Boolean(val('release'));
  el('native').hidden = !enabled;
  el('compatibility').hidden = !family || enabled;
  for (const key of Object.keys(families)) el(key).hidden = family !== key;
  for (const [field, source] of [['vision', 'projector'], ['mtp', 'tensors'], ['draft', 'source']]) {
    el(source).parentElement.hidden = val(field) === 'Off';
  }
  const error = blocker();
  el('save').disabled = Boolean(error);
  const device = devices[val('gpu')];
  const fit = enabled && device ? capacity() : null;
  const picker = el('gpu');
  const hadFocus = document.activeElement === picker;
  const count = picker.options.length - 1;
  picker.parentElement.hidden = !count || (count === 1 && Boolean(device));
  const identity = device && picker.parentElement.hidden ? device.name : '';
  const memory = fit?.estimate || (device && identity ? `${device.vram} GiB` : '');
  el('capacity').textContent = [identity, memory].filter(Boolean).join(' · ');
  if (hadFocus && picker.parentElement.hidden) el('capacity').focus();
  el('endpoint').textContent = enabled ? `127.0.0.1:${val('port')} · ${val('api')}` : '';
  el('hint').className = !device || (enabled && (error || fit?.warning)) ? 'warn' : '';
  el('hint').textContent = error || fit?.warning || 'Save this profile only. Nothing starts or downloads.';
}

function snapshot() {
  const settings = [['Context', selected('context')]];
  const work = [];
  if (family === 'strata') {
    settings.push(['CPU vision', val('vision')], ['MTP drafting', val('mtp')]);
    work.push('Pack GGUF weights');
    if (val('vision') === 'On') work.push('Convert BF16 projector to Q8_0');
    if (val('mtp') === 'On') work.push('Convert BF16 draft to Q2_0 experts');
  } else if (family === 'tabby') {
    settings.push(['KV cache', selected('cache')], ['Draft model', val('draft') === 'On' ? 'Native EXL3' : 'Off']);
  } else {
    settings.push(['Mode', 'Text only · fixed i8 cache']);
  }
  return {name: val('name'), runtime: families[family].name, model: selected('model'), release: selected('release'),
    gpu: selected('gpu'), ...capacity(), url: `http://127.0.0.1:${val('port')}/v1`, api: val('api'), settings, work};
}

function missing() {
  // Each example has exactly one model and one matching source for each optional role.
  return saved.work.filter(step => !prepared.has(`${saved.release}:${step}`));
}

function action(label, command, kind = '') {
  const button = document.createElement('button');
  button.textContent = label;
  button.className = kind;
  button.onclick = event => {
    if (event.detail < 2 && button.isConnected) command();
  };
  el('actions').append(button);
  return button;
}

function screen(title, state, hint, previous, instances = false) {
  back = previous;
  el('profiles').removeAttribute('aria-current');
  el('instances').removeAttribute('aria-current');
  el(instances ? 'instances' : 'profiles').setAttribute('aria-current', 'page');
  el('title').textContent = title;
  el('status').textContent = state;
  el('hint').textContent = hint;
  el('hint').className = '';
  el('actions').replaceChildren();
  el('editor').hidden = true;
  el('simulation').hidden = true;
  el('summary').hidden = false;
  el('summary').replaceChildren();
  if (back) action('Back', back).focus();
  else if (!document.activeElement.closest('header, footer')) el('title').focus({preventScroll:true});
}

function panel(title, rows) {
  const section = document.createElement('section');
  const heading = document.createElement('h2');
  heading.textContent = title;
  section.append(heading);
  for (const row of rows) {
    const line = document.createElement('p');
    if (typeof row === 'string') line.textContent = row;
    else {
      line.className = 'fact';
      const value = document.createElement('span');
      value.textContent = row[1];
      line.append(row[0], value);
    }
    section.append(line);
  }
  el('summary').append(section);
}

function profile() {
  panel(saved.name, [['Model', saved.model], ['Runtime', saved.release], ['GPU', saved.gpu],
    ['API model ID', saved.api], saved.url]);
}

function edit() {
  screen('Configure launch', 'Draft', '');
  el('editor').hidden = false;
  el('simulation').hidden = false;
  updateDevices();
  el('summary').hidden = true;
  action('Save profile', () => {
    if (blocker()) return updateEditor();
    chosenGpu = val('gpu');
    saved = snapshot();
    showSaved();
  }, 'primary').id = 'save';
  updateEditor();
  el('model').focus();
}

function showSaved(restoreReview = false) {
  const needsWork = missing().length > 0;
  screen('Saved profile', needsWork ? 'Saved' : 'Prepared', needsWork ? 'Prepare the missing resources before starting.' : 'All resources available. No running service.');
  profile();
  launchSettings(missing());
  const review = needsWork ? action('Review preparation', reviewPreparation, 'primary')
                           : action('Review start', reviewStart, 'primary');
  if (restoreReview) review.focus();
  action('Edit profile', edit);
}

function launchSettings(extra) {
  panel(`${saved.runtime} settings`, [...saved.settings, saved.estimate, ...extra]);
  if (saved.warning) {
    el('hint').className = 'warn';
    el('hint').textContent = saved.warning;
  }
}

function reviewPreparation() {
  const steps = missing();
  screen(`Prepare ${saved.name}`, 'Review', 'No service start, download or verification run.', () => showSaved(true));
  profile();
  panel('Local preparation', [...steps, 'Reuse the verified image on lab-docker.',
    'Offline conversion · no GPU required', 'Disk peak under 16 GiB · 42 GiB free']);
  action('Approve preparation', () => {
    screen(`Prepare ${saved.name}`, 'Preparing', 'The service will not start automatically.');
    profile();
    panel('Preparing local files', steps);
    setTimeout(() => {
      for (const step of steps) prepared.add(`${saved.release}:${step}`);
      showSaved();
    }, 1450);
  }, 'primary');
}

function reviewStart() {
  if (missing().length) return showSaved();
  screen('Start one service on lab-docker', 'Review', 'Uses the prepared local image. No build or download.', () => showSaved(true));
  profile();
  launchSettings(['Read-only model files. Local API.', 'Outbound connections possible.', 'Runs until stopped.']);
  action(`Start ${saved.runtime}`, start, 'primary');
}

function start() {
  screen(`Start ${saved.name}`, 'Queued', 'Waiting for the launch job.');
  profile();
  panel('Startup', ['Start request accepted', 'No container yet.']);
  setTimeout(() => {
    screen(`Start ${saved.name}`, 'Starting', `Waiting for the API to advertise ${saved.api}.`);
    profile();
    panel('Startup', ['Container running', 'Checking /v1/models…']);
  }, 850);
  setTimeout(() => {
    screen(`${saved.name} is serving ${saved.api}`, 'Ready', 'The expected API model is advertised. Inference has not been tested.');
    profile();
    panel(`${saved.runtime} settings`, saved.settings);
    action('View instance', instance, 'primary');
  }, 2450);
}

function instance(restore) {
  screen(`${saved.name} · ${saved.release}`, 'Ready', 'The instance keeps its settings until stopped.', null, true);
  panel('Connection', [saved.url, ['API model ID', saved.api], ['Inference', 'Not tested'], ['GPU', saved.gpu]]);
  panel(saved.model, saved.settings);
  const logs = action('Logs', () => {
    screen(`${saved.name} · Logs`, 'Ready', 'Back closes this reader only.', () => instance('logs'), true);
    profile();
    panel('Startup events', ['Container started', 'GET /v1/models   200', `Advertised ${saved.api}`]);
  });
  const stop = action('Stop…', () => {
    screen(`Stop ${saved.name} on lab-docker?`, 'Confirm stop', 'Back keeps the service running.', () => instance('stop'), true);
    profile();
    panel('Stop one instance', ['Active requests will be interrupted.', 'Keep the profile, image and model files.']);
    action('Stop instance', () => {
      screen(saved.name, 'Stopped', 'Container exit confirmed. The prepared profile is available.', null, true);
      profile();
      panel('Service stopped', ['Local port released.']);
      action('View profile', showSaved, 'primary');
    }, 'stop');
  });
  if (restore === 'logs') logs.focus();
  if (restore === 'stop') stop.focus();
}

el('editor').onchange = event => {
  if (event.target === el('model')) chooseModel();
  if (event.target === el('gpu') && val('gpu')) chosenGpu = val('gpu');
  updateEditor();
};
el('editor').oninput = event => {
  if (event.target.tagName === 'INPUT') updateEditor();
};
el('hardware').onchange = () => {
  updateDevices();
  updateEditor();
};
el('theme').onchange = () => document.querySelector('main').className = val('theme');
el('reset').onclick = () => location.reload();
window.addEventListener('keydown', event => {
  if (event.repeat && ['Enter', ' ', 'Escape'].includes(event.key) && event.target.tagName !== 'INPUT') {
    event.preventDefault();
    return;
  }
  if (event.key === 'Escape' && back) back();
});
chooseModel();
edit();
