// Application 詳細頁：/console/applications/{name}（specs/application.md）。
// 名稱從網址讀（沒有前端路由器）。

import { ApiError, clientError, getApplication, isAdminViewer, isJobApp, isWorkerApp } from '../api.js';
import { onLeave } from '../components/app-common.js';
import { mount as mountDeleteRequests } from '../components/app-delete-requests-card.js';
import { mount as mountDeploy } from '../components/app-deploy-card.js';
import { mount as mountMetrics } from '../components/app-metrics-card.js';
import { mount as mountRuns } from '../components/app-runs-card.js';
import { mount as mountRuntime } from '../components/app-runtime-card.js';
import { mount as mountSecrets } from '../components/app-secrets-card.js';
import { mount as mountSettings } from '../components/app-settings-card.js';
import { createErrorBox, el, formatBytes, formatDateTime } from '../dom.js';
import { mount as mountShell } from '../shell.js';

const PAGE = `
  <div class="page">
    <div class="page-header">
      <div class="page-title-group">
        <h1 data-name></h1>
        <p class="page-subtitle" data-desc></p>
      </div>
    </div>
    <div data-error hidden></div>
    <section class="card" data-overview hidden>
      <div class="meta-grid">
        <div class="meta-item"><span class="meta-label" data-endpoint-label>網址</span><span class="meta-value" data-endpoint></span></div>
        <div class="meta-item"><span class="meta-label">線上版本</span><span class="meta-value mono" data-live></span></div>
        <div class="meta-item"><span class="meta-label">類型</span><span class="meta-value" data-type></span></div>
        <div class="meta-item" data-volume-item hidden>
          <span class="meta-label">硬碟</span>
          <span class="meta-value"><span data-volume></span><span class="field-error" data-volume-over hidden></span><span class="text-xs text-secondary" data-volume-note></span></span>
        </div>
        <div class="meta-item" data-internal-item hidden>
          <span class="meta-label">專案內網址</span>
          <span class="meta-value"><code class="mono text-break" data-internal></code><span class="text-xs text-secondary" data-callers></span></span>
        </div>
      </div>
    </section>
    <div data-delete-request></div>
    <div data-deploy></div>
    <div data-runs></div>
    <div data-runtime></div>
    <div data-metrics></div>
    <div data-secrets></div>
    <div data-settings></div>
  </div>
`;

function nameFromPath() {
  const match = location.pathname.match(/^\/console\/applications\/([^/]+)\/?$/);
  return match ? decodeURIComponent(match[1]) : '';
}

async function main() {
  const appRoot = document.getElementById('app');
  const name = nameFromPath();
  const shell = mountShell(document.body, {
    breadcrumb: [{ text: 'Applications', href: '/console/applications' }, { text: name || '—' }],
  });
  appRoot.innerHTML = PAGE;
  const q = (selector) => appRoot.querySelector(selector);
  q('[data-name]').textContent = name;
  const parts = [];
  onLeave(() => {
    for (const part of parts) part.destroy();
    shell.destroy();
  });

  const fail = (error) => {
    q('[data-error]').replaceChildren(createErrorBox(error));
    q('[data-error]').hidden = false;
  };
  if (!name) {
    fail(clientError('NOT_FOUND', '網址裡沒有 Application 名稱'));
    return;
  }

  const renderOverview = (app) => {
    q('[data-desc]').textContent = app.deleting ? '刪除中…' : (app.description || '');
    const endpoint = q('[data-endpoint]');
    endpoint.replaceChildren();
    if (app.schedule) {
      // 排程工作沒有網址，這一格放排程。
      q('[data-endpoint-label]').textContent = '排程';
      const s = app.schedule;
      endpoint.textContent = !s.schedule ? '沒有排程（只能手動觸發）'
        : s.schedule + '（' + s.timezone + '）' + (s.paused ? '，已暫停'
          : s.nextRunAt ? '，下一次 ' + formatDateTime(s.nextRunAt) : '');
    } else if (isWorkerApp(app.type)) {
      endpoint.textContent = '沒有網址（背景工作）。換版方式：'
        + (app.spec.rollout === 'stop_first' ? '先停舊的、再起新的' : '先起新的、再停舊的');
    } else if (app.endpoint) {
      const link = el('a', 'mono text-break', app.endpoint);
      link.href = app.endpoint;
      link.target = '_blank';
      link.rel = 'noopener';
      endpoint.appendChild(link);
    } else {
      endpoint.textContent = app.spec.expose === 'none' ? '沒有對外網址（expose = none）' : '上線後才有';
    }
    q('[data-live]').textContent = app.liveRevision ? 'v' + app.liveRevision.number : '還沒上線';
    q('[data-type]').textContent = app.type;
    // 專案內互連：看線上版本的 spec.callers（改了 spec 要部署才生效）。
    q('[data-internal-item]').hidden = !app.internalUrl;
    if (app.internalUrl) {
      q('[data-internal]').textContent = app.internalUrl;
      const callers = app.liveRevision && Array.isArray(app.liveRevision.spec.callers) ? app.liveRevision.spec.callers : [];
      q('[data-callers]').textContent = callers.includes('*') ? '　整個專案都可以呼叫'
        : callers.length > 0 ? '　只有 ' + callers.join('、') + ' 可以呼叫'
          : '　沒有開放給其他 app（spec.callers）';
    }
    // 硬碟（specs/application.md〈硬碟〉）：大小是記帳用的，寫超過不會被擋，所以超過要標出來。
    const volume = app.volume;
    q('[data-volume-item]').hidden = !volume;
    if (volume) {
      q('[data-volume]').textContent = volume.size + '，掛在 ' + volume.mountPath;
      q('[data-volume-over]').hidden = !volume.over;
      q('[data-volume-over]').textContent = volume.over ? '　已超過大小：請刪資料或加大' : '';
      q('[data-volume-note]').textContent = volume.usedBytes === null
        ? '　用量還沒量到（每 5 分鐘量一次）'
        : '　用了 ' + formatBytes(volume.usedBytes) + '（' + formatDateTime(volume.measuredAt) + ' 量的）';
    }
    q('[data-overview]').hidden = false;
  };

  let app;
  try {
    app = await getApplication(name);
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    fail(error);
    return;
  }
  renderOverview(app);

  const job = isJobApp(app.type);
  let deploy;
  let runs = null;
  let runtime;
  let secrets;
  let settings;
  const refresh = async () => {
    try {
      app = await getApplication(name);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      return;
    }
    renderOverview(app);
    deploy.update({ liveRevision: app.liveRevision ? app.liveRevision.number : null });
    if (runs) runs.update({ schedule: app.schedule, liveRevision: app.liveRevision ? app.liveRevision.number : null });
    settings.update({ app });
    // 上線成功後 spec 會換成那一版的，「用在」跟著變。
    secrets.refresh();
    runtime.refresh();
  };

  deploy = mountDeploy(q('[data-deploy]'), {
    appName: name,
    liveRevision: app.liveRevision ? app.liveRevision.number : null,
    onSettled: refresh,
    isJob: job,
    isWorker: isWorkerApp(app.type),
  });
  if (job) {
    runs = mountRuns(q('[data-runs]'), {
      appName: name,
      schedule: app.schedule,
      liveRevision: app.liveRevision ? app.liveRevision.number : null,
      onScheduleChanged: (next) => { app = next; renderOverview(app); },
    });
  }
  runtime = mountRuntime(q('[data-runtime]'), { appName: name, logsOnly: job });
  // 排程工作沒有常駐的副本，用量看執行紀錄（OOMKilled 等）。
  const metrics = job ? null : mountMetrics(q('[data-metrics]'), { appName: name });
  secrets = mountSecrets(q('[data-secrets]'), { appName: name });
  settings = mountSettings(q('[data-settings]'), {
    appName: name,
    app,
    onSaved: (next) => { app = next; secrets.refresh(); },
  });
  // AI 申請刪除這個 Application 時才出現。同意了就回清單（這頁的東西正在被收掉）。
  const deleteRequest = !(await isAdminViewer()) ? null : mountDeleteRequests(q('[data-delete-request]'), {
    appName: name,
    onDecided: (approved) => { if (approved) location.assign('/console/applications'); },
  });
  parts.push(deploy, runtime, secrets, settings);
  if (deleteRequest) parts.push(deleteRequest);
  if (metrics) parts.push(metrics);
  if (runs) parts.push(runs);
}

main();
