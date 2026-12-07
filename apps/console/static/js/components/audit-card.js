// audit-card.js —— 操作紀錄（specs/api.md〈操作紀錄〉）：誰在什麼時候做了什麼、結果如何。
//
// 每個修改動作一筆（REST 與 MCP），被認證或權限擋下的請求也在；只看資料的不記。新的在前，留 90 天。
// actor、Application 名稱、路徑都來自 API，全部走 textContent。

import { ApiError, listAuditEvents } from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const OUTCOME_TEXT = { OK: '成功', DENIED: '被擋下', FAILED: '失敗' };
const OUTCOME_DOT = { OK: 'SUCCEEDED', DENIED: 'FAILED', FAILED: 'CANCELLED' };

const FRAME = `
  <div data-audit-root>
    <form class="filters filters--audit" data-audit-filters>
      <div class="field">
        <label for="audit-app">Application</label>
        <input type="text" id="audit-app" autocomplete="off" maxlength="64" placeholder="全部">
      </div>
      <div class="field">
        <label for="audit-actor">誰</label>
        <input type="text" id="audit-actor" autocomplete="off" maxlength="64" placeholder="例如 token:ci my-api">
      </div>
      <div class="field">
        <label for="audit-outcome">結果</label>
        <select id="audit-outcome">
          <option value="">全部</option>
          <option value="OK">成功</option>
          <option value="DENIED">被擋下</option>
          <option value="FAILED">失敗</option>
        </select>
      </div>
      <div class="field">
        <label for="audit-source">從哪裡</label>
        <select id="audit-source">
          <option value="">全部</option>
          <option value="rest">REST / Console / CLI</option>
          <option value="mcp">MCP（AI）</option>
        </select>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-secondary btn-sm">篩選</button>
      </div>
    </form>
    <div data-audit-error hidden></div>
    <div class="data-list" data-audit-list></div>
    <div class="form-actions">
      <button type="button" class="btn-ghost btn-sm" data-audit-more hidden>載入更多</button>
    </div>
  </div>
`;

export function mount(root) {
  root.innerHTML = FRAME;
  const filters = root.querySelector('[data-audit-filters]');
  const list = root.querySelector('[data-audit-list]');
  const errorSlot = root.querySelector('[data-audit-error]');
  const more = root.querySelector('[data-audit-more]');
  let cursor = null;

  const query = () => ({
    application: root.querySelector('#audit-app').value.trim(),
    actor: root.querySelector('#audit-actor').value.trim(),
    outcome: root.querySelector('#audit-outcome').value,
    source: root.querySelector('#audit-source').value,
  });

  const header = () => {
    const row = el('div', 'data-row data-row--header data-row--audit');
    ['時間', '誰', '做了什麼', 'Application', '結果'].forEach((text) => row.append(el('span', null, text)));
    return row;
  };

  const rowNode = (event) => {
    const row = el('div', 'data-row data-row--audit');
    row.dataset.auditOutcome = event.outcome;
    row.append(el('span', 'text-xs', event.createdAt ? formatDateTime(event.createdAt) : '—'));
    row.append(el('span', 'mono text-xs', event.actor));
    const what = el('span', 'mono text-xs', event.action);
    if (event.path && event.source === 'rest') what.title = event.method + ' ' + event.path;
    row.append(what);
    row.append(el('span', 'mono text-xs', event.applicationName || '—'));
    const outcome = el('span', 'status');
    outcome.append(el('span', 'status-dot status-dot--' + (OUTCOME_DOT[event.outcome] || 'CANCELLED')));
    const detail = event.errorCode ? '（' + event.errorCode + '）' : '';
    outcome.append(el('span', 'status-label', (OUTCOME_TEXT[event.outcome] || event.outcome) + detail));
    row.append(outcome);
    return row;
  };

  const load = async (append) => {
    errorSlot.hidden = true;
    try {
      const page = await listAuditEvents({ ...query(), cursor: append ? cursor : null });
      if (!append) {
        list.replaceChildren(header());
        if (page.items.length === 0) {
          const empty = el('div', 'empty');
          empty.append(el('p', 'empty-text', '沒有符合的紀錄。'));
          list.append(empty);
        }
      }
      page.items.forEach((event) => list.append(rowNode(event)));
      cursor = page.nextCursor;
      more.hidden = !cursor;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      errorSlot.replaceChildren(createErrorBox(error));
      errorSlot.hidden = false;
    }
  };

  const onSubmit = (event) => {
    event.preventDefault();
    load(false);
  };
  const onMore = () => load(true);
  filters.addEventListener('submit', onSubmit);
  more.addEventListener('click', onMore);
  load(false);

  return {
    refresh: () => load(false),
    destroy() {
      filters.removeEventListener('submit', onSubmit);
      more.removeEventListener('click', onMore);
      root.replaceChildren();
    },
  };
}
