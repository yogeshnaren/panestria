import {memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent, type RefObject} from 'react';
import {flushSync} from 'react-dom';
import {Busy, Denied, Faulted, Refused, json, poll} from './client';
import {exact, exactName, prose} from './visible';
import type {components} from './schema';

type Home = components['schemas']['FleetView'];
type Page = components['schemas']['ThreadPage'];
type Thread = components['schemas']['ThreadSummary'];
type Entry = components['schemas']['ThreadEntry'];
type Asked = components['schemas']['StoredRequest'];
type Agent = Thread['agent'];
const vendor: Record<Agent,string> = {'claude-code':'Claude Code', codex:'Codex', cursor:'Cursor', copilot:'Copilot'};
const SETTLE_MS = 1000;  // After a button has moved. A click then meant what was there before.
const SHOWN_CHARS = 4_000_000;  // A request that is longer blocks the page, so nobody could read it here.
let jumped = -Infinity;  // When this page last scrolled by itself.
const live = (thread: Thread) => ['IDLE','WORKING','NEEDS_YOU','STILL_RUNNING'].includes(thread.state) && !thread.can_start;
const inTurn = (thread: Thread) => live(thread) && ['WORKING','NEEDS_YOU'].includes(thread.state);
const clock = (value: string) => {
  const at = new Date(value), time = at.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
  return at.toDateString()===new Date().toDateString() ? time : `${at.toLocaleDateString()} ${time}`;
};
// A thread is named after the first line of its first message. The server takes no control characters in a name.
const named = (words: string) => [...words.trim().split('\n')[0]!.replace(/\p{C}/gu,' ').trim()].slice(0,200).join('') || 'New thread';
// Enter sends, and Shift+Enter begins a line. Whoever picks a letter with Enter is still writing.
function sends(event: KeyboardEvent<HTMLTextAreaElement>) {
  if(event.key!=='Enter' || event.shiftKey || event.nativeEvent.isComposing) return;
  event.preventDefault(); if(!event.repeat) event.currentTarget.form?.requestSubmit();
}
function says(thread: Thread): string {
  switch(thread.state) {
    case 'IDLE': return 'Ready for your message';
    case 'WORKING': return 'Working';
    case 'NEEDS_YOU': return 'Needs your answer';
    case 'STILL_RUNNING': return 'Finished its turn, but a command it started still runs';
    case 'FAILED': return 'Could not start';
    case 'CLOSED': return thread.started ? 'Ended' : 'Not started yet';
    case 'UNKNOWN': return 'Contact lost. Nobody knows what it finished';
  }
}
const mayRun = (thread: Thread) => !live(thread) && !thread.can_start && ' · its program may still run';
// Whether the buttons in this element have stayed at their place in the page for a second. They move when anything above
// them appears, grows or goes, so their place is measured, and once more at the click.
function useStill(element: RefObject<HTMLElement|null>): [boolean, () => boolean] {
  const [still,setStill] = useState(false), since = useRef(Infinity), place = useRef('');
  const check = useRef(() => {
    const box = element.current?.getBoundingClientRect();
    if(!box) {since.current = Infinity; place.current = ''; return false;}
    const now = [box.left+scrollX,box.top+scrollY,box.width].map(Math.round).join(' ');
    if(now!==place.current) {place.current = now; since.current = performance.now();}
    return performance.now()-Math.max(since.current,jumped) >= SETTLE_MS;
  }).current;
  useLayoutEffect(()=>{
    const look = () => setStill(check()); look();
    const timer = setInterval(look,100);
    return () => clearInterval(timer);
  },[check]);
  return [still,check];
}
const failed = (error: unknown) => error instanceof Refused || error instanceof Busy || error instanceof Faulted
  ? error.message : 'The server gave no clear answer. Look at the thread before you repeat this.';

export function Agents({owner, project, csrf, now, deny}: {owner:string, project:string, csrf:string|null, now:number, deny:(reason:Denied)=>void}) {
  const [home,setHome] = useState<Home|null>(null), [stale,setStale] = useState(false), [closed,setClosed] = useState(false);
  // The opened thread, with the words that begin it when it is new.
  const [opened,setOpened] = useState<{id:string,words?:string}|null>(null), open = opened?.id ?? null, setOpen = (id: string|null) => setOpened(id===null ? null : {id});
  const heading = useRef<HTMLHeadingElement>(null), waiting = useRef<HTMLElement>(null);
  const denyRef = useRef(deny); denyRef.current = deny;
  const paired = useRef(csrf), before = useRef(csrf), homeRef = useRef(home); paired.current = csrf; homeRef.current = home;
  function refused(reason: Denied) {
    setHome(null); setOpen(null); setClosed(true);
    if(paired.current) denyRef.current(reason);
  }
  useEffect(()=>{  // Private text does not stay in a page that the browser keeps for "back".
    const hide = () => flushSync(()=>{setHome(null);setOpen(null);});
    window.addEventListener('pagehide',hide);
    return () => window.removeEventListener('pagehide',hide);
  },[]);
  useEffect(()=>{  // A cookie outlives a reload, so this page can read before it can act.
    const controller = new AbortController(); setClosed(false);
    if(before.current && !csrf) {setHome(null); setOpen(null);}  // After a logout, nothing waits for the server to say so.
    before.current = csrf;
    const read = async () => {
      try {
        const value = await json<Home>('/v1/agents',controller.signal,undefined,undefined,8000,1<<20);
        if(controller.signal.aborted) return;
        if(value.owner_id!==owner || value.project_id!==project || !Array.isArray(value.threads) || !Array.isArray(value.waiting))
          throw new Error('Unconfirmed agents.');
        setHome(value); setStale(false);
      } catch(error) {
        if(controller.signal.aborted) return;
        if(error instanceof Denied) {controller.abort(); refused(error);} else setStale(true);
      }
    };
    void poll(read,controller.signal,()=>homeRef.current?.running || homeRef.current?.may_run ? 2000 : 10000);
    return () => controller.abort();
  },[csrf,owner,project]);
  // A request that goes takes the focus with it. The next key must not start at the top of the page.
  const focused = waiting.current?.contains(document.activeElement);
  useLayoutEffect(()=>{if(focused && document.activeElement===document.body) heading.current?.focus({preventScroll:true});});
  const title = (id: string) => home?.threads.find(thread=>thread.id===id);
  if(closed || !home) return <section aria-label="Agents"><h2>Agents</h2>
    <p role="status">{closed ? 'Enter a code above to see your agents.' : stale ? 'The server did not answer. Trying again…' : 'Reading your threads…'}</p></section>;
  return <section aria-label="Agents"><h2 ref={heading} tabIndex={-1}>Agents</h2>
    <p role="status">{stale ? 'Not confirmed. The server did not answer; trying again…' : `${home.running} of ${home.running_limit} agents running.${home.may_run ? ` ${home.may_run} more ended, but nobody has confirmed that everything they started is gone.` : ''}`}</p>
    {!csrf && <p>You can look, but not act: enter a code above first.</p>}
    {home.waiting.length>0 && <section aria-label="Needs you" ref={waiting}><h3>Needs you ({home.waiting.length}{home.more_waiting && ' and more'})</h3>
      {home.more_waiting && <p>Only the oldest {home.waiting.length} requests are shown. Answer some of them to see the others.</p>}
      {home.waiting.map(request=><Question key={request.id} id={request.id} thread={title(request.thread_id)} csrf={csrf} now={now} deny={refused}
        open={request.thread_id===open ? undefined : ()=>setOpen(request.thread_id)}/>)}</section>}
    {opened ? <OpenThread key={opened.id} id={opened.id} words={opened.words} csrf={csrf} deny={refused} back={()=>setOpen(null)}/> : <>
      <NewThread csrf={csrf} home={home} deny={refused} open={(id,words)=>setOpened({id,words})}/>
      {home.threads.length>0 && <ul className="threads" aria-label="Threads">{home.threads.map(thread=><li key={thread.id} data-thread={thread.id}>
        <button onClick={()=>setOpen(thread.id)}><strong>{prose(thread.title)}</strong>
          <span className="muted">{vendor[thread.agent]} · {says(thread)}{mayRun(thread)} · {clock(thread.changed_at)}</span></button></li>)}</ul>}
      {home.more_threads && <p className="muted">Only the newest {home.threads.length} threads are shown.</p>}</>}
  </section>;
}

// The one field of the home screen: what is written here begins a thread.
function NewThread({csrf, home, deny, open}: {csrf:string|null, home:Home, deny:(reason:Denied)=>void, open:(id:string,words:string)=>void}) {
  const usable = home.agents.filter(agent=>!agent.reason), field = useRef<HTMLTextAreaElement>(null);
  const [agent,setAgent] = useState<Agent|''>(''), [words,setWords] = useState(''), [busy,setBusy] = useState(false), [notice,setNotice] = useState('');
  const chosen = agent || usable[0]?.agent;
  useEffect(()=>{if(csrf && document.activeElement===document.body) field.current?.focus({preventScroll:true});},[csrf]);
  async function create(event: FormEvent) {
    event.preventDefault(); if(!csrf || busy || !chosen || !words.trim()) return; setBusy(true); setNotice('');
    try {open((await json<Thread>('/v1/agents/threads',AbortSignal.timeout(8000),{agent:chosen,title:named(words)},csrf)).id,words);}
    catch(error) {if(error instanceof Denied) deny(error); else setNotice(failed(error)); setBusy(false);}
  }
  if(!usable.length) return <p>No agent can be used on this computer yet.</p>;
  return <form onSubmit={event=>void create(event)} aria-label="New thread">
    <textarea ref={field} aria-label="What should an agent do?" placeholder="What should an agent do?" rows={2} value={words} maxLength={32768}
      onChange={event=>setWords(event.target.value)} onKeyDown={sends}/>
    <div className="actions"><select aria-label="Agent" value={chosen} onChange={event=>setAgent(event.target.value as Agent)}>
        {usable.map(({agent})=><option key={agent} value={agent}>{vendor[agent]}</option>)}</select>
      <button disabled={!csrf || busy || !words.trim()}>Start</button></div>
    {notice && <p role="alert">{notice}</p>}</form>;
}

// One request, complete and as it is. Everything in it was written by the agent.
function Question({id, thread, csrf, now, deny, open}: {id:string, thread:Thread|undefined, csrf:string|null, now:number, deny:(reason:Denied)=>void, open?:()=>void}) {
  const {asked,notice:reading} = useAsked(id,deny);
  const [busy,setBusy] = useState(false), [notice,setNotice] = useState(''), [sent,setSent] = useState<boolean|null>(null);
  const buttons = useRef<HTMLDivElement>(null), [still,check] = useStill(buttons), told = useRef<HTMLParagraphElement>(null);
  const tooLong = useMemo(()=>asked!==null && length(asked)>SHOWN_CHARS,[asked]);
  useLayoutEffect(()=>{if(sent!==null && document.activeElement===document.body) told.current?.focus({preventScroll:true});},[sent]);
  const left = asked ? Date.parse(asked.expires_at)-now : 0;
  async function decide(allow: boolean) {
    if(!csrf || !asked || busy || left<=0 || (allow && tooLong) || !check()) return; setBusy(true); setNotice('');
    try {
      await json(`/v1/agents/requests/${id}/decision`,AbortSignal.timeout(8000),{sha256:asked.sha256,allow},csrf,8000,32<<20);
      setSent(allow);
    } catch(error) {if(error instanceof Denied) deny(error); else setNotice(failed(error));}
    finally {setBusy(false);}
  }
  const wait = !csrf || busy || left<=0 || !still;  // Not `disabled`, which would lose the focus of the keyboard.
  return <article aria-label={`Request of ${thread ? prose(thread.title) : 'a thread'}`} data-request={id}>
    <h4>{thread ? <>{vendor[thread.agent]} · {prose(thread.title)}</> : 'A thread that is not in this list'}</h4>
    {!asked && <p role="status">{reading}</p>}
    {asked && <>{tooLong ? <p><strong>This request is too long to be shown here, so it cannot be allowed.</strong></p> : <Request asked={asked}/>}
      <p className="muted">{left>0 ? `Without an answer in ${Math.max(1,Math.ceil(left/60000))} min, it counts as a no.` : 'Its time is over.'}</p>
      {sent!==null ? <p role="status" ref={told} tabIndex={-1}>{sent ? 'Allowed, once.' : 'Refused.'}</p> :
        <div className="actions" ref={buttons}><button onClick={()=>void decide(false)} aria-disabled={wait}>Refuse</button>
          <button onClick={()=>void decide(true)} aria-disabled={wait || tooLong}>Allow this once</button>
          {open && <button onClick={open}>Open thread</button>}</div>}</>}
    {notice && <p role="alert">{notice}</p>}</article>;
}

function useAsked(id: string|null, deny: (reason:Denied)=>void) {
  const [asked,setAsked] = useState<Asked|null>(null), [notice,setNotice] = useState('Reading the request…');
  const denyRef = useRef(deny); denyRef.current = deny;
  useEffect(()=>{
    if(!id) return;
    const controller = new AbortController();
    const read = async () => {
      try {
        const value = await json<Asked>(`/v1/agents/requests/${id}`,controller.signal,undefined,undefined,30000,32<<20);
        if(value.id!==id || !/^[0-9a-f]{64}$/.test(value.sha256)) throw new Error('Unconfirmed request.');
        setAsked(value); controller.abort();  // It never changes.
      } catch(error) {
        if(controller.signal.aborted) return;
        if(error instanceof Denied) {controller.abort(); denyRef.current(error);}
        else setNotice('The request cannot be shown, so it cannot be answered. Trying again…');
      }
    };
    void poll(read,controller.signal);
    return () => controller.abort();
  },[id]);
  return {asked, notice};
}

const length = ({request}: Asked) => [request.command,request.folder,request.reason,...request.files.flatMap(file=>[file.path,file.diff])]
  .reduce((sum,text)=>sum+exact(text).length,0);
// Text that the owner decides about. When a part of it is out of sight, the page says so.
const Exact = memo(function Exact({text}: {text:string}) {
  const element = useRef<HTMLPreElement>(null), [hidden,setHidden] = useState(false), shown = useMemo(()=>exact(text),[text]);
  useLayoutEffect(()=>{
    const pre = element.current!, look = () => setHidden(pre.scrollHeight>pre.clientHeight+1); look();
    const watch = new ResizeObserver(look); watch.observe(pre);
    return () => watch.disconnect();
  },[shown]);
  return <><pre ref={element} className="exact" tabIndex={hidden ? 0 : undefined}>{shown}</pre>
    {hidden && <p><strong>You see only a part of this: it has {shown.split('\n').length} lines and {shown.length} characters. Scroll in it to read all of it.</strong></p>}</>;
});
const Name = ({text}: {text:string}) => <code className="exact">{exactName(text)}</code>;
const Request = memo(function Request({asked:{request}}: {asked:Asked}) {
  return <>
    {request.kind==='COMMAND' ? <><p>It wants to run a command in <Name text={request.folder}/>:</p>
      <Exact text={request.command}/></> :
      <><p>It wants to change {request.files.length===1 ? 'one file' : `${request.files.length} files`}:</p>
        {request.files.map((file,index)=><div key={index}><p><strong>{{add:'New file',update:'Change',delete:'Delete'}[file.change]}</strong> <Name text={file.path}/>
          {file.replaces_a_file && <strong> · replaces a file that exists</strong>}{file.outside_the_project && <strong> · outside the project</strong>}</p>
          {file.diff && <Exact text={file.diff}/>}</div>)}</>}
    {request.reason && <p>The agent says why. Nobody has checked it: <q className="exact">{exact(request.reason)}</q>{request.reason_shortened && ' (shortened)'}</p>}
    {request.can_leave_agent_sandbox && <p>If you allow it, the agent may run it more than once, and outside the agent's own sandbox.</p>}
  </>;
});

function OpenThread({id, words='', csrf, deny, back}: {id:string, words?:string, csrf:string|null, deny:(reason:Denied)=>void, back:()=>void}) {
  const [page,setPage] = useState<Page|null>(null), [older,setOlder] = useState<Entry[]>([]), [before,setBefore] = useState<number|null|undefined>(undefined);
  const [stale,setStale] = useState(false), [busy,setBusy] = useState(false), [stopping,setStopping] = useState(false), [notice,setNotice] = useState('');
  // A message whose answer was lost. Whoever repeats it sends the same one again, also when the agent works by now.
  const [text,setText] = useState(words), begun = useRef(!words), lost = useRef<{order_id:string,kind:string,text:string}|null>(null);
  const heading = useRef<HTMLHeadingElement>(null), oldest = useRef(before); oldest.current = before;
  const denyRef = useRef(deny), pageRef = useRef(page), olderRef = useRef(older); denyRef.current = deny; pageRef.current = page; olderRef.current = older;
  const read = (path: string, signal: AbortSignal) => json<Page>(`/v1/agents/threads/${id}${path}`,signal,undefined,undefined,8000,4<<20);
  useEffect(()=>{
    const controller = new AbortController();
    void poll(async () => {
      try {
        const value = await read('',controller.signal);
        if(controller.signal.aborted) return;
        if(value.thread.id!==id || !Array.isArray(value.entries)) throw new Error('Unconfirmed thread.');
        // What the last page showed and this one does not is older now.
        const first = value.entries[0]?.seq ?? 0, known = pageRef.current;
        setOlder(prior=>{
          const gone = [...prior,...(known?.entries ?? [])].filter(entry=>entry.seq<first), last = gone.at(-1)?.seq;
          return last===undefined || last===first-1 ? gone : [];  // With a gap, start again from this page.
        });
        if(!known || (known.entries.at(-1)?.seq ?? 0) < first-1) setBefore(value.before);
        setPage(value); setStale(false);
        // What was open when it left the page may be answered or delivered by now.
        const left = [...olderRef.current,...(known?.entries ?? [])].filter(entry=>entry.seq<first && unsettled(entry)).at(-1);
        if(left) {
          const again = await read(`?before=${left.seq+1}`,controller.signal);
          if(!controller.signal.aborted) setOlder(prior=>prior.map(entry=>again.entries.find(({seq})=>seq===entry.seq) ?? entry));
        }
      } catch(error) {
        if(controller.signal.aborted) return;
        if(error instanceof Denied) {controller.abort(); denyRef.current(error);} else setStale(true);
      }
    },controller.signal,()=>pageRef.current && live(pageRef.current.thread) ? 2000 : 10000);
    return () => controller.abort();
  },[id]);
  const opened = page!==null, form = useRef<HTMLFormElement>(null);
  useEffect(()=>{if(opened) {jumped = performance.now(); heading.current?.focus();}},[opened]);  // It can be far below the button.
  // A stop does not wait for a message that is still on its way.
  async function act(work: () => Promise<unknown>, [wait,setWait]: [boolean,(value:boolean)=>void] = [busy,setBusy]) {
    if(!csrf || wait) return; setWait(true); setNotice('');
    try {await work();} catch(error) {if(error instanceof Denied) deny(error); else setNotice(failed(error));}
    finally {setWait(false);}
  }
  const post = (path: string, body: object) => json<Thread>(`/v1/agents/threads/${id}/${path}`,AbortSignal.timeout(15000),body,csrf ?? undefined,15000);
  const start = () => post('run',{});
  const stop = (kind: 'INTERRUPT'|'CLOSE') => void act(()=>post('orders',{order_id:crypto.randomUUID(),kind,text:''}),[stopping,setStopping]);
  async function send(words: string, running: boolean, kind: string) {
    if(lost.current?.text===words) {
      try {await post('orders',lost.current); lost.current = null; return;}
      catch(error) {if(!(error instanceof Refused)) throw error; lost.current = null; if(error.code!=='thread_not_running') throw error;}
    }
    if(!running) await start();
    const order = {order_id:crypto.randomUUID(),kind,text:words};
    try {await post('orders',order); lost.current = null;}
    catch(error) {lost.current = error instanceof Refused || error instanceof Busy || error instanceof Denied ? null : order; throw error;}
  }
  const showOlder = () => void act(async () => {
    const value = await read(`?before=${before}`,AbortSignal.timeout(8000));
    if(oldest.current!==before) return;  // The history went on without it, and it does not fit any more.
    setOlder(prior=>[...value.entries,...prior]); setBefore(value.before);
  });
  // The first message of a new thread, once. When it fails, it stays in the field.
  useEffect(()=>{if(opened && !begun.current) {begun.current = true; form.current?.requestSubmit();}},[opened]);
  const all = <button className="link" onClick={back}>← All threads</button>;
  if(!page) return <section aria-label="Open thread">{all}<p role="status">{stale ? 'The server did not answer. Trying again…' : 'Reading the thread…'}</p></section>;
  const {thread} = page, running = live(thread), entries = [...older,...page.entries];
  return <section aria-label="Open thread">{all}<h3 ref={heading} tabIndex={-1}>{prose(thread.title)}</h3>
    <p role="status" className="muted">{vendor[thread.agent]} · {says(thread)}{stale ? ' · not confirmed' : ''}</p>
    {!running && !thread.can_start && <p>Its last program is not confirmed as gone yet. Panestria keeps looking, and it can start again after that.</p>}
    {before!=null && <button onClick={showOlder} disabled={busy}>Show older entries</button>}
    <ol className="history" aria-label="History">{entries.map(entry=><li key={entry.seq} data-seq={entry.seq}><Line entry={entry} deny={deny}/></li>)}</ol>
    {page.waiting_orders.length>0 && <ul aria-label="Not delivered yet">{page.waiting_orders.map(order=><li key={order.id}>
      Waiting for the agent: {order.text ? <pre className="prose">{prose(order.text)}</pre> : order.kind==='CLOSE' ? 'end the program' : 'stop the turn'}</li>)}</ul>}
    <form ref={form} onSubmit={event=>{event.preventDefault(); void act(async () => {
        const words = text; if(!words.trim()) return;
        await send(words,running,running && inTurn(thread) ? 'STEER' : 'MESSAGE');
        setText(now=>now===words ? '' : now);  // Something else may have been written in the meantime.
      });}}>
      <label htmlFor="agent-message">{running ? inTurn(thread) ? 'Add something to what it is doing' : 'Your message' : thread.started ? 'Your message. It starts the agent again, with what it remembers of this thread' : 'Your message. It starts the agent'}</label>
      <textarea id="agent-message" rows={2} value={text} maxLength={32768} onChange={event=>setText(event.target.value)} onKeyDown={sends}/>
      <div className="actions"><button disabled={!csrf || busy || !text.trim() || (!running && !thread.can_start)}>{running ? 'Send' : 'Start and send'}</button>
        {inTurn(thread) && <button type="button" disabled={!csrf || stopping} onClick={()=>stop('INTERRUPT')}>Stop this turn</button>}
        {running && <button type="button" disabled={!csrf || stopping} onClick={()=>stop('CLOSE')}>End the program</button>}</div>
    </form>
    {notice && <p role="alert">{notice}</p>}
  </section>;
}

const answer = {WAITING:'It waits for your answer.',ALLOWED:'You allowed it, once.',REFUSED:'You refused it.',WITHDRAWN:'No answer counted.'};
const unsent: Record<string,string> = {stopped:'not delivered, because your stop came first',run_ended:'not delivered, because the program ended'};
const outcome = {DONE:'Finished its turn.',INTERRUPTED:'The turn was stopped.',FAILED:'The turn failed.',SIGN_IN_NEEDED:'The agent is not signed in.',LIMIT_REACHED:'The limit of your subscription is reached.'};
const unsettled = (entry: Entry) => entry.request_state==='WAITING' || entry.order_state==='TAKEN' || entry.order_state==='WAITING';
function Line({entry, deny}: {entry:Entry, deny:(reason:Denied)=>void}) {
  const [shown,setShown] = useState(false), {asked,notice} = useAsked(shown ? entry.request_id ?? null : null,deny);
  const at = <span className="muted"> · {clock(entry.at)}</span>;
  if(entry.order) {
    const state = {DONE:'',WAITING:'',TAKEN:' · being delivered',REFUSED:` · ${unsent[entry.order_reason ?? ''] ?? `the agent refused it (${prose(entry.order_reason ?? 'no reason')})`}`,UNKNOWN:' · nobody knows whether it arrived. It is not sent again'}[entry.order_state ?? 'DONE'];
    if(entry.order==='INTERRUPT' || entry.order==='CLOSE') return <p>You {entry.order==='CLOSE' ? 'ended the program' : 'stopped the turn'}{state}{at}</p>;
    return <><p><strong>You</strong>{state}{at}</p><pre className="prose">{prose(entry.text)}</pre></>;
  }
  const event = entry.event; if(!event) return null;
  const text = prose(event.text), cut = event.shortened ? ' (shortened)' : '';
  switch(event.kind) {
    case 'MESSAGE': return <><p><strong>Agent</strong>{cut}{at}</p><pre className="prose">{text}</pre></>;
    case 'COMMAND': return <details><summary>Ran a command{event.exit_code==null ? '' : ` · exit code ${event.exit_code}`}{cut}{at}</summary><Exact text={event.text}/></details>;
    case 'FILES': return <details><summary>Files: {event.files.length || 'none named'} · {text}{cut}{at}</summary><ul>{event.files.map((file,index)=><li key={index}><Name text={file}/></li>)}</ul></details>;
    case 'REQUEST': return <><p>Asked for your permission. {entry.request_state && answer[entry.request_state]}{at}</p>
      {entry.request_id && <button onClick={()=>setShown(!shown)} aria-expanded={shown}>{shown ? 'Hide what it asked' : 'Show what it asked'}</button>}
      {shown && (asked ? <Request asked={asked}/> : <p role="status">{notice}</p>)}</>;
    case 'REQUEST_CLOSED': case 'TURN_STARTED': return null;  // The request and the state of the thread say so already.
    case 'TURN_ENDED': return <><p>{event.result ? outcome[event.result] : 'The turn ended.'}{event.still_running>0 && ` ${event.still_running} of its commands still run.`}{at}</p>{text && <pre className="prose">{text}</pre>}</>;
    case 'STOPPED': return <p>The program ended ({text}).{at}</p>;
    case 'NOTICE': return <p className="muted">Note: {text}{cut}{at}</p>;
  }
}
