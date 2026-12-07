// 我的帳號：我是誰、在哪些專案能做什麼、改密碼、登出。
// 用管理者 token 登入的沒有個人帳號，只顯示說明與登出。
import { changePassword, getSession, signOut } from '../api.js';
import { mount as mountShell } from '../shell.js';
import { createErrorBox, el } from '../dom.js';

const ROLE_TEXT = { read: '只能看', deploy: '可以部署' };
const MIN_PASSWORD = 10;

const PAGE = `
  <div class="page page--reading">
    <div class="page-header">
      <div class="page-title-group">
        <h1>我的帳號</h1>
        <p class="page-subtitle" data-subtitle></p>
      </div>
      <button type="button" class="btn-secondary" data-sign-out>登出</button>
    </div>
    <section class="card" data-access-card hidden>
      <div class="card-header"><h2 class="card-title">權限</h2></div>
      <div data-access></div>
    </section>
    <section class="card" data-password-card hidden>
      <div class="card-header"><h2 class="card-title">改密碼</h2></div>
      <form class="form-grid" data-form>
        <label class="field">
          <span>現在的密碼</span>
          <input type="password" autocomplete="current-password" required data-current>
        </label>
        <label class="field">
          <span>新密碼</span>
          <input type="password" autocomplete="new-password" required data-new aria-describedby="acct-new-hint">
          <span class="field-hint" id="acct-new-hint">至少 ${MIN_PASSWORD} 個字。改好之後，其他瀏覽器的登入會被登出。</span>
        </label>
        <label class="field">
          <span>再輸入一次新密碼</span>
          <input type="password" autocomplete="new-password" required data-confirm>
        </label>
        <div data-error></div>
        <div class="form-actions">
          <button type="submit" class="btn-primary" data-submit>改密碼</button>
        </div>
        <p class="visually-hidden" aria-live="polite" data-live></p>
      </form>
    </section>
  </div>
`;

function accessNode(user) {
  const box = el('div');
  if (user.isAdmin) {
    box.append(el('p', null, '平台管理者：什麼都能做（含 Agent、MCP、存取設定）。'));
    return box;
  }
  if (user.projects.length === 0) {
    box.append(el('p', 'field-hint', '你還沒有被加進任何專案。請管理者把你加進要用的專案。'));
    return box;
  }
  const list = el('ul', 'plain-list');
  user.projects.forEach((item) => {
    const li = el('li');
    li.append(el('span', 'mono', item.project), '：' + (ROLE_TEXT[item.role] || item.role));
    list.append(li);
  });
  box.append(list);
  box.append(el('p', 'field-hint', '只能看：清單、狀態、log、部署與執行紀錄。可以部署：再加上部署、回滾、手動執行、改設定。'));
  return box;
}

async function main() {
  const app = document.getElementById('app');
  const shell = mountShell(document.body, { breadcrumb: [{ text: '我的帳號' }] });
  app.innerHTML = PAGE;
  const subtitle = app.querySelector('[data-subtitle]');

  app.querySelector('[data-sign-out]').addEventListener('click', async () => {
    try { await signOut(); } finally { location.replace('/console/login'); }
  });

  const session = await getSession();
  const user = session.user;
  if (!user) {
    subtitle.textContent = session.access === 'admin'
      ? '你是用管理者 token 登入的，沒有個人帳號。到「存取」邀請自己成為管理者，之後改用 email 登入。'
      : '還沒登入。';
    return;
  }
  subtitle.textContent = user.name + '（' + user.email + '）';
  app.querySelector('[data-access]').appendChild(accessNode(user));
  app.querySelector('[data-access-card]').hidden = false;
  app.querySelector('[data-password-card]').hidden = false;

  const current = app.querySelector('[data-current]');
  const next = app.querySelector('[data-new]');
  const confirm = app.querySelector('[data-confirm]');
  const submit = app.querySelector('[data-submit]');
  const errorSlot = app.querySelector('[data-error]');
  const live = app.querySelector('[data-live]');
  app.querySelector('[data-form]').addEventListener('submit', async (event) => {
    event.preventDefault();
    errorSlot.replaceChildren();
    live.textContent = '';
    if (next.value.length < MIN_PASSWORD) {
      errorSlot.appendChild(el('p', 'field-error', '新密碼至少要 ' + MIN_PASSWORD + ' 個字。'));
      next.focus();
      return;
    }
    if (next.value !== confirm.value) {
      errorSlot.appendChild(el('p', 'field-error', '兩次輸入的新密碼不一樣。'));
      confirm.select();
      return;
    }
    submit.disabled = true;
    try {
      await changePassword(current.value, next.value);
      current.value = ''; next.value = ''; confirm.value = '';
      errorSlot.appendChild(el('p', 'field-hint', '密碼改好了。其他瀏覽器的登入已經登出。'));
      live.textContent = '密碼改好了。';
    } catch (error) {
      errorSlot.appendChild(createErrorBox(error));
    } finally {
      submit.disabled = false;
    }
  });

  window.addEventListener('pagehide', () => shell.destroy(), { once: true });
}

main();
