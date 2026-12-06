// app-secrets-card.js —— Application 的機密（specs/application.md §機密）。
//
// 和 Agent 的機密不同：這裡的值**會**變成容器的環境變數 —— 在設定的 secrets 欄位引用它才會。
// 值只寫不讀；換值下一次部署起生效。

import {
  ApiError, deleteAppSecret, listAppSecrets, putAppSecret, viewAppSecretUsers,
} from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const FRAME = `
  <section class="card">
    <div class="card-header"><h2 class="card-title">機密</h2></div>
    <p class="field-hint">
      密碼、連線字串、API key 放這裡，不要放在設定的 env（那裡的值看得到）。
      存好後在下面「設定」的 <code class="mono">secrets</code> 寫
      <code class="mono">{"DATABASE_URL": "db-url"}</code>，容器裡就有環境變數 <code class="mono">DATABASE_URL</code>。
      <strong>存進去就讀不回來；換值下一次部署起生效</strong>（要立刻生效就把同一個 image 再部署一次）。
    </p>
    <div data-sec-error hidden></div>
    <div class="data-list" data-sec-list></div>
    <form class="keys-form" data-sec-form novalidate>
      <div class="form-grid">
        <div class="field">
          <label for="sec-name">名稱</label>
          <input type="text" id="sec-name" autocomplete="off" spellcheck="false" placeholder="db-url">
        </div>
        <div class="field">
          <label for="sec-value">值</label>
          <input type="password" id="sec-value" autocomplete="new-password">
        </div>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-secondary" data-sec-submit>儲存機密</button>
      </div>
    </form>
  </section>
`;

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const appName = props.appName;
  const list = root.querySelector('[data-sec-list]');
  const errorSlot = root.querySelector('[data-sec-error]');
  const form = root.querySelector('[data-sec-form]');
  const nameInput = root.querySelector('#sec-name');
  const valueInput = root.querySelector('#sec-value');
  let rows = [];

  const showError = (error, hint) => {
    const box = createErrorBox(error, hint ? { hint } : {});
    errorSlot.replaceChildren(box);
    errorSlot.hidden = false;
  };

  const render = () => {
    list.replaceChildren();
    if (rows.length === 0) {
      list.appendChild(el('p', 'empty-text', '沒有機密。'));
      return;
    }
    const header = el('div', 'data-row data-row--header data-row--app-secrets');
    for (const text of ['名稱', '用在', '更新時間', '']) header.appendChild(el('span', null, text));
    list.appendChild(header);
    for (const row of rows) {
      const line = el('div', 'data-row data-row--app-secrets');
      line.appendChild(el('code', 'mono', row.name));
      line.appendChild(el('code', 'mono text-secondary', row.usedBy.join(', ') || '（沒有引用）'));
      line.appendChild(el('span', 'text-secondary', formatDateTime(row.updatedAt)));
      const actions = el('div', 'data-row-actions');
      const remove = el('button', 'btn-danger btn-sm', '刪除');
      remove.type = 'button';
      remove.dataset.secDelete = row.name;
      actions.appendChild(remove);
      line.appendChild(actions);
      list.appendChild(line);
    }
  };

  const load = async () => {
    try {
      rows = await listAppSecrets(appName);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showError(error);
    }
    render();
  };

  const onSubmit = async (event) => {
    event.preventDefault();
    errorSlot.hidden = true;
    try {
      await putAppSecret(appName, nameInput.value.trim(), valueInput.value);
      nameInput.value = '';
      await load();
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showError(error, '平台沒設 ZENTRA_APPS_SECRET_KEY 時不能存機密 —— 它不會退而存成明文。');
    } finally {
      valueInput.value = '';
    }
  };

  const onClick = async (event) => {
    const button = event.target.closest('[data-sec-delete]');
    if (!button) return;
    errorSlot.hidden = true;
    button.disabled = true;
    try {
      await deleteAppSecret(appName, button.dataset.secDelete);
      await load();
    } catch (error) {
      button.disabled = false;
      if (!(error instanceof ApiError)) throw error;
      const users = viewAppSecretUsers(error);
      showError(error, users.length
        ? '先在「設定」的 secrets 拿掉 ' + users.join(', ') + '，再回來刪。' : undefined);
    }
  };

  form.addEventListener('submit', onSubmit);
  list.addEventListener('click', onClick);
  load();

  return {
    refresh: load,
    destroy() {
      form.removeEventListener('submit', onSubmit);
      list.removeEventListener('click', onClick);
      valueInput.value = '';
      root.replaceChildren();
    },
  };
}
