// app-runtime-card.js —— k3s 上現在實際的樣子與 log（specs/application.md §狀態與 log）。
//
// 這兩個查詢要請 worker 去讀 k3s（最多 15 秒），所以不自動輪詢：按「重新整理」才抓。

import { ApiError, getAppLogs, getAppStatus } from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const FRAME = `
  <section class="card" data-rt-status-card>
    <div class="card-header">
      <h2 class="card-title">執行狀況</h2>
      <button type="button" class="btn-ghost btn-sm" data-rt-status-refresh>重新整理</button>
    </div>
    <p class="text-secondary" data-rt-summary></p>
    <div data-rt-status-error hidden></div>
    <div class="data-list" data-rt-pods></div>
    <div data-rt-events></div>
  </section>
  <section class="card">
    <div class="card-header">
      <h2 class="card-title">Log</h2>
      <div class="inline-row">
        <label class="field--inline field text-xs">
          <input type="checkbox" data-rt-previous> 上一次（已經掛掉的）容器
        </label>
        <button type="button" class="btn-ghost btn-sm" data-rt-logs-refresh>讀取最後 200 行</button>
      </div>
    </div>
    <div data-rt-logs-error hidden></div>
    <div data-rt-logs><p class="empty-text">按「讀取」看每個副本最後的輸出。</p></div>
  </section>
`;

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const appName = props.appName;
  const summary = root.querySelector('[data-rt-summary]');
  const statusError = root.querySelector('[data-rt-status-error]');
  const pods = root.querySelector('[data-rt-pods]');
  const events = root.querySelector('[data-rt-events]');
  const logsError = root.querySelector('[data-rt-logs-error]');
  const logs = root.querySelector('[data-rt-logs]');
  const statusButton = root.querySelector('[data-rt-status-refresh]');
  const logsButton = root.querySelector('[data-rt-logs-refresh]');
  const previous = root.querySelector('[data-rt-previous]');

  const fail = (slot, error) => {
    slot.replaceChildren(createErrorBox(error, error.code === 'SANDBOX_ERROR'
      ? { hint: '平台要請 worker 去讀 k3s。worker 忙或 k3s 沒設定時會這樣，稍後再試。' } : {}));
    slot.hidden = false;
  };

  const renderStatus = (status) => {
    summary.textContent = status.replicas === 0
      ? 'k3s 上目前沒有在跑。'
      : '要 ' + status.replicas + ' 個副本，就緒 ' + status.readyReplicas + ' 個，已是最新版 '
        + status.updatedReplicas + ' 個。（' + formatDateTime(status.observedAt) + '）';
    pods.replaceChildren();
    if (status.pods.length > 0) {
      const header = el('div', 'data-row data-row--header data-row--pods');
      for (const text of ['副本', '版本', '狀態', '重啟', '上次結束']) header.appendChild(el('span', null, text));
      pods.appendChild(header);
    }
    for (const pod of status.pods) {
      const row = el('div', 'data-row data-row--pods');
      row.appendChild(el('code', 'mono text-break', pod.pod));
      row.appendChild(el('span', 'mono', pod.revision ? 'v' + pod.revision : '—'));
      const state = pod.ready && pod.mcpReady === false ? '等 MCP 檢查（不接流量）'
        : pod.ready ? '就緒' : (pod.waiting || pod.phase || '—');
      row.appendChild(el('span', null, state));
      row.appendChild(el('span', 'mono', String(pod.restarts)));
      row.appendChild(el('span', 'text-secondary',
        pod.lastExit ? (pod.lastExit.reason || '') + ' (' + pod.lastExit.code + ')' : '—'));
      pods.appendChild(row);
    }
    events.replaceChildren();
    if (status.events.length > 0) {
      events.appendChild(el('h3', 'fold-sub-title', '最近的警告'));
      const box = el('ul', 'sel-list');
      for (const event of status.events) {
        const item = el('li', 'text-xs');
        item.appendChild(el('span', 'text-secondary', formatDateTime(event.lastSeen) + ' '));
        item.appendChild(el('strong', null, event.reason || ''));
        item.appendChild(el('span', null, (event.count > 1 ? ' ×' + event.count : '') + ' · ' + (event.message || '')));
        box.appendChild(item);
      }
      events.appendChild(box);
    }
  };

  const loadStatus = async () => {
    statusButton.disabled = true;
    statusError.hidden = true;
    try {
      renderStatus(await getAppStatus(appName));
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      fail(statusError, error);
    } finally {
      statusButton.disabled = false;
    }
  };

  const loadLogs = async () => {
    logsButton.disabled = true;
    logsError.hidden = true;
    try {
      const items = await getAppLogs(appName, { tail: 200, previous: previous.checked });
      logs.replaceChildren();
      if (items.length === 0) logs.appendChild(el('p', 'empty-text', 'k3s 上目前沒有在跑的副本。'));
      for (const item of items) {
        logs.appendChild(el('h3', 'fold-sub-title mono',
          item.pod + (item.revision ? '  v' + item.revision : '') + (item.truncated ? '（前面截掉了）' : '')));
        if (item.error) logs.appendChild(el('p', 'error-hint', item.error));
        else logs.appendChild(el('pre', 'code app-log', item.text || '（沒有輸出）'));
      }
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      fail(logsError, error);
    } finally {
      logsButton.disabled = false;
    }
  };

  // 排程工作沒有常駐的副本，只留 Log（看還在跑的那次的輸出）。
  const logsOnly = props.logsOnly === true;
  root.querySelector('[data-rt-status-card]').hidden = logsOnly;
  if (logsOnly) logs.replaceChildren(el('p', 'empty-text', '按「讀取」看正在跑（或剛跑完、還沒收掉）的那次輸出。跑完的完整紀錄在上面的執行紀錄。'));

  statusButton.addEventListener('click', loadStatus);
  logsButton.addEventListener('click', loadLogs);
  if (!logsOnly) loadStatus();

  return {
    refresh: logsOnly ? () => {} : loadStatus,
    destroy() {
      statusButton.removeEventListener('click', loadStatus);
      logsButton.removeEventListener('click', loadLogs);
      root.replaceChildren();
    },
  };
}
