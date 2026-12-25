import {useEffect,useRef,useState,type FormEvent} from 'react';
import {flushSync} from 'react-dom';
import {Busy,Denied,Refused,json} from './client';
// One entry of GET /v2/memory. A correction replaces a whole memory, so it sends all of this again.
type Entry = {item_id:string,sha256:string,row_version:number,body:string,label:string,kind:string,pinned:boolean,
  conflict_key:string|null,source_uri:string,state:'ACTIVE'|'SUPPRESSED',validity:'LATER'|'CURRENT'|'ENDED',
  valid_from:string,valid_until:string|null,retain_until:string|null};
type Page = {owner_id:string,project_id:string,memories:Entry[],next_cursor:string|null};
type Hit = {ref:{item_id:string,row_version:number},body:string,label:string,pinned:boolean,rank:number};
// What the list needs. A search finds only memories that are in use, and does not say more about them.
type Shown = Pick<Entry,'item_id'|'row_version'|'body'|'label'|'pinned'> & Partial<Pick<Entry,'state'|'validity'>>;
// A memory that an answer used, with the hash of the text that it used. A pin makes a new revision of the same text.
export type Used = {item:string,sha256:string,version:number};
type View = {name:'all',before?:string}|{name:'search',words:string}|{name:'one',item:string,used?:string};
const LIMIT = 4096;  // As in `panestria memory`.
const PAGE = 10;  // So that ten of the longest texts stay below the size that this page accepts.
const FOUND = 20;  // The most that one search shows.
const EMPTY = 'Your memories are not shown yet.', SESSION = 'The session for Ask is needed to use memories.';
const sentences: Record<string,string> = {
  version_conflict:'This memory has changed since it was shown here, so this change was not saved. Show the memories again, then decide.',
  not_found:'This memory or page does not exist. Show the memories again.',
  memory_suppressed:'This memory is forgotten. Restore it first.',
  memory_pin_budget_exceeded:'The pinned memories would not fit beside a question any more. Shorten this one, or unpin another one.',
  memory_pin_limit_exceeded:'Too many memories are pinned. Unpin one first.',
  memory_pin_needs_own_text:'This memory began as a note from a Build, so it cannot be pinned. Save what matters in your own words as a new memory, and pin that.',
  memory_key_pinned:'Ask uses the newest memory with a key, so an older one cannot be pinned. Correct or unpin the pinned one, or forget the newer one.',
  pinned_memory_limit:'Too many memories are pinned to search. Unpin some of them first.',
  invalid_memory_query:'These words cannot be searched. Use fewer or other words.',
  rate_limited:'Too many requests in one minute. Wait a minute, then try again.'};
const size = (text:string) => new TextEncoder().encode(text).length;
const state = (memory:Shown) => memory.state==='SUPPRESSED' ? 'forgotten' : memory.validity==='ENDED' ? 'ended' : memory.validity==='LATER' ? 'later' :
  memory.label==='RESTRICTED' && !memory.pinned ? 'not used, because it is RESTRICTED and not pinned' : 'active';
// Tells later whether the focus is still where it is now, or nowhere. Somebody who has moved on keeps the place.
function stayed() {const from=document.activeElement;return ()=>document.activeElement===from || document.activeElement===document.body;}

export function Memory({owner,project,csrf,used,deny}:{owner:string,project:string,csrf:string|null,used:Used|null,deny:(reason:Denied)=>void}) {
  const [view,setView]=useState<View>({name:'all'}),[memories,setMemories]=useState<Shown[]|null>(null),[next,setNext]=useState<string|null>(null);
  const [text,setText]=useState(''),[pin,setPin]=useState(false),[words,setWords]=useState('');
  // The corrections that are being written, by memory, each with the text that it started from. Only saving one, or its
  // own button, closes it.
  const [drafts,setDrafts]=useState<Record<string,{text:string,from:string}|undefined>>({});
  const [notice,setNotice]=useState(EMPTY),[saving,setSaving]=useState(false);
  const busy=useRef(false),reads=useRef(new AbortController()),status=useRef<HTMLParagraphElement>(null),
    heading=useRef<HTMLHeadingElement>(null),field=useRef<HTMLTextAreaElement>(null),results=useRef<HTMLDivElement>(null);
  const denyRef=useRef(deny);denyRef.current=deny;
  const holds=useRef(false);holds.current=!!(memories || text || words || Object.values(drafts).some(Boolean));  // Private text.
  // Private text does not stay on the page after its session, or in a page that the browser keeps for "back".
  function clear() {
    reads.current.abort();reads.current=new AbortController();setMemories(null);setNext(null);setText('');setWords('');setPin(false);setDrafts({});
    setView({name:'all'});setNotice(now=>now.endsWith(SESSION) ? now : EMPTY);  // Why it ended is still worth knowing.
  }
  async function find(item:string,signal:AbortSignal):Promise<Entry|undefined> {
    return (await list(`item_id=${item}&limit=1`,signal)).memories[0];
  }
  async function list(query:string,signal:AbortSignal):Promise<Page> {
    const page=await json<Page>(`/v2/memory?${query}`,signal);
    if(page.owner_id!==owner || page.project_id!==project || !Array.isArray(page.memories)) throw new Error('Unconfirmed memories.');
    return page;
  }
  function explain(error:unknown,otherwise:string,said='') {
    if(error instanceof Denied) {denyRef.current(error);setNotice(`${said}${SESSION}`);}
    else if(error instanceof Busy) setNotice(`${said}${error.message}`);
    else setNotice(error instanceof Refused ? sentences[error.code] ?? `The server refused this (${error.code}). Nothing was saved.` : otherwise);
  }
  // Tells whether the memories are shown. `said` is what happened before, for example "Saved."
  async function show(wanted:View,said=''):Promise<boolean> {
    reads.current.abort();const {signal}=reads.current=new AbortController();
    try {
      let found:Shown[],more:string|null=null,summary:string;
      if(wanted.name==='search') {
        const {hits}=await json<{hits:Hit[]}>(`/v2/memory/search?${new URLSearchParams({q:wanted.words,limit:String(FOUND)})}`,signal);
        found=hits.map(hit=>({...hit.ref,body:hit.body,label:hit.label,pinned:hit.pinned}));
        const matching=hits.filter(hit=>hit.rank>0).length;
        summary=`${hits.length<FOUND ? '' : 'The first '}${matching} in use with one of these words${found.length>matching ? `, and ${found.length-matching} pinned` : ''}.${hits.length<FOUND ? '' : ' There may be more.'}`;
      } else if(wanted.name==='one') {
        const memory=await find(wanted.item,signal);found=memory ? [memory] : [];
        summary=!memory ? 'This memory does not exist in this project.' : !wanted.used ? '' : memory.sha256===wanted.used ?
          'The answer used this text.' : 'This memory was changed after the answer. The answer used an older text.';
      } else {
        const page=await list(new URLSearchParams({limit:String(PAGE),...(wanted.before ? {before:wanted.before} : {})}).toString(),signal);
        found=page.memories;more=page.next_cursor;summary=found.length ? `${found.length} shown, the newest text first.` :
          wanted.before ? 'Nothing older is saved.' : 'Nothing is saved here.';
      }
      if(signal.aborted) return false;
      setView(wanted);setMemories(found);setNext(more);
      if(said || !busy.current) setNotice(`${said}${summary}`);  // Otherwise "Saving…" is still true.
      return true;
    } catch(error) {
      if(signal.aborted) return false;
      if(results.current?.contains(document.activeElement)) status.current?.focus();  // The button that has it goes away.
      setMemories(null);setNext(null);
      // "Try again" alone would sound as if the change before was not saved.
      if(said && !(error instanceof Denied)) setNotice(`${said}The memories cannot be read now. Show them again in a minute.`);
      else if(said || !busy.current || error instanceof Denied) explain(error,'The memories cannot be read now. Try again.',said);
      return false;
    }
  }
  useEffect(()=>{if(csrf) void show({name:'all'});else clear();return()=>reads.current.abort();},[csrf]);
  useEffect(()=>{
    const hide=()=>flushSync(clear);  // At once: the browser may stop the page right after the event.
    // The session may have ended in another tab in the meantime. Only the server knows.
    const check=()=>{if(!document.hidden && holds.current) list('limit=1',reads.current.signal).catch(error=>{
      if(error instanceof Denied) {explain(error,'');clear();}});};
    window.addEventListener('pagehide',hide);document.addEventListener('visibilitychange',check);
    return()=>{window.removeEventListener('pagehide',hide);document.removeEventListener('visibilitychange',check);};
  },[]);
  // The button that was pressed may be far away, or disabled now. So the focus goes to what it opened.
  const open=async(wanted:View)=>{const still=stayed();if(await show(wanted) && still()) heading.current?.focus();};
  useEffect(()=>{if(used) void open({name:'one',item:used.item,used:used.sha256});},[used]);
  // Sends one change, never twice: until the list shows its result, no other one starts. The buttons look disabled
  // meanwhile, but are not: a disabled button would lose the focus. `saved` runs as soon as the change is certain.
  async function change(path:string,body:()=>Promise<object>,said:string,after:View=view,saved=()=>{}):Promise<boolean> {
    if(!csrf || busy.current) return false;
    busy.current=true;setSaving(true);setNotice('Saving…');
    try {
      const sent=await body();
      try {await json(path,AbortSignal.timeout(8000),sent,csrf);}
      catch(error) {
        explain(error,'UNCONFIRMED. The change may or may not be saved. Show the memories again before you repeat it.','Nothing was saved. ');
        return false;
      }
      saved();await show(after,said);return true;
    } catch(error) {explain(error,'The memory cannot be read now. Nothing was sent.','Nothing was saved. ');return false;}
    finally {busy.current=false;setSaving(false);}
  }
  // The server checks the version again; this reads what the list does not show, and must still be the memory that was shown.
  async function whole(shown:Shown,changes:Partial<Entry>):Promise<object> {
    const memory=await find(shown.item_id,AbortSignal.timeout(8000));
    if(!memory) throw new Refused('not_found');
    if(memory.row_version!==shown.row_version) throw new Refused('version_conflict');
    const {body,label,kind,pinned,conflict_key,source_uri,valid_until,retain_until}={...memory,...changes};
    // Without a time it counts from now, and so it is the newest fact of its key. Only a new text makes a fact newer.
    const valid_from=changes.body!==undefined && memory.validity==='CURRENT' ? null : memory.valid_from;
    return {expected_version:memory.row_version,
      document:{schema_version:2,body,label,kind,pinned,conflict_key,source_uri,valid_from,valid_until,retain_until}};
  }
  // A changed text is the newest, so in the list it is on the first page.
  const newest=():View=>view.name==='all' ? {name:'all'} : view;
  const route=(memory:Shown,action:string)=>`/v2/memory/${memory.item_id}/${action}`;
  async function add(event:FormEvent) {
    event.preventDefault();const body=text.trim();if(!body || size(body)>LIMIT) return;
    // The strictest label whose words Ask can search. Only the local model may read it.
    const document={schema_version:2,body,label:'CONFIDENTIAL',pinned:pin};
    const still=stayed();
    // What was typed or ticked in the meantime is for the next memory, so it stays.
    const saved=()=>{setText(now=>now===text ? '' : now);setPin(now=>now && !pin);};
    if(await change('/v2/memory',async()=>document,'Saved. ',{name:'all'},saved) && still()) field.current?.focus();
  }
  async function correct(event:FormEvent,memory:Shown) {
    event.preventDefault();const item=memory.item_id,draft=drafts[item],body=draft?.text.trim();
    if(!draft || !body || size(body)>LIMIT || busy.current) return;
    // The list may have brought the text of somebody else in the meantime. The server cannot know whether it was noticed.
    if(draft.from!==memory.body) {
      setDrafts({...drafts,[item]:{...draft,from:memory.body}});
      setNotice('The text of this memory has changed since you began. Nothing was saved. Compare both texts, then save again.');return;
    }
    const still=stayed(),saved=()=>setDrafts(now=>{
      const left=now[item];return {...now,[item]:left && left.text!==draft.text ? {...left,from:body} : undefined};});
    if(await change(route(memory,'correct'),()=>whole(memory,{body}),'Corrected. The old text stays in the history. ',newest(),saved) && still())
      status.current?.focus();
  }
  const togglePin=(memory:Shown)=>change(route(memory,'correct'),()=>whole(memory,{pinned:!memory.pinned}),
    memory.pinned ? 'Unpinned. ' : (memory.validity ?? 'CURRENT')==='CURRENT' ? 'Pinned. It is part of every question. ' : 'Pinned. ',newest());
  const toggleUse=(memory:Shown)=>memory.state==='SUPPRESSED' ?
    change(route(memory,'unsuppress'),async()=>({expected_version:memory.row_version}),'Restored. ') :
    change(route(memory,'suppress'),async()=>({expected_version:memory.row_version}),
      'Forgotten. Answers no longer use it, but its text stays in the history and in backups. ',
      view.name==='search' ? {name:'one',item:memory.item_id} : view);  // A search would hide it now, and the way back.
  function edit(memory:Shown) {
    const item=memory.item_id,opens=drafts[item]===undefined;
    flushSync(()=>setDrafts({...drafts,[item]:opens ? {text:memory.body,from:memory.body} : undefined}));
    if(opens) document.getElementById(`correct-${item}`)?.focus();
  }
  const title=view.name==='search' ? `Memories for “${view.words}”` : view.name==='one' ? 'One memory' : 'Your memories';
  const bytes=size(text.trim()),long=(size:number)=>size>LIMIT && ' This is too long to save.';
  return <section aria-label="Memory" onKeyDown={event=>{
    // A key that is held down presses a button once, not again and again.
    if(event.repeat && event.key==='Enter' && event.target instanceof HTMLButtonElement) event.preventDefault();}}><h2>Memory</h2>
    <p>Offline Ask answers with the facts that you save here. Save one fact at a time, in a whole sentence.</p>
    <p className="muted">A memory is text that the model reads. Do not save text from strangers, and no passwords.</p>
    <p role="status" tabIndex={-1} ref={status} data-testid="memory-notice">{notice}</p>
    {!csrf && <p>Pair again to save or change memories.</p>}
    <form onSubmit={event=>void add(event)}><label htmlFor="memory-text">New memory</label>
      <textarea id="memory-text" ref={field} rows={3} value={text} onChange={e=>setText(e.target.value)} autoComplete="off" spellCheck={false}
        aria-describedby="memory-size" placeholder="I drink tea, not coffee."/>
      <p className="muted" id="memory-size">{bytes} / {LIMIT} UTF-8 bytes.{long(bytes)} A question has room for about 1000, less with pinned memories.</p>
      <label><input type="checkbox" checked={pin} onChange={e=>setPin(e.target.checked)}/>Pin: part of every question</label>
      <div className="actions"><button aria-disabled={saving} disabled={!csrf || !bytes || bytes>LIMIT}>Save memory</button></div></form>
    <form role="search" onSubmit={event=>{event.preventDefault();if(words.trim()) void show({name:'search',words:words.trim()});}}>
      <label htmlFor="memory-words">Search memories</label>
      <div className="actions"><input id="memory-words" value={words} onChange={e=>setWords(e.target.value)} maxLength={200} autoComplete="off" spellCheck={false}/>
        <button disabled={!words.trim()}>Search</button>
        <button type="button" onClick={()=>void show({name:'all'})}>Show all memories</button></div></form>
    {memories && <div ref={results}><h3 tabIndex={-1} ref={heading}>{title}</h3>
      <ul className="memories" aria-label={title}>{memories.map((memory,i)=>{
        // The place in the list is part of the name of each button, so that a screen reader can tell them apart.
        const button=(label:string,act:()=>unknown,more={})=><button type="button" aria-label={`${label} memory ${i+1}`} disabled={!csrf} aria-disabled={saving}
          // The second click of a double click would hit what the first one has brought here, such as another memory.
          onClick={event=>{if(event.detail<2) void act();}} {...more}>{label}</button>;
        const draft=drafts[memory.item_id],corrected=size((draft?.text ?? '').trim());
        return <li key={memory.item_id} data-item={memory.item_id}>
          <pre dir="auto">{memory.body}</pre>
          <p className="muted">{i+1} · {state(memory)}{memory.pinned && ' · pinned'} · <code>{memory.item_id.slice(0,8)}</code></p>
          <div className="actions">{memory.state!=='SUPPRESSED' && button('Correct',()=>edit(memory),{'aria-expanded':draft!==undefined})}
            {memory.state!=='SUPPRESSED' && button(memory.pinned ? 'Unpin' : 'Pin',()=>togglePin(memory))}
            {button(memory.state==='SUPPRESSED' ? 'Restore' : 'Forget',()=>toggleUse(memory))}</div>
          {draft!==undefined && memory.state!=='SUPPRESSED' && <form onSubmit={event=>void correct(event,memory)}><label htmlFor={`correct-${memory.item_id}`}>New text of memory {i+1}</label>
            <textarea id={`correct-${memory.item_id}`} rows={3} value={draft.text} onChange={e=>setDrafts({...drafts,[memory.item_id]:{...draft,text:e.target.value}})} autoComplete="off" spellCheck={false}/>
            <p className="muted">{corrected} / {LIMIT} UTF-8 bytes.{long(corrected)} The old text stays in the history.</p>
            <div className="actions"><button aria-label={`Save correction of memory ${i+1}`}
              // The second click of a double click would save at once what the first one has warned about.
              onClick={event=>{if(event.detail>1) event.preventDefault();}} aria-disabled={saving} disabled={!csrf || !corrected || corrected>LIMIT}>Save correction</button></div></form>}
        </li>;})}</ul>
      {view.name==='all' && <div className="actions">
        <button onClick={()=>void open({name:'all'})} disabled={!view.before}>Newest memories</button>
        <button onClick={()=>void open({name:'all',before:next ?? undefined})} disabled={!next}>Older memories</button></div>}</div>}
  </section>;
}
