// 登入頁：email + 密碼（使用者）；管理者 token 是收起來的備用入口（第一次安裝、所有人都進不去時）。
// 兩種都換成 HttpOnly cookie，憑證不存進瀏覽器的任何儲存空間。
import { getSession, signIn, signInWithToken } from '../api.js';
import { createErrorBox } from '../dom.js';

const PAGE = `
  <div class="page page--reading">
    <div class="page-header">
      <div class="page-title-group">
        <h1>Zentra Console</h1>
        <p class="page-subtitle">用管理者給你的邀請設定好的 email 和密碼登入。</p>
      </div>
    </div>
    <section class="card">
      <form class="form-grid" data-form>
        <label class="field">
          <span>Email</span>
          <input type="email" name="email" autocomplete="username" required maxlength="254" data-email>
        </label>
        <label class="field">
          <span>密碼</span>
          <input type="password" name="password" autocomplete="current-password" required data-password>
        </label>
        <div data-error></div>
        <div class="form-actions">
          <button type="submit" class="btn-primary" data-submit>登入</button>
        </div>
        <p class="field-hint">忘記密碼：請管理者幫你產生一條「重設密碼」連結。</p>
      </form>
    </section>
    <details class="card login-fallback">
      <summary>用管理者 token 登入</summary>
      <p class="field-hint">第一次安裝、或所有管理者都進不去時用。token 是平台的 <code class="mono">ZENTRA_ADMIN_TOKEN</code>。
        登入後到「存取」邀請自己成為管理者，之後改用 email 登入。</p>
      <form class="form-grid" data-token-form>
        <label class="field">
          <span>管理者 token</span>
          <input type="password" name="token" autocomplete="off" required data-token>
        </label>
        <div data-token-error></div>
        <div class="form-actions">
          <button type="submit" class="btn-secondary" data-token-submit>用 token 登入</button>
        </div>
      </form>
    </details>
  </div>
`;

/** 只接受站內路徑，避免 ?next= 被拿來導去別的網站。 */
function nextPath(access) {
  const next = new URLSearchParams(location.search).get('next') || '';
  if (next.startsWith('/console/') && !next.startsWith('//') && !next.startsWith('/console/login')) return next;
  return access === 'admin' ? '/console/agents' : '/console/applications';
}

function wire(form, submit, errorSlot, focusOnError, attempt) {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    errorSlot.replaceChildren();
    submit.disabled = true;
    try {
      const session = await attempt();
      location.replace(nextPath(session.access));
    } catch (error) {
      errorSlot.appendChild(createErrorBox(error));
      submit.disabled = false;
      focusOnError.select();
    }
  });
}

async function main() {
  const app = document.getElementById('app');
  app.innerHTML = PAGE;

  try {
    const session = await getSession();
    if (!session.authRequired || session.authenticated) {
      location.replace(nextPath(session.access));
      return;
    }
  } catch (_) {
    // 查不到狀態就讓使用者直接試登入。
  }

  const email = app.querySelector('[data-email]');
  const password = app.querySelector('[data-password]');
  wire(app.querySelector('[data-form]'), app.querySelector('[data-submit]'), app.querySelector('[data-error]'),
    password, () => signIn(email.value, password.value));
  const token = app.querySelector('[data-token]');
  wire(app.querySelector('[data-token-form]'), app.querySelector('[data-token-submit]'),
    app.querySelector('[data-token-error]'), token, () => signInWithToken(token.value));
  email.focus();
}

main();
