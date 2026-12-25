// Production assets, physical loopback HTTP/Postgres. Only the model/process/
// hardware are Python fixtures. No route mocking, browser storage or provider fallback.
import {readFileSync, writeFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const fixture = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  const outcomes = {};
  await page.goto(fixture.origin);
  await page.getByLabel('One-use pairing code from your terminal').fill(fixture.code);
  await page.getByRole('button',{name:'Pair',exact:true}).click();
  const ask = page.getByRole('region',{name:'Offline Ask'});
  await expect(ask).toBeVisible();
  // The model gets a head start when the owner begins to write, and only then: not when the cursor is in the field.
  const early = [];
  page.on('response',r => {if(new URL(r.url()).pathname==='/v1/ask/load') early.push(r.status());});
  await ask.getByLabel('Question',{exact:true}).focus();
  await page.waitForTimeout(300);
  assert.deepEqual(early,[]);
  await ask.getByLabel('Question',{exact:true}).pressSequentially('Why',{delay:50});
  await expect.poll(()=>early.length).toBe(1);
  await ask.getByLabel('Question',{exact:true}).fill('é'.repeat(2100));
  await expect(ask.getByRole('button',{name:'Ask offline',exact:true})).toBeDisabled();
  async function submit(question) {
    await ask.getByLabel('Question',{exact:true}).fill(question);
    await ask.getByRole('button',{name:'Ask offline',exact:true}).click();
    await expect(ask.getByTestId('ask-id')).toHaveText(/[0-9a-f-]{36}/);
    return await ask.getByTestId('ask-id').textContent();
  }
  async function state(id, value) {
    await expect.poll(async()=>{
      const response = await context.request.get(`${fixture.origin}/v1/ask/${id}`);
      return response.ok() ? (await response.json()).state : 'UNAVAILABLE_READ';
    },{timeout:10000}).toBe(value);
  }
  const completed = await submit('SYNTHETIC_MISSION_ASK: show literal markup.');
  await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  await expect(ask.getByTestId('ask-answer')).toContainText('<img src=x');
  assert.equal(await page.evaluate(()=>window.askInjected),undefined);
  await expect(ask.locator('img,script')).toHaveCount(0);
  // The answer cites a source by its place in this list.
  const {sources} = await (await context.request.get(`${fixture.origin}/v1/ask/${completed}`)).json();
  assert.equal(sources.length,2);
  await expect(ask).toContainText(sources.map((source,i)=>`${i+1}: ${source.source_id} `).join(''));
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  await page.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT,fullPage:true});
  assert.deepEqual(early,[200]);  // Once is enough for a while.
  outcomes[completed]='COMPLETED';
  await ask.getByRole('button',{name:'New question',exact:true}).click();
  const cancelled = await submit('SYNTHETIC WAIT_FOR_CANCEL explicit');
  await state(cancelled,'RUNNING');
  await ask.getByRole('button',{name:'Cancel request',exact:true}).click();
  await expect(ask.getByTestId('ask-notice')).toContainText('Canonical request state: CANCELLED');
  await expect(ask.getByTestId('ask-answer')).toHaveCount(0);
  await state(cancelled,'CANCELLED');outcomes[cancelled]='CANCELLED';
  await ask.getByRole('button',{name:'New question',exact:true}).click();
  const disconnected = await submit('SYNTHETIC WAIT_FOR_CANCEL disconnect');
  await state(disconnected,'RUNNING');
  await context.setOffline(true);
  // Chromium offline emulation can leave an existing loopback response open.
  // Exercise the real Stop waiting control to close that physical HTTP stream.
  await ask.getByRole('button',{name:'Stop waiting',exact:true}).click();
  await expect(ask.getByTestId('ask-notice')).toContainText('UNCONFIRMED',{timeout:10000});
  await expect(ask.getByRole('button',{name:'Ask offline',exact:true})).toBeDisabled();
  await expect(ask.getByRole('button',{name:'New question',exact:true})).toHaveCount(0);
  await context.setOffline(false);
  await state(disconnected,'CANCELLED');
  await ask.getByRole('button',{name:'Inspect receipt',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('CANCELLED');outcomes[disconnected]='CANCELLED';
  await ask.getByRole('button',{name:'New question',exact:true}).click();
  const unavailable = await submit('SYNTHETIC MODEL_UNAVAILABLE');
  // The server has recorded the failure before it replies, and says what to do. The receipt says the same.
  await expect(ask.getByTestId('ask-notice')).toHaveText(/^No answer\. /);
  await expect(ask.getByRole('button',{name:'New question',exact:true})).toBeVisible();
  await ask.getByRole('button',{name:'Inspect receipt',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('UNAVAILABLE');
  await expect(ask).toContainText('Unavailable: no completed usage measurement.');
  await expect(ask.getByTestId('ask-answer')).toHaveCount(0);outcomes[unavailable]='UNAVAILABLE';
  await ask.getByRole('button',{name:'New question',exact:true}).click();

  // The model writes the first part of an answer and then waits: the page shows that part, as text and not as confirmed.
  const partial = ask.getByTestId('ask-partial'), answer = ask.getByTestId('ask-answer');
  async function begin(question) {
    const id = await submit(question);
    await expect(partial).toContainText('<img src=x');
    await expect(ask).toContainText('Answer, still being written');
    await state(id,'RUNNING');
    await expect(answer).toHaveCount(0);
    await expect(ask.locator('img,script')).toHaveCount(0);
    // A screen reader does not read every part.
    assert.equal(await partial.evaluate(node=>node.closest('[aria-live],[role=status]')),null);
    return id;
  }
  const written = await begin('SYNTHETIC WRITE_SLOWLY');
  const live = ask.locator('div[aria-live=polite]');
  await expect(live).toBeEmpty();  // It is there before the answer, so that the answer is announced.
  writeFileSync(fixture.release,'');
  await expect(answer).toHaveText(/READY AND MORE$/);
  await expect(live.getByTestId('ask-answer')).toHaveCount(1);
  await expect(partial).toHaveCount(0);
  await expect(ask.getByTestId('ask-cut')).toContainText('maximum length');
  await state(written,'COMPLETED');outcomes[written]='COMPLETED';
  assert.equal(await page.evaluate(()=>window.askInjected),undefined);
  await ask.getByRole('button',{name:'New question',exact:true}).click();
  await expect(answer).toHaveCount(0);

  const stopped = await begin('SYNTHETIC WRITE_THEN_WAIT explicit');
  await ask.getByRole('button',{name:'Cancel request',exact:true}).click();
  await expect(ask.getByTestId('ask-notice')).toContainText('Canonical request state: CANCELLED');
  await expect(partial).toHaveCount(0);
  await state(stopped,'CANCELLED');outcomes[stopped]='CANCELLED';
  await ask.getByRole('button',{name:'New question',exact:true}).click();

  // Text of an unknown ending stays, marked, until the receipt says that it never became an answer.
  const left = await begin('SYNTHETIC WRITE_THEN_WAIT disconnect');
  await ask.getByRole('button',{name:'Stop waiting',exact:true}).click();
  await expect(ask).toContainText('Incomplete answer, not confirmed');
  await expect(partial).toHaveCount(1);
  await state(left,'CANCELLED');outcomes[left]='CANCELLED';
  await ask.getByRole('button',{name:'Inspect receipt',exact:true}).click();
  await expect(partial).toHaveCount(0);
  await ask.getByRole('button',{name:'New question',exact:true}).click();

  const crashed = await begin('SYNTHETIC WRITE_THEN_CRASH');
  writeFileSync(fixture.release,'');
  await expect(ask.getByTestId('ask-notice')).toHaveText(/^No answer\. The model did not finish its answer in time/);
  await expect(ask).toContainText('Incomplete answer, not confirmed');
  await expect(partial).toContainText('<img src=x');
  await expect(answer).toHaveCount(0);
  await ask.getByRole('button',{name:'Inspect receipt',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('UNAVAILABLE');
  await expect(partial).toHaveCount(0);
  outcomes[crashed]='UNAVAILABLE';

  await page.reload();
  await ask.getByLabel('Recover receipt by request ID').fill(completed);
  await ask.getByRole('button',{name:'Inspect receipt',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  await expect(ask.getByTestId('ask-answer')).toHaveCount(0);
  await expect(ask.getByTestId('ask-notice')).toContainText('cannot recover answer text');
  await expect(page.getByRole('button',{name:'Log out',exact:true})).toHaveCount(0);
  console.log(JSON.stringify(outcomes));
  await context.close();
} finally {await browser.close();}
