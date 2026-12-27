#!/usr/bin/env node
/* Browser-level QA for QwQ using Playwright + an isolated server and mock LLM.
 *
 * Run:
 *   NODE_PATH=/tmp/qwq-qa/node_modules \
 *   QWQ_QA_RUN_DIR=/path/to/run node qa/qa_ui.cjs
 *
 * The script launches its own QwQ server with a temporary QWQ_DATA_DIR and a
 * tiny OpenAI-compatible mock provider. It never touches ~/.qwq.
 */

"use strict";

const assert = require("assert");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");

let chromium;
try {
  ({ chromium } = require("playwright"));
} catch (err) {
  ({ chromium } = require("/tmp/qwq-qa/node_modules/playwright"));
}

const ROOT = path.resolve(__dirname, "..");
const RUN_DIR =
  process.env.QWQ_QA_RUN_DIR ||
  path.join(ROOT, "qa", "runs", `ui-${new Date().toISOString().replace(/[:.]/g, "-")}`);
const SHOTS = path.join(RUN_DIR, "screenshots");
fs.mkdirSync(SHOTS, { recursive: true });

const MOCK_KEY = "sk-mock-key";
const MOCK_WORKFLOW = {
  id: "wf_ui_mock",
  name: "UI 自动化测试工作流",
  version: "0.2.0",
  description: "由本地 mock 模型生成，用于页面端到端测试。",
  input_schema: [
    { name: "requirement", type: "string", required: true, description: "用户需求" },
  ],
  output_schema: [{ name: "text", type: "string", description: "最终结果" }],
  error_handling: { strategy: "retry_then_fail", max_retries: 2 },
  nodes: [
    {
      id: "echo",
      type: "llm",
      name: "回显输入",
      comment: "这是模块注释",
      config: { prompt: "请总结输入内容" },
      input_schema: [{ name: "requirement", type: "string", required: true }],
      output_schema: [{ name: "text", type: "string" }],
    },
  ],
  connections: [],
};

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = http.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const port = srv.address().port;
      srv.close(() => resolve(port));
    });
    srv.on("error", reject);
  });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForHttp(url, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch (err) {
      // server still starting
    }
    await sleep(100);
  }
  throw new Error(`server did not become ready at ${url}`);
}

function startMockLlm() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const pathname = (req.url || "").split("?")[0].replace(/\/+$/, "");
      if (req.method === "GET" && pathname === "/v1/models") {
        if (req.headers.authorization !== `Bearer ${MOCK_KEY}`) {
          res.writeHead(401, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: { message: "Invalid API key" } }));
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            object: "list",
            data: [{ id: "deepseek-flash", object: "model" }, { id: "deepseek-v4-pro", object: "model" }],
          })
        );
        return;
      }
      if (req.method === "POST" && pathname === "/v1/chat/completions") {
        let raw = "";
        req.on("data", (chunk) => (raw += chunk));
        req.on("end", () => {
          if (req.headers.authorization !== `Bearer ${MOCK_KEY}`) {
            res.writeHead(401, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ error: { message: "Invalid API key" } }));
            return;
          }
          let body = {};
          try {
            body = JSON.parse(raw || "{}");
          } catch (err) {
            res.writeHead(400, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ error: { message: "bad JSON" } }));
            return;
          }
          const messages = Array.isArray(body.messages) ? body.messages : [];
          let system = "";
          let user = "";
          for (const message of messages) {
            if (!message || typeof message !== "object") continue;
            if (message.role === "system" && !system) system = String(message.content || "");
            if (message.role === "user") user = String(message.content || "");
          }
          const isGeneration =
            system.includes("Workflow IR") ||
            user.includes("请只输出一个 Workflow IR JSON 对象") ||
            (user.includes("用户需求：") && system.toLowerCase().includes("workflow"));
          const forceInvalid = isGeneration && user.includes("FORCE_INVALID_WORKFLOW");
          const content = forceInvalid
            ? JSON.stringify({ id: "wf_invalid", name: "invalid" })
            : isGeneration
              ? JSON.stringify(MOCK_WORKFLOW)
              : JSON.stringify({ text: "mock node output" });
          const usage = { prompt_tokens: 1000, completion_tokens: 500, total_tokens: 1500 };
          if (!body.stream) {
            res.writeHead(200, { "Content-Type": "application/json" });
            res.end(
              JSON.stringify({
                id: "chatcmpl-ui",
                object: "chat.completion",
                choices: [
                  {
                    index: 0,
                    message: { role: "assistant", content },
                    finish_reason: "stop",
                  },
                ],
                usage,
              })
            );
            return;
          }
          res.writeHead(200, {
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            Connection: "close",
          });
          const step = Math.max(1, Math.floor(content.length / 9));
          for (let i = 0; i < content.length; i += step) {
            const piece = content.slice(i, i + step);
            const event = {
              id: "chatcmpl-ui",
              object: "chat.completion.chunk",
              choices: [{ index: 0, delta: { content: piece }, finish_reason: null }],
            };
            res.write(`data: ${JSON.stringify(event)}\n\n`);
          }
          res.write(
            `data: ${JSON.stringify({
              id: "chatcmpl-ui",
              object: "chat.completion.chunk",
              choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
            })}\n\n`
          );
          res.write(
            `data: ${JSON.stringify({ choices: [], usage })}\n\n`
          );
          res.end("data: [DONE]\n\n");
        });
        return;
      }
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: { message: "not found" } }));
    });
    server.listen(0, "127.0.0.1", () => {
      resolve({ server, port: server.address().port });
    });
  });
}

class Runner {
  constructor() {
    this.results = [];
    this.started = Date.now();
  }
  async case(group, name, fn, severity = "P1") {
    const start = Date.now();
    let status = "PASS";
    let actual = "ok";
    try {
      const detail = await fn();
      if (detail !== undefined) actual = typeof detail === "string" ? detail : JSON.stringify(detail);
    } catch (err) {
      status = err instanceof assert.AssertionError ? "FAIL" : "ERROR";
      actual = err && err.message ? err.message : String(err);
    }
    const result = {
      id: this.results.length + 1,
      group,
      name,
      status,
      severity,
      duration_ms: Date.now() - start,
      actual,
    };
    this.results.push(result);
    console.log(
      `${status === "PASS" ? "✓" : status === "FAIL" ? "✗" : "!"} [${group}] ${name} (${result.duration_ms} ms)${
        status === "PASS" ? "" : " -> " + actual
      }`
    );
    return result;
  }
  summary() {
    const counts = {};
    for (const item of this.results) counts[item.status] = (counts[item.status] || 0) + 1;
    return {
      total: this.results.length,
      counts,
      duration_seconds: Math.round((Date.now() - this.started) / 100) / 10,
    };
  }
}

async function main() {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "qwq-ui-qa-data-"));
  const serverLog = path.join(RUN_DIR, "server-ui.log");
  const logFd = fs.openSync(serverLog, "a");
  const mock = await startMockLlm();

  const port = await freePort();
  const base = `http://127.0.0.1:${port}`;
  const env = {
    ...process.env,
    QWQ_DATA_DIR: dataDir,
    APP_MASTER_KEY: "0123456789abcdef".repeat(4),
    NO_PROXY: "127.0.0.1,localhost",
    no_proxy: "127.0.0.1,localhost",
    PYTHONUNBUFFERED: "1",
  };
  for (const key of [
    "QWQ_AUTH_DISABLED",
    "QWQ_PUBLIC_URL",
    "QWQ_COOKIE_SECURE",
    "QWQ_LLM_API_KEY",
    "MOONSHOT_API_KEY",
    "MOONSHOTAI_CN_API_KEY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
  ]) {
    delete env[key];
  }
  const child = spawn(
    "python3",
    ["src/web/server.py", "--host", "127.0.0.1", "--port", String(port)],
    { cwd: ROOT, env, stdio: ["ignore", logFd, logFd] }
  );

  let browser;
  const consoleErrors = [];
  const screenshots = [];
  const runner = new Runner();

  const shot = async (page, filename, fullPage = true) => {
    const target = path.join(SHOTS, filename);
    await page.screenshot({ path: target, fullPage });
    screenshots.push({ name: filename, path: target });
  };

  try {
    await waitForHttp(`${base}/api/auth/status`);

    browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({
      baseURL: base,
      viewport: { width: 1440, height: 1000 },
      locale: "zh-CN",
    });
    const page = await context.newPage();
    page.on("pageerror", (err) => consoleErrors.push({ type: "pageerror", text: String(err) }));
    page.on("console", (msg) => {
      if (msg.type() === "error") consoleErrors.push({ type: "console", text: msg.text() });
    });
    page.on("response", (response) => {
      if (response.status() >= 500) {
        consoleErrors.push({ type: "http", text: `${response.status()} ${response.url()}` });
      }
    });

    // -------- setup + first login -----------------------------------------
    await runner.case("A 浏览器初始化", "首次访问跳转 /setup 并可创建管理员", async () => {
      await page.goto(`${base}/`);
      await page.waitForURL("**/setup");
      await page.waitForSelector("#authForm");
      assert.strictEqual(await page.locator("h1").innerText(), "创建管理员账号");
      await shot(page, "01-setup.png");
      return `landed on ${new URL(page.url()).pathname}`;
    });

    await runner.case("A 浏览器初始化", "注册表单校验两次密码一致", async () => {
      await page.fill("#username", "qa_ui_owner");
      await page.fill("#password", "QaPassword123!");
      await page.fill("#passwordConfirm", "QaPassword123-x");
      await page.click("#submitBtn");
      await page.waitForFunction(
        () => document.querySelector("#message")?.textContent.includes("两次输入的密码不一致")
      );
      return "mismatch message shown client-side";
    });

    await runner.case("A 浏览器初始化", "创建管理员后进入首页并显示账号 UI", async () => {
      await page.fill("#passwordConfirm", "QaPassword123!");
      await page.click("#submitBtn");
      await page.waitForURL((url) => url.pathname === "/");
      await page.waitForSelector(".nav-user");
      await page.waitForSelector(".nav-logout");
      await page.waitForSelector('a[href="/admin"]');
      assert.strictEqual(await page.locator(".nav-user").innerText(), "qa_ui_owner");
      assert.ok((await page.locator(".nav-user").getAttribute("title")).includes("今日生成"));
      await page.waitForFunction(() => {
        const badge = document.querySelector("#modeBadge");
        return badge && !badge.textContent.includes("…");
      });
      await shot(page, "02-owner-home.png");
      return "owner navbar: 管理 + username + 退出";
    });

    await runner.case("H 模板库", "首页内置模板可一键填入需求", async () => {
      const cards = page.locator(".template-card");
      await page.waitForSelector(".template-card");
      const count = await cards.count();
      assert.ok(count >= 6, `expected at least 6 templates, got ${count}`);
      const first = cards.first();
      const title = (await first.locator("h3").innerText()).trim();
      await first.locator("button").click();
      const requirement = await page.inputValue("#requirement");
      assert.ok(requirement.length > 30, "template did not fill requirement");
      assert.ok(
        (await page.locator("#hint").innerText()).includes(title),
        "template hint did not appear"
      );
      return `${count} templates; selected「${title}」`;
    });

    // -------- admin / invites ---------------------------------------------
    let inviteLink = "";
    await runner.case("B 浏览器管理员页", "管理员能创建邀请链接并看到用户列表", async () => {
      await page.click('a[href="/admin"]');
      await page.waitForURL("**/admin");
      await page.waitForSelector("#inviteForm");
      await page.fill("#inviteMaxUses", "2");
      await page.fill("#inviteExpiresDays", "7");
      await page.fill("#inviteGenerations", "50");
      await page.fill("#inviteRuns", "200");
      await page.fill("#inviteWorkflows", "50");
      // The actual ids are defined in admin.html; tolerate older ids.
      // (Set through labels if present.)
      await page.click("#createInviteBtn");
      await page.waitForSelector(".admin-link-input");
      inviteLink = await page.inputValue(".admin-link-input");
      assert.ok(inviteLink.includes("/register?invite="), inviteLink);
      assert.ok(await page.locator("#userList .admin-item").count() >= 1);
      await shot(page, "03-admin.png");
      return inviteLink.includes("/register?invite=") ? "invite link generated; owner listed" : "missing link";
    });

    await runner.case("A 浏览器登录", "退出后回到登录页", async () => {
      await page.click(".nav-logout");
      await page.waitForURL("**/login");
      await page.waitForSelector("#authForm");
      await shot(page, "04-login.png");
      return "logout -> /login";
    });

    // -------- register with invite ----------------------------------------
    await runner.case("C 浏览器成员流程", "通过邀请链接注册成员", async () => {
      await page.goto(inviteLink);
      await page.waitForSelector("#authForm");
      assert.ok((await page.inputValue("#invite")).length > 0, "invite not prefilled");
      await page.fill("#username", "qa_ui_member");
      await page.fill("#password", "QaPassword123!");
      await page.fill("#passwordConfirm", "QaPassword123!");
      await page.click("#submitBtn");
      await page.waitForURL((url) => url.pathname === "/");
      await page.waitForSelector(".nav-user");
      assert.strictEqual(await page.locator(".nav-user").innerText(), "qa_ui_member");
      assert.strictEqual(await page.locator('a[href="/admin"]').count(), 0);
      await shot(page, "05-member-home.png");
      return "member registered; no admin link";
    });

    await runner.case("C 浏览器成员流程", "成员访问 /admin 被重定向，管理 API 拒绝", async () => {
      await page.goto(`${base}/admin`);
      await page.waitForURL((url) => url.pathname === "/");
      const status = await page.evaluate(async () => {
        const response = await fetch("/api/admin/users");
        return response.status;
      });
      assert.strictEqual(status, 403);
      return "/admin redirected; /api/admin/users 403";
    });

    // -------- settings ------------------------------------------------------
    await runner.case("D 浏览器 API 设置", "自定义服务商保存并通过连接测试", async () => {
      await page.goto(`${base}/settings`);
      await page.waitForFunction(
        () => document.querySelector("#provider")?.options.length >= 2
      );
      await page.waitForFunction(
        () => (document.querySelector("#quotaNote")?.textContent || "").includes("今日用量")
      );
      // Provider preset must update the base URL, then switch to custom.
      await page.selectOption("#provider", "deepseek");
      const presetBase = await page.inputValue("#baseUrl");
      assert.ok(presetBase.includes("api.deepseek.com"), presetBase);
      await page.selectOption("#provider", "custom");
      await page.fill("#baseUrl", `http://127.0.0.1:${mock.port}/v1`);
      await page.selectOption("#modelSelect", "__custom__");
      await page.fill("#customModel", "deepseek-flash");
      await page.fill("#apiKey", MOCK_KEY);
      await page.click("#testBtn");
      await page.waitForFunction(
        () => (document.querySelector("#message")?.textContent || "").includes("连接成功"),
        null,
        { timeout: 15000 }
      );
      await page.click("#saveBtn");
      await page.waitForFunction(
        () => (document.querySelector("#message")?.textContent || "").includes("设置已保存"),
        null,
        { timeout: 15000 }
      );
      await page.waitForFunction(
        () => (document.querySelector("#keyStatus")?.textContent || "").includes("已配置")
      );
      await shot(page, "06-settings.png");
      return "preset + custom base URL + test connection + save";
    });

    await runner.case("E 浏览器生成", "生成不合格工作流时给出通俗原因", async () => {
      await page.goto(`${base}/`);
      await page.fill("#requirement", "FORCE_INVALID_WORKFLOW");
      await page.click("#generateBtn");
      await page.waitForSelector("#errorBanner:not(.hidden)", { timeout: 30000 });
      const title = (await page.locator("#errorBanner .banner-title").innerText()).trim();
      assert.strictEqual(title, "工作流还没生成完整");
      const message = await page.locator("#errorBanner .failure-message").innerText();
      assert.ok(message.includes("再生成一次"), message);
      assert.ok(await page.locator("#errorBanner .failure-details").count() >= 1);
      assert.ok(await page.locator("#errorBanner .failure-usage").count() >= 1);
      const visible = await page.locator("#errorBanner").evaluate((el) => {
        const clone = el.cloneNode(true);
        clone.querySelectorAll("details").forEach((node) => node.remove());
        return clone.textContent || "";
      });
      assert.ok(!/SCHEMA_|JSON|schema|LLM HTTP/i.test(visible), visible);
      const target = path.join(SHOTS, "07b-generation-error.png");
      await page.screenshot({ path: target, fullPage: false });
      screenshots.push({ name: "07b-generation-error.png", path: target });
      return "friendly title/message + collapsed technical details";
    });

    // -------- generate ------------------------------------------------------
    await runner.case("E 浏览器生成", "页面输入需求生成并进入 /try 编辑器", async () => {
      await page.goto(`${base}/`);
      await page.waitForSelector("#requirement");
      await page.fill("#requirement", "请根据需求生成一个可运行的工作流");
      await page.click("#generateBtn");
      await page.waitForURL("**/try", { timeout: 30000 });
      await page.waitForSelector("#tryContent:not(.hidden)");
      await page.waitForSelector("#graphContainer svg");
      await page.waitForFunction(
        () => document.querySelector("#wfName")?.textContent === "UI 自动化测试工作流"
      );
      assert.strictEqual(await page.locator("#validationBadge").innerText(), "校验通过");
      assert.ok((await page.locator("#meta").innerText()).includes("LLM 生成"));
      assert.strictEqual(await page.locator("#graphContainer g.node").count(), 1);
      const costText = await page.locator("#aiCostPanel").innerText();
      assert.ok(costText.includes("生成本工作流"), costText);
      assert.ok(costText.includes("生成工作流"), costText);
      assert.ok(/¥|\$/.test(costText), costText);
      await shot(page, "07-try-editor.png");
      return "generated flow rendered; cost panel shows per-call cost";
    });

    // -------- editor: node + connection + drag + delete + run + save --------
    await runner.case("F 可视化编辑器", "选中节点显示模块注释与编辑表单", async () => {
      await page.locator("#graphContainer g.node").first().click();
      await page.waitForSelector("#nodeForm:not(.hidden)");
      assert.strictEqual(await page.inputValue("#editName"), "回显输入");
      assert.strictEqual(await page.inputValue("#editComment"), "这是模块注释");
      return "node form + comment loaded";
    });

    await runner.case("F 可视化编辑器", "添加节点、连接节点并通过校验", async () => {
      await page.selectOption("#newNodeType", "tool");
      await page.click("#addNodeBtn");
      await page.waitForFunction(
        () => document.querySelector("#editName")?.value === "工具节点 1"
      );
      await page.fill("#editName", "QA 新增节点");
      await page.fill("#editComment", "由 UI 测试添加");
      await page.click("#applyNodeBtn");
      // Connecting tool_1 -> echo makes the graph connected.
      await page.selectOption("#connectionTarget", "echo");
      await page.click("#addConnectionBtn");
      await page.waitForSelector("#editValidation:not(.hidden)");
      await page.waitForFunction(
        () => (document.querySelector("#validationBadge")?.textContent || "") === "校验通过"
      );
      assert.strictEqual(await page.locator("#graphContainer g.node").count(), 2);
      assert.ok(await page.locator("#connectionList .connection-row").count() >= 1);
      return "node added, connected, validation badge = 校验通过";
    });

    await runner.case("F 可视化编辑器", "拖拽节点并持久化 layout", async () => {
      const node = page.locator("#graphContainer g.node").first();
      await node.scrollIntoViewIfNeeded();
      const box = await node.boundingBox();
      assert.ok(box, "node has no bounding box");
      await page.mouse.move(box.x + 40, box.y + 30);
      await page.mouse.down();
      await page.mouse.move(box.x + 110, box.y + 80, { steps: 8 });
      await page.mouse.up();
      await page.waitForTimeout(150);
      const layout = await page.evaluate(() => {
        try {
          return JSON.parse(sessionStorage.getItem("qwq.draft") || "{}").layout || {};
        } catch (err) {
          return {};
        }
      });
      const moved = Object.values(layout).some(
        (pos) => pos && Number.isFinite(pos.x) && Number.isFinite(pos.y)
      );
      assert.ok(moved, `layout not persisted: ${JSON.stringify(layout)}`);
      return `layout entries=${Object.keys(layout).length}`;
    });

    await runner.case("F 可视化编辑器", "运行修改后的工作流并得到成功结果", async () => {
      await page.fill("#run-input-0", "UI 测试输入");
      await page.click("#runBtn");
      await page.waitForFunction(
        () => (document.querySelector("#runMeta")?.textContent || "").includes("成功"),
        null,
        { timeout: 30000 }
      );
      assert.ok(await page.locator("#runOutputs .output-item").count() >= 1);
      assert.ok(await page.locator("#runTimeline li").count() >= 1);
      const costText = await page.locator("#aiCostPanel").innerText();
      assert.ok(costText.includes("试运行"), costText);
      assert.ok(costText.includes("节点："), costText);
      await shot(page, "08-editor-run.png", false);
      return "run succeeded; timeline + per-call run cost rendered";
    });

    await runner.case("F 可视化编辑器", "删除节点（确认弹窗）后校验仍通过", async () => {
      await page.locator("#graphContainer g.node").nth(1).click();
      await page.waitForSelector("#nodeForm:not(.hidden)");
      page.once("dialog", (dialog) => dialog.accept());
      await page.click("#deleteNodeBtn");
      await page.waitForFunction(
        () => document.querySelector("#graphContainer svg")?.querySelectorAll("g.node").length === 1
      );
      await page.waitForFunction(
        () => (document.querySelector("#validationBadge")?.textContent || "") === "校验通过"
      );
      return "node deleted; graph back to 1 node; validation passed";
    });

    await runner.case("F 可视化编辑器", "保存工作流并从工作流库中看到", async () => {
      await page.click("#saveBtn");
      await page.waitForSelector("#saveBanner:not(.hidden)");
      assert.ok((await page.locator("#saveBanner").innerText()).includes("已保存"));
      await page.goto(`${base}/workflows`);
      await page.waitForSelector(".wf-card");
      const cards = await page.locator(".wf-card").allInnerTexts();
      assert.ok(cards.some((text) => text.includes("UI 自动化测试工作流")));
      await shot(page, "09-workflows.png");
      return "saved workflow visible in library";
    });

    await runner.case("G 浏览器安全", "工作流名称的 HTML 按文本渲染，不触发 XSS", async () => {
      const xssName = '<img src=x onerror="window.__xss = 1">';
      const payload = { ...MOCK_WORKFLOW, id: "wf_ui_xss", name: xssName };
      const result = await page.evaluate(async ({ workflow }) => {
        const response = await fetch("/api/workflows", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ workflow, requirement: "xss check" }),
        });
        return { status: response.status, body: await response.json() };
      }, { workflow: payload });
      assert.strictEqual(result.status, 200, result.body);
      await page.reload();
      await page.waitForSelector(".wf-card");
      assert.strictEqual(await page.evaluate(() => window.__xss || 0), 0);
      assert.strictEqual(await page.locator(".wf-card img").count(), 0);
      assert.ok(
        (await page.locator(".wf-card h3").allInnerTexts()).some((text) => text.includes("<img"))
      );
      await shot(page, "10-xss-workflow-name.png");
      return "HTML displayed literally; no onerror execution";
    });

    await runner.case("A 浏览器登录", "登录表单：错误密码提示，正确密码可登录", async () => {
      await page.goto(`${base}/`);
      await page.waitForSelector(".nav-user");
      await page.click(".nav-logout");
      await page.waitForURL("**/login");
      await page.waitForSelector("#authForm");
      await page.fill("#username", "qa_ui_member");
      await page.fill("#password", "wrong-password");
      await page.click("#submitBtn");
      await page.waitForFunction(
        () => (document.querySelector("#message")?.textContent || "").includes("用户名或密码错误")
      );
      await page.fill("#password", "QaPassword123!");
      await page.click("#submitBtn");
      await page.waitForURL((url) => url.pathname === "/");
      await page.waitForSelector(".nav-user");
      assert.strictEqual(await page.locator(".nav-user").innerText(), "qa_ui_member");
      return "wrong-password error shown; correct password logs in";
    });

    await runner.case("B 浏览器管理员页", "管理员可在页面调整成员配额并持久化", async () => {
      await page.click(".nav-logout");
      await page.waitForURL("**/login");
      await page.fill("#username", "qa_ui_owner");
      await page.fill("#password", "QaPassword123!");
      await page.click("#submitBtn");
      await page.waitForURL((url) => url.pathname === "/");
      await page.click('a[href="/admin"]');
      await page.waitForURL("**/admin");
      await page.waitForSelector("#userList .admin-item");
      const memberItem = page.locator("#userList .admin-item").filter({ hasText: "qa_ui_member" });
      assert.strictEqual(await memberItem.count(), 1, "member row not found");
      await memberItem.locator('input[type="number"]').first().fill("60");
      await memberItem.locator("button", { hasText: "保存" }).click();
      await page.waitForFunction(
        () => (document.querySelector("#message")?.textContent || "").includes("用户配额已更新")
      );
      const saved = await page.evaluate(async () => {
        const response = await fetch("/api/admin/users");
        const data = await response.json();
        const match = (data.users || []).find((user) => user.username === "qa_ui_member");
        return { status: response.status, quota: match && match.quota };
      });
      assert.strictEqual(saved.status, 200);
      assert.strictEqual(saved.quota.daily_generations, 60);
      await shot(page, "11-admin-quota.png");
      await page.click(".nav-logout");
      await page.waitForURL("**/login");
      return "member daily_generations changed to 60 via admin UI";
    });

    await runner.case("A 浏览器登录", "移动端登录页无横向溢出", async () => {
      const mobile = await browser.newContext({
        baseURL: base,
        viewport: { width: 390, height: 844 },
        deviceScaleFactor: 2,
        isMobile: true,
        hasTouch: true,
        locale: "zh-CN",
      });
      const mobilePage = await mobile.newPage();
      await mobilePage.goto(`${base}/login`);
      await mobilePage.waitForSelector("#authForm");
      const overflow = await mobilePage.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth + 1
      );
      assert.strictEqual(overflow, false, "login page has horizontal overflow on mobile");
      const target = path.join(SHOTS, "12-mobile-login.png");
      await mobilePage.screenshot({ path: target, fullPage: true });
      screenshots.push({ name: "12-mobile-login.png", path: target });
      await mobile.close();
      return "mobile login rendered cleanly";
    });

    await context.close();
  } catch (err) {
    console.error("UI QA fatal error:", err);
    try {
      const fatalPage = browser ? await (await browser.newContext()).newPage() : null;
      if (fatalPage) await shot(fatalPage, "fatal.png");
    } catch (shotErr) {
      // ignore screenshot failure
    }
    throw err;
  } finally {
    try {
      if (browser) await browser.close();
    } catch (err) {}
    try {
      child.kill("SIGTERM");
      setTimeout(() => {
        try {
          child.kill("SIGKILL");
        } catch (err) {}
      }, 1500).unref();
    } catch (err) {}
    mock.server.close();
    fs.closeSync(logFd);
  }

  const summary = runner.summary();
  const result = {
    suite: "QwQ 浏览器 E2E QA (Playwright + Chromium)",
    started_at: new Date().toISOString(),
    browser: "Chromium headless via Playwright",
    base_url: base,
    mock_llm_port: mock.port,
    summary,
    results: runner.results,
    console_errors: consoleErrors,
    screenshots,
  };
  fs.writeFileSync(path.join(RUN_DIR, "ui_results.json"), JSON.stringify(result, null, 2));
  console.log("\n=== UI SUMMARY ===");
  console.log(JSON.stringify(summary));
  console.log("UI results:", path.join(RUN_DIR, "ui_results.json"));
  console.log("Screenshots:", SHOTS);
  process.exitCode =
    (summary.counts.FAIL || 0) + (summary.counts.ERROR || 0) > 0 ? 1 : 0;
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
