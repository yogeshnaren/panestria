// The Memory view of the owner app on physical loopback HTTP and PostgreSQL, with production assets, at the width of
// a phone. Only the model and the hardware are Python fixtures. Every change is made with the keyboard.
import {readFileSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {chromium, expect} from '@playwright/test';
const f = JSON.parse(readFileSync(process.env.PANESTRIA_BROWSER_FIXTURE,'utf8'));
const cli = (...words) => execFileSync(f.python,['-m','panestria.cli.main',...words,'--config',f.config],{encoding:'utf8',timeout:15000});
const browser = await chromium.launch({headless:true});
try {
  const context = await browser.newContext({viewport:{width:375,height:812}});
  const page = await context.newPage();
  const addresses = [];
  page.on('request',request => addresses.push(request.url()));
  const memory = page.getByRole('region',{name:'Memory',exact:true}), ask = page.getByRole('region',{name:'Offline Ask'});
  const notice = memory.getByTestId('memory-notice'), rows = memory.getByRole('listitem');
  const row = text => rows.filter({hasText:text});
  const all = memory.getByRole('button',{name:'Show all memories',exact:true});
  // Presses a button as somebody without a mouse does.
  async function press(button) {await button.focus();await page.keyboard.press('Enter');}
  async function pair(scope) {
    const {code} = JSON.parse(cli('pair-code','--scope',scope));
    const name = scope==='ask' ? 'Ask' : 'Activity', session = page.getByRole('region',{name:`${name} session`,exact:true});
    await session.getByRole('textbox').fill(code);
    await session.getByRole('button',{name:`Pair ${name}`,exact:true}).click();
    await expect(session.getByTestId(`session-${scope}`)).toContainText('Paired in this tab until');
    return session;
  }
  async function question(text) {
    await ask.getByLabel('Question',{exact:true}).fill(text);
    await press(ask.getByRole('button',{name:'Ask offline',exact:true}));
    await expect(ask.getByTestId('ask-state')).toHaveText('COMPLETED');
  }
  const another = () => ask.getByRole('button',{name:'New question',exact:true}).click();

  await page.goto(f.origin);
  if (f.journey==='sessions') {
    // An activity session shows the project, but neither the memories nor a way to change them.
    const activity = await pair('activity');
    await expect(notice).toHaveText('Your memories are not shown yet.');
    await expect(memory).toContainText('Pair again to save or change memories.');
    await memory.getByLabel('New memory').fill('Not allowed.');
    await expect(memory.getByRole('button',{name:'Save memory',exact:true})).toBeDisabled();
    await press(all);
    await expect(notice).toHaveText('The session for Ask is needed to use memories.');
    await expect(page.getByTestId('session-ask-notice')).toHaveText(/^Ask session required\./);
    await expect(rows).toHaveCount(0);
    await expect(activity.getByTestId('session-activity')).toContainText('Paired in this tab until');
    // An Ask session shows them at once.
    let session = await pair('ask');
    await expect(row('Old fact 11.')).toBeVisible();
    // A lost answer: the memory was saved. The page says that it does not know, keeps the text and repeats nothing.
    let sent = 0;
    const lose = async route => {
      if (route.request().method()!=='POST') return route.fallback();
      sent++;await route.fetch();await route.abort();
    };
    await page.route('**/v2/memory',lose);
    await memory.getByLabel('New memory').fill('My train leaves at eight.');
    await press(memory.getByRole('button',{name:'Save memory',exact:true}));
    await expect(notice).toHaveText(/^UNCONFIRMED\./);
    await expect(memory.getByLabel('New memory')).toHaveValue('My train leaves at eight.');
    await page.unroute('**/v2/memory',lose);
    await press(all);
    await expect(row('My train leaves at eight.')).toHaveCount(1);
    assert.equal(sent,1);
    // After a reload the page may still read with its cookie. A change needs a new pairing.
    await page.reload();
    await expect(notice).toHaveText('Your memories are not shown yet.');
    await expect(rows).toHaveCount(0);
    await press(all);
    await expect(row('My train leaves at eight.').getByRole('button',{name:/^Forget memory/})).toBeDisabled();
    // A logout takes the private text off the page, also what is not saved yet.
    session = await pair('ask');
    await expect(row('My train leaves at eight.').getByRole('button',{name:/^Forget memory/})).toBeEnabled();
    await memory.getByLabel('New memory').fill('A half-written thought');
    await session.getByRole('button',{name:'Log out of Ask',exact:true}).click();
    await expect(page.getByTestId('session-ask-notice')).toHaveText('Ask session revoked.');
    await expect(rows).toHaveCount(0);
    await expect(memory.getByLabel('New memory')).toHaveValue('');
    assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
    console.log(JSON.stringify({}));
  } else {
    await pair('ask');
    // Eleven memories exist. A page has ten, the newest first.
    await expect(rows).toHaveCount(10);
    await expect(rows.first()).toContainText('Old fact 11.');
    await press(memory.getByRole('button',{name:'Older memories',exact:true}));
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText('Old fact 1.');
    await expect(memory.getByRole('heading',{name:'Your memories',exact:true})).toBeFocused();
    await press(memory.getByRole('button',{name:'Newest memories',exact:true}));
    await expect(rows).toHaveCount(10);

    // Save with the keyboard only. The new memory is first, and the cursor is back in the field.
    await memory.getByLabel('New memory').focus();
    await page.keyboard.type('I drink tea, not coffee.');
    await page.keyboard.press('Tab');await expect(memory.getByLabel(/^Pin:/)).toBeFocused();
    await page.keyboard.press('Tab');await page.keyboard.press('Enter');
    await expect(notice).toHaveText('Saved. 10 shown, the newest text first.');
    await expect(rows.first()).toContainText('I drink tea, not coffee.');
    await expect(memory.getByLabel('New memory')).toBeFocused();
    await expect(memory.getByLabel('New memory')).toHaveValue('');

    // The answer names the memory that it used, and opens it.
    await question('Do I drink coffee?');
    await press(ask.getByRole('button',{name:'Open memory 1',exact:true}));
    await expect(memory.getByRole('heading',{name:'One memory',exact:true})).toBeFocused();
    await expect(notice).toHaveText('The answer used this text.');
    await expect(rows).toHaveCount(1);
    const item = await rows.first().getAttribute('data-item');

    // Correct it. The field has the old text and the cursor.
    await press(rows.getByRole('button',{name:'Correct memory 1',exact:true}));
    const correction = memory.getByLabel('New text of memory 1');
    await expect(correction).toBeFocused();
    await expect(correction).toHaveValue('I drink tea, not coffee.');
    const markup = 'I drink coffee. <img src=x onerror="window.memoryInjected=true"><script>window.memoryInjected=true</script>';
    await correction.fill(markup);
    await press(memory.getByRole('button',{name:'Save correction',exact:true}));
    await expect(notice).toHaveText('Corrected. The old text stays in the history. This memory was changed after the answer. The answer used an older text.');
    await expect(notice).toBeFocused();
    // Text is text.
    await expect(rows.first().locator('pre')).toHaveText(markup);
    await expect(memory.locator('img,script')).toHaveCount(0);
    assert.equal(await page.evaluate(()=>window.memoryInjected),undefined);
    await another();await question('Do I drink coffee?');

    // Forget it: the next answer does not use it. The button for the way back has the focus.
    await press(rows.getByRole('button',{name:'Forget memory 1',exact:true}));
    await expect(notice).toContainText('Forgotten. Answers no longer use it, but its text stays in the history and in backups.');
    await expect(rows.first()).toContainText('forgotten');
    await expect(rows.getByRole('button',{name:'Restore memory 1',exact:true})).toBeFocused();
    await expect(rows.getByRole('button',{name:'Correct memory 1',exact:true})).toHaveCount(0);
    await another();await question('Do I drink coffee?');
    await expect(ask.getByRole('button',{name:/^Open memory/})).toHaveCount(0);
    await press(rows.getByRole('button',{name:'Restore memory 1',exact:true}));
    await expect(notice).toContainText('Restored.');

    // Pin it: now it is part of a question without a common word.
    await press(rows.getByRole('button',{name:'Pin memory 1',exact:true}));
    await expect(notice).toContainText('Pinned. It is part of every question.');
    await expect(rows.first()).toContainText('active · pinned');
    await another();await question('Which planet is the largest?');
    await expect(ask.getByRole('button',{name:'Open memory 1',exact:true})).toBeVisible();

    // A pin does not make a fact newer, so it cannot win over a newer one with its key. A newer one cannot win over a pin.
    const key = ['--key','car'];
    cli('memory','add','My car is red.',...key,'--from','2020-01-01');cli('memory','add','My car is blue.',...key);
    await press(all);
    await press(row('My car is red.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toHaveText('Ask uses the newest memory with a key, so an older one cannot be pinned. Correct or unpin the pinned one, or forget the newer one.');
    for (const [name,said] of [['Pin','Pinned.'],['Unpin','Unpinned.'],['Forget','Forgotten.']]) {
      await press(row('My car is blue.').getByRole('button',{name:new RegExp(`^${name} memory`)}));
      await expect(notice).toContainText(said);
    }
    await press(row('My car is red.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toContainText('Pinned.');
    const {memories} = JSON.parse(cli('memory','list','--json'));
    assert.match(memories.find(memory => memory.body==='My car is red.').valid_from,/^(2020-01-01|2019-12-31)T/);
    for (const text of ['My car is red.','My car is blue.']) cli('memory','forget',memories.find(memory => memory.body===text).item_id);

    // Search finds other forms of a word, and shows the pins that would go along.
    await memory.getByLabel('Search memories').fill('facts');
    await page.keyboard.press('Enter');
    await expect(memory.getByRole('heading',{name:'Memories for “facts”',exact:true})).toBeVisible();
    await expect(notice).toHaveText('11 in use with one of these words, and 1 pinned.');
    // What the search shows can be changed too, although it knows less about a memory.
    await press(row('Old fact 3.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toContainText('Pinned.');
    await press(row('Old fact 3.').getByRole('button',{name:/^Forget memory/}));
    await expect(rows).toHaveCount(1);  // The search would not find it any more.
    await expect(rows.first()).toContainText('forgotten · pinned');

    // A refusal is a sentence, and what was written stays.
    const long = 'All my answers. '.repeat(60);
    await memory.getByLabel('New memory').fill(long);
    await memory.getByLabel(/^Pin:/).check();
    await press(memory.getByRole('button',{name:'Save memory',exact:true}));
    await expect(notice).toHaveText('The pinned memories would not fit beside a question any more. Shorten this one, or unpin another one.');
    await expect(memory.getByLabel('New memory')).toHaveValue(long);
    await memory.getByLabel('New memory').fill('é'.repeat(2049));
    await expect(memory.getByRole('button',{name:'Save memory',exact:true})).toBeDisabled();
    await memory.getByLabel('New memory').fill('');

    // Somebody corrects a memory in the terminal while this page still shows the old text.
    await press(all);
    await expect(row('Old fact 11.')).toBeVisible();
    cli('memory','correct',f.newest,'New fact 11.');
    const conflict = 'Somebody changed this memory at the same moment. Nothing was saved. Look at the memory, then decide again.';
    await press(row('Old fact 11.').getByRole('button',{name:/^Pin memory/}));
    await expect(notice).toHaveText(conflict);
    const refused = page.waitForResponse(response => response.url().endsWith('/suppress'));
    await press(row('Old fact 11.').getByRole('button',{name:/^Forget memory/}));
    assert.equal((await refused).status(),422);
    await expect(notice).toHaveText(conflict);
    await expect(row('Old fact 11.')).toBeVisible();
    await press(all);
    await expect(row('New fact 11.')).toHaveText(/· active · [0-9a-f]{8}/);  // Neither pinned nor forgotten.

    // Delete one for good. The page says first what goes and what stays, and asks.
    cli('memory','add','My bike is green.');cli('memory','add','Ana says: my bike is green!');
    await another();await question('Is my bike green?');
    await press(all);
    const bike = rows.filter({has:page.getByText('My bike is green.',{exact:true})}), last = bike.getByRole('button',{name:/^Delete memory/});
    const really = bike.getByRole('group',{name:/^Delete memory \d+ for good$/});
    await press(last);
    await expect(really.getByText(/^This deletes for good:/)).toBeFocused();
    await expect(really).toContainText('1 text of this memory; the digests of 1 answer that used it. It cannot be undone.');
    await expect(really).toContainText(/Other memories with the same words stay: [0-9a-f]{8}/);
    await press(really.getByRole('button',{name:'Keep it',exact:true}));
    await expect(really).toHaveCount(0);await expect(last).toBeFocused();
    // Somebody corrects it before the answer to the question: then it is not deleted.
    const {memories:both} = JSON.parse(cli('memory','list','--limit','2','--json')), green = both.find(memory => memory.body==='My bike is green.');
    await press(last);await expect(really).toBeVisible();
    cli('memory','correct',green.item_id,'My bike is red.');
    await press(really.getByRole('button',{name:/^Delete for good/}));
    await expect(notice).toHaveText(conflict);
    await press(all);
    const red = row('My bike is red.');
    await press(red.getByRole('button',{name:/^Delete memory/}));
    await expect(red).toContainText('2 texts of this memory');
    await page.keyboard.press('Tab');await page.keyboard.press('Enter');
    await expect(notice).toHaveText('Deleted for good. Copies outside of the database stay, for example in backups. 10 shown, the newest text first.',{timeout:30000});
    await expect(notice).toBeFocused();
    await expect(red).toHaveCount(0);
    await expect(row('Ana says: my bike is green!')).toBeVisible();
    // The answer still names it, and the page says what happened to it.
    const opened = ask.getByRole('button',{name:/^Open memory/});
    for (let i = 0, gone = false; !gone; i++) {  // It is one of several that the answer used.
      const response = page.waitForResponse(response => response.url().includes('/v2/memory?item_id='));
      await press(opened.nth(i));
      gone = (await (await response).json()).purged.length===1;
    }
    await expect(notice).toHaveText(/^This memory was deleted for good: .*\d.*\.$/);
    await expect(rows).toHaveCount(0);
    await press(all);

    // A purge can take longer than every other change, and old copies can stay in the files of a busy database.
    await page.route('**/purge',async route => {
      if (route.request().method()!=='POST') return route.fallback();
      const response = await route.fetch();await new Promise(done => setTimeout(done,8500));
      await route.fulfill({response,json:{...await response.json(),old_copies_removed:false}});
    });
    const ana = row('Ana says: my bike is green!'), id = (await ana.getAttribute('data-item')).slice(0,8);
    await press(ana.getByRole('button',{name:/^Delete memory/}));
    await press(ana.getByRole('button',{name:/^Delete for good/}));
    await expect(notice).toHaveText('Deleting. This can take a minute.');
    await expect(notice).toHaveText(new RegExp(`^Deleted for good\\. .* Later, panestria memory purge ${id} removes them\\. 10 shown`),{timeout:30000});
    await expect(ana).toHaveCount(0);
    await page.unroute('**/purge');

    // Nothing is wider than the screen, nothing is stored in the browser, and no text of a memory is in an address.
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),375);
    assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
    assert.ok(addresses.every(address=>!/tea|coffee|answers|bike/i.test(decodeURIComponent(address))));
    assert.equal(page.url(),`${f.origin}/`);
    await memory.screenshot({path:process.env.PANESTRIA_BROWSER_SCREENSHOT});
    console.log(JSON.stringify({item,purged:green.item_id}));
  }
  await context.close();
} finally {await browser.close();}
