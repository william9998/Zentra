// app-runs-card.js —— 排程工作的執行紀錄、立刻跑、重跑、暫停排程（specs/application.md〈排程工作〉）。
//
// 平台每 10 秒把 k3s 的結果同步進來；有在跑的就每 5 秒重抓一次。
// 每筆的 log（最後 64 KB）點開才抓，跑完才有；還在跑時看下面的 Log。

import {
  ApiError, getJobRun, isJobRunDone, listJobRuns, pauseSchedule, rerunJobRun, resumeSchedule, JOB_RUN_STATUS, startJobRun,
} from '../api.js';
import { createErrorBox, createTimers, el, formatDateTime, formatDuration } from '../dom.js';

const POLL_MS = 5000;

const STATUS_LABEL = Object.freeze({
  [JOB_RUN_STATUS.PENDING]: '排隊中',
  [JOB_RUN_STATUS.RUNNING]: '執行中',
  [JOB_RUN_STATUS.SUCCEEDED]: '成功',
  [JOB_RUN_STATUS.FAILED]: '失敗',
});

const TRIGGER_LABEL = Object.freeze({ SCHEDULE: '排程', MANUAL: '手動', RERUN: '重跑' });

/** 失敗原因用白話講。 */
const REASON_LABEL = Object.freeze({
  Error: '程式以非 0 結束',
  OOMKilled: '記憶體用完被停掉',
  DeadlineExceeded: '超過最長執行時間',
  BackoffLimitExceeded: '重試次數用完',
  ImagePullBackOff: '拉不到 image',
  ErrImagePull: '拉不到 image',
  CreateContainerConfigError: '容器設定有誤（機密不見了？）',
  NetworkIsolation: '確認不了網路隔離，沒有啟動',
  Disappeared: 'k3s 裡的工作不見了',
  Cancelled: '取消',
});

const FRAME = `
  <section class="card">
    <div class="card-header">
      <h2 class="card-title">執行紀錄</h2>
      <div class="inline-row">
        <button type="button" class="btn-ghost btn-sm" data-runs-pause hidden></button>
        <button type="button" class="btn-primary btn-sm" data-runs-start>立刻跑一次</button>
      </div>
    </div>
    <p class="field-hint" data-runs-hint></p>
    <div data-runs-error hidden></div>
    <div class="data-list" data-runs-list></div>
  </section>
`;

function statusNode(status) {
  const node = el('span', 'status');
  node.appendChild(el('span', 'status-dot status-dot--' + status));
  node.appendChild(el('span', 'status-label', STATUS_LABEL[status] || status));
  return node;
}

function durationText(run) {
  if (!run.startedAt) return '—';
  const end = run.finishedAt || new Date();
  return formatDuration(end - run.startedAt) + (run.finishedAt ? '' : '…');
}

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const appName = props.appName;
  const list = root.querySelector('[data-runs-list]');
  const errorSlot = root.querySelector('[data-runs-error]');
  const hint = root.querySelector('[data-runs-hint]');
  const startButton = root.querySelector('[data-runs-start]');
  const pauseButton = root.querySelector('[data-runs-pause]');
  const timers = createTimers();
  let runs = [];
  let loaded = false;
  let schedule = props.schedule || null;
  let live = props.liveRevision ?? null;
  const expanded = new Map(); // runId → 已抓到的詳細（含 log）；null = 抓取中

  const showError = (error) => {
    errorSlot.replaceChildren(createErrorBox(error));
    errorSlot.hidden = false;
  };

  const renderHeader = () => {
    startButton.disabled = live === null;
    if (live === null) {
      hint.textContent = '還沒上線：先在上面部署一個 image。部署不會自己執行，上線後照排程跑，或按「立刻跑一次」。';
    } else if (!schedule || !schedule.schedule) {
      hint.textContent = '沒有排程：只會在按「立刻跑一次」（或呼叫 API）時執行。';
    } else if (schedule.paused) {
      hint.textContent = '排程已暫停（' + schedule.schedule + '，' + schedule.timezone + '）。手動還是可以跑。';
    } else {
      hint.textContent = '排程 ' + schedule.schedule + '（' + schedule.timezone + '），下一次 '
        + (schedule.nextRunAt ? formatDateTime(schedule.nextRunAt) : '—') + '。';
    }
    const hasSchedule = Boolean(schedule && schedule.schedule);
    pauseButton.hidden = !hasSchedule || live === null;
    pauseButton.textContent = schedule && schedule.paused ? '恢復排程' : '暫停排程';
  };

  const detailNode = (run, detail) => {
    const box = el('div', run.status === JOB_RUN_STATUS.FAILED ? 'error-box' : 'detail-box');
    if (run.status === JOB_RUN_STATUS.FAILED) {
      const head = el('div', 'inline-row');
      head.appendChild(el('span', 'error-code', run.reason || 'FAILED'));
      if (REASON_LABEL[run.reason]) head.appendChild(el('span', 'error-hint', REASON_LABEL[run.reason]));
      box.appendChild(head);
      if (run.message) box.appendChild(el('p', 'error-message', run.message));
    }
    const meta = [];
    if (run.scheduledAt) meta.push('排程時間 ' + formatDateTime(run.scheduledAt));
    if (run.exitCode !== null) meta.push('結束代碼 ' + run.exitCode);
    if (run.rerunOf) meta.push('重跑自 ' + run.rerunOf.slice(-8));
    meta.push('k3s 工作 ' + run.jobName);
    box.appendChild(el('p', 'error-hint mono', meta.join(' · ')));
    if (detail === null) {
      box.appendChild(el('p', 'text-secondary', '讀取 log…'));
    } else if (!isJobRunDone(run.status)) {
      box.appendChild(el('p', 'text-secondary', '還在跑：跑完才存 log。現在的輸出看下面的「Log」。'));
    } else {
      if (detail.logTruncated) box.appendChild(el('p', 'text-secondary text-xs', '只存了最後 64 KB，前面截掉了。'));
      box.appendChild(el('pre', 'code app-log', detail.logTail || '（沒有輸出）'));
    }
    if (isJobRunDone(run.status) && live !== null) {
      const actions = el('div', 'form-actions');
      const again = el('button', 'btn-secondary btn-sm', '用線上版本重跑');
      again.type = 'button';
      again.dataset.runsRerun = run.runId;
      actions.appendChild(again);
      box.appendChild(actions);
    }
    return box;
  };

  const render = () => {
    renderHeader();
    list.replaceChildren();
    if (!loaded) return;
    if (runs.length === 0) {
      list.appendChild(el('p', 'empty-text', '還沒有執行過。'));
      return;
    }
    const header = el('div', 'data-row data-row--header data-row--runs');
    for (const text of ['結果', '觸發', '版本', '開始', '花了', '']) header.appendChild(el('span', null, text));
    list.appendChild(header);
    for (const run of runs) {
      const row = el('div', 'data-row data-row--runs');
      row.appendChild(statusNode(run.status));
      row.appendChild(el('span', null, TRIGGER_LABEL[run.trigger] || run.trigger));
      row.appendChild(el('span', 'mono', run.revision ? 'v' + run.revision : '—'));
      row.appendChild(el('span', 'text-secondary', formatDateTime(run.startedAt || run.createdAt)));
      const took = el('span', 'text-secondary', durationText(run));
      if (run.status === JOB_RUN_STATUS.FAILED && REASON_LABEL[run.reason]) took.textContent += ' · ' + REASON_LABEL[run.reason];
      row.appendChild(took);
      const actions = el('div', 'data-row-actions');
      const toggle = el('button', 'btn-ghost btn-sm', expanded.has(run.runId) ? '收起' : '詳細與 log');
      toggle.type = 'button';
      toggle.dataset.runsToggle = run.runId;
      actions.appendChild(toggle);
      row.appendChild(actions);
      list.appendChild(row);
      if (expanded.has(run.runId)) list.appendChild(detailNode(run, expanded.get(run.runId)));
    }
  };

  const loadDetail = async (runId) => {
    try {
      expanded.set(runId, await getJobRun(appName, runId));
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      expanded.delete(runId);
      showError(error);
    }
    render();
  };

  const load = async () => {
    try {
      const next = await listJobRuns(appName);
      // 剛跑完的、已經展開的：重抓一次詳細才有 log。
      for (const run of next) {
        const before = runs.find((r) => r.runId === run.runId);
        if (expanded.has(run.runId) && before && !isJobRunDone(before.status) && isJobRunDone(run.status)) {
          loadDetail(run.runId);
        }
      }
      runs = next;
      errorSlot.hidden = true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showError(error);
    }
    loaded = true;
    render();
    timers.clearAll();
    if (runs.some((run) => !isJobRunDone(run.status))) timers.after(POLL_MS, load);
  };

  const onStart = async () => {
    startButton.disabled = true;
    errorSlot.hidden = true;
    try {
      const run = await startJobRun(appName);
      runs = [run, ...runs.filter((r) => r.runId !== run.runId)];
      render();
      load();
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showError(error);
    } finally {
      renderHeader();
    }
  };

  const onPause = async () => {
    pauseButton.disabled = true;
    errorSlot.hidden = true;
    try {
      const app = schedule && schedule.paused ? await resumeSchedule(appName) : await pauseSchedule(appName);
      schedule = app.schedule;
      renderHeader();
      if (typeof props.onScheduleChanged === 'function') props.onScheduleChanged(app);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showError(error);
    } finally {
      pauseButton.disabled = false;
    }
  };

  const onListClick = async (event) => {
    const toggle = event.target.closest('[data-runs-toggle]');
    if (toggle) {
      const runId = toggle.dataset.runsToggle;
      if (expanded.has(runId)) {
        expanded.delete(runId);
        render();
      } else {
        expanded.set(runId, null);
        render();
        loadDetail(runId);
      }
      return;
    }
    const again = event.target.closest('[data-runs-rerun]');
    if (again) {
      again.disabled = true;
      errorSlot.hidden = true;
      try {
        const run = await rerunJobRun(appName, again.dataset.runsRerun);
        runs = [run, ...runs];
        render();
        load();
      } catch (error) {
        again.disabled = false;
        if (!(error instanceof ApiError)) throw error;
        showError(error);
      }
    }
  };

  startButton.addEventListener('click', onStart);
  pauseButton.addEventListener('click', onPause);
  list.addEventListener('click', onListClick);
  render();
  load();

  return {
    update(next = {}) {
      if ('schedule' in next) schedule = next.schedule;
      if ('liveRevision' in next) live = next.liveRevision;
      renderHeader();
    },
    refresh: load,
    destroy() {
      timers.clearAll();
      startButton.removeEventListener('click', onStart);
      pauseButton.removeEventListener('click', onPause);
      list.removeEventListener('click', onListClick);
      root.replaceChildren();
    },
  };
}
