// The page of the agents (`panestria serve` with agents), on physical loopback HTTP and PostgreSQL. The agents are a
// stand-in program that speaks the Codex protocol: no Codex, account or model.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const code = () => JSON.parse(execFileSync(f.python,['-m','panestria.cli.main','pair-code','--config',f.config,'--scope','agents'],
  {encoding:'utf8',timeout:15000})).code;
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext({viewport:{width:1280,height:820}}), page = await context.newPage();
  const decisions = []; page.on('request',request => {if(request.url().endsWith('/decision')) decisions.push(request.postDataJSON().allow);});
  const fresh = page.getByRole('textbox',{name:'What would you like done?'}), row = title => page.locator('.row').filter({hasText:title}), title = page.locator('.page h1');
  const allow = page.getByRole('button',{name:'Allow this'}), refuse = page.getByRole('button',{name:"Don't allow",exact:true}), field = page.locator('.talk .bar textarea');
  const pair = async () => {await page.getByLabel('Enter the code that it prints:').fill(code()); await expect(fresh).toBeVisible();};
  await page.goto(f.origin); await expect(page.getByRole('heading',{name:'Open Panestria'})).toBeVisible();
  const box = page.getByLabel('Enter the code that it prints:'); await box.fill('00000000'); await expect(page.getByRole('alert')).toContainText('That code did not work.'); await expect(box).toHaveValue(''); await pair();
  // The first line is the name of the work. The second work goes to the same project without asking for it again.
  await fresh.fill('Fix the login\nof the new page'); await page.getByLabel('Folder of your project').fill('~/ledger'); await fresh.press('Enter');
  await expect(row('Fix the login')).toContainText('ledger: Codex wants to run a command'); await expect(row('Fix the login').locator('code')).toHaveText('rm -rf build\u27e8U+202E\u27e9 # tset ekam'); await expect(page.getByRole('region',{name:'Project ledger'})).toContainText('1 needs you');
  await fresh.fill('Add tests'); await expect(page.getByLabel('Project',{exact:true})).not.toHaveValue(''); await fresh.press('Enter');
  await expect(page.getByRole('heading',{name:'2 things need you'})).toBeVisible();
  // The owner sees the hidden character, what allowing it can cause, and that the reason is only a claim.
  await row('Fix the login').click(); await expect(title).toHaveText('May Codex run this command?'); await expect(page.locator('.part pre')).toHaveText('rm -rf build\u27e8U+202E\u27e9 # tset ekam');
  await expect(page.locator('.part .says')).toHaveText('It is harmless'); await expect(page.getByText('Nobody has checked that this is true.')).toBeVisible(); await expect(page.getByText('Codex may run it more than once')).toBeVisible();
  await expect(allow).toHaveAttribute('aria-disabled','false'); await page.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT}); await allow.click();
  await expect(page.getByText('Login fixed.',{exact:true})).toBeVisible(); await expect(page.locator('.banner')).toContainText('Allowed.');
  await page.getByRole('button',{name:'Next: Add tests'}).click(); await expect(page.locator('.part pre')).toHaveText('make test'); await expect(refuse).toHaveAttribute('aria-disabled','false'); await refuse.click();
  await expect(page.getByText('Tests added.',{exact:true})).toBeVisible(); await expect(page.getByText('You did not allow it.')).toBeVisible(); await page.keyboard.press('Escape'); await expect(page.getByRole('heading',{name:'Nothing needs you'})).toBeVisible();
  assert.deepEqual(decisions,[true,false]); await expect(row('Fix the login')).toContainText('Codex has finished'); await expect(row('Fix the login').locator('q')).toHaveCount(0);
  const unseen = page.locator('.unseen');
  await row('Fix the login').click(); await expect(page.getByText('Codex has finished its turn in')).toBeVisible(); await unseen.locator('summary').click(); await expect(unseen.getByRole('listitem')).toHaveText('notes.md'); await unseen.getByRole('button',{name:'OK'}).click(); await expect(unseen).toHaveCount(0); await page.getByRole('button',{name:'Show it'}).click(); await expect(page.locator('.history pre').filter({hasText:'rm -rf build'})).toBeVisible();
  await page.getByText('About this work').click(); await page.getByRole('button',{name:'Close',exact:true}).click(); await expect(page.getByText('It is closed. Write to go on where it stopped.')).toBeVisible(); await expect(row('Fix the login')).toContainText('Closed');
  // It goes on, and a second message follows while its program still starts. Both reach it, in one turn.
  await field.fill('Go on'); await field.press('Enter'); await expect(page.getByText('Waits for Codex')).toBeVisible(); await field.fill('But keep the old page'); await field.press('Enter');
  await expect(page.getByText('The old page stays.',{exact:true})).toBeVisible({timeout:15000}); await expect(page.locator('.yours').filter({hasText:'But keep the old page'})).toHaveCount(1); await expect(page.getByText('Not delivered')).toHaveCount(0); await page.keyboard.press('Escape');
  // After a reload the page may still read, but it cannot act before it has a new code.
  await page.reload(); await expect(page.getByText('You can look, but not answer or start anything.')).toBeVisible(); await expect(row('Add tests').locator('q')).toHaveText('Tests added.'); await row('Add tests').click(); await expect(page.getByText('Tests added.',{exact:true})).toBeVisible();
  await field.fill('More'); await expect(page.getByRole('button',{name:'Send'})).toBeDisabled(); await field.fill(''); await page.keyboard.press('Escape'); await pair();
  // Everything else is in a page of its own, as it was.
  const other = context.waitForEvent('page'); await page.getByRole('button',{name:'Settings'}).click(); await page.getByRole('link',{name:'Open in a new tab'}).click(); const older = await other;
  await expect(older.getByRole('region',{name:'Ask',exact:true}).or(older.getByRole('region',{name:'Ask session',exact:true})).first()).toBeVisible(); await older.close();
  await page.getByRole('button',{name:'Log out'}).click(); await expect(page.getByText('You are logged out.')).toBeVisible(); await expect(page.getByText('Tests added.')).toHaveCount(0);
  await page.reload(); await expect(page.getByRole('heading',{name:'Open Panestria'})).toBeVisible();
  console.log(JSON.stringify({allowed:decisions.filter(Boolean).length,refused:decisions.filter(value=>!value).length}));
} finally {await browser.close();}
