// The page of the agents on the owner's phone, against the real server of the phone. The other cases are in agents-page.mjs.
// A small window with touch is not a real phone, and the certificate is one of the test.
import {chromium,expect} from '@playwright/test';
import {readFileSync} from 'node:fs';
import {createInterface} from 'node:readline';
import assert from 'node:assert/strict';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8')), lines = createInterface({input:process.stdin})[Symbol.asyncIterator]();
const step = async name => {console.log(name); const {done,value} = await lines.next(); assert(!done); return value;};
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true,ignoreHTTPSErrors:true}), page = await context.newPage(), errors = [], sent = [];
  page.on('pageerror',error=>errors.push(error.message)); page.on('request',request=>{if(request.method()!=='GET') sent.push(new URL(request.url()).pathname);});
  const row = page.locator('.row').filter({hasText:f.title}), hidden = async () => {const text = await page.content(); for(const words of [f.title,f.command,f.folder]) assert(!text.includes(words),words);};
  // The owner runs what the page says, and pastes everything that the terminal prints.
  await page.goto(f.origin); const printed = await step(`RUN ${(await page.locator('.command code').innerText()).replace(/\s+/g,' ')}`); const code = page.getByLabel('Enter the code that it prints');
  // A wrong code first: only here is it certain which word the server has for that.
  await code.fill('0'.repeat(32)); await expect(page.getByRole('alert')).toContainText('That code did not work.'); await expect(page.getByRole('button',{name:'Try again'})).toHaveCount(0); await code.fill(printed);
  await expect(page.getByRole('heading',{name:'1 thing needs you'})).toBeVisible(); await expect(row).toContainText('Codex wants to run a command'); await expect(row.locator('code')).toHaveText(f.command);
  await row.click(); await expect(page.getByRole('heading',{name:'May Codex run this command?'})).toBeVisible(); await expect(page.locator('.part pre')).toHaveText(f.command);
  await expect(page.getByText('This phone only shows the work.')).toBeVisible(); assert.deepEqual(await page.getByRole('button').allInnerTexts(),['‹ All work']); await expect(page.getByRole('textbox')).toHaveCount(0);
  await step('ANSWER');  // The laptop answers. The phone sees that without a reload.
  await expect(page.locator('.talk h1')).toHaveText(f.title); await expect(page.getByText('You allowed it.')).toBeVisible();
  // Whatever this page would do, the server refuses it.
  assert.deepEqual(sent,['/v1/session/pair','/v1/session/pair']);
  for(const path of [`/v1/agents/threads/${f.thread}/orders`,`/v1/agents/threads/${f.thread}/run`,'/v1/agents/threads','/v1/session/agents/pair'])
    assert.deepEqual(await page.evaluate(async path=>{const reply = await fetch(path,{method:'POST',body:'{}'}); return [reply.status,(await reply.json()).code];},path),[403,'phone_read_only']);
  await page.goBack(); await expect(row).toBeVisible(); assert.equal(page.url(),f.origin+'/');
  await page.reload(); await expect(row).toBeVisible();  // Its cookie lasts for its hour.
  await page.getByRole('button',{name:'Settings'}).click(); const [devices,revoke] = await page.locator('.settings code').allInnerTexts(); await page.locator('button.back').click(); await expect(row).toBeVisible();
  await page.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT});
  await step('STOP'); await expect(page.getByRole('heading',{name:'Your computer does not answer'})).toBeVisible({timeout:40000}); await hidden();
  await step('START'); await expect(row).toBeVisible({timeout:30000});
  await page.goto(f.origin+'/#more'); await page.reload(); await expect(page.locator('header')).toContainText('PRIVATE PHONE OBSERVER'); await expect(page.getByTestId('project-freshness')).toContainText('Confirmed');
  await page.goto(f.origin); await expect(row).toBeVisible();
  const device = await step(`RUN ${devices}`); await step(`RUN ${revoke.replace('SESSION_ID',JSON.parse(device).devices[0].session_id)}`); await expect(page.getByRole('heading',{name:'Open Panestria'})).toBeVisible({timeout:20000}); await hidden();
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0); assert.equal(context.serviceWorkers().length,0); assert.deepEqual(errors,[]);
  console.log('PASS');
} finally {await browser.close();}
