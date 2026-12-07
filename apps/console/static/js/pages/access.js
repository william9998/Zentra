import { mount as mountTokens } from '../components/access-tokens-card.js';
import { mount as mountUsers } from '../components/users-card.js';
import { mount as mountProjects } from '../components/projects-card.js';
import { mount as mountAudit } from '../components/audit-card.js';
import { mount as mountShell } from '../shell.js';
import { createTimers } from '../dom.js';

const PAGE = `
  <div class="page">
    <div class="page-header">
      <div class="page-title-group">
        <h1>存取</h1>
        <p class="page-subtitle">誰能登入、專案與上限、發限定權限的 token 給 CI，並查誰在什麼時候改了什麼。</p>
      </div>
    </div>
    <section class="card">
      <div class="card-header"><h2 class="card-title">使用者</h2></div>
      <div data-users></div>
    </section>
    <section class="card">
      <div class="card-header"><h2 class="card-title">專案</h2></div>
      <div data-projects></div>
    </section>
    <section class="card">
      <div class="card-header"><h2 class="card-title">Token</h2></div>
      <div data-tokens></div>
    </section>
    <section class="card">
      <div class="card-header"><h2 class="card-title">操作紀錄</h2></div>
      <p class="field-hint">每個修改動作一筆（Console、CLI、CI、AI 透過 MCP），被擋下的請求也在；只看資料的不記。留 90 天，時間是你的當地時間。</p>
      <div data-audit></div>
    </section>
  </div>
`;

function main() {
  const app = document.getElementById('app');
  const shell = mountShell(document.body, { breadcrumb: [{ text: '存取' }] });
  app.innerHTML = PAGE;
  const timers = createTimers();
  const audit = mountAudit(app.querySelector('[data-audit]'));
  // 發 token / 撤銷也是操作，紀錄跟著刷新。
  const tokens = mountTokens(app.querySelector('[data-tokens]'), { timers, onChange: () => audit.refresh() });
  const users = mountUsers(app.querySelector('[data-users]'), { timers, onChange: () => audit.refresh() });
  // 專案變了：token 與使用者的專案選項也要跟著變。
  const projects = mountProjects(app.querySelector('[data-projects]'), {
    onChange: () => { audit.refresh(); tokens.refresh(); users.refresh(); },
  });

  const destroy = () => {
    projects.destroy();
    users.destroy();
    tokens.destroy();
    audit.destroy();
    timers.clearAll();
    shell.destroy();
  };
  window.addEventListener('beforeunload', destroy, { once: true });
  window.addEventListener('pagehide', destroy, { once: true });
  return { destroy };
}

main();
