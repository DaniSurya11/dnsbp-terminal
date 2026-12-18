#!/usr/bin/env python3
"""Canonical zero-dependency guardrail & verification runner for DNSBP Terminal.

Checks (7 automated gates):
1. Python AST syntax, zero non-stdlib runtime imports & zero cross-module private imports
2. Single-source APP_VERSION parity across backend, frontend, docs & deploy templates
3. Zero broken local file:/// links in Markdown docs
4. Deploy & VPS hardening checks (pinned gmgn-cli, non-root backup cron, fail-closed auth, Caddy headers)
5. Frontend JavaScript syntax check (`node --check`) & complete Frontend <-> Backend /api/* route parity
6. Shell script syntax check (`bash -n deploy/*.sh` on Linux/CI)
7. Full automated test suite (`test_radar.py`)
"""

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_MODULES = [
    "net_utils.py",
    "alerts.py",
    "auditor.py",
    "db.py",
    "gmgn_client.py",
    "live_prices.py",
    "narrative.py",
    "radar_engine.py",
    "server.py",
    "solana_rpc.py",
]
LOCAL_MOD_NAMES = {os.path.splitext(f)[0] for f in PROD_MODULES}


def fail(msg: str) -> None:
    print(f"[CHECK FAIL] {msg}", file=sys.stderr)
    sys.exit(1)


def check_python_ast_and_imports() -> None:
    stdlib = set(sys.stdlib_module_names)
    for fname in PROD_MODULES:
        fpath = os.path.join(ROOT, fname)
        if not os.path.isfile(fpath):
            fail(f"Missing production module: {fname}")
        src = open(fpath, encoding="utf-8").read()
        tree = ast.parse(src, filename=fname)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib and top not in LOCAL_MOD_NAMES:
                        fail(f"{fname}:{node.lineno} imports non-stdlib module '{alias.name}'")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top not in stdlib and top not in LOCAL_MOD_NAMES:
                    fail(f"{fname}:{node.lineno} imports from non-stdlib module '{node.module}'")
                if top in LOCAL_MOD_NAMES:
                    for alias in node.names:
                        if alias.name.startswith("_"):
                            fail(f"{fname}:{node.lineno} imports private symbol '{alias.name}' from '{node.module}'")
    print(f"[CHECK 1/7] AST, stdlib-only & import hygiene OK ({len(PROD_MODULES)} modules)")


def check_version_parity() -> str:
    net_src = open(os.path.join(ROOT, "net_utils.py"), encoding="utf-8").read()
    m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', net_src, re.M)
    if not m:
        fail("APP_VERSION not found in net_utils.py")
    ver = m.group(1)
    targets = [
        ("pyproject.toml", f'version = "{ver}"'),
        ("README.md", f"V{ver}"),
        ("static/index.html", f"V{ver}"),
        ("deploy/dnsbp-terminal.service", f"V{ver}"),
        ("deploy/install_vps.sh", f"V{ver}"),
        ("start_24x7.ps1", f"V{ver}"),
        ("start_radar.bat", f"V{ver}"),
    ]
    for rel, needle in targets:
        txt = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        if needle not in txt:
            fail(f"Version drift in {rel}: expected '{needle}'")
    print(f"[CHECK 2/7] Single-source version parity OK (V{ver})")
    return ver


def check_docs_links() -> None:
    md_files = ["README.md", "AGENTS.md", "GLOSSARY.md", "CODING_STANDARDS.md"]
    for sub in ("docs", os.path.join("docs", "adr")):
        dpath = os.path.join(ROOT, sub)
        if os.path.isdir(dpath):
            for fn in sorted(os.listdir(dpath)):
                if fn.endswith(".md"):
                    md_files.append(os.path.join(sub, fn))
    for rel in md_files:
        fpath = os.path.join(ROOT, rel)
        if not os.path.isfile(fpath):
            continue
        txt = open(fpath, encoding="utf-8").read()
        if "](file:///" in txt:
            fail(f"Broken local machine file:/// link found in {rel}")
    print(f"[CHECK 3/7] Docs link hygiene OK ({len(md_files)} markdown files)")


def check_deploy_hygiene() -> None:
    inst = open(os.path.join(ROOT, "deploy", "install_vps.sh"), encoding="utf-8").read()
    if "gmgn-cli@" not in inst:
        fail("deploy/install_vps.sh must pin gmgn-cli@<version>")
    if "root /usr/local/bin/dnsbp-backup.sh" in inst:
        fail("deploy/install_vps.sh must run dnsbp-backup.sh as ${RUN_USER}, never root")
    svc = open(os.path.join(ROOT, "deploy", "dnsbp-terminal.service"), encoding="utf-8").read()
    if "EnvironmentFile=-" in svc:
        fail("deploy/dnsbp-terminal.service must not use fail-open EnvironmentFile=-")
    if "--require-auth" not in svc:
        fail("deploy/dnsbp-terminal.service must pass --require-auth")
    caddy = open(os.path.join(ROOT, "deploy", "Caddyfile.template"), encoding="utf-8").read()
    if 'Referrer-Policy "no-referrer"' not in caddy:
        fail('deploy/Caddyfile.template must enforce Referrer-Policy "no-referrer"')
    dep = open(os.path.join(ROOT, "deploy", "deploy.sh"), encoding="utf-8").read()
    if "code_latest_verified.tar.gz" not in dep:
        fail("deploy/deploy.sh must separate code_latest_verified.tar.gz from code_latest_prev.tar.gz")
    if "readlink -f" in dep or "readlink -e" not in dep:
        fail("deploy/deploy.sh must use readlink -e (not readlink -f) so non-existent symlinks resolve empty")
    if "--max-time" not in dep:
        fail("deploy/deploy.sh /healthz curl must specify --max-time")
    rb_fn = re.search(r"rollback_code\(\)\s*\{([\s\S]*?)\n\}", dep)
    if not rb_fn or "if run_as_app git" not in rb_fn.group(1) or "if run_as_app tar" not in rb_fn.group(1):
        fail("deploy/deploy.sh rollback_code() must explicitly check git/tar exit status (set -e is disabled inside if)")
    if 'SRC_DIR="$(cd "${SRC_DIR}" && pwd)"' not in dep:
        fail("deploy/deploy.sh must canonicalize relative --from SRC_DIR before cd APP_DIR")
    rb = open(os.path.join(ROOT, "deploy", "rollback.sh"), encoding="utf-8").read()
    if "readlink -f" in rb or "readlink -e" not in rb:
        fail("deploy/rollback.sh must use readlink -e (not readlink -f)")
    if "--max-time" not in rb:
        fail("deploy/rollback.sh /healthz curl must specify --max-time")
    if "--max-time 5" not in inst and "--max-time 10" not in inst.split("8787/healthz")[0].splitlines()[-1]:
        fail("deploy/install_vps.sh /healthz curl must specify --max-time")
    rst = open(os.path.join(ROOT, "deploy", "restore_db.sh"), encoding="utf-8").read()
    if 'cp -a "${DB_PATH}" "${SAFETY_DB}"' not in rst:
        fail("deploy/restore_db.sh must fall back to raw cp -a if sqlite3 .backup fails on a corrupt DB")
    if '[[ ! -s "${TMP_DB}" ]]' not in rst and 'test -s "${TMP_DB}"' not in rst:
        fail("deploy/restore_db.sh must reject empty 0-byte backups (PRAGMA quick_check returns ok on 0 bytes)")
    if "sqlite_master" not in rst:
        fail("deploy/restore_db.sh must verify required schema tables before stopping service")
    if "id -gn" not in rst or "--max-time" not in rst or "mv -f" not in rst:
        fail("deploy/restore_db.sh must use id -gn, atomic mv -f stage swap, and curl --max-time")
    git_bin = shutil.which("git")
    if git_bin and os.path.isdir(os.path.join(ROOT, ".git")):
        exec_files = [
            "deploy/backup_db.sh",
            "deploy/deploy.sh",
            "deploy/install_vps.sh",
            "deploy/restore_db.sh",
            "deploy/rollback.sh",
            "scripts/check.py",
        ]
        res = subprocess.run([git_bin, "-C", ROOT, "ls-files", "--stage", "--", *exec_files], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            for line in res.stdout.strip().splitlines():
                parts = line.split()
                if parts and parts[0] != "100755":
                    fail(f"Executable script missing 100755 git mode: {line}")
    print("[CHECK 4/7] Deploy & VPS hardening checks OK")


def check_frontend_js_and_routes() -> None:
    html_src = open(os.path.join(ROOT, "static", "index.html"), encoding="utf-8").read()
    m = re.search(r"<script>([\s\S]*?)</script>", html_src)
    if not m:
        fail("No <script> block found in static/index.html")
    js = m.group(1)
    node_bin = shutil.which("node")
    if node_bin:
        tf = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8")
        try:
            tf.write(js)
            tf.close()
            res = subprocess.run([node_bin, "--check", tf.name], capture_output=True, text=True)
            if res.returncode != 0:
                fail(f"Frontend JS syntax error:\n{res.stderr}")
            # F-26: Lightweight Node VM unit check of fmtBarTime, pollState banner, renderPaperView, applyDeltaPacket
            vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const jsCode = fs.readFileSync(process.argv[1], 'utf8');
const els = new Map();
function mkEl(id) {
  return {
    id, textContent: '', innerHTML: '', value: '', title: '',
    style: {}, dataset: {},
    classList: { _s: new Set(), add(c){this._s.add(c);}, remove(c){this._s.delete(c);}, toggle(c, f){ f ? this._s.add(c) : this._s.delete(c); }, contains(c){return this._s.has(c);} },
    querySelectorAll(){ return []; }, closest(){ return null; }, getBoundingClientRect(){ return {top: 0}; },
  };
}
['sseDot','feedTxt','connBanner','quotaLabel','quotaTxt','liveDot','pauseBtn','soundBtn','cntSignals','cntArmed','cntPaper','cntWatch','cntEarly','cntHistory','leftBody','sortWrap','globalSearch','sortBy','marqueeTrack','pkLocked','pkEquity','pkPnl','pkPnlPct','pkBestMult','eqLiveBadge'].forEach(k => els.set(k, mkEl(k)));
const sandbox = {
  console, Math, Date, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, Error, Promise, parseFloat, parseInt, isNaN, isFinite, encodeURIComponent, decodeURIComponent,
  document: {
    hidden: false, body: { classList: mkEl('body').classList }, documentElement: { scrollHeight: 1000, clientHeight: 800 },
    getElementById: (id) => { if (!els.has(id)) els.set(id, mkEl(id)); return els.get(id); },
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  window: { addEventListener: () => {}, innerHeight: 800, scrollY: 0, matchMedia: () => ({ matches: true }), innerWidth: 1200 },
  navigator: {},
  localStorage: { _m: new Map(), getItem(k){return this._m.get(k)||null;}, setItem(k,v){this._m.set(k, String(v));} },
  EventSource: function(){ this.close = () => {}; this.readyState = 1; },
  fetch: async () => ({ ok: false, status: 503, json: async () => ({}) }),
  setInterval: () => 1, clearInterval: () => {}, setTimeout: () => 1, clearTimeout: () => {}, requestAnimationFrame: () => 1,
  confirm: () => false, prompt: () => '', alert: () => {},
};
sandbox.window.document = sandbox.document;
vm.createContext(sandbox);
const testHarness = `
;(async function() {
  const tStr = fmtBarTime(1734500000, false);
  if (!tStr || !tStr.includes(':')) throw new Error('fmtBarTime failed: ' + tStr);
  STATE = {
    state_rev: 1, alert_seq: 0, trending_1h: [], signals: [], armed: [], watchlist: [], early_discovery: [], history: [],
    discovery_metrics: { total_discovered: 2, early_discovered_count: 1, graduated_from_early_count: 1, pre_pump_1_5x_count: 1, pre_pump_1_5x_rate_pct: 50.0, pre_pump_2x_count: 1, pre_pump_2x_rate_pct: 50.0, by_scoring_version: { v1: { count: 1 }, v2: { count: 1, pre_pump_2x_count: 1, pre_pump_2x_rate_pct: 100.0 } }, top_pre_pump: [] },
    manual_audits: {}, paper_audits: {}, logs: [], rate_limit: { used: 0, limit: 10 },
    price_feed: { source: 'Jupiter', sol_usd: 200 },
    circuit_breaker: { tripped: true, reasons: ['Daily loss'] },
    settings: { post_tp1_bep_pct: 3, post_tp1_trailing_mult: 1.55, post_tp1_trailing_pct: 16, slippage_pct: 1.5, gas_fee_usd: 0.35 },
    analytics: { by_source: [], by_score: [], by_mc_tier: [], exit_breakdown: [] },
    paper_summary: { starting_budget: 150, available_cash: 114.65, locked_usd: 35, current_equity: 149.65, net_pnl_usd: -0.35, net_pnl_pct: -0.2, best_mult: 1.0, win_rate_pct: 0, wins: 0, losses: 1, closed_count: 85, open_count: 1, total_fees_usd: 0.35, equity_curve: [], live_readiness: { status: 'UNREADY', min_trades: 30, pf_min: 1.4, max_dd_limit: 25 } },
    paper_trades: [{ id: 9, address: 'TOK1111111111111111111111111111111111111111', symbol: 'TOK', name: 'Token', status: 'OPEN', entry_ts: 1734500000, entry_price: 1.0, entry_mc: 1000000, current_price: 1.2, current_mc: 1200000, peak_price: 1.2, peak_mult: 1.2, initial_usd: 35, remaining_frac: 1.0, realized_usd: 0, sl_price: 0.8, tp1_price: 1.4, tp2_price: 2.0, tp3_price: 3.0, fee_usd: 0.35, trailing_stop_price: 0, events_log: [] }],
  };
  CLOSED_PNL_BASELINE = 0;
  const pHtml = renderPaperView();
  if (!pHtml.includes('cbAlertBanner') || !pHtml.includes('paperTruncNote') || !pHtml.includes('+$6.65') || !pHtml.includes('Pre-Pump Discovery')) {
    throw new Error('renderPaperView missing CB banner / trunc note / live KPI / Pre-Pump Discovery!');
  }
  const eHtml = renderTokenTable([{ address: 'ED111', symbol: 'ERL', mc: 120000, liquidity: 20000, score: 78, detail: { scoring_v2: true, hold_tag: 'PANTAU' }, reasons: ['Breakout'] }], 'early');
  if (!eHtml.includes('ERL') || !eHtml.includes('PANTAU')) {
    throw new Error('renderTokenTable(early) failed: ' + eHtml);
  }
  applyDeltaPacket({ state_rev: 1, rate_limit: { used: 1, limit: 10 }, price_feed: { source: 'Jupiter', sol_usd: 205 }, prices: { TOK1111111111111111111111111111111111111111: { p: 1.3, mc: 1300000 } } });
  if (Math.abs(STATE.paper_trades[0].current_price - 1.3) > 1e-9) throw new Error('applyDeltaPacket failed');
  POLL_FAIL_COUNT = 0;
  await pollState(true);
  await pollState(true);
  const b = document.getElementById('connBanner');
  if (b.style.display !== 'block') throw new Error('pollState failed to display connBanner after 2 errors');
  return 'OK';
})()
`;
vm.runInContext(jsCode + testHarness, sandbox).then(() => process.exit(0)).catch(err => { console.error(err); process.exit(1); });
"""
            vm_res = subprocess.run([node_bin, "-e", vm_script, tf.name], capture_output=True, text=True)
            if vm_res.returncode != 0:
                fail(f"Frontend Node VM test failed:\n{vm_res.stderr or vm_res.stdout}")
        finally:
            if os.path.exists(tf.name):
                os.unlink(tf.name)
    else:
        print("[CHECK 5/7] Skipping node --check & VM test (node not found on PATH)")

    srv_src = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
    srv_routes = set(re.findall(r'parsed\.path\s*==\s*"(/api/[a-z0-9/_-]+)"', srv_src))
    ui_routes = set(re.findall(r"['\"](/api/[a-z0-9/_-]+)(?:[?'\"])", js))
    missing = sorted(ui_routes - srv_routes)
    if missing:
        fail(f"Frontend calls /api/* routes missing in server.py: {missing}")
    if "function computeAuditContentKey(" not in js:
        fail("static/index.html must key Inspector topKey/subKey off computeAuditContentKey (not updated_ts alone)")
    print(f"[CHECK 5/7] Frontend JS syntax & /api/* route parity OK ({len(ui_routes)} UI routes verified)")


def check_shell_syntax() -> None:
    bash_bin = shutil.which("bash")
    sh_files = [
        os.path.join("deploy", fn)
        for fn in sorted(os.listdir(os.path.join(ROOT, "deploy")))
        if fn.endswith(".sh")
    ]
    if bash_bin and os.name != "nt":
        for rel in sh_files:
            res = subprocess.run([bash_bin, "-n", os.path.join(ROOT, rel)], capture_output=True, text=True)
            if res.returncode != 0:
                fail(f"Bash syntax error in {rel}:\n{res.stderr}")
        print(f"[CHECK 6/7] Shell syntax check OK ({len(sh_files)} scripts)")
    else:
        print(f"[CHECK 6/7] Shell syntax check deferred to Linux/CI ({len(sh_files)} scripts present)")


def run_tests() -> None:
    res = subprocess.run([sys.executable, os.path.join(ROOT, "test_radar.py")], cwd=ROOT)
    if res.returncode != 0:
        fail("test_radar.py failed")
    print("[CHECK 7/7] Automated test suite PASSED")


def main() -> None:
    check_python_ast_and_imports()
    check_version_parity()
    check_docs_links()
    check_deploy_hygiene()
    check_frontend_js_and_routes()
    check_shell_syntax()
    run_tests()
    print("\nALL DNSBP GUARDRAIL CHECKS PASSED!")


if __name__ == "__main__":
    main()
