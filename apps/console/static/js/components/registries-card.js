// registries-card.js —— 私有 registry 的唯讀憑證（specs/application.md §私有 registry）。
// 密碼只寫不讀：清單只有主機、帳號、尾四碼。

import { ApiError, createRegistry, deleteRegistry, listRegistries } from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const FRAME = `
  <section class="card">
    <div class="card-header"><h2 class="card-title">私有 registry</h2></div>
    <p class="field-hint">
      image 放在私有的地方（例 GHCR 的 private package）才需要。一個主機存一組<strong>唯讀</strong>帳密，
      部署時依 image 的主機自動套用。公開 image 和平台內建的 registry 不用設。
    </p>
    <div data-reg-error hidden></div>
    <div class="data-list" data-reg-list></div>
    <form class="keys-form" data-reg-form novalidate>
      <div class="form-grid">
        <div class="field">
          <label for="reg-host">主機</label>
          <input type="text" id="reg-host" autocomplete="off" spellcheck="false" placeholder="ghcr.io">
        </div>
        <div class="field">
          <label for="reg-user">帳號</label>
          <input type="text" id="reg-user" autocomplete="off" spellcheck="false">
        </div>
      </div>
      <div class="field">
        <label for="reg-pass">密碼或 token</label>
        <input type="password" id="reg-pass" autocomplete="new-password" aria-describedby="reg-pass-hint">
        <p class="field-hint" id="reg-pass-hint">GHCR：只勾 read:packages 的 token。存進去就讀不回來。</p>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-secondary" data-reg-submit>儲存</button>
      </div>
    </form>
  </section>
`;

export function mount(root) {
  root.innerHTML = FRAME;
  const list = root.querySelector('[data-reg-list]');
  const errorSlot = root.querySelector('[data-reg-error]');
  const form = root.querySelector('[data-reg-form]');
  const pass = root.querySelector('#reg-pass');
  let rows = [];

  const showError = (error) => {
    errorSlot.replaceChildren(createErrorBox(error));
    errorSlot.hidden = false;
  };

  const render = () => {
    list.replaceChildren();
    if (rows.length === 0) {
      list.appendChild(el('p', 'empty-text', '沒有存任何 registry 憑證。'));
      return;
    }
    for (const row of rows) {
      const line = el('div', 'data-row data-row--registries');
      line.appendChild(el('code', 'mono', row.host));
      line.appendChild(el('span', null, row.username));
      line.appendChild(el('code', 'mono', '…' + (row.lastFour || '')));
      const actions = el('div', 'data-row-actions');
      const remove = el('button', 'btn-danger btn-sm', '刪除');
      remove.type = 'button';
      remove.dataset.regDelete = row.registryId;
      remove.title = '更新於 ' + formatDateTime(row.updatedAt);
      actions.appendChild(remove);
      line.appendChild(actions);
      list.appendChild(line);
    }
  };

  const load = async () => {
    try {
      rows = await listRegistries();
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
      await createRegistry({
        host: root.querySelector('#reg-host').value.trim(),
        username: root.querySelector('#reg-user').value.trim(),
        password: pass.value,
      });
      form.reset();
      await load();
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showError(error);
    } finally {
      pass.value = '';
    }
  };

  const onClick = async (event) => {
    const button = event.target.closest('[data-reg-delete]');
    if (!button) return;
    errorSlot.hidden = true;
    button.disabled = true;
    try {
      await deleteRegistry(button.dataset.regDelete);
      await load();
    } catch (error) {
      button.disabled = false;
      if (!(error instanceof ApiError)) throw error;
      showError(error);
    }
  };

  form.addEventListener('submit', onSubmit);
  list.addEventListener('click', onClick);
  load();

  return {
    destroy() {
      form.removeEventListener('submit', onSubmit);
      list.removeEventListener('click', onClick);
      pass.value = '';
      root.replaceChildren();
    },
  };
}
