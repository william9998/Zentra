// application-list.js —— Application 清單與建立表單（specs/application.md）。
//
// 建立只登記名稱與基本設定，不會部署：部署在詳細頁（或 CI）帶 image 才發生。
// 專案（specs/application.md〈Project〉）：只有一個專案（default）時不顯示篩選與選擇，畫面和以前一樣。
// 專案清單只有 admin 讀得到；讀不到就當作只有 default。
// 所有使用者字串一律 textContent。

import {
  ApiError, createApplication, isAdminViewer, isJobApp, isWorkerApp, listApplications, listProjects,
} from '../api.js';
import { createErrorBox, el } from '../dom.js';
import { statusNode } from './app-common.js';

const FRAME = `
  <section class="card">
    <div class="card-header">
      <h2 class="card-title">所有 Application</h2>
      <div class="field field--inline" data-project-filter-field hidden>
        <label for="app-project-filter">專案</label>
        <select id="app-project-filter"><option value="">全部專案</option></select>
      </div>
    </div>
    <div data-app-error hidden></div>
    <div class="data-list" data-app-list></div>
  </section>
  <section class="card" data-app-create hidden>
    <div class="card-header"><h2 class="card-title">建立 Application</h2></div>
    <p class="field-hint">先建立、再部署。建立後到詳細頁貼上 image（或讓 CI 呼叫部署 API）才會真的上線。</p>
    <form class="dialog-form" data-app-form novalidate>
      <div class="form-grid">
        <div class="field" data-project-field hidden>
          <label for="app-project">專案</label>
          <select id="app-project" aria-describedby="app-project-hint"></select>
          <p class="field-hint" id="app-project-hint">算進這個專案的上限。建立後不能換專案。</p>
        </div>
        <div class="field">
          <label for="app-name">名稱</label>
          <input type="text" id="app-name" autocomplete="off" spellcheck="false" placeholder="hello-api"
                 aria-describedby="app-name-hint">
          <p class="field-hint" id="app-name-hint">小寫英數與 -，最長 30。會變成網址的一部分，建立後不能改。</p>
        </div>
        <div class="field">
          <label for="app-type">類型</label>
          <select id="app-type">
            <option value="api">API</option>
            <option value="mcp">MCP</option>
            <option value="agent">Agent</option>
            <option value="cronjob">CronJob（排程或手動執行，跑完就結束）</option>
            <option value="worker">Worker（背景工作，一直跑、沒有網址）</option>
          </select>
        </div>
        <div class="field" data-job-field hidden>
          <label for="app-schedule">排程<span class="field-optional">選填</span></label>
          <input type="text" id="app-schedule" autocomplete="off" spellcheck="false" placeholder="0 2 * * *"
                 aria-describedby="app-schedule-hint">
          <p class="field-hint" id="app-schedule-hint">
            cron 寫法：分 時 日 月 星期，例 <code class="mono">0 2 * * *</code> = 每天 02:00。留空 = 只能手動觸發。
          </p>
        </div>
        <div class="field" data-job-field hidden>
          <label for="app-timezone">時區</label>
          <input type="text" id="app-timezone" autocomplete="off" spellcheck="false" value="UTC"
                 aria-describedby="app-timezone-hint">
          <p class="field-hint" id="app-timezone-hint">排程照這個時區算，例 UTC、Asia/Taipei。</p>
        </div>
        <div class="field" data-worker-field hidden>
          <label for="app-rollout">換版方式</label>
          <select id="app-rollout" aria-describedby="app-rollout-hint">
            <option value="start_first">先起新的、再停舊的（不中斷）</option>
            <option value="stop_first">先停舊的、再起新的（同時只有一份）</option>
          </select>
          <p class="field-hint" id="app-rollout-hint">
            先起新的：換版時有幾秒新舊兩版一起跑，一般佇列程式沒問題。聊天機器人這類同時兩份會互搶訊息的，選先停舊的（中間會停幾秒）。
            新版連續跑 10 秒沒當掉才算成功。
          </p>
        </div>
        <div class="field" data-service-field>
          <label for="app-port">容器聽的 port</label>
          <input type="text" id="app-port" inputmode="numeric" value="8080" aria-describedby="app-port-hint">
          <p class="field-hint" id="app-port-hint">1024–65535。程式要聽 0.0.0.0。</p>
        </div>
        <div class="field" data-service-field>
          <label for="app-health">健康檢查路徑<span class="field-optional">選填</span></label>
          <input type="text" id="app-health" autocomplete="off" spellcheck="false" placeholder="/healthz"
                 aria-describedby="app-health-hint">
          <p class="field-hint" id="app-health-hint">回 2xx 就算準備好。不填就只看 port 有沒有在聽。</p>
        </div>
        <div class="field" data-mcp-field hidden>
          <label for="app-mcp-path">MCP 路徑<span class="field-optional">選填</span></label>
          <input type="text" id="app-mcp-path" autocomplete="off" spellcheck="false" placeholder="/mcp"
                 aria-describedby="app-mcp-path-hint">
          <p class="field-hint" id="app-mcp-path-hint">
            Streamable HTTP 的路徑，不填 = /mcp。每次部署平台會實際打 initialize 和 tools/list，過了新版才接流量。
          </p>
        </div>
      </div>
      <div class="field">
        <label for="app-desc">說明<span class="field-optional">選填</span></label>
        <input type="text" id="app-desc" autocomplete="off">
      </div>
      <div data-app-form-error hidden></div>
      <div class="form-actions">
        <button type="submit" class="btn-primary" data-app-submit>建立</button>
      </div>
    </form>
  </section>
`;

export function mount(root) {
  root.innerHTML = FRAME;
  const list = root.querySelector('[data-app-list]');
  const listError = root.querySelector('[data-app-error]');
  const form = root.querySelector('[data-app-form]');
  const formError = root.querySelector('[data-app-form-error]');
  const submit = root.querySelector('[data-app-submit]');
  const nameInput = root.querySelector('#app-name');
  const filterField = root.querySelector('[data-project-filter-field]');
  const filterSelect = root.querySelector('#app-project-filter');
  const projectField = root.querySelector('[data-project-field]');
  const projectSelect = root.querySelector('#app-project');
  let loaded = false;
  let rows = [];
  let projects = [];

  const render = () => {
    list.replaceChildren();
    if (!loaded) {
      const skeleton = el('div', 'data-row');
      skeleton.appendChild(el('span', 'skeleton skeleton-line skeleton-line--half'));
      list.appendChild(skeleton);
      return;
    }
    const filter = filterSelect.value;
    const shown = filter ? rows.filter((app) => app.project === filter) : rows;
    if (shown.length === 0) {
      list.appendChild(el('p', 'empty-text', rows.length === 0 ? '還沒有 Application。用下面的表單建立第一個。'
        : '這個專案還沒有 Application。'));
      return;
    }
    const header = el('div', 'data-row data-row--header data-row--apps');
    for (const text of ['名稱', '最近一次部署', '線上版本', '網址 / 排程']) header.appendChild(el('span', null, text));
    list.appendChild(header);
    const many = projects.length > 1;
    for (const app of shown) {
      const row = el('div', 'data-row data-row--apps');
      const name = el('div', 'list-identity');
      const link = el('a', 'list-title', app.name);
      link.href = '/console/applications/' + encodeURIComponent(app.name);
      name.appendChild(link);
      const kind = app.deleting ? '刪除中…' : app.type;
      name.appendChild(el('span', 'text-secondary text-xs', many ? kind + ' · ' + app.project : kind));
      row.appendChild(name);
      row.appendChild(app.latestDeployment ? statusNode(app.latestDeployment.status)
        : el('span', 'text-secondary', '還沒部署'));
      row.appendChild(el('span', 'mono', app.liveRevision ? 'v' + app.liveRevision.number : '—'));
      if (app.schedule) {
        const text = !app.schedule.schedule ? '只能手動觸發'
          : app.schedule.schedule + '（' + app.schedule.timezone + '）' + (app.schedule.paused ? ' 已暫停' : '');
        row.appendChild(el('span', 'mono text-secondary', text));
      } else if (isWorkerApp(app.type)) {
        row.appendChild(el('span', 'text-secondary', '背景執行，沒有網址'));
      } else if (app.endpoint) {
        const url = el('a', 'mono text-break', app.endpoint);
        url.href = app.endpoint;
        url.target = '_blank';
        url.rel = 'noopener';
        row.appendChild(url);
      } else {
        row.appendChild(el('span', 'text-secondary', '—'));
      }
      list.appendChild(row);
    }
  };

  const fillProjects = () => {
    const many = projects.length > 1;
    filterField.hidden = !many;
    projectField.hidden = !many;
    const keep = filterSelect.value;
    filterSelect.replaceChildren(new Option('全部專案', ''));
    projectSelect.replaceChildren();
    for (const project of projects) {
      filterSelect.appendChild(new Option(project.name, project.name));
      projectSelect.appendChild(new Option(project.name, project.name));
    }
    if (projects.some((project) => project.name === keep)) filterSelect.value = keep;
  };

  const load = async () => {
    try {
      // 一般使用者：不能建立 Application、拿不到專案清單（專案從看得到的 Application 湊出來）。
      const admin = await isAdminViewer();
      root.querySelector('[data-app-create]').hidden = !admin;
      const [apps, found] = await Promise.all([
        listApplications(),
        admin ? listProjects().catch((error) => {
          if (error instanceof ApiError) return [];
          throw error;
        }) : Promise.resolve(null),
      ]);
      rows = apps;
      projects = found || [...new Set(apps.map((item) => item.project).filter(Boolean))].sort()
        .map((name) => ({ name }));
      fillProjects();
      listError.hidden = true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      listError.replaceChildren(createErrorBox(error));
      listError.hidden = false;
    }
    loaded = true;
    render();
  };

  const onSubmit = async (event) => {
    event.preventDefault();
    formError.hidden = true;
    const port = Number(root.querySelector('#app-port').value.trim() || '8080');
    submit.disabled = true;
    submit.textContent = '建立中…';
    try {
      const app = await createApplication({
        name: nameInput.value.trim(),
        type: root.querySelector('#app-type').value,
        description: root.querySelector('#app-desc').value.trim(),
        port,
        healthPath: root.querySelector('#app-health').value.trim(),
        mcpPath: root.querySelector('#app-mcp-path').value.trim(),
        schedule: root.querySelector('#app-schedule').value.trim(),
        timezone: root.querySelector('#app-timezone').value.trim(),
        rollout: root.querySelector('#app-rollout').value,
        project: projectField.hidden ? '' : projectSelect.value,
      });
      location.assign('/console/applications/' + encodeURIComponent(app.name));
    } catch (error) {
      submit.disabled = false;
      submit.textContent = '建立';
      if (!(error instanceof ApiError)) throw error;
      formError.replaceChildren(createErrorBox(error));
      formError.hidden = false;
    }
  };

  const typeSelect = root.querySelector('#app-type');
  const mcpField = root.querySelector('[data-mcp-field]');
  const onType = () => {
    const job = isJobApp(typeSelect.value);
    const worker = isWorkerApp(typeSelect.value);
    mcpField.hidden = typeSelect.value !== 'mcp';
    for (const field of root.querySelectorAll('[data-job-field]')) field.hidden = !job;
    for (const field of root.querySelectorAll('[data-worker-field]')) field.hidden = !worker;
    for (const field of root.querySelectorAll('[data-service-field]')) field.hidden = job || worker;
  };
  const onFilter = () => render();
  typeSelect.addEventListener('change', onType);
  filterSelect.addEventListener('change', onFilter);
  form.addEventListener('submit', onSubmit);
  render();
  load();

  return {
    destroy() {
      form.removeEventListener('submit', onSubmit);
      typeSelect.removeEventListener('change', onType);
      filterSelect.removeEventListener('change', onFilter);
      root.replaceChildren();
    },
  };
}
