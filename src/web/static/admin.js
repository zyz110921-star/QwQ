/* QwQ owner-only admin page: invite links, users and quotas. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const messageEl = $("message");
  const inviteForm = $("inviteForm");
  const inviteList = $("inviteList");
  const userList = $("userList");
  const createInviteBtn = $("createInviteBtn");
  const inviteWarning = $("inviteWarning");

  let meId = null;
  let inviteBaseUrl = "";

  function showMessage(text, kind) {
    messageEl.textContent = text;
    messageEl.className = "banner" + (kind ? " " + kind : "");
    messageEl.classList.remove("hidden");
  }

  function clearMessage() {
    messageEl.textContent = "";
    messageEl.classList.add("hidden");
  }

  async function api(path, options) {
    const response = await fetch(path, {
      credentials: "same-origin",
      ...options,
      headers: {
        ...(options && options.body ? { "Content-Type": "application/json" } : {}),
        ...((options && options.headers) || {}),
      },
    });
    let data;
    try {
      data = await response.json();
    } catch (err) {
      throw new Error(`服务器返回了非 JSON 响应（HTTP ${response.status}）`);
    }
    if (!response.ok || data.ok === false) {
      throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
    }
    return data;
  }

  function formatDate(value) {
    if (!value) return "永不过期";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return date.toLocaleString("zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function inviteStatus(invite) {
    const expired = invite.expires_at && new Date(invite.expires_at).getTime() <= Date.now();
    if (invite.revoked) return "已撤销";
    if (invite.uses >= invite.max_uses) return "已用完";
    if (expired) return "已过期";
    return "有效";
  }

  function element(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function renderInvites(invites) {
    inviteList.innerHTML = "";
    if (!invites.length) {
      inviteList.appendChild(element("p", "empty", "还没有邀请链接。"));
      return;
    }
    invites.forEach((invite) => {
      const item = element("div", "admin-item");
      const titleRow = element("div", "admin-item-head");
      titleRow.appendChild(element("strong", "", invite.note || "邀请链接 " + invite.code.slice(0, 8)));
      const status = inviteStatus(invite);
      titleRow.appendChild(
        element("span", "pill " + (invite.active ? "ok" : ""), status)
      );
      item.appendChild(titleRow);

      const base = (inviteBaseUrl || window.location.origin).replace(/\/$/, "");
      const link = base + "/register?invite=" + encodeURIComponent(invite.code);
      const linkRow = element("div", "admin-link-row");
      const linkInput = document.createElement("input");
      linkInput.type = "text";
      linkInput.readOnly = true;
      linkInput.value = link;
      linkInput.className = "admin-link-input";
      const copyBtn = element("button", "btn btn-ghost btn-small", "复制");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(link);
          showMessage("邀请链接已复制", "ok");
        } catch (err) {
          linkInput.select();
          document.execCommand("copy");
          showMessage("邀请链接已复制", "ok");
        }
      });
      linkRow.appendChild(linkInput);
      linkRow.appendChild(copyBtn);
      item.appendChild(linkRow);

      const meta = element(
        "p",
        "meta",
        `已用 ${invite.uses}/${invite.max_uses} · 到期：${formatDate(invite.expires_at)} · 默认配额：生成 ${invite.quota.daily_generations}/天，运行 ${invite.quota.daily_runs}/天，工作流 ${invite.quota.max_workflows} 个`
      );
      item.appendChild(meta);

      if (invite.active) {
        const revoke = element("button", "btn btn-ghost btn-small danger", "撤销");
        revoke.type = "button";
        revoke.addEventListener("click", async () => {
          if (!window.confirm("撤销这个邀请链接？")) return;
          try {
            await api("/api/admin/invites/" + encodeURIComponent(invite.code), {
              method: "DELETE",
            });
            showMessage("邀请链接已撤销", "ok");
            await loadAll();
          } catch (err) {
            showMessage(err.message);
          }
        });
        item.appendChild(revoke);
      }
      inviteList.appendChild(item);
    });
  }

  function quotaField(labelText, value) {
    const field = element("div", "field");
    const label = element("label", "", labelText);
    const input = document.createElement("input");
    input.type = "number";
    input.min = "0";
    input.value = value;
    field.appendChild(label);
    field.appendChild(input);
    return { field, input };
  }

  function renderUsers(users) {
    userList.innerHTML = "";
    if (!users.length) {
      userList.appendChild(element("p", "empty", "还没有用户。"));
      return;
    }
    users.forEach((user) => {
      const item = element("div", "admin-item");
      const head = element("div", "admin-item-head");
      head.appendChild(element("strong", "", user.username + (user.id === meId ? "（你）" : "")));
      head.appendChild(element("span", "meta", user.role === "owner" ? "管理员" : "成员"));
      if (!user.is_active) head.appendChild(element("span", "pill bad", "已停用"));
      item.appendChild(head);

      const usage = user.usage_today || { generations: 0, runs: 0 };
      item.appendChild(
        element(
          "p",
          "meta",
          `今日用量：生成 ${usage.generations}/${user.quota.daily_generations} · 运行 ${usage.runs}/${user.quota.daily_runs}`
        )
      );

      const grid = element("div", "field-grid admin-quota-grid");
      const generations = quotaField("每日生成配额", user.quota.daily_generations);
      const runs = quotaField("每日运行配额", user.quota.daily_runs);
      const workflows = quotaField("最多保存工作流", user.quota.max_workflows);
      grid.appendChild(generations.field);
      grid.appendChild(runs.field);
      grid.appendChild(workflows.field);
      item.appendChild(grid);

      const actions = element("div", "admin-item-actions");
      const activeLabel = element("label", "admin-check");
      const activeInput = document.createElement("input");
      activeInput.type = "checkbox";
      activeInput.checked = Boolean(user.is_active);
      if (user.role === "owner") activeInput.disabled = true;
      activeLabel.appendChild(activeInput);
      activeLabel.appendChild(document.createTextNode("启用账号"));
      actions.appendChild(activeLabel);
      const save = element("button", "btn btn-primary btn-small", "保存");
      save.type = "button";
      save.addEventListener("click", async () => {
        clearMessage();
        try {
          await api("/api/admin/users/" + user.id, {
            method: "POST",
            body: JSON.stringify({
              daily_generations: Number(generations.input.value),
              daily_runs: Number(runs.input.value),
              max_workflows: Number(workflows.input.value),
              is_active: activeInput.checked,
            }),
          });
          showMessage("用户配额已更新", "ok");
          await loadAll();
        } catch (err) {
          showMessage(err.message);
        }
      });
      actions.appendChild(save);
      const unlock = element("button", "btn btn-small", "解除登录锁定");
      unlock.type = "button";
      unlock.addEventListener("click", async () => {
        clearMessage();
        try {
          const result = await api("/api/admin/users/" + user.id, {
            method: "POST",
            body: JSON.stringify({ unlock_login: true }),
          });
          showMessage(
            result.unlocked ? "已解除该用户的登录锁定" : "该用户当前没有登录锁定",
            "ok"
          );
        } catch (err) {
          showMessage(err.message);
        }
      });
      actions.appendChild(unlock);
      item.appendChild(actions);
      userList.appendChild(item);
    });
  }

  async function loadAll() {
    try {
      const [usersData, invitesData] = await Promise.all([
        api("/api/admin/users"),
        api("/api/admin/invites"),
      ]);
      meId = usersData.me;
      inviteBaseUrl = invitesData.invite_base_url || window.location.origin;
      if (inviteWarning) {
        inviteWarning.textContent = invitesData.invite_warning || "";
        inviteWarning.classList.toggle("hidden", !invitesData.invite_warning);
      }
      renderUsers(usersData.users || []);
      renderInvites(invitesData.invites || []);
    } catch (err) {
      showMessage(err.message);
    }
  }

  inviteForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearMessage();
    createInviteBtn.disabled = true;
    try {
      await api("/api/admin/invites", {
        method: "POST",
        body: JSON.stringify({
          max_uses: Number($("inviteMaxUses").value),
          expires_days: Number($("inviteExpiresDays").value),
          daily_generations: Number($("inviteGenerations").value),
          daily_runs: Number($("inviteRuns").value),
          max_workflows: Number($("inviteWorkflows").value),
        }),
      });
      showMessage("邀请链接已生成", "ok");
      await loadAll();
    } catch (err) {
      showMessage(err.message);
    } finally {
      createInviteBtn.disabled = false;
    }
  });

  loadAll();
  QwQCommon.refreshModeBadge();
})();
