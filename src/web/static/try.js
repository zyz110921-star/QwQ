/* QwQ trial page: run a generated draft, review results, then save or discard. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const emptyState = $("emptyState");
  const tryContent = $("tryContent");
  const wfName = $("wfName");
  const wfDesc = $("wfDesc");
  const wfRequirement = $("wfRequirement");
  const meta = $("meta");
  const jsonView = $("jsonView");
  const graphContainer = $("graphContainer");
  const legend = $("legend");
  const runInputs = $("runInputs");
  const runBtn = $("runBtn");
  const runHint = $("runHint");
  const runBanner = $("runBanner");
  const runOutputs = $("runOutputs");
  const runTimeline = $("runTimeline");
  const runMeta = $("runMeta");
  const saveBtn = $("saveBtn");
  const exportHtmlBtn = $("exportHtmlBtn");
  const saveBanner = $("saveBanner");
  const errorBanner = $("errorBanner");
  const nodeEditorEmpty = $("nodeEditorEmpty");
  const nodeForm = $("nodeForm");
  const editorType = $("editorType");
  const editorTitle = $("editorTitle");
  const editorId = $("editorId");
  const editName = $("editName");
  const editComment = $("editComment");
  const editConfigFields = $("editConfigFields");
  const editValidation = $("editValidation");
  const applyNodeBtn = $("applyNodeBtn");
  const cancelNodeBtn = $("cancelNodeBtn");
  const deleteNodeBtn = $("deleteNodeBtn");
  const addNodeBtn = $("addNodeBtn");
  const newNodeType = $("newNodeType");
  const connectionList = $("connectionList");
  const connectionTarget = $("connectionTarget");
  const connectionLabel = $("connectionLabel");
  const addConnectionBtn = $("addConnectionBtn");
  const validationBadge = $("validationBadge");
  const nodeRunInfo = $("nodeRunInfo");
  const nodeRawConfig = $("nodeRawConfig");

  let draft = null;
  let currentWorkflow = null;
  let runInputDefs = [];
  let selectedNodeId = null;
  let editorNodeId = null;
  let graphStatuses = null;
  let lastRunUsage = null;
  let issueNodeHighlight = null;
  let lastValidationErrors = [];
  let mcpServersInfo = null;
  let mcpServersLoading = null;
  const mcpToolsCache = {};
  let lastNodeResults = null;

  function readDraft() {
    try {
      const raw = sessionStorage.getItem("qwq.draft");
      return raw ? JSON.parse(raw) : null;
    } catch (err) {
      return null;
    }
  }

  function showEmpty() {
    emptyState.classList.remove("hidden");
    tryContent.classList.add("hidden");
  }

  function showError(message) {
    errorBanner.textContent = message;
    errorBanner.classList.remove("hidden");
  }

  function clearError() {
    errorBanner.textContent = "";
    errorBanner.classList.add("hidden");
  }

  function showRunBanner(message, kind) {
    runBanner.textContent = message;
    runBanner.className = "banner" + (kind === "warn" ? " warn" : "");
    runBanner.classList.remove("hidden");
  }

  function hideRunBanner() {
    runBanner.textContent = "";
    runBanner.classList.add("hidden");
  }

  function showSaveBanner(message) {
    saveBanner.innerHTML = "";
    const text = document.createElement("span");
    text.textContent = message;
    saveBanner.appendChild(text);
    const link = document.createElement("a");
    link.href = "/workflows";
    link.textContent = " 查看我的工作流";
    saveBanner.appendChild(link);
    saveBanner.classList.remove("hidden");
  }

  function truncate(str, max) {
    const s = String(str);
    return s.length > max ? s.slice(0, max - 1) + "…" : s;
  }

  function moneyText(amount, currency) {
    if (amount === null || amount === undefined || !Number.isFinite(Number(amount))) {
      return "费用未定价";
    }
    const value = Number(amount);
    const symbol = currency === "USD" ? "$" : currency === "CNY" ? "¥" : "";
    const digits = Math.abs(value) >= 1 ? 2 : Math.abs(value) >= 0.01 ? 4 : 6;
    return symbol + value.toFixed(digits);
  }

  function costSentence(usage) {
    if (!usage || !Number.isFinite(Number(usage.calls)) || Number(usage.calls) <= 0) return "";
    const parts = ["共 " + usage.calls + " 次 AI 调用"];
    const entries = Object.entries(usage.cost_by_currency || {});
    if (entries.length) {
      parts.push(
        "参考费用 " + entries.map(([currency, amount]) => moneyText(amount, currency)).join(" + ")
      );
    } else if (Number(usage.unknown_price_calls) > 0) {
      parts.push("该模型未内置参考价");
    }
    if (usage.estimated) parts.push("部分用量为文字估算");
    return parts.join(" · ");
  }

  function renderCostBlock(title, usage) {
    if (!usage || !usage.calls) return null;
    const block = document.createElement("div");
    block.className = "cost-block";
    const head = document.createElement("div");
    head.className = "cost-block-head";
    const titleEl = document.createElement("span");
    titleEl.className = "cost-block-title";
    titleEl.textContent = title;
    const summaryEl = document.createElement("span");
    summaryEl.className = "cost-summary";
    summaryEl.textContent = costSentence(usage);
    head.appendChild(titleEl);
    head.appendChild(summaryEl);
    block.appendChild(head);
    const list = document.createElement("ol");
    list.className = "cost-list";
    (usage.records || []).forEach((call, index) => {
      const item = document.createElement("li");
      item.className = "cost-item";
      const left = document.createElement("span");
      left.className = "cost-item-label";
      const model = call.model ? " · " + call.model : "";
      left.textContent = "第 " + (index + 1) + " 次 · " + (call.label || "AI 调用") + model;
      const right = document.createElement("span");
      right.className = "cost-item-amount";
      const usageText = "输入约 " + (call.input_chars || 0) + " 字 / 输出约 " + (call.output_chars || 0) + " 字";
      let costText;
      if (call.free) {
        costText = "本机模型，无 API 费用";
      } else if (call.cost === null || call.cost === undefined) {
        costText = "单价未内置，以服务商账单为准";
      } else {
        costText = "约 " + moneyText(call.cost, call.currency) + (call.estimated ? "（估算）" : "");
      }
      right.textContent = usageText + " · " + costText;
      item.appendChild(left);
      item.appendChild(right);
      list.appendChild(item);
    });
    block.appendChild(list);
    return block;
  }

  function renderAiCosts() {
    if (!aiCostPanel || !aiCostBody) return;
    const generationUsage = draft && draft.ai_usage;
    aiCostBody.innerHTML = "";
    const generation = renderCostBlock("生成本工作流", generationUsage);
    const run = renderCostBlock("试运行", lastRunUsage);
    if (!generation && !run) {
      aiCostPanel.classList.add("hidden");
      return;
    }
    if (generation) aiCostBody.appendChild(generation);
    if (run) aiCostBody.appendChild(run);
    const note = document.createElement("p");
    note.className = "cost-note";
    note.textContent = "费用按内置参考价估算；实际账单以模型服务商为准。";
    aiCostBody.appendChild(note);
    aiCostPanel.classList.remove("hidden");
  }

  function renderGraph(statuses) {
    graphStatuses = statuses || null;
    const effective = graphStatuses || issueNodeHighlight;
    QwQGraph.render(graphContainer, currentWorkflow, effective, {
      selectedId: selectedNodeId,
      onSelect: selectNode,
      positions: (draft && draft.layout) || {},
      onNodeMove: moveNode,
    });
  }

  function mapIssueToNodeIds(issue) {
    const ids = [];
    const nodes = (currentWorkflow && currentWorkflow.nodes) || [];
    const conns = (currentWorkflow && currentWorkflow.connections) || [];
    const path = (issue && issue.path) || "";
    let match = /^\/nodes\/(\d+)/.exec(path);
    if (match) {
      const node = nodes[Number(match[1])];
      if (node && node.id) ids.push(node.id);
      return ids;
    }
    match = /^\/connections\/(\d+)/.exec(path);
    if (match) {
      const conn = conns[Number(match[1])];
      if (conn && conn.source) ids.push(conn.source);
      if (conn && conn.target) ids.push(conn.target);
    }
    return ids;
  }

  function updateIssueHighlight(validation) {
    issueNodeHighlight = null;
    lastValidationErrors = [];
    if (!validation || validation.is_valid) return;
    lastValidationErrors = Array.isArray(validation.errors) ? validation.errors : [];
    const ids = new Set();
    lastValidationErrors.forEach((issue) => {
      mapIssueToNodeIds(issue).forEach((id) => ids.add(id));
    });
    if (ids.size) {
      issueNodeHighlight = {};
      ids.forEach((id) => {
        issueNodeHighlight[id] = "failed";
      });
    }
  }

  function moveNode(nodeId, position) {
    if (!draft) return;
    draft.layout = draft.layout && typeof draft.layout === "object" ? draft.layout : {};
    draft.layout[nodeId] = { x: Math.round(position.x), y: Math.round(position.y) };
    persistDraft();
    renderGraph(graphStatuses);
  }

  function showEditorBanner(message, kind) {
    editValidation.textContent = message;
    editValidation.className = "banner" + (kind ? " " + kind : "");
    editValidation.classList.remove("hidden");
  }

  function clearEditorBanner() {
    editValidation.textContent = "";
    editValidation.classList.add("hidden");
  }

  function makeField(id, labelText, control, descText) {
    const field = document.createElement("div");
    field.className = "field";
    const label = document.createElement("label");
    label.htmlFor = id;
    label.textContent = labelText;
    field.appendChild(label);
    field.appendChild(control);
    if (descText) {
      const desc = document.createElement("div");
      desc.className = "desc";
      desc.textContent = descText;
      field.appendChild(desc);
    }
    return field;
  }

  function fieldInput(id, value, placeholder) {
    const el = document.createElement("input");
    el.type = "text";
    el.id = id;
    el.value = value || "";
    el.placeholder = placeholder || "";
    return el;
  }

  function fieldTextarea(id, value, rows, placeholder) {
    const el = document.createElement("textarea");
    el.id = id;
    el.rows = rows;
    el.value = value || "";
    el.placeholder = placeholder || "";
    return el;
  }

  function fieldSelect(id, options, value) {
    const el = document.createElement("select");
    el.id = id;
    options.forEach(([optionValue, label]) => {
      const option = document.createElement("option");
      option.value = optionValue;
      option.textContent = label;
      el.appendChild(option);
    });
    if (value && !options.some(([optionValue]) => optionValue === value)) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value + " · 自定义";
      el.appendChild(option);
    }
    el.value = value;
    return el;
  }

  function loadMcpServers(force) {
    if (!force && mcpServersInfo) return Promise.resolve(mcpServersInfo);
    if (mcpServersLoading) return mcpServersLoading;
    mcpServersLoading = fetch("/api/mcp/servers")
      .then((res) => res.json())
      .then((data) => {
        if (data && data.ok) mcpServersInfo = data;
        else mcpServersInfo = { mcp_enabled: false, servers: [], error: (data && data.error) || "加载 MCP 服务列表失败" };
        return mcpServersInfo;
      })
      .catch(() => {
        mcpServersInfo = { mcp_enabled: false, servers: [], error: "无法连接 MCP 服务列表接口" };
        return mcpServersInfo;
      })
      .finally(() => { mcpServersLoading = null; });
    return mcpServersLoading;
  }

  function schemaHintText(tool) {
    if (!tool) return "";
    const schema = tool.inputSchema && typeof tool.inputSchema === "object" ? tool.inputSchema : {};
    const props = schema.properties && typeof schema.properties === "object" ? schema.properties : {};
    const required = Array.isArray(schema.required) ? schema.required : [];
    const lines = ["参数 schema（inputSchema）："];
    const keys = Object.keys(props);
    if (!keys.length) lines.push("（无参数说明）");
    keys.forEach((k) => {
      const p = props[k] && typeof props[k] === "object" ? props[k] : {};
      const reqText = required.indexOf(k) !== -1 ? "必填" : "可选";
      lines.push(`- ${k}（${p.type || "any"}，${reqText}）${p.description ? "：" + p.description : ""}`);
    });
    return lines.join("\n");
  }

  function renderMcpEditor(node, config, mcpEnabled) {
    const box = document.createElement("div");
    box.id = "edit-mcp-box";
    box.className = "mcp-editor";

    const servers = (mcpServersInfo && Array.isArray(mcpServersInfo.servers)) ? mcpServersInfo.servers : [];
    const serverOptions = servers.map((s) => [s.name, `${s.name} — ${s.description || s.name}`]);
    if (!serverOptions.length) serverOptions.push(["local_tools", "local_tools（默认演示服务）"]);
    const currentServer = config.mcp_server || serverOptions[0][0];
    const serverSelect = fieldSelect("edit-mcp-server", serverOptions, currentServer);
    box.appendChild(makeField("edit-mcp-server", "MCP 服务（mcp_server）", serverSelect, "选择外部 MCP 服务（来源于 /api/mcp/servers）。"));

    const toolRow = document.createElement("div");
    toolRow.className = "row";
    const toolSelect = fieldSelect("edit-mcp-tool", [], config.mcp_tool || "");
    const fetchBtn = document.createElement("button");
    fetchBtn.type = "button";
    fetchBtn.id = "edit-mcp-fetch-tools";
    fetchBtn.className = "btn btn-ghost btn-small";
    fetchBtn.textContent = "获取工具列表";
    toolRow.appendChild(toolSelect);
    toolRow.appendChild(fetchBtn);
    box.appendChild(makeField("edit-mcp-tool", "外部工具（mcp_tool）", toolRow, "点击「获取工具列表」从 MCP 服务实时拉取工具并选择。注意不要把工具名填进工具类型。"));

    const schemaHint = document.createElement("div");
    schemaHint.id = "edit-mcp-schema";
    schemaHint.className = "mcp-schema-hint";
    box.appendChild(schemaHint);

    const argsValue = config.arguments !== undefined && config.arguments !== null
      ? JSON.stringify(config.arguments, null, 2)
      : "{}";
    const argsInput = fieldTextarea("edit-mcp-arguments", argsValue, 5, '{"text": "{变量}"}');
    box.appendChild(
      makeField("edit-mcp-arguments", "参数 JSON（arguments）", argsInput, 'JSON 对象；字符串值支持 {变量} 或 {a.b} 点路径占位（取到空值会报错且不重试）。')
    );

    if (!mcpEnabled && mcpServersInfo) {
      const warn = document.createElement("div");
      warn.className = "banner";
      warn.textContent = "管理员未开放成员使用 MCP 本地工具";
      box.appendChild(warn);
    }

    let activeToolSelect = toolSelect;
    function populateTools(preferName, autoFirst) {
      const list = mcpToolsCache[serverSelect.value] || [];
      const opts = list.map((t) => [t.name, `${t.name} — ${(t.description || "").slice(0, 30)}`]);
      let targetVal = preferName !== undefined ? preferName : activeToolSelect.value;
      if (autoFirst && list.length && !list.some((t) => t.name === targetVal)) targetVal = list[0].name;
      const rebuilt = fieldSelect("edit-mcp-tool", opts, targetVal);
      activeToolSelect.replaceWith(rebuilt);
      rebuilt.addEventListener("change", updateSchemaHint);
      updateSchemaHint(rebuilt);
      return rebuilt;
    }
    function updateSchemaHint(sel) {
      const s = sel || activeToolSelect;
      const list = mcpToolsCache[serverSelect.value] || [];
      const found = list.find((t) => t.name === s.value);
      if (found) {
        schemaHint.textContent = `${found.description || "（无说明）"}\n${schemaHintText(found)}`;
      } else {
        schemaHint.textContent = s.value
          ? `当前配置外部工具：${s.value}。点击「获取工具列表」查看它的参数 schema 和可选工具。`
          : "尚未选择外部工具。点击「获取工具列表」加载并选择。";
      }
    }

    toolSelect.addEventListener("change", () => updateSchemaHint(toolSelect));
    serverSelect.addEventListener("change", () => {
      activeToolSelect = populateTools("", true);
      updateSchemaHint(activeToolSelect);
    });
    fetchBtn.addEventListener("click", async () => {
      fetchBtn.disabled = true;
      schemaHint.textContent = "正在从 MCP 服务拉取工具列表（首次启动子进程可能需要几秒）…";
      try {
        const res = await fetch("/api/mcp/tools?server=" + encodeURIComponent(serverSelect.value));
        const data = await res.json();
        if (!res.ok || !data.ok) {
          throw new Error((data && data.error) || `HTTP ${res.status}`);
        }
        mcpToolsCache[serverSelect.value] = Array.isArray(data.tools) ? data.tools : [];
        activeToolSelect = populateTools(activeToolSelect.value, true);
        updateSchemaHint(activeToolSelect);
      } catch (err) {
        schemaHint.textContent = "获取工具列表失败：" + (err && err.message ? err.message : String(err));
      } finally {
        fetchBtn.disabled = false;
      }
    });

    activeToolSelect = populateTools(config.mcp_tool || "", false);
    return box;
  }

  function renderConfigFields(node) {
    editConfigFields.innerHTML = "";
    delete editConfigFields.dataset.promptKey;
    const config = node.config && typeof node.config === "object" ? node.config : {};
    const type = node.type;

    if (type === "llm") {
      const key =
        Object.prototype.hasOwnProperty.call(config, "prompt")
          ? "prompt"
          : Object.prototype.hasOwnProperty.call(config, "prompt_template")
            ? "prompt_template"
            : "prompt";
      editConfigFields.dataset.promptKey = key;
      const prompt = fieldTextarea("edit-llm-prompt", config[key] || "", 4, "告诉模型要做什么");
      editConfigFields.appendChild(
        makeField(
          "edit-llm-prompt",
          "任务提示词",
          prompt,
          "LLM 节点把这条指令和上游变量一起交给模型。可用 {变量} 引用上游输出。"
        )
      );
      return;
    }

    if (type === "tool") {
      const tool = config.tool_name || config.tool || "echo";
      if (!mcpServersInfo) {
        loadMcpServers(false).then(() => {
          if (editorNodeId === node.id) renderConfigFields(node);
        });
      }
      const mcpEnabled = !mcpServersInfo || mcpServersInfo.mcp_enabled !== false;
      const mcpLabel = mcpEnabled ? "mcp · 调用外部 MCP 工具" : "mcp · 调用外部 MCP 工具（未开放）";
      const toolSelect = fieldSelect(
        "edit-tool-name",
        [
          ["echo", "echo · 回显上游数据"],
          ["now", "now · 生成当前时间"],
          ["calculator", "calculator · 计算表达式"],
          ["json_pick", "json_pick · 按路径取值"],
          ["http_get", "http_get · GET 请求"],
          ["mcp", mcpLabel],
        ],
        tool
      );
      const mcpOpt = toolSelect.querySelector('option[value="mcp"]');
      if (mcpOpt && !mcpEnabled) mcpOpt.disabled = true;
      editConfigFields.appendChild(
        makeField("edit-tool-name", "工具类型", toolSelect, "选择工具后只会用到下方对应的参数。")
      );
      const expressionField = makeField(
        "edit-tool-expression",
        "表达式",
        fieldInput("edit-tool-expression", config.expression || "", "例如 len(items) > 0 或 1 + 2"),
        "calculator 使用这个表达式计算结果。"
      );
      const pathField = makeField(
        "edit-tool-path",
        "取值路径",
        fieldInput("edit-tool-path", config.path || "", "例如 data.items.0"),
        "json_pick 使用点路径从上游数据中取值。"
      );
      const urlField = makeField(
        "edit-tool-url",
        "请求 URL",
        fieldInput("edit-tool-url", config.url || "", "例如 https://example.com/data"),
        "http_get 会请求这个地址，可用 {变量} 插入上游数据。"
      );
      const mcpEditor = renderMcpEditor(node, config, mcpEnabled);
      editConfigFields.appendChild(expressionField);
      editConfigFields.appendChild(pathField);
      editConfigFields.appendChild(urlField);
      editConfigFields.appendChild(mcpEditor);
      const syncToolFields = () => {
        expressionField.classList.toggle("hidden", toolSelect.value !== "calculator");
        pathField.classList.toggle("hidden", toolSelect.value !== "json_pick");
        urlField.classList.toggle("hidden", toolSelect.value !== "http_get");
        mcpEditor.classList.toggle("hidden", toolSelect.value !== "mcp");
      };
      toolSelect.addEventListener("change", syncToolFields);
      syncToolFields();
      return;
    }

    if (type === "condition") {
      const expression = fieldTextarea(
        "edit-condition-expression",
        config.expression || config.condition || config.check || "",
        2,
        "例如 confidence < 0.8 或 len(items) > 0"
      );
      editConfigFields.appendChild(
        makeField(
          "edit-condition-expression",
          "条件表达式",
          expression,
          "表达式为真走“真分支标签”，否则走“假分支标签”。修改标签时会同步更新该节点的出边标签。"
        )
      );
      const labels = document.createElement("div");
      labels.className = "field-grid";
      labels.appendChild(
        makeField(
          "edit-condition-true-label",
          "真分支标签",
          fieldInput("edit-condition-true-label", config.true_label || "", "例如 pass"),
          ""
        )
      );
      labels.appendChild(
        makeField(
          "edit-condition-false-label",
          "假分支标签",
          fieldInput("edit-condition-false-label", config.false_label || "", "例如 fail"),
          ""
        )
      );
      editConfigFields.appendChild(labels);
      return;
    }

    if (type === "transform") {
      const template = fieldTextarea(
        "edit-transform-template",
        config.template || "",
        3,
        "例如：用户 {name} 的问题是 {question}"
      );
      editConfigFields.appendChild(
        makeField(
          "edit-transform-template",
          "模板",
          template,
          "把上游变量填入 {变量} 或 {{变量}} 占位符，生成输出文本。"
        )
      );
      return;
    }

    if (type === "validation") {
      const expression = fieldTextarea(
        "edit-validation-expression",
        config.expression || "",
        2,
        "例如 len(result) > 0"
      );
      editConfigFields.appendChild(
        makeField(
          "edit-validation-expression",
          "校验表达式",
          expression,
          "运行时必须为真；否则工作流会以校验失败结束。"
        )
      );
      return;
    }

    const note = document.createElement("p");
    note.className = "empty";
    note.textContent = "暂不支持编辑该类型的配置。";
    editConfigFields.appendChild(note);
  }

  function renderNodeRunInfo(node) {
    if (nodeRawConfig) {
      nodeRawConfig.textContent = JSON.stringify(
        node && node.config && typeof node.config === "object" ? node.config : {},
        null,
        2
      );
    }
    if (!nodeRunInfo) return;
    nodeRunInfo.innerHTML = "";
    const result = node && lastNodeResults ? lastNodeResults[node.id] : null;
    if (!result) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "该节点还没有运行记录。";
      nodeRunInfo.appendChild(p);
      return;
    }
    const addLine = (key, value) => {
      const line = document.createElement("div");
      line.className = "run-info-line";
      const k = document.createElement("span");
      k.className = "run-info-key";
      k.textContent = key;
      const v = document.createElement("span");
      v.className = "run-info-val";
      v.textContent = value;
      line.appendChild(k);
      line.appendChild(v);
      nodeRunInfo.appendChild(line);
    };
    const statusLine = document.createElement("div");
    statusLine.className = "run-info-line";
    const statusKey = document.createElement("span");
    statusKey.className = "run-info-key";
    statusKey.textContent = "状态";
    const badge = document.createElement("span");
    badge.className = "status " + (result.status || "pending");
    badge.textContent = result.status || "pending";
    statusLine.appendChild(statusKey);
    statusLine.appendChild(badge);
    nodeRunInfo.appendChild(statusLine);
    if (Array.isArray(result.attempts)) addLine("尝试次数", String(result.attempts.length));
    if (result.branch_taken) addLine("分支", result.branch_taken);
    if (result.error && result.error.message) {
      addLine("错误码", result.error.code || "?");
      addLine("报错原因", result.error.message);
    }
    if (result.skip_reason) addLine("跳过原因", result.skip_reason);
    if (result.outputs && Object.keys(result.outputs).length) {
      let preview = "";
      try {
        preview = JSON.stringify(result.outputs);
      } catch (err) {
        preview = String(result.outputs);
      }
      addLine("输出字段", Object.keys(result.outputs).join("、"));
      const raw = document.createElement("details");
      raw.className = "node-run-raw";
      const summary = document.createElement("summary");
      summary.textContent = "查看该节点原始输出";
      const pre = document.createElement("pre");
      pre.textContent = preview;
      raw.appendChild(summary);
      raw.appendChild(pre);
      nodeRunInfo.appendChild(raw);
    }
  }

  function refreshOpenNodeRunInfo() {
    if (!editorNodeId || !currentWorkflow) return;
    const node = (currentWorkflow.nodes || []).find((n) => n && n.id === editorNodeId);
    if (node) renderNodeRunInfo(node);
  }

  function openNodeEditor(node) {
    editorNodeId = node.id;
    editorType.textContent = (QwQGraph.TYPE_LABELS && QwQGraph.TYPE_LABELS[node.type]) || node.type || "?";
    editorTitle.textContent = node.name || node.id;
    editorId.textContent = node.id;
    editName.value = node.name || "";
    editComment.value = QwQGraph.cleanComment(node.comment || "");
    editComment.placeholder = "例如：" + QwQGraph.describeNode(node);
    renderConfigFields(node);
    renderConnectionList(node);
    renderNodeRunInfo(node);
    const nodeIssues = lastValidationErrors.filter(
      (issue) => mapIssueToNodeIds(issue).indexOf(node.id) !== -1
    );
    if (nodeIssues.length) {
      showEditorBanner(
        "这个节点有 " + nodeIssues.length + " 处参数问题，请修改：\n" +
          nodeIssues.map((issue) => "• " + issue.message).join("\n")
      );
    } else {
      clearEditorBanner();
    }
    nodeForm.classList.remove("hidden");
    nodeEditorEmpty.classList.add("hidden");
  }

  function closeNodeEditor() {
    selectedNodeId = null;
    editorNodeId = null;
    nodeForm.classList.add("hidden");
    nodeEditorEmpty.classList.remove("hidden");
    clearEditorBanner();
    if (currentWorkflow) renderGraph(graphStatuses);
  }

  function selectNode(nodeId) {
    if (!nodeId) {
      closeNodeEditor();
      return;
    }
    const nodes = currentWorkflow && Array.isArray(currentWorkflow.nodes) ? currentWorkflow.nodes : [];
    const node = nodes.find((item) => item && item.id === nodeId);
    if (!node) {
      closeNodeEditor();
      return;
    }
    selectedNodeId = nodeId;
    renderGraph(graphStatuses);
    openNodeEditor(node);
  }

  function readFieldValue(id) {
    const el = document.getElementById(id);
    return el ? String(el.value || "").trim() : "";
  }

  function buildEditedNode() {
    const original = (currentWorkflow && currentWorkflow.nodes || []).find(
      (item) => item && item.id === editorNodeId
    );
    if (!original) return null;
    const candidate = JSON.parse(JSON.stringify(currentWorkflow));
    const target = candidate.nodes.find((item) => item.id === editorNodeId);
    target.name = editName.value.trim();

    const name = target.name;
    const comment = editComment.value.trim();
    if (comment) target.comment = comment;
    else delete target.comment;

    if (!target.config || typeof target.config !== "object") target.config = {};
    const config = target.config;
    const problems = [];
    if (!name) problems.push("模块名称不能为空");

    if (target.type === "llm") {
      const promptKey = editConfigFields.dataset.promptKey || "prompt";
      config[promptKey] = readFieldValue("edit-llm-prompt");
    } else if (target.type === "tool") {
      config.tool_name = readFieldValue("edit-tool-name");
      if (config.tool_name === "calculator") {
        config.expression = readFieldValue("edit-tool-expression");
        if (!config.expression) problems.push("calculator 需要表达式");
      } else if (config.tool_name === "json_pick") {
        config.path = readFieldValue("edit-tool-path");
        if (!config.path) problems.push("json_pick 需要取值路径");
      } else if (config.tool_name === "http_get") {
        config.url = readFieldValue("edit-tool-url");
        if (!config.url) problems.push("http_get 需要请求 URL");
        else if (!/^https?:\/\//i.test(config.url)) problems.push("http_get URL 需要以 http:// 或 https:// 开头");
      } else if (config.tool_name === "mcp") {
        config.mcp_server = readFieldValue("edit-mcp-server");
        config.mcp_tool = readFieldValue("edit-mcp-tool");
        if (mcpServersInfo && !mcpServersInfo.mcp_enabled) {
          problems.push("管理员未开放成员使用 MCP 本地工具");
        }
        if (!config.mcp_server) problems.push("MCP 服务（mcp_server）不能为空");
        if (!config.mcp_tool) problems.push("MCP 外部工具名（mcp_tool）不能为空，请点击「获取工具列表」后选择");
        const rawArgs = readFieldValue("edit-mcp-arguments");
        if (!rawArgs) {
          config.arguments = {};
        } else {
          try {
            const parsed = JSON.parse(rawArgs);
            if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
              problems.push("MCP 参数 arguments 必须是 JSON 对象（字典），不能是数组或标量");
            } else {
              config.arguments = parsed;
            }
          } catch (err) {
            problems.push("MCP 参数 arguments 不是合法 JSON：" + (err && err.message ? err.message : String(err)));
          }
        }
      }
    } else if (target.type === "condition") {
      const oldTrue = config.true_label;
      const oldFalse = config.false_label;
      config.expression = readFieldValue("edit-condition-expression");
      config.true_label = readFieldValue("edit-condition-true-label");
      config.false_label = readFieldValue("edit-condition-false-label");
      if (!config.expression) problems.push("条件表达式不能为空");
      (candidate.connections || []).forEach((conn) => {
        if (conn.source !== target.id) return;
        if (oldTrue && conn.label === oldTrue) conn.label = config.true_label;
        else if (oldFalse && conn.label === oldFalse) conn.label = config.false_label;
      });
      const outgoingLabels = (candidate.connections || [])
        .filter((conn) => conn.source === target.id && conn.label)
        .map((conn) => conn.label);
      if (config.true_label && outgoingLabels.length && !outgoingLabels.includes(config.true_label)) {
        problems.push("真分支标签必须匹配该节点的一条出边标签");
      }
      if (config.false_label && outgoingLabels.length && !outgoingLabels.includes(config.false_label)) {
        problems.push("假分支标签必须匹配该节点的一条出边标签");
      }
    } else if (target.type === "transform") {
      config.template = readFieldValue("edit-transform-template");
    } else if (target.type === "validation") {
      config.expression = readFieldValue("edit-validation-expression");
      if (!config.expression) problems.push("校验表达式不能为空");
    }

    if (problems.length) {
      showEditorBanner(problems.join("；"));
      return null;
    }
    return candidate;
  }

  async function validateCandidate(workflow) {
    const res = await fetch("/api/validate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workflow: workflow }),
    });
    let data;
    try {
      data = await res.json();
    } catch (err) {
      throw new Error(`服务器返回了非 JSON 响应（HTTP ${res.status}）`);
    }
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `校验请求失败（HTTP ${res.status}）`);
    }
    return data.validation || { is_valid: false, errors: [] };
  }

  function validationErrorsText(validation) {
    const nodes = (currentWorkflow && currentWorkflow.nodes) || [];
    const lines = (validation && validation.errors || []).map((issue) => {
      const names = mapIssueToNodeIds(issue)
        .map((id) => {
          const node = nodes.find((n) => n && n.id === id);
          return "「" + (node ? nodeDisplayName(node) : id) + "」";
        })
        .join("");
      return `- ${names} ${issue.message}（${issue.code}）`;
    });
    return "当前工作流校验未通过：\n" + lines.join("\n");
  }

  function setValidationBadge(validation) {
    if (!validation || !validationBadge) return;
    if (validation.is_valid) {
      validationBadge.textContent = "校验通过";
      validationBadge.className = "pill ok";
    } else {
      validationBadge.textContent = "校验未通过";
      validationBadge.className = "pill bad";
    }
  }

  function persistDraft() {
    if (!draft) return;
    try {
      sessionStorage.setItem("qwq.draft", JSON.stringify(draft));
    } catch (err) {
      // The in-memory edits still apply if browser storage is unavailable.
    }
  }

  function applyCandidate(candidate, nodeId) {
    currentWorkflow = candidate;
    selectedNodeId = nodeId || null;
    editorNodeId = nodeId || null;
    saveBtn.textContent = "保存到我的工作流";
    saveBanner.classList.add("hidden");
    if (draft) {
      draft.workflow = candidate;
      persistDraft();
    }
    jsonView.textContent = JSON.stringify(candidate, null, 2);
    graphStatuses = null;
    issueNodeHighlight = null;
    lastValidationErrors = [];
    lastNodeResults = null;
    renderGraph(null);
  }

  async function validateAndReport(candidate, inEditor, successMessage) {
    try {
      const validation = await validateCandidate(candidate);
      setValidationBadge(validation);
      updateIssueHighlight(validation);
      renderGraph(graphStatuses);
      if (validation.is_valid) {
        if (inEditor) showEditorBanner(successMessage || "校验通过", "ok");
        else clearError();
      } else {
        const text = validationErrorsText(validation);
        if (inEditor) {
          const nodeIssues = lastValidationErrors.filter(
            (issue) => mapIssueToNodeIds(issue).indexOf(editorNodeId) !== -1
          );
          showEditorBanner(
            nodeIssues.length
              ? "这个节点有 " + nodeIssues.length + " 处参数问题，请修改：\n" +
                  nodeIssues.map((issue) => "• " + issue.message).join("\n")
              : text
          );
        } else showError(text);
      }
      return validation;
    } catch (err) {
      const text = err && err.message ? err.message : String(err);
      if (inEditor) showEditorBanner(text);
      else showError(text);
      return null;
    }
  }

  function nodeDisplayName(node) {
    return node ? node.name || node.id : "?";
  }

  function nextBranchLabel(node) {
    const connections = Array.isArray(currentWorkflow && currentWorkflow.connections)
      ? currentWorkflow.connections
      : [];
    const used = new Set(
      connections
        .filter((conn) => conn.source === node.id && conn.label)
        .map((conn) => conn.label)
    );
    const config = node.config && typeof node.config === "object" ? node.config : {};
    for (const label of [config.true_label, config.false_label]) {
      if (label && !used.has(label)) return label;
    }
    let index = 1;
    while (used.has("branch_" + index)) index += 1;
    return "branch_" + index;
  }

  function updateConnectionTargets(node) {
    connectionTarget.innerHTML = "";
    const nodes = (currentWorkflow && Array.isArray(currentWorkflow.nodes) ? currentWorkflow.nodes : []).filter(
      (item) => item && item.id !== node.id
    );
    if (!nodes.length) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = "没有其他节点";
      connectionTarget.appendChild(option);
      connectionTarget.disabled = true;
      addConnectionBtn.disabled = true;
    } else {
      connectionTarget.disabled = false;
      addConnectionBtn.disabled = false;
      nodes.forEach((item) => {
        const option = document.createElement("option");
        option.value = item.id;
        option.textContent = `${nodeDisplayName(item)}（${item.id}）`;
        connectionTarget.appendChild(option);
      });
    }
    connectionLabel.placeholder =
      node.type === "condition"
        ? "标签（条件节点可留空，自动生成）"
        : "标签（可选）";
  }

  function renderConnectionList(node) {
    connectionList.innerHTML = "";
    updateConnectionTargets(node);
    const connections = Array.isArray(currentWorkflow && currentWorkflow.connections)
      ? currentWorkflow.connections
      : [];
    const nodeMap = {};
    (currentWorkflow.nodes || []).forEach((item) => {
      if (item && item.id) nodeMap[item.id] = item;
    });
    const related = [];
    connections.forEach((conn, index) => {
      if (conn.source === node.id || conn.target === node.id) related.push({ conn, index });
    });
    if (!related.length) {
      const note = document.createElement("p");
      note.className = "empty connection-empty";
      note.textContent = "还没有连线。在下方选择目标节点并添加。";
      connectionList.appendChild(note);
      return;
    }
    related.forEach(({ conn, index }) => {
      const row = document.createElement("div");
      row.className = "connection-row";
      const text = document.createElement("span");
      text.className = "connection-text";
      if (conn.source === node.id) {
        const target = nodeMap[conn.target];
        text.textContent = "→ " + (target ? nodeDisplayName(target) : conn.target);
      } else {
        const source = nodeMap[conn.source];
        text.textContent = (source ? nodeDisplayName(source) : conn.source) + " → 当前节点";
      }
      const label = document.createElement("span");
      label.className = "connection-label";
      label.textContent = conn.label ? conn.label : "";
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "btn btn-ghost btn-small";
      remove.textContent = "删除";
      remove.addEventListener("click", () => removeConnection(index));
      row.appendChild(text);
      row.appendChild(label);
      row.appendChild(remove);
      connectionList.appendChild(row);
    });
  }

  function removeConnection(index) {
    if (!currentWorkflow) return;
    const candidate = JSON.parse(JSON.stringify(currentWorkflow));
    if (!Array.isArray(candidate.connections) || index < 0 || index >= candidate.connections.length) return;
    candidate.connections.splice(index, 1);
    applyCandidate(candidate, editorNodeId);
    const node = candidate.nodes.find((item) => item.id === editorNodeId);
    if (node) openNodeEditor(node);
    clearError();
    validateAndReport(candidate, !!node, "已删除连线，校验通过。");
  }

  function addConnection() {
    if (!currentWorkflow) return;
    const source = (currentWorkflow.nodes || []).find((item) => item.id === editorNodeId);
    if (!source) return;
    const targetId = connectionTarget.value;
    if (!targetId) return;
    let label = connectionLabel.value.trim();
    if (source.type === "condition" && !label) label = nextBranchLabel(source);
    const connections = Array.isArray(currentWorkflow.connections) ? currentWorkflow.connections : [];
    if (
      connections.some(
        (conn) => conn.source === source.id && conn.target === targetId && (conn.label || "") === label
      )
    ) {
      showEditorBanner("这条连线已经存在。", "warn");
      return;
    }
    if (
      source.type === "condition" &&
      label &&
      connections.some((conn) => conn.source === source.id && conn.label === label)
    ) {
      showEditorBanner("条件节点的出边标签必须唯一，请换一个标签。", "warn");
      return;
    }
    const candidate = JSON.parse(JSON.stringify(currentWorkflow));
    if (!Array.isArray(candidate.connections)) candidate.connections = [];
    const connection = { source: source.id, target: targetId };
    if (label) connection.label = label;
    candidate.connections.push(connection);
    applyCandidate(candidate, source.id);
    const node = candidate.nodes.find((item) => item.id === source.id);
    if (node) openNodeEditor(node);
    clearError();
    validateAndReport(candidate, !!node, "已添加连线，校验通过。");
  }

  const NEW_NODE_NAMES = {
    llm: "LLM 节点",
    tool: "工具节点",
    condition: "条件判断",
    transform: "模板转换",
    validation: "校验节点",
  };
  const NEW_NODE_CONFIGS = {
    llm: { prompt: "" },
    tool: { tool_name: "echo" },
    condition: { expression: "", true_label: "pass", false_label: "fail" },
    transform: { template: "" },
    validation: { expression: "" },
  };

  function addNode() {
    if (!currentWorkflow) return;
    const type = newNodeType.value;
    if (!NEW_NODE_NAMES[type]) return;
    const existing = new Set((currentWorkflow.nodes || []).map((item) => item.id));
    let number = 1;
    let id = type + "_" + number;
    while (existing.has(id)) {
      number += 1;
      id = type + "_" + number;
    }
    const node = {
      id: id,
      type: type,
      name: NEW_NODE_NAMES[type] + " " + number,
      comment: "",
      config: JSON.parse(JSON.stringify(NEW_NODE_CONFIGS[type])),
    };
    const candidate = JSON.parse(JSON.stringify(currentWorkflow));
    if (!Array.isArray(candidate.nodes)) candidate.nodes = [];
    candidate.nodes.push(node);
    clearError();
    applyCandidate(candidate, id);
    openNodeEditor(node);
    validateAndReport(candidate, true, "已添加节点，请填写参数并连接节点。");
  }

  function deleteSelectedNode() {
    if (!currentWorkflow || !editorNodeId) return;
    const node = (currentWorkflow.nodes || []).find((item) => item.id === editorNodeId);
    if (!node) return;
    if ((currentWorkflow.nodes || []).length <= 1) {
      showEditorBanner("至少保留一个节点，不能删除最后一个节点。", "warn");
      return;
    }
    if (!window.confirm(`删除节点「${nodeDisplayName(node)}」及其相关连线？`)) return;
    const candidate = JSON.parse(JSON.stringify(currentWorkflow));
    candidate.nodes = (candidate.nodes || []).filter((item) => item.id !== node.id);
    candidate.connections = (candidate.connections || []).filter(
      (conn) => conn.source !== node.id && conn.target !== node.id
    );
    if (draft && draft.layout) delete draft.layout[node.id];
    clearError();
    applyCandidate(candidate, null);
    closeNodeEditor();
    validateAndReport(candidate, false);
  }

  async function applyNodeEdit(event) {
    event.preventDefault();
    clearError();
    clearEditorBanner();
    const candidate = buildEditedNode();
    if (!candidate) return;
    applyNodeBtn.disabled = true;
    try {
      applyCandidate(candidate, editorNodeId);
      const node = candidate.nodes.find((item) => item.id === editorNodeId);
      if (node) openNodeEditor(node);
      await validateAndReport(candidate, !!node, "已应用修改，校验通过。");
    } catch (err) {
      showEditorBanner(err && err.message ? err.message : String(err));
    } finally {
      applyNodeBtn.disabled = false;
    }
  }

  function renderRunInputs(workflow, prefillText) {
    runInputs.innerHTML = "";
    runInputDefs = (Array.isArray(workflow && workflow.input_schema) ? workflow.input_schema : []).filter(
      (item) => item && typeof item.name === "string" && item.name
    );
    if (!runInputDefs.length) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "该工作流未声明输入，可直接运行。";
      runInputs.appendChild(p);
      return;
    }
    const requiredDef = runInputDefs.find(
      (item) => item && item.required && /^(requirement|user_requirement|query|task|prompt)$/i.test(item.name)
    );
    const prefillValue = String(prefillText || "").trim();
    runInputDefs.forEach((def, index) => {
      const field = document.createElement("div");
      field.className = "field";
      const label = document.createElement("label");
      label.appendChild(document.createTextNode(def.description ? `${def.description}（${def.name}）` : def.name));
      if (def.required) {
        const req = document.createElement("span");
        req.className = "req";
        req.textContent = "*";
        label.appendChild(req);
      }
      field.appendChild(label);

      let input;
      const type = String(def.type || "string").toLowerCase();
      if (type === "boolean") {
        input = document.createElement("select");
        ["", "true", "false"].forEach((value) => {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = value === "" ? "（未设置）" : value;
          input.appendChild(option);
        });
      } else {
        input = document.createElement("input");
        input.type = "text";
        input.placeholder = def.description || "输入值";
        if (requiredDef && requiredDef.name === def.name && prefillValue) {
          input.value = prefillValue;
        }
      }
      input.id = "run-input-" + index;
      field.appendChild(input);

      const desc = document.createElement("div");
      desc.className = "desc";
      desc.textContent = def.description || `类型：${def.type || "string"}`;
      field.appendChild(desc);
      runInputs.appendChild(field);
    });
  }

  function collectRunInputs() {
    const values = {};
    runInputDefs.forEach((def, index) => {
      const el = document.getElementById("run-input-" + index);
      if (!el) return;
      const raw = String(el.value === undefined || el.value === null ? "" : el.value);
      if (raw === "") return;
      const type = String(def.type || "string").toLowerCase();
      if (type === "boolean") {
        values[def.name] = raw === "true";
      } else if (type === "integer" || type === "number") {
        const num = Number(raw);
        values[def.name] = Number.isFinite(num) ? num : raw;
      } else if (type === "object" || type === "array") {
        try {
          values[def.name] = JSON.parse(raw);
        } catch (err) {
          values[def.name] = raw;
        }
      } else {
        values[def.name] = raw;
      }
    });
    return values;
  }

  function renderLessonDocument(outputs) {
    const records = [];
    const visited = new Set();
    const parseJson = (text) => {
      try { return JSON.parse(text); } catch (err) { /* 继续尝试修复模型输出的控制字符。 */ }
      let normalized = "";
      let inString = false;
      let escaped = false;
      // 只转义 JSON 字符串内部的裸换行、回车和 Tab，不改动中文及正文内容。
      for (const char of text) {
        let outputChar = char;
        if (inString && !escaped) {
          if (char === "\n") outputChar = "\\n";
          else if (char === "\r") outputChar = "\\r";
          else if (char === "\t") outputChar = "\\t";
        }
        normalized += outputChar;
        if (char === '"' && !escaped) inString = !inString;
        escaped = char === "\\" && !escaped;
      }
      try { return JSON.parse(normalized); } catch (err) { return null; }
    };
    const collectRecords = (value, depth) => {
      if (depth > 6 || value === null || value === undefined) return;
      if (typeof value === "string") {
        const trimmed = value.trim();
        if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) return;
        const parsed = parseJson(trimmed);
        if (parsed !== null) collectRecords(parsed, depth + 1);
        return;
      }
      if (typeof value !== "object" || visited.has(value)) return;
      visited.add(value);
      if (Array.isArray(value)) {
        value.forEach((item) => collectRecords(item, depth + 1));
        return;
      }
      records.push(value);
      Object.values(value).forEach((item) => collectRecords(item, depth + 1));
    };
    collectRecords(outputs || {}, 0);

    const normalizeText = (value) => {
      let text = String(value || "").replace(/\r\n?/g, "\n").trim();
      // JSON.parse 通常会完成这些转换；这里兜底处理已经双重编码的正文字符串。
      if (!text.includes("\n") && /\\[nrt]/.test(text)) {
        text = text.replace(/\\n/g, "\n").replace(/\\r/g, "\r").replace(/\\t/g, "\t");
      }
      return text.replace(/\\u([\da-f]{4})/gi, (match, hex) => String.fromCharCode(parseInt(hex, 16)));
    };
    const isJsonText = (value) => /^[{[]/.test(value.trim());
    let body = "";
    let title = "";
    records.forEach((record) => {
      Object.entries(record).forEach(([key, value]) => {
        if (typeof value !== "string" || !value.trim()) return;
        const text = normalizeText(value);
        const normalizedKey = key.toLowerCase();
        const isLessonBody = normalizedKey === "lesson_plan" || (
          ["lesson_content", "teaching_design", "document", "content", "markdown", "body"].includes(normalizedKey)
          && /教案|教学设计|教学目标|教学过程|教学重难点/.test(text)
        );
        // 外层字段若仍是一整段 JSON，跳过它，优先使用内层提取出的真正正文。
        if (isLessonBody && !isJsonText(text) && text.length > body.length) body = text;
        if (!title && ["lesson_plan_title", "title"].includes(normalizedKey) && !isJsonText(text)) title = text;
      });
    });
    if (!body.trim() || body.trim() === "null") return false;
    if (!title.trim() || title.startsWith("{") || title.length > 100) {
      const heading = /^#{1,6}\s+([^\n]+)/m.exec(body);
      title = heading ? heading[1].trim() : "语文教案";
    }
    const cleanTitle = title.replace(/^#+\s*/, "").replace(/^\*+|\*+$/g, "").trim() || "语文教案";

    const toPlainText = (markdown) => markdown
      .replace(/```(?:markdown|md)?\n?/gi, "")
      .replace(/```/g, "")
      .replace(/^#{1,6}\s+/gm, "")
      .replace(/\*\*([^*]+)\*\*/g, "$1")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/^\s*[-*]\s+/gm, "• ")
      .replace(/\n{3,}/g, "\n\n")
      .trim();

    const appendInline = (parent, text) => {
      const parts = String(text).split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
      parts.forEach((part) => {
        if (!part) return;
        if (part.startsWith("**") && part.endsWith("**")) {
          const strong = document.createElement("strong");
          strong.textContent = part.slice(2, -2);
          parent.appendChild(strong);
        } else if (part.startsWith("`") && part.endsWith("`")) {
          const code = document.createElement("code");
          code.textContent = part.slice(1, -1);
          parent.appendChild(code);
        } else {
          parent.appendChild(document.createTextNode(part));
        }
      });
    };

    const renderMarkdown = (container, markdown) => {
      container.innerHTML = "";
      let list = null;
      let listKind = "";
      const closeList = () => { list = null; listKind = ""; };
      const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
      for (let lineIndex = 0; lineIndex < lines.length; lineIndex += 1) {
        const line = lines[lineIndex].trimEnd();
        const trimmed = line.trim();
        if (trimmed.startsWith("|") && lineIndex + 1 < lines.length && /^\s*\|?[\s:|-]+\|?\s*$/.test(lines[lineIndex + 1])) {
          closeList();
          const cells = (row) => row.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
          const table = document.createElement("table");
          table.className = "lesson-table";
          const thead = document.createElement("thead");
          const headRow = document.createElement("tr");
          cells(trimmed).forEach((cell) => { const th = document.createElement("th"); appendInline(th, cell); headRow.appendChild(th); });
          thead.appendChild(headRow);
          table.appendChild(thead);
          const tbody = document.createElement("tbody");
          lineIndex += 2;
          while (lineIndex < lines.length && lines[lineIndex].trim().startsWith("|")) {
            const row = document.createElement("tr");
            cells(lines[lineIndex]).forEach((cell) => { const td = document.createElement("td"); appendInline(td, cell); row.appendChild(td); });
            tbody.appendChild(row);
            lineIndex += 1;
          }
          lineIndex -= 1;
          table.appendChild(tbody);
          container.appendChild(table);
          continue;
        }
        if (!trimmed) { closeList(); continue; }
        const heading = /^(#{1,6})\s+(.+)$/.exec(trimmed);
        if (heading) {
          closeList();
          const level = Math.min(4, Math.max(3, heading[1].length + 1));
          const el = document.createElement("h" + level);
          el.className = "lesson-h lesson-h" + level;
          appendInline(el, heading[2]);
          container.appendChild(el);
          continue;
        }
        const bullet = /^[-*+]\s+(.+)$/.exec(trimmed);
        const numbered = /^\d+[.)]\s+(.+)$/.exec(trimmed);
        if (bullet || numbered) {
          const kind = bullet ? "ul" : "ol";
          if (!list || listKind !== kind) {
            list = document.createElement(kind);
            list.className = "lesson-list";
            container.appendChild(list);
            listKind = kind;
          }
          const li = document.createElement("li");
          appendInline(li, (bullet || numbered)[1]);
          list.appendChild(li);
          continue;
        }
        closeList();
        const p = document.createElement("p");
        p.className = "lesson-paragraph";
        appendInline(p, trimmed);
        container.appendChild(p);
      }
    };

    const copyValue = (text, button, resetLabel) => {
      const done = () => { button.textContent = "已复制 ✓"; setTimeout(() => { button.textContent = resetLabel; }, 2200); };
      const ta = document.createElement("textarea");
      ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
      ta.remove();
      if (ok) done();
      else if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, () => {});
    };
    const download = (filename, content, type) => {
      const blob = new Blob([content], { type });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = filename;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };

    const card = document.createElement("div");
    card.className = "output-item lesson-deliverable";
    const head = document.createElement("div");
    head.className = "output-item-head lesson-deliverable-head";
    const label = document.createElement("div");
    label.className = "lesson-label";
    label.textContent = "教案成品（可直接使用）";
    head.appendChild(label);
    const actions = document.createElement("div");
    actions.className = "output-actions lesson-actions";
    const plain = toPlainText(body);
    const addButton = (text, primary, handler) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = primary ? "btn btn-primary btn-small" : "btn btn-ghost btn-small";
      btn.textContent = text;
      btn.addEventListener("click", handler);
      actions.appendChild(btn);
      return btn;
    };
    const platform = (() => {
      const raw = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "";
      const value = String(raw).toLowerCase();
      if (value.includes("mac")) return "mac";
      if (value.includes("win")) return "win";
      return "other";
    })();
    const openHint = platform === "mac"
      ? "macOS 可用 Pages、WPS 或 Word 打开"
      : platform === "win"
        ? "Windows 可用 Word 或 WPS 打开"
        : "可用 Word、WPS、Pages 等打开";
    addButton("复制到 Word", true, (e) => copyValue(plain, e.currentTarget, "复制到 Word"));
    const wordButton = addButton("下载 Word (.docx)", false, (e) => {
      if (!window.QwQDocx) {
        e.currentTarget.textContent = "文档导出组件未加载";
        return;
      }
      const bytes = window.QwQDocx.buildDocx(docBody);
      download(
        cleanTitle + ".docx",
        bytes,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
      );
    });
    wordButton.title = openHint;
    addButton("下载 Markdown", false, () => download(cleanTitle + ".md", body, "text/markdown;charset=utf-8"));
    addButton("打印教案", false, () => {
      const win = window.open("", "_blank");
      if (!win) return;
      win.document.write('<html><head><meta charset="utf-8"><title>' + cleanTitle.replace(/[<>]/g, "") + '</title><style>body{font-family:"Songti SC",SimSun,serif;line-height:1.8;max-width:820px;margin:32px auto;padding:0 24px}li{margin:4px 0}pre{white-space:pre-wrap}</style></head><body>' + docBody.innerHTML + '</body></html>');
      win.document.close();
      win.focus();
      setTimeout(() => win.print(), 300);
    });
    head.appendChild(actions);
    card.appendChild(head);
    const meta = document.createElement("div");
    meta.className = "lesson-meta";
    meta.textContent = `共 ${plain.length} 字 · 完整正文已展示 · .docx 格式：${openHint} · 原始字段与 JSON 在下方折叠保留`;
    card.appendChild(meta);
    const docBody = document.createElement("div");
    docBody.className = "lesson-document";
    renderMarkdown(docBody, body);
    card.appendChild(docBody);
    const raw = document.createElement("details");
    raw.className = "output-raw lesson-raw";
    const summary = document.createElement("summary");
    summary.textContent = "查看原始输出字段（调试用）";
    raw.appendChild(summary);
    Object.entries(outputs).forEach(([key, value]) => {
      const item = document.createElement("div");
      item.className = "lesson-raw-field";
      const name = document.createElement("strong");
      name.textContent = key;
      const pre = document.createElement("pre");
      pre.textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
      item.appendChild(name); item.appendChild(pre); raw.appendChild(item);
    });
    card.appendChild(raw);
    runOutputs.appendChild(card);
    return true;
  }

  function renderRun(data) {
    const context = data.context || {};
    const nodeResults = context.node_results || {};
    lastNodeResults = nodeResults;
    refreshOpenNodeRunInfo();
    const statuses = {};
    Object.entries(nodeResults).forEach(([nodeId, result]) => {
      statuses[nodeId] = result && result.status ? result.status : "pending";
    });
    renderGraph(statuses);
    lastRunUsage = data.ai_usage || null;
    renderAiCosts();

    const statusText = context.status === "succeeded" ? "成功" : context.status === "failed" ? "失败" : context.status || "";
    const modeText = data.execution_mode === "llm" ? "LLM" : "离线演示";
    runMeta.textContent = `${modeText} · ${statusText} · ${data.duration_ms} ms`;

    hideRunBanner();
    const messages = [];
    if (context.status === "failed") {
      messages.push("运行失败：" + ((context.error && context.error.message) || "未知错误"));
    }
    const contextValidation = data.context_validation;
    if (contextValidation && contextValidation.is_valid === false) {
      const codes = (contextValidation.errors || []).map((e) => e.code).join(", ");
      messages.push("Execution Context 校验未通过：" + codes);
    }
    if (messages.length) {
      showRunBanner(messages.join("\n"), context.status === "failed" ? "" : "warn");
    }

    runOutputs.innerHTML = "";
    const outputs = context.outputs || {};
    const outputKeys = Object.keys(outputs);
    if (outputKeys.length) {
      const title = document.createElement("h3");
      title.textContent = "最终输出";
      runOutputs.appendChild(title);
      const copyText = (text, btn) => {
        const legacyCopy = () => {
          const ta = document.createElement("textarea");
          ta.value = text;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          ta.style.top = "0";
          document.body.appendChild(ta);
          ta.focus();
          ta.select();
          let ok = false;
          try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
          document.body.removeChild(ta);
          return ok;
        };
        const done = () => {
          btn.textContent = "已复制 ✓";
          setTimeout(() => { btn.textContent = "复制结果"; }, 2500);
        };
        const fail = () => {
          btn.textContent = "复制失败，请手动复制";
          setTimeout(() => { btn.textContent = "复制结果"; }, 3000);
        };
        try {
          if (legacyCopy()) {
            done();
            return;
          }
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(done, fail);
          } else {
            fail();
          }
        } catch (err) {
          fail();
        }
      };
      const downloadText = (filename, text, isJson) => {
        const blob = new Blob([text], { type: (isJson ? "application/json" : "text/plain") + ";charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      };

      if (!renderLessonDocument(outputs)) outputKeys.forEach((key) => {
        const item = document.createElement("div");
        item.className = "output-item";
        const value = outputs[key];
        const isJsonObj = value !== null && typeof value === "object";
        let fullText = isJsonObj ? JSON.stringify(value, null, 2) : String(value === undefined ? "" : value);
        if (!isJsonObj && (fullText.trim().startsWith("{") || fullText.trim().startsWith("["))) {
          try { fullText = JSON.stringify(JSON.parse(fullText), null, 2); } catch (err) { /* plain text */ }
        }

        const head = document.createElement("div");
        head.className = "output-item-head";
        const k = document.createElement("span");
        k.className = "k";
        k.textContent = outputKeys.length > 1 ? key : "生成结果";
        head.appendChild(k);
        const actions = document.createElement("div");
        actions.className = "output-actions";
        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "btn btn-ghost btn-small";
        copyBtn.textContent = "复制结果";
        copyBtn.addEventListener("click", () => copyText(fullText, copyBtn));
        actions.appendChild(copyBtn);
        const dlBtn = document.createElement("button");
        dlBtn.type = "button";
        dlBtn.className = "btn btn-ghost btn-small";
        dlBtn.textContent = "下载";
        dlBtn.addEventListener("click", () => downloadText(key || "result", fullText, isJsonObj));
        actions.appendChild(dlBtn);
        head.appendChild(actions);
        item.appendChild(head);

        const mindTree = window.QwQMindmap ? QwQMindmap.tryParse(value) : null;
        if (mindTree) {
          const mapBox = document.createElement("div");
          mapBox.className = "mindmap-box";
          QwQMindmap.render(mapBox, mindTree);
          item.appendChild(mapBox);
          const rawWrap = document.createElement("details");
          rawWrap.className = "output-raw";
          const summary = document.createElement("summary");
          summary.textContent = "查看原始文本";
          const v = document.createElement("div");
          v.className = "v";
          v.textContent = fullText;
          rawWrap.appendChild(summary);
          rawWrap.appendChild(v);
          item.appendChild(rawWrap);
        } else {
          const PREVIEW_CHARS = 600;
          const v = document.createElement("div");
          v.className = "v output-text";
          const isLong = fullText.length > PREVIEW_CHARS;
          v.textContent = isLong ? fullText.slice(0, PREVIEW_CHARS).trimEnd() + " …" : fullText;
          item.appendChild(v);

          if (isLong) {
            const foot = document.createElement("div");
            foot.className = "output-preview-foot";
            const note = document.createElement("span");
            note.className = "output-preview-note";
            note.textContent = `共 ${fullText.length} 字，当前为精简预览（前 ${PREVIEW_CHARS} 字）`;
            const moreBtn = document.createElement("button");
            moreBtn.type = "button";
            moreBtn.className = "btn btn-ghost btn-small";
            moreBtn.textContent = "展开全文";
            let expanded = false;
            moreBtn.addEventListener("click", () => {
              expanded = !expanded;
              v.textContent = expanded ? fullText : fullText.slice(0, PREVIEW_CHARS).trimEnd() + " …";
              v.classList.toggle("expanded", expanded);
              moreBtn.textContent = expanded ? "收起" : "展开全文";
              note.textContent = expanded ? `完整内容（共 ${fullText.length} 字）` : `共 ${fullText.length} 字，当前为精简预览（前 ${PREVIEW_CHARS} 字）`;
            });
            foot.appendChild(note);
            foot.appendChild(moreBtn);
            item.appendChild(foot);
          }
        }
        runOutputs.appendChild(item);
      });
    }

    runTimeline.innerHTML = "";
    const nodeMap = {};
    (Array.isArray(currentWorkflow && currentWorkflow.nodes) ? currentWorkflow.nodes : []).forEach((node) => {
      if (node && node.id) nodeMap[node.id] = node;
    });
    const order = Array.isArray(context.execution_order) ? context.execution_order : [];
    const rendered = new Set();
    const appendItem = (nodeId, result) => {
      const node = nodeMap[nodeId] || { id: nodeId, name: nodeId, type: "?" };
      const li = document.createElement("li");
      const row = document.createElement("div");
      row.className = "row1";
      const name = document.createElement("span");
      name.className = "node-name";
      name.textContent = node.name || nodeId;
      const type = document.createElement("span");
      type.className = "node-type";
      const typeLabels = { llm: "模型生成", tool: "工具", condition: "条件分支", transform: "整理", validation: "校验" };
      type.textContent = typeLabels[node.type] || node.type || "?";
      const status = result && result.status ? result.status : "skipped";
      const statusLabels = { succeeded: "成功", failed: "失败", skipped: "跳过", running: "运行中", pending: "等待" };
      const badge = document.createElement("span");
      badge.className = "status " + status;
      badge.textContent = statusLabels[status] || status;
      row.appendChild(name);
      row.appendChild(type);
      row.appendChild(badge);
      li.appendChild(row);

      const details = [];
      if (result && Array.isArray(result.attempts)) details.push(`尝试 ${result.attempts.length} 次`);
      if (result && result.branch_taken) details.push(`分支：${result.branch_taken}`);
      if (result && result.error && result.error.message) details.push(`错误：${result.error.message}`);
      if (result && result.skip_reason) details.push(`跳过：${result.skip_reason}`);
      const hasOutputs = result && result.outputs && Object.keys(result.outputs).length;
      if (hasOutputs) details.push("已产出 " + Object.keys(result.outputs).length + " 个字段");
      if (details.length) {
        const detail = document.createElement("div");
        detail.className = "detail";
        detail.textContent = details.join(" · ");
        li.appendChild(detail);
      }
      if (hasOutputs) {
        const rawDetails = document.createElement("details");
        rawDetails.className = "timeline-raw-details";
        const rawSummary = document.createElement("summary");
        rawSummary.textContent = "查看该节点输出内容";
        const pre = document.createElement("pre");
        pre.textContent = JSON.stringify(result.outputs, null, 2);
        rawDetails.appendChild(rawSummary);
        rawDetails.appendChild(pre);
        li.appendChild(rawDetails);
      }
      runTimeline.appendChild(li);
    };

    order.forEach((nodeId) => {
      if (rendered.has(nodeId)) return;
      rendered.add(nodeId);
      appendItem(nodeId, nodeResults[nodeId] || { status: "pending" });
    });
    Object.keys(nodeMap).forEach((nodeId) => {
      if (rendered.has(nodeId)) return;
      const result = nodeResults[nodeId];
      if (!result) return;
      rendered.add(nodeId);
      appendItem(nodeId, result);
    });
  }

  async function runWorkflowClassic(inputs) {
    const res = await fetch("/api/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workflow: currentWorkflow, inputs }),
    });
    let data;
    try {
      data = await res.json();
    } catch (err) {
      throw new Error(`服务器返回了非 JSON 响应（HTTP ${res.status}）`);
    }
    if (!res.ok || data.ok === false) {
      showServerRunRejection(data, `运行请求失败（HTTP ${res.status}）`);
      return;
    }
    renderRun(data);
    runHint.textContent = data.context && data.context.status === "succeeded" ? "运行完成。" : "运行结束，请查看结果。";
  }

  let liveStatuses = {};
  let liveItems = {};

  function ensureLiveItem(nodeId) {
    if (liveItems[nodeId]) return liveItems[nodeId];
    const nodes = Array.isArray(currentWorkflow && currentWorkflow.nodes) ? currentWorkflow.nodes : [];
    const node = nodes.find((n) => n && n.id === nodeId) || { id: nodeId, name: nodeId, type: "?" };
    const li = document.createElement("li");
    const row = document.createElement("div");
    row.className = "row1";
    const name = document.createElement("span");
    name.className = "node-name";
    name.textContent = node.name || nodeId;
    const type = document.createElement("span");
    type.className = "node-type";
    const typeLabels = { llm: "模型生成", tool: "工具", condition: "条件分支", transform: "整理", validation: "校验" };
    type.textContent = typeLabels[node.type] || node.type || "?";
    const badge = document.createElement("span");
    badge.className = "status running";
    badge.textContent = "运行中";
    row.appendChild(name);
    row.appendChild(type);
    row.appendChild(badge);
    li.appendChild(row);
    const think = document.createElement("div");
    think.className = "thinking";
    const tokenPre = document.createElement("pre");
    const rawDetails = document.createElement("details");
    rawDetails.className = "timeline-raw-details";
    const rawSummary = document.createElement("summary");
    rawSummary.textContent = "查看思考过程与流式原文（可选）";
    rawDetails.appendChild(rawSummary);
    rawDetails.appendChild(think);
    rawDetails.appendChild(tokenPre);
    li.appendChild(rawDetails);
    const detail = document.createElement("div");
    detail.className = "detail";
    li.appendChild(detail);
    runTimeline.appendChild(li);
    liveItems[nodeId] = { li: li, badge: badge, detail: detail, think: think, tokenPre: tokenPre, thinking: "", tokens: "" };
    return liveItems[nodeId];
  }

  function refreshLiveGraph() {
    renderGraph(liveStatuses);
  }

  function showServerRunRejection(data, fallback) {
    const validation = data && data.validation;
    if (validation && Array.isArray(validation.errors) && validation.errors.length) {
      setValidationBadge(validation);
      updateIssueHighlight(validation);
      graphStatuses = null;
      renderGraph(null);
      runMeta.textContent = "";
      showRunBanner(validationErrorsText(validation) + "\n提示：点击画布中标红的节点，可直接查看该节点的问题并修改。");
      return;
    }
    showRunBanner((data && data.error) || fallback);
  }

  async function runWorkflowStream(inputs) {
    const res = await fetch("/api/run/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workflow: currentWorkflow, inputs }),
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
      showServerRunRejection(data, `运行请求失败（HTTP ${res.status}）`);
      return true;
    }

    liveStatuses = {};
    liveItems = {};
    lastNodeResults = {};
    let finished = false;

    await QwQCommon.readSseStream(res, (frame) => {
      const parsed = QwQCommon.parseSseFrame(frame);
      if (!parsed) return;
      const event = parsed.event;
      const data = parsed.data || {};
      if (event === "workflow_started") {
        runMeta.textContent = "运行中…";
      } else if (event === "node_started") {
        lastNodeResults[data.node_id] = { status: "running" };
        refreshOpenNodeRunInfo();
        liveStatuses[data.node_id] = "running";
        refreshLiveGraph();
        const item = ensureLiveItem(data.node_id);
        item.badge.className = "status running";
        item.badge.textContent = "运行中";
        item.detail.textContent = "执行中…";
      } else if (event === "attempt_started") {
        const item = ensureLiveItem(data.node_id);
        item.tokens = "";
        item.detail.textContent = data.attempt > 1 ? `上次格式不合格，正在第 ${data.attempt} 次修正…` : "正在生成…";
      } else if (event === "node_thinking") {
        const item = ensureLiveItem(data.node_id);
        item.thinking += data.content || "";
        item.think.textContent = item.thinking;
        item.detail.textContent = `思考中… 已接收 ${item.thinking.length} 字（原文可点开查看）`;
      } else if (event === "node_token") {
        const item = ensureLiveItem(data.node_id);
        item.tokens += data.content || "";
        item.tokenPre.textContent = item.tokens;
        item.detail.textContent = `正在生成结构化内容… 已接收 ${item.tokens.length} 字`;
      } else if (event === "attempt_finished") {
        if (data.status === "failed") {
          const entry = lastNodeResults[data.node_id] || {};
          entry.status = "running";
          entry.error = data.error || null;
          lastNodeResults[data.node_id] = entry;
          refreshOpenNodeRunInfo();
          const item = ensureLiveItem(data.node_id);
          item.tokens = "";
          item.detail.textContent = "尝试失败：" + ((data.error && data.error.message) || "未知错误");
        }
      } else if (event === "node_finished") {
        liveStatuses[data.node_id] = data.status;
        lastNodeResults[data.node_id] = {
          status: data.status,
          error: data.error || null,
          branch_taken: data.branch_taken || null,
        };
        refreshOpenNodeRunInfo();
        refreshLiveGraph();
        const item = ensureLiveItem(data.node_id);
        item.badge.className = "status " + data.status;
        item.badge.textContent = data.status;
        if (data.branch_taken) {
          item.detail.textContent = "分支：" + data.branch_taken;
        } else if (data.error && data.error.message) {
          item.detail.textContent = "错误：" + data.error.message;
        }
      } else if (event === "node_skipped") {
        liveStatuses[data.node_id] = "skipped";
        lastNodeResults[data.node_id] = { status: "skipped", skip_reason: data.reason || "" };
        refreshOpenNodeRunInfo();
        refreshLiveGraph();
        const item = ensureLiveItem(data.node_id);
        item.badge.className = "status skipped";
        item.badge.textContent = "skipped";
        item.detail.textContent = "跳过：" + (data.reason || "");
      } else if (event === "workflow_finished") {
        runMeta.textContent = data.status === "succeeded" ? "成功" : "失败";
      } else if (event === "result") {
        finished = true;
        renderRun(data);
        runHint.textContent = data.context && data.context.status === "succeeded" ? "运行完成。" : "运行结束，请查看结果。";
      } else if (event === "error") {
        finished = true;
        showRunBanner(data.error || "运行失败");
        runHint.textContent = "";
      }
    });
    if (!finished) {
      showRunBanner("流式响应意外中断，未收到最终结果。");
      runHint.textContent = "";
    }
    return true;
  }

  async function runWorkflow() {
    if (!currentWorkflow) return;
    const missingInputs = runInputDefs.filter((def, index) => {
      if (!def.required) return false;
      const el = document.getElementById("run-input-" + index);
      return !el || !String(el.value || "").trim();
    });
    if (missingInputs.length) {
      const labels = missingInputs.map((def) => def.description || def.name).join("、");
      showRunBanner("请先填写必填输入：" + labels + "。未启动模型调用。");
      return;
    }
    const inputs = collectRunInputs();
    runBtn.disabled = true;
    hideRunBanner();
    runOutputs.innerHTML = "";
    runTimeline.innerHTML = "";
    runMeta.textContent = "";
    lastRunUsage = null;
    renderAiCosts();
    try {
      runHint.textContent = "运行前校验中…";
      let validation;
      try {
        validation = await validateCandidate(currentWorkflow);
      } catch (err) {
        showRunBanner("运行前校验请求失败：" + (err && err.message ? err.message : String(err)));
        runHint.textContent = "";
        return;
      }
      setValidationBadge(validation);
      updateIssueHighlight(validation);
      if (!validation.is_valid) {
        renderGraph(graphStatuses);
        showRunBanner(
          "工作流未通过运行前校验，已阻止运行（未发起任何模型调用、不扣配额）。请点击画布中标红的节点查看原因并修改：\n" +
            validationErrorsText(validation)
        );
        runHint.textContent = "";
        return;
      }
      issueNodeHighlight = null;
      renderGraph(null);
      runHint.textContent = "运行中… LLM 节点可能需要一些时间。";
      const streamed = await runWorkflowStream(inputs);
      if (!streamed) {
        await runWorkflowClassic(inputs);
      }
    } catch (err) {
      showRunBanner(err && err.message ? err.message : String(err));
      runHint.textContent = "";
    } finally {
      runBtn.disabled = false;
    }
  }

  async function exportHtml() {
    if (!currentWorkflow) return;
    clearError();
    exportHtmlBtn.disabled = true;
    try {
      const validation = await validateAndReport(currentWorkflow, false);
      if (!validation || !validation.is_valid) return;
      const res = await fetch("/api/export/html", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workflow: currentWorkflow }),
      });
      let data;
      try {
        data = await res.json();
      } catch (err) {
        throw new Error(`服务器返回了非 JSON 响应（HTTP ${res.status}）`);
      }
      if (!res.ok || data.ok === false) {
        throw new Error(data.error || `导出失败（HTTP ${res.status}）`);
      }
      const blob = new Blob([data.html], { type: "text/html;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = data.filename || "QwQ工作流.html";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showSaveBanner("已导出独立 HTML，可保存到桌面或文件夹后双击打开。");
    } catch (err) {
      showError(err && err.message ? err.message : String(err));
    } finally {
      exportHtmlBtn.disabled = false;
    }
  }

  async function saveWorkflow() {
    if (!currentWorkflow) return;
    clearError();
    saveBtn.disabled = true;
    try {
      const res = await fetch("/api/workflows", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workflow: currentWorkflow,
          requirement: (draft && draft.requirement) || "",
          layout: (draft && draft.layout) || {},
        }),
      });
      let data;
      try {
        data = await res.json();
      } catch (err) {
        throw new Error(`服务器返回了非 JSON 响应（HTTP ${res.status}）`);
      }
      if (!res.ok || data.ok === false) {
        showError(data.error || `保存失败（HTTP ${res.status}）`);
        return;
      }
      const name = (data.workflow && data.workflow.name) || currentWorkflow.name || currentWorkflow.id;
      showSaveBanner(`已保存到本机：${name}（${data.storage_dir || "本地"}）`);
      saveBtn.textContent = "已保存 ✓";
    } catch (err) {
      showError(err && err.message ? err.message : String(err));
    } finally {
      saveBtn.disabled = false;
    }
  }

  function init() {
    draft = readDraft();
    if (!draft || !draft.workflow || !Array.isArray(draft.workflow.nodes)) {
      showEmpty();
      return;
    }
    currentWorkflow = draft.workflow;
    tryContent.classList.remove("hidden");
    wfName.textContent = currentWorkflow.name || currentWorkflow.id || "未命名工作流";
    wfDesc.textContent = currentWorkflow.description || "";
    wfRequirement.textContent = draft.requirement ? "原始需求：" + draft.requirement : "";
    const pieces = [];
    if (draft.mode === "llm") pieces.push("LLM 生成");
    else if (draft.mode === "offline-demo") pieces.push("离线演示生成");
    if (draft.attempts) pieces.push(`尝试 ${draft.attempts} 次`);
    meta.textContent = pieces.join(" · ");
    jsonView.textContent = JSON.stringify(currentWorkflow, null, 2);
    renderAiCosts();
    QwQGraph.setupLegend(legend);
    renderGraph(null);
    renderRunInputs(currentWorkflow, draft.requirement || "");
    saveBtn.addEventListener("click", saveWorkflow);
    exportHtmlBtn.addEventListener("click", exportHtml);
    runBtn.addEventListener("click", runWorkflow);
    nodeForm.addEventListener("submit", applyNodeEdit);
    cancelNodeBtn.addEventListener("click", closeNodeEditor);
    deleteNodeBtn.addEventListener("click", deleteSelectedNode);
    addNodeBtn.addEventListener("click", addNode);
    addConnectionBtn.addEventListener("click", addConnection);
    validationBadge.textContent = "校验中…";
    validationBadge.className = "pill";
    validateAndReport(currentWorkflow, false);
    QwQCommon.refreshModeBadge();
  }

  init();
})();
