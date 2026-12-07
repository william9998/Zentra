// 邀請 / 重設密碼的連結頁（specs/api.md〈使用者〉）。
// token 在網址的 `#` 後面：瀏覽器不會把它送給伺服器，也不會進存取紀錄。讀到之後立刻從網址拿掉。
// 名稱、email、專案都來自 API，全部走 textContent。
import { checkUserLink, useUserLink } from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const ROLE_TEXT = { read: '只能看', deploy: '可以部署' };
const MIN_PASSWORD = 10;

const PAGE = `
  <div class="page page--reading">
    <div class="page-header">
      <div class="page-title-group">
        <h1 data-title>Zentra Console</h1>
        <p class="page-subtitle" data-subtitle></p>
      </div>
    </div>
    <section class="card" data-card hidden>
      <div data-summary></div>
      <form class="form-grid" data-form>
        <label class="field" data-name-field>
          <span>你的名字</span>
          <input type="text" name="name" autocomplete="name" maxlength="64" data-name>
        </label>
        <label class="field">
          <span>密碼</span>
          <input type="password" name="password" autocomplete="new-password" required data-password
                 aria-describedby="link-password-hint">
          <span class="field-hint" id="link-password-hint">至少 ${MIN_PASSWORD} 個字。</span>
        </label>
        <label class="field">
          <span>再輸入一次密碼</span>
          <input type="password" name="confirm" autocomplete="new-password" required data-confirm>
        </label>
        <div data-error></div>
        <div class="form-actions">
          <button type="submit" class="btn-primary" data-submit></button>
        </div>
      </form>
    </section>
    <div data-problem></div>
  </div>
`;

function summaryNode(link) {
  const box = el('div', 'link-summary');
  const who = el('p');
  who.append('帳號：', el('strong', 'mono', link.email));
  box.append(who);
  if (link.kind === 'invite') {
    let access = '平台管理者（什麼都能做）';
    if (!link.isAdmin) {
      access = link.projects.length === 0
        ? '還沒有任何專案（管理者之後會加）'
        : link.projects.map((item) => item.project + '（' + (ROLE_TEXT[item.role] || item.role) + '）').join('、');
    }
    box.append(el('p', null, '權限：' + access));
  }
  box.append(el('p', 'field-hint', '這條連結 ' + formatDateTime(link.expiresAt) + ' 到期，只能用一次。'));
  return box;
}

async function main() {
  const app = document.getElementById('app');
  app.innerHTML = PAGE;
  const title = app.querySelector('[data-title]');
  const subtitle = app.querySelector('[data-subtitle]');
  const card = app.querySelector('[data-card]');
  const problem = app.querySelector('[data-problem]');

  const token = location.hash.replace(/^#/, '');
  // 不留在網址列與瀏覽紀錄裡（截圖、分享畫面時才不會外流）。
  history.replaceState(null, '', location.pathname);
  if (!token) {
    subtitle.textContent = '這個網址少了連結的內容。請把管理者給你的完整連結貼到網址列。';
    return;
  }

  let link;
  try {
    link = await checkUserLink(token);
  } catch (error) {
    subtitle.textContent = '這條連結不能用。';
    problem.appendChild(createErrorBox(error));
    return;
  }

  const invite = link.kind === 'invite';
  title.textContent = invite ? '加入 Zentra' : '重設密碼';
  subtitle.textContent = invite ? '設定名字和密碼，帳號就建立好了。' : '設定新的密碼。其他地方的登入會被登出。';
  app.querySelector('[data-summary]').appendChild(summaryNode(link));
  const nameField = app.querySelector('[data-name-field]');
  const name = app.querySelector('[data-name]');
  nameField.hidden = !invite;
  name.required = invite;
  const password = app.querySelector('[data-password]');
  const confirm = app.querySelector('[data-confirm]');
  const submit = app.querySelector('[data-submit]');
  const errorSlot = app.querySelector('[data-error]');
  submit.textContent = invite ? '建立帳號並登入' : '設定新密碼並登入';
  card.hidden = false;
  (invite ? name : password).focus();

  app.querySelector('[data-form]').addEventListener('submit', async (event) => {
    event.preventDefault();
    errorSlot.replaceChildren();
    if (password.value.length < MIN_PASSWORD) {
      errorSlot.appendChild(el('p', 'field-error', '密碼至少要 ' + MIN_PASSWORD + ' 個字。'));
      password.focus();
      return;
    }
    if (password.value !== confirm.value) {
      errorSlot.appendChild(el('p', 'field-error', '兩次輸入的密碼不一樣。'));
      confirm.select();
      return;
    }
    submit.disabled = true;
    try {
      const session = await useUserLink(token, { name: invite ? name.value.trim() : null, password: password.value });
      location.replace(session.access === 'admin' ? '/console/access' : '/console/applications');
    } catch (error) {
      errorSlot.appendChild(createErrorBox(error));
      submit.disabled = false;
    }
  });
}

main();
