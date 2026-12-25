// The owner app when the server refuses requests because there are too many. Real loopback HTTP and PostgreSQL with
// production assets; only the model, the hardware and the refusal of one question are fixtures.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect, request} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext();
  const page = await context.newPage(), sent = [];
  page.on('request',r => sent.push(`${r.method()} ${new URL(r.url()).pathname}`));
  const row = name => page.getByRole('region',{name:`${name} session`,exact:true});
  async function enter(name, code) {
    await row(name).getByRole('textbox').fill(code);
    await row(name).getByRole('button',{name:`Pair ${name}`,exact:true}).click();
  }
  async function pair(scope, name) {
    const {code} = JSON.parse(execFileSync(f.python,['-m','panestria.cli.main','pair-code','--config',f.config,'--scope',scope],
      {encoding:'utf8',timeout:15000}));
    await enter(name,code);
    await expect(row(name).getByTestId(`session-${scope}`)).toContainText('Paired in this tab until');
  }
  await page.goto(f.origin);
  await pair('activity','Activity');
  const freshness = page.getByTestId('project-freshness'), wait = page.getByTestId('server-wait');
  await expect(freshness).toContainText('Confirmed');

  // Another program on this computer uses up its attempts to pair. The owner's session has attempts of its own.
  const program = await request.newContext({extraHTTPHeaders:{Origin:f.origin}});
  const attempt = () => program.post(`${f.origin}/v1/session/ask/pair`,{data:{code:'00000000'}}).then(r => r.status());
  while (await attempt() !== 429);
  await pair('ask','Ask');
  // The owner uses up these, too. That stops no view of the page.
  const notice = row('Build').getByTestId('session-build-notice');
  for (let i = 0; i < 4; i++) {await enter('Build','00000000'); await expect(notice).toContainText('Pairing failed.'); await expect(row('Build').getByRole('button')).toBeEnabled();}
  const next = page.waitForRequest(r => r.url().includes('/v1/activity?'),{timeout:12000});
  await enter('Build','00000000');
  await expect(notice).toHaveText(/^Not paired\. The server is busy\. Try again in [0-9]+ seconds\.$/);
  await expect(wait).toHaveCount(0);
  await next;
  await expect(freshness).toContainText('Confirmed');

  // A question that the server refuses was never there: no ID, nothing to cancel, no second attempt, and its text stays.
  const ask = page.getByRole('region',{name:'Offline Ask'}), question = ask.getByLabel('Question',{exact:true});
  await page.route('**/v1/ask',r => r.fulfill({status:429,headers:{'Retry-After':'4'},json:{code:'rate_limited'}}));
  await question.fill('Say READY'); sent.length = 0;
  await ask.getByRole('button',{name:'Ask offline',exact:true}).click();
  await expect(ask.getByTestId('ask-notice')).toHaveText('Question not submitted. The server is busy. Try again in 4 seconds.');
  await expect(question).toHaveValue('Say READY');
  await expect(ask.getByTestId('ask-id')).toHaveCount(0);
  await expect(ask.getByRole('button',{name:'Cancel request',exact:true})).toHaveCount(0);
  await expect(ask.getByLabel('Recover receipt by request ID')).toHaveValue('');
  // This refusal is about all requests of the page.
  await expect(wait).toHaveText(/^The server is busy\. This page waits [1-4] seconds before it reads again\.$/);
  const mark = sent.length;
  await page.waitForTimeout(2000);
  assert.deepEqual(sent.slice(mark),[]);
  await expect(wait).toHaveCount(0);
  assert.equal(sent.filter(r => r==='POST /v1/ask').length,1);
  await page.unroute('**/v1/ask');
  await ask.getByRole('button',{name:'Ask offline',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  console.log(JSON.stringify({answered:await ask.getByTestId('ask-id').textContent()}));
  await program.dispose(); await context.close();
} finally {await browser.close();}
