// access-tokens-card.js —— 限定權限的 token（specs/api.md〈認證〉）。
//
// - 權限三級：read（只看 Application）、deploy（再加部署、回滾、執行、改 spec）、admin（全部）。
// - read / deploy 可以限定範圍：幾個專案（含之後在裡面新建的）或幾個 Application，二選一；admin 不能限定。
// - 明文只出現一次（同 MCP key）：發完之後自己關掉那個區塊。撤銷立即生效，列表留著（灰掉）。
//
// 屬性名一律 `data-tok-*`，id 一律 `tok-*`。名稱、Application 名都來自 API，全部走 textContent。

import {
  ApiError, createAccessToken, listAccessTokens, listApplications, listProjects, revokeAccessToken,
} from '../api.js';
import { createCopyButton, createErrorBox, el, formatDateTime } from '../dom.js';

const ROLE_TEXT = {
  read: '只能看',
  deploy: '可以部署',
  admin: '管理者（全部）',
};

const STATE_TEXT = { active: '可用', revoked: '已撤銷', expired: '已過期' };

const FRAME = `
  <div class="keys-card" data-tok-root>
    <p class="field-hint">
      給 CI、腳本或其他人用，不必交出管理者 token。用法同管理者 token：<code class="mono">Authorization: Bearer &lt;token&gt;</code>，
      或 <code class="mono">zentra</code> CLI 的 <code class="mono">ZENTRA_TOKEN</code>。
    </p>

    <form class="keys-form" data-tok-form>
      <div class="field">
        <label for="tok-name">用途名稱</label>
        <input type="text" id="tok-name" autocomplete="off" maxlength="128"
               placeholder="例如：GitHub Actions：my-api" aria-describedby="tok-name-hint">
        <p class="field-hint" id="tok-name-hint">給人看的；操作紀錄裡會顯示成 token:名稱。</p>
      </div>
      <div class="field">
        <label for="tok-role">權限</label>
        <select id="tok-role" aria-describedby="tok-role-hint">
          <option value="deploy">可以部署（CI 用這個）</option>
          <option value="read">只能看</option>
          <option value="admin">管理者（全部）</option>
        </select>
        <p class="field-hint" id="tok-role-hint"></p>
      </div>
      <div class="field" data-tok-scope-field>
        <label for="tok-scope">範圍</label>
        <select id="tok-scope">
          <option value="all">全部 Application</option>
          <option value="projects">只限幾個專案</option>
          <option value="applications">只限幾個 Application</option>
        </select>
      </div>
      <div class="field" role="group" aria-labelledby="tok-projects-label" data-tok-projects-field hidden>
        <span id="tok-projects-label">只能碰這些專案裡的 Application</span>
        <div data-tok-projects></div>
        <p class="field-hint">包括之後在這些專案裡新建的。</p>
      </div>
      <div class="field" role="group" aria-labelledby="tok-apps-label" data-tok-apps-field hidden>
        <span id="tok-apps-label">只能碰這些 Application</span>
        <div data-tok-apps></div>
      </div>
      <div class="field">
        <label for="tok-expiry">有效期限</label>
        <select id="tok-expiry">
          <option value="">不過期</option>
          <option value="30">30 天</option>
          <option value="90">90 天</option>
          <option value="365">1 年</option>
        </select>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-primary" data-tok-issue disabled>發一把新的 token</button>
      </div>
    </form>

    <div class="keys-reveal" data-tok-reveal hidden></div>
    <div data-tok-error hidden></div>
    <div data-tok-list></div>
    <p class="visually-hidden" data-tok-live aria-live="polite"></p>
  </div>
`;

const ROLE_HINT = {
  read: '只看得到 Application：清單、狀態、log、部署與執行紀錄、機密名稱（沒有值）。',
  deploy: '再加上部署、回滾、手動執行、暫停 / 恢復排程、改 spec。不能建立或刪除 Application、不能存機密的值、碰不到 Agent。',
  admin: '什麼都能做，等於管理者 token（含發 token、Agent、MCP key、registry 憑證）。只給完全信任的對象。',
};

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const form = root.querySelector('[data-tok-form]');
  const nameInput = root.querySelector('#tok-name');
  const roleSelect = root.querySelector('#tok-role');
  const roleHint = root.querySelector('#tok-role-hint');
  const scopeField = root.querySelector('[data-tok-scope-field]');
  const scopeSelect = root.querySelector('#tok-scope');
  const projectsField = root.querySelector('[data-tok-projects-field]');
  const projectsSlot = root.querySelector('[data-tok-projects]');
  const appsField = root.querySelector('[data-tok-apps-field]');
  const appsSlot = root.querySelector('[data-tok-apps]');
  const expirySelect = root.querySelector('#tok-expiry');
  const issueButton = root.querySelector('[data-tok-issue]');
  const reveal = root.querySelector('[data-tok-reveal]');
  const errorSlot = root.querySelector('[data-tok-error]');
  const list = root.querySelector('[data-tok-list]');
  const live = root.querySelector('[data-tok-live]');
  const timers = props.timers;

  let rows = [];
  let appNames = [];
  let projectNames = [];
  const chosen = new Set();
  const chosenProjects = new Set();
  let busy = false;

  const say = (message) => { live.textContent = message; };
  const clearError = () => { errorSlot.hidden = true; errorSlot.replaceChildren(); };
  const guard = (error) => {
    if (!(error instanceof ApiError)) throw error;
    errorSlot.replaceChildren(createErrorBox(error));
    errorSlot.hidden = false;
  };

  const syncForm = () => {
    issueButton.disabled = busy || nameInput.value.trim().length === 0;
    issueButton.textContent = busy ? '產生中…' : '發一把新的 token';
    roleHint.textContent = ROLE_HINT[roleSelect.value];
    const admin = roleSelect.value === 'admin';
    scopeField.hidden = admin;
    projectsField.hidden = admin || scopeSelect.value !== 'projects';
    appsField.hidden = admin || scopeSelect.value !== 'applications';
  };

  const checkboxes = (slot, names, picked, dataKey, emptyText) => {
    slot.replaceChildren();
    const box = el('div', 'mcp-agent-pick');
    if (names.length === 0) box.append(el('p', 'field-hint', emptyText));
    names.forEach((name) => {
      const label = el('label', 'mcp-agent-option');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = picked.has(name);
      input.dataset[dataKey] = name;
      input.addEventListener('change', () => {
        if (input.checked) picked.add(name); else picked.delete(name);
      });
      label.append(input, el('span', 'mono', name));
      box.append(label);
    });
    slot.append(box);
  };

  const renderApps = () => {
    checkboxes(appsSlot, appNames, chosen, 'tokApp', '還沒有 Application。');
    checkboxes(projectsSlot, projectNames, chosenProjects, 'tokProject', '還沒有專案。');
  };

  const showPlaintext = (issued) => {
    reveal.replaceChildren();
    const title = el('p', 'keys-reveal-title');
    title.append(el('span', 'status-dot status-dot--PUBLISHED'));
    title.append(' 這是「' + issued.name + '」的 token，');
    title.append(el('strong', null, '只會出現這一次'));
    title.append('。現在複製走（例如存成 CI 的 secret），關掉之後平台也拿不回來。');
    reveal.append(title);
    const valueRow = el('div', 'keys-reveal-value');
    valueRow.append(el('code', 'mono keys-plaintext', issued.plaintext));
    if (timers) valueRow.append(createCopyButton(() => issued.plaintext, timers, '複製'));
    reveal.append(valueRow);
    const dismiss = el('button', 'btn-ghost btn-sm', '我已經複製好了');
    dismiss.type = 'button';
    dismiss.addEventListener('click', () => {
      reveal.replaceChildren();
      reveal.hidden = true;
      nameInput.focus();
    });
    reveal.append(dismiss);
    reveal.hidden = false;
  };

  const rowNode = (row) => {
    const inactive = row.state !== 'active';
    const node = el('div', 'mcp-key-row' + (inactive ? ' data-row--muted' : ''));
    const head = el('div', 'mcp-key-head');
    const identity = el('div', 'list-identity');
    identity.append(el('span', 'list-title', row.name));
    identity.append(el('span', 'list-description mono', row.tokenPrefix + '…'));
    head.append(identity);
    head.append(el('span', 'text-xs text-secondary', ROLE_TEXT[row.role] || row.role));
    head.append(el('span', 'text-xs text-secondary',
      row.lastUsedAt ? '最後使用 ' + formatDateTime(row.lastUsedAt) : '沒用過'));
    const state = el('span', 'status');
    state.append(el('span', 'status-dot status-dot--' + (inactive ? 'CANCELLED' : 'SUCCEEDED')));
    state.append(el('span', 'status-label', STATE_TEXT[row.state] || row.state));
    head.append(state);
    const actions = el('div', 'data-row-actions');
    if (row.state !== 'revoked') {
      const revoke = el('button', 'btn-ghost btn-sm', '撤銷');
      revoke.type = 'button';
      revoke.dataset.tokRevoke = row.tokenId;
      revoke.addEventListener('click', () => doRevoke(row, revoke));
      actions.append(revoke);
    }
    head.append(actions);
    node.append(head);
    let scope = '全部 Application';
    if (row.role === 'admin') scope = '全部';
    else if (row.projects) scope = '只限專案：' + row.projects.join('、');
    else if (row.applications) scope = '只能碰：' + row.applications.join('、');
    const expiry = row.expiresAt ? formatDateTime(row.expiresAt) + ' 到期' : '不過期';
    node.append(el('p', 'mcp-key-agents', scope + '｜' + expiry + '｜由 ' + row.createdBy + ' 在 '
      + formatDateTime(row.createdAt) + ' 發'));
    return node;
  };

  const render = () => {
    list.replaceChildren();
    if (rows.length === 0) {
      const empty = el('div', 'empty');
      empty.append(el('p', 'empty-text', '還沒有 token。CI 部署建議發一把「可以部署」、只限那一個 Application 的。'));
      list.append(empty);
      return;
    }
    rows.forEach((row) => list.append(rowNode(row)));
  };

  const doRevoke = async (row, button) => {
    if (!window.confirm('撤銷「' + row.name + '」？立刻失效，帶著它的呼叫（例如 CI 部署）會被擋下來。')) return;
    button.disabled = true;
    clearError();
    try {
      const updated = await revokeAccessToken(row.tokenId);
      rows = rows.map((item) => (item.tokenId === updated.tokenId ? updated : item));
      render();
      say('「' + row.name + '」已撤銷。');
      if (typeof props.onChange === 'function') props.onChange();
    } catch (error) {
      button.disabled = false;
      guard(error);
    }
  };

  const onSubmit = async (event) => {
    event.preventDefault();
    if (issueButton.disabled) return;
    clearError();
    busy = true;
    syncForm();
    try {
      const role = roleSelect.value;
      const scope = role === 'admin' ? 'all' : scopeSelect.value;
      const issued = await createAccessToken({
        name: nameInput.value.trim(),
        role,
        applications: scope === 'applications' ? appNames.filter((name) => chosen.has(name)) : [],
        projects: scope === 'projects' ? projectNames.filter((name) => chosenProjects.has(name)) : [],
        expiresInDays: expirySelect.value ? Number(expirySelect.value) : null,
      });
      rows = [issued, ...rows];
      render();
      showPlaintext(issued);
      nameInput.value = '';
      chosen.clear();
      chosenProjects.clear();
      renderApps();
      say('已發出「' + issued.name + '」。');
      if (typeof props.onChange === 'function') props.onChange();
    } catch (error) {
      guard(error);
    } finally {
      busy = false;
      syncForm();
    }
  };

  const load = async () => {
    try {
      const [tokens, apps, projects] = await Promise.all([listAccessTokens(), listApplications(), listProjects()]);
      rows = tokens;
      appNames = apps.map((app) => app.name).sort();
      projectNames = projects.map((project) => project.name);
      renderApps();
      render();
    } catch (error) {
      guard(error);
    }
  };

  form.addEventListener('submit', onSubmit);
  nameInput.addEventListener('input', syncForm);
  roleSelect.addEventListener('change', syncForm);
  scopeSelect.addEventListener('change', syncForm);
  syncForm();
  load();

  return {
    refresh: load,
    destroy() {
      form.removeEventListener('submit', onSubmit);
      root.replaceChildren();
    },
  };
}
