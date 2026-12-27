(function () {
  "use strict";

  async function fetchHealth() {
    const res = await fetch("/api/health", { cache: "no-store" });
    if (!res.ok) throw new Error("health request failed");
    return res.json();
  }

  async function refreshModeBadge() {
    const el = document.getElementById("modeBadge");
    try {
      const data = await fetchHealth();
      if (el) {
        if (data.mode === "llm") {
          el.textContent = "LLM · " + (data.model || "unknown");
          el.className = "mode ok";
        } else {
          el.textContent = "离线演示模式";
          el.className = "mode warn";
        }
      }
      return data;
    } catch (err) {
      if (el) {
        el.textContent = "服务不可用";
        el.className = "mode warn";
      }
      return null;
    }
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

  async function readSseStream(res, onFrame) {
    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buffer += decoder.decode(chunk.value, { stream: true });
      let index;
      while ((index = buffer.indexOf("\n\n")) >= 0) {
        onFrame(buffer.slice(0, index));
        buffer = buffer.slice(index + 2);
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) onFrame(buffer);
  }

  async function fetchAuthStatus() {
    const res = await fetch("/api/auth/status", { cache: "no-store" });
    if (!res.ok) throw new Error("auth status request failed");
    return res.json();
  }

  async function setupAccountUI() {
    const nav = document.querySelector(".topnav");
    if (!nav) return;
    let status;
    try {
      status = await fetchAuthStatus();
    } catch (err) {
      return;
    }
    if (!status.auth_enabled) return;
    if (!status.authenticated || !status.user) {
      window.location.href = "/login";
      return;
    }
    const user = status.user;
    if (user.role === "owner" && !nav.querySelector('a[href="/admin"]')) {
      const admin = document.createElement("a");
      admin.href = "/admin";
      admin.textContent = "管理";
      nav.appendChild(admin);
    }
    if (!nav.querySelector(".nav-user")) {
      const who = document.createElement("span");
      who.className = "nav-user";
      who.textContent = user.username;
      if (user.quota && user.usage_today) {
        who.title =
          "今日生成 " +
          user.usage_today.generations +
          "/" +
          user.quota.daily_generations +
          " · 运行 " +
          user.usage_today.runs +
          "/" +
          user.quota.daily_runs;
      }
      nav.appendChild(who);
    }
    if (!nav.querySelector(".nav-logout")) {
      const logout = document.createElement("button");
      logout.type = "button";
      logout.className = "nav-logout";
      logout.textContent = "退出";
      logout.addEventListener("click", async () => {
        try {
          await fetch("/api/auth/logout", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: "{}",
          });
        } catch (err) {
          // Redirect anyway; the server will decide whether a session remains.
        }
        try {
          sessionStorage.removeItem("qwq.draft");
        } catch (err) {
          // Ignore storage access errors.
        }
        window.location.href = "/login";
      });
      nav.appendChild(logout);
    }
  }

  const VALIDATION_MESSAGES = {
    SCHEMA_REQUIRED: "缺少了必要的内容（比如节点、连线或名称）",
    SCHEMA_TYPE: "有内容格式不对",
    SCHEMA_ADDITIONAL_PROPERTY: "出现了一些不认识的字段",
    SCHEMA_ENUM: "某个选项不在允许范围内",
    SCHEMA_MIN_ITEMS: "需要的内容数量不够",
    SCHEMA_MIN_LENGTH: "有一段内容太短了",
    SCHEMA_MINIMUM: "有一个数值太小了",
    DUPLICATE_NODE_ID: "有两个步骤用了相同的名字",
    UNKNOWN_CONNECTION_SOURCE: "有一条线找不到起点",
    UNKNOWN_CONNECTION_TARGET: "有一条线找不到终点",
    SELF_LOOP: "有一个步骤自己连回了自己",
    CYCLE_DETECTED: "步骤之间的线绕成了圈，没办法按顺序执行",
    DISCONNECTED_GRAPH: "有些步骤没有连进主流程",
    MISSING_BRANCH_LABEL: "条件步骤没有说明两个分支怎么走",
    DUPLICATE_BRANCH_LABEL: "条件步骤的两个分支用了同一个名字",
    DUPLICATE_INPUT_NAME: "输入项有重名",
    DUPLICATE_OUTPUT_NAME: "输出项有重名",
  };

  function formatMoney(amount, currency) {
    if (amount === null || amount === undefined || !Number.isFinite(Number(amount))) return "费用未定价";
    const value = Number(amount);
    const symbol = currency === "USD" ? "$" : currency === "CNY" ? "¥" : "";
    const digits = Math.abs(value) >= 1 ? 2 : Math.abs(value) >= 0.01 ? 4 : 6;
    return symbol + value.toFixed(digits);
  }

  function usageSentence(usage) {
    if (!usage || !Number.isFinite(Number(usage.calls)) || Number(usage.calls) <= 0) return "";
    const parts = ["本次已发生 " + usage.calls + " 次 AI 调用"];
    const currencies = Object.entries(usage.cost_by_currency || {});
    if (currencies.length) {
      parts.push("参考费用 " + currencies.map(([currency, amount]) => formatMoney(amount, currency)).join(" + "));
    } else if (Number(usage.unknown_price_calls) > 0) {
      parts.push("该模型未内置参考价");
    }
    return parts.join("，");
  }

  function baseFailure(raw, options) {
    return {
      title: "生成没有完成",
      message: "这次没有成功。可以再试一次；如果一直失败，请检查 API 设置，或联系管理员。",
      points: [],
      detail: String(raw || "").trim(),
      usageLine: usageSentence(options && options.usage),
    };
  }

  function explainValidation(validation, raw, options) {
    const points = [];
    const seen = new Set();
    const issues = Array.isArray(validation && validation.errors) ? validation.errors : [];
    for (const issue of issues) {
      const code = issue && issue.code;
      const text = VALIDATION_MESSAGES[code] || "还有一处格式没有达到要求";
      if (!seen.has(text)) {
        seen.add(text);
        points.push(text);
      }
    }
    const kept = points.slice(0, 4);
    if (points.length > kept.length) kept.push("还有 " + (points.length - kept.length) + " 处问题");
    const tries = Number(options && options.attempts);
    const retryHint = tries > 1 ? "模型已经自动重试过，但" : "这次";
    return {
      title: "工作流还没生成完整",
      message: retryHint + "给出的结构还达不到可运行的要求。可以再生成一次，或者把需求写得更具体一点。",
      points: kept,
      detail: JSON.stringify({ error: raw || "", validation: validation || null }, null, 2),
      usageLine: usageSentence(options && options.usage),
    };
  }

  function explainFailure(rawMessage, options) {
    options = options || {};
    const raw = String(rawMessage || "").trim();
    if (options.validation && options.validation.is_valid === false) {
      return explainValidation(options.validation, raw, options);
    }
    if (!raw) return baseFailure(raw, options);
    const text = raw.toLowerCase();
    const fail = (title, message) => {
      const result = baseFailure(raw, options);
      result.title = title;
      result.message = message;
      return result;
    };

    if (/今日(.{0,6})配额已用完|今日(生成|运行)次数已用完/.test(raw)) {
      return fail("今天的次数用完了", raw + "。明天会自动恢复，或请管理员调整你的额度。");
    }
    if (/请先登录|login_required|登录已过期|未登录/.test(text)) {
      return fail("登录状态过期了", "请刷新页面重新登录一下，再继续操作。");
    }
    if (/账号不可用|账号.*停用|account.*disabled/.test(text)) {
      return fail("账号暂时不能使用", "这个账号可能被管理员停用了。请联系管理员确认。");
    }
    if (/api[_ -]?key.*(为空|没有|未配置|缺失)|请先填写 ?api ?key|未配置.*key|missing.*api.*key|llmconfigurationerror/.test(text)) {
      return fail("还没有配置 API Key", "请先去「API 设置」填上你的 API Key，再回来生成工作流。");
    }
    if (/401|403|unauthorized|forbidden|invalid api key|api key.*(不匹配|无效)|权限不足|没有权限/.test(text)) {
      return fail("API Key 没有通过验证", "你填写的 Key 可能不正确、已过期，或者和当前服务商不匹配。请到「API 设置」检查 Key 和服务商后重试。");
    }
    if (/404|not found|模型.*不存在|模型.*找不到|model.*not found|接口不存在/.test(text)) {
      return fail("找不到这个模型", "这个模型可能已经下线，或者当前服务商不支持。请到「API 设置」重新选择模型，或确认服务地址是否正确。");
    }
    if (/context length|maximum context|context.*too long|上下文.*太长|prompt.*too long/.test(text)) {
      return fail("内容太长了", "可以缩短一下需求，或者换一个支持更长内容的模型再试。");
    }
    if (/finish_reason.*length|回复.*截断|truncated/.test(text)) {
      return fail("模型还没写完就停了", "这次回复被截断了。可以把需求拆小一点再试，或在 API 设置里调大最大输出长度。");
    }
    if (/429|rate.?limit|too many requests|请求过于频繁|限流/.test(text)) {
      return fail("模型服务现在太忙了", "服务商暂时限制了请求。请稍等一会儿再试；如果一直这样，检查一下服务商账户的余额或调用额度。");
    }
    if (/余额|欠费|额度不足|用量额度|insufficient.*(quota|balance)|billing/.test(text)) {
      return fail("模型的用量可能不够了", "请到模型服务商的控制台看看余额或额度。如果额度没问题，再试一次。");
    }
    if (/timeout|timed out|超时/.test(text)) {
      return fail("等待模型回复超时", "可能是网络比较慢，或者模型那边排队。请稍等片刻再试一次。");
    }
    if (/failed to fetch|networkerror|network error|name or service not known|nodename nor servname|temporary failure in name resolution|getaddrinfo|enotfound|connection refused|ssl|certificate|无法连接|连接失败|connect(ion)? (failed|reset|refused)|econnrefused/.test(text)) {
      return fail("连不上模型服务", "请检查网络是否正常，以及「API 设置」里的服务地址是否正确。如果你在使用代理或 VPN，也可以先关掉再试试。");
    }
    if (/invalid json|json parse|parse failed|malformed|格式不对|不是合法 json|no json object found|invalid.*response/.test(text)) {
      return fail("模型的回复格式不对", "模型这次没有按工作流格式返回内容。可以再生成一次，或者把需求说得更具体一些。");
    }
    if (/empty content|empty response|返回为空|没有内容/.test(text)) {
      return fail("模型没有返回内容", "可以再试一次；如果一直这样，换一个模型或检查服务商状态。");
    }
    if (/stream ended without|stream.*中断|connection.*closed|流式.*断开/.test(text)) {
      return fail("模型的回复中途断了", "网络或模型服务可能不稳定。请再试一次。");
    }
    if (/400|invalid parameter|unsupported|not supported|max_tokens|temperature|stream_options|参数.*(错误|不支持)/.test(text)) {
      return fail("当前模型不接受这些设置", "可以到「API 设置」里恢复默认参数，或者换一个模型再试。");
    }
    if (/500|502|503|504|server error|内部错误|服务暂时不可用/.test(text)) {
      return fail("服务暂时出了点问题", "这不是你的操作问题。请稍等一会儿再试；如果一直失败，把技术详情发给管理员。");
    }
    if (/workflow is invalid|工作流.*无效|validation.*fail/.test(text)) {
      return fail("工作流没有通过检查", "模型给出的结构还不太正确。可以再生成一次，或者把需求写得更具体一些。");
    }
    return baseFailure(raw, options);
  }

  function renderFailure(element, rawMessage, options) {
    if (!element) return;
    const info = explainFailure(rawMessage, options || {});
    element.replaceChildren();
    const title = document.createElement("div");
    title.className = "banner-title";
    title.textContent = info.title;
    element.appendChild(title);
    if (info.message) {
      const message = document.createElement("div");
      message.className = "failure-message";
      message.textContent = info.message;
      element.appendChild(message);
    }
    if (Array.isArray(info.points) && info.points.length) {
      const list = document.createElement("ul");
      info.points.forEach((point) => {
        const item = document.createElement("li");
        item.textContent = point;
        list.appendChild(item);
      });
      element.appendChild(list);
    }
    if (info.usageLine) {
      const usage = document.createElement("div");
      usage.className = "failure-usage";
      usage.textContent = info.usageLine;
      element.appendChild(usage);
    }
    if (info.detail) {
      const details = document.createElement("details");
      details.className = "failure-details";
      const summary = document.createElement("summary");
      summary.textContent = "技术详情（给管理员排查用）";
      const pre = document.createElement("pre");
      pre.textContent = info.detail;
      details.appendChild(summary);
      details.appendChild(pre);
      element.appendChild(details);
    }
    element.classList.remove("hidden");
  }

  function clearFailure(element) {
    if (!element) return;
    element.replaceChildren();
    element.textContent = "";
    element.classList.add("hidden");
  }

  window.QwQCommon = {
    fetchHealth: fetchHealth,
    refreshModeBadge: refreshModeBadge,
    fetchAuthStatus: fetchAuthStatus,
    setupAccountUI: setupAccountUI,
    parseSseFrame: parseSseFrame,
    readSseStream: readSseStream,
    renderFailure: renderFailure,
    clearFailure: clearFailure,
    explainFailure: explainFailure,
    usageSentence: usageSentence,
    formatMoney: formatMoney,
  };

  document.addEventListener("DOMContentLoaded", setupAccountUI);
})();
