"""Mobile script regression checks run in an in-memory DOM and never start a listener."""

import shutil
import subprocess
import unittest
from pathlib import Path

NODE = shutil.which("node")
HTML = Path(__file__).resolve().parents[1] / "app" / "mobile.html"


@unittest.skipUnless(NODE, "需要 Node.js")
class MobileTests(unittest.TestCase):
    def test_badge_refresh_timeout_and_expiration(self):
        script = r"""
const assert=require('node:assert/strict'), vm=require('node:vm');
const code=require('node:fs').readFileSync(0,'utf8').split('<script>').pop().split('</script>')[0];
const dom=new Map();
let imageLoads=0;
class E {
  constructor(){this.textContent=''; this.children=[];this.attrs={};this.style={};
    this.classList={add(){},remove(){},toggle(){},contains(){return false}};}
  addEventListener(){}
  set src(value){imageLoads++; this.attrs.src=value;}
  get src(){return this.attrs.src}
  set innerHTML(_){this.children=[]}
  appendChild(child){this.children.push(child)}
  removeAttribute(k){delete this.attrs[k]}
  setAttribute(k,v){this.attrs[k]=v}
  getAttribute(k){return this.attrs[k]}
  querySelectorAll(){return []}
}
const el=id=>{if(!dom.has(id)) dom.set(id,new E());return dom.get(id)};
let timeoutFn;
const env={document:{getElementById:el, createElement:()=>new E(),addEventListener(){},hidden:false},
    setTimeout(fn){timeoutFn=fn}, clearTimeout(){},requestAnimationFrame(){}, AbortController,console,
    autoLockUntil:0,currentMode:'all',lastSig:'',answerTextById:{},LF:'\n',nearBottom:true,
    imgUrl:id=>'thumb'+id, hideAlert(){},showAlert(){},updateJumpBtn(){},
    renderBody:String,lastState:null,polling:false,expired:false,submitting:false};
const group=(start,end)=>code.slice(code.indexOf(start),code.indexOf(end,code.indexOf(start)+start.length));
vm.createContext(env);
vm.runInContext([
 group('  function badgeOf','  function updateJumpBtn'),
 group('  function render(state)',"  document.getElementById('answers').addEventListener"),
 group('  function closeModal','  document.getElementById(\'modalCloseBtn\')'),
 group('  var lastState',"  document.getElementById('retryBtn').addEventListener"),
 group('  async function post(','  function esc(') || group('  function post(','  function esc(')
].join('\n'),env);
(async()=>{
 for(const s of ['Binary search','C++','DataFrame']) assert.equal(env.badgeOf(s),null);
 assert.equal(env.badgeOf('A').letter,'A');
 assert.equal(env.badgeOf('答案：D. correct').option,'correct');
 const state={transcript:'private',answers:[{id:1,text:'first',kind:'exam',images:[5],done:false}]};
 env.lastState=state;env.render(state);
 state.answers[0].text+=' second';env.render(state);
 assert.equal(imageLoads,1);
 el('imgPreview').src='private';
 env.api=async()=>({status:403,ok:false});
 await env.poll();
 assert.equal(env.lastState,null);
 assert.equal(el('imgPreview').src,undefined);
 assert.ok(!el('transcript').textContent.includes('private'));
 assert.equal(Object.keys(env.answerTextById).length,0);
 env.expired=false;
 let signal;
 env.api=(path,o)=>new Promise((resolve,reject)=>{
   signal=o.signal;
   signal?.addEventListener('abort',()=>reject(new Error('aborted')));
 });
 const pending=env.post('/api/screenshot');
 assert.ok(signal);
 timeoutFn();
 await assert.rejects(pending);
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        result = subprocess.run(
            [NODE, "-e", script], input=HTML.read_text(), text=True, capture_output=True, timeout=5
        )
        self.assertEqual(result.returncode, 0, result.stderr[:1000])
