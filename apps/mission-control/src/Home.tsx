import {useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type FormEvent, type KeyboardEvent, type MouseEvent, type ReactNode} from 'react';
import {flushSync} from 'react-dom';
import {Busy, Denied, json, quietSeconds} from './client';
import {Fleet, NEW, inTurn, live, maker, nothing, phone, there, vendor, type Agent, type Asked, type Begun, type Kept, type Thread} from './fleet';
import {exactName, line, quote} from './visible';
import {Work} from './Work';
import './home.css';

export const project = (folder: string|null) => folder ? exactName(folder.replace(/\/+$/,'').split('/').at(-1) || folder) : 'an unknown project';
export const useFleet = (fleet: Fleet) => useSyncExternalStore(fleet.subscribe,fleet.current);
export function useNow(every: number): number {
  const [,tick] = useState(0);
  useEffect(()=>{const timer = setInterval(()=>tick(count=>count+1),every); return () => clearInterval(timer);},[every]);
  return there();
}
export const ago = (at: string, now: number) => {
  const minutes = Math.floor((now-Date.parse(at))/60000);
  return minutes<1 ? 'just now' : minutes<60 ? `${minutes} min ago` : minutes<24*60 ? `${Math.floor(minutes/60)} h ago` : new Date(at).toLocaleDateString();
};
// Enter sends, and Shift+Enter begins a line. Whoever picks a letter with Enter is still writing, and a key that is held
// down sends once.
export function sends(event: KeyboardEvent<HTMLTextAreaElement>, send: () => void) {
  if(event.key!=='Enter' || event.shiftKey || event.nativeEvent.isComposing || event.keyCode===229) return;
  event.preventDefault(); if(!event.repeat) send();
}
export const Arrow = () => <svg width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5"/></svg>;
// What the owner can do about it, in the words of a terminal where that is needed. The others are for later.
export const whyNot = (agent: string, reason: string) => ({agent_unavailable:'Cannot be used now. To look for the reason: panestria doctor', agent_not_supported:'Comes later',
  agent_program_missing:`Set it up first: panestria agents add ${agent}`, agent_sign_in_missing:`Sign in first: panestria agents sign-in ${agent}`,
  agent_sign_in_damaged:`Sign in again: panestria agents sign-in ${agent}`, agent_docker_unavailable:'Docker does not answer. Start it, then wait a moment. To look for the reason: panestria doctor',
  agent_docker_too_old:'This Docker is too old to keep an agent away from your computer. Update it to version 28 or newer',
  agent_image_missing:'Get its container first: panestria sandbox prepare-image', agent_folder_refused:'No agent may work in the folder where Panestria keeps its data. Its path has a comma or a link, or other private files are near it',
  // These are known only when it starts.
  agent_project_not_usable:'Your project cannot be copied. It must be the top folder of a Git repository with a commit', agent_copy_failed:'Your project could not be copied. Perhaps the disk is full',
  agent_copy_missing:'The copy of your project is gone. Start new work instead'} as Record<string,string>)[reason];
const why = (agent: string, reason: string) => whyNot(agent,reason) ?? `Cannot be used now (${reason})`;

// `brief` is for the list beside an open work, whose headings say the rest. `news`: the owner has not seen all of it.
type Row = {id:string, title:string, state:string, brief:string, quiet:boolean, news:boolean, group:'needs'|'working'|'finished'|'stopped'|'earlier', at:string, folder:string|null, until:number|null, said:string};
const RECENT = 24*3600_000, QUIET = 5, READ_AHEAD = 6, FRESH = 15000;
const minutesLeft = (until: number, now: number) => `${Math.max(1,Math.ceil((until-now)/60000))} min left`;
const quiet = (thread: Thread, now: number) => inTurn(thread) ? Math.max(0,Math.floor((now-Date.parse(thread.changed_at))/60000)) : 0;
function says(thread: Thread, asks: boolean, asked: Asked|undefined, now: number): string {
  const name = vendor[thread.agent], minutes = quiet(thread,now), files = asked?.request.files.length;
  if(asks) return !asked ? `${name} waits for your permission` : asked.request.kind==='COMMAND' ? `${name} wants to run a command` : `${name} wants to change ${files===1 ? 'a file' : `${files} files`}`;
  switch(thread.state) {
    case 'IDLE': return thread.events ? `${name} has finished` : `${name} is ready`;
    case 'WORKING': case 'NEEDS_YOU': return minutes>=QUIET ? `${name} is working, but nothing new for ${minutes<60 ? `${minutes} min` : `${Math.floor(minutes/60)} h`}` : `${name} is working`;
    case 'STILL_RUNNING': return `${name} has finished, but a command still runs`;
    case 'FAILED': return `${name} could not start`;
    case 'CLOSED': return thread.started ? 'Closed' : 'Not started';
    case 'UNKNOWN': return `Contact with ${name} was lost, so it may not be finished`;
  }
}
export function rows(fleet: Fleet, now: number): Row[] {
  // By their beginning, so that nothing moves while the owner aims at it. What waits longest for an answer comes first.
  const queue = fleet.view?.waiting.map(({thread_id})=>thread_id) ?? [], place = ({id}: Thread) => queue.includes(id) ? queue.indexOf(id) : queue.length;
  const threads = [...fleet.view?.threads ?? []].sort((a,b)=>place(a)-place(b) || b.created_at.localeCompare(a.created_at)), known = new Set(threads.map(({id})=>id));
  const heard = fleet.stale ? fleet.heard : now;  // Without an answer from Panestria, nobody knows whether there is something new.
  const row = (id: string, agent: Agent, title: string, folder: string|null, at: string, state: string, group: Row['group'], news = true): Row => {
    const mine = fleet.messages(id), failed = mine.find(({state})=>state==='failed'), sending = mine.some(({state})=>state==='sending' || state==='waiting'), asked = fleet.waiting(id).map(({expires_at})=>Date.parse(expires_at));
    let brief = ['is working','has finished','is starting'].some(words=>state===`${vendor[agent]} ${words}`) || asked.length ? vendor[agent] : state;
    const answers = fleet.wrong(id), wrong = [failed && (failed.unsure ? 'Your message may not have arrived' : 'Your message was not sent'), answers.length>0 && (answers.every(({unsure})=>unsure) ? 'Your answer may not have counted' : 'Your answer did not count')].filter(Boolean).join('. ');
    if(wrong) [state,brief,group] = asked.length ? [`${wrong}. ${state}`,`${wrong}. ${vendor[agent]} waits`,'needs'] : [wrong,wrong,'needs'];
    else if(sending && group!=='needs') group = 'working';
    return {id,title:line(title),at,group,folder,state,brief,quiet:false,news,until:asked.length ? Math.min(...asked) : null,said:line(fleet.said(id))};
  };
  return [...fleet.begun().filter(({id})=>!known.has(id)).map((begun: Begun)=>row(begun.id,begun.agent,begun.title,begun.folder,begun.at,`${vendor[begun.agent]} is starting`,'working')),
    ...threads.map(thread=>{
      const asks = fleet.waiting(thread.id).length>0 || (thread.waiting_requests>0 && fleet.view!.more_waiting);
      // What ended by itself may need the owner. It stays with its project for a day.
      const broke = (thread.state==='UNKNOWN' || thread.state==='FAILED') && now-Date.parse(thread.changed_at)<RECENT;
      const ends = !inTurn(thread) && thread.state!=='STILL_RUNNING', first = fleet.waiting(thread.id)[0];
      return {...row(thread.id,thread.agent,thread.title,thread.folder,thread.changed_at,says(thread,asks,first && fleet.asked.get(first.id),heard),asks ? 'needs' : !ends ? 'working' : live(thread) ? 'finished' : broke ? 'stopped' : 'earlier',!ends || (fleet.looked(thread.id) ?? -1)<thread.events),quiet:!asks && quiet(thread,heard)>=QUIET};
    })];
}

type Session = {csrf:string, expires:number};
type Place = {open:string|null, settings:boolean};
const LIST: Place = {open:null,settings:false};
export function Home({scopes}: {scopes:string}) {
  const [fleet,setFleet] = useState<Fleet|null>(null), [notice,setNotice] = useState(''), [{open,settings},setPlace] = useState<Place>(LIST), last = useRef<Place>(LIST);
  const kept = useRef<Kept>(nothing()), now = useRef<Fleet|null>(null), session = useRef<Session|null>(null), leaving = useRef<string|null>(null);
  const [failed,setFailed] = useState(false), [away,setAway] = useState<string|null>(null), resting = useRef(false);
  const go = useCallback((place: Place) => {if(place.open!==null || place.settings) last.current = place; setPlace(place);},[]);
  const begin = useCallback((paired: Session|null) => {
    if(now.current) kept.current = now.current.close();
    session.current = paired;
    const next: Fleet = new Fleet(phone ? null : paired?.csrf ?? null,scopes,()=>{
      kept.current = next.close(); if(now.current!==next) return;
      now.current = null; setFleet(null); setPlace(({open})=>({open,settings:false})); if(paired) setNotice('Your session has ended. Enter a new code to go on.');
    },kept.current);
    now.current = next; setFleet(next); next.start();
  },[scopes]);
  const end = useCallback((words: string) => {
    if(now.current) kept.current = now.current.close();
    now.current = null; session.current = null; setFleet(null); setPlace(({open})=>({open,settings:false})); setNotice(words);
  },[]);
  useEffect(()=>{
    begin(null);  // A cookie outlives a reload, so this page can read before it can act.
    const hide = () => flushSync(()=>end(''));  // Private text does not stay in a page that the browser keeps for "back".
    const show = (event: PageTransitionEvent) => {if(event.persisted) begin(null);};
    const stay = (event: BeforeUnloadEvent) => {if(now.current?.unsent() || now.current?.unread()) event.preventDefault();};
    // A phone knows the computer's time from the first overview on.
    const timer = setInterval(()=>{if(session.current && (!phone || now.current?.view) && session.current.expires<=there()) end('Your session has ended. Enter a new code to go on.');},1000);
    window.addEventListener('pagehide',hide); window.addEventListener('pageshow',show); window.addEventListener('beforeunload',stay);
    return () => {clearInterval(timer); window.removeEventListener('pagehide',hide); window.removeEventListener('pageshow',show); window.removeEventListener('beforeunload',stay);
      now.current?.close();};
  },[begin,end]);
  // A phone lies on tables, and shows its open pages in small to whoever looks at it. So it keeps nothing on the screen
  // while nobody uses this page, or while it has no connection. It comes back to the same work.
  useEffect(()=>{
    if(!phone) return;
    const look = () => {
      const words = document.hidden ? 'One moment…' : navigator.onLine ? null : 'This phone has no connection. The work is shown again when it has one.';
      if(words!==null && (now.current || resting.current)) flushSync(()=>{
        if(now.current) kept.current = now.current.close();
        now.current = null; resting.current = true; setFleet(null); setAway(words);
      });
      else if(words===null && resting.current) {resting.current = false; setAway(null); begin(session.current);}
    };
    look(); document.addEventListener('visibilitychange',look); const events = ['online','offline','pageshow'] as const; for(const name of events) window.addEventListener(name,look);
    return () => {document.removeEventListener('visibilitychange',look); for(const name of events) window.removeEventListener(name,look);};
  },[begin]);
  // The phone's own "back" leads to the list, as the button does, and not out of Panestria. The browser keeps only that
  // something was open, not what.
  useEffect(()=>{
    if(!phone) return;
    const moved = ({state}: PopStateEvent) => {stepped = -Infinity; go(state ? last.current : LIST);};
    window.addEventListener('popstate',moved); return () => window.removeEventListener('popstate',moved);
  },[go]);
  // Everything is forgotten before the server answers, also what was still on its way.
  async function leave() {
    const csrf = session.current?.csrf ?? leaving.current; if(!csrf) return;
    leaving.current = csrf; end('Logging out…'); kept.current = nothing(); go(LIST); last.current = LIST; if(phone && history.state) stepBack(); setFailed(false);
    try {await json(`${sessions}/logout`,AbortSignal.timeout(5000),{},csrf); leaving.current = null; setNotice('You are logged out.');}
    catch {setNotice('Panestria did not confirm the logout. The session may still be open.'); setFailed(true);}
  }
  const enter = (paired: Session) => {leaving.current = null; setFailed(false); setNotice(''); begin(paired);};
  if(away!==null) return <Center><p role="status" className="soft">{away}</p></Center>;
  if(!fleet) return <Center><Enter enter={enter} notice={notice}/>{failed && <p className="acts"><button className="btn" onClick={()=>void leave()}>Log out again</button></p>}</Center>;
  return <Desk key="desk" fleet={fleet} open={open} settings={settings} go={go} enter={enter} leave={()=>void leave()} until={session.current?.expires ?? null}/>;
}
// The browser goes back a moment later. A second step before that would leave Panestria.
let stepped = -Infinity;
const stepBack = () => {if(performance.now()-stepped>1000) {stepped = performance.now(); history.back();}};
const Center = ({children}: {children:ReactNode}) => <div className="center" role="main"><div>{children}</div></div>;

const sessions = phone ? '/v1/session' : '/v1/session/agents', DIGITS = phone ? 32 : 8;
// Whoever pastes all that the terminal printed gets the code out of it.
const CODE = new RegExp(`(?<![0-9A-F])[0-9A-F]{${DIGITS}}(?![0-9A-F])`), digits = (text: string) => text.toUpperCase().replace(/[^0-9A-F]/g,'');
// The code from the terminal. Without one the page can show what its cookie still allows, but change nothing.
function Enter({enter, notice, small=false}: {enter:(session:Session)=>void, notice:string, small?:boolean}) {
  const [code,setCode] = useState(''), [busy,setBusy] = useState(false), [error,setError] = useState<{words:string, again:boolean}|null>(null), field = useRef<HTMLInputElement>(null), caret = useRef<number|null>(null);
  const command = 'panestria pair-code --scope agents', [copied,setCopied] = useState(false);
  async function send(code: string) {
    if(busy || !/^[0-9A-F]+$/.test(code) || code.length!==DIGITS) return; setBusy(true); setError(null);
    try {
      const data = await json<{csrf_token:string,expires_at:string}>(`${sessions}/pair`,AbortSignal.timeout(5000),{code}), expires = Date.parse(data.expires_at);
      if(typeof data.csrf_token!=='string' || !data.csrf_token || !Number.isFinite(expires)) throw new Error('Unconfirmed pairing.');
      enter({csrf:data.csrf_token,expires});
    } catch(error) {
      // Only the server knows that a code is wrong. Without its word, the code may still be good. The long one of a phone
      // stays in any case: one letter may be wrong.
      const refused = error instanceof Denied && error.code==='invalid_pairing_code'; if(refused && !phone) setCode(''); setBusy(false);
      setError({again:!refused,words:error instanceof Busy ? error.message : refused ? `That code did not work. A code works once, and for two minutes. ${phone ? 'Compare it, or get' : 'Get'} a new one.` :
        `${phone ? 'Your computer' : 'Panestria'} did not confirm the code. It is still here, so you can try again.`});
    }
  }
  useEffect(()=>{if(!busy && error) {field.current?.focus(); if(phone) field.current?.select();}},[busy,error]);
  useLayoutEffect(()=>{if(caret.current!==null) field.current?.setSelectionRange(caret.current,caret.current); caret.current = null;});  // Also in the middle.
  const input = <input ref={field} id="code" value={code} autoFocus={!small} disabled={busy} maxLength={phone ? undefined : DIGITS} autoComplete="off" autoCapitalize="characters" autoCorrect="off" spellCheck={false} placeholder={`${DIGITS} letters and digits`}
    onChange={event=>{const {value,selectionStart} = event.target, next = (CODE.exec(value.toUpperCase())?.[0] ?? digits(value)).slice(0,DIGITS); caret.current = Math.min(digits(value.slice(0,selectionStart ?? undefined)).length,next.length); setCode(next); void send(next);}}/>;
  const copy = <button type="button" className="link" onClick={()=>void navigator.clipboard.writeText(command).then(()=>setCopied(true),()=>{})}>{copied ? 'Copied' : 'Copy'}</button>;
  return <form className={small ? 'enter small' : 'enter'} aria-label="Open Panestria" onSubmit={(event: FormEvent)=>{event.preventDefault(); void send(code);}}>
    {small ? <><p>You can look, but not answer or start anything. For that, run <code>{command}</code> in a terminal ({copy}).</p><p><label htmlFor="code">Enter the code that it prints:</label> {input}</p></> :
      <><h1>Open Panestria</h1><p className="lead">Only you can open it. A code from {phone ? 'your' : 'this'} computer shows that it is you.</p>
        {notice && <p role="status">{notice}</p>}
        {phone ? <ol><li><span>On your computer, open the program “Terminal” as you did to start the phone's server. Run this in the folder with your file for this phone:</span><p className="command"><code>panestria phone pair-code <span>--config phone.json</span></code></p></li>
          <li><label htmlFor="code">Enter the code that it prints here. It works for two minutes:</label>{input}
            <p className="groups small soft">{code ? `${code.match(/.{1,4}/g)!.join(' ')}${code.length<DIGITS ? ` · ${DIGITS-code.length} to go` : ''}` : 'You can check it in groups of four while you type.'}</p></li></ol> : <ol><li><span>Open the program “Terminal” on this computer, paste this and press Enter:</span><p className="command"><code>{command}</code>{copy}</p></li>
          <li><label htmlFor="code">Enter the code that it prints:</label>{input}</li></ol>}</>}
    {error && <p role="alert">{error.words}</p>}{error?.again && code.length===DIGITS && <p className="acts"><button className="btn">Try again</button></p>}
  </form>;
}

function Desk({fleet, open, settings, go, enter, leave, until}: {fleet:Fleet, open:string|null, settings:boolean, go:(place:Place)=>void, enter:(session:Session)=>void, leave:()=>void, until:number|null}) {
  useFleet(fleet);
  const now = useNow(phone ? 5000 : 15000), [told,setTold] = useState({words:'',time:0});
  const page = useRef<HTMLDivElement>(null), view = fleet.view, all = rows(fleet,now), needs = all.filter(({group})=>group==='needs');
  const show = (id: string|null, keyboard = false, settings = false) => {
    const deeper = id!==null || settings;
    if(phone && deeper && !history.state) history.pushState({opened:true},'');
    if(phone && !deeper && history.state) {stepBack(); return;}
    go({open:id,settings}); fleet.noted();
    // Whoever uses the keyboard, or has a narrow window, goes on where the work is.
    if(id && (keyboard || innerWidth<760)) requestAnimationFrame(()=>page.current?.querySelector<HTMLElement>('h1')?.focus({preventScroll:true}));
  };
  const back = useRef(show); back.current = show;
  const away = open!==null || settings, at = settings ? 'settings' : open ?? '', was = useRef(at);
  // A row that goes to another part of the page, because its work needs the owner now, keeps the focus.
  const focused = (document.activeElement as HTMLElement|null)?.dataset?.thread;
  useLayoutEffect(()=>{
    if(focused && was.current===at && document.activeElement===document.body) document.querySelector<HTMLElement>(`.row[data-thread="${CSS.escape(focused)}"]`)?.focus({preventScroll:true});
    was.current = at;
  });
  useEffect(()=>{
    if(!away) return;
    const key = (event: globalThis.KeyboardEvent) => {if(event.key==='Escape' && !event.isComposing && !event.defaultPrevented && (event.target as HTMLElement).tagName!=='SELECT') back.current(null);};
    window.addEventListener('keydown',key); return () => window.removeEventListener('keydown',key);
  },[away]);
  useEffect(()=>{document.title = needs.length ? `(${needs.length}) Panestria` : 'Panestria'; return () => {document.title = 'Panestria';};},[needs.length]);
  const asked = useRef<Set<string>|null>(null);
  useEffect(()=>{  // For a screen reader: a new question, once.
    if(!view) return;
    const fresh = view.waiting.filter(({id})=>!asked.current?.has(id)).map(({thread_id})=>fleet.thread(thread_id));
    asked.current = new Set(view.waiting.map(({id})=>id));
    const words = fresh.map(thread=>thread ? `${vendor[thread.agent]} waits for your permission: ${line(thread.title)}` : 'An AI waits for your permission').join('. ');
    if(words) setTold(({time})=>({words,time:time+1}));
  },[fleet,view]);
  const wait = quietSeconds()>0 ? `The server is busy. This page waits ${quietSeconds()} seconds before it reads again.` :
    fleet.stale ? `Panestria does not answer.${view ? ' What you see may be old.' : ''} Trying again…` : '';
  if(fleet.mismatch) return <Center><h1>Load this page again</h1><p className="lead">The page and the Panestria that runs now do not fit together.</p></Center>;
  if(!view) return <Center><p role="status" className="soft">{wait || 'One moment…'}</p></Center>;
  // Whoever looks at a phone somewhere else cannot see whether the computer still runs. What nobody confirms goes away.
  if(phone && fleet.stale && now-fleet.heard>FRESH) return quietSeconds()>0 ? <Center><h1>Your computer is busy</h1><p className="lead" role="status">The work is shown again in about {quietSeconds()} seconds.</p></Center> :
    <Center><h1>Your computer does not answer</h1><p className="lead" role="status">It did at {new Date(fleet.heard).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}. The work is shown again as soon as it does.</p></Center>;
  const code = phone ? <p className="small soft">This phone only shows the work. To answer or to start something, use your computer.</p> : !fleet.csrf && <Enter enter={enter} notice="" small/>, several = new Set(all.map(({folder})=>folder)).size>1;
  const group = (name: string, found: Row[]) => found.length>0 && <><h2>{name}</h2><ul>{found.map(row=><li key={row.id}><button className="row" data-thread={row.id} data-group={row.group} data-news={row.news} data-quiet={row.quiet} aria-current={!settings && row.id===open || undefined} onClick={event=>show(row.id,event.detail===0)}>
    <b>{row.title}</b><small>{row.brief}{several && `, ${project(row.folder)}`}{row.until!==null && `, ${minutesLeft(row.until,now)}`}</small></button></li>)}</ul></>;
  return <div className={`app${away ? '' : ' all'}${phone ? ' phone' : ''}`} role="main" onClickCapture={once} onKeyDownCapture={once}>
    {away && <nav className="side" aria-label="Your work" onKeyDown={arrows}>
      <button className="home" onClick={()=>show(null)}>‹ All work</button>
      {wait && <p role="status" className="wait">{wait}</p>}
      {group(needs.length===1 ? '1 thing needs you' : `${needs.length} things need you`,needs)}{group('Being worked on',all.filter(({group})=>group==='working'))}{group('Finished',all.filter(({group})=>group==='finished'))}{group('Stopped early',all.filter(({group})=>group==='stopped'))}
      {group('Earlier',all.filter(({group,id})=>group==='earlier' && id===open))}</nav>}
    <section className="page" aria-label={away ? 'Details' : 'All work'} ref={page} data-scrolls key={at}>
      {away && <button className="back" onClick={()=>show(null)}>‹ All work</button>}
      {settings ? phone ? <PhoneSettings leave={leave} until={until}/> : <Settings fleet={fleet} leave={leave} until={until}/> :
        open!==null ? <Work fleet={fleet} id={open} close={()=>show(null)} code={code} next={needs.find(({id})=>id!==open) ?? null} show={show}/> :
        <Start fleet={fleet} all={all} now={now} wait={wait} code={code} show={show} settings={()=>show(open,false,true)}/>}
    </section>
    <p className="quiet" role="status"><span key={told.time}>{told.words}</span></p>
  </div>;
}
// One press does one thing. After it, something else can be at the same place, which the second click of a double click
// or a key that is held down would hit. The buttons for an answer have a rule of their own (steady.ts). There, whoever
// was too early and goes on clicking is heard, but only by the button on which they began.
let began: Element|null = null;
function once(event: MouseEvent|KeyboardEvent) {
  const on = (event.target as HTMLElement).closest('button,summary,a'), key = 'repeat' in event; if(!key && event.detail<=1) began = on;
  if(!on || on.hasAttribute('data-again')) return;
  if(key ? event.repeat && event.key==='Enter' : event.detail>1 && !(on===began && on.hasAttribute('data-steady'))) {event.preventDefault(); event.stopPropagation();}
}
// Moves through the work with the arrow keys. They begin in the empty field, too.
function arrows(event: KeyboardEvent<HTMLElement>) {
  const step = {ArrowDown:1,ArrowUp:-1}[event.key], from = event.target as HTMLElement; if(!step || event.nativeEvent.isComposing) return;
  const found = [...event.currentTarget.querySelectorAll<HTMLElement>('.row')], at = found.indexOf(from);
  if(at<0 && !(from instanceof HTMLTextAreaElement && from.value==='')) return;
  event.preventDefault(); (found[at<0 ? 0 : at+step] ?? (step>0 ? event.currentTarget.querySelector<HTMLElement>('.new textarea') : null))?.focus();
}

// Everything at once: what needs the owner, then every project with the work of its agents. The field is always below.
function Start({fleet, all, now, wait, code, show, settings}: {fleet:Fleet, all:Row[], now:number, wait:string, code:ReactNode, show:(id:string|null,keyboard?:boolean)=>void, settings:()=>void}) {
  const view = fleet.view!, [more,setMore] = useState(false), usable = view.agents.some(({reason})=>!reason);
  const of = (group: Row['group']) => all.filter(row=>row.group===group), needs = of('needs'), working = of('working').length, finished = of('finished').length, stopped = of('stopped').length, earlier = of('earlier');
  // By name, so that a project stays where it is.
  const folders = [...new Set(all.filter(({group})=>group!=='earlier').map(({folder})=>folder))].sort((a,b)=>project(a).localeCompare(project(b)) || (a ?? '').localeCompare(b ?? ''));
  const name = (folder: string|null) => folder && folders.filter(one=>project(one)===project(folder)).length>1 ? `${project(folder)} (${exactName(folder)})` : project(folder);
  const row = (row: Row, where = false, at = Infinity) => <li key={row.id}><button className="row" data-thread={row.id} data-group={row.group} data-news={row.news} data-quiet={row.quiet} onClick={event=>show(row.id,event.detail===0)}>
    <b>{row.title}</b>
    <small>{row.group==='working' && <i className="busy" aria-hidden="true"/>}{where && `${name(row.folder)}: `}{row.state}{row.until!==null && `. ${minutesLeft(row.until,now)}`}{['finished','stopped','earlier'].includes(row.group) && `, ${ago(row.at,now)}`}</small>
    {row.until!==null ? at<READ_AHEAD && <Wanted fleet={fleet} thread={row.id}/> : row.said && row.news && row.group!=='earlier' && <><span className="quiet"> It says: </span><q>{row.said}</q></>}</button></li>;
  const number = (count: number, words: string) => count>0 && `${count} ${count===1 ? 'is' : 'are'} ${words}`;
  return <div className="start" onKeyDown={arrows}>
    <header><strong>Panestria</strong><button className="link" onClick={settings}>Settings</button></header>
    {all.length===0 ? phone ? <div className="hello"><h1>No work yet</h1><p className="lead">Start something on your computer. Then you can follow it here.</p></div> : <div className="hello"><h1>{usable ? 'What would you like done?' : 'No AI is ready yet'}</h1>
        <p className="lead">{usable ? 'Say it below in your own words. An AI works on it, in a copy of your project. Your own folder stays as it is.' : 'Panestria gives your work to an AI on this computer, and it cannot use one now.'}</p>
        {!usable && <Agents fleet={fleet}/>}<Proposed fleet={fleet} now={now}/></div> : <>
      <h1>{needs.length===0 ? 'Nothing needs you' : needs.length===1 ? '1 thing needs you' : `${needs.length} things need you`}</h1>
      <p className="lead">{[number(working,'being worked on'),number(finished,'finished'),stopped>0 && `${stopped} stopped early`].filter(Boolean).join('. ') || 'Nothing is being worked on'}.</p>
      {needs.length>0 && <ul className="queue">{needs.map((one,at)=>row(one,true,at))}</ul>}
      {view.more_waiting && <p className="soft small">Only the oldest {view.waiting.length} questions are shown. Answer some of them{phone && ' on your computer'} to see the others.</p>}
      {!usable && !phone && <section className="unready" aria-label="No AI is ready"><h2>No AI can be used now</h2><Agents fleet={fleet}/></section>}
      <Proposed fleet={fleet} now={now}/>
      <div className="projects">{folders.map(folder=>{
        const mine = all.filter(row=>row.folder===folder && row.group!=='earlier'), rest = mine.filter(({group})=>group!=='needs'), above = mine.length-rest.length;
        return <section key={folder ?? ''} aria-label={`Project ${name(folder)}`}><h2><span>{name(folder)}</span>{above>0 && <small>{above===1 ? '1 needs you' : `${above} need you`}</small>}</h2><ul>{rest.map(one=>row(one))}</ul></section>;})}</div>
      {earlier.length>0 && <div className="before"><button className="link" aria-expanded={more} onClick={()=>setMore(!more)}>{more ? 'Hide earlier work' : `Show earlier work (${earlier.length}${view.more_threads ? '+' : ''})`}</button>
        {more && <ul>{earlier.map(one=>row(one,true))}</ul>}{more && view.more_threads && <p className="soft small">Only the newest {view.threads.length} are shown.</p>}</div>}</>}
    <div className="bar">{wait && <p role="status" className="small soft">{wait}</p>}{code || ((usable || fleet.draft(NEW) || fleet.choice().agent) && <NewWork fleet={fleet} all={all} show={show} first={all.length===0}/>)}</div>
  </div>;
}

// Work that the Claude desktop app proposes. Nothing of it runs before the owner has it in the field and starts it.
function Proposed({fleet, now}: {fleet:Fleet, now:number}) {
  const found = fleet.proposed(), [busy,setBusy] = useState(''), [error,setError] = useState(''), held = fleet.choice().handed;
  if(!found.length) return null;
  const act = async (id: string, what: (id: string) => Promise<string>, then?: () => void) => {setBusy(id); setError(''); const words = await what(id); setBusy(''); setError(words); if(!words) then?.();};
  // Whoever is in another field by then stays there. Otherwise the next keys would go into Claude's words.
  const read = () => requestAnimationFrame(()=>{const at = document.activeElement, field = document.querySelector<HTMLTextAreaElement>('.new textarea'); if(at && at!==document.body && !at.closest('.proposed')) return; field?.focus(); field?.setSelectionRange(0,0); if(field) field.scrollTop = 0;});
  return <section className="proposed" aria-label="From Claude"><h2>From Claude</h2><ul className="box">{found.map(({id,title,handed_over_at})=><li key={id}><span>{line(title)}<small>{id===held ? 'In the field below' : ago(handed_over_at,now)}</small></span>
      {fleet.csrf && id!==held && <span className="acts"><button className="btn" disabled={busy!==''} aria-label={`Look at ${line(title)}`} onClick={()=>void act(id,one=>fleet.propose(one),read)}>Look at it</button>
        <button className="link" disabled={busy!==''} aria-label={`Remove ${line(title)}`} onClick={()=>void act(id,one=>fleet.dismiss(one))}>Remove</button></span>}</li>)}</ul>
    {error && <p role="alert" className="small">{error}</p>}</section>;
}

// What the AI wants to do, in one line, before its own words about it. It is read ahead, so that the question opens at once.
function Wanted({fleet, thread}: {fleet:Fleet, thread:string}) {
  const id = fleet.waiting(thread)[0]?.id, request = id ? fleet.asked.get(id)?.request : undefined;
  useEffect(()=>id ? fleet.ask(id) : undefined,[fleet,id]);
  if(!request) return null;
  const files = request.files, more = files.length-3;
  return <code>{request.kind==='COMMAND' ? quote(request.command) : `${files.slice(0,3).map(({path})=>quote(path)).join(', ')}${more>0 ? ` and ${more} more` : ''}`}</code>;
}

// The field for new work. It goes to one AI and one project, and the page says which. Whoever has more to give goes on
// writing: the work appears above, and the field is free again.
function NewWork({fleet, all, show, first}: {fleet:Fleet, all:Row[], show:(id:string,keyboard?:boolean)=>void, first:boolean}) {
  const view = fleet.view!, words = fleet.draft(NEW), {agent:wanted,folder:chosen,typed,handed} = fleet.choice(), field = useRef<HTMLTextAreaElement>(null), path = useRef<HTMLInputElement>(null);
  const [missing,setMissing] = useState(false), [long,setLong] = useState(false), [begun,setBegun] = useState<string|null>(null), last = all.find(({id})=>id===begun), failed = begun && fleet.messages(begun).find(({state})=>state==='failed');
  // What the owner has chosen, or has begun to write for, stays: also when that AI cannot be used now.
  const usable = view.agents.filter(({reason})=>!reason).map(({agent})=>agent), agent = wanted ?? usable[0] ?? view.agents[0]!.agent, ready = usable.includes(agent), offered = ready ? usable : [agent,...usable];
  // The newest first. A new project is typed: a browser does not tell a page where a folder is.
  const newest = [...view.threads].sort((a,b)=>b.created_at.localeCompare(a.created_at)), started = fleet.begun().filter(({id})=>!fleet.messages(id).some(({state})=>state==='failed'));
  const folders = [...new Set([...started.map(({folder})=>folder),...newest.flatMap(({folder})=>folder ?? [])])]; if(chosen && !folders.includes(chosen)) folders.unshift(chosen);
  const other = chosen==='' || folders.length===0, folder = other ? typed.trim() : chosen ?? folders[0]!;
  const keep = () => {if(wanted===undefined || chosen===undefined) fleet.choose({agent,folder:other ? '' : folder});};
  const full = view.running+view.may_run>=view.running_limit, making = full && fleet.closing();
  const idle = full && !making ? [...view.threads].filter(fleet.idle).sort((a,b)=>a.changed_at.localeCompare(b.changed_at))[0] : undefined, refused = idle && fleet.stops.get(idle.id);
  useEffect(()=>{if(innerWidth>=760 && (document.activeElement===document.body || !document.activeElement)) field.current?.focus({preventScroll:true});},[]);
  useEffect(()=>{
    const box = field.current, look = () => setLong(!!handed && !!box && box.scrollHeight>box.clientHeight+4); look(); if(!handed || !box) return;
    const sized = new ResizeObserver(look); sized.observe(box); return () => sized.disconnect();
  },[words,handed]);
  function start() {
    if(!words.trim() || full || !ready) return;
    if(!folder) {setMissing(true); path.current?.focus(); return;}
    fleet.write(NEW,''); setMissing(false);
    fleet.choose({agent,folder,typed:''});
    setBegun(fleet.begin(agent,folder,words,handed)); field.current?.focus({preventScroll:true});
  }
  return <form className="new" aria-label="New work" onSubmit={event=>{event.preventDefault(); start();}}>
    {last && !words && <p className="small" role="status">{failed ? (failed.unsure ? `Nobody knows whether “${last.title}” arrived.` : `“${last.title}” was not sent.`) : last.group==='needs' ? `“${last.title}” needs you.` : `“${last.title}” is with ${vendor[agentOf(fleet,last.id) ?? agent]}.`}{!failed && !!fleet.unseen(last.id)?.files && ' It does not see changes that you have not committed.'} <button type="button" className="link" onClick={event=>show(last.id,event.detail===0)}>Open it</button></p>}
    {handed && words && <p className="small" role="status">Claude wrote this. Read it before you start it, and change what you like.{long && <b> Scroll in the field to see all of it.</b>}</p>}
    <div className="field"><textarea ref={field} rows={1} aria-label="What would you like done?" placeholder={first ? 'For example: add dark mode to the invoices' : 'What would you like done?'} value={words} maxLength={32768}
        onChange={event=>{keep(); fleet.write(NEW,event.target.value);}} onKeyDown={event=>sends(event,start)}/>
      <button className="go" aria-label="Start" disabled={!words.trim() || full || !ready}><Arrow/></button></div>
    <div className="where small">
      <label htmlFor="project">Project</label>{folders.length>0 && <select id="project" value={other ? '' : folder} onChange={event=>fleet.choose({agent,folder:event.target.value},'folder')}>
          {folders.map(folder=><option key={folder} value={folder}>{project(folder)}{folders.filter(one=>project(one)===project(folder)).length>1 ? ` (${exactName(folder)})` : ''}</option>)}
          <option value="">Another folder…</option></select>}
        {other && <input ref={path} id={folders.length ? undefined : 'project'} aria-label="Folder of your project" placeholder="Its folder on this computer, such as ~/work/my-app" value={typed} maxLength={4096} spellCheck={false} autoComplete="off" aria-invalid={missing || undefined}
          onChange={event=>{setMissing(false); fleet.choose({agent,folder:'',typed:event.target.value},'folder');}} onKeyDown={event=>{if(event.key==='Enter' && (event.repeat || event.nativeEvent.isComposing)) event.preventDefault();}}/>}
      <label htmlFor="agent">AI</label>{offered.length>1 ? <select id="agent" value={agent} onChange={event=>fleet.choose({agent:event.target.value as Agent,folder:other ? '' : folder},'agent')}>
          {offered.map(agent=><option key={agent} value={agent}>{vendor[agent]}{!usable.includes(agent) && ' (not ready now)'}</option>)}</select> : <span id="agent">{vendor[agent]}</span>}
      <p className="soft" role={missing || refused || !ready ? 'alert' : undefined}>{missing ? 'Say first in which folder your project is.' : !ready ? `${vendor[agent]} cannot be used now. ${usable.length ? 'Choose another AI, or wait.' : 'Your words stay here until it can.'}` :
        making ? 'Making room…' : full ? <>{refused && `${refused} `}You can have {view.running_limit} open at once. {idle ?
          <button type="button" className="link" key={idle.id} onClick={()=>fleet.stop(idle.id,'CLOSE')}>Close “{line(idle.title)}” to make room</button> : 'Wait until something has finished.'}{idle && '. It can go on later.'}</> :
        `${vendor[agent]} works in a copy. What you write and what it reads goes to ${maker[agent]}.`}</p></div>
  </form>;
}
const agentOf = (fleet: Fleet, id: string) => fleet.thread(id)?.agent ?? fleet.begun().find(one=>one.id===id)?.agent;

function Agents({fleet}: {fleet:Fleet}) {
  return <ul className="box">{fleet.view!.agents.map(({agent,reason})=><li key={agent}><span>{vendor[agent]}</span>
    <small>{reason ? why(agent,reason) : 'Ready'}</small></li>)}</ul>;
}
const Until = ({until}: {until:number}) => <>until {new Date(until).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}</>;
function PhoneSettings({leave, until}: {leave:()=>void, until:number|null}) {
  return <div className="settings"><h1 tabIndex={-1}>Settings</h1>
    <h2>This phone</h2><ul className="box"><li>{until!==null ? <><span>It can look <Until until={until}/></span><button className="btn" onClick={leave}>Log out</button></> :
      <span>It can look for one hour after you entered its code<small>To end that before, use your computer, in the folder with your file for this phone. This shows the phone and its session_id:</small>
        <code>panestria phone devices --config phone.json</code><small>This ends it, with that id at the end:</small><code>panestria phone revoke --confirm-revocation --config phone.json SESSION_ID</code></span>}</li></ul>
    <h2>Everything else</h2><ul className="box"><li><span>What Panestria has done, and its builds</span><a href="/#more" target="_blank" rel="noopener">Open in a new tab</a></li></ul>
  </div>;
}
function Settings({fleet, leave, until}: {fleet:Fleet, leave:()=>void, until:number|null}) {
  const view = fleet.view!, unsent = fleet.unsent();
  return <div className="settings"><h1 tabIndex={-1}>Settings</h1>
    <h2>AIs on this computer</h2><Agents fleet={fleet}/>
    <p className="soft small">{view.running} open now, and {view.running_limit} are possible at once.{view.may_run>0 && ` ${view.may_run} more ended, but it is not confirmed yet that nothing of them still runs. Until then they count as open.`}</p>
    <h2>Everything else</h2><ul className="box"><li><span>Ask the AI on this computer, see what Panestria remembers, and check builds</span><a href="/#more" target="_blank" rel="noopener">Open in a new tab</a></li></ul>
    <h2>Keyboard</h2><ul className="box"><li><span>Send</span><small>Enter</small></li><li><span>New line</span><small>Shift + Enter</small></li>
      <li><span>Move through your work</span><small>Arrow keys</small></li><li><span>Back to all work</span><small>Esc</small></li><li><span>Allow what you have read</span><small>Ctrl + Enter</small></li></ul>
    {until!==null && <><h2>This session</h2><ul className="box"><li><span>Open in this tab <Until until={until}/>
      {unsent>0 && <small>Something that you wrote was not sent. Logging out forgets it.</small>}</span><button className="btn" onClick={leave}>Log out</button></li></ul></>}
  </div>;
}
