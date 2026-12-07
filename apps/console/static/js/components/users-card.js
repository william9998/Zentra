// users-card.js —— 使用者與邀請（specs/api.md〈使用者〉）。只有管理者看得到「存取」頁。
//
// - 邀請：輸入 email、選權限 → 一次性連結（7 天），只出現一次，管理者自己傳給對方。平台不寄信。
// - 權限：平台管理者（全部）或每個專案「只能看 / 可以部署」，規則同限定權限的 token。
// - 使用者：改權限（下一個請求就生效）、停用（立刻登出）/ 恢復、產生重設密碼連結。
//
// 屬性名一律 `data-usr-*`，id 一律 `usr-*`。email、名字、專案名都來自 API，全部走 textContent。

import {
  ApiError, createInvite, createResetLink, getSession, listInvites, listProjects, listUsers, revokeInvite,
  updateUser,
} from '../api.js';
import { createCopyButton, createErrorBox, el, formatDateTime } from '../dom.js';

const ROLE_TEXT = { read: '只能看', deploy: '可以部署' };
const INVITE_STATE = { pending: '等對方接受', used: '已接受', revoked: '已作廢', expired: '已過期' };

const FRAME = `
  <div class="keys-card" data-usr-root>
    <p class="field-hint">
      邀請制：輸入對方的 email、選權限，產生一條一次性連結（7 天內有效）傳給他。平台不寄信。
      對方打開連結設定名字和密碼，就能用 email 登入。CI 和 AI 還是用下面的 token 與 MCP key。
    </p>

    <form class="keys-form" data-usr-form>
      <div class="field">
        <label for="usr-email">Email</label>
        <input type="email" id="usr-email" autocomplete="off" maxlength="254" placeholder="name@example.com">
      </div>
      <div class="field">
        <label class="mcp-agent-option">
          <input type="checkbox" id="usr-admin">
          <span>平台管理者（什麼都能做，含 Agent、MCP、存取設定）</span>
        </label>
      </div>
      <div class="field" role="group" aria-labelledby="usr-projects-label" data-usr-projects-field>
        <span id="usr-projects-label">每個專案的權限</span>
        <div data-usr-projects></div>
        <p class="field-hint">只能看：清單、狀態、log、部署與執行紀錄。可以部署：再加上部署、回滾、手動執行、改設定。
          建立 / 刪除 Application、存機密只有管理者能做。</p>
      </div>
      <div class="form-actions">
        <button type="submit" class="btn-primary" data-usr-invite disabled>產生邀請連結</button>
      </div>
    </form>

    <div class="keys-reveal" data-usr-reveal hidden></div>
    <div data-usr-error hidden></div>

    <h3 class="card-subtitle">邀請</h3>
    <div data-usr-invites></div>
    <h3 class="card-subtitle">使用者</h3>
    <div data-usr-users></div>
    <p class="visually-hidden" data-usr-live aria-live="polite"></p>
  </div>
`;

/** 每個專案一個下拉：沒有 / 只能看 / 可以部署。回傳 { node, value() }。 */
function rolePicker(projectNames, current, idPrefix) {
  const node = el('div', 'role-pick');
  const selects = [];
  if (projectNames.length === 0) node.append(el('p', 'field-hint', '還沒有專案。'));
  projectNames.forEach((name) => {
    const row = el('label', 'role-pick-row');
    row.htmlFor = idPrefix + name;
    row.append(el('span', 'mono', name));
    const select = document.createElement('select');
    select.id = idPrefix + name;
    [['', '沒有'], ['read', '只能看'], ['deploy', '可以部署']].forEach(([value, text]) => {
      const option = el('option', null, text);
      option.value = value;
      select.append(option);
    });
    select.value = current[name] || '';
    select.dataset.project = name;
    selects.push(select);
    row.append(select);
    node.append(row);
  });
  return {
    node,
    value: () => selects.filter((s) => s.value).map((s) => ({ project: s.dataset.project, role: s.value })),
  };
}

function accessText(isAdmin, projects) {
  if (isAdmin) return '平台管理者';
  if (projects.length === 0) return '沒有任何專案';
  return projects.map((item) => item.project + '：' + (ROLE_TEXT[item.role] || item.role)).join('、');
}

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const form = root.querySelector('[data-usr-form]');
  const emailInput = root.querySelector('#usr-email');
  const adminBox = root.querySelector('#usr-admin');
  const projectsField = root.querySelector('[data-usr-projects-field]');
  const projectsSlot = root.querySelector('[data-usr-projects]');
  const inviteButton = root.querySelector('[data-usr-invite]');
  const reveal = root.querySelector('[data-usr-reveal]');
  const errorSlot = root.querySelector('[data-usr-error]');
  const invitesSlot = root.querySelector('[data-usr-invites]');
  const usersSlot = root.querySelector('[data-usr-users]');
  const live = root.querySelector('[data-usr-live]');
  const timers = props.timers;

  let projectNames = [];
  let invites = [];
  let people = [];
  let me = null;
  let picker = rolePicker([], {}, 'usr-p-');
  let busy = false;

  const say = (message) => { live.textContent = message; };
  const changed = () => { if (typeof props.onChange === 'function') props.onChange(); };
  const clearError = () => { errorSlot.hidden = true; errorSlot.replaceChildren(); };
  const guard = (error) => {
    if (!(error instanceof ApiError)) throw error;
    errorSlot.replaceChildren(createErrorBox(error));
    errorSlot.hidden = false;
  };

  const syncForm = () => {
    inviteButton.disabled = busy || !emailInput.value.includes('@');
    inviteButton.textContent = busy ? '產生中…' : '產生邀請連結';
    projectsField.hidden = adminBox.checked;
  };

  /** 連結只出現這一次：顯示、可複製，按「我已經傳給他了」收起來。 */
  const showLink = (issued, intro) => {
    reveal.replaceChildren();
    const title = el('p', 'keys-reveal-title');
    title.append(el('span', 'status-dot status-dot--PUBLISHED'));
    title.append(' ' + intro + '（' + issued.email + '），');
    title.append(el('strong', null, '只會出現這一次'));
    title.append('，' + formatDateTime(issued.expiresAt) + ' 前有效。現在複製傳給他；弄丟了就再產生一條（舊的會作廢）。');
    reveal.append(title);
    const valueRow = el('div', 'keys-reveal-value');
    valueRow.append(el('code', 'mono keys-plaintext', issued.url));
    if (timers) valueRow.append(createCopyButton(() => issued.url, timers, '複製連結'));
    reveal.append(valueRow);
    const dismiss = el('button', 'btn-ghost btn-sm', '我已經傳給他了');
    dismiss.type = 'button';
    dismiss.addEventListener('click', () => { reveal.replaceChildren(); reveal.hidden = true; });
    reveal.append(dismiss);
    reveal.hidden = false;
    reveal.scrollIntoView({ block: 'nearest' });
  };

  const button = (text, onClick, data) => {
    const node = el('button', 'btn-ghost btn-sm', text);
    node.type = 'button';
    if (data) node.dataset[data] = '';
    node.addEventListener('click', () => onClick(node));
    return node;
  };

  // ---- 邀請 ----

  const renderInvites = () => {
    invitesSlot.replaceChildren();
    if (invites.length === 0) {
      invitesSlot.append(el('p', 'field-hint', '沒有邀請。'));
      return;
    }
    invites.forEach((invite) => {
      const muted = invite.state !== 'pending';
      const node = el('div', 'mcp-key-row' + (muted ? ' data-row--muted' : ''));
      const head = el('div', 'mcp-key-head');
      const identity = el('div', 'list-identity');
      identity.append(el('span', 'list-title mono', invite.email));
      head.append(identity);
      head.append(el('span', 'text-xs text-secondary', INVITE_STATE[invite.state] || invite.state));
      const actions = el('div', 'data-row-actions');
      if (invite.state === 'pending') {
        actions.append(button('作廢', async (node) => {
          if (!window.confirm('作廢給 ' + invite.email + ' 的邀請？連結立刻失效。')) return;
          node.disabled = true;
          clearError();
          try {
            await revokeInvite(invite.inviteId);
            say('已作廢給 ' + invite.email + ' 的邀請。');
            changed();
            await load();
          } catch (error) {
            node.disabled = false;
            guard(error);
          }
        }, 'usrRevoke'));
      }
      head.append(actions);
      node.append(head);
      node.append(el('p', 'mcp-key-agents', accessText(invite.isAdmin, invite.projects) + '｜由 '
        + invite.createdBy + ' 在 ' + formatDateTime(invite.createdAt) + ' 邀請｜'
        + (invite.usedAt ? formatDateTime(invite.usedAt) + ' 接受' : formatDateTime(invite.expiresAt) + ' 到期')));
      invitesSlot.append(node);
    });
  };

  // ---- 使用者 ----

  const editor = (person, node, actions) => {
    const panel = el('div', 'user-edit');
    const adminLabel = el('label', 'mcp-agent-option');
    const admin = document.createElement('input');
    admin.type = 'checkbox';
    admin.checked = person.isAdmin;
    const myself = me && me.userId === person.userId;
    admin.disabled = myself && person.isAdmin;   // 不能拿掉自己的管理者（API 也擋）
    adminLabel.append(admin, el('span', null, '平台管理者'));
    panel.append(adminLabel);
    const current = Object.fromEntries(person.projects.map((item) => [item.project, item.role]));
    const roles = rolePicker(projectNames, current, 'usr-e-' + person.userId + '-');
    panel.append(roles.node);
    const sync = () => { roles.node.hidden = admin.checked; };
    admin.addEventListener('change', sync);
    sync();
    const row = el('div', 'form-actions');
    const save = el('button', 'btn-primary btn-sm', '儲存');
    save.type = 'button';
    const cancel = el('button', 'btn-ghost btn-sm', '取消');
    cancel.type = 'button';
    row.append(save, cancel);
    panel.append(row);
    cancel.addEventListener('click', () => { panel.remove(); actions.hidden = false; });
    save.addEventListener('click', async () => {
      save.disabled = true;
      clearError();
      try {
        await updateUser(person.userId, admin.checked
          ? { isAdmin: true } : { isAdmin: false, projects: roles.value() });
        say('已更新 ' + person.email + ' 的權限，下一個動作就生效。');
        changed();
        await load();
      } catch (error) {
        save.disabled = false;
        guard(error);
      }
    });
    node.append(panel);
    actions.hidden = true;
  };

  const renderUsers = () => {
    usersSlot.replaceChildren();
    if (people.length === 0) {
      usersSlot.append(el('p', 'field-hint', '還沒有人。先邀請自己成為管理者，之後就能用 email 登入、不必再用管理者 token。'));
      return;
    }
    people.forEach((person) => {
      const disabled = person.state === 'disabled';
      const myself = me && me.userId === person.userId;
      const node = el('div', 'mcp-key-row' + (disabled ? ' data-row--muted' : ''));
      const head = el('div', 'mcp-key-head');
      const identity = el('div', 'list-identity');
      identity.append(el('span', 'list-title', person.name + (myself ? '（你）' : '')));
      identity.append(el('span', 'list-description mono', person.email));
      head.append(identity);
      head.append(el('span', 'text-xs text-secondary',
        person.lastLoginAt ? '最後登入 ' + formatDateTime(person.lastLoginAt) : '還沒登入過'));
      const state = el('span', 'status');
      state.append(el('span', 'status-dot status-dot--' + (disabled ? 'CANCELLED' : 'SUCCEEDED')));
      state.append(el('span', 'status-label', disabled ? '已停用' : '可用'));
      head.append(state);
      const actions = el('div', 'data-row-actions');
      if (!disabled) {
        actions.append(button('改權限', () => editor(person, node, actions), 'usrEdit'));
        actions.append(button('重設密碼連結', async (btn) => {
          if (!window.confirm('幫 ' + person.email + ' 產生重設密碼的連結？他現在的密碼在他用連結設定新密碼前都還能用。')) return;
          btn.disabled = true;
          clearError();
          try {
            showLink(await createResetLink(person.userId), '重設密碼連結');
            changed();
          } catch (error) {
            guard(error);
          } finally {
            btn.disabled = false;
          }
        }, 'usrReset'));
      }
      if (!myself) {
        actions.append(button(disabled ? '恢復' : '停用', async (btn) => {
          if (!disabled && !window.confirm('停用 ' + person.email + '？他會立刻被登出，也不能再登入（紀錄都留著，之後可以恢復）。')) return;
          btn.disabled = true;
          clearError();
          try {
            await updateUser(person.userId, { disabled: !disabled });
            say((disabled ? '已恢復 ' : '已停用 ') + person.email + '。');
            changed();
            await load();
          } catch (error) {
            btn.disabled = false;
            guard(error);
          }
        }, 'usrToggle'));
      }
      head.append(actions);
      node.append(head);
      node.append(el('p', 'mcp-key-agents', accessText(person.isAdmin, person.projects) + '｜由 '
        + person.createdBy + ' 在 ' + formatDateTime(person.createdAt) + ' 邀請'));
      usersSlot.append(node);
    });
  };

  const renderPicker = () => {
    picker = rolePicker(projectNames, {}, 'usr-p-');
    projectsSlot.replaceChildren(picker.node);
  };

  const onSubmit = async (event) => {
    event.preventDefault();
    if (inviteButton.disabled) return;
    clearError();
    busy = true;
    syncForm();
    try {
      const issued = await createInvite({
        email: emailInput.value.trim(),
        isAdmin: adminBox.checked,
        projects: adminBox.checked ? [] : picker.value(),
      });
      showLink(issued, '邀請連結');
      emailInput.value = '';
      adminBox.checked = false;
      renderPicker();
      say('已產生給 ' + issued.email + ' 的邀請連結。');
      changed();
      await load();
    } catch (error) {
      guard(error);
    } finally {
      busy = false;
      syncForm();
    }
  };

  const load = async () => {
    try {
      const [projects, inviteRows, userRows, session] = await Promise.all([
        listProjects(), listInvites(), listUsers(), getSession()]);
      const before = projectNames.join(',');
      projectNames = projects.map((project) => project.name);
      if (before !== projectNames.join(',')) renderPicker();
      invites = inviteRows;
      people = userRows;
      me = session.user;
      renderInvites();
      renderUsers();
    } catch (error) {
      guard(error);
    }
  };

  form.addEventListener('submit', onSubmit);
  emailInput.addEventListener('input', syncForm);
  adminBox.addEventListener('change', syncForm);
  syncForm();
  load();

  return {
    refresh: load,
    destroy() {
      form.removeEventListener('submit', onSubmit);
      root.replaceChildren();
    },
  };
}
