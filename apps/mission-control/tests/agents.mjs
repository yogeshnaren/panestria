// The home screen of all agent threads (`panestria serve` with agents), on physical loopback HTTP and PostgreSQL. The
// agents are a stand-in program that speaks the Codex protocol: no Codex, account or model.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const code = () => JSON.parse(execFileSync(f.python,['-m','panestria.cli.main','pair-code','--config',f.config,'--scope','agents'],
  {encoding:'utf8',timeout:15000})).code;
const browser = await chromium.launch({headless:true});
try {
  const page = await (await browser.newContext({viewport:{width:1100,height:1400}})).newPage();
  const decisions = [];
  page.on('request',request => {if(request.url().endsWith('/decision')) decisions.push(request.postDataJSON().allow);});
  const session = page.getByRole('region',{name:'Agents session',exact:true}), agents = page.getByRole('region',{name:'Agents',exact:true});
  const thread = agents.getByRole('region',{name:'Open thread'}), waiting = agents.getByRole('region',{name:'Needs you'});
  const row = title => agents.locator('[data-thread]').filter({hasText:title}), back = () => thread.getByRole('button',{name:'All threads'}).click();
  const more = page.locator('summary').getByText('More',{exact:true});
  async function pair() {
    await session.getByRole('textbox').fill(code());
    await session.getByRole('button',{name:'Pair Agents'}).click();
    await expect(agents.getByText(/of 6 agents running/)).toBeVisible();
  }
  await page.goto(f.origin);
  await expect(page.getByRole('heading',{name:'Panestria',exact:true})).toBeVisible();
  await pair();
  // The page is only about the agents. Everything else is behind one word.
  await expect(session).toHaveCount(0);
  await expect(page.getByRole('region',{name:'Ask',exact:true})).toHaveCount(0);
  await more.click();
  await expect(page.getByRole('region',{name:'Ask',exact:true})).toBeVisible();
  await more.click();
  // What is written in the one field begins the thread, and its first line is the name.
  async function begin(title, message) {
    await expect(agents.getByRole('textbox')).toHaveCount(1);
    await agents.getByRole('textbox',{name:'What should an agent do?'}).fill(message);
    await page.keyboard.press('Enter');
    await expect(thread.getByRole('heading',{name:title,exact:true})).toBeVisible();
    await expect(thread.getByRole('textbox')).toHaveValue('');
    await expect(thread.getByText(message,{exact:true}).last()).toBeVisible();
  }
  await begin('Fix the login','Fix the login\nof the new page'); await back();
  await begin('Add tests','Add tests'); await back();
  const first = waiting.getByRole('article',{name:'Request of Fix the login'}), second = waiting.getByRole('article',{name:'Request of Add tests'});
  await expect(first).toBeVisible(); await expect(second).toBeVisible();
  // The owner sees the hidden character, what allowing it can cause, and that the reason is only a claim.
  await expect(first.locator('pre')).toHaveText('rm -rf build\u27e8U+202E\u27e9 # tset ekam');
  await expect(first.getByText("the agent may run it more than once, and outside the agent's own sandbox")).toBeVisible();
  await expect(first.getByText('The agent says why. Nobody has checked it: It is harmless')).toBeVisible();
  await expect(row('Fix the login')).toContainText('Needs your answer');
  await expect(row('Add tests')).toContainText('Needs your answer');
  await expect(first.getByRole('button',{name:'Allow this once'})).toBeEnabled();
  await page.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT,fullPage:true});
  await first.getByRole('button',{name:'Allow this once'}).click();
  await expect(first).toHaveCount(0);
  // The other request has moved up, to where the pointer is. A second click there must not answer it.
  await expect(second.getByRole('button',{name:'Allow this once'})).toBeDisabled();
  await second.getByRole('button',{name:'Refuse'}).click();
  await expect(second).toHaveCount(0);
  assert.deepEqual(decisions,[true,false]);

  await row('Add tests').getByRole('button').click();
  await expect(thread.getByText('Tests added.',{exact:true})).toBeVisible();
  await expect(thread.getByText('Asked for your permission. You refused it.')).toBeVisible();
  await back(); await row('Fix the login').getByRole('button').click();
  await expect(thread.getByText('Login fixed.',{exact:true})).toBeVisible();
  await thread.getByRole('button',{name:'Show what it asked'}).click();
  await expect(thread.locator('pre').filter({hasText:'rm -rf build\u27e8U+202E\u27e9'})).toBeVisible();
  await expect(thread.getByRole('status').first()).toHaveText('Codex · Ready for your message');
  await thread.getByRole('button',{name:'End the program'}).click();
  await expect(thread.getByRole('button',{name:'Start and send'})).toBeVisible();
  await back(); await expect(row('Fix the login')).toContainText('Ended');

  // After a reload the page may still read, but it cannot act before it is paired again.
  await page.reload();
  await expect(agents.getByText('You can look, but not act: enter a code above first.')).toBeVisible();
  await row('Add tests').getByRole('button').click();
  await expect(thread.getByText('Tests added.',{exact:true})).toBeVisible();
  await thread.getByRole('textbox').fill('More');
  await expect(thread.getByRole('button',{name:'Send'})).toBeDisabled();
  await pair();
  await more.click(); await session.getByRole('button',{name:'Log out of Agents'}).click();
  await expect(agents).toHaveCount(0);  // It was the only session of this browser.
  await expect(page.getByText('Tests added.')).toHaveCount(0);
  console.log(JSON.stringify({allowed:decisions.filter(Boolean).length,refused:decisions.filter(value=>!value).length}));
} finally {await browser.close();}
