// app-deploy-card.js —— 部署、部署紀錄、版本與回滾（specs/application.md §一次部署、§回滾）。
//
// 部署是非同步的：送出後拿到一筆 PENDING，這裡每 3 秒重抓一次，直到沒有進行中的。
// 有部署結束時呼叫 props.onSettled()，讓頁首（線上版本、網址）跟著更新。

import {
  ApiError, deployApplication, isDeploymentDone, listDeployments, listRevisions, rollbackApplication,
} from '../api.js';
import { createErrorBox, createTimers, el, formatDateTime } from '../dom.js';
import { failureNode, imageNode, mcpCheckText, statusNode } from './app-common.js';

const POLL_MS = 3000;

const ACTOR_LABEL = { 'admin-token': 'CI / token', console: 'Console', anonymous: '—' };

/** `mcp:<key 名稱>` = AI 透過 MCP 做的（specs/mcp.md〈管理 Application〉）。 */
const actorLabel = (actor) => (actor && actor.startsWith('mcp:') ? 'MCP：' + actor.slice(4)
  : ACTOR_LABEL[actor] || actor);

const FRAME = `
  <section class="card">
    <div class="card-header"><h2 class="card-title">部署</h2></div>
    <form class="keys-form" data-deploy-form novalidate>
      <div class="field">
        <label for="deploy-image">image</label>
        <input type="text" id="deploy-image" autocomplete="off" spellcheck="false"
               placeholder="ghcr.io/me/app:v1 或 …@sha256:…" aria-describedby="deploy-image-hint">
        <p class="field-hint" id="deploy-image-hint">
          tag 或 digest 都可以；平台當下把 tag 換成 digest 記下來。<span data-deploy-mode-hint>新版本通過健康檢查才換上，失敗就留在原本的版本。</span>
        </p>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-primary" data-deploy-submit>部署</button>
      </div>
    </form>
    <div data-deploy-error hidden></div>
    <h3 class="fold-sub-title">最近的部署</h3>
    <div class="data-list" data-deploy-list></div>
  </section>
  <section class="card">
    <div class="card-header">
      <h2 class="card-title">版本</h2>
      <button type="button" class="btn-secondary btn-sm" data-rollback-prev>回到上一版</button>
    </div>
    <p class="field-hint">每個版本 = 一個 image digest + 當時的設定，不會再變。回到某一版就是用它再部署一次（<span data-rev-mode-hint>一樣先起來才換</span>）；機密用現在的值。</p>
    <div data-rev-error hidden></div>
    <div class="data-list" data-rev-list></div>
  </section>
`;

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const appName = props.appName;
  const timers = createTimers();
  const form = root.querySelector('[data-deploy-form]');
  const imageInput = root.querySelector('#deploy-image');
  const submit = root.querySelector('[data-deploy-submit]');
  if (props.isJob) {
    root.querySelector('[data-deploy-mode-hint]').textContent =
      '部署只是換掉下次執行要用的版本，不會現在就跑（要驗證就到下面按「立刻跑一次」）。';
    root.querySelector('[data-rev-mode-hint]').textContent = '下一次執行起用那一版，不會現在就跑';
  } else if (props.isWorker) {
    root.querySelector('[data-deploy-mode-hint]').textContent =
      '新版本連續跑 10 秒沒當掉才算成功，失敗就回到原本的版本（換版方式是「先停舊的」時，中間會停幾秒）。';
    root.querySelector('[data-rev-mode-hint]').textContent = '一樣跑穩了才算成功';
  }
  const deployError = root.querySelector('[data-deploy-error]');
  const deployList = root.querySelector('[data-deploy-list]');
  const revError = root.querySelector('[data-rev-error]');
  const revList = root.querySelector('[data-rev-list]');
  const rollbackPrev = root.querySelector('[data-rollback-prev]');

  let deployments = [];
  let revisions = [];
  let liveRevision = props.liveRevision || null;
  let pollTimer = null;
  const expanded = new Set();

  const show = (slot, error) => {
    slot.replaceChildren(createErrorBox(error));
    slot.hidden = false;
  };

  const renderDeployments = () => {
    deployList.replaceChildren();
    if (deployments.length === 0) {
      deployList.appendChild(el('p', 'empty-text', '還沒部署過。貼上 image 按「部署」。'));
      return;
    }
    const header = el('div', 'data-row data-row--header data-row--deploys');
    for (const text of ['狀態', '版本', 'image', '誰', '時間', '']) header.appendChild(el('span', null, text));
    deployList.appendChild(header);
    for (const d of deployments) {
      const row = el('div', 'data-row data-row--deploys');
      row.appendChild(statusNode(d.status));
      row.appendChild(el('span', 'mono', 'v' + d.revision));
      row.appendChild(d.requestedImage ? imageNode(d.requestedImage) : el('span', 'text-secondary', '回滾'));
      row.appendChild(el('span', 'text-secondary', actorLabel(d.actor)));
      row.appendChild(el('span', 'text-secondary', formatDateTime(d.finishedAt || d.createdAt)));
      const actions = el('div', 'data-row-actions');
      if (d.error) {
        const toggle = el('button', 'btn-ghost btn-sm', expanded.has(d.deploymentId) ? '收起' : '為什麼失敗');
        toggle.type = 'button';
        toggle.dataset.deployToggle = d.deploymentId;
        actions.appendChild(toggle);
      }
      row.appendChild(actions);
      deployList.appendChild(row);
      if (d.mcpCheck) deployList.appendChild(el('p', 'field-hint text-break', mcpCheckText(d.mcpCheck)));
      if (d.error && expanded.has(d.deploymentId)) deployList.appendChild(failureNode(d.error));
    }
  };

  const renderRevisions = () => {
    revList.replaceChildren();
    rollbackPrev.disabled = revisions.length < 2;
    if (revisions.length === 0) {
      revList.appendChild(el('p', 'empty-text', '還沒有版本。'));
      return;
    }
    const header = el('div', 'data-row data-row--header data-row--revisions');
    for (const text of ['版本', 'image', '平台', '建立時間', '']) header.appendChild(el('span', null, text));
    revList.appendChild(header);
    for (const rev of revisions) {
      const row = el('div', 'data-row data-row--revisions');
      const label = el('span', 'mono', 'v' + rev.number);
      if (rev.number === liveRevision) label.textContent += '（線上）';
      row.appendChild(label);
      row.appendChild(imageNode(rev.imageRef));
      row.appendChild(el('span', 'text-secondary text-xs', rev.platforms.join(', ') || '—'));
      row.appendChild(el('span', 'text-secondary', formatDateTime(rev.createdAt)));
      const actions = el('div', 'data-row-actions');
      if (rev.number !== liveRevision) {
        const back = el('button', 'btn-secondary btn-sm', '回到這版');
        back.type = 'button';
        back.dataset.rollbackTo = String(rev.number);
        actions.appendChild(back);
      }
      row.appendChild(actions);
      revList.appendChild(row);
    }
  };

  const schedulePoll = () => {
    if (pollTimer !== null) timers.cancel(pollTimer);
    pollTimer = null;
    if (deployments.some((d) => !isDeploymentDone(d.status))) {
      pollTimer = timers.after(POLL_MS, () => { pollTimer = null; load(); });
    }
  };

  const load = async () => {
    const wasRunning = deployments.some((d) => !isDeploymentDone(d.status));
    try {
      [deployments, revisions] = await Promise.all([listDeployments(appName), listRevisions(appName)]);
      deployError.hidden = true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      show(deployError, error);
    }
    renderDeployments();
    renderRevisions();
    const running = deployments.some((d) => !isDeploymentDone(d.status));
    if (wasRunning && !running && typeof props.onSettled === 'function') props.onSettled();
    schedulePoll();
  };

  const started = async (promise, slot) => {
    slot.hidden = true;
    try {
      await promise;
      await load();
      if (typeof props.onSettled === 'function') props.onSettled();
      return true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      show(slot, error);
      return false;
    }
  };

  const onSubmit = async (event) => {
    event.preventDefault();
    const image = imageInput.value.trim();
    if (!image) {
      imageInput.setAttribute('aria-invalid', 'true');
      imageInput.focus();
      return;
    }
    imageInput.removeAttribute('aria-invalid');
    submit.disabled = true;
    submit.textContent = '送出中…';
    if (await started(deployApplication(appName, image), deployError)) imageInput.value = '';
    submit.disabled = false;
    submit.textContent = '部署';
  };

  const onDeployClick = (event) => {
    const toggle = event.target.closest('[data-deploy-toggle]');
    if (!toggle) return;
    const id = toggle.dataset.deployToggle;
    if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
    renderDeployments();
  };

  const onRevClick = async (event) => {
    const button = event.target.closest('[data-rollback-to]');
    if (!button) return;
    button.disabled = true;
    await started(rollbackApplication(appName, Number(button.dataset.rollbackTo)), revError);
    button.disabled = false;
  };

  const onRollbackPrev = async () => {
    rollbackPrev.disabled = true;
    await started(rollbackApplication(appName, null), revError);
    rollbackPrev.disabled = revisions.length < 2;
  };

  form.addEventListener('submit', onSubmit);
  deployList.addEventListener('click', onDeployClick);
  revList.addEventListener('click', onRevClick);
  rollbackPrev.addEventListener('click', onRollbackPrev);
  load();

  return {
    update(next = {}) {
      if ('liveRevision' in next && next.liveRevision !== liveRevision) {
        liveRevision = next.liveRevision;
        renderRevisions();
      }
    },
    destroy() {
      timers.clearAll();
      form.removeEventListener('submit', onSubmit);
      deployList.removeEventListener('click', onDeployClick);
      revList.removeEventListener('click', onRevClick);
      rollbackPrev.removeEventListener('click', onRollbackPrev);
      root.replaceChildren();
    },
  };
}
