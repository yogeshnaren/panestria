// Actual Chromium + physical Python HTTP server + PostgreSQL, no mocked routes.
import { chromium, expect } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import assert from 'node:assert/strict';
const config = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const input = createInterface({input:process.stdin})[Symbol.asyncIterator]();
async function step(name) {console.log(name); const next = await input.next(); assert(!next.done); return JSON.parse(next.value);}
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext();
  await context.addCookies([{name:'panestria_session',value:'legacy-owner-cookie-sentinel',url:config.origin}]);
  const page = await context.newPage(); const errors=[]; page.on('pageerror',e=>errors.push(e.message));
  const requests=[]; page.on('request',r=>requests.push(r.url()));
  await page.goto(config.origin);
  await expect(page.getByRole('heading',{name:'Mission Control',exact:true})).toBeVisible();
  await page.getByLabel('One-use pairing code from your terminal').fill(config.code);
  await page.getByLabel('One-use pairing code from your terminal').press('Enter');
  await page.getByRole('button',{name:`Open goal ${config.goal.slice(0,8)}`,exact:true}).click();
  await expect(page.getByTestId('goal-state')).toHaveText('ACTIVE');
  await expect(page.locator('[data-event-id]')).toHaveCount(55);
  await expect(page.getByTestId('cursor')).toHaveText('9007199254741047');
  const cookies = await context.cookies();
  assert(cookies.some(c=>c.name==='panestria_session' && c.value==='legacy-owner-cookie-sentinel'));
  const session = cookies.find(c=>c.name.startsWith('panestria_mission_'));
  assert(session?.httpOnly && session.sameSite==='Strict');
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert(!await page.evaluate(()=>document.cookie.includes('panestria_mission_')));
  await context.setOffline(true);
  await expect(page.getByRole('region',{name:'Goal timeline'})).toContainText('STALE / UNCONFIRMED',{timeout:25000});
  await step('OFFLINE');
  await context.setOffline(false);
  await expect(page.locator('[data-event-id]')).toHaveCount(57,{timeout:25000});
  await expect(page.getByTestId('goal-state')).toHaveText('ACTIVE');
  await expect(page.getByRole('region',{name:'Goal timeline'})).toContainText('RECONCILING');
  const ids = await page.locator('[data-event-id]').evaluateAll(nodes=>nodes.map(n=>n.dataset.eventId));
  assert.equal(new Set(ids).size,57);
  assert(!await page.content().then(s=>s.includes('PRIVATE_MISSION_SENTINEL')));
  assert.equal(await page.locator('img').count(),0);
  assert.equal(await page.evaluate(()=>window.missionXss),undefined);
  await expect(page.getByText("<img src=x onerror='window.missionXss=1'>",{exact:false})).toBeVisible();
  await page.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT,fullPage:true});
  await step('RETIRE');
  await expect(page.locator('[data-event-id]')).toHaveCount(0,{timeout:25000});
  await expect(page.getByTestId('goal-state')).toHaveText('ACTIVE');
  // Another tab with a clock of its own, so that a minute of waiting takes no minute.
  const quiet = await context.newPage(); const reads = [];
  quiet.on('request',r=>{const path=new URL(r.url()).pathname; if(path.startsWith('/v1/')) reads.push(path);});
  const list = r => r.url().includes('/v1/activity?');
  const show = state => quiet.evaluate(value=>{Object.defineProperty(document,'visibilityState',{configurable:true,get:()=>value});
    document.dispatchEvent(new Event('visibilitychange'));},state);
  const freshness = quiet.getByTestId('project-freshness');
  await quiet.clock.install(); await quiet.goto(config.origin);
  await quiet.getByRole('button',{name:`Open goal ${config.goal.slice(0,8)}`,exact:true}).click();
  await expect(quiet.getByTestId('goal-state')).toHaveText('ACTIVE');
  await quiet.clock.runFor(2500);
  let next = quiet.waitForRequest(list,{timeout:5000});  // An event of the open goal: no wait for the next turn.
  await step('CHANGE'); await next;
  next = quiet.waitForRequest(list,{timeout:5000});
  await quiet.clock.runFor(10500); await next;
  await expect(freshness).toContainText('Confirmed');
  await show('hidden'); await quiet.clock.runFor(10500); await quiet.waitForTimeout(500);  // What was open ends.
  reads.length = 0;
  await quiet.clock.runFor(60000); await quiet.waitForTimeout(500);
  assert.deepEqual(reads,[]);
  await expect(freshness).toContainText('STALE / UNCONFIRMED');
  next = quiet.waitForRequest(list,{timeout:5000});
  await show('visible'); await next;
  await expect(freshness).toContainText('Confirmed');
  await expect(quiet.getByTestId('goal-state')).toHaveText('ACTIVE');
  await quiet.close();
  await step('REVOKE');
  await expect(page.getByRole('region',{name:'Project activity'})).toHaveCount(0,{timeout:25000});
  await expect(page.getByRole('region',{name:'Goal timeline'})).toHaveCount(0);
  const paired = await step('REPAIR');
  await page.getByLabel('One-use pairing code from your terminal').fill(paired.code);
  // The page's own reads of the activity and of the reviews, still open at the logout, are refused just after the
  // logout is shown. That must not replace the logout's notice. All answers come from the server; only their
  // order is fixed here. The first logout gets no confirmation, and the page has to keep saying so.
  await page.evaluate(()=>{
    const send=window.fetch, signals={}, when={};
    for(const name of ['revoked','refused','shown']) when[name]=new Promise(resolve=>{signals[name]=resolve;});
    new MutationObserver(()=>{if(document.body.textContent.includes('Session revoked.')) signals.shown();})
      .observe(document.body,{subtree:true,childList:true,characterData:true});
    let reads=0, reviews=0, logouts=0; window.lateReads=[];
    window.fetch=async(path,options)=>{
      if((String(path).startsWith('/v1/activity?') && ++reads===2) ||  // The first one belongs to the pairing.
         (String(path).startsWith('/v1/activity/reviews?') && ++reviews===1)){
        await when.revoked;
        const refusal=await send(path,{...options,signal:undefined});
        if(window.lateReads.push(refusal.status)===2) signals.refused();
        await when.shown; return refusal;
      }
      if(path==='/v1/session/logout' && ++logouts===1) return new Response('{}',{status:503});
      const response=await send(path,options);
      if(path==='/v1/session/logout'){signals.revoked(); await when.refused;}
      return response;
    };
  });
  await page.getByRole('button',{name:'Pair',exact:true}).click();
  await expect(page.getByRole('region',{name:'Project activity'})).toBeVisible();
  await page.getByRole('button',{name:'Log out',exact:true}).click();
  const unsure = page.getByText('Logout unconfirmed. Server session may still be active; retry.',{exact:true});
  await expect(unsure).toBeVisible();
  await page.waitForTimeout(1000);
  await expect(unsure).toBeVisible();
  await page.getByRole('button',{name:'Log out',exact:true}).click();
  await expect(page.getByRole('region',{name:'Project activity'})).toHaveCount(0);
  assert.deepEqual(await page.evaluate(()=>window.lateReads),[401,401]);
  await page.waitForTimeout(500);
  await expect(page.getByText('Session revoked.',{exact:true})).toBeVisible();
  assert((await context.cookies()).some(c=>c.name==='panestria_session' && c.value==='legacy-owner-cookie-sentinel'));
  assert(!(await context.cookies()).some(c=>c.name.startsWith('panestria_mission_')));
  assert.equal((await context.request.get(config.origin+'/v1/activity')).status(),401);
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert(!requests.some(url=>/[?&](token|csrf|session|code)=/.test(url)));
  assert(!await page.content().then(s=>s.includes('PRIVATE_MISSION_SENTINEL')));
  assert.deepEqual(errors,[]);
  console.log('PASS');
} finally {await browser.close();}
