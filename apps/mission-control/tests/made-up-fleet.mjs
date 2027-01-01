// A made-up Panestria for the page of the agents, so that replies can be late, lost, refused or hostile. It keeps the
// rules of the real one that the page relies on: ids chosen by the page, one program per thread, orders and answers once.
// The real server and database are in agents.mjs.
import {readFileSync} from 'node:fs';
import {createHash, randomUUID} from 'node:crypto';
import assert from 'node:assert/strict';
import {expect} from '@playwright/test';
export const ORIGIN = 'http://127.0.0.1:47391';
const owner = randomUUID(), project = randomUUID(), now = () => new Date().toISOString();
let latest = 0; const later = () => new Date(latest = Math.max(latest+1,Date.now())).toISOString();  // No two threads begin in the same moment, so their order is known.
export const thread = (more={}) => ({id:randomUUID(),agent:'codex',title:'One',folder:'/home/me/ledger',state:'IDLE',started:true,can_start:false,can_add:true,waiting_requests:0,events:1,created_at:later(),changed_at:now(),...more});
export function wish(of, more={}, expires=30*60000) {
  const request = {request_id:'1',thread_id:'v',turn_id:'t',item_id:'i',kind:'COMMAND',command:'make test',folder:'/p',folder_is_told:true,files:[],reason:'',reason_shortened:false,can_leave_agent_sandbox:true,...more};
  return {id:randomUUID(),thread_id:of.id,request,sha256:createHash('sha256').update(JSON.stringify(request)).digest('hex'),state:'WAITING',expires_at:new Date(Date.now()+expires).toISOString()};
}
export const file = more => ({path:'a',change:'update',diff:'x',replaces_a_file:false,outside_the_project:false,...more});
export const changed = more => ({path:'src/tax/refund.ts',kind:'CHANGED',was:more?.kind==='ADDED' ? 'NONE' : 'FILE',is_now:more?.kind==='DELETED' ? 'NONE' : 'FILE',unseen:null,added:1,removed:1,text:'diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -12,3 +12,3 @@ function refund\n  const net = total;\n-  return round(round(net));\n+  return round(net);\n',...more});
export const files = (...found) => ({kind:'FILES',command:'',folder:'',files:found});
export const said = (seq, text, more={}) => ({seq,run:1,at:now(),event:{seq,kind:'MESSAGE',turn_id:'t',text,shortened:false,exit_code:null,still_running:0,files:[],request:null,result:null},
  order_id:null,order:null,order_state:null,order_reason:null,text:'',request_id:null,request_state:null,...more});
export const did = (seq, kind, more={}) => {const entry = said(seq,''); Object.assign(entry.event,{kind,...more}); return entry;};
export const told = (seq, text, state, reason=null, more={}) => said(seq,'',{event:null,order_id:randomUUID(),order:'MESSAGE',order_state:state,order_reason:reason,text,...more});
export const proposal = more => ({id:randomUUID(),title:'Write a changelog',text:'Write a changelog\nfrom the last ten commits',handed_over_at:now(),...more});
export const gate = () => {let open; const shut = new Promise(done=>{open = done;}); return [shut,open];};
export const sleep = ms => new Promise(done=>setTimeout(done,ms));

// What the server knows is in `s`. `s.hook` can answer first, and returns true when it did.
export async function open(browser, s, {width=1280, height=820, pair=true, scopes='agents activity ask', more='', phone=false}={}) {
  s.threads ??= []; s.waiting ??= []; s.known ??= []; s.entries ??= {}; s.orders ??= []; s.begun ??= []; s.runs ??= []; s.decisions ??= []; s.session ??= true; s.deleted ??= []; s.files ??= {}; s.changes ??= {}; s.taken ??= []; s.looks ??= []; s.waitingOrders ??= {}; s.said ??= {}; s.proposed ??= []; s.removed ??= [];
  s.agents ??= [{agent:'claude-code',reason:'agent_unavailable'},{agent:'codex',reason:''},{agent:'cursor',reason:'agent_unavailable'},{agent:'copilot',reason:'agent_unavailable'}];
  const index = readFileSync('dist/index.html','utf8').replace('<div id="root"></div>',phone ? '<div id="root" data-phone-observer="true" data-agents-watched="true"></div>' : `<div id="root" data-session-scopes="${scopes}"></div>`);
  if(phone) {s.agents = []; s.said = {}; s.sent = [];}  // No program runs in the server of the phone, so it does not know these.
  const context = await browser.newContext({viewport:{width,height},...(more || {})}), page = await context.newPage(), wrong = [];
  page.on('pageerror',error=>wrong.push(error.message));
  await page.route('**/*',async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname, body = request.postData() ? JSON.parse(request.postData()) : null;
    const reply = (value,status=200,headers={}) => route.fulfill({status,headers,contentType:'application/json',body:JSON.stringify(value)}).catch(()=>{});
    const refuse = (code,message=code,status=409) => reply({code,message},status);
    if(path==='/') return route.fulfill({contentType:'text/html',body:index});
    if(/^\/(ui|assets)\//.test(path)) return route.fulfill({contentType:path.endsWith('.css') ? 'text/css' : 'text/javascript',body:readFileSync('dist/'+path.split('/').pop())});
    const [,,,kind,id,action] = path.split('/'), post = request.method()==='POST';
    if(action==='orders') s.orders.push({thread:id,...body});
    if(action==='run') s.runs.push(id);
    if(action==='delete-files') s.deleted.push(id);
    if(action==='changes') s.looks.push(id);
    if(action==='take-changes') s.taken.push([id,body.tree]);
    if(action==='decision') s.decisions.push([id,body.allow,body.sha256]);
    if(path==='/v1/agents/threads') s.begun.push(body);
    if(action==='remove') s.removed.push(id);
    if(phone && post) {s.sent.push(path); if(!['/v1/session/pair','/v1/session/logout'].includes(path)) return refuse('phone_read_only','phone_read_only',403);}
    if(await s.hook?.({path,url,reply,refuse,route,body,post})) return;
    const about = {owner_id:owner,project_id:project};
    if(path===(phone ? '/v1/session/pair' : '/v1/session/agents/pair')) {s.session = true; return /^0+$/.test(body.code) ? refuse('invalid_pairing_code','invalid_pairing_code',401) : reply({csrf_token:'c',expires_at:new Date(Date.now()+(s.lasts ?? 8*36e5)).toISOString()});}
    if(path.endsWith('/logout')) {s.session = false; return reply({});}
    if(path.startsWith('/v1/activity')) return reply({...about,view_authority:'READ_ONLY_METADATA',acceptance_authority:'NONE',entries:[],reviews:[],observed_at:now(),next_before:null});
    if(!s.session) return refuse('unauthorized','unauthorized',401);
    if(path==='/v1/mission/capabilities') return reply({build_review_enabled:false,offline_ask_enabled:true,research_intake_enabled:false,build_intake_enabled:false,plan_acceptance_enabled:false,build_run_enabled:false,dispatch_authority:'NONE',...(phone ? s.phone ?? {private_phone_enabled:true,agents_watched:true} : {session_scopes:s.scopes ?? scopes.split(' ')})});
    if(post && request.headers()['x-panestria-csrf']!=='c') return refuse('csrf_denied','csrf_denied',403);
    if(path==='/v1/agents/threads') {
      const fresh = {open_changes:s.open_changes===undefined ? [] : s.open_changes,more_changes:s.more_changes ?? false};
      const known = s.threads.find(one=>one.id===body.thread_id); if(known) return reply({...known,...fresh});
      s.proposed = s.proposed.filter(({id})=>id!==body.handover_id);
      const made = thread({id:body.thread_id,agent:body.agent,title:body.title,folder:body.folder.replace(/^~/,'/home/me'),state:'CLOSED',started:false,can_start:true,events:0}); s.threads.unshift(made); return reply({...made,...fresh});
    }
    if(path==='/v1/agents') return reply({...about,observed_at:now(),running:s.running ?? s.threads.filter(one=>!one.can_start && one.state!=='CLOSED').length,may_run:s.may_run ?? 0,running_limit:6,agents:s.agents,threads:s.threads,more_threads:false,said:Object.entries(s.said).map(([thread_id,text])=>({thread_id,text,shortened:false})),
      waiting:s.waiting.map(({id,thread_id,expires_at})=>({id,thread_id,expires_at})),more_waiting:s.more_waiting ?? false,handed_over:phone ? [] : s.proposed.map(({id,title,handed_over_at})=>({id,title,handed_over_at}))});
    if(kind==='handovers') {
      const found = s.proposed.find(one=>one.id===id); if(!found) return refuse('not_found','not_found',404);
      if(!action) return reply({id,title:found.title,text:found.text,folder:found.folder ?? null,agent:found.agent ?? null});
      s.proposed = s.proposed.filter(one=>one!==found); return reply({});
    }
    if(kind==='requests') {
      const found = [...s.waiting,...s.known].find(request=>request.id===id); if(!found) return refuse('not_found','not_found',404);
      if(!action) return reply(found);
      s.waiting = s.waiting.filter(request=>request!==found); const of = s.threads.find(one=>one.id===found.thread_id);
      of.waiting_requests = s.waiting.filter(({thread_id})=>thread_id===of.id).length; if(of.state==='NEEDS_YOU' && !of.waiting_requests) of.state = 'WORKING';
      return reply(of);
    }
    const found = s.threads.find(one=>one.id===id); if(!found) return refuse('not_found','not_found',404);
    if(action==='run') {
      if(!found.can_start) return refuse(found.state==='CLOSED' ? 'old_program_not_confirmed_gone' : 'thread_already_running');
      Object.assign(found,{state:'IDLE',started:true,can_start:false}); return reply(found);
    }
    if(action==='delete-files') {if(!found.can_start) return refuse('thread_already_running'); s.files[id] = 'GONE'; return reply(found);}
    const changes = () => {const files = s.changes[id] ?? []; return {thread_id:id,tree:createHash('sha1').update(JSON.stringify(files)).digest('hex'),files,count:files.length,left_out:[],more_left_out:false,branch:null,...s.about?.[id]};};
    if(action==='changes') return reply(changes());
    if(action==='take-changes') {if(body.tree!==changes().tree) return refuse('agent_changes_moved','The files changed after you looked at them.'); const branch = 'panestria/'+id.slice(0,8); (s.about ??= {})[id] = {...s.about[id],branch}; return reply({thread_id:id,branch,commit:'1'.repeat(40)});}
    if(action==='orders') {
      const list = s.entries[id] ??= [];
      if(!list.some(({order_id})=>order_id===body.order_id)) {
        if(found.can_start || found.state==='CLOSED') return refuse('thread_not_running');
        // A message begins a turn, or goes to the one that runs, whichever the page thought. Not every agent takes the second.
        const words = ['MESSAGE','STEER'].includes(body.kind), refused = words && ['WORKING','NEEDS_YOU'].includes(found.state) && !found.can_add ? 'thread_not_idle' : null;
        list.push(told((list.at(-1)?.seq ?? 0)+1,body.text,refused ? 'REFUSED' : 'DONE',refused,{order:body.kind,order_id:body.order_id}));
        if(words && !refused && found.state==='IDLE') found.state = 'WORKING'; if(body.kind==='INTERRUPT') found.state = 'IDLE';
        if(body.kind==='CLOSE') Object.assign(found,{state:'CLOSED',can_start:true});
        found.events = list.length; found.changed_at = now();
      }
      return reply(found);
    }
    const before = Number(url.searchParams.get('before') ?? Infinity), entries = (s.entries[id] ?? []).filter(({seq})=>seq<before).slice(-50);
    return reply({...about,thread:found,entries,before:entries[0]?.seq>1 ? entries[0].seq : null,waiting_orders:s.waitingOrders[id] ?? [],files:s.files[id] ?? null});
  });
  await page.goto(ORIGIN+'/'+(s.hash ?? ''));
  const enter = async (code=phone ? 'ABCDEF12'.repeat(4) : 'ABCDEF12') => {await page.getByLabel('Enter the code that it prints').pressSequentially(code);};
  if(pair && !phone) {await enter(); await expect(page.getByLabel('Enter the code that it prints:')).toHaveCount(0);}
  const button = name => page.getByRole('button',{name,exact:true});
  const row = title => page.locator('.row').filter({hasText:title}), home = async () => {if(await page.locator('.side').count()) await page.keyboard.press('Escape'); await expect(page.locator('.start')).toBeVisible();};
  // Opens work from the start page, as the owner does. What is over is folded there.
  const show = async title => {await home(); if(!await row(title).count()) await page.getByRole('button',{name:'Show earlier work'}).click(); await row(title).click();};
  return {page, enter, wrong, close:async()=>{assert.deepEqual(wrong,[]); await context.close();},
    row, home, show, instead:page.getByRole('textbox',{name:'should do instead'}),
    allow:button('Allow this'), refuse:button("Don't allow"), stop:button('Stop'), send:button('Send'), field:page.locator('.talk .bar textarea'),
    fresh:page.getByRole('textbox',{name:'What would you like done?'}), title:page.locator('.page h1')};
}
export const ready = button => expect(button).toHaveAttribute('aria-disabled','false');
export const middle = async button => {const box = await button.boundingBox(); return [box.x+box.width/2,box.y+box.height/2];};
