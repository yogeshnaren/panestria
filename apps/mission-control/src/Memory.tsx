import {useEffect,useRef,useState,type FormEvent} from 'react';
import {Denied,Refused,json} from './client';
// One entry of GET /v2/memory. A correction replaces a whole memory, so it sends all of this again.
type Entry = {item_id:string,revision_id:string,row_version:number,body:string,label:string,kind:string,pinned:boolean,
  conflict_key:string|null,source_uri:string,state:'ACTIVE'|'SUPPRESSED',validity:'LATER'|'CURRENT'|'ENDED',
  valid_from:string,valid_until:string|null,retain_until:string|null};
type Page = {owner_id:string,project_id:string,memories:Entry[],next_cursor:string|null,purged:{item_id:string,purged_at:string}[]};
type Hit = {ref:{item_id:string,revision_id:string,row_version:number},body:string,label:string,pinned:boolean,rank:number};
// What the list needs. A search finds only memories that are in use, and does not say more about them.
type Shown = Pick<Entry,'item_id'|'revision_id'|'row_version'|'body'|'label'|'pinned'> & Partial<Pick<Entry,'state'|'validity'>>;
// A memory that an answer used, with the revision of the text that it used.
export type Used = {item:string,revision:string,version:number};
type View = {name:'all',before?:string}|{name:'search',words:string}|{name:'one',item:string,used?:string};
// GET /v2/memory/{id}/purge: what a purge would delete now.
type Loss = {item_id:string,texts:number,answers:number,corrections:number,examples:number,other_memories:string[]};
const LIMIT = 4096;  // As in `panestria memory`.
const PAGE = 10;  // So that ten of the longest texts stay below the size that this page accepts.
const sentences: Record<string,string> = {
  version_conflict:'Somebody changed this memory at the same moment. Nothing was saved. Look at the memory, then decide again.',
  not_found:'This memory or page does not exist. Show the memories again.',
  memory_time_order:'The last day of this memory is over. Nothing was saved. Show the memories again.',
  memory_suppressed:'This memory is forgotten. Restore it first.',
  memory_pin_budget_exceeded:'The pinned memories would not fit beside a question any more. Shorten this one, or unpin another one.',
  memory_pin_limit_exceeded:'Too many memories are pinned. Unpin one first.',
  memory_key_pinned:'Ask uses the newest memory with a key, so an older one cannot be pinned. Correct or unpin the pinned one, or forget the newer one.',
  pinned_memory_limit:'Too many memories are pinned to search. Unpin some of them first.',
  invalid_memory_query:'These words cannot be searched. Use fewer or other words.',
  rate_limited:'Too many requests in one minute. Wait a minute, then try again.'};
const size = (text:string) => new TextEncoder().encode(text).length;
const state = (memory:Shown) => memory.state==='SUPPRESSED' ? 'forgotten' : memory.validity==='ENDED' ? 'ended' : memory.validity==='LATER' ? 'later' :
  memory.label==='RESTRICTED' && !memory.pinned ? 'not used, because it is RESTRICTED and not pinned' : 'active';
const many = (count:number,thing:string) => `${count} ${thing}${count===1 ? '' : 's'}`;
const losses = (loss:Loss) => [many(loss.texts,'text')+' of this memory',
  loss.answers && `the digests of ${many(loss.answers,'answer')} that used it`,
  loss.corrections && many(loss.corrections,'correction')+' that you wrote to such an answer, or with the same words',
  loss.examples && many(loss.examples,'reviewed example')+' with the same words'].filter(Boolean);
const focus = (node:HTMLElement|null) => node?.focus();

export function Memory({owner,project,csrf,used,deny}:{owner:string,project:string,csrf:string|null,used:Used|null,deny:(reason:Denied)=>void}) {
  const [view,setView]=useState<View>({name:'all'}),[memories,setMemories]=useState<Shown[]|null>(null),[next,setNext]=useState<string|null>(null);
  const [text,setText]=useState(''),[pin,setPin]=useState(false),[words,setWords]=useState('');
  const [editing,setEditing]=useState<string|null>(null),[correction,setCorrection]=useState('');
  const [loss,setLoss]=useState<Loss|null>(null);  // The question before a memory is deleted for good.
  const [notice,setNotice]=useState('Your memories are not shown yet.');
  const busy=useRef(false),reads=useRef(new AbortController()),status=useRef<HTMLParagraphElement>(null),
    heading=useRef<HTMLHeadingElement>(null),field=useRef<HTMLTextAreaElement>(null);
  const denyRef=useRef(deny);denyRef.current=deny;
  // Private text does not stay on the page after its session, or in a page that the browser keeps for "back".
  function clear() {
    reads.current.abort();setMemories(null);setNext(null);setText('');setWords('');setPin(false);setEditing(null);setCorrection('');setLoss(null);
    setView({name:'all'});setNotice('Your memories are not shown yet.');
  }
  async function find(item:string,signal:AbortSignal):Promise<Entry|undefined> {
    return (await list(`item_id=${item}&limit=1`,signal)).memories[0];
  }
  async function list(query:string,signal:AbortSignal):Promise<Page> {
    const page=await json<Page>(`/v2/memory?${query}`,signal);
    if(page.owner_id!==owner || page.project_id!==project || !Array.isArray(page.memories)) throw new Error('Unconfirmed memories.');
    return page;
  }
  function explain(error:unknown,otherwise:string) {
    if(error instanceof Denied) {denyRef.current(error);setNotice('The session for Ask is needed to use memories.');}
    else setNotice(error instanceof Refused ? sentences[error.code] ?? `The server refused this (${error.code}). Nothing was saved.` : otherwise);
  }
  // Tells whether the memories are shown. `said` is what happened before, for example "Saved."
  async function show(wanted:View,said=''):Promise<boolean> {
    reads.current.abort();const {signal}=reads.current=new AbortController();
    try {
      let found:Shown[],more:string|null=null,summary:string;
      if(wanted.name==='search') {
        const {hits}=await json<{hits:Hit[]}>(`/v2/memory/search?${new URLSearchParams({q:wanted.words,limit:'20'})}`,signal);
        found=hits.map(hit=>({...hit.ref,body:hit.body,label:hit.label,pinned:hit.pinned}));
        const matching=hits.filter(hit=>hit.rank>0).length;
        summary=`${matching} in use with one of these words${found.length>matching ? `, and ${found.length-matching} pinned` : ''}.`;
      } else if(wanted.name==='one') {
        const {memories:[memory],purged:[gone]}=await list(`item_id=${wanted.item}&limit=1`,signal);found=memory ? [memory] : [];
        summary=!memory ? gone ? `This memory was deleted for good: ${new Date(gone.purged_at).toLocaleString()}.` :
          'This memory does not exist in this project.' : !wanted.used ? '' : memory.revision_id===wanted.used ?
          'The answer used this text.' : 'This memory was changed after the answer. The answer used an older text.';
      } else {
        const page=await list(new URLSearchParams({limit:String(PAGE),...(wanted.before ? {before:wanted.before} : {})}).toString(),signal);
        found=page.memories;more=page.next_cursor;summary=found.length ? `${found.length} shown, the newest text first.` : 'Nothing is saved here.';
      }
      if(signal.aborted) return false;
      setView(wanted);setMemories(found);setNext(more);setEditing(null);setLoss(null);setNotice(`${said}${summary}`);return true;
    } catch(error) {
      if(signal.aborted) return false;
      setMemories(null);setNext(null);explain(error,`${said}The memories cannot be read now. Try again.`);return false;
    }
  }
  useEffect(()=>{if(csrf) void show({name:'all'});else clear();return()=>reads.current.abort();},[csrf]);
  useEffect(()=>{window.addEventListener('pagehide',clear);return()=>window.removeEventListener('pagehide',clear);},[]);
  // The button that was pressed may be far away, or disabled now. So the focus goes to what it opened.
  const open=async(wanted:View)=>{if(await show(wanted)) heading.current?.focus();};
  useEffect(()=>{if(used) void open({name:'one',item:used.item,used:used.revision});},[used]);
  // Sends one change, never twice. Buttons are not disabled meanwhile: a disabled button would lose the focus.
  async function change(path:string,body:()=>Promise<object>,said:string,after:View=view):Promise<boolean> {
    if(!csrf || busy.current) return false;
    busy.current=true;let sent=false;
    try {
      const document=await body(),purge=path.endsWith('/purge'),limit=purge ? 90000 : 8000;sent=true;
      if(purge) setNotice('Deleting. This can take a minute.');
      const answer=await json<{old_copies_removed?:boolean}>(path,AbortSignal.timeout(limit),document,csrf,limit);
      if(answer.old_copies_removed===false) said+='But the files of the database still have old copies, because it is busy. '+
        `Later, panestria memory purge ${path.split('/')[3].slice(0,8)} removes them. `;
    } catch(error) {
      explain(error,sent ? 'UNCONFIRMED. The change may or may not be saved. Show the memories again before you repeat it.' :
        'The memory cannot be read now. Nothing was sent.');
      return false;
    } finally {busy.current=false;}
    await show(after,said);return true;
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
    if(await change('/v2/memory',async()=>document,'Saved. ',{name:'all'})) {setText('');setPin(false);field.current?.focus();}
  }
  async function correct(event:FormEvent,memory:Shown) {
    event.preventDefault();const body=correction.trim();if(!body || size(body)>LIMIT) return;
    if(await change(route(memory,'correct'),()=>whole(memory,{body}),'Corrected. The old text stays in the history. ',newest())) status.current?.focus();
  }
  const togglePin=(memory:Shown)=>change(route(memory,'correct'),()=>whole(memory,{pinned:!memory.pinned}),
    memory.pinned ? 'Unpinned. ' : 'Pinned. It is part of every question. ',newest());
  const toggleUse=(memory:Shown)=>memory.state==='SUPPRESSED' ?
    change(route(memory,'unsuppress'),async()=>({expected_version:memory.row_version}),'Restored. ') :
    change(route(memory,'suppress'),async()=>({expected_version:memory.row_version}),
      'Forgotten. Answers no longer use it, but its text stays in the history and in backups. ',
      view.name==='search' ? {name:'one',item:memory.item_id} : view);  // A search would hide it now, and the way back.
  function edit(memory:Shown) {
    setLoss(null);
    if(editing===memory.item_id) setEditing(null);
    else {setEditing(memory.item_id);setCorrection(memory.body);}
  }
  async function askToDelete(memory:Shown) {
    setEditing(null);
    if(loss?.item_id===memory.item_id) return setLoss(null);
    const {signal}=reads.current;
    try {
      const found=await json<Loss>(route(memory,'purge'),signal);
      if(!signal.aborted) setLoss(found);
    } catch(error) {if(!signal.aborted) explain(error,'The memory cannot be read now. Nothing was deleted.');}
  }
  async function purge(memory:Shown) {
    if(await change(route(memory,'purge'),async()=>({expected_version:memory.row_version}),
      'Deleted for good. Copies outside of the database stay, for example in backups. ',view.name==='one' ? {name:'all'} : view)) status.current?.focus();
  }
  const title=view.name==='search' ? `Memories for “${view.words}”` : view.name==='one' ? 'One memory' : 'Your memories';
  const bytes=size(text.trim()),corrected=size(correction.trim());
  return <section aria-label="Memory"><h2>Memory</h2>
    <p>Offline Ask answers with the facts that you save here. Save one fact at a time, in a whole sentence.</p>
    <p className="muted">A memory is text that the model reads. Do not save text from strangers, and no passwords.</p>
    <p role="status" tabIndex={-1} ref={status} data-testid="memory-notice">{notice}</p>
    {!csrf && <p>Pair again to save or change memories.</p>}
    <form onSubmit={event=>void add(event)}><label htmlFor="memory-text">New memory</label>
      <textarea id="memory-text" ref={field} rows={3} value={text} onChange={e=>setText(e.target.value)} maxLength={LIMIT} autoComplete="off"
        aria-describedby="memory-size" placeholder="I drink tea, not coffee."/>
      <p className="muted" id="memory-size">{bytes} / {LIMIT} UTF-8 bytes. A question has room for about 1000, less with pinned memories.</p>
      <label><input type="checkbox" checked={pin} onChange={e=>setPin(e.target.checked)}/>Pin: part of every question</label>
      <div className="actions"><button disabled={!csrf || !bytes || bytes>LIMIT}>Save memory</button></div></form>
    <form role="search" onSubmit={event=>{event.preventDefault();if(words.trim()) void show({name:'search',words:words.trim()});}}>
      <label htmlFor="memory-words">Search memories</label>
      <div className="actions"><input id="memory-words" value={words} onChange={e=>setWords(e.target.value)} maxLength={200} autoComplete="off"/>
        <button disabled={!words.trim()}>Search</button>
        <button type="button" onClick={()=>void show({name:'all'})}>Show all memories</button></div></form>
    {memories && <><h3 tabIndex={-1} ref={heading}>{title}</h3>
      <ul className="memories" aria-label={title}>{memories.map((memory,i)=>{
        // The place in the list is part of the name of each button, so that a screen reader can tell them apart.
        const button=(label:string,act:()=>unknown,more={})=><button type="button" aria-label={`${label} memory ${i+1}`} disabled={!csrf}
          onClick={()=>void act()} {...more}>{label}</button>;
        return <li key={memory.item_id} data-item={memory.item_id}>
          <pre dir="auto">{memory.body}</pre>
          <p className="muted">{i+1} · {state(memory)}{memory.pinned && ' · pinned'} · <code>{memory.item_id.slice(0,8)}</code></p>
          <div className="actions">{memory.state!=='SUPPRESSED' && button('Correct',()=>edit(memory),{'aria-expanded':editing===memory.item_id})}
            {memory.state!=='SUPPRESSED' && button(memory.pinned ? 'Unpin' : 'Pin',()=>togglePin(memory))}
            {button(memory.state==='SUPPRESSED' ? 'Restore' : 'Forget',()=>toggleUse(memory))}
            {button('Delete',()=>askToDelete(memory),{'aria-expanded':loss?.item_id===memory.item_id,id:`delete-${memory.item_id}`})}</div>
          {loss?.item_id===memory.item_id && <div role="group" aria-label={`Delete memory ${i+1} for good`}>
            <p tabIndex={-1} ref={focus}>This deletes for good: {losses(loss).join('; ')}. It cannot be undone.</p>
            {loss.other_memories.length>0 && <p>Other memories with the same words stay: {loss.other_memories.slice(0,5).map(item=>item.slice(0,8)).join(', ')}
              {loss.other_memories.length>5 && ` and ${loss.other_memories.length-5} more`}</p>}
            <div className="actions">{button('Delete for good',()=>purge(memory))}
              <button type="button" onClick={()=>{setLoss(null);document.getElementById(`delete-${memory.item_id}`)?.focus();}}>Keep it</button></div></div>}
          {editing===memory.item_id && <form onSubmit={event=>void correct(event,memory)}><label htmlFor="memory-correction">New text of memory {i+1}</label>
            <textarea id="memory-correction" rows={3} value={correction} onChange={e=>setCorrection(e.target.value)} maxLength={LIMIT} autoComplete="off" autoFocus/>
            <p className="muted">{corrected} / {LIMIT} UTF-8 bytes. The old text stays in the history.</p>
            <div className="actions"><button disabled={!csrf || !corrected || corrected>LIMIT}>Save correction</button></div></form>}
        </li>;})}</ul>
      {view.name==='all' && <div className="actions">
        <button onClick={()=>void open({name:'all'})} disabled={!view.before}>Newest memories</button>
        <button onClick={()=>void open({name:'all',before:next ?? undefined})} disabled={!next}>Older memories</button></div>}</>}
  </section>;
}
