import {memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject} from 'react';
import {NEW, inTurn, live, phone, vendor, type Asked, type Entry, type Fleet, type Thread} from './fleet';
import {Arrow, project, sends, useNow, whyNot} from './Home';
import {useSteady} from './steady';
import {exact, exactName, hides, line, prose} from './visible';

const SHOWN_CHARS = 400_000;  // Of one question. What is longer blocks the page, so nobody could read it here.

// One piece of work: what the AI asks, or the conversation with it.
type Next = {id:string, title:string};
export function Work({fleet, id, close, code, next, show}: {fleet:Fleet, id:string, close:()=>void, code:ReactNode, next:Next|null, show:(id:string,keyboard?:boolean)=>void}) {
  useEffect(()=>fleet.follow(id),[fleet,id]);
  const thread = fleet.thread(id), begun = fleet.begun().find(one=>one.id===id), history = fleet.history(id), root = useRef<HTMLDivElement>(null), field = useRef<HTMLTextAreaElement>(null);
  const waits = fleet.asks(id);
  // A question takes the page, but not from an owner who writes something else. Then a line says that it is there until
  // they open it.
  const [looking,setLooking] = useState<string|null>(null), opened = useRef(false);
  useLayoutEffect(()=>{
    const writes = fleet.about(id)!==waits && (opened.current ? fleet.writing(id) : fleet.draft(id)!==''); opened.current = true;
    if(looking!==waits) setLooking(waits && writes ? null : waits);
  },[fleet,id,waits,looking]);
  // What had the focus may be gone now. The next key must not start at the top of the page, and whoever wrote about a
  // question that is over goes on writing in the conversation.
  const at = document.activeElement, held = root.current?.contains(at), wrote = held && at instanceof HTMLTextAreaElement ? at.selectionEnd : null;
  useLayoutEffect(()=>{
    if(!held || document.activeElement!==document.body) return;
    const next = wrote===null ? null : root.current?.querySelector<HTMLTextAreaElement>('.bar[data-talk] textarea');
    if(next && !next.disabled) {next.focus({preventScroll:true}); next.setSelectionRange(wrote,wrote);} else root.current?.querySelector<HTMLElement>('h1')?.focus({preventScroll:true});
  });
  const title = thread?.title ?? begun?.title, agent = thread?.agent ?? begun?.agent;
  if(title===undefined || !agent) return <div><h1 tabIndex={-1}>This work is not here</h1><p>{history.stale ? 'Panestria does not answer. Trying again…' : 'One moment…'}</p></div>;
  const name = vendor[agent], wrong = fleet.wrong(id);
  const told = wrong.length>0 && <p className="banner bad" role="alert"><span>{wrong.map(({text})=>text).join(' ')}</span> <button className="btn" onClick={()=>fleet.understood(id)}>OK</button></p>;
  if(waits && looking===waits) return <div ref={root}>{told}<Question key={waits} fleet={fleet} id={waits} thread={id} name={name} title={line(title)} code={code} adds={thread?.can_add ?? false}
    before={<details className="part"><summary>What {name} did before</summary><History fleet={fleet} id={id} name={name}/></details>}/></div>;
  return <div ref={root} className="talk"><Talk fleet={fleet} id={id} name={name} title={line(title)} thread={thread} folder={thread ? thread.folder : begun!.folder} field={field} close={close} code={code}
    banner={<>{told}{waits ? <p className="banner" role="status">{name} waits for your permission. <button className="link" onClick={()=>setLooking(waits)}>Look at it</button></p> :
      fleet.note?.thread===id && <Answered text={fleet.note.text} rest={!next && !told} next={next} show={show} close={close}/>}</>}/></div>;
}
// After an answer, the next question is one key away.
function Answered({text, rest, next, show, close}: {text:string, rest:boolean, next:Next|null, show:(id:string,keyboard?:boolean)=>void, close:()=>void}) {
  const button = useRef<HTMLButtonElement>(null);
  useEffect(()=>{const at = document.activeElement; if(!at || at===document.body || at.tagName==='H1') button.current?.focus({preventScroll:true});},[]);
  return <p className="banner" role="status"><span>{text}{rest && ' Nothing else needs you.'}</span> {next ? <button ref={button} className="btn main" onClick={event=>show(next.id,event.detail===0)}>Next: {next.title}</button> :
    <button ref={button} className="btn" onClick={close}>All work</button>}</p>;
}

// ---- One question, complete and as it is. Everything in it was written by the AI. ----
function Question({fleet, id, thread, name, title, code, adds, before}: {fleet:Fleet, id:string, thread:string, name:string, title:string, code:ReactNode, adds:boolean, before:ReactNode}) {
  useEffect(()=>fleet.ask(id),[fleet,id]);
  const now = useNow(1000), asked = fleet.asked.get(id), answer = fleet.answers.get(id), request = asked?.request, stop = asked && fleet.stops.get(asked.thread_id);
  const text = useRef<HTMLDivElement>(null), buttons = useRef<HTMLDivElement>(null), {still,whole,fits,counts,seen} = useSteady(buttons,text,asked ? id : '');
  const tooLong = useMemo(()=>asked!==undefined && length(asked)>SHOWN_CHARS,[asked]);
  const left = asked ? Date.parse(asked.expires_at)-now : 0, open = Boolean(fleet.csrf && asked && left>0 && answer?.state!=='sending' && answer?.state!=='done');
  const decide = (allow: boolean, event: {timeStamp:number}) => {if(open && asked && !(allow && tooLong) && counts(event,allow)) fleet.answer(asked,allow);};
  // The keys for yes. Not when they could mean something else: on another button, in a field, or after the owner has
  // begun to write what should happen instead.
  const keys = (event: KeyboardEvent) => {
    if(event.key!=='Enter' || !(event.ctrlKey || event.metaKey) || event.repeat || words || (event.target as HTMLElement).closest('input,textarea,select,summary,a,button:not([data-allow])')) return;
    event.preventDefault(); decide(true,event);
  };
  const latest = useRef(keys); latest.current = keys;
  // A no with words. They are for the question that was there while the owner wrote, not for one that has just appeared.
  const words = fleet.draft(thread), shown = useRef(Infinity);
  useEffect(()=>{if(asked) shown.current = performance.now();},[asked]);
  const instead = (event: {timeStamp:number}) => {if(open && asked && words.trim() && event.timeStamp-shown.current>=1000) fleet.answer(asked,false,words);};
  useEffect(()=>{
    const key = (event: KeyboardEvent) => latest.current(event);
    window.addEventListener('keydown',key); return () => window.removeEventListener('keydown',key);
  },[]);
  const goOn = () => {
    const page = text.current!.closest('[data-scrolls]')!, box = text.current!.getBoundingClientRect();
    page.scrollBy({top:box.top+seen()-page.getBoundingClientRect().top-48});
  };
  const files = request?.files.length ?? 0;
  return <div className="question" data-request={id}>
    <h1 tabIndex={-1}>{!request ? `${name} asks you something` : request.kind==='COMMAND' ? `May ${name} run this command?` : `May ${name} change ${files===1 ? 'this file' : `these ${files} files`}?`}</h1>
    <p className="lead">{name} needs it for “{title}”.{left>0 && ` You have ${Math.max(1,Math.ceil(left/60000))} min to answer. Without an answer, it is not allowed.`}</p>
    {!asked ? <p role="status">{fleet.stale ? 'Panestria does not answer, so the question cannot be shown. Trying again…' : 'One moment…'}</p> : <>
      <div ref={text}>{tooLong ? <p className="part"><strong>This is too long to be shown here, so it cannot be allowed.</strong></p> : <Request asked={asked} name={name}/>}</div>
      <div className="bar" data-bar>
        {code}{phone ? left<=0 && <p className="small soft">Its time is over. That counted as a no.</p> : <>
        <p className="why small soft">{!fleet.csrf ? 'Then you can answer.' : left<=0 ? 'Its time is over. That counted as a no.' :
          !whole && !tooLong && !fits ? 'You see only a part of it. Make the page smaller again, until all of it fits in the window.' :
          !whole && !tooLong ? <>There is more below. You can allow it when you have seen all of it. <button className="link" data-again onClick={goOn}>Show more</button></> :
          adds ? `Not sure? Choose “Don't allow”, or say what ${name} should do instead.` : `Not sure? Choose “Don't allow”. ${name} is told, and you can write to it when it has finished.`}</p>
        {answer?.state==='failed' && <p role="alert">{answer.error}</p>}
        <div className="acts" ref={buttons}>
          <button className="btn" data-allow data-steady onClick={event=>decide(true,event.nativeEvent)} aria-disabled={!open || tooLong || !still || !whole} aria-keyshortcuts="Control+Enter" title="Ctrl + Enter">Allow this</button>
          <button className="btn" data-steady onClick={event=>decide(false,event.nativeEvent)} aria-disabled={!open || !still}>Don't allow</button></div>
        {adds && fleet.csrf && left>0 && <form onSubmit={event=>{event.preventDefault(); instead(event.nativeEvent);}}><div className="field">
          <textarea rows={1} aria-label={`Say what ${name} should do instead`} placeholder={`Say what ${name} should do instead`} value={words} maxLength={32768}
            onChange={event=>fleet.write(thread,event.target.value,id)} onKeyDown={event=>sends(event,()=>instead(event.nativeEvent))}/>
          <button className="go wide" disabled={!open || !words.trim()}>Don't allow, and send</button></div></form>}
        {stop && <p role="alert">{stop}</p>}
        <p className="small soft">{fleet.csrf && <button className="link" aria-disabled={stop===''} onClick={()=>fleet.stop(asked.thread_id,'INTERRUPT')}>{stop==='' ? 'Stopping…' : 'Stop this work'}</button>}</p></>}</div></>}
    {before}
  </div>;
}
const texts = ({request}: Asked) => [request.command,request.folder,request.reason,...request.files.flatMap(file=>[file.path,file.diff])];
const parts = (text: string) => text.replace(/\n$/,'').split('\n');
// A line costs as much as forty letters: a page with very many of them stands still, too.
const length = (asked: Asked) => texts(asked).reduce((sum,text)=>sum+exact(text).length+40*parts(text).length,0);
const lines = (text: string) => {const found = parts(text).length; return found>1 ? `, ${found} lines` : '';};
// A long line goes on below itself, and must not look like the next one, nor the next one like a part of it. So the lines
// of a command or a new file have numbers. In a change the signs do the same. What goes on is set in.
const Exact = memo(function Exact({text}: {text:string}) {
  const found = parts(exact(text));
  return <pre className="exact lines" data-numbers={found.length>1 ? String(found.length).length : undefined}>{found.map((line,index)=><span key={index} data-line={index+1}>{line+'\n'}</span>)}</pre>;
});
// A new file has no signs, so it gets no colours.
const Diff = memo(function Diff({text}: {text:string}) {
  return <pre className="exact lines">{parts(exact(text)).map((line,index)=><span key={index} data-sign={/^[+-]/.exec(line)?.[0] ?? ''}>{line+'\n'}</span>)}</pre>;
});
const Name = ({text}: {text:string}) => <code className="exact">{exactName(text)}</code>;
const change = {add:'New file',update:'Change',delete:'Delete'};
const Request = memo(function Request({asked, name}: {asked:Asked, name:string}) {
  const {request} = asked;
  return <>
    {texts(asked).some(hides) && <p className="part warn">Careful: this has characters that you would not see. They are written out here, like ⟨U+202E⟩. They can make a text look harmless.</p>}
    {request.kind==='COMMAND' ? <div className="part"><h2>The command, exactly{lines(request.command)}</h2><Exact text={request.command}/>
        <p className="small soft">{request.folder_is_told ? 'In the folder ' : `${name} does not say in which folder it runs. The project is `}<Name text={request.folder}/></p></div> :
      request.files.map((file,index)=><div key={index} className="part"><h2>{change[file.change]}{file.diff && (lines(file.diff) || ', 1 line')}</h2><p><Name text={file.path}/></p>
        {file.replaces_a_file && <p><strong>It replaces a file that is there already.</strong></p>}{file.outside_the_project && <p><strong>It is outside the project.</strong></p>}
        {!file.diff && file.change!=='delete' && <p><strong>{name} does not say what it writes there.</strong></p>}
        {file.diff && (file.change==='update' ? <Diff text={file.diff}/> : <Exact text={file.diff}/>)}</div>)}
    {request.reason && <div className="part"><h2>What {name} says about it</h2><div className="says"><p className="exact">{exact(request.reason)}</p></div>
      <p className="small soft">{request.reason_shortened && 'It said more than this. '}Nobody has checked that this is true.</p></div>}
    {request.can_leave_agent_sandbox && <p className="part">If you allow this, {name} may run it more than once, and the safety limits of {name} itself may not apply to it.</p>}
  </>;
});

// ---- The conversation ----
function state(thread: Thread|undefined, name: string, where: string, gone = false): string {
  if(!thread) return `Panestria copies ${where} for ${name} first. That can take some seconds.`;
  if(gone && !live(thread) && thread.folder!==null) return `The files of this work were deleted, so it cannot go on. Start new work instead.`;
  const runs = !live(thread) && !thread.can_start && thread.started ? ` Its last program may still run. Panestria keeps looking, and it can go on after that.` : '';
  switch(thread.state) {
    case 'IDLE': return thread.events ? `${name} has finished its turn in ${where}.` : `${name} is ready in ${where}.`;
    case 'WORKING': return `${name} is working in ${where}.`;
    case 'NEEDS_YOU': return `${name} waits for your permission.`;
    case 'STILL_RUNNING': return `${name} has finished its turn, but a command that it started still runs.`;
    case 'FAILED': return `${name} could not start.${runs}`;
    case 'CLOSED': return thread.folder===null ? 'This work is from before work had a project, so it cannot go on.' : `${thread.started ? `It is closed.${phone ? '' : ' Write to go on where it stopped.'}` : `It has not started yet.${phone ? '' : ' Write to start it.'}`}${runs}`;
    case 'UNKNOWN': return `Contact with ${name} was lost, and nobody knows what it finished.${runs}`;
  }
}
// Nothing brings them back, and finished work can be in them. So it says what goes, and asks once more.
function Files({fleet, id, name}: {fleet:Fleet, id:string, name:string}) {
  const [asks,setAsks] = useState(false), [kept,setKept] = useState(false), [doing,setDoing] = useState(false), [wrong,setWrong] = useState('');
  const go = async () => {if(doing || !fleet.csrf) return; setDoing(true); setWrong(''); setWrong(await fleet.deleteFiles(id)); setDoing(false);};
  return <li className={asks ? 'asks' : undefined}><span>Delete the files of this work<small>{asks ? `This deletes the copy of your project that ${name} worked in, with every change that you have not taken out of it, and what ${name} remembers. Nobody can bring it back. Your own project and this conversation stay.` : `It frees the space of the copy. After that, ${name} cannot go on where it stopped.`}</small>
      {wrong && <small role="alert">{wrong}</small>}</span>
    {asks ? <span className="acts"><button className="btn stop" aria-disabled={doing || !fleet.csrf} onClick={()=>void go()}>{doing ? 'Deleting…' : 'Delete them'}</button><button className="btn" autoFocus disabled={doing} onClick={()=>{setAsks(false); setKept(true); setWrong('');}}>Keep them</button></span> :
      <button className="btn" autoFocus={kept} aria-disabled={!fleet.csrf} onClick={()=>{if(fleet.csrf) setAsks(true);}}>Delete…</button>}</li>;
}
function Talk({fleet, id, name, title, thread, folder, field, close, code, banner}: {fleet:Fleet, id:string, name:string, title:string, thread:Thread|undefined, folder:string|null,
  field:RefObject<HTMLTextAreaElement|null>, close:()=>void, code:ReactNode, banner:ReactNode}) {
  const {page,stale} = fleet.history(id), words = fleet.draft(id), stop = fleet.stops.get(id), where = project(folder), top = useRef<HTMLDivElement>(null);
  const works = thread!==undefined && inTurn(thread), deaf = works && !thread.can_add, gone = page?.files==='GONE' || page?.files==='PART';
  const there = new Set([...(page?.entries ?? []).map(({order_id})=>order_id),...(page?.waiting_orders ?? []).map(order=>order.id)]);
  const mine = fleet.messages(id).filter(message=>!there.has(message.id)), failed = mine.filter(({state})=>state==='failed'), sending = mine.some(({state})=>state==='sending');
  // The newest is at the bottom. It stays in view as long as the owner has not scrolled away from it.
  const bottom = useRef(true), seq = page?.entries.at(-1)?.seq, first = fleet.history(id).older[0]?.seq ?? page?.entries[0]?.seq, height = useRef(0);
  useEffect(()=>{
    const scroller = top.current!.closest('[data-scrolls]')!, scrolled = () => {bottom.current = scroller.scrollHeight-scroller.scrollTop-scroller.clientHeight<48;};
    scroller.addEventListener('scroll',scrolled); return () => scroller.removeEventListener('scroll',scrolled);
  },[]);
  // Whoever comes back sees where the new part begins, and the page opens there.
  const [since,setSince] = useState(()=>fleet.looked(id)), marked = useRef(false);
  useEffect(()=>{
    const back = () => {if(!document.hidden) {marked.current = false; setSince(fleet.looked(id));}};
    document.addEventListener('visibilitychange',back); return () => document.removeEventListener('visibilitychange',back);
  },[fleet,id]);
  useLayoutEffect(()=>{
    const scroller = top.current!.closest('[data-scrolls]')!, mark = marked.current ? null : scroller.querySelector('.since');
    if(mark) {marked.current = true; scroller.scrollTop += mark.getBoundingClientRect().top-top.current!.getBoundingClientRect().bottom-8;}
    else if(bottom.current) scroller.scrollTop = scroller.scrollHeight;
  },[seq,mine.length,page===null,since]);
  useEffect(()=>{if(seq!==undefined && !document.hidden) fleet.look(id,seq);},[fleet,id,seq,since]);
  const before = useRef(first);
  useLayoutEffect(()=>{  // What is added above does not move what the owner reads.
    const scroller = top.current!.closest('[data-scrolls]')!;
    if(before.current!==undefined && first!==undefined && first<before.current && !bottom.current) scroller.scrollTop = scroller.scrollHeight-height.current;
    before.current = first; height.current = scroller.scrollHeight-scroller.scrollTop;
  });
  const send = () => {if(!fleet.csrf || !words.trim() || deaf || gone) return; fleet.write(id,''); bottom.current = true; fleet.say(id,words);};
  // New work goes back into the field for new work, with its AI and its project. Not when other new work is written there.
  const isNew = fleet.begun().find(one=>one.id===id && !one.made), taken = isNew!==undefined && fleet.draft(NEW).trim()!=='';
  const takeBack = () => {
    const back = taken ? '' : fleet.takeBack(id); if(!back) return;
    const to = isNew ? NEW : id, draft = fleet.draft(id); if(isNew) fleet.write(id,'');  // Its field goes with it.
    if(isNew) fleet.choose({agent:isNew.agent,folder:'',typed:isNew.folder});
    fleet.write(to,draft.trim() ? `${back}\n\n${draft}` : back); if(isNew) close(); else field.current?.focus();
  };
  return <>
    <header ref={top}><h1 tabIndex={-1}>{title}</h1><div className="doing"><p className="state">{(works || (sending && !failed.length)) && <i className="busy" aria-hidden="true"/>}{state(thread,name,where,gone)}{stale && ' Panestria does not answer now, so this may be old.'}</p>
        {works && !phone && <button className="btn stop" aria-disabled={!fleet.csrf || stop===''} onClick={()=>{if(fleet.csrf) fleet.stop(id,'INTERRUPT');}}>{stop==='' ? 'Stopping…' : 'Stop'}</button>}</div>
      {stop && <p role="alert">{stop}</p>}
      <details name="more"><summary className="small">About this work</summary><ul className="box small">
        <li><span>Project</span><small>{folder ? exactName(folder) : 'Not known'}</small></li><li><span>AI</span><small>{name}. It works in a copy, not in your folder</small></li>
        {thread && <li><span>Begun</span><small>{new Date(thread.created_at).toLocaleString()}</small></li>}
        {thread && live(thread) && !phone && <li><span>Close {name}<small>It gives its place to other work. You can write again at any time, and it goes on.</small></span>
          <button className="btn" aria-disabled={!fleet.csrf || stop===''} onClick={()=>{if(fleet.csrf) fleet.stop(id,'CLOSE');}}>Close</button></li>}
        {thread?.can_start && (page?.files==='HERE' || page?.files==='PART') && !phone && <Files fleet={fleet} id={id} name={name}/>}</ul></details>
      {banner}{!gone && <NotSeen fleet={fleet} id={id} name={name}/>}</header>
    <History fleet={fleet} id={id} name={name} since={since}/>
    {mine.length>0 && <ol className="history" aria-label="On its way">{mine.map(message=><li key={message.id}><Yours text={message.text} note={{waiting:message.after ? 'It is sent when your “no” has arrived' : fleet.halting(id) && !sending ? 'It is sent when your stop has arrived' : 'Waits for the message before it',sending:'Sending…',sent:'Sent',failed:'Not sent'}[message.state]}/></li>)}</ol>}
    {failed.length>0 && <div className="failed" role="alert"><p>{failed[0]!.error}</p><p className="acts"><button className="btn main" aria-disabled={!fleet.csrf} onClick={()=>{if(fleet.csrf) fleet.retry(id);}}>Try again</button>
      <button className="btn" aria-disabled={taken} onClick={takeBack}>Change it</button></p>{taken && <p className="small soft">You are writing other new work. Start it or remove its words first, then you can change this.</p>}</div>}
    <div className="bar" data-talk>
      {code}{!phone && <>
      {deaf && <p className="small soft">{name} takes no message while it works. Wait until it has finished, or stop it.</p>}
      <form onSubmit={event=>{event.preventDefault(); send();}}>
        <div className="field"><textarea ref={field} rows={1} aria-label={`Write to ${name}`} placeholder={`Write to ${name}`} value={words} maxLength={32768} disabled={folder===null || gone}
            onChange={event=>fleet.write(id,event.target.value)} onKeyDown={event=>sends(event,send)}/>
          <button className="go" aria-label="Send" disabled={!fleet.csrf || !words.trim() || deaf || gone}><Arrow/></button></div></form></>}</div>
  </>;
}

// The agent works in a copy of the last commit. Whoever has just changed a file would expect that it is in there. The
// names are those of the moment at which the work was begun: the owner can have committed them since. Only one of the two
// parts above the history is open, so that the buttons of both can be reached.
function NotSeen({fleet, id, name}: {fleet:Fleet, id:string, name:string}) {
  const unseen = fleet.unseen(id); if(!unseen) return null; const {files,more} = unseen;
  return <details name="more" className="warn small unseen"><summary>{files ? 'Some of your changes were not committed' : `${name} may not see all of your changes`}</summary>
    <div className="inside"><p>{name} works in a copy of your project, made from a commit. {files ? `When you began this, these changes were not committed${more ? ', and there were more' : ''}:` : 'Panestria could not find out whether you had changes that were not committed.'}</p>
      {files && <ul>{files.map((file,at)=><li key={at}>{exactName(file)}</li>)}</ul>}
      <p>If {name} needs {files ? 'one of them' : 'such a change'} and does not have it, commit it, and start this again as new work.</p></div>
    <button className="link" onClick={()=>fleet.seen(id)}>OK</button></details>;
}

// ---- What happened ----
type Block = {work:Entry[]}|{entry:Entry};
const isWork = ({event}: Entry) => event!==null && event!==undefined && ['COMMAND','FILES','NOTICE'].includes(event.kind);
const silent = ({event}: Entry) => event!==null && event!==undefined && (event.kind==='REQUEST_CLOSED' || event.kind==='TURN_STARTED' || (event.kind==='TURN_ENDED' && event.result==='DONE' && !event.still_running && !event.text));
function History({fleet, id, name, since=null}: {fleet:Fleet, id:string, name:string, since?:number|null}) {
  const {page,older,before,loading} = fleet.history(id);
  const blocks = useMemo(()=>{
    const found: Block[] = [];
    for(const entry of [...older,...(page?.entries ?? [])]) {
      if(silent(entry)) continue;
      const last = found.at(-1);
      if(isWork(entry)) {if(last && 'work' in last && !(since!==null && last.work[0]!.seq<=since && entry.seq>since)) last.work.push(entry); else found.push({work:[entry]});} else found.push({entry});
    }
    return found;
  },[older,page,since]);
  if(!page) return null;
  const from = (block: Block) => 'work' in block ? block.work[0]!.seq : block.entry.seq, fresh = since===null ? undefined : blocks.find((block,at)=>at>0 && from(block)>since);
  return <>{before!==null && <p className="earlier"><button className="link" data-again onClick={()=>void fleet.earlier(id)} disabled={loading}>{loading ? 'One moment…' : 'Show what was before'}</button></p>}
    <ol className="history" aria-label="What happened">{blocks.map(block=><li key={'work' in block ? `w${from(block)}` : from(block)} data-seq={'work' in block ? undefined : from(block)}>
      {block===fresh && <p className="since small">New since you last looked</p>}
      {'work' in block ? <Steps work={block.work} name={name}/> : <Line fleet={fleet} thread={id} entry={block.entry} name={name}/>}</li>)}
      {page.waiting_orders.map(order=><li key={order.id}>{order.text ? <Yours text={order.text} note={`Waits for ${name}`}/> : <p className="small soft">{order.kind==='CLOSE' ? `You close ${name}…` : 'You stop it…'}</p>}</li>)}</ol></>;
}
const Yours = ({text, note, children}: {text:string, note?:string, children?:ReactNode}) => <div className="yours"><b className="quiet">You: </b><p>{prose(text)}</p>{note && <small>{note}{children}</small>}</div>;
const count = (number: number, one: string, more: string) => number===1 ? `1 ${one}` : `${number} ${more}`;
// Commands and files in between are one line. Whoever wants to see them opens it.
const Steps = memo(function Steps({work, name}: {work:Entry[], name:string}) {
  const commands = work.filter(({event})=>event!.kind==='COMMAND'), changes = work.filter(({event})=>event!.kind==='FILES');
  const notes = work.filter(({event})=>event!.kind==='NOTICE'), bad = commands.filter(({event})=>event!.exit_code).length;
  const files = (done: boolean) => {const some = changes.filter(({event})=>(event!.text==='completed')===done); return new Set(some.flatMap(({event})=>event!.files)).size || some.length;};
  const said = [commands.length ? `ran ${count(commands.length,'command','commands')}${bad ? ` (${bad} failed)` : ''}` : '',files(true) ? `changed ${count(files(true),'file','files')}` : '',files(false) ? `did not get to change ${count(files(false),'file','files')}` : ''].filter(Boolean).join(', ').replace(/, ([^,]*)$/,' and $1');
  return <details className="steps"><summary className="small">{said ? `${name} ${said}` : count(notes.length,'note','notes')}</summary>{work.map(({seq,event})=><div key={seq} data-seq={seq}>
    {event!.kind==='COMMAND' ? <><pre className="exact">{exact(event!.text)}</pre>{(event!.exit_code!=null && event!.exit_code!==0 || event!.shortened) && <p className="small soft">{event!.exit_code ? `It failed with the error number ${event!.exit_code}. ` : ''}{event!.shortened && 'Shortened.'}</p>}</> :
      event!.kind==='FILES' ? <><p className="small soft">{changed[event!.text] ?? prose(event!.text)}{event!.shortened && ' (not everything is known)'}</p><ul>{event!.files.map((file,index)=><li key={index}><Name text={file}/></li>)}</ul></> : <p className="small soft">{prose(event!.text)}{event!.shortened && ' (shortened)'}</p>}</div>)}</details>;
});
const changed: Record<string,string> = {completed:'Changed',failed:'Not changed, because it failed',declined:'Not changed, because it was not allowed'};
const unsent: Record<string,string> = {stopped:'your stop came first',run_ended:'its program had ended',thread_not_idle:'it was working already',steer_refused:'it could not take a message at that moment',no_turn_running:'it was not working any more',steer_not_supported:'it takes no message while it works'};
const answered = {WAITING:'It waits for your answer.',ALLOWED:'You allowed it.',REFUSED:'You did not allow it.',WITHDRAWN:'No answer counted.'};
const outcome = {DONE:'It has finished its turn.',INTERRUPTED:'The turn was stopped.',FAILED:'The turn ended with an error.',SIGN_IN_NEEDED:'It is not signed in.',LIMIT_REACHED:'The limit of your plan is reached.'};
function Line({fleet, thread, entry, name}: {fleet:Fleet, thread:string, entry:Entry, name:string}) {
  const [shown,setShown] = useState(false), asked = entry.request_id ? fleet.asked.get(entry.request_id) : undefined, wanted = shown ? entry.request_id : null;
  useEffect(()=>wanted ? fleet.ask(wanted) : undefined,[fleet,wanted]);
  if(entry.order==='INTERRUPT' || entry.order==='CLOSE') return <p className="small soft">You {entry.order==='CLOSE' ? `closed ${name}` : 'stopped it'}.{entry.order_state==='REFUSED' && ` It did not work: ${reasonOf(entry)}.`}{entry.order_state==='UNKNOWN' && ' Nobody knows whether that arrived.'}</p>;
  if(entry.order) return <Yours text={entry.text} note={{DONE:undefined,WAITING:`Waits for ${name}`,TAKEN:'Being delivered…',REFUSED:`Not delivered: ${reasonOf(entry)}. `,UNKNOWN:'Nobody knows whether this arrived. It is not sent again by itself.'}[entry.order_state ?? 'DONE']}>
    {entry.order_state==='REFUSED' && fleet.csrf && <button className="link" onClick={()=>fleet.say(thread,entry.text)}>Send it again</button>}</Yours>;
  const event = entry.event; if(!event) return null;
  const text = prose(event.text), cut = event.shortened && <small>Shortened</small>;
  switch(event.kind) {
    case 'MESSAGE': return <div className="says"><b>{name}</b><p>{text}</p>{cut}</div>;
    case 'REQUEST': return <div><p className="small soft">{name} asked for your permission. {entry.request_state && answered[entry.request_state]} {entry.request_id && <button className="link" onClick={()=>setShown(!shown)} aria-expanded={shown}>{shown ? 'Hide it' : 'Show it'}</button>}</p>
      {shown && (asked ? <Request asked={asked} name={name}/> : <p className="small soft">One moment…</p>)}</div>;
    case 'TURN_ENDED': return <div><p className="small soft">{event.result ? outcome[event.result] : 'The turn ended.'}{event.still_running>0 && ` ${count(event.still_running,'command that it started still runs','commands that it started still run')}.`}</p>{text && <div className="says"><p>{text}</p></div>}{cut}</div>;
    case 'STOPPED': {const known = whyNot(fleet.thread(thread)?.agent ?? '',event.text ?? ''); return <p className="small soft">{event.text==='closed_by_owner' ? `${name} was closed.` : known ? `${name} could not start. ${known}` : `The program of ${name} ended (${text}).`}</p>;}
    default: return null;
  }
}
const reasonOf = (entry: Entry) => unsent[entry.order_reason ?? ''] ?? `the program refused it (${prose(entry.order_reason ?? 'no reason')})`;
