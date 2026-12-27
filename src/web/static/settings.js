/* QwQ API settings page. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const messageEl = $("message");
  const form = $("settingsForm");
  const providerSelect = $("provider");
  const providerNote = $("providerNote");
  const providerDocs = $("providerDocs");
  const baseUrl = $("baseUrl");
  const modelSelect = $("modelSelect");
  const customModel = $("customModel");
  const apiKey = $("apiKey");
  const timeout = $("timeout");
  const readTimeout = $("readTimeout");
  const maxTokens = $("maxTokens");
  const temperature = $("temperature");
  const keyStatus = $("keyStatus");
  const storageDir = $("storageDir");
  const saveBtn = $("saveBtn");
  const testBtn = $("testBtn");
  const hint = $("hint");
  const quotaNote = $("quotaNote");

  const CUSTOM = "__custom__";
  let providers = [];
  let liveModels = [];

  function showMessage(text, kind) {
    messageEl.textContent = text;
    messageEl.className = "banner" + (kind ? " " + kind : "");
    messageEl.classList.remove("hidden");
  }

  function clearMessage() {
    messageEl.textContent = "";
    messageEl.classList.add("hidden");
  }

  function normalizeBase(value) {
    return String(value || "")
      .trim()
      .replace(/\/+$/, "")
      .replace(/\/chat\/completions$/, "")
      .replace(/\/+$/, "");
  }

  function providerById(id) {
    return providers.find((item) => item.id === id) || null;
  }

  function currentProvider() {
    return providerById(providerSelect.value) || providerById("custom") || null;
  }

  function findProviderForBase(value) {
    const target = normalizeBase(value).toLowerCase();
    if (!target) return providerById("custom");
    return (
      providers.find(
        (item) => item.base_url && normalizeBase(item.base_url).toLowerCase() === target
      ) || providerById("custom")
    );
  }

  function renderProviderOptions(selectedId) {
    providerSelect.innerHTML = "";
    providers.forEach((item) => {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = item.label;
      providerSelect.appendChild(option);
    });
    if (selectedId && providers.some((item) => item.id === selectedId)) {
      providerSelect.value = selectedId;
    }
  }

  function modelsForCurrentProvider() {
    const provider = currentProvider();
    const list = [];
    const seen = new Set();
    if (provider && Array.isArray(provider.models)) {
      provider.models.forEach((model) => {
        if (model && model.id && !seen.has(model.id)) {
          seen.add(model.id);
          list.push({ id: model.id, label: model.label || model.id });
        }
      });
    }
    liveModels.forEach((modelId) => {
      if (typeof modelId === "string" && modelId && !seen.has(modelId)) {
        seen.add(modelId);
        list.push({ id: modelId, label: modelId });
      }
    });
    return list;
  }

  function updateModelOptions(selectedModel) {
    const models = modelsForCurrentProvider();
    const desired = selectedModel === undefined || selectedModel === null ? "" : String(selectedModel);
    modelSelect.innerHTML = "";
    models.forEach((model) => {
      const option = document.createElement("option");
      option.value = model.id;
      option.textContent =
        model.label && model.label !== model.id ? `${model.label}（${model.id}）` : model.id;
      modelSelect.appendChild(option);
    });
    const customOption = document.createElement("option");
    customOption.value = CUSTOM;
    customOption.textContent = "自定义模型 ID…";
    modelSelect.appendChild(customOption);

    let selectValue;
    if (desired && models.some((model) => model.id === desired)) {
      selectValue = desired;
    } else if (!desired && models.length) {
      selectValue = models[0].id;
    } else {
      selectValue = CUSTOM;
    }
    modelSelect.value = selectValue;
    if (selectValue === CUSTOM) {
      customModel.value = desired;
      customModel.classList.remove("hidden");
    } else {
      customModel.value = "";
      customModel.classList.add("hidden");
    }
  }

  function currentModelValue() {
    if (modelSelect.value === CUSTOM) return customModel.value.trim();
    return modelSelect.value.trim();
  }

  function updateProviderNote() {
    const provider = currentProvider();
    providerNote.textContent = provider && provider.note ? provider.note : "";
    if (provider && provider.docs_url) {
      providerDocs.href = provider.docs_url;
      providerDocs.textContent = provider.id === "ollama" ? "打开 Ollama 文档" : "获取 API Key / 查看文档";
      providerDocs.classList.remove("hidden");
    } else {
      providerDocs.classList.add("hidden");
    }
  }

  function fillSettings(data) {
    if (Array.isArray(data.providers) && data.providers.length) {
      providers = data.providers;
    }
    renderProviderOptions();
    const base = data.base_url || "";
    baseUrl.value = base;
    const matched = findProviderForBase(base);
    providerSelect.value = matched ? matched.id : "custom";
    liveModels = [];
    updateModelOptions(data.model || "");
    updateProviderNote();

    timeout.value = data.timeout === undefined || data.timeout === null ? "" : data.timeout;
    readTimeout.value =
      data.read_timeout === undefined || data.read_timeout === null ? "" : data.read_timeout;
    maxTokens.value =
      data.max_tokens === undefined || data.max_tokens === null ? "" : data.max_tokens;
    temperature.value =
      data.temperature === undefined || data.temperature === null ? "" : data.temperature;
    keyStatus.textContent = data.api_key_configured
      ? "已配置（" + (data.api_key_hint || "已保存") + "）"
      : "尚未配置";
    apiKey.placeholder = data.api_key_configured
      ? "留空则保持当前已保存的密钥"
      : "输入你的 API Key";
    apiKey.value = "";
    if (data.storage_dir) storageDir.textContent = data.storage_dir;
  }

  function collectPayload() {
    const payload = {
      base_url: baseUrl.value.trim(),
      model: currentModelValue(),
    };
    if (apiKey.value.trim()) payload.api_key = apiKey.value.trim();
    const numbers = {
      timeout: timeout.value,
      read_timeout: readTimeout.value,
      max_tokens: maxTokens.value,
      temperature: temperature.value,
    };
    Object.entries(numbers).forEach(([key, value]) => {
      if (value !== "" && value !== null && value !== undefined) {
        const num = Number(value);
        if (Number.isFinite(num)) payload[key] = num;
      }
    });
    return payload;
  }

  async function loadQuota() {
    if (!quotaNote || !QwQCommon.fetchAuthStatus) return;
    try {
      const data = await QwQCommon.fetchAuthStatus();
      if (!data.auth_enabled || !data.user || !data.user.quota || !data.user.usage_today) return;
      const quota = data.user.quota;
      const usage = data.user.usage_today;
      quotaNote.textContent =
        "今日用量：生成 " + usage.generations + "/" + quota.daily_generations +
        " · 运行 " + usage.runs + "/" + quota.daily_runs +
        " · 最多保存工作流 " + quota.max_workflows + " 个";
    } catch (err) {
      // The quota line is optional; settings still work without it.
    }
  }

  async function loadSettings() {
    try {
      const res = await fetch("/api/settings", { cache: "no-store" });
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        showMessage(data.error || `读取设置失败（HTTP ${res.status}）`);
        return;
      }
      fillSettings(data);
    } catch (err) {
      showMessage(err && err.message ? err.message : String(err));
    } finally {
      QwQCommon.refreshModeBadge();
    }
  }

  providerSelect.addEventListener("change", () => {
    const provider = currentProvider();
    if (provider && provider.base_url) baseUrl.value = provider.base_url;
    liveModels = [];
    const providerModels = provider && Array.isArray(provider.models) ? provider.models : [];
    updateModelOptions(providerModels.length ? providerModels[0].id : "");
    updateProviderNote();
    clearMessage();
  });

  baseUrl.addEventListener("change", () => {
    const matched = findProviderForBase(baseUrl.value);
    if (matched && matched.id !== providerSelect.value) {
      providerSelect.value = matched.id;
      liveModels = [];
      const previous = currentModelValue();
      updateModelOptions(previous);
      updateProviderNote();
    }
  });

  modelSelect.addEventListener("change", () => {
    if (modelSelect.value === CUSTOM) {
      customModel.classList.remove("hidden");
      customModel.focus();
    } else {
      customModel.classList.add("hidden");
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearMessage();
    saveBtn.disabled = true;
    try {
      const response = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectPayload()),
      });
      const data = await response.json();
      if (!response.ok || data.ok === false) {
        showMessage(data.error || `保存失败（HTTP ${response.status}）`);
        return;
      }
      fillSettings(data);
      showMessage(data.message || "设置已保存", "ok");
      QwQCommon.refreshModeBadge();
    } catch (err) {
      showMessage(err && err.message ? err.message : String(err));
    } finally {
      saveBtn.disabled = false;
    }
  });

  testBtn.addEventListener("click", async () => {
    clearMessage();
    testBtn.disabled = true;
    hint.textContent = "正在测试连接并获取模型列表…";
    try {
      const payload = collectPayload();
      const response = await fetch("/api/settings/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json();
      if (!response.ok || data.ok === false) {
        showMessage(data.error || `连接失败（HTTP ${response.status}）`);
      } else {
        const fetched = Array.isArray(data.models) ? data.models : [];
        if (fetched.length) {
          liveModels = fetched;
          updateModelOptions(currentModelValue());
        }
        const suffix = fetched.length ? `，已更新模型选项（${fetched.length} 个）` : "";
        showMessage((data.message || "连接成功") + suffix, "ok");
      }
    } catch (err) {
      showMessage(err && err.message ? err.message : String(err));
    } finally {
      testBtn.disabled = false;
      hint.textContent = "";
    }
  });

  loadSettings();
  loadQuota();
})();
