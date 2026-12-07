// app-settings-card.js —— Application 的設定（spec）與刪除（specs/application.md §spec）。
//
// spec 直接用 JSON 編：欄位不多，而且和 CI / API 送的是同一份，看得到就學得會。
// 存檔改的是**下一次部署**用的設定，不會自己重新部署。

import { ApiError, deleteApplication, updateApplication } from '../api.js';
import { createErrorBox, el } from '../dom.js';

const FRAME = `
  <section class="card">
    <div class="card-header"><h2 class="card-title">設定</h2></div>
    <p class="field-hint">
      改的是<strong>下一次部署</strong>用的設定，存檔不會自己重新部署（存完到上面再部署一次）。
      欄位說明見 specs/application.md：服務：port、health_path、mcp_path（MCP）、replicas、expose、callers（同專案誰可以呼叫它）；排程工作：job（schedule、timezone、concurrency、timeout_seconds、retries）；背景工作：replicas、rollout（start_first / stop_first）；共用：resources、env、secrets、egress、volume（硬碟，掛在 /data：{"size": "5Gi"}；加上後不能拿掉、replicas 只能 1）。
    </p>
    <form class="dialog-form" data-set-form novalidate>
      <div class="field">
        <label for="set-desc">說明</label>
        <input type="text" id="set-desc" autocomplete="off">
      </div>
      <div class="field">
        <label for="set-spec">spec（JSON）</label>
        <textarea id="set-spec" class="app-spec-editor" spellcheck="false"></textarea>
      </div>
      <div data-set-error hidden></div>
      <p class="text-secondary" data-set-saved aria-live="polite"></p>
      <div class="form-actions">
        <button type="submit" class="btn-secondary" data-set-submit>儲存設定</button>
      </div>
    </form>
  </section>
  <section class="card">
    <div class="card-header"><h2 class="card-title">刪除</h2></div>
    <p class="field-hint">收掉 k3s 上的一切（網址、容器、機密），連同版本與部署紀錄一起刪掉。不能復原。</p>
    <div data-del-error hidden></div>
    <div class="form-actions">
      <button type="button" class="btn-danger" data-del>刪除這個 Application</button>
    </div>
  </section>
`;

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const appName = props.appName;
  const form = root.querySelector('[data-set-form]');
  const desc = root.querySelector('#set-desc');
  const spec = root.querySelector('#set-spec');
  const errorSlot = root.querySelector('[data-set-error]');
  const saved = root.querySelector('[data-set-saved]');
  const delButton = root.querySelector('[data-del]');
  const delError = root.querySelector('[data-del-error]');

  const fill = (app) => {
    desc.value = app.description || '';
    spec.value = JSON.stringify(app.spec, null, 2);
  };
  if (props.app) fill(props.app);

  const onSubmit = async (event) => {
    event.preventDefault();
    errorSlot.hidden = true;
    saved.textContent = '';
    let parsed;
    try {
      parsed = JSON.parse(spec.value);
    } catch (cause) {
      spec.setAttribute('aria-invalid', 'true');
      errorSlot.replaceChildren(el('p', 'field-error', '不是合法的 JSON：' + cause.message));
      errorSlot.hidden = false;
      return;
    }
    spec.removeAttribute('aria-invalid');
    try {
      const app = await updateApplication(appName, { description: desc.value.trim() || null, spec: parsed });
      fill(app);
      saved.textContent = '已儲存。下一次部署起生效。';
      if (typeof props.onSaved === 'function') props.onSaved(app);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      errorSlot.replaceChildren(createErrorBox(error));
      errorSlot.hidden = false;
    }
  };

  const onDelete = async () => {
    // eslint-disable-next-line no-alert
    if (!window.confirm('刪除 ' + appName + '？網址會立刻失效，不能復原。')) return;
    delButton.disabled = true;
    delError.hidden = true;
    try {
      await deleteApplication(appName);
      location.assign('/console/applications');
    } catch (error) {
      delButton.disabled = false;
      if (!(error instanceof ApiError)) throw error;
      delError.replaceChildren(createErrorBox(error));
      delError.hidden = false;
    }
  };

  form.addEventListener('submit', onSubmit);
  delButton.addEventListener('click', onDelete);

  return {
    update(next = {}) {
      // 使用者正在編輯時不要蓋掉他打的字。
      if (next.app && document.activeElement !== spec && document.activeElement !== desc) fill(next.app);
    },
    destroy() {
      form.removeEventListener('submit', onSubmit);
      delButton.removeEventListener('click', onDelete);
      root.replaceChildren();
    },
  };
}
