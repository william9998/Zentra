// 登入頁：用管理者 token（ZENTRA_ADMIN_TOKEN）換 HttpOnly cookie。token 不存進瀏覽器的任何儲存空間。
import { getSession, signIn } from '../api.js';
import { createErrorBox } from '../dom.js';

const PAGE = `
  <div class="page page--reading">
    <div class="page-header">
      <div class="page-title-group">
        <h1>Zentra Console</h1>
        <p class="page-subtitle">輸入管理者 token（平台的 ZENTRA_ADMIN_TOKEN）。</p>
      </div>
    </div>
    <section class="card">
      <form class="form-grid" data-form>
        <label class="field">
          <span>管理者 token</span>
          <input type="password" name="token" autocomplete="current-password" required data-token>
        </label>
        <div data-error></div>
        <div class="form-actions">
          <button type="submit" class="btn-primary" data-submit>登入</button>
        </div>
      </form>
    </section>
  </div>
`;

/** 只接受站內路徑，避免 ?next= 被拿來導去別的網站。 */
function nextPath() {
  const next = new URLSearchParams(location.search).get('next') || '';
  return next.startsWith('/console/') && !next.startsWith('//') ? next : '/console/agents';
}

async function main() {
  const app = document.getElementById('app');
  app.innerHTML = PAGE;
  const form = app.querySelector('[data-form]');
  const input = app.querySelector('[data-token]');
  const errorSlot = app.querySelector('[data-error]');
  const submit = app.querySelector('[data-submit]');

  try {
    const session = await getSession();
    if (!session.authRequired || session.authenticated) {
      location.replace(nextPath());
      return;
    }
  } catch (_) {
    // 查不到狀態就讓使用者直接試登入。
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    errorSlot.replaceChildren();
    submit.disabled = true;
    try {
      await signIn(input.value);
      location.replace(nextPath());
    } catch (error) {
      errorSlot.appendChild(createErrorBox(error));
      submit.disabled = false;
      input.select();
    }
  });
  input.focus();
}

main();
