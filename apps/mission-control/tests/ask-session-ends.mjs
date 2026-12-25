// The owner app: the Ask session ends in another tab while the model writes an answer. Build stays paired, so the page
// stays open. Real loopback HTTP and PostgreSQL with production assets; only the model and the hardware are fixtures.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  async function pair(scope, name) {
    const {code} = JSON.parse(execFileSync(f.python,['-m','panestria.cli.main','pair-code','--config',f.config,'--scope',scope],
      {encoding:'utf8',timeout:15000}));
    const row = page.getByRole('region',{name:`${name} session`,exact:true});
    await row.getByRole('textbox').fill(code);
    await row.getByRole('button',{name:`Pair ${name}`,exact:true}).click();
    await expect(row.getByTestId(`session-${scope}`)).toContainText('Paired in this tab until');
  }
  let csrf;
  page.on('request',request => {if(new URL(request.url()).pathname==='/v1/ask') csrf = request.headers()['x-panestria-csrf'];});
  await page.goto(f.origin);
  await pair('build','Build');
  await pair('ask','Ask');
  const ask = page.getByRole('region',{name:'Offline Ask'});
  const submit = async question => {
    await ask.getByLabel('Question',{exact:true}).fill(question);
    await ask.getByRole('button',{name:'Ask offline',exact:true}).click();
    await expect(ask.getByTestId('ask-id')).toHaveText(/[0-9a-f-]{36}/);
    return ask.getByTestId('ask-id').textContent();
  };
  const ended = await submit('What is this?');
  await expect(ask.getByTestId('ask-partial')).toContainText('The first part');
  const left = await context.request.post(`${f.origin}/v1/session/ask/logout`,
    {data:{},headers:{Origin:f.origin,'X-Panestria-CSRF':csrf}});
  assert.equal(left.status(),200);
  await expect(page.getByTestId('session-ask')).toHaveText('Not paired in this tab.');
  await expect(page.getByTestId('session-build')).toContainText('Paired in this tab until');
  await expect(ask.getByTestId('ask-partial')).toHaveCount(0);
  await expect(ask).not.toContainText('The first part');

  // The form is not blocked by the question that the server has ended.
  await pair('ask','Ask');
  await ask.getByRole('button',{name:'New question',exact:true}).click();
  const answered = await submit('Say READY');
  await expect(ask.getByTestId('ask-answer')).toContainText('READY');
  console.log(JSON.stringify({ended,answered}));
  await context.close();
} finally {await browser.close();}
