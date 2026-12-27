// The owner app (`panestria serve`) on physical loopback HTTP and PostgreSQL, with
// production assets. Only the model, hardware and Build run service are Python
// fixtures. Each pairing code comes from `panestria pair-code`, as in the terminal.
// Response bodies the page has already consumed are never read back through the
// DevTools protocol: Chromium does not always keep them. Session lifetimes and
// revocations are checked in the database by the Python test instead.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const name = {activity:'Activity', ask:'Ask', build:'Build'};
function code(scope) {
  const issued = JSON.parse(execFileSync(f.python,['-m','panestria.cli.main','pair-code','--config',f.config,'--scope',scope],
    {encoding:'utf8',timeout:15000}));
  assert.equal(issued.scope,scope);
  return issued.code;
}
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  const csrf = {};
  page.on('request',request => {
    if (request.method()==='POST') (csrf[new URL(request.url()).pathname] ??= []).push(request.headers()['x-panestria-csrf'] ?? null);
  });
  // Requests and responses in arrival order, so a check can follow the activity
  // read that the page issues after an action's response (not an earlier poll).
  const events = [];
  page.on('request',request => events.push({type:'request', path:new URL(request.url()).pathname, request}));
  page.on('response',response => events.push({type:'response', path:new URL(response.url()).pathname, status:response.status(), request:response.request()}));
  async function readAfter(action, path) {
    const mark = events.length;
    await action();
    let read;
    await expect.poll(() => {
      const tail = events.slice(mark), at = tail.findIndex(e => e.type==='response' && e.path===path);
      read = at < 0 ? undefined : tail.slice(at+1).find(e => e.type==='request' && e.path==='/v1/activity');
      return Boolean(read);
    }).toBe(true);
    const answer = await read.request.response();
    if (answer) return String(answer.status());
    // The page also reads the open goal. If that one is refused first, the page gives the activity read up.
    assert.equal(read.request.failure()?.errorText,'net::ERR_ABORTED');
    const refusal = events.slice(mark).find(e => e.type==='response' && e.status===401);
    return `given up after ${refusal?.status}`;
  }
  const row = scope => page.getByRole('region',{name:`${name[scope]} session`,exact:true});
  const state = scope => row(scope).getByTestId(`session-${scope}`);
  const notice = scope => row(scope).getByTestId(`session-${scope}-notice`);
  async function pair(scope, value) {
    const reply = page.waitForResponse(r => new URL(r.url()).pathname===`/v1/session/${scope}/pair`);
    await row(scope).getByRole('textbox').fill(value);
    await row(scope).getByRole('button',{name:`Pair ${name[scope]}`,exact:true}).click();
    return reply;
  }
  const activity = page.getByRole('region',{name:'Project activity'});
  const ask = page.getByRole('region',{name:'Ask',exact:true});
  const intake = page.getByRole('region',{name:'Build plan intake'});
  async function inspectPlan() {
    await intake.getByLabel('Recover staged plan by plan ID').fill(f.plan);
    await intake.getByRole('button',{name:'Inspect staged plan',exact:true}).click();
  }

  await page.goto(f.origin);
  if (f.mismatch) {
    // The page leaves out a scope the server mounts: the authenticated
    // capabilities disagree with the page, so nothing is shown.
    await expect(page.getByText(/^PANESTRIA · ASK/)).toBeVisible();
    await expect(row(f.mismatch)).toHaveCount(0);
    assert.ok((await pair('ask',code('ask'))).ok());
    await expect(page.getByText('This page and the server disagree on session scopes. Nothing new is shown; reload the page.',{exact:true})).toBeVisible();
    await expect(activity).toHaveCount(0);
    await expect(ask).toHaveCount(0);
    console.log(JSON.stringify({mismatch:f.mismatch}));
    await browser.close();
    process.exit(0);
  }
  await expect(page.getByText('PANESTRIA · ASK AND BUILD',{exact:true})).toBeVisible();
  for (const scope of ['activity','ask','build']) await expect(state(scope)).toHaveText('Not paired in this tab.');
  await expect(page.getByText('Each part of this page opens with a code from your terminal. A code works once.',{exact:true})).toBeVisible();
  // The command is the most important text of the first look. Browsers show some fonts smaller than asked.
  assert.ok(await row('ask').locator('code').evaluate(code=>parseFloat(getComputedStyle(code).fontSize))>13);
  await expect(activity).toHaveCount(0);

  // An Ask session reaches Ask and activity.
  assert.ok((await pair('ask',code('ask'))).ok());
  await expect(state('ask')).toContainText('Paired in this tab until');
  await expect(activity).toBeVisible();
  await ask.getByLabel('Question',{exact:true}).fill('Say READY');
  await ask.getByRole('button',{name:'Ask',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  await expect(ask.getByTestId('ask-answer')).toHaveText('READY');
  const asked = await ask.getByTestId('ask-id').textContent();

  // A Build route refuses the Ask session. Only Build is marked unpaired; Ask stays.
  await inspectPlan();
  await expect(notice('build')).toHaveText(/^Build session required\./);
  await expect(state('ask')).toContainText('Paired in this tab until');
  await expect(ask.getByTestId('ask-answer')).toHaveText('READY');

  // A Build code from the CLI pairs Build. (The five pairings in this journey are
  // the whole per-minute pairing budget, shared by every scope.)
  assert.ok((await pair('build',code('build'))).ok());
  await expect(state('build')).toContainText('Paired in this tab until');
  await inspectPlan();
  await expect(intake.getByTestId('build-intake-notice')).toHaveText('Plan unavailable or unconfirmed in this project. No action was sent.');
  await expect(notice('build')).toHaveText('Build paired in this tab.');
  // With Ask and Build both paired, Ask still sends Ask's own CSRF token.
  await ask.getByLabel('Question',{exact:true}).fill('Say READY again');
  await ask.getByRole('button',{name:'Ask',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  await page.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT,fullPage:true});

  // Logging out of Build ends Build only, with Build's own CSRF token.
  assert.equal(await readAfter(()=>row('build').getByRole('button',{name:'Log out of Build',exact:true}).click(),'/v1/session/build/logout'),'200');
  await expect(notice('build')).toHaveText('Build session revoked.');
  await expect(state('build')).toHaveText('Not paired in this tab.');
  await expect(state('ask')).toContainText('Paired in this tab until');
  const [askToken, askAgain] = csrf['/v1/ask'], [buildToken] = csrf['/v1/session/build/logout'];
  assert.ok(askToken && buildToken && askToken!==buildToken && askAgain===askToken);
  await inspectPlan();
  await expect(notice('build')).toHaveText(/^Build session required\./);
  await expect(state('ask')).toContainText('Paired in this tab until');

  // The browser drops the Build cookie when its hour is up. The next Build read
  // is refused: this tab's Build session ends there, and Ask still reads activity.
  assert.ok((await pair('build',code('build'))).ok());
  await context.clearCookies({name:/^panestria_owner_build_/});
  assert.equal(await readAfter(inspectPlan,`/v1/mission/build/plans/${f.plan}`),'200');
  await expect(notice('build')).toHaveText(/^Build session required\./);
  await expect(state('build')).toHaveText('Not paired in this tab.');
  await expect(state('ask')).toContainText('Paired in this tab until');

  // A server that does not answer is not a page that nobody has opened yet.
  await page.route('**/v1/activity?*',route=>route.abort());
  await page.reload();
  await expect(page.getByText('Project unconfirmed. Pair or retry when the server is available.',{exact:true})).toBeVisible();
  await page.unroute('**/v1/activity?*');

  // CSRF tokens are memory-only: after a reload nothing is paired in this tab,
  // while the surviving Ask cookie still reads activity and Ask receipts.
  await page.reload();
  for (const scope of ['activity','ask','build']) await expect(state(scope)).toHaveText('Not paired in this tab.');
  await expect(activity).toBeVisible();
  await expect(ask).toContainText('To ask a question, first enter a pairing code above.');
  await ask.getByText('Technical details',{exact:true}).click();
  await ask.getByLabel('Look up a request by its ID').fill(asked);
  await ask.getByRole('button',{name:'Look up',exact:true}).click();
  await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  await expect(page.getByRole('button',{name:/^Log out/})).toHaveCount(0);

  // An activity session logs out alone; the Ask cookie still reads activity.
  // A read that is still open at that moment used the Activity cookie, so the server refuses it. That must not
  // end the other sessions in this tab. Both answers come from the server; only their order is fixed here.
  const held = [], refused = [];
  const activityCookie = async () => (await context.cookies(f.origin)).find(c=>c.name.startsWith('panestria_owner_activity_'));
  const openRead = async route => {
    const cookie = await activityCookie();
    if (cookie) held.push({route,cookie:`${cookie.name}=${cookie.value}`}); else await route.continue();
  };
  const revoke = async route => {
    const reply = await route.fetch({maxRetries:2});
    for (const read of held) {
      const refusal = await read.route.fetch({maxRetries:2,headers:{...read.route.request().headers(),cookie:read.cookie}});
      refused.push(refusal.status());
      await read.route.fulfill({response:refusal}).catch(()=>{});  // The page may have given this read up.
    }
    await page.waitForTimeout(500);
    await route.fulfill({response:reply});
  };
  // The list of activity, the pending reviews and the open goal's evidence: every session may read these.
  const shared = ['**/v1/activity?*','**/v1/activity/reviews?*','**/v1/activity/goals/*/build-progress'];
  for (const path of shared) await page.route(path,openRead);
  await page.route('**/v1/session/activity/logout',revoke);
  assert.ok((await pair('activity',code('activity'))).ok());
  await expect.poll(()=>held.length).toBeGreaterThan(1);
  // An open goal's event stream also used the Activity cookie. The server ends it by itself soon after the logout.
  const timeline = page.getByRole('region',{name:'Goal timeline'});
  await activity.getByRole('button',{name:/^Open goal /}).first().click();
  await expect(timeline).toContainText('Canonical snapshot confirmed.');
  await page.getByRole('button',{name:'Inspect Build evidence',exact:true}).click();
  await expect.poll(()=>held.filter(({route})=>route.request().url().endsWith('/build-progress')).length).toBe(1);
  assert.equal(await readAfter(()=>row('activity').getByRole('button',{name:'Log out of Activity',exact:true}).click(),'/v1/session/activity/logout'),'200');
  assert.ok(refused.length>0 && refused.every(status=>status===401),String(refused));
  for (const path of shared) await page.unroute(path,openRead);
  await page.unroute('**/v1/session/activity/logout',revoke);
  await expect(notice('activity')).toHaveText('Activity session revoked.');
  await page.waitForTimeout(1500);  // The server checks an open stream's session about every 0.1 seconds.
  await expect(timeline).toContainText('Canonical snapshot confirmed.');
  await expect(activity).toBeVisible();

  // With the last session logged out, the dashboard shows nothing until paired again.
  assert.ok((await pair('ask',code('ask'))).ok());
  assert.match(await readAfter(()=>row('ask').getByRole('button',{name:'Log out of Ask',exact:true}).click(),'/v1/session/ask/logout'),/^(given up after )?401$/);
  await expect(activity).toHaveCount(0);
  await expect(ask).toHaveCount(0);
  await expect(page.getByText('Your session has ended. Each part of this page opens with a code from your terminal. A code works once.',{exact:true})).toBeVisible();
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  console.log(JSON.stringify({asked}));
  await context.close();
} finally {await browser.close();}
