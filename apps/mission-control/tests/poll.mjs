// When src/client.ts reads again: run with a clock of its own, without a browser.
import {mock} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import ts from 'typescript';
const source = readFileSync(new URL('../src/client.ts',import.meta.url),'utf8');
const {outputText} = ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2023}});
let now = 0;
globalThis.performance = {now:() => now};
globalThis.document = Object.assign(new EventTarget(),{visibilityState:'visible'});
const {poll,pollEvidence,noticeChange,json,waitForChange,quietSeconds} = await import('data:text/javascript,'+encodeURIComponent(outputText));
mock.timers.enable({apis:['setTimeout']});
const settle = () => new Promise(resolve => setImmediate(resolve));
// `each` runs every 100 ms, as a page does where something happens all the time.
async function wait(ms, each = () => {}) {
  for (const end = now + ms; now < end;) {each(); await settle(); now += 100; mock.timers.tick(100); await settle();}
}
function show(state) {document.visibilityState = state; document.dispatchEvent(new Event('visibilitychange'));}
async function reads(test, next, start = poll) {
  const controller = new AbortController(), at = [], began = now;
  const done = start(async () => {at.push(now-began);},controller.signal,next);
  await settle(); await test(at);
  controller.abort(); await done;
  const count = at.length; noticeChange(); await wait(20000); assert.equal(at.length,count,'it goes on after its end');
  return at;
}
const gaps = at => at.slice(1).map((value,index) => value-at[index]);

// Nothing happens: every ten seconds, or as often as the view asks for.
assert.deepEqual(await reads(() => wait(29000)),[0,10000,20000]);
assert.equal((await reads(() => wait(9000),() => 2000)).length,5);
// A change is read at once, but never twice within two seconds. One that comes too early is read after them.
assert.deepEqual(await reads(async () => {await wait(5000); noticeChange(); await wait(1000); noticeChange(); await wait(4000);}),[0,5000,7000]);
assert.ok(gaps(await reads(() => wait(30000,noticeChange))).every(gap => gap >= 2000));
// Protected evidence: the server locks a running Build's tasks for it. So neither changes nor hiding and showing the tab may add reads.
for (const busy of [noticeChange,() => {show('hidden'); show('visible'); noticeChange();}]) {
  const at = await reads(() => wait(60000,busy),undefined,pollEvidence);
  assert.ok(at.length >= 5 && gaps(at).every(gap => gap >= 10000),`${at}`);
}
for (const view of ['BuildEvidence','BuildReview']) {
  assert.doesNotMatch(readFileSync(new URL(`../src/${view}.tsx`,import.meta.url),'utf8'),/\bpoll\(/,`${view} has to use pollEvidence`);
}
// A hidden tab reads nothing, and reads at once when it is shown again.
assert.deepEqual(await reads(async () => {await wait(3000); show('hidden'); await wait(3600000,noticeChange);
  show('visible'); await wait(1000);}),[0,3603000]);
// The page's own actions are changes, also when their result is unknown. Sessions are not: the page handles these itself.
// Nor is a head start for the model.
const answers = {ok:() => new Response('{}'),refused:() => new Response('{}',{status:409}),lost:() => {throw new TypeError('lost');}};
for (const [path,body,answer,expected] of [['/v1/ask',{},'ok',1],['/v1/ask',{},'refused',1],['/v1/ask',{},'lost',1],
  ['/v1/activity',undefined,'ok',0],['/v1/session/ask/logout',{},'ok',0],['/v1/ask/load',{},'ok',0]]) {
  globalThis.fetch = async () => answers[answer]();
  const at = await reads(async at => {
    await wait(3000); assert.equal(at.length,1);
    await json(path,new AbortController().signal,body).catch(() => {});
    await wait(1000);
  });
  assert.equal(at.length,1+expected,`${path} ${answer}`);
}
// The server says when to come back. No view reads earlier, whichever of them was told, and all of them read then.
for (const status of [429,503]) {
  globalThis.fetch = async () => new Response('{}',{status,headers:{'Retry-After':'30'}});
  const other = [], stop = new AbortController(), start = now;
  const second = poll(async () => {other.push(now-start);},stop.signal);
  const at = await reads(async at => {
    await wait(3000);
    // The event stream of an open goal is one of the views, too.
    await assert.rejects(status===429 ? json('/v1/activity',new AbortController().signal)
      : waitForChange('/v1/activity/goals/x/events','0',new AbortController().signal),{message:'The server is busy. Try again in 30 seconds.',seconds:30});
    assert.equal(quietSeconds(),30);
    await wait(29000,noticeChange); assert.deepEqual([at.length,quietSeconds()],[1,1]);
    await wait(2000);
  });
  assert.deepEqual([at,other.slice(0,2)],[[0,33000],[0,33000]]);
  stop.abort(); await second;
}
// Attempts to pair have a budget of their own. A refused one does not stop the views that still have theirs.
for (const path of ['/v1/session/pair','/v1/session/build/pair']) for (const [status,expected] of [[429,[0,10000,20000]],[503,[0,33000]]]) {
  globalThis.fetch = async () => new Response('{}',{status,headers:{'Retry-After':'30'}});
  const at = await reads(async () => {
    await wait(3000); await assert.rejects(json(path,new AbortController().signal,{code:'00000000'}),{seconds:30});
    await wait(status===429 ? 18000 : 31000);
  });
  assert.deepEqual(at,expected,`${path} ${status}`);
}
console.log('OK');
