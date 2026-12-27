/* QwQ saved-workflows library. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const storagePath = $("storagePath");
  const wfList = $("wfList");
  const wfEmpty = $("wfEmpty");
  const errorBanner = $("errorBanner");

  function showError(message) {
    errorBanner.textContent = message;
    errorBanner.classList.remove("hidden");
  }

  function formatDate(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString("zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  async function openWorkflow(id) {
    try {
      const res = await fetch("/api/workflows/" + encodeURIComponent(id), { cache: "no-store" });
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        showError(data.error || `读取失败（HTTP ${res.status}）`);
        return;
      }
      sessionStorage.setItem(
        "qwq.draft",
        JSON.stringify({
          workflow: data.workflow,
          requirement: data.requirement || "",
          mode: "saved",
          saved_at: data.saved_at || null,
          generated_at: data.saved_at || null,
          layout: data.layout && typeof data.layout === "object" ? data.layout : {},
        })
      );
      window.location.href = "/try";
    } catch (err) {
      showError(err && err.message ? err.message : String(err));
    }
  }

  async function deleteWorkflow(id, name) {
    if (!window.confirm(`删除已保存的工作流「${name}」？此操作不可恢复。`)) return;
    try {
      const res = await fetch("/api/workflows/" + encodeURIComponent(id), { method: "DELETE" });
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        showError(data.error || `删除失败（HTTP ${res.status}）`);
        return;
      }
      await loadWorkflows();
    } catch (err) {
      showError(err && err.message ? err.message : String(err));
    }
  }

  function renderCard(item) {
    const card = document.createElement("article");
    card.className = "wf-card";

    const head = document.createElement("div");
    head.className = "wf-card-head";
    const title = document.createElement("h3");
    title.textContent = item.name || item.workflow_id || "未命名工作流";
    const count = document.createElement("span");
    count.className = "meta";
    count.textContent = `${item.node_count || 0} 个节点`;
    head.appendChild(title);
    head.appendChild(count);
    card.appendChild(head);

    if (item.description) {
      const desc = document.createElement("p");
      desc.className = "wf-desc";
      desc.textContent = item.description;
      card.appendChild(desc);
    }
    if (item.requirement) {
      const req = document.createElement("p");
      req.className = "wf-req";
      req.textContent = "需求：" + item.requirement;
      card.appendChild(req);
    }
    const meta = document.createElement("p");
    meta.className = "meta";
    meta.textContent = "保存于 " + formatDate(item.saved_at);
    card.appendChild(meta);

    const actions = document.createElement("div");
    actions.className = "card-actions";
    const openBtn = document.createElement("button");
    openBtn.type = "button";
    openBtn.className = "btn btn-primary";
    openBtn.textContent = "打开试用";
    openBtn.addEventListener("click", () => openWorkflow(item.id));
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn btn-ghost";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", () => deleteWorkflow(item.id, item.name || item.id));
    actions.appendChild(openBtn);
    actions.appendChild(delBtn);
    card.appendChild(actions);
    return card;
  }

  async function loadWorkflows() {
    errorBanner.classList.add("hidden");
    errorBanner.textContent = "";
    wfList.innerHTML = "";
    try {
      const res = await fetch("/api/workflows", { cache: "no-store" });
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        showError(data.error || `读取失败（HTTP ${res.status}）`);
        return;
      }
      if (data.storage_dir) storagePath.textContent = data.storage_dir;
      const workflows = data.workflows || [];
      if (!workflows.length) {
        wfEmpty.classList.remove("hidden");
        return;
      }
      wfEmpty.classList.add("hidden");
      workflows.forEach((item) => wfList.appendChild(renderCard(item)));
    } catch (err) {
      showError(err && err.message ? err.message : String(err));
    } finally {
      QwQCommon.refreshModeBadge();
    }
  }

  loadWorkflows();
})();
