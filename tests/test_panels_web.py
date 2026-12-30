"""在内存中的 DOM 和 fetch 替身下运行网页脚本，不创建网络连接。"""

import shutil
import subprocess
import unittest
from pathlib import Path


NODE = shutil.which("node")
HTML = Path(__file__).resolve().parents[1] / "app/web_ui/index.html"


@unittest.skipUnless(NODE, "网页脚本测试需要 Node.js")
class WebScriptTests(unittest.TestCase):
    def test_web_controls_use_real_elements_and_only_send_changed_material(self):
        script = r"""
const assert = require('node:assert/strict');
const html = require('node:fs').readFileSync(0, 'utf8');
const dom = new Map();
class Element {
  constructor() {
    this.attributes = {}; this.dataset = {}; this.style = {}; this.value = '';
    this.children = []; this.listeners = {}; this.selectors = {};
    this.classList = {add(){}, remove(){}, toggle(){}};
  }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key] ?? null; }
  set value(x) { this._value = String(x); }
  get value() { return this._value; }
  set innerHTML(x) { this.children = []; }
  appendChild(child) { this.children.push(child); if (child.id) dom.set(child.id, child); }
  replaceChildren() { this.children = []; }
  querySelectorAll() { return []; }
  querySelector(key) { return this.selectors[key] ??= new Element(); }
  addEventListener(name, fn) { (this.listeners[name] ??= []).push(fn); }
  focus() { document.activeElement = this; }
  select() { this.selected = true; }
  async emit(name) { for (const fn of this.listeners[name]) await fn({target:this, isTrusted:true}); }
}
const get = id => { assert(dom.has(id), 'missing #' + id); return dom.get(id); };
for (const [tag, id] of html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g)) {
  const e = new Element();
  e.min = tag.match(/\bmin="([^"]+)"/)?.[1];
  e.max = tag.match(/\bmax="([^"]+)"/)?.[1];
  dom.set(id, e);
}
const document = { getElementById:get, addEventListener(){}, createElement:()=>new Element(),
  querySelectorAll:()=>[], querySelector:()=>({dataset:{page:'interview'}}) };
const company = name => ({company:name, company_text:'info-' + name, tp_text:'points-' + name, companies:['A','B']});
const stream_models = ['original','other'].map(value=>({value,label:value}));
const forms = {ok:true, codex_efforts:{low:'低',high:'高',xhigh:'极高',max:'最大'}, ...company('A'), knowledge_text:'profile', stream_models, config:{
  text_api:{has_api_key:true, temperature:0}, vision_api:{temperature:0}, audio:{silence_rms:0},
  asr_api:{language:''}, asr_local:{enabled:true}, asr_stream:{model_dir:'original'}, knowledge:{company:'A'}
}};
const calls = [];
let revision = 600, stealth = false, rejectSave = false;
const capture = () => ({stealth_mode:stealth,capture_status:stealth?'applied':'off',
  capture_label:stealth?'开 · 待验证':'关',capture_hint:stealth?'请在接收端确认':'已关闭'});
const fetch = async (url, opts) => {
  let body;
  if (url.startsWith('/api/state?')) {
    body = {...capture(),status:'ready',transcript_revision:revision,history_revision:1};
    if (!url.includes('rev=' + revision + '&')) body.transcript_lines =
      Array.from({length:600},(_, i)=>'[00:00][我] ' + (revision - 599 + i));
  } else {
    assert(url.startsWith('/api/action?'));
    const data = JSON.parse(opts.body);
    calls.push(data);
    body = {ok:true};
    switch(data.action) {
      case 'load_forms': body = forms; break;
      case 'codex_models': body = {ok:true, models:[{id:'test-1',name:'Test One',efforts:['low','xhigh'],default_effort:'low'},{id:'small',name:'Small',efforts:['low']}],message:'one'}; break;
      case 'test_connection': break;
      case 'set_stealth':
        if (rejectSave) body.ok = false;
        else { stealth = data.enabled; Object.assign(body,capture()); }
        break;
      case 'select_company': Object.assign(body, company(data.company)); break;
      case 'import_knowledge': body.append_text = 'attachment'; break;
      case 'open_setup': Object.assign(body, {stream_models, model_dir:'original'}); break;
      case 'save_all': body.has_keys = {}; break;
      default: throw Error('Unexpected request ' + data.action);
    }
  }
  return {ok:true, json:async()=>body};
};
const pastes = [];
const window = {webkit:{messageHandlers:{pasteField:{postMessage:id=>pastes.push(id)}}}};
const ctx = {document, fetch, window, URLSearchParams, location:{search:''},
  setInterval(){}, setTimeout(){}, clearTimeout(){}};
require('node:vm').runInNewContext(html.split('<script>')[1].split('</script>')[0], ctx);
setImmediate(async () => {
  assert.equal(get('statusText').textContent, 'ready', get('statusText').title);
  forms.speech_setup = 'missing';
  ctx.renderSpeech(false);
  assert(get('emptyTitle').textContent.includes('准备语音'));
  forms.speech_setup = 'cloud';
  ctx.renderSpeech(false);
  assert(get('emptyNote').textContent.includes('云端'));
  forms.speech_setup = 'stream';
  ctx.renderPractice(true);
  ctx.renderSpeech(true);
  assert(get('chkDual').disabled && get('chkMuteThem').disabled);
  assert(get('runState').textContent.includes('自测'));
  ctx.renderPractice(false);
  ctx.renderSpeech(false);
  assert(!get('chkDual').disabled && !get('chkMuteThem').disabled);
  const toggle = get('btnStealth'), check = get('chkStealth');
  assert.equal(toggle.getAttribute('aria-pressed'), 'false');
  await toggle.emit('click');
  assert.equal(check.checked, true);
  assert.equal(toggle.dataset.status, 'applied');
  assert.equal(get('stealthLabel').textContent, '开 · 待验证');
  assert(get('captureStatus').textContent.includes('接收端'));
  assert(!('stealth_mode' in ctx.collectConfig().ui));
  rejectSave = true;
  check.checked = false;
  await check.emit('change');
  assert.equal(check.checked, true);
  assert(!toggle.disabled && !check.disabled);
  rejectSave = false;
  check.checked = false;
  await check.emit('change');
  assert.equal(toggle.getAttribute('aria-pressed'), 'false');
  assert.equal(toggle.dataset.status, 'off');
  assert.equal(calls.filter(x => x.action === 'hide_for_sharing').length, 0);
  await new Promise(resolve=>setImmediate(resolve));
  const cfg = ctx.collectConfig();
  assert(!('api_key' in cfg.text_api));
  assert.equal(cfg.text_api.temperature, 0);
  assert.equal(cfg.vision_api.temperature, 0);
  assert.equal(cfg.audio.silence_rms, 0);
  assert.equal(cfg.asr_api.language, '');
  assert(cfg.asr_local.enabled);
  const last = () => get('transcriptFeed').children.at(-1).querySelector('.tr-text').textContent;
  assert.equal(last(), '600');
  revision++;
  await ctx.refresh();
  assert.equal(last(), '601');
  for (const field of ['textKey','textBase','asrKey','asrBase','visionKey','visionBase']) {
    await get(field + 'Paste').emit('click');
    assert.equal(document.activeElement, get(field));
    assert(get(field).selected);
    assert.equal(pastes.pop(), field);
  }
  get('textKey').value = '  draft-key  ';
  assert.equal(ctx.collectConfig().text_api.api_key,'draft-key');
  get('textBase').value = 'https://example.invalid/v1';
  await get('textBase').emit('input');
  assert.equal(ctx.collectConfig().text_api.api_key,'');
  get('textKey').value = 'draft-key';
  for (const provider of ['ollama', 'codex_cli']) {
    get('textProvider').value = provider;
    await get('textProvider').emit('change');
    const info = ctx.collectConfig().text_api;
    assert.equal(info.api_key, '');
    assert.equal(info.base_url, provider === 'ollama' ? 'http://localhost:11434/v1' : '');
    assert.equal(info.model, provider === 'ollama' ? 'llama3.2' : '');
  }
  assert(!get('textThinking').disabled && get('textTemp').disabled);
  assert(get('textKeyPaste').disabled && get('textBasePaste').disabled);
  await new Promise(resolve=>setImmediate(resolve));
  const picker = get('codexModel');
  assert(picker.children.some(x=>x.value === 'test-1' && x.textContent.includes('Test One')));
  picker.value = 'test-1';
  await picker.emit('change');
  assert.equal(ctx.collectConfig().text_api.model, 'test-1');
  const effort = get('textThinking');
  assert.deepEqual(effort.children.map(o=>o.value), ['off','low','xhigh']);
  assert(effort.children[0].textContent.includes('默认'));
  effort.value = 'xhigh';
  await get('btnTestText').emit('click');
  assert.equal(calls.at(-1).config.text_api.thinking_effort, 'xhigh');
  assert.equal(calls.at(-1).config.text_api.model, 'test-1');
  await get('codexRefresh').emit('click');
  assert.equal(ctx.collectConfig().text_api.model, 'test-1');
  assert.equal(effort.value, 'xhigh');
  picker.value = 'small';
  await picker.emit('change');
  assert.equal(effort.value, 'off');
  assert.deepEqual(effort.children.map(o=>o.value), ['off','low']);
  picker.value = '__custom__';
  await picker.emit('change');
  assert(!get('textModel').hidden);
  get('textModel').value = 'custom-name';
  await get('codexRefresh').emit('click');
  assert.equal(ctx.collectConfig().text_api.model, 'custom-name');
  picker.value = '';
  await picker.emit('change');
  assert.equal(ctx.collectConfig().text_api.model, '');
  picker.value = 'test-1';
  await picker.emit('change');
  effort.value = 'xhigh';
  get('companyEdit').value = 'draft A';
  await ctx.selectCompany('B');
  ctx.applyOptimization('A', 'draft A', 'stale');
  assert.equal(get('companyEdit').value, 'info-B');
  await ctx.selectCompany('A');
  assert.equal(get('companyEdit').value, 'draft A');
  await get('btnImportKn').emit('click');
  assert.equal(get('knowledgeEdit').value, 'profile\n\nattachment');
  get('streamModel').value = 'other';
  await get('btnSetup').emit('click');
  assert.equal(get('streamModel').value, 'other');
  await ctx.saveAll();
  assert.equal(calls.at(-1).company_text, 'draft A');
  assert.equal(calls.at(-1).config.text_api.thinking_effort, 'xhigh');
  assert.equal(calls.at(-1).config.text_api.model, 'test-1');
  assert(!('tp_text' in calls.at(-1)));
  await ctx.saveAll();
  assert(!('company_text' in calls.at(-1)));
  assert(!('knowledge_text' in calls.at(-1)));
  assert.equal(calls.filter(c => c.action === 'load_forms').length, 1);
});
"""
        result = subprocess.run(
            [NODE, "--unhandled-rejections=strict", "-e", script],
            input=HTML.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            timeout=6,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
