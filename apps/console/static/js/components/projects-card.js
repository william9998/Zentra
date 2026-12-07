// projects-card.js —— 專案（specs/application.md〈Project〉）：Application 的分組與資源上限。
//
// - 每個專案在 k3s 有自己的 namespace；上限 = 全部 Pod 的 CPU / 記憶體上限加總，加上 Application 數。
// - 部署前平台就算好會不會超過，超過當場拒絕；調低上限不影響已經在跑的，只擋之後的部署。
// - default 專案放原本的 Application，不能刪、預設不限。其他專案要先清空才能刪。
//
// 屬性名一律 `data-prj-*`，id 一律 `prj-*`。名稱、說明都來自 API，全部走 textContent。

import { ApiError, createProject, deleteProject, listProjects, updateProject } from '../api.js';
import { createErrorBox, el } from '../dom.js';

const FRAME = `
  <div class="keys-card" data-prj-root>
    <p class="field-hint">
      把 Application 分組，各自有用量上限，一組用爆不會拖垮別組。Application 建立時選專案，之後不能換。
      上限算的是每個 Pod 的上限加總（排程工作算一個 Pod），換版時新舊版會短暫同時跑，也要放得下。
    </p>
    <form class="keys-form" data-prj-form>
      <div class="form-grid">
        <div class="field">
          <label for="prj-name">名稱</label>
          <input type="text" id="prj-name" autocomplete="off" spellcheck="false" maxlength="30" placeholder="team-a"
                 aria-describedby="prj-name-hint">
          <p class="field-hint" id="prj-name-hint">小寫英數與 -，最長 30，建立後不能改。</p>
        </div>
        <div class="field">
          <label for="prj-desc">說明<span class="field-optional">選填</span></label>
          <input type="text" id="prj-desc" autocomplete="off" maxlength="1000">
        </div>
        <div class="field">
          <label for="prj-cpu">CPU 上限</label>
          <input type="text" id="prj-cpu" autocomplete="off" spellcheck="false" value="4" aria-describedby="prj-cpu-hint">
          <p class="field-hint" id="prj-cpu-hint">核心數，例 4、2.5、500m。留空 = 不限。</p>
        </div>
        <div class="field">
          <label for="prj-memory">記憶體上限</label>
          <input type="text" id="prj-memory" autocomplete="off" spellcheck="false" value="8Gi"
                 aria-describedby="prj-memory-hint">
          <p class="field-hint" id="prj-memory-hint">例 8Gi、512Mi。留空 = 不限。</p>
        </div>
        <div class="field">
          <label for="prj-apps">Application 數上限</label>
          <input type="text" id="prj-apps" inputmode="numeric" value="20" aria-describedby="prj-apps-hint">
          <p class="field-hint" id="prj-apps-hint">留空 = 不限。</p>
        </div>
        <div class="field">
          <label for="prj-storage">硬碟上限</label>
          <input type="text" id="prj-storage" autocomplete="off" spellcheck="false" value="20Gi"
                 aria-describedby="prj-storage-hint">
          <p class="field-hint" id="prj-storage-hint">全部 Application 硬碟大小加總，例 20Gi。留空 = 不限。</p>
        </div>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-primary" data-prj-create disabled>建立專案</button>
      </div>
    </form>
    <div data-prj-error hidden></div>
    <div data-prj-list></div>
    <p class="visually-hidden" data-prj-live aria-live="polite"></p>
  </div>
`;

const orNull = (value) => (value.trim() === '' ? null : value.trim());

/** 「已用 / 上限」，上限 null = 不限。 */
const usageText = (label, used, limit) => label + ' ' + used + ' / ' + (limit === null ? '不限' : limit);

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const form = root.querySelector('[data-prj-form]');
  const nameInput = root.querySelector('#prj-name');
  const createButton = root.querySelector('[data-prj-create]');
  const errorSlot = root.querySelector('[data-prj-error]');
  const list = root.querySelector('[data-prj-list]');
  const live = root.querySelector('[data-prj-live]');

  let rows = [];
  let editing = null;
  let busy = false;

  const say = (message) => { live.textContent = message; };
  const clearError = () => { errorSlot.hidden = true; errorSlot.replaceChildren(); };
  const guard = (error) => {
    if (!(error instanceof ApiError)) throw error;
    errorSlot.replaceChildren(createErrorBox(error));
    errorSlot.hidden = false;
  };
  const changed = () => { if (typeof props.onChange === 'function') props.onChange(); };

  const syncForm = () => {
    createButton.disabled = busy || nameInput.value.trim().length === 0;
    createButton.textContent = busy ? '建立中…' : '建立專案';
  };

  const quotaInputs = (project) => {
    const box = el('div', 'form-grid');
    const make = (id, label, value) => {
      const field = el('div', 'field');
      const labelNode = el('label', null, label);
      labelNode.htmlFor = id;
      const input = document.createElement('input');
      input.type = 'text';
      input.id = id;
      input.autocomplete = 'off';
      input.value = value === null || value === undefined ? '' : String(value);
      field.append(labelNode, input);
      box.append(field);
      return input;
    };
    const desc = make('prj-edit-desc', '說明', project.description);
    const cpu = make('prj-edit-cpu', 'CPU 上限（留空 = 不限）', project.quota.cpu);
    const memory = make('prj-edit-memory', '記憶體上限（留空 = 不限）', project.quota.memory);
    const apps = make('prj-edit-apps', 'Application 數上限（留空 = 不限）', project.quota.applications);
    const storage = make('prj-edit-storage', '硬碟上限（留空 = 不限）', project.quota.storage);
    return { box, desc, cpu, memory, apps, storage };
  };

  const rowNode = (project) => {
    const node = el('div', 'mcp-key-row');
    node.dataset.prjRow = project.name;
    const head = el('div', 'mcp-key-head');
    const identity = el('div', 'list-identity');
    identity.append(el('span', 'list-title', project.name));
    identity.append(el('span', 'list-description', project.description || 'namespace ' + project.namespace));
    head.append(identity);
    head.append(el('span', 'text-xs text-secondary', usageText('CPU', project.usage.cpu, project.quota.cpu)));
    head.append(el('span', 'text-xs text-secondary', usageText('記憶體', project.usage.memory, project.quota.memory)));
    head.append(el('span', 'text-xs text-secondary',
      usageText('Application', project.usage.applications, project.quota.applications)));
    head.append(el('span', 'text-xs text-secondary', usageText('硬碟', project.usage.storage, project.quota.storage)));
    const actions = el('div', 'data-row-actions');
    const edit = el('button', 'btn-ghost btn-sm', editing === project.name ? '取消' : '改上限');
    edit.type = 'button';
    edit.dataset.prjEdit = project.name;
    edit.addEventListener('click', () => {
      editing = editing === project.name ? null : project.name;
      render();
    });
    actions.append(edit);
    if (project.name !== 'default') {
      const remove = el('button', 'btn-ghost btn-sm', '刪除');
      remove.type = 'button';
      remove.dataset.prjDelete = project.name;
      remove.disabled = project.usage.applications > 0;
      if (remove.disabled) remove.title = '專案裡還有 Application，先刪掉它們';
      remove.addEventListener('click', () => doDelete(project, remove));
      actions.append(remove);
    }
    head.append(actions);
    node.append(head);
    if (editing === project.name) {
      const inputs = quotaInputs(project);
      node.append(inputs.box);
      node.append(el('p', 'field-hint', '調低到比現在用量還低也可以：已經在跑的不受影響，之後的部署會被擋。'));
      const save = el('button', 'btn-primary btn-sm', '儲存');
      save.type = 'button';
      save.dataset.prjSave = project.name;
      save.addEventListener('click', () => doUpdate(project, inputs, save));
      node.append(save);
    }
    return node;
  };

  const render = () => {
    list.replaceChildren();
    rows.forEach((project) => list.append(rowNode(project)));
  };

  const load = async () => {
    try {
      rows = await listProjects();
      render();
    } catch (error) {
      guard(error);
    }
  };

  const doUpdate = async (project, inputs, button) => {
    clearError();
    button.disabled = true;
    try {
      const apps = orNull(inputs.apps.value);
      const updated = await updateProject(project.name, {
        description: orNull(inputs.desc.value),
        quota: { cpu: orNull(inputs.cpu.value), memory: orNull(inputs.memory.value),
          applications: apps === null ? null : Number(apps), storage: orNull(inputs.storage.value) },
      });
      rows = rows.map((item) => (item.name === updated.name ? updated : item));
      editing = null;
      render();
      say('「' + project.name + '」的上限已更新。');
      changed();
    } catch (error) {
      button.disabled = false;
      guard(error);
    }
  };

  const doDelete = async (project, button) => {
    if (!window.confirm('刪除專案「' + project.name + '」？它在 k3s 的 namespace 會一起收掉。')) return;
    clearError();
    button.disabled = true;
    try {
      await deleteProject(project.name);
      rows = rows.filter((item) => item.name !== project.name);
      render();
      say('「' + project.name + '」已刪除。');
      changed();
    } catch (error) {
      button.disabled = false;
      guard(error);
    }
  };

  const onSubmit = async (event) => {
    event.preventDefault();
    if (createButton.disabled) return;
    clearError();
    busy = true;
    syncForm();
    try {
      const apps = orNull(root.querySelector('#prj-apps').value);
      const created = await createProject({
        name: nameInput.value.trim(),
        description: orNull(root.querySelector('#prj-desc').value),
        quota: {
          cpu: orNull(root.querySelector('#prj-cpu').value),
          memory: orNull(root.querySelector('#prj-memory').value),
          applications: apps === null ? null : Number(apps),
          storage: orNull(root.querySelector('#prj-storage').value),
        },
      });
      rows = [...rows, created];
      render();
      nameInput.value = '';
      root.querySelector('#prj-desc').value = '';
      say('已建立「' + created.name + '」。');
      changed();
    } catch (error) {
      guard(error);
    } finally {
      busy = false;
      syncForm();
    }
  };

  form.addEventListener('submit', onSubmit);
  nameInput.addEventListener('input', syncForm);
  syncForm();
  load();

  return {
    refresh: load,
    destroy() {
      form.removeEventListener('submit', onSubmit);
      nameInput.removeEventListener('input', syncForm);
      root.replaceChildren();
    },
  };
}
