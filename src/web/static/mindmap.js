/* QwQ mind-map renderer: detect mind-map-shaped output and draw an SVG tree.
 *
 * Supported inputs (tryParse returns a tree or null):
 * - nested objects/arrays (keys become branch labels)
 * - mermaid mindmap blocks (```mermaid ... mindmap ... ``` or bare text)
 * - Markdown nested bullet/numbered lists (indentation = depth)
 */
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const PALETTE = ["#c96442", "#4d7c62", "#6b7d96", "#a8792e", "#8c7c62", "#7a6a94"];

  function node(label, children) {
    return { label: String(label), children: children || [] };
  }

  function isPlainObject(value) {
    return Boolean(value) && typeof value === "object" && !Array.isArray(value);
  }

  function fromStructured(value) {
    if (Array.isArray(value)) {
      return value.map((item) => {
        if (isPlainObject(item) || Array.isArray(item)) {
          return node("•", fromStructured(item).children || fromStructured(item));
        }
        return node(item, []);
      });
    }
    if (isPlainObject(value)) {
      const entries = Object.entries(value);
      if (!entries.length) return node("（空）", []);
      const children = entries.map(([key, val]) => {
        if (isPlainObject(val)) return node(key, fromStructured(val).children || []);
        if (Array.isArray(val)) {
          return node(
            key,
            val.map((item) =>
              isPlainObject(item) || Array.isArray(item)
                ? node("•", fromStructured(item).children || fromStructured(item))
                : node(item, [])
            )
          );
        }
        return node(`${key}：${val}`, []);
      });
      return node(undefined, children);
    }
    return node(value, []);
  }

  function stripShape(token) {
    const t = String(token).trim();
    const open = t.search(/[([{]/);
    if (open === -1) return t.replace(/^[-*+]\s*/, "").trim();
    const tail = /[\])}]+$/.exec(t);
    if (tail && tail.index > open) {
      let start = open + 1;
      while (t[start] === t[open]) start += 1;
      let end = tail.index + tail[0].length;
      while (end > start && /[\])}]/.test(t[end - 1])) end -= 1;
      const inner = t.slice(start, end).trim();
      if (inner) return inner;
    }
    return t.replace(/[()[\]{}]/g, "").trim() || t;
  }

  function buildFromLines(lines) {
    const root = node("思维导图", []);
    const stack = [{ depth: -1, node: root }];
    let count = 0;
    lines.forEach((line) => {
      const item = node(line.label, []);
      while (stack.length > 1 && stack[stack.length - 1].depth >= line.depth) {
        stack.pop();
      }
      stack[stack.length - 1].node.children.push(item);
      stack.push({ depth: line.depth, node: item });
      count += 1;
    });
    if (count < 3) return null;
    if (root.children.length === 1) return root.children[0];
    return root.children.length ? root : null;
  }

  function parseMermaid(text) {
    const fence = /```(?:mermaid)?\s*\n([\s\S]*?)```/.exec(text);
    const body = fence ? fence[1] : text;
    const rawLines = body.split("\n");
    const start = rawLines.findIndex((line) => line.trim() === "mindmap");
    if (start === -1) return null;
    const lines = [];
    for (let i = start + 1; i < rawLines.length; i += 1) {
      const raw = rawLines[i];
      if (!raw.trim() || raw.trim().startsWith("%%")) continue;
      if (/^\s*::/.test(raw)) continue;
      const depth = raw.length - raw.trimStart().length;
      const label = stripShape(raw.trim());
      if (!label) continue;
      lines.push({ depth: depth, label: label });
    }
    return lines.length ? buildFromLines(lines) : null;
  }

  function parseMarkdownList(text) {
    const lines = [];
    text.split("\n").forEach((raw) => {
      const heading = /^(\s*)(#{1,6})\s+(.*)$/.exec(raw);
      if (heading) {
        lines.push({ depth: (heading[2].length - 1) * 2, label: heading[3].trim() });
        return;
      }
      const bullet = /^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$/.exec(raw);
      if (bullet) {
        lines.push({ depth: bullet[1].length + 2, label: bullet[2].trim() });
      }
    });
    if (lines.length < 3) return null;
    const depths = new Set(lines.map((line) => line.depth));
    if (depths.size < 2) return null;
    return buildFromLines(lines);
  }

  function looksLikeTree(tree) {
    if (!tree || !tree.children || !tree.children.length) return false;
    let nodes = 0;
    const walk = (n) => {
      nodes += 1;
      (n.children || []).forEach(walk);
    };
    walk(tree);
    return nodes >= 3;
  }

  function tryParse(value) {
    let candidate = null;
    if (isPlainObject(value) || Array.isArray(value)) {
      candidate = fromStructured(value);
      if (candidate.label === undefined) candidate.label = "思维导图";
      return looksLikeTree(candidate) ? candidate : null;
    }
    if (typeof value !== "string") return null;
    const text = value.trim();
    if (!text) return null;
    try {
      const parsed = JSON.parse(text);
      if (isPlainObject(parsed) || Array.isArray(parsed)) {
        return tryParse(parsed);
      }
    } catch (err) {
      // Not JSON; try text formats below.
    }
    candidate = parseMermaid(text);
    if (looksLikeTree(candidate)) return candidate;
    candidate = parseMarkdownList(text);
    if (looksLikeTree(candidate)) return candidate;
    return null;
  }

  function truncate(str, max) {
    const s = String(str);
    return s.length > max ? s.slice(0, max - 1) + "…" : s;
  }

  function render(container, tree) {
    const NODE_W = 190;
    const NODE_H = 34;
    const ROW_GAP = 12;
    const COL_GAP = 70;
    const PAD = 16;

    let nextY = PAD;
    let maxDepth = 0;
    const pos = new Map();

    function place(n, depth) {
      maxDepth = Math.max(maxDepth, depth);
      const kids = n.children || [];
      if (!kids.length) {
        pos.set(n, { x: PAD + depth * (NODE_W + COL_GAP), y: nextY });
        nextY += NODE_H + ROW_GAP;
        return;
      }
      kids.forEach((kid) => place(kid, depth + 1));
      const first = pos.get(kids[0]);
      const last = pos.get(kids[kids.length - 1]);
      pos.set(n, { x: PAD + depth * (NODE_W + COL_GAP), y: (first.y + last.y) / 2 });
    }
    place(tree, 0);

    const width = PAD * 2 + (maxDepth + 1) * NODE_W + maxDepth * COL_GAP;
    const height = nextY - ROW_GAP + PAD;

    function svgEl(tag, attrs, text) {
      const el = document.createElementNS(NS, tag);
      Object.entries(attrs || {}).forEach(([key, value]) => {
        if (value !== null && value !== undefined) el.setAttribute(key, value);
      });
      if (text !== undefined && text !== null) el.textContent = text;
      return el;
    }

    const svg = svgEl("svg", {
      viewBox: `0 0 ${width} ${height}`,
      width: width,
      height: height,
      class: "mindmap-svg",
      role: "img",
    });

    function depthOf(n) {
      return Math.round((pos.get(n).x - PAD) / (NODE_W + COL_GAP));
    }

    function drawEdges(n) {
      const p = pos.get(n);
      (n.children || []).forEach((kid) => {
        const c = pos.get(kid);
        const x1 = p.x + NODE_W;
        const y1 = p.y + NODE_H / 2;
        const x2 = c.x;
        const y2 = c.y + NODE_H / 2;
        const dx = Math.max(28, (x2 - x1) / 2);
        svg.appendChild(
          svgEl("path", {
            d: `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`,
            class: "mindmap-edge",
          })
        );
        drawEdges(kid);
      });
    }

    function drawNodes(n) {
      const p = pos.get(n);
      const color = PALETTE[depthOf(n) % PALETTE.length];
      const g = svgEl("g", { class: "mindmap-node" });
      g.appendChild(svgEl("title", {}, n.label));
      g.appendChild(
        svgEl("rect", {
          x: p.x,
          y: p.y,
          width: NODE_W,
          height: NODE_H,
          rx: 10,
          fill: depthOf(n) === 0 ? color : "#ffffff",
          stroke: color,
          "stroke-width": depthOf(n) === 0 ? 0 : 1.4,
        })
      );
      g.appendChild(
        svgEl(
          "text",
          {
            x: p.x + 12,
            y: p.y + NODE_H / 2 + 4.5,
            class: "mindmap-label" + (depthOf(n) === 0 ? " root" : ""),
          },
          truncate(n.label, 18)
        )
      );
      svg.appendChild(g);
      (n.children || []).forEach(drawNodes);
    }

    drawEdges(tree);
    drawNodes(tree);
    container.appendChild(svg);
  }

  const api = { tryParse: tryParse, render: render };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof window !== "undefined") window.QwQMindmap = api;
})();
