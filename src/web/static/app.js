/* QwQ home page: describe a requirement, generate IR, then go to the trial page. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const requirementEl = $("requirement");
  const generateBtn = $("generateBtn");
  const hintEl = $("hint");
  const errorBanner = $("errorBanner");
  const setupBanner = $("setupBanner");
  const thinkingBox = $("thinkingBox");
  const thinkingContent = $("thinkingContent");

  function setupTemplates() {
    const grid = $("templateGrid");
    if (!grid) return;
    const templates = Array.isArray(window.QwQ_TEMPLATES) ? window.QwQ_TEMPLATES : [];
    templates.forEach((template) => {
      const card = document.createElement("article");
      card.className = "template-card";
      card.dataset.templateId = template.id;
      const tag = document.createElement("span");
      tag.className = "template-tag";
      tag.textContent = template.tag;
      const title = document.createElement("h3");
      title.textContent = template.title;
      const desc = document.createElement("p");
      desc.className = "template-desc";
      desc.textContent = template.description;
      const outline = document.createElement("ol");
      outline.className = "template-outline";
      (template.outline || []).forEach((step) => {
        const li = document.createElement("li");
        li.textContent = step;
        outline.appendChild(li);
      });
      const use = document.createElement("button");
      use.type = "button";
      use.className = "btn btn-ghost btn-small";
      use.textContent = "使用这个模板";
      use.addEventListener("click", () => {
        requirementEl.value = template.requirement;
        clearError();
        hintEl.textContent = "已填入模板「" + template.title + "」，你可以修改需求后点击生成。";
        requirementEl.focus();
        requirementEl.scrollIntoView({ behavior: "smooth", block: "center" });
      });
      card.appendChild(tag);
      card.appendChild(title);
      card.appendChild(desc);
      card.appendChild(outline);
      card.appendChild(use);
      grid.appendChild(card);
    });
  }

  function showError(message, options) {
    if (window.QwQCommon && typeof QwQCommon.renderFailure === "function") {
      QwQCommon.renderFailure(errorBanner, message, options || {});
    } else {
      errorBanner.textContent = message;
      errorBanner.classList.remove("hidden");
    }
  }

  function clearError() {
    if (window.QwQCommon && typeof QwQCommon.clearFailure === "function") {
      QwQCommon.clearFailure(errorBanner);
    } else {
      errorBanner.textContent = "";
      errorBanner.classList.add("hidden");
    }
  }

  async function refreshSetupBanner() {
    const data = await QwQCommon.refreshModeBadge();
    if (data && !data.llm_configured) {
      setupBanner.classList.remove("hidden");
    } else {
      setupBanner.classList.add("hidden");
    }
  }

  function handleGenerationResult(data, requirement) {
    if (!data.workflow || !data.validation || !data.validation.is_valid) {
      showError(data.error || "", {
        validation: data.validation,
        attempts: data.attempts,
        usage: data.ai_usage || null,
      });
      hintEl.textContent = "";
      return;
    }
    const draft = {
      workflow: data.workflow,
      requirement: data.requirement || requirement,
      mode: data.mode,
      attempts: data.attempts,
      generated_at: new Date().toISOString(),
      ai_usage: data.ai_usage || null,
    };
    try {
      sessionStorage.setItem("qwq.draft", JSON.stringify(draft));
    } catch (err) {
      showError("无法把草稿写入浏览器存储：" + (err && err.message ? err.message : err));
      return;
    }
    window.location.href = "/try";
  }

  function parseSseFrame(frame) {
    let event = "";
    const dataLines = [];
    frame.split("\n").forEach((line) => {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
    });
    if (!event || !dataLines.length) return null;
    try {
      return { event: event, data: JSON.parse(dataLines.join("\n")) };
    } catch (err) {
      return null;
    }
  }

  async function generateWorkflowStream(requirement) {
    const res = await fetch("/api/generate/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ requirement }),
    });
    if (res.status === 404) return false;
    const contentType = res.headers.get("Content-Type") || "";
    if (!res.ok || !contentType.includes("text/event-stream") || !res.body) {
      let data = null;
      try {
        data = await res.json();
      } catch (err) {
        throw new Error(`流式接口返回了非 JSON 响应（HTTP ${res.status}）`);
      }
      const error = new Error((data && data.error) || `请求失败（HTTP ${res.status}）`);
      error.aiUsage = data && data.ai_usage ? data.ai_usage : null;
      throw error;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let accumulated = "";
    let thinking = "";
    let finished = false;

    const handleFrame = (frame) => {
      const parsed = parseSseFrame(frame);
      if (!parsed) return;
      const event = parsed.event;
      const data = parsed.data || {};
      if (event === "thinking") {
        thinking += data.content || "";
        if (thinking.length > 8000) thinking = thinking.slice(-8000);
        thinkingBox.classList.remove("hidden");
        thinkingContent.textContent = thinking;
        thinkingContent.scrollTop = thinkingContent.scrollHeight;
        hintEl.textContent = `思考中… 已收到 ${thinking.length} 个字符`;
      } else if (event === "token") {
        accumulated += data.content || "";
        hintEl.textContent = `生成中… 已收到 ${accumulated.length} 个字符`;
      } else if (event === "status") {
        if (data.stage === "generating") {
          thinking = "";
          hintEl.textContent = `生成中… 第 ${data.attempt}/${data.max_attempts} 次尝试`;
        } else if (data.stage === "validating") {
          hintEl.textContent = "生成完成，正在校验…";
        }
      } else if (event === "result") {
        finished = true;
        handleGenerationResult(data, requirement);
      } else if (event === "error") {
        finished = true;
        showError(data.error || "生成失败", { usage: data.ai_usage || null });
        hintEl.textContent = "";
      }
    };

    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buffer += decoder.decode(chunk.value, { stream: true });
      let index;
      while ((index = buffer.indexOf("\n\n")) >= 0) {
        handleFrame(buffer.slice(0, index));
        buffer = buffer.slice(index + 2);
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) handleFrame(buffer);
    if (!finished) throw new Error("流式响应意外中断，未收到最终结果。");
    return true;
  }

  async function generateWorkflowClassic(requirement) {
    const res = await fetch("/api/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ requirement }),
    });
    let data;
    try {
      data = await res.json();
    } catch (err) {
      throw new Error(`服务器返回了非 JSON 响应（HTTP ${res.status}）`);
    }
    if (!res.ok || data.ok === false) {
      const error = new Error(data.error || `请求失败（HTTP ${res.status}）`);
      error.aiUsage = data.ai_usage || null;
      throw error;
    }
    handleGenerationResult(data, requirement);
  }

  async function generateWorkflow() {
    const requirement = requirementEl.value.trim();
    if (!requirement) {
      hintEl.textContent = "请先输入需求。";
      return;
    }
    clearError();
    generateBtn.disabled = true;
    hintEl.textContent = "生成中…";
    thinkingBox.classList.add("hidden");
    thinkingContent.textContent = "";
    try {
      const streamed = await generateWorkflowStream(requirement);
      if (!streamed) await generateWorkflowClassic(requirement);
    } catch (err) {
      showError(err && err.message ? err.message : String(err), {
        usage: err && err.aiUsage ? err.aiUsage : null,
      });
      hintEl.textContent = "";
    } finally {
      generateBtn.disabled = false;
    }
  }

  generateBtn.addEventListener("click", generateWorkflow);
  requirementEl.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    if (event.isComposing || event.shiftKey) return;
    event.preventDefault();
    generateWorkflow();
  });

  setupTemplates();
  refreshSetupBanner();
})();
