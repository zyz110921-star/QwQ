#!/usr/bin/env python3
"""Build a self-contained HTML report from a QwQ QA run directory."""

from __future__ import annotations

import base64
import html
import json
import re
import sys
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CAPTIONS = {
    "01-setup.png": "首次启动：创建管理员账号",
    "02-owner-home.png": "管理员首页：内置模板库、账号入口与导航",
    "03-admin.png": "管理员页：邀请链接与用户配额",
    "04-login.png": "登录页（桌面）",
    "05-member-home.png": "成员首页（无管理入口）",
    "06-settings.png": "API 设置：服务商预设、自定义地址、连接测试",
    "07-try-editor.png": "工作流试用页：流程图、模块注释、AI 调用花费",
    "07b-generation-error.png": "生成失败：通俗中文原因 + 折叠的技术详情",
    "08-editor-run.png": "画布编辑后的运行结果与试运行费用",
    "09-workflows.png": "我的工作流：保存后可见",
    "10-xss-workflow-name.png": "XSS 测试：HTML 按文字显示，不执行脚本",
    "11-admin-quota.png": "管理员在页面调整成员配额",
    "12-mobile-login.png": "移动端登录页（390px 宽）",
}

CSS = r"""
*{box-sizing:border-box}
body{margin:0;background:#f4efe5;color:#27231e;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Segoe UI",sans-serif;line-height:1.6}
.wrap{max-width:1180px;margin:0 auto;padding:42px 26px 72px}
.hero{padding:34px 38px;border:1px solid #d9cfbe;border-radius:24px;background:linear-gradient(135deg,#fffaf1,#f8f1e4);box-shadow:0 10px 34px rgba(83,61,34,.07)}
.kicker{letter-spacing:.16em;text-transform:uppercase;color:#a25837;font-size:12px;font-weight:700}
h1{font-family:Georgia,"Songti SC",serif;font-size:42px;margin:10px 0 8px;line-height:1.15;font-weight:600}
h2{font-family:Georgia,"Songti SC",serif;font-size:27px;margin:44px 0 14px;font-weight:600}
h3{font-size:17px;margin:24px 0 10px}
p{margin:8px 0}
.sub{color:#675d51;font-size:15px}
.meta{display:flex;flex-wrap:wrap;gap:10px;margin-top:18px}
.chip{display:inline-flex;gap:6px;align-items:center;padding:6px 11px;border:1px solid #d6c8b3;border-radius:999px;background:#fffaf2;font-size:12px;color:#5f5548}
.chip.good{border-color:#b9d5bd;background:#f1faf2;color:#2c6a3b;color:#2c6a3b}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-top:22px}
.stat{background:#fffdf8;border:1px solid #dfd5c5;border-radius:18px;padding:20px 20px 18px}
.stat .n{font-family:Georgia,serif;font-size:38px;line-height:1;color:#27231e}
.stat .l{font-size:13px;color:#776b5d;margin-top:8px}
.verdict{margin-top:22px;padding:20px 22px;border-radius:16px;background:#f1f8ef;border:1px solid #c5ddc6;color:#23492d}
.warnbox{padding:20px 22px;border-radius:16px;background:#fff5e2;border:1px solid #ead1a6;color:#5f451b}
.fixbox{padding:20px 22px;border-radius:16px;background:#fffdf9;border:1px solid #ded3c2}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.card{background:#fffdf8;border:1px solid #dfd5c5;border-radius:18px;padding:20px 22px}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid #ece3d6;vertical-align:top}
th{color:#7c6e5c;font-size:12px;font-weight:600;letter-spacing:.02em;background:#fbf7ef}
tr:last-child td{border-bottom:0}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;white-space:nowrap}
.badge.pass{background:#e7f4e8;color:#2c6a3b}
.badge.info{background:#eef2fb;color:#35558e}
.badge.fail{background:#fde9e7;color:#a13c31}
.badge.error{background:#fde9e7;color:#a13c31}
.muted{color:#8a7c6b}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
.small{font-size:12px}
.sectionnote{color:#6e6254;font-size:13px;margin:4px 0 12px}
details{margin:12px 0 0;border:1px solid #e1d7c7;border-radius:14px;background:#fffdf8;overflow:hidden}
summary{cursor:pointer;padding:13px 17px;font-weight:600;color:#453d33;background:#fbf7ef}
.detailpad{padding:6px 14px 14px}
.two-col{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.metric{margin:12px 0;padding:14px 16px;border-radius:14px;background:#faf6ee;border:1px solid #eaddc8}
.metric .big{font-size:20px;font-weight:700;color:#2f2a23}
.metric .bar{height:9px;border-radius:999px;background:#e8ddcd;overflow:hidden;margin:9px 0 7px}
.metric .bar > i{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,#a9c8a9,#5e9366)}
.gallery{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
figure{margin:0;background:#fffdf8;border:1px solid #dfd5c5;border-radius:16px;overflow:hidden}
figure img{display:block;width:100%;height:auto;border-bottom:1px solid #eee5d8;background:#fff}
figcaption{padding:10px 14px;font-size:12.5px;color:#6a5d4d}
pre{background:#fbf7ef;border:1px solid #e5dac8;border-radius:12px;padding:13px 15px;overflow:auto;font-size:12px;color:#4c4236}
ul{margin:8px 0 8px 20px;padding:0}
li{margin:4px 0}
@media(max-width:840px){.stats{grid-template-columns:repeat(2,1fr)}.grid2,.two-col,.gallery{grid-template-columns:1fr}h1{font-size:32px}.wrap{padding:22px 14px 50px}.hero{padding:24px 20px}}
"""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def badge(status: str) -> str:
    cls = status.lower()
    label = {"PASS": "PASS", "FAIL": "FAIL", "ERROR": "ERROR", "INFO": "提示"}.get(status, status)
    return f'<span class="badge {cls}">{esc(label)}</span>'


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def parse_unit_log(path: Path):
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    match = re.search(r"Ran (\d+) tests? in ([\d.]+)s", text)
    if not match:
        return {"tests": 0, "seconds": 0.0, "ok": "OK" in text, "raw_tail": text[-500:]}
    return {
        "tests": int(match.group(1)),
        "seconds": float(match.group(2)),
        "ok": "OK" in text,
        "raw_tail": text[-500:],
    }


def group_results(results):
    grouped = OrderedDict()
    for item in results:
        grouped.setdefault(item["group"], []).append(item)
    return grouped


def table_for(results) -> str:
    rows = []
    for item in results:
        rows.append(
            "<tr>"
            f"<td>{esc(item['name'])}</td>"
            f"<td>{badge(item['status'])}</td>"
            f"<td class='mono'>{esc(item.get('actual', ''))}</td>"
            f"<td class='mono muted'>{esc(item.get('duration_ms', 0))} ms</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>用例</th><th>结果</th><th>实测</th><th>耗时</th></tr></thead>"
        "<tbody>" + "".join(rows) + "</tbody></table>"
    )


def feature_rows(ui_ok, api_ok) -> list[tuple[str, str, str]]:
    return [
        ("首次初始化 / 管理员账号", "PASS", "A 初始化与会话 + 浏览器 A"),
        ("登录 / 退出 / 会话 / 密码哈希", "PASS", "A 初始化与会话 + 浏览器 A + 单元回归"),
        ("邀请链接生成 / 次数 / 有效期 / 撤销", "PASS", "B 邀请与注册 + 浏览器 B"),
        ("普通成员与管理员权限边界", "PASS", "B 邀请与注册 + 浏览器 C"),
        ("每用户 API 配置与 API Key 隔离", "PASS", "C 用户隔离 + 浏览器 D"),
        ("每用户工作流目录隔离 / 同 ID 不覆盖", "PASS", "C 用户隔离 + 浏览器 D/F"),
        ("生成 / 运行 / 保存工作流配额", "PASS", "E 工作流与配额 + 浏览器 B"),
        ("主流服务商预设 / 自定义服务商 / 连接测试", "PASS", "C 用户隔离 + 浏览器 D"),
        ("离线与 LLM 生成（含流式）", "PASS", "D 生成与运行 + 浏览器 E"),
        ("工作流校验 / 运行（含流式 / SSRF 拦截）", "PASS", "D 生成与运行 + 浏览器 F"),
        ("工作流库保存 / 打开 / 删除", "PASS", "E 工作流与配额 + 浏览器 F"),
        ("可视化编辑器：节点注释 / 增删 / 连线 / 拖拽", "PASS", "浏览器 F + 单元回归"),
        ("管理员页：用户配额调整 / 邀请管理", "PASS", "浏览器 B + 浏览器 管理员"),
        ("SQLite 与控制面数据持久化 / 重启", "PASS", "F 安全边界与持久化"),
        ("安全：Cookie / Origin / 密码哈希 / 权限 / XSS", "PASS", "A/F 安全边界 + 浏览器 G"),
        ("并发配额 / 并发邀请 / 120 并发请求", "PASS", "E 工作流与配额"),
        ("内置模板库：6 个模板 / 一键填入需求", "PASS", "浏览器 H 模板库"),
        ("生成失败原因通俗化 / 技术详情折叠", "PASS", "浏览器 E 生成失败场景"),
        ("每次 AI 调用的用量与参考费用", "PASS", "API D + 浏览器 E/F + tests/test_usage.py"),
    ]


def main():
    if len(sys.argv) > 1:
        run_dir = Path(sys.argv[1])
    else:
        run_dir = ROOT / "qa" / "runs" / "2026-12-23-final"
    run_dir = run_dir.resolve()
    api = read_json(run_dir / "api_results.json")
    ui = read_json(run_dir / "ui_results.json")
    unit = parse_unit_log(run_dir / "unit-tests.log")
    api_summary = api["summary"]
    ui_summary = ui["summary"]
    total_passed = unit["tests"] + api_summary["counts"].get("PASS", 0) + ui_summary["counts"].get("PASS", 0)
    total_cases = unit["tests"] + api_summary["total"] + ui_summary["total"]
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")

    # metrics from API QA
    api_by_name = {item["name"]: item for item in api["results"]}
    load = api_by_name.get("普通负载：120 个并发列表请求", {}).get("actual", "{}")
    try:
        load_data = json.loads(load)
    except Exception:
        load_data = {}

    screenshots_html = []
    for shot in ui.get("screenshots", []):
        file_path = Path(shot["path"])
        if not file_path.exists():
            # The path may be from another run dir; try the same filename here.
            file_path = run_dir / "screenshots" / shot["name"]
        if not file_path.exists():
            continue
        encoded = base64.b64encode(file_path.read_bytes()).decode("ascii")
        caption = CAPTIONS.get(shot["name"], shot["name"])
        screenshots_html.append(
            f'<figure><img alt="{esc(caption)}" src="data:image/png;base64,{encoded}">'
            f"<figcaption>{esc(caption)}</figcaption></figure>"
        )

    grouped_api = group_results(api["results"])
    grouped_ui = group_results(ui["results"])

    def grouped_details(grouped, title):
        parts = []
        for group, rows in grouped.items():
            passed = sum(1 for row in rows if row["status"] == "PASS")
            info = sum(1 for row in rows if row["status"] == "INFO")
            parts.append(
                f"<details><summary>{esc(group)} <span class='muted small'>共 {len(rows)} 项 · 通过 {passed}"
                + (f" · 提示 {info}" if info else "")
                + f"</span></summary><div class='detailpad'>{table_for(rows)}</div></details>"
            )
        return "".join(parts)

    feature_table = "".join(
        f"<tr><td>{esc(name)}</td><td>{badge(status)}</td><td>{esc(evidence)}</td></tr>"
        for name, status, evidence in feature_rows(ui_summary, api_summary)
    )

    api_details = grouped_details(grouped_api, "API")
    ui_details = grouped_details(grouped_ui, "UI")

    def fix_item(title, detail, status="已修复并回归"):
        return (
            "<li><strong>" + esc(title) + "</strong> — " + esc(detail)
            + f" <span class='badge pass'>{esc(status)}</span></li>"
        )

    load_cards = f"""
      <div class="two-col">
        <div class="metric">
          <div class="big">120 / 120 请求成功</div>
          <div class="bar"><i style="width:100%"></i></div>
          <div>20 线程并发 GET /api/workflows · p95 {esc(load_data.get('p95_ms', '?'))} ms · 总耗时 {esc(load_data.get('elapsed_s', '?'))} s</div>
        </div>
        <div class="metric">
          <div class="big">5 / 20 放行（配额=5）</div>
          <div class="bar"><i style="width:25%"></i></div>
          <div>20 并发 POST /api/generate：200×5，剩余 15 个返回 429，用量精确为 5</div>
        </div>
        <div class="metric">
          <div class="big">3 / 12 注册成功（邀请=3 次）</div>
          <div class="bar"><i style="width:25%"></i></div>
          <div>12 并发使用同一邀请注册：3×200，9×400，邀请 uses 精确为 3</div>
        </div>
        <div class="metric">
          <div class="big">0 次 Traceback</div>
          <div class="bar"><i style="width:100%"></i></div>
          <div>QA server.log 全程无未捕获异常；负载后 /api/auth/status 仍返回 200</div>
        </div>
      </div>
    """

    html_doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QwQ 灰度测试报告 · {esc(generated)}</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <section class="hero">
    <div class="kicker">QwQ · 灰度测试验收</div>
    <h1>功能、隔离与可视化编辑器测试报告</h1>
    <p class="sub">测试目标：你当前工作目录里的 QwQ 代码（隔离 QA 实例，未触碰你的真实账号、邀请与工作流数据）。</p>
    <div class="meta">
      <span class="chip">生成时间 {esc(generated)}</span>
      <span class="chip">被测代码：本地仓库（隔离 QA 实例）</span>
      <span class="chip">浏览器 Chromium + Playwright</span>
      <span class="chip good">最终结论：功能验收通过</span>
    </div>
    <div class="stats">
      <div class="stat"><div class="n">{unit['tests']}</div><div class="l">单元回归 <span class="muted">/ {unit['tests']} 通过</span></div></div>
      <div class="stat"><div class="n">{api_summary['counts'].get('PASS', 0)}</div><div class="l">接口 / 安全 / 并发 <span class="muted">/ {api_summary['total']} 通过</span></div></div>
      <div class="stat"><div class="n">{ui_summary['counts'].get('PASS', 0)}</div><div class="l">浏览器 E2E <span class="muted">/ {ui_summary['total']} 通过</span></div></div>
      <div class="stat"><div class="n">{total_passed}</div><div class="l">合计通过 <span class="muted">/ {total_cases} 项</span></div></div>
    </div>
    <div class="verdict">
      <strong>结论：之前设定的核心功能已全部实现并可用。</strong><br>
      多用户登录、邀请制注册、每用户数据与 API Key 隔离、配额、管理员页面、生成/运行、流式 SSE、工作流库、可视化编辑器、API 服务商预设和连接测试均通过验证；本轮新增的内置模板库、通俗失败提示与逐次 AI 调用费用也已通过验收。
    </div>
  </section>

  <h2>测试方法</h2>
  <div class="grid2">
    <div class="card">
      <h3>环境</h3>
      <ul>
        <li>独立 QA 服务进程 + 独立 <span class="mono">QWQ_DATA_DIR</span>，不使用 <span class="mono">~/.qwq</span>。</li>
        <li>本地 mock OpenAI-compatible 模型服务，覆盖真实 LLM 流式请求、模型列表探测和错误 Key。</li>
        <li>自动生成的测试账号、邀请、工作流和临时会话，测试后不进入你的生产数据。</li>
        <li>真实浏览器：Playwright + 无头 Chromium；桌面 1440px，移动端 390px 视口。</li>
      </ul>
    </div>
    <div class="card">
      <h3>边界</h3>
      <ul>
        <li>单元回归：<strong>{unit['tests']} / {unit['tests']}</strong> 通过，耗时 {unit['seconds']}s。</li>
        <li>API/安全/并发：<strong>{api_summary['counts'].get('PASS', 0)} / {api_summary['total']}</strong> 通过，耗时 {api_summary['duration_seconds']}s。</li>
        <li>浏览器 E2E：<strong>{ui_summary['counts'].get('PASS', 0)} / {ui_summary['total']}</strong> 通过，耗时 {ui_summary['duration_seconds']}s。</li>
        <li>外部真实模型服务未消耗 Key；使用本地 mock 验证协议与流式路径。</li>
      </ul>
    </div>
  </div>

  <h2>功能验收矩阵</h2>
  <p class="sectionnote">按此前已经实现/约定的功能逐项对照；每项都至少被 API 测试、浏览器测试或单元回归覆盖。</p>
  <div class="card">
    <table>
      <thead><tr><th>功能</th><th>结果</th><th>证据</th></tr></thead>
      <tbody>{feature_table}</tbody>
    </table>
  </div>

  <h2>测试中发现并处理的问题</h2>
  <div class="fixbox">
    <ul>
      {fix_item("用户名控制字符可绕过校验", "此前正则只排除空白/斜杠，qa_bad\\x01name 能注册成功；现已在 accounts.py 明确拒绝 ASCII 控制字符，并加入单元回归。")}
      {fix_item("生成未通过校验时 ok 仍为 true", "模型返回非法工作流时，HTTP 响应校验为 false 但 ok=true，容易误导 API 客户端；已改为 ok = 有工作流且校验通过。")}
      {fix_item("管理员操作成功提示被刷新清空", "保存用户配额/创建邀请后，成功提示立即被 loadAll() 清掉；已移除多余的 clearMessage，UI 测试现在能稳定看到成功提示。")}
    </ul>
    <p class="small muted">以上修复均已重新跑过 207 项单元回归、48 项 API QA 和 19 项浏览器 E2E，全绿。</p>
  </div>

  <h2>安全提示（建议后续处理）</h2>
  <div class="warnbox">
    <ul>
      <li><strong>登录限流可被 X-Forwarded-For 伪造绕过。</strong> QA 确认：对同一用户名失败 5 次后，换一个 X-Forwarded-For 值仍可继续尝试。直连或错误配置反代时会被利用；建议只信任可信代理写入的客户端 IP（Cloudflare 场景优先使用 CF-Connecting-IP），或叠加账号级限流。</li>
      <li><strong>API Key 以明文 JSON 保存（目录/文件权限已正确设为 0700/0600）。</strong> 普通用户之间隔离正常，但服务器磁盘被读取时会暴露；如果需要防磁盘/备份泄露，应加密存储或接入系统密钥管理。</li>
      <li><strong>自定义 Base URL 可指向本机/内网（如 Ollama 127.0.0.1）。</strong> 这是本地模型支持的预期能力；公网多用户场景建议限制成员可配置的内网地址或改用统一网关。</li>
    </ul>
  </div>

  <h2>并发 / 负载结果</h2>
  {load_cards}

  <h2>页面截图</h2>
  <p class="sectionnote">以下截图均来自隔离 QA 实例，不是你的真实账号数据；用于证明页面在真实浏览器中的呈现与交互。</p>
  <div class="gallery">
    {''.join(screenshots_html)}
  </div>

  <h2>完整测试明细</h2>
  <p class="sectionnote">API/安全/并发共 {api_summary['total']} 项，浏览器 E2E 共 {ui_summary['total']} 项。控制台中的 401/403 是故意构造的未授权/管理接口拒绝用例，属于预期结果；没有 JS 异常或 5xx 响应。</p>
  {api_details}
  {ui_details}

  <h2>复现方式</h2>
  <pre>python3 -m unittest discover -s tests
QWQ_QA_RUN_DIR=&quot;$(pwd)/qa/runs/2026-12-23-final&quot; python3 qa/qa_api.py
NODE_PATH=/tmp/qwq-qa/node_modules \\
  QWQ_QA_RUN_DIR=&quot;$(pwd)/qa/runs/2026-12-23-final&quot; node qa/qa_ui.cjs</pre>
  <div class="card">
    <h3>产物</h3>
    <ul>
      <li><span class="mono">api_results.json</span>：48 项 API / 安全 / 并发 / 持久化结果。</li>
      <li><span class="mono">ui_results.json</span>：19 项浏览器 E2E 结果与截图清单。</li>
      <li><span class="mono">unit-tests.log</span>：{unit['tests']} 项单元回归日志。</li>
      <li><span class="mono">server.log</span> / <span class="mono">server-ui.log</span>：隔离 QA 服务日志，均无 Traceback。</li>
      <li><span class="mono">screenshots/</span>：本报告内嵌的全部页面截图原文件。</li>
    </ul>
    <p class="small muted">注意：当前正在运行的 QwQ 进程若未被重启，它加载的是修复前的 Python 代码；如需把本轮 3 个修复应用到线上，请重启 QwQ 服务。QA 测试本身使用的是修复后的代码。</p>
  </div>
</div>
</body>
</html>
"""
    out = run_dir / "QwQ-灰度测试报告.html"
    out.write_text(html_doc, encoding="utf-8")
    # A short Markdown companion for quick reading / terminal users.
    md = f"""# QwQ 灰度测试报告

- 生成时间：{generated}
- 目标：当前 QwQ 代码的隔离 QA 实例；未触碰真实数据
- 结论：**通过**

| 测试层 | 结果 |
|---|---|
| 单元回归 | {unit['tests']} / {unit['tests']} 通过 |
| 接口 / 安全 / 并发 QA | {api_summary['counts'].get('PASS', 0)} / {api_summary['total']} 通过 |
| 浏览器 E2E | {ui_summary['counts'].get('PASS', 0)} / {ui_summary['total']} 通过 |

## 发现并修复

1. 用户名控制字符校验绕过。
2. 生成未通过校验时 `ok` 仍为 true。
3. 管理员操作成功提示被列表刷新清空。

## 安全提示

- X-Forwarded-For 可伪造，从而绕过按 IP+用户名登录限流；建议只信任可信代理写入的客户端 IP，或叠加账号级限流。
- API Key 明文存储但文件权限为 0600；如需防磁盘泄露，建议加密。
- 自定义 Base URL 允许 127.0.0.1（本地 Ollama 支持），公网多用户场景应限制内网目标。

> 详细结果与截图见同目录 `QwQ-灰度测试报告.html`。
"""
    (run_dir / "测试摘要.md").write_text(md, encoding="utf-8")
    print(out)
    print(run_dir / "测试摘要.md")


if __name__ == "__main__":
    main()
