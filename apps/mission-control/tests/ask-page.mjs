// The Ask page of the owner app, at the width of a phone and mostly with the keyboard. Physical loopback HTTP and
// PostgreSQL with production assets; the model and the hardware are Python fixtures. Some replies of the server are lost
// or held back here, but none is invented except where a comment says so.
import {readFileSync, writeFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext({viewport:{width:375,height:812}});
  const page = await context.newPage();
  const states = {}, addresses = [];
  let posts = 0;
  page.on('request',request => {
    addresses.push(request.url());
    if (new URL(request.url()).pathname==='/v1/ask') posts++;
  });
  const ask = page.getByRole('region',{name:'Ask',exact:true}), memory = page.getByRole('region',{name:'Memory',exact:true});
  const field = ask.getByLabel('Question',{exact:true}), send = ask.getByRole('button',{name:'Ask',exact:true});
  const stop = ask.getByRole('button',{name:'Stop',exact:true}), again = ask.getByRole('button',{name:'Check again',exact:true});
  const notice = ask.getByTestId('ask-notice'), answer = ask.getByTestId('ask-answer'), partial = ask.getByTestId('ask-partial');
  const used = ask.getByTestId('ask-memories').getByRole('listitem');
  const question = url => url.pathname==='/v1/ask', receipt = url => /^\/v1\/ask\/[0-9a-f-]{36}$/.test(url.pathname);
  const one = url => url.pathname==='/v2/memory' && url.searchParams.has('item_id');
  const session = name => page.getByRole('region',{name:`${name} session`,exact:true});
  async function pair(scope, name) {
    const {code} = JSON.parse(execFileSync(f.python,['-m','panestria.cli.main','pair-code','--config',f.config,'--scope',scope],
      {encoding:'utf8',timeout:15000}));
    await session(name).getByRole('textbox').fill(code);
    await session(name).getByRole('button',{name:`Pair ${name}`,exact:true}).click();
    await expect(session(name).getByTestId(`session-${scope}`)).toContainText('Paired in this tab until');
  }
  // Sends a question with the keyboard. Returns its id, and notes which state the server must have in the end.
  async function submit(text, state) {
    const before = await ask.getByTestId('ask-id').textContent();
    await field.fill(text);await page.keyboard.press('Control+Enter');
    await expect(ask.getByTestId('ask-id')).not.toHaveText(before);
    const id = await ask.getByTestId('ask-id').textContent();
    assert.ok(!(id in states));states[id] = state;
    return id;
  }
  const done = /^Done\. The answer is only on this page\./;

  await page.goto(f.origin);
  await pair('activity','Activity');
  await expect(ask).toContainText('To ask a question, first enter a pairing code above.');
  await pair('ask','Ask');

  // Enter begins a line, Ctrl+Enter sends. A held key sends once, and an empty question is not sent.
  await field.focus();await page.keyboard.press('Control+Enter');
  await field.pressSequentially('Say');await page.keyboard.press('Enter');await page.keyboard.type('READY');
  await expect(field).toHaveValue('Say\nREADY');
  await expect(field).toHaveAccessibleDescription(/Ctrl\+Enter sends the question/);
  assert.equal(posts,0);
  await page.keyboard.down('Control');await page.keyboard.down('Enter');await page.keyboard.down('Enter');await page.keyboard.up('Enter');
  await page.keyboard.up('Control');
  await expect(notice).toHaveText(done);
  assert.equal(posts,1);
  states[await ask.getByTestId('ask-id').textContent()] = 'COMPLETED';
  await expect(answer).toHaveText('READY');
  await expect(ask).toContainText('No memory was used.');
  // The answer comes right after the form. It is announced once; the rest of the page is not part of that.
  await expect(ask.locator('[aria-live] pre')).toHaveCount(1);
  await expect(ask.locator('[aria-live]')).toHaveText('AnswerREADY');
  await expect(ask.getByLabel('Look up a request by its ID')).toBeHidden();
  // The field is empty and has the cursor: the next question needs no other step.
  await expect(field).toHaveValue('');await expect(field).toBeFocused();
  await expect(ask.getByTestId('ask-asked')).toHaveText('Say\nREADY');

  // The texts of the memories come after the answer, and nothing waits for them.
  let release;const open = new Promise(resolve => {release = resolve;});
  const wait = async route => {await open;await route.fallback();};
  await page.route(one,wait);
  await submit('Do I grow roses?','COMPLETED');
  await expect(notice).toHaveText(done);
  await expect(answer).toHaveText('READY');
  await expect(used).toHaveCount(5);
  for (const row of await used.all()) await expect(row).toHaveText('A memory Open');
  release();
  for (const row of await used.all()) await expect(row).toHaveText(/^Garden fact \d: (roses )+.*… Open$/);
  await page.unroute(one,wait);
  await ask.getByRole('button',{name:'Show all 7 memories',exact:true}).click();
  await expect(used).toHaveCount(7);
  await expect(used.nth(5).getByRole('button')).toBeFocused();  // The button that had the focus is gone.
  await expect(used.last()).toHaveText(/^Garden fact \d: /);
  const text = await used.nth(1).locator('span').textContent();
  await used.nth(1).getByRole('button',{name:'Open memory 2',exact:true}).press('Enter');
  await expect(memory.getByRole('heading',{name:'One memory',exact:true})).toBeFocused();
  await expect(memory.getByRole('status')).toHaveText('The answer used this text.');
  await expect(memory.getByRole('listitem')).toContainText(text.slice(0,-1));
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),375);

  // A text that cannot be read, or that is not the one that the answer used, is no error of the answer.
  let first = true;
  await page.route(one,route => {if(!first) return route.fallback();first = false;return route.abort();});
  await submit('Are my roses red?','COMPLETED');
  await expect(notice).toHaveText(done);
  await expect(used.nth(4)).toHaveText(/^Garden fact \d: /);  // One that fails does not keep the others from it.
  await expect(used.first()).toHaveText('A memory Open');
  await expect(notice).toHaveText(done);
  await page.unroute(one);
  // Invented: another hash, as after a correction.
  await page.route(one,async route => {
    const response = await route.fetch({maxRetries:2}), body = await response.json();
    body.memories[0].sha256 = '0'.repeat(64);await route.fulfill({response,json:body}).catch(()=>{});
  });
  await submit('Are my roses white?','COMPLETED');
  await expect(used.first()).toHaveText('A memory that was changed after the answer Open');
  await page.unroute(one);
  // Invented: no such memory, as after its removal.
  await page.route(one,async route => {
    const response = await route.fetch({maxRetries:2});
    await route.fulfill({response,json:{...await response.json(),memories:[]}}).catch(()=>{});
  });
  await submit('Are my roses gone?','COMPLETED');
  await expect(used.first()).toHaveText('A memory that cannot be found any more Open');
  await page.unroute(one);

  // Prose has the font of the page. Invented: an answer with a table, which needs letters of one width.
  const font = () => answer.evaluate(element => getComputedStyle(element).fontFamily);
  assert.equal(await font(),await page.evaluate(()=>getComputedStyle(document.body).fontFamily));
  await page.route(question,async route => {
    const response = await route.fetch({maxRetries:2});await route.fulfill({response,body:(await response.text()).replaceAll('READY','| a | b |')});
  });
  await submit('Is this a table?','COMPLETED');
  await expect(answer).toHaveText('| a | b |');assert.match(await font(),/monospace/);
  await page.unroute(question);
  await submit('Are my roses gone?','COMPLETED');await expect(answer).toHaveText('READY');

  // The reply is lost after the server has answered. The page asks what became of the question, and sends nothing again.
  let sent = posts;
  await page.route(question,async route => {await route.fetch({maxRetries:2});await route.abort();});
  await submit('Is this lost?','COMPLETED');
  await expect(notice).toHaveText('The question was answered, but the answer did not reach this page, and Panestria does not keep it. Ask it again.');
  // The last answer is nowhere else, so it stays, with its question.
  await expect(answer).toHaveText('READY');await expect(ask.getByTestId('ask-asked')).toHaveText('Are my roses gone?');
  await expect(ask.getByRole('heading',{name:'Earlier question',exact:true})).toBeVisible();
  await expect(field).toHaveValue('Is this lost?');
  assert.equal(posts,sent+1);
  await page.unroute(question);
  // To look up another record leaves the answer alone. A key that is held in the field reads it once.
  const old = Object.keys(states)[0], shown = ask.locator('details p',{hasText:'Record of'}).locator('code');
  const looks = () => addresses.filter(address => receipt(new URL(address))).length;
  await ask.getByText('Technical details',{exact:true}).click();
  const search = ask.getByLabel('Look up a request by its ID');
  await search.fill(old);let before = looks();
  await page.keyboard.down('Enter');await expect(shown).toHaveText(old);
  await page.keyboard.down('Enter');await page.keyboard.down('Enter');await page.keyboard.up('Enter');
  await page.waitForTimeout(200);assert.equal(looks(),before+1);
  await expect(answer).toHaveText('READY');await expect(ask.getByTestId('ask-asked')).toHaveText('Are my roses gone?');
  // It never arrives. The server has no record of it, also not a moment later.
  await page.route(question,route => route.abort());
  const reads = looks();
  delete states[await submit('Does this arrive?')];
  const nothing = 'Panestria has no record of this question, so it was not answered. Ask it again.';
  await expect(notice).toHaveText(nothing);
  assert.equal(looks(),reads+2);
  assert.equal(posts,sent+2);
  await page.unroute(question);

  // A refusal is the sentence of the server. Invented: this computer has no battery.
  const battery = 'The computer runs on battery, and Ask waits for mains power. Connect the charger.';
  await page.route(question,route => route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({code:'battery_or_power_unknown',message:battery})}));
  delete states[await submit('Is this refused?')];
  await expect(notice).toHaveText(`No answer. ${battery}`);
  await expect(field).toHaveValue('Is this refused?');
  // A key that is still held does not send the question again after the refusal.
  const held = posts;
  await page.keyboard.down('Control');await page.keyboard.down('Enter');
  await expect.poll(()=>posts).toBe(held+1);await expect(send).toBeEnabled();
  await page.keyboard.down('Enter');await page.keyboard.up('Enter');await page.keyboard.up('Control');
  await page.waitForTimeout(200);assert.equal(posts,held+1);
  // Nor does a double click, or a key that is held on the button.
  await send.click();await expect.poll(()=>posts).toBe(held+2);await expect(send).toBeEnabled();
  await page.mouse.down({clickCount:2});await page.mouse.up({clickCount:2});  // The second click, after the refusal.
  await page.waitForTimeout(200);assert.equal(posts,held+2);
  await send.focus();await page.keyboard.down('Enter');await expect.poll(()=>posts).toBe(held+3);await expect(send).toBeEnabled();
  await page.keyboard.down('Enter');await page.keyboard.up('Enter');await page.waitForTimeout(200);assert.equal(posts,held+3);
  await page.unroute(question);
  // The server has a fault. It says so, and later that it has no record of the question.
  await page.route(question,route => route.fulfill({status:503,contentType:'application/json',
    body:'{"code":"database_or_resource_unavailable","message":"The database does not answer."}'}));
  delete states[await submit('Is this recorded?')];
  await expect(notice).toHaveText(`The database does not answer. ${nothing}`);
  await page.unroute(question);
  // Without its database the server cannot say what it has recorded, so the page does not call this a refusal.
  await page.route(question,route => route.fulfill({status:503,contentType:'application/json',body:'{"code":"internal_error","message":"No."}'}));
  await page.route(receipt,route => route.fulfill({status:503,contentType:'application/json',body:'{"code":"database_unavailable","message":"No."}'}));
  delete states[await submit('Is this known?')];
  const unknown = 'It is not known yet what became of this question, and nothing was sent again.';
  await expect(notice).toHaveText(`${unknown} No.`);
  await expect(send).toBeDisabled();sent = posts;
  await field.focus();await page.keyboard.press('Control+Enter');assert.equal(posts,sent);
  await page.unroute(receipt);await page.unroute(question);
  const away = route => route.abort();
  await page.route(receipt,away);await again.click();
  await expect(notice).toHaveText(`${unknown} Panestria does not answer.`);
  await page.unroute(receipt,away);
  // One look at a time, however often and long the button is pressed.
  before = looks();
  await again.focus();await page.keyboard.down('Enter');await page.keyboard.down('Enter');await page.keyboard.down('Enter');await page.keyboard.up('Enter');
  await expect(notice).toHaveText(nothing);
  assert.equal(looks(),before+2);
  await expect(field).toBeFocused();  // The button that had the focus is gone.

  // Two clicks while the first look still waits for its reply: only the last look goes on.
  await page.route(question,away);await page.route(receipt,away);
  delete states[await submit('Is this looked for twice?')];
  await expect(notice).toHaveText(`${unknown} Panestria does not answer.`);
  await page.unroute(question,away);await page.unroute(receipt,away);
  let reply;const replies = new Promise(resolve => {reply = resolve;});
  const late = async route => {await replies;await route.fallback();};
  await page.route(receipt,late);before = looks();
  await again.click();await again.click();await expect.poll(looks).toBe(before+2);reply();
  await expect(notice).toHaveText(nothing);
  assert.equal(looks(),before+3);
  await page.unroute(receipt,late);

  // While it works: a sign, the text so far, and one button to stop. The question cannot be changed, and no second one sent.
  await submit('Write this SLOWLY','CANCELLED');
  await expect(partial).toHaveText('The first part');
  await expect(ask.getByRole('progressbar',{name:'Panestria is working'})).toBeVisible();
  await expect(notice).toHaveText('Working on the answer. This can take up to a minute.');
  await expect(send).toBeDisabled();await expect(field).not.toBeEditable();
  sent = posts;await page.keyboard.press('Control+Enter');await send.focus();await page.keyboard.press('Enter');assert.equal(posts,sent);
  await stop.focus();await page.keyboard.down('Enter');
  await expect(notice).toHaveText('Stopped. This question has no answer.');
  await expect(field).toBeFocused();await page.keyboard.down('Enter');await page.keyboard.up('Enter');  // Writes no line.
  await expect(partial).toHaveCount(0);await expect(ask.getByRole('progressbar')).toHaveCount(0);
  await expect(stop).toHaveCount(0);await expect(field).toBeFocused();
  await expect(answer).toHaveCount(0);  // Since the first words of this one.
  await expect(ask.getByTestId('ask-state')).toHaveCount(0);  // Never the record of another question.
  await expect(field).toHaveValue('Write this SLOWLY');

  // It ends in the moment in which it is stopped. Invented: only the reply to the button. The answer is still shown.
  await page.route('**/v1/ask/*/cancel',route => route.fulfill({json:{request_id:route.request().url().split('/').at(-2),state:'COMPLETED'}}));
  await submit('Finish this SLOWLY','COMPLETED');
  await expect(partial).toHaveText('The first part');
  await stop.click();
  await expect(notice).toHaveText('The question ended before it could be stopped.');
  writeFileSync(f.release,'');
  await expect(answer).toHaveText('The first partREADY');await expect(notice).toHaveText(done);
  await page.unroute('**/v1/ask/*/cancel');

  // The connection is gone, but the server says that it still works on the question. Invented: only that state.
  const running = async route => {
    const response = await route.fetch({maxRetries:2});
    await route.fulfill({response,json:{...await response.json(),state:'RUNNING',code:null}});
  };
  await page.route(receipt,running);
  await page.route(question,async route => {await route.fetch({maxRetries:2});await route.abort();});
  const runningId = await submit('Is this running?','COMPLETED');
  await expect(notice).toHaveText('This question is not finished, but its answer cannot reach this page any more. You can stop it.');
  await expect(send).toBeDisabled();await expect(stop).toBeEnabled();
  // A record that is looked up now is still there after the next look at the running question.
  await search.fill(old);await search.press('Enter');await expect(shown).toHaveText(old);
  before = looks();await expect.poll(looks,{timeout:20000}).toBeGreaterThan(before+1);await expect(shown).toHaveText(old);
  // The request to stop is lost. The page says "You can stop it", so the button works again.
  await page.route('**/v1/ask/*/cancel',away);
  await stop.click();await expect(notice).toHaveText('Stopping…');
  await expect(notice).toContainText('You can stop it.');await expect(stop).toBeEnabled();
  await page.unroute('**/v1/ask/*/cancel');
  await page.unroute(receipt,running);
  await expect(notice).toContainText('The question was answered, but the answer did not reach this page');  // Without a click.
  await expect(shown).toHaveText(runningId);  // Its own record again, because the notice can refer to it.
  await page.unroute(question);
  // To look up a question that still runs also leaves the answer alone, and so does an ID that nobody knows.
  await page.route(receipt,running);
  await search.fill(old);await search.press('Enter');await expect(notice).toContainText('You can stop it.');
  await expect(answer).toHaveText('The first partREADY');await expect(ask.getByTestId('ask-asked')).toHaveText('Finish this SLOWLY');
  await page.unroute(receipt,running);await expect(notice).toContainText('The question was answered, but');
  await search.fill(crypto.randomUUID());await search.press('Enter');
  await expect(ask.getByTestId('ask-lookup-notice')).not.toHaveText('The text of the question and of the answer is not kept.');
  await expect(shown).toHaveText(old);await expect(answer).toHaveText('The first partREADY');

  // A long text stays whole.
  await field.fill('');await field.focus();
  await page.keyboard.insertText('x'.repeat(4090)+' and never at night.');
  await expect(field).toHaveValue(/ at night\.$/);
  await expect(ask).toContainText('This question is too long. Shorten it.');
  await expect(field).toHaveAccessibleDescription(/^4110 of at most 4096 bytes\./);
  sent = posts;await page.keyboard.press('Control+Enter');await expect(send).toBeDisabled();assert.equal(posts,sent);

  // Leaving the page removes everything at once.
  await submit('Say READY to my roses for the last time','COMPLETED');await expect(notice).toHaveText(done);await expect(used.first()).toHaveText(/^Garden/);
  await field.fill('Half a thought');
  assert.deepEqual(await page.evaluate(()=>{
    window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));
    return [document.querySelector('#ask-question').value,/last time|READY|Garden/.test(document.querySelector('section[aria-label=Ask]').textContent)];
  }),['',false]);

  // So does the end of the session, also while another session keeps the page open.
  await submit('Say READY to my roses and log out','COMPLETED');await expect(notice).toHaveText(done);await expect(used.first()).toHaveText(/^Garden/);
  await field.fill('Half a thought');
  await page.getByRole('button',{name:'Log out of Ask',exact:true}).click();
  await expect(notice).toHaveText('The session has ended, so the question and the answer were removed from this page.');
  await expect(field).toHaveValue('');await expect(answer).toHaveCount(0);await expect(ask.getByTestId('ask-asked')).toHaveCount(0);
  await expect(ask).not.toContainText(/READY|Garden/);
  // If a question was running, the page finds out what became of it as soon as it may.
  await pair('ask','Ask');
  await submit('End this SLOWLY',null);
  await expect(partial).toHaveText('The first part');
  await page.getByRole('button',{name:'Log out of Ask',exact:true}).click();
  await expect(partial).toHaveCount(0);await expect(field).toHaveValue('');
  await pair('ask','Ask');
  await expect(notice).toHaveText(/^(Stopped|No answer|The session has ended)/);
  await field.fill('One more');await expect(send).toBeEnabled();

  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert.ok(addresses.every(address => !/roses|READY|SLOWLY/i.test(decodeURIComponent(address))));
  console.log(JSON.stringify({states}));
  await context.close();
} finally {await browser.close();}
