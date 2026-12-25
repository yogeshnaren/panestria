import {useEffect, useRef, useState, type FormEvent, type KeyboardEvent} from 'react';
import {flushSync} from 'react-dom';
import {Busy, Denied, Faulted, Refused, ask, json} from './client';
import {readMemories} from './Memory';
import type {components, operations} from './schema';

type Receipt = components['schemas']['AskReceipt'];
type Answer = components['schemas']['AskAnswer'];
type Submission = operations['ask_question_v1_ask_post']['requestBody']['content']['application/json'];
// ACTIVE: the server still works, but its answer cannot reach this page any more. UNKNOWN: the server did not say.
type Phase = 'IDLE'|'POSTING'|'ACTIVE'|'UNKNOWN';
const LIMIT = 4096;
const TEXTS = 5;  // So many memories show their text at once. Each is one request, and a minute has room for 120.
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const terminal = (state: Receipt['state']) => ['COMPLETED','CANCELLED','UNAVAILABLE'].includes(state);
function validate(value: Receipt, id: string): Receipt {
  if(value.request_id !== id || !['PREPARED','RUNNING','COMPLETED','CANCELLED','UNAVAILABLE'].includes(value.state) ||
      value.offline !== true || value.response_retained !== false || !Array.isArray(value.sources) ||
      (value.usage !== null && (typeof value.usage !== 'object' || Array.isArray(value.usage)))) throw new Error('Unconfirmed receipt.');
  return value;
}
const receiptOf = async (id: string) => validate(await json<Receipt>(`/v1/ask/${id}`,AbortSignal.timeout(8000)),id);
const memoriesOf = (receipt: Receipt) => receipt.sources.flatMap(({item_id,sha256}) =>
  typeof item_id === 'string' && typeof sha256 === 'string' ? [{item:item_id,sha256}] : []);
function firstLine(text: string): string {
  const line = [...text.trim().split('\n')[0]];
  return line.length>90 ? `${line.slice(0,90).join('')}…` : line.join('');
}
// A table or a program needs letters of one width. Everything else is easier to read without.
const letters = (text: string) => /```|~~~|^[ \t]*\||^[ \t]*:?-+:?[ \t]*\||^(?: {4}|\t)[ \t]*[^\s*+\d-]/m.test(text) ? undefined : 'prose';
const STOPPED = 'Stopped. This question has no answer.';
const ENDED = 'The session has ended, so the question and the answer were removed from this page.';

export function OfflineAsk({owner, project, csrf, deny, openMemory, deleted}: {deleted:string|null, owner:string, project:string, csrf:string|null, deny:(reason:Denied)=>void, openMemory:(item:string, sha256:string)=>void}) {
  const [question,setQuestion] = useState('');
  // The question of the answer that is shown.
  const [asked,setAsked] = useState('');
  const [id,setId] = useState('');
  const [receipt,setReceipt] = useState<Receipt|null>(null);
  const [answer,setAnswer] = useState<string|null>(null);
  // What the model has written of an answer that is not there yet, or that never came.
  const [partial,setPartial] = useState('');
  const [phase,setPhase] = useState<Phase>('IDLE');
  const [stopping,setStopping] = useState(false);
  const [notice,setNotice] = useState('');
  // The first line of each memory that the answer used, as far as it could be read.
  const [texts,setTexts] = useState<Record<string,string>>({});
  const [allTexts,setAllTexts] = useState(false);
  const [lookup,setLookup] = useState(''), [found,setFound] = useState<Receipt|null>(null), [lookupNotice,setLookupNotice] = useState('');
  // `following` counts the loops of `follow`: only the last one goes on. `enter` is where the Enter key went down.
  const following = useRef(0), enter = useRef<EventTarget|null>(null), memories = useRef<HTMLOListElement>(null);
  const active = useRef(false), epoch = useRef(0), headStart = useRef(-Infinity), paired = useRef(false);
  const post = useRef<AbortController|null>(null), field = useRef<HTMLTextAreaElement>(null), second = useRef<HTMLButtonElement>(null);
  const denyRef = useRef(deny); denyRef.current = deny;
  const bytes = new TextEncoder().encode(question).length;
  const unresolved = phase !== 'IDLE', ready = csrf && !unresolved && question.trim() && bytes<=LIMIT;

  // Private text does not stay on the page after its session, or in a page that the browser keeps for "back".
  function clear(said: string) {
    epoch.current++;post.current?.abort();post.current=null;
    setQuestion('');setAsked('');setAnswer(null);setPartial('');setTexts({});setReceipt(null);setFound(null);setLookup('');setLookupNotice('');
    if(active.current) {setPhase('UNKNOWN');setNotice(`${said} It is not known here what became of the question. Nothing was sent again.`);}
    else setNotice(said);
  }
  useEffect(()=>{
    const hide = () => flushSync(()=>clear('This page was left, so the question and the answer were removed.'));
    window.addEventListener('pagehide',hide);
    return ()=>{epoch.current++;post.current?.abort();window.removeEventListener('pagehide',hide);};
  },[]);
  useEffect(()=>{
    if(csrf) {paired.current=true;if(active.current && !post.current) void follow(id);}
    else if(paired.current) {paired.current=false;clear(ENDED);}
  },[csrf]);

  // Only a head start for the question. If it fails, the question itself says what is wrong.
  // Once is enough for a while: the model stays loaded for five minutes.
  const loadModel = () => {
    if(!csrf || active.current || performance.now()-headStart.current < 120000) return;
    headStart.current = performance.now();
    void json<components['schemas']['ModelLoading']>('/v1/ask/load',AbortSignal.timeout(8000),{},csrf).catch(()=>{});
  };
  // The question has ended for certain, so the next one may be asked.
  function settle(said: string) {
    if(second.current && document.activeElement===second.current) field.current?.focus();  // That button goes away.
    active.current=false;post.current=null;setPhase('IDLE');setNotice(said);
  }
  // What the server has recorded about a question whose answer did not come.
  function conclude(value: Receipt) {
    if(value.state!=='COMPLETED') setPartial('');  // It never became an answer.
    settle(value.state==='CANCELLED' ? STOPPED : value.state==='UNAVAILABLE' ?
      'No answer. The question ended early. Ask it again. The reason is under Technical details.' :
      'The question was answered, but the answer did not reach this page, and Panestria does not keep it. Ask it again.');
  }
  async function submit(event: FormEvent) {
    event.preventDefault(); if(!ready || active.current) return;
    active.current = true;
    const generation = ++epoch.current, requestId = crypto.randomUUID(), controller = new AbortController();
    post.current = controller;
    // Nobody else has the last answer. So it stays until this one begins.
    const replace = () => {setReceipt(null);setAnswer(null);setAsked('');setTexts({});setAllTexts(false);};
    let began = false;
    setId(requestId);setFound(null);setPartial('');setPhase('POSTING');
    setNotice('Working on the answer. This can take up to a minute.');
    const body:Submission = {request_id:requestId,project_id:project,question,privacy_label:'RESTRICTED',
      offline:true,retain_response:false,context_tokens:4096,max_output_tokens:512,deadline_seconds:60};
    try {
      const result = await ask<Answer>(controller.signal,body,csrf,65000,
        text => {if(generation !== epoch.current) return;
          if(!began) {began=true;replace();}
          setPartial(written => written+text);});
      if(generation !== epoch.current) return;
      validate(result,requestId);
      if(result.state==='COMPLETED' && typeof result.text==='string' && !result.replayed_receipt) {
        replace();setReceipt(result);setAnswer(result.text);setAsked(question);setQuestion('');setPartial('');
        settle('Done. The answer is only on this page. Copy it if you want to keep it.');
      } else if(terminal(result.state)) {setFound(result);conclude(result);} else {post.current=null;void follow(requestId);}
    } catch(error) {
      if(generation !== epoch.current) return;
      // The server refused the question or ended it, so nothing runs. Without this the form would wait for good.
      if(error instanceof Denied) {setPartial('');settle(ENDED);denyRef.current(error);}
      else if(error instanceof Busy) {setId('');settle(`Question not submitted. ${error.message}`);}  // It was never there.
      else if(error instanceof Refused && error.code==='ask_cancelled') {setPartial('');settle(STOPPED);}
      else if(error instanceof Refused) settle(`No answer. ${error.message}`);
      else {post.current=null;void follow(requestId,error instanceof Faulted ? `${error.message} ` : '');}
    }
  }
  // Asks the server what became of a question, until that is certain. This only reads. Nothing is sent again.
  // `why` is what the server said instead of an answer.
  async function follow(requestId: string, why = '') {
    const generation = epoch.current, loop = ++following.current;
    const over = () => generation!==epoch.current || loop!==following.current;
    for(let missing=0;;await new Promise(resolve=>setTimeout(resolve,2000))) {
      if(over()) return;
      try {
        const value = await receiptOf(requestId);
        if(over()) return;
        // Another record that was looked up meanwhile stays until this question has ended.
        const ended = terminal(value.state);
        setFound(shown=>shown && shown.request_id!==requestId && !ended ? shown : value);
        if(ended) {conclude(value);return;}
        setPhase('ACTIVE');setNotice('This question is not finished, but its answer cannot reach this page any more. You can stop it.');
      } catch(error) {
        if(over()) return;
        // The first time it may be on its way. Without a connection the server does not begin to answer it later.
        if(error instanceof Refused && error.code==='not_found' && ++missing<2) continue;
        if(missing===2) {setPartial('');settle(`${why}Panestria has no record of this question, so it was not answered. Ask it again.`);return;}
        setPhase('UNKNOWN');setNotice(`It is not known yet what became of this question, and nothing was sent again. ${
          error instanceof Denied ? 'Pair Ask again to find out.' :
          error instanceof Busy || error instanceof Faulted || error instanceof Refused ? error.message : 'Panestria does not answer.'}`);
        if(error instanceof Denied) denyRef.current(error);
        return;
      }
    }
  }
  async function stop() {
    if(!csrf || !active.current || stopping) return;
    const generation = epoch.current;
    const over = () => generation!==epoch.current || !active.current;  // It has ended in another way.
    setStopping(true);setNotice('Stopping…');
    try {
      const {request_id,state} = await json<components['schemas']['AskCancellation']>(`/v1/ask/${id}/cancel`,AbortSignal.timeout(8000),{},csrf);
      if(over()) return;
      // Its reply is on the way, and says more.
      if(request_id===id && ['COMPLETED','UNAVAILABLE'].includes(state) && post.current) {setNotice('The question ended before it could be stopped.');return;}
      if(request_id!==id || state!=='CANCELLED') throw new Error('Unconfirmed cancellation.');
      epoch.current++;post.current?.abort();setPartial('');settle(STOPPED);
    } catch {
      if(over()) return;
      // Not confirmed. The server also stops when the connection is closed. After that it says what became of the question.
      epoch.current++;post.current?.abort();post.current=null;void follow(id);
    } finally {setStopping(false);}
  }
  function keys(event: KeyboardEvent<HTMLTextAreaElement>) {
    if(event.key!=='Enter' || !(event.ctrlKey || event.metaKey) || event.nativeEvent.isComposing) return;
    event.preventDefault();if(!event.repeat) event.currentTarget.form?.requestSubmit();
  }
  async function inspect(event: FormEvent) {
    event.preventDefault();const requestId = lookup.trim().toLowerCase(), generation = epoch.current;
    if(!uuid.test(requestId)) {setLookupNotice('This is not a request ID.');return;}
    try {
      const value = await receiptOf(requestId);
      if(generation!==epoch.current) return;
      setFound(value);setLookupNotice('The text of the question and of the answer is not kept.');
      // Still running, for example since this page was reloaded. Now it can be stopped here.
      if(!terminal(value.state) && !active.current) {active.current=true;setId(requestId);setPartial('');void follow(requestId);}
    } catch(error) {
      if(generation!==epoch.current) return;
      setLookupNotice(error instanceof Refused || error instanceof Busy ? error.message : 'The record cannot be read now.');
      if(error instanceof Denied) denyRef.current(error);
    }
  }

  // Only after the answer is shown, and one after the other, so that nothing waits for them. Without a text the list
  // still says how many memories there were.
  const used = receipt?.state==='COMPLETED' ? memoriesOf(receipt) : [];
  useEffect(()=>{
    const controller = new AbortController();
    void (async()=>{
      for(const {item,sha256} of used.slice(0,allTexts ? undefined : TEXTS)) {
        if(texts[item]) continue;
        try {
          const [memory] = (await readMemories(owner,project,`item_id=${item}&limit=1`,controller.signal)).memories;
          const line = !memory ? 'A memory that cannot be found any more' :
            memory.sha256===sha256 ? firstLine(memory.body) : 'A memory that was changed after the answer';
          if(!controller.signal.aborted) setTexts(prior=>({...prior,[item]:line}));
        } catch(error) {if(controller.signal.aborted || error instanceof Busy || error instanceof Denied) return;}
      }
    })();
    return ()=>controller.abort();
  },[receipt,allTexts]);
  // The first line of a deleted memory does not stay on the page.
  useEffect(()=>{if(deleted) setTexts(prior=>({...prior,[deleted]:'A memory that was deleted for good'}));},[deleted]);
  const record = found ?? (receipt?.request_id===id ? receipt : null), usage = record?.usage;
  // Enter that is still held only writes more lines. It presses and sends nothing again, also where the focus has gone.
  function heldKey(event: KeyboardEvent) {
    if(event.key!=='Enter') return;
    if(!event.repeat) enter.current=event.target;
    else if(event.target!==enter.current || !(event.target instanceof HTMLTextAreaElement)) event.preventDefault();
  }
  return <section aria-label="Ask" onKeyDown={heldKey}><h2>Ask</h2>
    <p>The answer comes from a model on this computer, and your question does not leave the computer. Panestria keeps a
      record of each question, but neither its text nor the text of the answer.</p>
    <form onSubmit={event=>void submit(event)}><label htmlFor="ask-question">Question</label>
      <textarea id="ask-question" ref={field} value={question} onChange={e=>{setQuestion(e.target.value);loadModel();}} onKeyDown={keys} rows={4}
        autoComplete="off" spellCheck={false} readOnly={unresolved} aria-describedby="ask-hint" required/>
      <p role="status">{bytes>LIMIT && 'This question is too long. Shorten it.'}</p>
      <p className="muted" id="ask-hint">{bytes>LIMIT ? `${bytes} of at most ${LIMIT} bytes. ` : ''}
        Enter starts a new line. Ctrl+Enter sends the question (on a Mac: Cmd+Enter). An answer has at most about 350 words.</p>
      {!csrf && <p>To ask a question, first enter a pairing code above.</p>}
      {/* Without the attribute `disabled`, because that would take the focus away as soon as the question is sent. */}
      <div className="actions"><button aria-disabled={!ready} onClick={event=>{if(event.detail>1) event.preventDefault();}}>Ask</button>
        {unresolved && <button type="button" ref={second} aria-disabled={phase!=='UNKNOWN' && (!csrf || stopping)}
          onClick={event=>{if(event.detail>1) return;if(phase!=='UNKNOWN') void stop();else {setNotice('Checking…');void follow(id);}}}>{phase==='UNKNOWN' ? 'Check again' : 'Stop'}</button>}</div>
    </form>
    {(phase==='POSTING' || phase==='ACTIVE') && <progress aria-label="Panestria is working"/>}
    <p role="status" data-testid="ask-notice">{notice}</p>
    {partial && <><h3>{phase==='POSTING' ? 'Answer, still being written' : 'Incomplete answer: the rest did not come'}</h3>
      <pre className={letters(partial)} data-testid="ask-partial" dir="auto">{partial}</pre></>}
    {asked && <><h3>{receipt?.request_id===id ? 'Your question' : 'Earlier question'}</h3><pre className="asked prose" data-testid="ask-asked" dir="auto">{asked}</pre></>}
    {/* Screen readers read what is added here: the finished answer, once. */}
    <div aria-live="polite">{answer!==null && <><h3>Answer</h3><pre className={letters(answer)} data-testid="ask-answer" dir="auto">{answer}</pre>
      {receipt?.usage?.finish_reason==='length' && <p data-testid="ask-cut">The answer was cut because it reached its maximum length.</p>}</>}</div>
    {receipt?.state==='COMPLETED' && (used.length ? <><h3>Memories used for this answer</h3>
      <ol className="used" ref={memories} data-testid="ask-memories">{used.map(({item,sha256},i)=>(allTexts || i<TEXTS) && <li key={item}>
        <span dir="auto">{texts[item] ?? 'A memory'}</span> <button type="button" aria-label={`Open memory ${i+1}`} onClick={()=>openMemory(item,sha256)}>Open</button></li>)}</ol>
      {used.length>TEXTS && !allTexts && <button type="button" onClick={()=>{flushSync(()=>setAllTexts(true));memories.current?.children[TEXTS]?.querySelector('button')?.focus();}}>Show all {used.length} memories</button>}</> :
      <p>No memory was used.</p>)}
    <details><summary>Technical details</summary>
      <p>Runs with the label RESTRICTED: offline, without a profile, and without keeping the answer.</p>
      {id && <p>Request ID <code data-testid="ask-id">{id}</code></p>}
      {record && <><p>Record of <code>{record.request_id}</code>: <strong data-testid="ask-state">{record.state}</strong> · {record.code ?? 'no error code'}</p>
        <p>Model <code>{record.model_ref}</code> · label {record.privacy_label}</p>
        <p>Context pack <code>{record.context_pack_id}</code> · trace <code>{record.trace_id}</code></p>
        <p>Source IDs: {record.sources.map((source,i)=><code key={i}>{i+1}: {String(source.source_id??source.id??'unavailable')} </code>)}</p>
        <p>Times and tokens: {usage ? Object.entries(usage).map(([name,value])=>`${name.replaceAll('_',' ')} ${String(value)}`).join(' · ') : 'not measured, because there was no complete answer.'}</p></>}
      <form onSubmit={event=>void inspect(event)}><label htmlFor="ask-receipt">Look up a request by its ID</label>
        <div className="actions"><input id="ask-receipt" className="receipt-id" value={lookup} onChange={e=>setLookup(e.target.value)}
          autoComplete="off" spellCheck={false} required/><button>Look up</button></div></form>
      <p role="status" data-testid="ask-lookup-notice">{lookupNotice}</p></details>
  </section>;
}
