import { mount as mountList } from '../components/application-list.js';
import { onLeave } from '../components/app-common.js';
import { mount as mountRegistries } from '../components/registries-card.js';
import { mount as mountShell } from '../shell.js';

const PAGE = `
  <div class="page">
    <div class="page-header">
      <div class="page-title-group">
        <h1>Applications</h1>
        <p class="page-subtitle">自己開 port 的服務（API、MCP server、Agent）。給一個 image，平台部署到 k3s 並給一個網址；新版本通過健康檢查才換上，壞掉就留在舊版。</p>
      </div>
    </div>
    <div data-list></div>
    <div data-registries></div>
  </div>
`;

function main() {
  const app = document.getElementById('app');
  const shell = mountShell(document.body, { breadcrumb: [{ text: 'Applications' }] });
  app.innerHTML = PAGE;
  const list = mountList(app.querySelector('[data-list]'));
  const registries = mountRegistries(app.querySelector('[data-registries]'));
  onLeave(() => {
    list.destroy();
    registries.destroy();
    shell.destroy();
  });
}

main();
