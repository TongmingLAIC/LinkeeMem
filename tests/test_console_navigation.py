"""栏目写入网址，刷新恢复，并跟随浏览器前进、后退。"""
import shutil
import subprocess
import unittest
from pathlib import Path

NODE = shutil.which("node")
SCRIPT = Path(__file__).resolve().parents[1] / "src/linkeemem/console/app.js"
CHECK = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const script = fs.readFileSync(process.argv[1], 'utf8');
new vm.Script(script);
const sections = script.slice(script.indexOf('const SECTIONS ='), script.indexOf('const RANGES ='));
const navigation = script.slice(script.indexOf('function sectionFromHash('), script.indexOf('function renderSection('));
const startup = script.slice(script.indexOf('/* ---- 启动 ---- */'), script.lastIndexOf('})();'));
function boot(hash, token = '') {
  const listeners = {};
  const rendered = [];
  const calls = [];
  const state = {section:'overview', filters:{kind:'fact'}, token:''};
  const context = vm.createContext({
    state, window:{location:{hash}, addEventListener:(name, fn) => listeners[name] = fn},
    sessionStorage:{getItem:key => {assert.equal(key, 'linkee.console.token'); return token;}},
    TOKEN_KEY:'linkee.console.token', render:() => rendered.push(state.section),
    closeDrawer:() => calls.push('close'), connect:async () => calls.push('connect'),
    guarded:fn => fn(), loginMessage:'',
  });
  vm.runInContext(sections + navigation + startup, context);
  return {context, state, listeners, rendered, calls};
}
for (const section of ['overview','memories','shortcuts','kb','db','graph','skills','requests']) {
  const app = boot('#' + section);
  assert.equal(app.state.section, section);
  assert.deepEqual(app.rendered, [section]);
}
for (const hash of ['', '#invalid', '#__proto__', '#%E0%A4%A']) {
  assert.equal(boot(hash).state.section, 'overview');
}
const app = boot('#db', 'session-token');
assert.deepEqual(app.calls, ['connect']);
vm.runInContext('go("kb", {kind:"decision"})', app.context);
assert.equal(app.context.window.location.hash, '#kb');
assert.equal(app.state.filters.kind, 'decision');
assert.equal(boot(app.context.window.location.hash).state.section, 'kb');
const renders = app.rendered.length;
app.listeners.hashchange();
assert.equal(app.rendered.length, renders); // click-induced hash event must not render twice
app.context.window.location.hash = '#db'; // Back
app.listeners.hashchange();
assert.equal(app.state.section, 'db');
app.context.window.location.hash = '#kb'; // Forward
app.listeners.hashchange();
assert.equal(app.state.section, 'kb');
app.context.window.location.hash = '#unknown';
app.listeners.hashchange();
assert.equal(app.state.section, 'overview');
vm.runInContext('go("__proto__")', app.context);
assert.equal(app.state.section, 'overview');
assert.equal(app.context.window.location.hash, '#overview');
"""


class ConsoleNavigationTests(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is required for the navigation check")
    def test_refresh_history_and_invalid_routes(self):
        subprocess.run([NODE, "-e", CHECK, str(SCRIPT)], check=True, capture_output=True, text=True)
