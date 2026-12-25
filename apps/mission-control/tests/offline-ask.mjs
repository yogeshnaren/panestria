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
  const ask = page.getByRole('region',{name:'Ask',exact:true});
  await expect(ask).toBeVisible();
  const notice = ask.getByTestId('ask-notice');
  // The model gets a head start when the owner begins to write, and only then: not when the cursor is in the field.
  const early = [];
  page.on('response',r => {if(new URL(r.url()).pathname==='/v1/ask/load') early.push(r.status());});
  await ask.getByLabel('Question',{exact:true}).focus();
  await page.waitForTimeout(300);
  assert.deepEqual(early,[]);
  await ask.getByLabel('Question',{exact:true}).pressSequentially('Why',{delay:50});
  await expect.poll(()=>early.length).toBe(1);
  await ask.getByLabel('Question',{exact:true}).fill('é'.repeat(2100));
  await expect(ask.getByRole('button',{name:'Ask',exact:true})).toBeDisabled();
  async function submit(question) {
    await ask.getByLabel('Question',{exact:true}).fill(question);
    await ask.getByRole('button',{name:'Ask',exact:true}).click();
    await expect(ask.getByTestId('ask-id')).toHaveText(/[0-9a-f-]{36}/);
    const id = await ask.getByTestId('ask-id').textContent();
    assert.ok(!(id in outcomes));
    return id;
  }
  // The record of a request is part of the technical details.
  async function record(id, value) {
    const input = ask.getByLabel('Look up a request by its ID');
    if (!await input.isVisible()) await ask.getByText('Technical details',{exact:true}).click();
    await input.fill(id);
    await ask.getByRole('button',{name:'Look up',exact:true}).click();
    await expect(ask).toContainText(`Record of ${id}: ${value}`);
  }
  // Without a network nobody confirms that it stopped. The page closes the connection and says that it does not know.
  async function loseConnection() {
    await context.setOffline(true);
    await ask.getByRole('button',{name:'Stop',exact:true}).click();
    await expect(notice).toContainText('It is not known yet what became of this question',{timeout:10000});
    await expect(ask.getByRole('button',{name:'Ask',exact:true})).toBeDisabled();
    await context.setOffline(false);
  }
  const check = () => ask.getByRole('button',{name:'Check again',exact:true}).click();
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
  const cancelled = await submit('SYNTHETIC WAIT_FOR_CANCEL explicit');
  await state(cancelled,'RUNNING');
  await ask.getByRole('button',{name:'Stop',exact:true}).click();
  await expect(notice).toHaveText('Stopped. This question has no answer.');
  // The last answer stays, with its own question, until another one begins.
  await expect(ask.getByTestId('ask-answer')).toContainText('<img src=x');
  await expect(ask.getByTestId('ask-asked')).toHaveText('SYNTHETIC_MISSION_ASK: show literal markup.');
  await state(cancelled,'CANCELLED');outcomes[cancelled]='CANCELLED';
  const disconnected = await submit('SYNTHETIC WAIT_FOR_CANCEL disconnect');
  await state(disconnected,'RUNNING');
  await loseConnection();
  await state(disconnected,'CANCELLED');
  await check();
  await expect(notice).toHaveText('Stopped. This question has no answer.');
  await expect(ask.getByTestId('ask-state')).toHaveText('CANCELLED');outcomes[disconnected]='CANCELLED';
  const unavailable = await submit('SYNTHETIC MODEL_UNAVAILABLE');
  // The server has recorded the failure before it replies, and says what to do. The receipt says the same.
  await expect(notice).toHaveText(/^No answer\. /);
  // The question is still there, to change it or to send it again.
  await expect(ask.getByLabel('Question',{exact:true})).toHaveValue('SYNTHETIC MODEL_UNAVAILABLE');
  await expect(ask.getByRole('button',{name:'Ask',exact:true})).toBeEnabled();
  await record(unavailable,'UNAVAILABLE');
  await expect(ask).toContainText('not measured, because there was no complete answer.');
  await expect(ask.getByTestId('ask-answer')).toContainText('<img src=x');outcomes[unavailable]='UNAVAILABLE';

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

  const stopped = await begin('SYNTHETIC WRITE_THEN_WAIT explicit');
  await ask.getByRole('button',{name:'Stop',exact:true}).click();
  await expect(notice).toHaveText('Stopped. This question has no answer.');
  await expect(partial).toHaveCount(0);
  await state(stopped,'CANCELLED');outcomes[stopped]='CANCELLED';

  // Text of an unknown ending stays, marked, until the receipt says that it never became an answer.
  const left = await begin('SYNTHETIC WRITE_THEN_WAIT disconnect');
  await loseConnection();
  await expect(ask).toContainText('Incomplete answer: the rest did not come');
  await expect(partial).toHaveCount(1);
  await state(left,'CANCELLED');outcomes[left]='CANCELLED';
  await check();
  await expect(partial).toHaveCount(0);

  const crashed = await begin('SYNTHETIC WRITE_THEN_CRASH');
  writeFileSync(fixture.release,'');
  await expect(notice).toHaveText(/^No answer\. The model did not finish its answer in time/);
  await expect(ask).toContainText('Incomplete answer: the rest did not come');
  await expect(partial).toContainText('<img src=x');
  await expect(answer).toHaveCount(0);
  await record(crashed,'UNAVAILABLE');
  outcomes[crashed]='UNAVAILABLE';

  await page.reload();
  await record(completed,'COMPLETED');
  await expect(ask.getByTestId('ask-answer')).toHaveCount(0);
  await expect(ask.getByTestId('ask-lookup-notice')).toContainText('The text of the question and of the answer is not kept.');
  await expect(page.getByRole('button',{name:'Log out',exact:true})).toHaveCount(0);
  console.log(JSON.stringify(outcomes));
  await context.close();
} finally {await browser.close();}
