import {Busy, Denied, Faulted, Refused, json, noticeChange, poll} from './client';
import type {components} from './schema';
export type View = components['schemas']['FleetView'];
export type Page = components['schemas']['ThreadPage'];
export type Thread = components['schemas']['ThreadSummary'];
export type Entry = components['schemas']['ThreadEntry'];
export type Asked = components['schemas']['StoredRequest'];
export type Agent = Thread['agent'];
export type Waiting = {id:string, thread_id:string, expires_at:string};
// What the owner wrote for an agent. `confirmed` is when the server had it: then the history says what became of it.
export type Message = {id:string, text:string, state:'waiting'|'sending'|'failed'|'sent', kind?:'MESSAGE'|'STEER', error:string, confirmed:number};
export type Begun = {id:string, agent:Agent, title:string, folder:string, made:boolean, at:string};
export type Answer = {allow:boolean, state:'sending'|'done'|'failed', error:string};
type History = {page:Page|null, older:Entry[], before:number|null, stale:boolean, loading:boolean};
// What outlives the end of a session, but not a logout: words that were not sent. Nothing of it is sent by itself.
export type Choice = {agent?:Agent, folder?:string, typed:string};
export type Kept = {messages:Map<string,Message[]>, begun:Map<string,Begun>, drafts:Map<string,string>, choice:Choice, looked:Map<string,number>};
export const nothing = (): Kept => ({messages:new Map(), begun:new Map(), drafts:new Map(), choice:{typed:''}, looked:new Map()});
export const vendor: Record<Agent,string> = {'claude-code':'Claude Code', codex:'Codex', cursor:'Cursor', copilot:'Copilot'};
export const maker: Record<Agent,string> = {'claude-code':'Anthropic', codex:'OpenAI', cursor:'Cursor', copilot:'GitHub'};
export const NEW = '';  // The draft of new work.
const TITLE = 200, KEPT_REQUESTS = 20, FLOOR = 500;
const unknown = 'Panestria did not answer, so nobody knows whether this arrived. Try again: it is taken only once.';
const reason = (error: unknown) => error instanceof Refused || error instanceof Busy || error instanceof Faulted ? error.message : unknown;
const code = (error: unknown) => error instanceof Refused ? error.code : '';
export const live = (thread: Thread) => ['IDLE','WORKING','NEEDS_YOU','STILL_RUNNING'].includes(thread.state) && !thread.can_start;
export const inTurn = (thread: Thread) => live(thread) && ['WORKING','NEEDS_YOU'].includes(thread.state);
// Work is named after the first line of its first message. The server takes no control characters in a name.
export const named = (words: string) => [...words.trim().split('\n')[0]!.replace(/\p{C}/gu,' ').replace(/\s+/g,' ').trim()].slice(0,TITLE).join('') || 'New work';
const unsettled = (entry: Entry) => entry.request_state==='WAITING' || entry.order_state==='TAKEN' || entry.order_state==='WAITING';

// Everything the page knows, from one login to its end. The views only show it. So what the owner wrote belongs to its
// thread and not to the view that is open, and a late reply can only change the thread that it is about.
export class Fleet {
  view: View|null = null; stale = false; over = false; mismatch = false; note: {text:string, thread:string}|null = null;
  readonly answers = new Map<string,Answer>(); readonly asked = new Map<string,Asked>(); readonly stops = new Map<string,string>();
  private readonly stopped = new Map<string,number>();
  private readonly histories = new Map<string,History>(); private readonly sending = new Set<string>(); private readonly turning = new Map<string,number>(); private readAt = -Infinity;
  private readonly end = new AbortController(); private readonly listeners = new Set<() => void>(); private version = 0;
  constructor(readonly csrf: string|null, private readonly scopes: string, private readonly denied: (reason: Denied) => void, private readonly kept: Kept) {
    for(const message of [...kept.messages.values()].flat()) if(message.state!=='sent')
      Object.assign(message,{state:'failed',error:message.error || 'Your session ended before this was sent.'});
  }
  subscribe = (listener: () => void) => {this.listeners.add(listener); return () => {this.listeners.delete(listener);};};
  current = () => this.version;
  private tell() {if(this.over) return; this.version++; for(const listener of this.listeners) listener();}
  // After this, no reply that is still on its way changes anything, and nothing more is sent.
  close(): Kept {this.over = true; this.end.abort(); return this.kept;}
  private refused(error: unknown) {
    if(this.over) return true;
    if(!(error instanceof Denied)) return false;
    this.denied(error); return true;
  }

  start(): void {
    void poll(async () => {
      try {
        if(!this.view) {
          const {session_scopes} = await json<{session_scopes?:string[]}>('/v1/mission/capabilities',this.end.signal);
          this.mismatch = (session_scopes ?? []).join(' ')!==this.scopes;
          if(this.mismatch) {this.tell(); return;}
        }
        const began = performance.now(), view = await json<View>('/v1/agents',this.end.signal,undefined,undefined,8000,1<<20);
        if(!Array.isArray(view.threads) || !Array.isArray(view.waiting) || !Array.isArray(view.agents) || !Array.isArray(view.said) ||
           (this.view && (view.owner_id!==this.view.owner_id || view.project_id!==this.view.project_id))) throw new Error('Unconfirmed agents.');
        for(const {id} of view.threads) this.kept.begun.delete(id);
        // A request that is gone needs its answer no longer.
        const waits = new Set(view.waiting.map(({id})=>id));
        for(const [id,answer] of this.answers) if(!waits.has(id) && answer.state==='done') this.answers.delete(id);
        for(const id of this.asked.keys()) if(this.asked.size>KEPT_REQUESTS && !waits.has(id)) this.asked.delete(id);
        for(const [id,at] of this.stopped) if(at<began) {this.stopped.delete(id); this.stops.delete(id);}
        this.view = view; this.readAt = began; this.stale = false;
      } catch(error) {
        if(this.refused(error)) return;
        this.stale = true;
      }
      this.tell();
    },this.end.signal,()=>this.view && (this.view.running || this.view.may_run) ? 2000 : 10000,FLOOR);
  }
  thread = (id: string): Thread|undefined => this.view?.threads.find(thread=>thread.id===id) ?? this.histories.get(id)?.page?.thread;
  said = (id: string) => this.view?.said.find(({thread_id})=>thread_id===id)?.text ?? '';
  noted(): void {if(this.note) {this.note = null; this.tell();}}
  waiting = (id: string): Waiting[] => (this.view?.waiting ?? []).filter(request=>request.thread_id===id && this.answers.get(request.id)?.state!=='done');

  // --- What the owner writes ---
  draft = (id: string) => this.kept.drafts.get(id) ?? '';
  write(id: string, text: string) {if(text) this.kept.drafts.set(id,text); else this.kept.drafts.delete(id); this.tell();}
  messages = (id: string): Message[] => this.kept.messages.get(id) ?? [];
  begun = (): Begun[] => [...this.kept.begun.values()].reverse();
  unsent = () => [...this.kept.messages.values()].flat().filter(message=>message.state!=='sent').length+this.kept.drafts.size;
  begin(agent: Agent, folder: string, text: string): string {
    const id = crypto.randomUUID();
    this.kept.begun.set(id,{id,agent,title:named(text),folder,made:false,at:new Date().toISOString()});
    this.say(id,text); return id;
  }
  say(id: string, text: string): void {
    this.note = null; if(this.stops.get(id)) this.stops.delete(id);
    this.kept.messages.set(id,[...this.messages(id),{id:crypto.randomUUID(),text,state:'waiting',error:'',confirmed:Infinity}]);
    this.tell(); void this.deliver(id);
  }
  retry(id: string): void {
    for(const message of this.messages(id)) if(message.state==='failed') Object.assign(message,{state:'waiting',error:''});
    this.tell(); void this.deliver(id);
  }
  // How far the owner has seen the history of a thread.
  looked = (id: string) => this.kept.looked.get(id) ?? null;
  look(id: string, seq: number): void {this.kept.looked.set(id,seq);}
  choice = () => this.kept.choice;
  choose(choice: Partial<Choice>) {Object.assign(this.kept.choice,choice); this.tell();}
  // Takes back what was not sent. New work that the server does not have is gone with it.
  takeBack(id: string): string {
    if(this.sending.has(id)) return '';
    const words = this.messages(id).filter(message=>message.state==='failed').map(({text})=>text).join('\n\n');
    this.kept.messages.set(id,this.messages(id).filter(message=>message.state!=='failed'));
    if(this.kept.begun.get(id)?.made===false) this.kept.begun.delete(id);
    this.tell(); return words;
  }
  // One after the other, in the order in which they were written. What fails holds back what comes after it.
  private async deliver(id: string): Promise<void> {
    if(this.sending.has(id)) return; this.sending.add(id);
    try {
      for(let next: Message|undefined; !this.over && !this.messages(id).some(({state})=>state==='failed') && (next = this.messages(id).find(({state})=>state==='waiting'));) {
        next.state = 'sending'; this.tell();
        try {await this.send(id,next); if(!this.over) Object.assign(next,{state:'sent',confirmed:performance.now()});}
        catch(error) {if(!this.over) Object.assign(next,{state:'failed',error:reason(error)}); if(this.refused(error)) return;}
      }
    } finally {this.sending.delete(id); this.tell();}
  }
  private post = <T>(path: string, body: object) => json<T>(path,this.end.signal,body,this.csrf ?? undefined,15000);
  private run = async (id: string) => {
    try {await this.post(`/v1/agents/threads/${id}/run`,{});} catch(error) {if(code(error)!=='thread_already_running') throw error;}
  };
  private async send(id: string, message: Message): Promise<void> {
    const begun = this.kept.begun.get(id);
    if(begun && !begun.made) {
      const {agent,title,folder} = begun;
      await this.post('/v1/agents/threads',{thread_id:id,agent,title,folder}); begun.made = true;
    }
    const thread = this.thread(id), turning = thread && !thread.can_start && (inTurn(thread) || (this.turning.get(id) ?? -Infinity)>this.readAt);
    if(!message.kind && turning && !thread.can_add)
      throw new Refused('turn_running',`${vendor[thread.agent]} takes no message while it works. Try again when it has finished, or stop it first.`);
    if(!thread || thread.can_start) await this.run(id);
    // Once the server may have it, a repeated order has to be the same one.
    message.kind ??= turning ? 'STEER' : 'MESSAGE';
    const order = () => this.post(`/v1/agents/threads/${id}/orders`,{order_id:message.id,kind:message.kind,text:message.text});
    try {await order();}
    catch(error) {
      if(code(error)!=='thread_not_running') throw error;
      message.kind = 'MESSAGE';  // The server does not have it. Its program ended in the meantime.
      await this.run(id); await order();
    }
    this.turning.set(id,performance.now());  // The agent works now, also before the next read says so.
  }
  // A stop does not wait for a message that is on its way, and what comes after that message is not sent any more.
  stop(id: string, kind: 'INTERRUPT'|'CLOSE'): void {
    if(this.stops.get(id)==='') return;
    for(const message of this.messages(id)) if(message.state==='waiting') Object.assign(message,{state:'failed',error:'This was not sent, because you stopped the work first.'});
    this.stops.set(id,''); this.stopped.delete(id); this.tell();
    void (async () => {
      try {await this.post(`/v1/agents/threads/${id}/orders`,{order_id:crypto.randomUUID(),kind,text:''}); this.stopped.set(id,performance.now()); noticeChange();}  // Until the next read, it stops.
      catch(error) {if(this.refused(error)) return; this.stops.set(id,error instanceof Refused || error instanceof Busy ? error.message : 'Panestria did not answer, so nobody knows whether this arrived. Look again before you repeat it.');}
      this.tell();
    })();
  }

  // --- What the agents ask ---
  // With `words`, a no also says what the agent should do instead. They stay in the field until the no has arrived.
  answer(asked: Asked, allow: boolean, words = ''): void {
    if(this.answers.get(asked.id)?.state==='sending' || this.answers.get(asked.id)?.state==='done') return;
    this.answers.set(asked.id,{allow,state:'sending',error:''}); this.note = null; this.tell();
    void (async () => {
      try {await this.post(`/v1/agents/requests/${asked.id}/decision`,{sha256:asked.sha256,allow}); this.answers.set(asked.id,{allow,state:'done',error:''}); this.note = {text:allow ? 'Allowed.' : 'Not allowed. The AI is told.',thread:asked.thread_id};
        if(words && !this.over) {const note = this.note; this.write(asked.thread_id,''); this.say(asked.thread_id,words); this.note = note;}}
      catch(error) {if(this.refused(error)) return; this.answers.set(asked.id,{allow,state:'failed',error:reason(error)});}
      this.tell();
    })();
  }
  // Read a request until it is there. It never changes.
  ask(id: string): () => void {
    const stop = new AbortController(), signal = AbortSignal.any([stop.signal,this.end.signal]);
    if(!this.asked.has(id)) void poll(async () => {
      try {
        const value = await json<Asked>(`/v1/agents/requests/${id}`,signal,undefined,undefined,30000,32<<20);
        if(value.id!==id || !/^[0-9a-f]{64}$/.test(value.sha256)) throw new Error('Unconfirmed request.');
        this.asked.set(id,value); stop.abort(); this.tell();
      } catch(error) {if(!signal.aborted) this.refused(error);}
    },signal);
    return () => stop.abort();
  }

  // --- The history of a thread ---
  history = (id: string): History => {
    let found = this.histories.get(id);
    if(!found) this.histories.set(id,found = {page:null,older:[],before:null,stale:false,loading:false});
    return found;
  };
  private read = (id: string, path: string, signal: AbortSignal) => json<Page>(`/v1/agents/threads/${id}${path}`,signal,undefined,undefined,8000,4<<20);
  // What the server had is in its history, or among what waits for the program. This page shows it from there.
  private settle(id: string, page: Page, began: number): void {
    const there = new Set([...page.entries.map(entry=>entry.order_id),...page.waiting_orders.map(order=>order.id)]);
    const left = this.messages(id).filter(message=>message.state==='sending' || message.state==='waiting' || !there.has(message.id) && !(message.confirmed<began));
    if(left.length) this.kept.messages.set(id,left); else this.kept.messages.delete(id);
    if(!this.messages(id).some(({state})=>state==='sending' || state==='sent')) this.turning.delete(id);
  }
  follow(id: string): () => void {
    const stop = new AbortController(), signal = AbortSignal.any([stop.signal,this.end.signal]);
    void poll(async () => {
      if(this.kept.begun.get(id)?.made===false) return;  // The server does not know it yet.
      const mine = this.history(id);
      try {
        const began = performance.now(), page = await this.read(id,'',signal);
        if(signal.aborted) return;
        if(page.thread.id!==id || !Array.isArray(page.entries)) throw new Error('Unconfirmed thread.');
        // What the last page showed and this one does not is older now.
        const first = page.entries[0]?.seq ?? 0, known = mine.page;
        const gone = [...mine.older,...(known?.entries ?? [])].filter(entry=>entry.seq<first), last = gone.at(-1)?.seq;
        mine.older = last===undefined || last===first-1 ? gone : [];  // With a gap, start again from this page.
        if(!mine.older.length) mine.before = page.before;
        mine.page = page; mine.stale = false; this.settle(id,page,began); this.tell();
        // What was open when it left the page may be answered or delivered by now.
        const left = mine.older.filter(unsettled).at(-1);
        if(left) {
          const again = await this.read(id,`?before=${left.seq+1}`,signal);
          if(signal.aborted) return;
          mine.older = mine.older.map(entry=>again.entries.find(({seq})=>seq===entry.seq) ?? entry);
        }
      } catch(error) {
        if(signal.aborted || this.refused(error)) return;
        mine.stale = true;
      }
      this.tell();
    },signal,()=>{const thread = this.thread(id); return !thread || live(thread) || this.messages(id).length ? 2000 : 10000;},FLOOR);
    return () => stop.abort();
  }
  async earlier(id: string): Promise<void> {
    const mine = this.history(id), before = mine.before;
    if(mine.loading || before===null) return; mine.loading = true; this.tell();
    try {
      const value = await this.read(id,`?before=${before}`,this.end.signal);
      if(mine.before===before) {mine.older = [...value.entries,...mine.older]; mine.before = value.before;}  // Otherwise the history went on without it.
    } catch(error) {if(this.refused(error)) return; mine.stale = true;}
    finally {mine.loading = false; this.tell();}
  }
}
