import { mount as mountList } from '../components/application-list.js';
import { mount as mountDeleteRequests } from '../components/app-delete-requests-card.js';
import { onLeave } from '../components/app-common.js';
import { mount as mountRegistries } from '../components/registries-card.js';
import { mount as mountShell } from '../shell.js';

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

function main() {
  const app = document.getElementById('app');
  const shell = mountShell(document.body, { breadcrumb: [{ text: 'Applications' }] });
  app.innerHTML = PAGE;
  let list = mountList(app.querySelector('[data-list]'));
  const requests = mountDeleteRequests(app.querySelector('[data-delete-requests]'), {
    // 同意之後清單上那個 app 變成「刪除中」：重掛一次清單。
    onDecided: (approved) => {
      if (!approved) return;
      list.destroy();
      list = mountList(app.querySelector('[data-list]'));
    },
  });
  const registries = mountRegistries(app.querySelector('[data-registries]'));
  onLeave(() => {
    requests.destroy();
    list.destroy();
    registries.destroy();
    shell.destroy();
  });
}

main();
