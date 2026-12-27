// The Memory view of the owner app on physical loopback HTTP and PostgreSQL, with production assets, at the width of
// a phone. Only the model and the hardware are Python fixtures. Every change is made with the keyboard.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const cli = (...words) => execFileSync(f.python,['-m','panestria.cli.main',...words,'--config',f.config],{encoding:'utf8',timeout:15000});
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext({viewport:{width:375,height:812}});
  const page = await context.newPage();
  // It catches nothing, but it is always there. When a route with `times` was the last one, Playwright turns routes off a
  // moment later, and with them one that was set meanwhile. Then the next request goes past the test.
  await page.route('**/no-such-address',route => route.fallback());
  const addresses = [];
  page.on('request',request => addresses.push(request.url()));
  const memory = page.getByRole('region',{name:'Memory',exact:true}), ask = page.getByRole('region',{name:'Ask',exact:true});
  // `maxRetries` below: the server closes a connection that nobody used for two seconds, and a request can cross that.
  // By its role: a screen reader hears what it says.
  const notice = memory.getByRole('status'), rows = memory.getByRole('listitem');
  const row = text => rows.filter({hasText:text});
  const all = memory.getByRole('button',{name:'Show all memories',exact:true});
  const field = memory.getByLabel('New memory'), save = memory.getByRole('button',{name:'Save memory',exact:true});
  // Presses a button as somebody without a mouse does.
  async function press(button) {await button.focus();await page.keyboard.press('Enter');}
  // The new list closes what was opened in the old one. The notice before must be another one.
  async function showAll() {await press(all);await expect(notice).toHaveText(/^\d+ shown, the newest text first\.$/);}
  async function pair(scope) {
    const {code} = JSON.parse(cli('pair-code','--scope',scope));
    const name = scope==='ask' ? 'Ask' : 'Activity', session = page.getByRole('region',{name:`${name} session`,exact:true});
    await session.getByRole('textbox').fill(code);
    await session.getByRole('button',{name:`Pair ${name}`,exact:true}).click();
    await expect(session.getByTestId(`session-${scope}`)).toContainText('Paired in this tab until');
    return session;
  }
  async function question(text) {
    await ask.getByLabel('Question',{exact:true}).fill(text);
    await press(ask.getByRole('button',{name:'Ask',exact:true}));
    await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  }

  if (f.journey==='interruptions') await page.clock.install();
  await page.goto(f.origin);
  if (f.journey==='sessions') {
    // An activity session shows the project, but neither the memories nor a way to change them.
    const activity = await pair('activity');
    await expect(notice).toHaveText('Your memories are not shown yet.');
    await expect(memory).toContainText('Pair again to save or change memories.');
    await memory.getByLabel('New memory').fill('Not allowed.');
    await expect(memory.getByRole('button',{name:'Save memory',exact:true})).toBeDisabled();
    await press(all);
    await expect(notice).toHaveText('The session for Ask is needed to use memories.');
    await expect(page.getByTestId('session-ask-notice')).toHaveText(/^Ask session required\./);
    await expect(rows).toHaveCount(0);
    await expect(activity.getByTestId('session-activity')).toContainText('Paired in this tab until');
    // An Ask session shows them at once.
    let session = await pair('ask');
    await expect(row('Old fact 11.')).toBeVisible();
    // A lost answer: the memory was saved. The page says that it does not know, keeps the text and repeats nothing.
    let sent = 0;
    const lose = async route => {
      if (route.request().method()!=='POST') return route.fallback();
      sent++;await route.fetch({maxRetries:2});await route.abort();
    };
    await memory.getByLabel('New memory').fill('My train leaves at eight.');
    await page.route('**/v2/memory',lose);
    // A busy server took nothing.
    await page.route('**/v2/memory',r => r.fulfill({status:429,headers:{'Retry-After':'1'},json:{code:'rate_limited'}}),{times:1});
    await press(memory.getByRole('button',{name:'Save memory',exact:true}));
    await expect(notice).toHaveText('Nothing was saved. The server is busy. Try again in 1 seconds.');
    await press(memory.getByRole('button',{name:'Save memory',exact:true}));
    await expect(notice).toHaveText(/^UNCONFIRMED\./);
    await expect(memory.getByLabel('New memory')).toHaveValue('My train leaves at eight.');
    await page.unroute('**/v2/memory',lose);
    await press(all);
    await expect(row('My train leaves at eight.')).toHaveCount(1);
    assert.equal(sent,1);
    // After a reload the page may still read with its cookie. A change needs a new pairing.
    await page.reload();
    await expect(notice).toHaveText('Your memories are not shown yet.');
    await expect(rows).toHaveCount(0);
    await press(all);
    await expect(row('My train leaves at eight.').getByRole('button',{name:/^Forget memory/})).toBeDisabled();
    // A logout takes the private text off the page, also what is not saved yet.
    session = await pair('ask');
    await expect(row('My train leaves at eight.').getByRole('button',{name:/^Forget memory/})).toBeEnabled();
    await memory.getByLabel('New memory').fill('A half-written thought');
    // The server refuses a read that was still open at the logout. That must not replace the notice.
    let refuse;const refused = new Promise(resolve => {refuse = resolve;});
    await page.route(/\/v2\/memory\?/,async route => {await refused;await route.fulfill({status:401,json:{code:'unauthorized'}}).catch(()=>{});},{times:1});
    await page.route('**/v1/session/ask/logout',async route => {
      const response = await route.fetch({maxRetries:2});
      refuse();await route.fulfill({response});
    },{times:1});
    await press(all);
    await session.getByRole('button',{name:'Log out of Ask',exact:true}).click();
    await expect(page.getByTestId('session-ask-notice')).toHaveText('Ask session revoked.');
    await page.waitForTimeout(100);
    await expect(page.getByTestId('session-ask-notice')).toHaveText('Ask session revoked.');
    await expect(rows).toHaveCount(0);
    await expect(memory.getByLabel('New memory')).toHaveValue('');
    assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
    console.log(JSON.stringify({}));
  } else if (f.journey==='interruptions') {
    let csrf, posts = 0;
    page.on('request',request => {
      if (request.method()!=='POST') return;
      csrf = request.headers()['x-panestria-csrf'] ?? csrf;
      if (new URL(request.url()).pathname==='/v2/memory') posts++;
    });
    const list = url => url.pathname==='/v2/memory';
    // Lists stay unanswered until the returned function is called. Changes go through.
    async function hold() {
      let release;const open = new Promise(resolve => {release = resolve;});
      const wait = async route => {if (route.request().method()==='GET') await open;await route.fallback();};
      await page.route(list,wait);
      return async () => {release();await page.unroute(list,wait);};
    }
    const answer = (change) => async route => {
      if (route.request().method()!=='GET') return route.fallback();
      await change(route);
    };
    cli('memory','add','A fact for later.','--from','2070-01-01');
    await pair('activity');await pair('ask');
    await expect(rows).toHaveCount(10);

    // Save with a double click, and once more before the list is there. Meanwhile the next text is typed, and then a question.
    let go = await hold();
    await field.fill('Saved once.');await save.click({clickCount:2,delay:20});
    await expect(field).toHaveValue('');
    await expect(notice).toHaveText('Saving…');
    await field.fill('Saved once.');await expect(save).toHaveAttribute('aria-disabled','true');await press(save);
    await field.fill('The next fact, half typed');
    const asked = ask.getByLabel('Question',{exact:true});
    await asked.focus();await page.keyboard.type('What do ');
    await go();
    await expect(notice).toHaveText('Saved. 10 shown, the newest text first.');
    await page.keyboard.type('I drink?');
    await expect(asked).toHaveValue('What do I drink?');
    await expect(field).toHaveValue('The next fact, half typed');
    await expect(row('Saved once.')).toHaveCount(1);
    assert.equal(posts,1);
    await asked.fill('');await field.fill('');
    // The same while the server has not answered yet.
    let answered;const late = new Promise(resolve => {answered = resolve;});
    const slow = async route => {if (route.request().method()==='POST') await late;await route.fallback();};
    await page.route(list,slow);
    await field.fill('Saved second.');await press(save);
    await field.pressSequentially(' And more');
    // The list can be read meanwhile. That is not the end of the save.
    // Chromium sometimes reports a read as failed that the page has got whole. response.finished() then waits for ever.
    const listed = request => list(new URL(request.url())) && request.method()==='GET';
    const read = Promise.any(['requestfinished','requestfailed'].map(name => page.waitForEvent(name,listed)));
    await press(all);assert.equal((await (await read).response())?.status(),200);
    await page.waitForTimeout(100);await expect(notice).toHaveText('Saving…');
    answered();await expect(notice).toContainText('Saved.');
    await expect(field).toHaveValue('Saved second. And more');
    await expect(row('Saved second.')).toHaveCount(1);
    await page.unroute(list,slow);await field.fill('');

    // A second Forget before the list shows the first one is no change by somebody else.
    go = await hold();
    const forget = row('Saved once.').getByRole('button',{name:/^Forget memory/});
    const done = page.waitForResponse(response => response.url().endsWith('/suppress'));
    await press(forget);await done;await press(forget);await go();
    await expect(notice).toContainText('Forgotten.');
    // After a pin the list is in a new order. The second click of a double click would hit another memory.
    const box = await row('Old fact 27.').getByRole('button',{name:/^Pin memory/}).evaluate(button => {
      button.scrollIntoView({block:'center'});const {x,y,width,height} = button.getBoundingClientRect();return [x+width/2,y+height/2];});
    await page.mouse.move(...box);await page.mouse.down();await page.mouse.up();
    await expect(notice).toContainText('Pinned. It is part of every question.');
    const under = await page.evaluate(([x,y]) => document.elementFromPoint(x,y).getAttribute('aria-label'),box);
    await page.mouse.down({clickCount:2});await page.mouse.up({clickCount:2});
    await page.waitForTimeout(300);
    await expect(rows.filter({hasText:'· pinned'}),under).toHaveCount(1);
    // It is not part of any question yet, so the page does not say so.
    await press(row('A fact for later.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toHaveText('Pinned. 10 shown, the newest text first.');

    // A half-written correction survives another change, another correction, a conflict, and looking at the list again.
    const draft = memory.getByLabel(/^New text of memory/);
    await press(row('Old fact 28.').getByRole('button',{name:/^Correct memory/}));
    await draft.fill('My careful correction');
    await press(row('A fact for later.').getByRole('button',{name:/^Unpin memory/}));
    await expect(notice).toContainText('Unpinned.');
    await press(row('Old fact 26.').getByRole('button',{name:/^Correct memory/}));
    await press(row('Old fact 26.').getByRole('button',{name:/^Correct memory/}));
    await expect(draft).toHaveValue('My careful correction');
    cli('memory','correct',await row('Old fact 28.').getAttribute('data-item'),'Written by somebody else.');
    const correct = memory.getByRole('button',{name:/^Save correction/});
    await press(correct);
    await expect(notice).toHaveText(/^This memory has changed since it was shown here/);
    // Also after a list without it. When it is there again, it does not take the focus.
    await memory.getByLabel('Search memories').fill('library');await page.keyboard.press('Enter');
    await expect(rows.filter({hasText:'library'})).toHaveCount(1);await expect(draft).toHaveCount(0);
    await press(all);
    await expect(row('Written by somebody else.').getByLabel(/^New text of memory/)).toHaveValue('My careful correction');
    await expect(all).toBeFocused();
    // The other text came with the list. Whoever saves over it is told first, also after a double click.
    await correct.click({clickCount:2,delay:20});
    await expect(notice).toHaveText(/^The text of this memory has changed since you began\. Nothing was saved\./);
    await expect(row('Written by somebody else.')).toHaveCount(1);
    await press(correct);
    await expect(notice).toContainText('Corrected.');
    await expect(draft).toHaveCount(0);
    await expect(row('My careful correction')).toHaveCount(1);
    // What is typed during the save starts from the text that was saved, and not from one of somebody else.
    await press(row('My careful correction').getByRole('button',{name:/^Correct memory/}));
    await draft.fill('My second correction');
    go = await hold();await press(correct);await draft.press('End');await draft.pressSequentially(', and more');await go();
    await expect(notice).toContainText('Corrected.');
    await expect(draft).toHaveValue('My second correction, and more');
    await press(correct);await expect(notice).toHaveText(/^Corrected\./);await expect(draft).toHaveCount(0);

    // After a fault in the server nobody knows whether the change is saved.
    const fault = route => route.fulfill({status:500,contentType:'application/json',body:'{"code":"internal_error","message":"A mistake."}'});
    await page.route('**/suppress',fault);
    await press(row('My second correction, and more').getByRole('button',{name:/^Forget memory/}));
    await expect(notice).toHaveText(/^UNCONFIRMED\. /);
    await page.unroute('**/suppress',fault);await press(all);

    // A key that is held down changes something once.
    let changes = 0;
    const counted = request => {if (/\/(un)?suppress$/.test(request.url())) changes++;};
    page.on('request',counted);
    const forgetting = row('My second correction, and more').getByRole('button',{name:/^(Forget|Restore) memory/});
    await forgetting.focus();await page.keyboard.down('Enter');
    await expect(notice).toContainText('Forgotten.');
    for (let i=0;i<3;i++) {await page.keyboard.down('Enter');await page.waitForTimeout(100);}
    await page.keyboard.up('Enter');assert.equal(changes,1);
    page.off('request',counted);

    // A change of a memory does not make the rest of the page read again. The clock stands still, so no timer does it either.
    // First two pauses of the page end, so that nothing is left to do from before.
    await page.clock.pauseAt(await page.evaluate(()=>Date.now()+3000));await page.waitForTimeout(500);
    await page.clock.runFor(3000);await page.waitForTimeout(500);
    const others = [], seen = request => {if (!new URL(request.url()).pathname.startsWith('/v2/memory')) others.push(request.url());};
    page.on('request',seen);
    await press(forgetting);await expect(notice).toContainText('Restored.');await page.waitForTimeout(300);
    page.off('request',seen);assert.deepEqual(others,[]);
    await page.clock.resume();

    // What the page does not show about a memory is kept too. The test looks at it in the database.
    await memory.getByLabel('Search memories').fill('library');await page.keyboard.press('Enter');
    await press(row('My library card is blue.').getByRole('button',{name:/^Correct memory/}));
    await draft.fill('My library card is green.');await press(correct);
    await expect(notice).toContainText('Corrected.');

    // A search shows twenty, and says that there may be more. A long word does not make the page wide.
    await memory.getByLabel('Search memories').fill('fact');await page.keyboard.press('Enter');
    await expect(notice).toHaveText('The first 20 in use with one of these words. There may be more.');
    await memory.getByLabel('Search memories').fill('w'.repeat(200));await page.keyboard.press('Enter');
    await expect(notice).toHaveText(/^0 in use with one of these words/);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),375);
    await press(all);

    // A long text stays whole, and the page says that it is too long. No field sends its text to a spell checker.
    await field.fill('');await field.focus();
    await page.keyboard.insertText('x'.repeat(4090)+' and never without my medicine at night.');
    await expect(field).toHaveValue(/ at night\.$/);
    await expect(memory).toContainText('4130 / 4096 UTF-8 bytes. This is too long to save.');
    await expect(save).toBeDisabled();
    for (const text of [field,memory.getByLabel('Search memories')]) await expect(text).toHaveAttribute('spellcheck','false');

    // The memory is saved, but the list cannot be read. "Try again" alone would save it twice.
    const busy = answer(route => route.fulfill({status:429,contentType:'application/json',body:JSON.stringify({code:'rate_limited',message:'Too many requests. Wait a minute.'})}));
    await page.route(list,busy);
    await field.fill('Saved without a list.');await press(save);
    await expect(notice).toHaveText('Saved. The memories cannot be read now. Show them again in a minute.');
    await expect(field).toHaveValue('');
    await press(all);
    await expect(notice).toHaveText('Too many requests. Wait a minute.');
    await page.unroute(list,busy);
    await press(all);await expect(row('Saved without a list.')).toHaveCount(1);
    // The button that has the focus goes away with the list.
    await page.route(list,busy);
    await press(memory.getByRole('button',{name:'Older memories',exact:true}));
    await expect(notice).toBeFocused();
    await page.unroute(list,busy);
    // Memories of another project are not shown.
    const other = answer(async route => {
      const response = await route.fetch({maxRetries:2});
      await route.fulfill({response,json:{...await response.json(),project_id:crypto.randomUUID()}});
    });
    await page.route(list,other);
    await press(all);
    await expect(notice).toHaveText('The memories cannot be read now. Try again.');
    await expect(rows).toHaveCount(0);
    await page.unroute(list,other);
    await press(all);await expect(rows).toHaveCount(10);

    // A pin is no new text, so the answer still used this one.
    await question('Is my library card green?');
    await press(ask.getByRole('button',{name:/^Open memory/}).last());
    await expect(notice).toHaveText('The answer used this text.');
    await press(rows.getByRole('button',{name:/^(Pin|Unpin) memory/}));
    await expect(notice).toHaveText(/^(Pinned|Unpinned)\. .*The answer used this text\.$/);

    // When the page is left, the private texts are gone at once: the browser may stop the page right after the event.
    await field.fill('A half-written thought');
    assert.deepEqual(await page.evaluate(()=>{
      window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));
      return [document.querySelectorAll('.memories li').length,document.querySelector('#memory-text').value];
    }),[0,'']);
    await press(all);await expect(rows).toHaveCount(10);

    // The Ask session ends elsewhere. Another tab, which may only read, shows nothing any more once it is looked at again.
    const second = await context.newPage();await second.goto(f.origin);
    const there = second.getByRole('region',{name:'Memory',exact:true});
    await there.getByRole('button',{name:'Show all memories',exact:true}).click();
    await expect(there.getByRole('listitem')).toHaveCount(10);
    const left = await context.request.post(`${f.origin}/v1/session/ask/logout`,{maxRetries:2,data:{},headers:{Origin:f.origin,'X-Panestria-CSRF':csrf}});
    assert.equal(left.status(),200);
    // The same for text without a list: here the list could not be read.
    const third = await context.newPage();await third.goto(f.origin);
    const typed = third.getByRole('region',{name:'Memory',exact:true});
    await typed.getByLabel('New memory').fill('Typed without a list');await expect(typed.getByRole('listitem')).toHaveCount(0);
    for (const [tab,view] of [[second,there],[third,typed]]) {
      await tab.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
      await expect(view.getByRole('status')).toHaveText('The session for Ask is needed to use memories.');
      await expect(view.getByRole('listitem')).toHaveCount(0);await expect(view.getByLabel('New memory')).toHaveValue('');
    }
    await third.close();
    await second.close();
    // In this tab a change is refused. It says so, although the text goes with the session.
    await field.fill('Too late.');await press(save);
    await expect(notice).toHaveText('Nothing was saved. The session for Ask is needed to use memories.');
    await expect(field).toHaveValue('');await expect(rows).toHaveCount(0);

    // Once all sessions have ended, a new one starts with the list, not with the memory that was open before.
    await page.getByRole('button',{name:'Log out of Activity',exact:true}).click();
    await expect(memory).toHaveCount(0);
    await pair('ask');
    await expect(rows).toHaveCount(10);
    await expect(memory.getByRole('heading',{name:'Your memories',exact:true})).toBeVisible();
    console.log(JSON.stringify({}));
  } else if (f.journey==='deletion') {
    const purges = [], [soup,same,cake,...rest] = f.items, short = id => id.slice(0,8);
    let csrf;
    page.on('request',request => {
      csrf = request.headers()['x-panestria-csrf'] ?? csrf;
      if (request.method()==='POST' && request.url().endsWith('/purge')) purges.push(request.url());
    });
    const entry = id => memory.locator(`[data-item="${id}"]`);
    const first = id => entry(id).getByRole('button',{name:/^(Delete|Go on deleting) memory \d+$/});
    const panel = id => entry(id).getByRole('group',{name:/^Delete memory \d+ for good$/});
    const second = id => panel(id).getByRole('button',{name:/^Delete for good/});
    // As somebody who reads the question first. The button does not work in the first second.
    async function confirm(id) {await expect(second(id)).toHaveAttribute('aria-disabled','false');await press(second(id));}
    const middle = button => button.evaluate(element => {
      const {x,y,width,height} = element.getBoundingClientRect();return [x+width/2,y+height/2];});
    // The answer to the POST with this number is kept back until the returned function is called.
    async function hold(number) {
      let release, count = 0;const open = new Promise(resolve => {release = resolve;});
      const wait = async route => {
        if (route.request().method()!=='POST' || ++count!==number) return route.fallback();
        const response = await route.fetch({maxRetries:2});await open;await route.fulfill({response}).catch(()=>{});
      };
      await page.route('**/purge',wait);
      return async () => {release();await page.waitForTimeout(400);await page.unroute('**/purge',wait);};
    }
    await pair('ask');
    for (const n of [1,2,3,4]) await question(`Is fact ${n} about onionsoup?`);
    const used = ask.getByTestId('ask-memories');
    await expect(used).toContainText('Onionsoup');

    // The first step deletes nothing: not with a key that is held, wherever the focus goes, and not with a double click.
    await first(soup).focus();
    for (let i=0;i<4;i++) {await page.keyboard.down('Enter');await page.waitForTimeout(100);}
    await expect(panel(soup).getByText(/^This deletes for good:/)).toBeFocused();
    await second(soup).focus();
    for (let i=0;i<3;i++) await page.keyboard.down('Enter');
    await page.keyboard.up('Enter');
    await expect(notice).toHaveText('Nothing is deleted yet. Read what would go, then decide.');
    await press(panel(soup).getByRole('button',{name:'Keep it',exact:true}));
    await expect(panel(soup)).toHaveCount(0);await expect(first(soup)).toBeFocused();
    await expect(notice).toHaveText('Nothing was deleted now.');
    await first(soup).click({clickCount:2,delay:20});
    await expect(panel(soup)).toBeVisible();await page.waitForTimeout(300);
    assert.equal(purges.length,0);
    // What goes and what stays, as the server found it.
    await expect(panel(soup)).toContainText('This deletes for good: 1 text of this memory; the digests of 4 answers that used it. It cannot be undone.');
    await expect(panel(soup)).toContainText(`Other memories with the same words stay: ${short(same)}.`);
    await expect(panel(soup)).toContainText(`These have it only as a part of longer words, and stay: memory ${short(cake)}.`);
    await expect(panel(soup)).toContainText('every copy outside of the database, such as backups');
    await expect(panel(soup)).toContainText('An answer that is still on this page stays until you leave the page.');
    await expect(panel(soup)).not.toContainText('single word');  // No correction and no example goes with it.
    await press(first(soup));await expect(panel(soup)).toHaveCount(0);
    await page.route('**/purge',async route => {
      const response = await route.fetch({maxRetries:2}), similar = Array.from({length:20},(_,i) => ({kind:'example',id:`${i+10}`.repeat(4)}));
      await route.fulfill({response,json:{...await response.json(),corrections:1,examples:2,similar,similar_count:27}});
    },{times:1});
    await press(first(soup));
    await expect(panel(soup)).toContainText('1 correction that you wrote to such an answer, or with the same words; 2 reviewed examples with the same words.');
    await expect(panel(soup)).toContainText('A text of this memory is a single word. So every correction and example with that word goes, whatever it is about.');
    await expect(panel(soup)).toContainText('stay: example 10101010, example 11111111, example 12121212, example 13131313, example 14141414 and 22 more.');

    // A correction goes with this one too, but it has more than one word.
    await page.route('**/purge',async route => {
      const response = await route.fetch({maxRetries:2});await route.fulfill({response,json:{...await response.json(),corrections:1}});
    },{times:1});
    await press(first(cake));
    await expect(panel(cake)).toContainText('1 correction that');await expect(panel(cake)).not.toContainText('single word');
    // Somebody corrects it before the first step: what would be deleted is not the text that is shown here.
    cli('memory','correct',cake,'Onionsoups are a good fact.');
    await press(panel(cake).getByRole('button',{name:'Keep it',exact:true}));await press(first(cake));
    await expect(notice).toHaveText(/^This memory has changed since it was shown here/);await expect(panel(cake)).toHaveCount(0);
    await press(all);await expect(entry(cake)).toContainText('good fact');await press(first(soup));

    // Nothing that is pressed by accident deletes. A question opens where the pointer rests, because the one above closes.
    await press(panel(soup).getByRole('button',{name:'Keep it',exact:true}));
    // These two questions are equally high, so the buttons of the second one come to where its first step was.
    const [below,above] = rest;
    await press(first(above));await expect(panel(above)).toBeVisible();
    await first(below).evaluate(button => button.scrollIntoView({block:'center'}));
    const spot = await middle(first(below));
    await page.mouse.click(...spot);await expect(panel(below)).toBeVisible();await page.waitForTimeout(700);
    assert.match(await page.evaluate(([x,y]) => document.elementFromPoint(x,y).textContent,spot),/^(Keep it|Delete for good)$/);
    await page.mouse.click(...spot);await page.waitForTimeout(300);assert.equal(purges.length,0);
    // The same with the button itself under the pointer, wherever the page has put it.
    await press(all);await expect(notice).toHaveText('9 shown, the newest text first.');
    await press(first(same));await expect(panel(same)).toBeVisible();await press(first(soup));
    await expect(panel(soup).getByRole('button').first()).toHaveText('Keep it');
    await press(panel(soup).getByRole('button',{name:'Keep it',exact:true}));
    // Inside the page, so that a slow computer cannot make 700 milliseconds longer than the page waits.
    const waited = await first(soup).evaluate(async button => {
      button.click();
      const find = () => [...document.querySelectorAll('[role=group] button')].find(each => each.textContent==='Delete for good');
      while (!find()) await new Promise(done => setTimeout(done,5));
      const opened = performance.now(), disabled = find().getAttribute('aria-disabled');
      await new Promise(done => setTimeout(done,700));
      const now = performance.now()-opened;if (now<900) find().click();
      return {now,disabled};
    });
    assert.ok(waited.now<900,`The computer was too slow for this test: ${waited.now}`);assert.equal(waited.disabled,'true');
    await expect(notice).toHaveText('Nothing was deleted now. The question had just opened or moved. Read it, then choose again.');
    // It has rested, and then a field opens above it.
    await expect(second(soup)).toHaveAttribute('aria-disabled','false');
    await first(same).evaluate(button => button.closest('li').querySelector('button').click());
    await second(soup).evaluate(button => button.click());
    await page.waitForTimeout(300);assert.equal(purges.length,0);
    await expect(second(soup)).toHaveAttribute('aria-disabled','false');
    await press(entry(same).getByRole('button',{name:/^Correct memory/}));
    // At the end of the page, something below goes away. The browser scrolls back, and the button jumps on the screen.
    await page.evaluate(() => {
      const last = document.body.appendChild(document.createElement('div'));last.id = 'goes-away';last.style.height = '600px';
      window.scrollTo(0,document.documentElement.scrollHeight);
    });
    await page.waitForTimeout(200);await expect(second(soup)).toHaveAttribute('aria-disabled','false');
    const jump = await second(soup).evaluate(button => {
      const before = button.getBoundingClientRect().top;document.getElementById('goes-away').remove();
      const after = button.getBoundingClientRect().top;button.click();return after-before;
    });
    assert.ok(jump>300,`The button did not jump: ${jump}`);
    await expect(notice).toHaveText('Nothing was deleted now. The question had just opened or moved. Read it, then choose again.');
    await page.waitForTimeout(300);assert.equal(purges.length,0);

    // Only the newest question opens. The reply to the one before it comes late.
    async function late(id) {
      let release;const open = new Promise(resolve => {release = resolve;});
      const wait = async route => {const response = await route.fetch({maxRetries:2});await open;await route.fulfill({response}).catch(()=>{});};
      await page.route(`**/${id}/purge`,wait);
      const asked = page.waitForRequest(`**/${id}/purge`);
      await press(first(id));await asked;
      return async () => {release();await page.waitForTimeout(400);await page.unroute(`**/${id}/purge`,wait);};
    }
    let reply = await late(cake);
    await press(first(same));await expect(panel(same)).toBeVisible();await reply();
    await expect(panel(cake)).toHaveCount(0);await expect(panel(same)).toBeVisible();
    await expect(panel(same).getByText(/^This deletes for good:/)).toBeFocused();
    // Nor does it come into a change that has begun since.
    await press(panel(same).getByRole('button',{name:'Keep it',exact:true}));
    reply = await late(cake);
    let letGo;const held = new Promise(resolve => {letGo = resolve;});
    const forgetting = async route => {await held;await route.fallback();};
    await page.route('**/suppress',forgetting);
    await press(entry(same).getByRole('button',{name:/^Forget memory/}));await reply();
    await expect(notice).toHaveText('Saving…');await expect(panel(cake)).toHaveCount(0);
    letGo();await expect(notice).toContainText('Forgotten.');await page.unroute('**/suppress',forgetting);
    await press(entry(same).getByRole('button',{name:/^Restore memory/}));await expect(notice).toContainText('Restored.');
    await press(first(soup));

    // It goes on by itself and says how far it is. A logout ends that, and takes the texts away.
    let go = await hold(2);
    await expect(second(soup)).toHaveAttribute('aria-disabled','false');
    await second(soup).click({clickCount:2,delay:20});
    await expect(notice).toHaveText('Still deleting: 1 answer done. If you leave this page or log out, it stops, and you can go on later.');
    await expect(entry(soup)).toContainText('deleting, but not finished');
    await expect(entry(soup).getByRole('button',{name:/^(Correct|Pin|Forget|Restore)/})).toHaveCount(0);
    await page.getByRole('button',{name:'Log out of Ask',exact:true}).click();
    await expect(memory).toHaveCount(0);await expect(page.getByText('Onionsoup')).toHaveCount(0);
    await go();assert.equal(purges.length,2);
    // The same when another session keeps the view on the page. Then it says that the deletion was stopped.
    await pair('activity');await pair('ask');
    await press(first(soup));go = await hold(1);await confirm(soup);
    await expect(notice).toHaveText('Deleting. This can take a minute.');
    await page.getByRole('button',{name:'Log out of Ask',exact:true}).click();
    await expect(notice).toHaveText(/^The deletion was stopped and may not be finished\. Show the memories again to go on\./);
    await expect(rows).toHaveCount(0);await expect(memory.getByTestId('memory-unfinished')).toHaveCount(0);
    await expect(page.getByText('Onionsoup')).toHaveCount(0);
    await go();assert.equal(purges.length,3);

    // Whoever comes back is told, also when the list does not show the memory. It cannot be restored any more.
    await page.reload();await pair('ask');
    const unfinished = memory.getByTestId('memory-unfinished');
    await expect(unfinished).toContainText('A deletion has begun, but is not finished. Until then its text is still there.');
    await press(unfinished.getByRole('button',{name:`Show ${short(soup)}`,exact:true}));
    await expect(rows).toHaveCount(1);
    await expect(entry(soup).getByRole('button',{name:/^Restore/})).toHaveCount(0);
    await press(first(soup));
    await expect(panel(soup)).toContainText('The deletion of this memory has begun, so it does not come back. This deletes for good:');
    await expect(notice).toHaveText('The deletion is not finished. Read what is left, then decide.');
    await press(panel(soup).getByRole('button',{name:'Not now',exact:true}));
    await press(first(soup));await confirm(soup);
    await expect(notice).toHaveText(/^Deleted for good\. Copies outside of the database stay, for example in backups\. \d+ shown, the newest text first\.$/,{timeout:30000});
    await expect(notice).toBeFocused();
    await expect(unfinished).toHaveCount(0);await expect(entry(soup)).toHaveCount(0);await expect(entry(same)).toBeVisible();

    // The page is left in the middle: nothing is sent any more.
    const [left,begun,...others] = rest;
    await question('Is this fact about something?');await question('And is that fact?');
    await showAll();await press(first(left));
    go = await hold(1);const before = purges.length;
    await confirm(left);await expect(notice).toHaveText('Deleting. This can take a minute.');
    assert.equal(await page.evaluate(()=>{
      window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));return document.querySelectorAll('.memories li').length;}),0);
    await go();assert.equal(purges.length,before+1);
    await expect(notice).toHaveText(/^The deletion was stopped/);
    await press(all);await expect(entry(left)).toContainText('deleting, but not finished');

    // It has begun elsewhere, while this page still offers to restore it.
    await press(entry(begun).getByRole('button',{name:/^Forget memory/}));await expect(notice).toContainText('Forgotten.');
    const elsewhere = await context.request.post(`${f.origin}/v2/memory/${begun}/purge`,{maxRetries:2,data:{expected_version:1},headers:{Origin:f.origin,'X-Panestria-CSRF':csrf}});
    assert.equal((await elsewhere.json()).state,'PURGING');
    await press(entry(begun).getByRole('button',{name:/^Restore memory/}));
    await expect(notice).toHaveText('The deletion of this memory has begun, so it does not come back. Show the memories again to finish it.');
    await press(all);await expect(unfinished.getByRole('button')).toHaveCount(2);

    // The server refuses in the middle, or its answer is lost.
    await press(first(begun));await expect(panel(begun)).toBeVisible();
    await page.route('**/purge',route => route.fulfill({status:429,headers:{'Retry-After':'7'},json:{code:'rate_limited'}}),{times:1});
    await confirm(begun);
    await expect(notice).toHaveText('The deletion is not finished. The server is busy. Try again in 7 seconds.');
    await page.route('**/purge',async route => {await route.fetch({maxRetries:2});await route.abort();},{times:1});
    await confirm(begun);
    await expect(notice).toHaveText('UNCONFIRMED. The deletion may or may not be finished. Show the memories again. If this one is still there, delete it again.');

    // Old copies stay in the files of the database: the page says why, and what helps. It also waits longer than for other changes.
    const reasons = {in_use:['another program reads the database',''],too_slow:['a table is too large',' --rewrite'],failed:['it could not write them anew','']};
    for (const [reason,[why,option]] of Object.entries(reasons)) {
      const id = others.shift(), text = await entry(id).locator('pre').textContent();
      await question('Is this fact about something?');await expect(used).toContainText(text);
      if (reason==='failed') {  // Also from a search, which does not tell what is not finished.
        await memory.getByLabel('Search memories').fill('bricks');await page.keyboard.press('Enter');
        await expect(memory.getByRole('heading',{name:'Memories for “bricks”',exact:true})).toBeVisible();
        await expect(rows.filter({hasText:'bricks'})).toHaveCount(1);
      } else await showAll();
      await press(first(id));
      const change = async route => {
        if (route.request().method()!=='POST') return route.fallback();
        const response = await route.fetch({maxRetries:2}), answer = await response.json();
        if (reason==='in_use' && answer.state==='PURGED') await new Promise(done => setTimeout(done,8500));
        await route.fulfill({response,json:answer.state==='PURGED' ? {...answer,old_copies_removed:false,old_copies_reason:reason} : answer});
      };
      await page.route('**/purge',change);
      await confirm(id);
      await expect(notice).toContainText(`But the files of the database still have old copies of it, because ${why}`,{timeout:30000});
      await expect(notice).toContainText(`run: panestria memory purge ${short(id)}${option}. `);
      await page.unroute('**/purge',change);
      await expect(unfinished.getByRole('button',{name:`Show ${short(id)}`,exact:true})).toHaveCount(0);
      // Its first line leaves the list below the answer as well.
      await expect(used).not.toContainText(text);await expect(used).toContainText('A memory that was deleted for good');
    }
    // One is deleted elsewhere. As soon as this page knows it, the first line goes. One that is only missing is not called deleted.
    await question('Is this fact about something?');
    const line = used.getByRole('listitem').filter({hasText:'Onionsoups are a good fact.'}), place = await line.evaluate(element => [...element.parentElement.children].indexOf(element));
    await page.route(/\/v2\/memory\?item_id=/,async route => {
      const response = await route.fetch({maxRetries:2});await route.fulfill({response,json:{...await response.json(),memories:[],purged:[]}});},{times:1});
    await press(line.getByRole('button'));
    await expect(notice).toHaveText('This memory does not exist in this project.');await expect(line).toHaveCount(1);
    cli('memory','purge',cake,'--yes');
    await press(line.getByRole('button'));
    await expect(notice).toHaveText(/^This memory was deleted for good: /);
    await expect(used.getByRole('listitem').nth(place)).toContainText('A memory that was deleted for good');
    await expect(used).not.toContainText('Onionsoups');
    await press(all);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),375);
    await press(first(same));await expect(panel(same)).toBeVisible();
    await memory.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT});
    console.log(JSON.stringify({}));
  } else {
    await pair('ask');
    // Eleven memories exist. A page has ten, the newest first.
    await expect(rows).toHaveCount(10);
    await expect(rows.first()).toContainText('Old fact 11.');
    await press(memory.getByRole('button',{name:'Older memories',exact:true}));
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText('Old fact 1.');
    await expect(memory.getByRole('heading',{name:'Your memories',exact:true})).toBeFocused();
    await press(memory.getByRole('button',{name:'Newest memories',exact:true}));
    await expect(rows).toHaveCount(10);

    // Save with the keyboard only. The new memory is first, and the cursor is back in the field.
    await memory.getByLabel('New memory').focus();
    await page.keyboard.type('I drink tea, not coffee.');
    await page.keyboard.press('Tab');await expect(memory.getByLabel(/^Pin:/)).toBeFocused();
    await page.keyboard.press('Tab');await page.keyboard.press('Enter');
    await expect(notice).toHaveText('Saved. 10 shown, the newest text first.');
    await expect(rows.first()).toContainText('I drink tea, not coffee.');
    await expect(memory.getByLabel('New memory')).toBeFocused();
    await expect(memory.getByLabel('New memory')).toHaveValue('');

    // The answer names the memory that it used, and opens it.
    await question('Do I drink coffee?');
    await press(ask.getByRole('button',{name:'Open memory 1',exact:true}));
    await expect(memory.getByRole('heading',{name:'One memory',exact:true})).toBeFocused();
    await expect(notice).toHaveText('The answer used this text.');
    await expect(rows).toHaveCount(1);
    const item = await rows.first().getAttribute('data-item');

    // Correct it. The field has the old text and the cursor.
    await press(rows.getByRole('button',{name:'Correct memory 1',exact:true}));
    const correction = memory.getByLabel('New text of memory 1');
    await expect(correction).toBeFocused();
    await expect(correction).toHaveValue('I drink tea, not coffee.');
    const markup = 'I drink coffee. <img src=x onerror="window.memoryInjected=true"><script>window.memoryInjected=true</script>';
    await correction.fill(markup);
    await press(memory.getByRole('button',{name:'Save correction of memory 1',exact:true}));
    await expect(notice).toHaveText('Corrected. The old text stays in the history. This memory was changed after the answer. The answer used an older text.');
    await expect(notice).toBeFocused();
    // Text is text.
    await expect(rows.first().locator('pre')).toHaveText(markup);
    await expect(memory.locator('img,script')).toHaveCount(0);
    assert.equal(await page.evaluate(()=>window.memoryInjected),undefined);
    await question('Do I drink coffee?');

    // Forget it: the next answer does not use it. The button for the way back has the focus.
    await press(rows.getByRole('button',{name:'Forget memory 1',exact:true}));
    await expect(notice).toContainText('Forgotten. Answers no longer use it, but its text stays in the history and in backups.');
    await expect(rows.first()).toContainText('forgotten');
    await expect(rows.getByRole('button',{name:'Restore memory 1',exact:true})).toBeFocused();
    await expect(rows.getByRole('button',{name:'Correct memory 1',exact:true})).toHaveCount(0);
    await question('Do I drink coffee?');
    await expect(ask.getByRole('button',{name:/^Open memory/})).toHaveCount(0);
    await press(rows.getByRole('button',{name:'Restore memory 1',exact:true}));
    await expect(notice).toContainText('Restored.');

    // Pin it: now it is part of a question without a common word.
    await press(rows.getByRole('button',{name:'Pin memory 1',exact:true}));
    await expect(notice).toContainText('Pinned. It is part of every question.');
    await expect(rows.first()).toContainText('active · pinned');
    await question('Which planet is the largest?');
    await expect(ask.getByRole('button',{name:'Open memory 1',exact:true})).toBeVisible();

    // A pin does not make a fact newer, so it cannot win over a newer one with its key. A newer one cannot win over a pin.
    const key = ['--key','car'];
    cli('memory','add','My car is red.',...key,'--from','2020-01-01');cli('memory','add','My car is blue.',...key);
    await press(all);
    await press(row('My car is red.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toHaveText('Nothing was saved. Ask uses the newest memory with a key, so an older one cannot be pinned; correct or unpin the pinned one, or forget the newer one.');
    for (const [name,said] of [['Pin','Pinned.'],['Unpin','Unpinned.'],['Forget','Forgotten.']]) {
      await press(row('My car is blue.').getByRole('button',{name:new RegExp(`^${name} memory`)}));
      await expect(notice).toContainText(said);
    }
    await press(row('My car is red.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toContainText('Pinned.');
    const {memories} = JSON.parse(cli('memory','list','--json'));
    assert.match(memories.find(memory => memory.body==='My car is red.').valid_from,/^(2020-01-01|2019-12-31)T/);
    for (const text of ['My car is red.','My car is blue.']) cli('memory','forget',memories.find(memory => memory.body===text).item_id);

    // Search finds other forms of a word, and shows the pins that would go along.
    await memory.getByLabel('Search memories').fill('facts');
    await page.keyboard.press('Enter');
    await expect(memory.getByRole('heading',{name:'Memories for “facts”',exact:true})).toBeVisible();
    await expect(notice).toHaveText('11 in use with one of these words, and 1 pinned.');
    // What the search shows can be changed too, although it knows less about a memory.
    await press(row('Old fact 3.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toContainText('Pinned.');
    await press(row('Old fact 3.').getByRole('button',{name:/^Forget memory/}));
    await expect(rows).toHaveCount(1);  // The search would not find it any more.
    await expect(rows.first()).toContainText('forgotten · pinned');

    // A refusal is a sentence, and what was written stays.
    const long = 'All my answers. '.repeat(150);
    await memory.getByLabel('New memory').fill(long);
    await memory.getByLabel(/^Pin:/).check();
    await press(memory.getByRole('button',{name:'Save memory',exact:true}));
    await expect(notice).toHaveText('Nothing was saved. The pinned memories would not fit beside a question any more; shorten this one, or unpin another one.');
    await expect(memory.getByLabel('New memory')).toHaveValue(long);
    await memory.getByLabel('New memory').fill('é'.repeat(2049));
    await expect(memory.getByRole('button',{name:'Save memory',exact:true})).toBeDisabled();
    await memory.getByLabel('New memory').fill('');

    // Somebody corrects a memory in the terminal while this page still shows the old text.
    await press(all);
    await expect(row('Old fact 11.')).toBeVisible();
    cli('memory','correct',f.newest,'New fact 11.');
    const conflict = 'This memory has changed since it was shown here, so this change was not saved. Show the memories again, then decide.';
    await press(row('Old fact 11.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toHaveText(conflict);
    const refused = page.waitForResponse(response => response.url().endsWith('/suppress'));
    await press(row('Old fact 11.').getByRole('button',{name:/^Forget memory/}));
    assert.equal((await refused).status(),422);
    await expect(notice).toHaveText(conflict);
    await expect(row('Old fact 11.')).toBeVisible();
    await press(all);
    await expect(row('New fact 11.')).toHaveText(/· active · [0-9a-f]{8}/);  // Neither pinned nor forgotten.

    // Delete one for good. The page says first what goes and what stays, and asks.
    cli('memory','add','My bike is green.');cli('memory','add','Ana says: my bike is green!');
    await question('Is my bike green?');
    await press(all);
    const bike = rows.filter({has:page.getByText('My bike is green.',{exact:true})}), last = bike.getByRole('button',{name:/^Delete memory/});
    const really = bike.getByRole('group',{name:/^Delete memory \d+ for good$/});
    await press(last);
    await expect(really.getByText(/^This deletes for good:/)).toBeFocused();
    await expect(really).toContainText('1 text of this memory; the digests of 1 answer that used it. It cannot be undone.');
    await expect(really).toContainText(/Other memories with the same words stay: [0-9a-f]{8}/);
    await press(really.getByRole('button',{name:'Keep it',exact:true}));
    await expect(really).toHaveCount(0);await expect(last).toBeFocused();
    // Somebody corrects it before the answer to the question: then it is not deleted.
    const {memories:both} = JSON.parse(cli('memory','list','--limit','2','--json')), green = both.find(memory => memory.body==='My bike is green.');
    await press(last);await expect(really).toBeVisible();
    cli('memory','correct',green.item_id,'My bike is red.');
    await expect(really.getByRole('button',{name:/^Delete for good/})).toHaveAttribute('aria-disabled','false');
    await press(really.getByRole('button',{name:/^Delete for good/}));
    await expect(notice).toHaveText(conflict);
    await press(all);
    const red = row('My bike is red.');
    await press(red.getByRole('button',{name:/^Delete memory/}));
    await expect(red).toContainText('2 texts of this memory');
    await expect(red.getByRole('button',{name:/^Delete for good/})).toHaveAttribute('aria-disabled','false');
    await page.keyboard.press('Tab');await page.keyboard.press('Tab');await page.keyboard.press('Enter');
    await expect(notice).toHaveText('Deleted for good. Copies outside of the database stay, for example in backups. 10 shown, the newest text first.',{timeout:30000});
    await expect(notice).toBeFocused();
    await expect(red).toHaveCount(0);
    await expect(row('Ana says: my bike is green!')).toBeVisible();
    // The answer still names it, and the page says what happened to it.
    const opened = ask.getByRole('button',{name:/^Open memory/});
    for (let i = 0, gone = false; !gone; i++) {  // It is one of several that the answer used.
      let purged;  // Read here, because the browser may forget the content of a response at any time.
      await page.route(/\/v2\/memory\?item_id=/,async route=>{
        const response = await route.fetch({maxRetries:2}), body = await response.json();
        await route.fulfill({response});({purged} = body);},{times:1});
      await press(opened.nth(i));
      await expect.poll(()=>purged,{timeout:15000}).toBeDefined();
      gone = purged.length===1;
    }
    await expect(notice).toHaveText(/^This memory was deleted for good: .*\d.*\.$/);
    await expect(rows).toHaveCount(0);
    await press(all);

    // Nothing is wider than the screen, nothing is stored in the browser, and no text of a memory is in an address.
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),375);
    assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
    assert.ok(addresses.every(address=>!/tea|coffee|answers|bike/i.test(decodeURIComponent(address))));
    assert.equal(page.url(),`${f.origin}/`);
    await memory.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT});
    console.log(JSON.stringify({item,purged:green.item_id}));
  }
  await context.close();
} finally {await browser.close();}
