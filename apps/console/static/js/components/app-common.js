// app-common.js —— Application 頁面共用的小零件（specs/application.md）。
// 不含契約欄位名：拿的都是 api.js 正規化過的 view model。

import { DEPLOYMENT_STATUS } from '../api.js';
import { el } from '../dom.js';

export const DEPLOYMENT_LABEL = Object.freeze({
  [DEPLOYMENT_STATUS.PENDING]: '排隊中',
  [DEPLOYMENT_STATUS.IN_PROGRESS]: '部署中',
  [DEPLOYMENT_STATUS.SUCCEEDED]: '已上線',
  [DEPLOYMENT_STATUS.FAILED]: '失敗',
  [DEPLOYMENT_STATUS.SUPERSEDED]: '被較新的取代',
});

/** 失敗發生在哪一步，用白話講。 */
export const STAGE_LABEL = Object.freeze({
  CONFIG: '平台設定（k3s、鑰匙、機密）',
  IMAGE: 'image 和節點架構不符',
  APPLY: 'k3s 拒絕了設定',
  ROLLOUT: '新版本沒能啟動或沒通過健康檢查',
});

export function statusNode(status) {
  const node = el('span', 'status');
  node.appendChild(el('span', 'status-dot status-dot--' + status));
  node.appendChild(el('span', 'status-label', DEPLOYMENT_LABEL[status] || status));
  return node;
}

/** `host/repo@sha256:abcdef…` → `host/repo@sha256:abcdef123456`（畫面上看得出是哪個就好，完整值放 title）。 */
export function shortImage(imageRef) {
  const value = String(imageRef || '');
  const at = value.indexOf('@sha256:');
  return at === -1 ? value : value.slice(0, at + 8 + 12);
}

export function imageNode(imageRef) {
  const node = el('code', 'mono text-break', shortImage(imageRef));
  node.title = String(imageRef || '');
  return node;
}

/** 失敗部署的說明：哪一步、訊息、每個 Pod 的線索與 log 尾巴。 */
export function failureNode(error) {
  const box = el('div', 'error-box');
  const head = el('div', 'inline-row');
  head.appendChild(el('span', 'error-code', error.code));
  if (error.stage) head.appendChild(el('span', 'error-hint', STAGE_LABEL[error.stage] || error.stage));
  box.appendChild(head);
  box.appendChild(el('p', 'error-message', error.message));
  for (const pod of error.pods || []) {
    const parts = [pod.pod, pod.phase];
    if (pod.waiting) parts.push(pod.waiting);
    if (pod.restarts) parts.push('重啟 ' + pod.restarts + ' 次');
    if (pod.lastExit) parts.push('上次結束 ' + (pod.lastExit.reason || '') + ' (' + pod.lastExit.code + ')');
    box.appendChild(el('p', 'error-hint mono', parts.filter(Boolean).join(' · ')));
    if (pod.logTail) box.appendChild(el('pre', 'code app-log', pod.logTail));
  }
  return box;
}

export function onLeave(destroy) {
  window.addEventListener('beforeunload', destroy, { once: true });
  window.addEventListener('pagehide', destroy, { once: true });
}
