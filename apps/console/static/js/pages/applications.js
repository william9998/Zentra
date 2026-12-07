import { mount as mountList } from '../components/application-list.js';
import { mount as mountDeleteRequests } from '../components/app-delete-requests-card.js';
import { onLeave } from '../components/app-common.js';
import { mount as mountRegistries } from '../components/registries-card.js';
import { mount as mountShell } from '../shell.js';
import { isAdminViewer } from '../api.js';

const PAGE = `
  <div class="page">
    <div class="page-header">
      <div class="page-title-group">
        <h1>Applications</h1>
        <p class="page-subtitle">自己開 port 的服務（API、MCP server、Agent）、排程工作（CronJob）與背景工作（Worker）。給一個 image，平台部署到 k3s；新版本跑穩了才換上，壞掉就留在舊版。</p>
      </div>
    </div>
    <div data-delete-requests></div>
    <div data-list></div>
    <div data-registries></div>
  </div>
`;

async function main() {
  const app = document.getElementById('app');
  const shell = mountShell(document.body, { breadcrumb: [{ text: 'Applications' }] });
  app.innerHTML = PAGE;
  let list = mountList(app.querySelector('[data-list]'));
  // 刪除申請、registry 憑證只有管理者能處理：一般使用者不顯示（也不去要）。
  const admin = await isAdminViewer();
  const requests = !admin ? null : mountDeleteRequests(app.querySelector('[data-delete-requests]'), {
    // 同意之後清單上那個 app 變成「刪除中」：重掛一次清單。
    onDecided: (approved) => {
      if (!approved) return;
      list.destroy();
      list = mountList(app.querySelector('[data-list]'));
    },
  });
  const registries = admin ? mountRegistries(app.querySelector('[data-registries]')) : null;
  onLeave(() => {
    if (requests) requests.destroy();
    list.destroy();
    if (registries) registries.destroy();
    shell.destroy();
  });
}

main();
