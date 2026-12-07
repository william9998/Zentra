// app-delete-requests-card.js —— AI（MCP）送來的「刪除 Application」申請，等人同意或拒絕
// （specs/mcp.md〈管理 Application〉）。
//
// AI 不能直接刪：它只能申請，這張卡片是唯一能把申請變成真的刪除的地方。
// 沒有待處理的申請時整張卡片藏起來。`props.appName` 有給就只看那一個 Application（詳細頁）。
// 申請理由是 AI 寫的字，一律 textContent。

import { ApiError, approveDeleteRequest, listDeleteRequests, rejectDeleteRequest } from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const FRAME = `
  <section class="card card--attention" data-dr-card hidden>
    <div class="card-header"><h2 class="card-title">AI 申請刪除，等你決定</h2></div>
    <p class="field-hint">
      透過 MCP 管理的 AI 不能直接刪除 Application，只能申請。按「同意刪除」才會真的刪（k3s 資源、版本、紀錄一起收掉，不能復原）；
      按「拒絕」或 24 小時沒處理，申請就作廢，Application 不受影響。
    </p>
    <div data-dr-error hidden></div>
    <div class="data-list" data-dr-list></div>
  </section>
`;

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const card = root.querySelector('[data-dr-card]');
  const list = root.querySelector('[data-dr-list]');
  const errorSlot = root.querySelector('[data-dr-error]');
  let items = [];

  const showError = (error) => {
    errorSlot.replaceChildren(createErrorBox(error));
    errorSlot.hidden = false;
  };

  const render = () => {
    list.replaceChildren();
    card.hidden = items.length === 0;
    for (const item of items) {
      const row = el('div', 'dr-row');
      const head = el('div', 'inline-row');
      if (props.appName) {
        head.appendChild(el('strong', null, '要刪除這個 Application'));
      } else {
        const link = el('a', 'list-title', item.applicationName);
        link.href = '/console/applications/' + encodeURIComponent(item.applicationName);
        head.appendChild(link);
      }
      head.appendChild(el('span', 'text-secondary text-xs',
        '由 ' + item.requestedBy + ' 在 ' + formatDateTime(item.createdAt) + ' 申請，'
        + formatDateTime(item.expiresAt) + ' 前有效'));
      row.appendChild(head);
      row.appendChild(el('p', 'dr-reason', '理由：' + (item.reason || '（沒寫）')));
      const actions = el('div', 'form-actions');
      const reject = el('button', 'btn-secondary btn-sm', '拒絕');
      reject.type = 'button';
      reject.dataset.drReject = item.requestId;
      const approve = el('button', 'btn-danger btn-sm', '同意刪除');
      approve.type = 'button';
      approve.dataset.drApprove = item.requestId;
      approve.dataset.drName = item.applicationName;
      actions.append(reject, approve);
      row.appendChild(actions);
      list.appendChild(row);
    }
  };

  const load = async () => {
    try {
      const pending = await listDeleteRequests('PENDING');
      items = props.appName ? pending.filter((item) => item.applicationName === props.appName) : pending;
      errorSlot.hidden = true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      items = [];
      showError(error);
      card.hidden = false;
      return;
    }
    render();
  };

  const onClick = async (event) => {
    const approve = event.target.closest('[data-dr-approve]');
    const reject = event.target.closest('[data-dr-reject]');
    const button = approve || reject;
    if (!button) return;
    if (approve && !window.confirm('確定刪除「' + approve.dataset.drName + '」？k3s 資源、版本與紀錄會一起收掉，不能復原。')) {
      return;
    }
    button.disabled = true;
    errorSlot.hidden = true;
    try {
      if (approve) await approveDeleteRequest(approve.dataset.drApprove);
      else await rejectDeleteRequest(reject.dataset.drReject);
    } catch (error) {
      button.disabled = false;
      if (!(error instanceof ApiError)) throw error;
      showError(error);
      await load();
      return;
    }
    if (typeof props.onDecided === 'function') props.onDecided(Boolean(approve));
    await load();
  };

  list.addEventListener('click', onClick);
  load();

  return {
    refresh: load,
    destroy() {
      list.removeEventListener('click', onClick);
      root.replaceChildren();
    },
  };
}
