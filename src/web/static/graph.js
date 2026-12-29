/* QwQ flowchart renderer shared by the trial page and other pages. */
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const TYPE_COLORS = {
    llm: "#c96442",
    tool: "#8c7c62",
    condition: "#4d7c62",
    transform: "#6b7d96",
    validation: "#a8792e",
  };
  const TYPE_LABELS = {
    llm: "LLM",
    tool: "Tool",
    condition: "Condition",
    transform: "Transform",
    validation: "Validation",
  };
  const STATUS_COLORS = {
    succeeded: "#3d7a5f",
    failed: "#b1442f",
    skipped: "#a39c8f",
    pending: "#a39c8f",
    running: "#c96442",
  };

  function svgEl(tag, attrs, text) {
    const el = document.createElementNS(NS, tag);
    Object.entries(attrs || {}).forEach(([key, value]) => {
      if (value !== null && value !== undefined) el.setAttribute(key, value);
    });
    if (text !== undefined && text !== null) el.textContent = text;
    return el;
  }

  function rgba(hex, alpha) {
    const v = hex.replace("#", "");
    const r = parseInt(v.slice(0, 2), 16);
    const g = parseInt(v.slice(2, 4), 16);
    const b = parseInt(v.slice(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
  }

  function truncate(str, max) {
    const s = String(str);
    return s.length > max ? s.slice(0, max - 1) + "…" : s;
  }

  function truncateWidth(str, maxPx, fontPx) {
    const s = String(str);
    let width = 0;
    let out = "";
    for (const ch of s) {
      const chWidth = /[^\x00-\xff]/.test(ch) ? fontPx : fontPx * 0.55;
      if (width + chWidth > maxPx) return out + "…";
      out += ch;
      width += chWidth;
    }
    return out;
  }

  function describeNode(node) {
    const type = node && node.type;
    const config = node && node.config && typeof node.config === "object" ? node.config : {};
    if (type === "llm") {
      const prompt = config.prompt || config.prompt_template || config.instruction || config.task || "";
      if (prompt) return "LLM：" + String(prompt).replace(/\s+/g, " ");
      return "LLM：调用模型处理输入并生成输出。";
    }
    if (type === "tool") {
      const tool = config.tool_name || config.tool || "echo";
      if (tool === "calculator") return "工具：计算表达式 " + (config.expression || "（未填写）");
      if (tool === "json_pick") return "工具：按路径 " + (config.path || "（未填写）") + " 取值";
      if (tool === "http_get") return "工具：GET " + (config.url || "（未填写）");
      if (tool === "mcp") return "MCP：" + (config.mcp_server || "未选服务") + " · " + (config.mcp_tool || "未选工具");
      if (tool === "now") return "工具：生成当前时间";
      return "工具：原样回显上游数据";
    }
    if (type === "condition") {
      const trueLabel = config.true_label || "true";
      const falseLabel = config.false_label || "false";
      return "条件：" + (config.expression || "（未填写表达式）") + "；为真走 " + trueLabel + "，为假走 " + falseLabel;
    }
    if (type === "transform") return "模板转换：把上游变量填入模板";
    if (type === "validation") return "校验：" + (config.expression || "（未填写表达式）") + "；不满足则运行失败";
    return "模块：" + ((node && (node.name || node.id)) || "未命名");
  }

  function cleanComment(value) {
    return String(value || "")
      .trim()
      .replace(/^(?:\/\/\s*)+/, "")
      .trim();
  }

  function nodeComment(node) {
    if (node && typeof node.comment === "string" && node.comment.trim()) {
      return cleanComment(node.comment);
    }
    return describeNode(node);
  }

  function computeLevels(nodes, edges) {
    const indeg = new Map(nodes.map((n) => [n.id, 0]));
    const outgoing = new Map(nodes.map((n) => [n.id, []]));
    edges.forEach((e) => {
      if (e.source === e.target) return;
      if (!outgoing.has(e.source) || !indeg.has(e.target)) return;
      outgoing.get(e.source).push(e.target);
      indeg.set(e.target, indeg.get(e.target) + 1);
    });
    const level = new Map(nodes.map((n) => [n.id, 0]));
    const queue = nodes.filter((n) => indeg.get(n.id) === 0).map((n) => n.id);
    const seen = new Set();
    while (queue.length) {
      const id = queue.shift();
      seen.add(id);
      for (const target of outgoing.get(id)) {
        level.set(target, Math.max(level.get(target), level.get(id) + 1));
        indeg.set(target, indeg.get(target) - 1);
        if (indeg.get(target) === 0) queue.push(target);
      }
    }
    let extra = Math.max(0, ...Array.from(level.values())) + 1;
    nodes.forEach((n) => {
      if (!seen.has(n.id)) {
        level.set(n.id, extra);
        extra += 1;
      }
    });
    return level;
  }

  function render(container, workflow, statuses, options) {
    if (!container) return;
    const opts = options || {};
    const onSelect = typeof opts.onSelect === "function" ? opts.onSelect : null;
    const onNodeMove = typeof opts.onNodeMove === "function" ? opts.onNodeMove : null;
    const selectedId = opts.selectedId || null;
    let suppressClick = false;
    container.innerHTML = "";
    const nodes = (Array.isArray(workflow && workflow.nodes) ? workflow.nodes : []).filter(
      (n) => n && typeof n.id === "string" && n.id
    );
    if (!nodes.length) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "没有可绘制的节点。";
      container.appendChild(p);
      return;
    }
    const ids = new Set(nodes.map((n) => n.id));
    const edges = (Array.isArray(workflow && workflow.connections) ? workflow.connections : []).filter(
      (e) => e && ids.has(e.source) && ids.has(e.target)
    );

    const NODE_W = 220;
    const NODE_H = 86;
    const COL_GAP = 84;
    const ROW_GAP = 38;
    const PAD = 36;

    const level = computeLevels(nodes, edges);
    const byLevel = new Map();
    nodes.forEach((n) => {
      const lv = level.get(n.id) || 0;
      if (!byLevel.has(lv)) byLevel.set(lv, []);
      byLevel.get(lv).push(n);
    });
    const levels = Array.from(byLevel.keys()).sort((a, b) => a - b);
    const maxCount = Math.max(...levels.map((lv) => byLevel.get(lv).length));
    let width = PAD * 2 + levels.length * NODE_W + (levels.length - 1) * COL_GAP;
    let height = PAD * 2 + maxCount * NODE_H + (maxCount - 1) * ROW_GAP;
    const pos = new Map();
    levels.forEach((lv, column) => {
      const group = byLevel.get(lv);
      const totalH = group.length * NODE_H + (group.length - 1) * ROW_GAP;
      const offsetY = PAD + (height - PAD * 2 - totalH) / 2;
      group.forEach((n, row) => {
        pos.set(n.id, {
          x: PAD + column * (NODE_W + COL_GAP),
          y: offsetY + row * (NODE_H + ROW_GAP),
        });
      });
    });

    const manualPositions =
      opts.positions && typeof opts.positions === "object" ? opts.positions : null;
    if (manualPositions) {
      nodes.forEach((n) => {
        const manual = manualPositions[n.id];
        if (manual && Number.isFinite(manual.x) && Number.isFinite(manual.y)) {
          pos.set(n.id, { x: Math.max(0, manual.x), y: Math.max(0, manual.y) });
        }
      });
      nodes.forEach((n) => {
        const current = pos.get(n.id);
        width = Math.max(width, current.x + NODE_W + PAD);
        height = Math.max(height, current.y + NODE_H + PAD);
      });
    }

    const svg = svgEl("svg", {
      viewBox: `0 0 ${width} ${height}`,
      width: width,
      height: height,
      class: "graph-svg",
    });
    const defs = svgEl("defs");
    const marker = svgEl("marker", {
      id: "arrow",
      viewBox: "0 0 10 10",
      refX: "9",
      refY: "5",
      markerWidth: "7",
      markerHeight: "7",
      orient: "auto-start-reverse",
    });
    marker.appendChild(svgEl("path", { d: "M 0 0 L 10 5 L 0 10 z", fill: "#b8ae9e" }));
    defs.appendChild(marker);
    svg.appendChild(defs);

    edges.forEach((edge) => {
      const s = pos.get(edge.source);
      const t = pos.get(edge.target);
      if (!s || !t) return;
      const x1 = s.x + NODE_W;
      const y1 = s.y + NODE_H / 2;
      const x2 = t.x;
      const y2 = t.y + NODE_H / 2;
      const sameLevel = level.get(edge.source) === level.get(edge.target);
      let d;
      if (x2 <= x1 || sameLevel) {
        const dy = y2 >= y1 ? 30 : -30;
        d = `M ${x1} ${y1} C ${x1 + 42} ${y1 + dy}, ${x2 - 42} ${y2 + dy}, ${x2} ${y2}`;
      } else {
        const dx = Math.max(32, (x2 - x1) / 2);
        d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      }
      svg.appendChild(svgEl("path", { d: d, class: "edge", "marker-end": "url(#arrow)" }));
      if (edge.label) {
        const label = String(edge.label);
        const lx = (x1 + x2) / 2;
        const ly = (y1 + y2) / 2;
        const w = Math.max(30, 8 * label.length + 16);
        svg.appendChild(
          svgEl("rect", {
            x: lx - w / 2,
            y: ly - 10,
            width: w,
            height: 20,
            rx: 10,
            class: "edge-label-bg",
          })
        );
        svg.appendChild(
          svgEl("text", { x: lx, y: ly + 4, class: "edge-label", "text-anchor": "middle" }, label)
        );
      }
    });

    nodes.forEach((node) => {
      const p = pos.get(node.id);
      const color = TYPE_COLORS[node.type] || "#8c7c62";
      const status = statuses && statuses[node.id];
      let stroke = color;
      let fill = rgba(color, 0.10);
      let dash = null;
      if (status === "failed") {
        stroke = STATUS_COLORS.failed;
        fill = rgba(STATUS_COLORS.failed, 0.10);
      } else if (status === "skipped") {
        stroke = "#c9c2b4";
        fill = "rgba(0,0,0,0)";
        dash = "4 4";
      } else if (status === "succeeded") {
        fill = rgba(color, 0.16);
      } else if (status === "running") {
        stroke = STATUS_COLORS.running;
        fill = rgba(color, 0.16);
      }

      const comment = nodeComment(node);
      const selected = selectedId === node.id;
      const attrs = { class: "node" + (selected ? " selected" : "") + (onSelect ? " clickable" : "") };
      if (onSelect) {
        attrs.tabindex = "0";
        attrs.role = "button";
        attrs["aria-label"] = "编辑节点 " + (node.name || node.id);
      }
      const g = svgEl("g", attrs);
      const statusLine = status ? `\nstatus: ${status}` : "";
      g.appendChild(
        svgEl(
          "title",
          {},
          `${node.name || node.id}\n${comment}\nid: ${node.id}\ntype: ${node.type}${statusLine}`
        )
      );
      g.appendChild(
        svgEl("rect", {
          x: p.x,
          y: p.y,
          width: NODE_W,
          height: NODE_H,
          rx: 14,
          class: "node-box",
          fill: fill,
          stroke: stroke,
          "stroke-dasharray": dash,
        })
      );
      g.appendChild(
        svgEl(
          "text",
          { x: p.x + 14, y: p.y + 26, class: "node-title" },
          truncate(node.name || node.id, 17)
        )
      );
      g.appendChild(
        svgEl(
          "text",
          { x: p.x + 14, y: p.y + 44, class: "node-sub" },
          `${node.type || "?"} · ${node.id}`
        )
      );
      g.appendChild(
        svgEl(
          "text",
          { x: p.x + 14, y: p.y + 64, class: "node-comment" },
          "// " + truncateWidth(comment.replace(/\s+/g, " "), NODE_W - 28, 10)
        )
      );
      if (onSelect) {
        g.addEventListener("click", (event) => {
          event.stopPropagation();
          if (suppressClick) return;
          onSelect(node.id);
        });
        g.addEventListener("keydown", (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            onSelect(node.id);
          }
        });
      }
      if (onNodeMove) {
        g.addEventListener("mousedown", (event) => {
          if (event.button !== 0) return;
          const startX = event.clientX;
          const startY = event.clientY;
          const origin = pos.get(node.id);
          const rect = svg.getBoundingClientRect();
          const scaleX = rect.width ? width / rect.width : 1;
          const scaleY = rect.height ? height / rect.height : 1;
          let dx = 0;
          let dy = 0;
          let moved = false;
          const move = (moveEvent) => {
            dx = (moveEvent.clientX - startX) * scaleX;
            dy = (moveEvent.clientY - startY) * scaleY;
            if (!moved && Math.abs(dx) + Math.abs(dy) < 4) return;
            moved = true;
            moveEvent.preventDefault();
            g.setAttribute("transform", `translate(${dx}, ${dy})`);
          };
          const up = () => {
            window.removeEventListener("mousemove", move);
            window.removeEventListener("mouseup", up);
            if (!moved) return;
            suppressClick = true;
            window.setTimeout(() => {
              suppressClick = false;
            }, 0);
            onNodeMove(node.id, {
              x: Math.max(0, origin.x + dx),
              y: Math.max(0, origin.y + dy),
            });
          };
          window.addEventListener("mousemove", move);
          window.addEventListener("mouseup", up);
        });
      }
      if (status) {
        g.appendChild(
          svgEl("circle", {
            cx: p.x + NODE_W - 14,
            cy: p.y + 14,
            r: 4.5,
            fill: STATUS_COLORS[status] || STATUS_COLORS.pending,
          })
        );
      }
      svg.appendChild(g);
    });

    if (onSelect) {
      svg.addEventListener("click", () => onSelect(null));
    }
    container.appendChild(svg);
  }

  function setupLegend(el) {
    if (!el) return;
    el.innerHTML = "";
    Object.keys(TYPE_COLORS).forEach((type) => {
      const span = document.createElement("span");
      const dot = document.createElement("i");
      dot.style.background = TYPE_COLORS[type];
      span.appendChild(dot);
      span.appendChild(document.createTextNode(TYPE_LABELS[type] || type));
      el.appendChild(span);
    });
  }

  window.QwQGraph = {
    render: render,
    setupLegend: setupLegend,
    computeLevels: computeLevels,
    TYPE_COLORS: TYPE_COLORS,
    TYPE_LABELS: TYPE_LABELS,
    STATUS_COLORS: STATUS_COLORS,
    describeNode: describeNode,
    nodeComment: nodeComment,
    cleanComment: cleanComment,
  };
})();
