import {Busy, Denied, Faulted, Refused, json, noticeChange, poll} from './client';
import type {components} from './schema';
// The owner's phone only shows the work, and its server refuses everything else. So this page has no field and no button
// there that would change something.
export const phone = document.getElementById('root')?.dataset.phoneObserver==='true';
// The time of the computer, which the work and the questions go by. The clock of a phone can be ahead of it or behind, and
// can be set back while the computer is silent. So at least as much time has passed as this page counted since the last
// overview. The laptop's page runs on that computer.
let ahead = 0, last = {time:-Infinity, counted:0};
export const there = () => Math.max(Date.now()-ahead,last.time+performance.now()-last.counted);
export type View = components['schemas']['FleetView'];
export type Page = components['schemas']['ThreadPage'];
export type Thread = components['schemas']['ThreadSummary'];
export type Entry = components['schemas']['ThreadEntry'];
export type Asked = components['schemas']['StoredRequest'];
export type Changes = components['schemas']['Changes'];
export type ChangedFile = components['schemas']['ChangedFile'];
export type Agent = Thread['agent'];
type Handover = components['schemas']['Handover'];
export type Waiting = {id:string, thread_id:string, expires_at:string};
// What the owner wrote for an agent. `confirmed` is when the server had it: then the history says what became of it.
// `after` is the question whose no goes first. `unsure`: no answer came, so it may have arrived. That stays until the server says more. `stopped`: the owner
// stopped the work while it was on its way. `kind` is empty as long as the server cannot have it.
export type Message = {id:string, text:string, state:'waiting'|'sending'|'failed'|'sent', kind?:'MESSAGE'|'STEER', error:string, confirmed:number, after?:string, unsure?:boolean, stopped?:boolean};
export type Begun = {id:string, agent:Agent, title:string, folder:string, made:boolean, at:string, handed?:string};
// What the owner has not committed, so that the new work does not have it. `files` are the first of them, or null if nobody knows.
export type Unseen = {files:string[]|null, more:boolean};
export type Answer = {allow:boolean, thread:string, state:'sending'|'done'|'failed', error:string, unsure?:boolean};
type History = {page:Page|null, at:number, older:Entry[], before:number|null, stale:boolean, loading:boolean};
export type Wrong = {thread:string, text:string, unsure:boolean};
// What outlives the end of a session, but not a logout: words that were not sent, and answers of which the owner does
// not know yet that they did not count. Nothing of it is sent by itself. `about` is the question that a draft is about.
// `handed` is the work from the Claude app that the field holds, until the field is empty again. What it chose goes with it.
type Where = {agent?:Agent, folder?:string, typed:string};
export type Choice = Where & {handed?:string, instead?:{of:Where, by:Where}};
export type Kept = {messages:Map<string,Message[]>, begun:Map<string,Begun>, drafts:Map<string,string>, about:Map<string,string>, choice:Choice, looked:Map<string,number>, answers:Map<string,Answer>, wrong:Map<string,Wrong>, unseen:Map<string,Unseen>};
export const nothing = (): Kept => ({messages:new Map(), begun:new Map(), drafts:new Map(), about:new Map(), choice:{typed:''}, looked:new Map(), answers:new Map(), wrong:new Map(), unseen:new Map()});
export const vendor: Record<Agent,string> = {'claude-code':'Claude Code', codex:'Codex', cursor:'Cursor', copilot:'Copilot'};
export const maker: Record<Agent,string> = {'claude-code':'Anthropic', codex:'OpenAI', cursor:'Cursor', copilot:'GitHub'};
export const NEW = '';  // The draft of new work.
const TITLE = 200, KEPT_REQUESTS = 20, FLOOR = 500, WRITING = 5000, CLOSING = 15000;
const unknown = 'Panestria did not answer, so nobody knows whether this arrived. Try again: it is taken only once.';
const ENDED = 'Your session ended, so nobody knows whether this arrived. Try again: it is taken only once.';
const reason = (error: unknown) => error instanceof Refused || error instanceof Busy || error instanceof Faulted ? error.message : unknown;
const lost = (error: unknown) => !(error instanceof Refused || error instanceof Busy);  // Then it may have arrived.
const code = (error: unknown) => error instanceof Refused ? error.code : '';
const STOPPED = 'This was not sent, because you stopped the work first.';
export const live = (thread: Thread) => ['IDLE','WORKING','NEEDS_YOU','STILL_RUNNING'].includes(thread.state) && !thread.can_start;
export const inTurn = (thread: Thread) => live(thread) && ['WORKING','NEEDS_YOU'].includes(thread.state);
// Work is named after the first line of its first message. The server takes no control characters in a name.
export const named = (words: string) => [...words.trim().split('\n')[0]!.replace(/\p{C}/gu,' ').replace(/\s+/g,' ').trim()].slice(0,TITLE).join('') || 'New work';
const unsettled = (entry: Entry) => entry.request_state==='WAITING' || entry.order_state==='TAKEN' || entry.order_state==='WAITING';

// Everything the page knows, from one login to its end. The views only show it. So what the owner wrote belongs to its
// thread and not to the view that is open, and a late reply can only change the thread that it is about.
export class Fleet {
  view: View|null = null; stale = false; over = false; mismatch = false; note: {text:string, thread:string, request:string}|null = null;
  heard = 0;  // When the last overview came, by the time of the computer.
  readonly answers: Map<string,Answer>; readonly asked = new Map<string,Asked>(); readonly stops = new Map<string,string>();
  private readonly stopped = new Map<string,number>();
  private readonly histories = new Map<string,History>(); private readonly followed = new Set<string>(); private readonly sending = new Set<string>(); private readonly turning = new Map<string,number>(); private readAt = -Infinity; private closedAt = -Infinity;
  private readonly halts = new Map<string,Promise<boolean>>();  // Stops on their way. True: nobody knows whether it arrived.
  private readonly chose = {agent:0,folder:0}; private readonly wroteAt = new Map<string,number>(); private readonly wanted = new Map<string,number>(); private readonly checking = new Set<string>();
  private readonly end = new AbortController(); private readonly listeners = new Set<() => void>(); private version = 0;
  constructor(readonly csrf: string|null, private readonly scopes: string, private readonly denied: (reason: Denied) => void, private readonly kept: Kept) {
    this.answers = kept.answers;
    for(const answer of this.answers.values()) if(answer.state==='sending') Object.assign(answer,{state:'failed',unsure:true,error:'Your session ended before Panestria confirmed your answer.'});
    for(const [thread,messages] of kept.messages) {const no = messages.find(({state,after})=>state==='waiting' && after); if(no) this.giveBack(thread,no);}
    for(const messages of kept.messages.values()) for(const message of messages) {
      if(message.state==='sending') Object.assign(message,{state:'failed',unsure:true,error:ENDED});
      else if(message.state!=='sent') Object.assign(message,{state:'failed',after:undefined,error:message.error || (message.unsure ? ENDED : 'Your session ended before this was sent.')});
    }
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
          const found = await json<{session_scopes?:string[], private_phone_enabled?:boolean, agents_watched?:boolean}>('/v1/mission/capabilities',this.end.signal);
          this.mismatch = (found.session_scopes ?? []).join(' ')!==this.scopes || phone!==(found.private_phone_enabled===true && found.agents_watched===true);
          if(this.mismatch) {this.tell(); return;}
        }
        const began = performance.now(), from = Date.now(), view = await json<View>('/v1/agents',this.end.signal,undefined,undefined,8000,1<<20);
        if(!Array.isArray(view.threads) || !Array.isArray(view.waiting) || !Array.isArray(view.agents) || !Array.isArray(view.said) ||
           (this.view && (view.owner_id!==this.view.owner_id || view.project_id!==this.view.project_id))) throw new Error('Unconfirmed agents.');
        for(const {id,folder} of view.threads) {
          // The server writes the folder out. The project that the owner chose stays the same one.
          const begun = this.kept.begun.get(id); if(folder && begun && begun.folder===this.kept.choice.folder) this.kept.choice.folder = folder;
          this.kept.begun.delete(id);
          if(this.messages(id).some(({unsure})=>unsure)) void this.check(id);
        }
        // An answer that did not count is told when its question is gone. The overview has only the first questions, so the
        // history of the open work may still show it. An answer that counted stays, so that no late history brings its
        // question back.
        const waits = new Set(view.waiting.map(({id})=>id)), shown = (id: string, thread: string) => waits.has(id) || (view.more_waiting && this.followed.has(thread) && this.history(thread).page?.entries.some(entry=>entry.request_id===id && entry.request_state==='WAITING'));
        for(const [id,{state,allow,thread,error,unsure}] of this.answers) if(state==='failed' && !shown(id,thread)) {
          this.kept.wrong.set(id,{thread,unsure:Boolean(unsure),text:unsure ? `Nobody knows whether your “${allow ? 'yes' : 'no'}” to an earlier question counted. What became of it stands in the history below.` : `Your “${allow ? 'yes' : 'no'}” to an earlier question did not count. ${error}`});
          this.answers.delete(id);
        }
        for(const id of this.asked.keys()) if(this.asked.size>KEPT_REQUESTS && !waits.has(id) && !this.wanted.get(id)) this.asked.delete(id);
        for(const [id,at] of this.stopped) if(at<began) {this.stopped.delete(id); this.stops.delete(id);}
        if(view.waiting.some(({id,thread_id})=>thread_id===this.note?.thread && id!==this.note.request)) this.note = null;
        if(view.running+view.may_run<view.running_limit) this.closedAt = -Infinity;
        const observed = Date.parse(view.observed_at);  // That was between the question and the answer.
        if(phone && Number.isFinite(observed)) {
          ahead = Math.min(Math.max(ahead,from-observed),Date.now()-observed); last = {time:Date.now()-ahead,counted:performance.now()};
        }
        this.view = view; this.readAt = began; this.heard = there(); this.stale = false;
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
  // Answers of this thread that did not count, or perhaps not. The page says so until the owner has read it.
  wrong = (id: string): Wrong[] => [...this.kept.wrong.values()].filter(({thread})=>thread===id);
  understood(id: string): void {for(const [request,{thread}] of this.kept.wrong) if(thread===id) this.kept.wrong.delete(request); this.tell();}
  private open = (request: string) => this.answers.get(request)?.state!=='done';
  waiting = (id: string): Waiting[] => (this.view?.waiting ?? []).filter(request=>request.thread_id===id && this.open(request.id));
  // The question that waits. A history can know it before the overview, but one that is older than the overview does not
  // bring back what is over.
  asks(id: string): string|null {
    const {page,at} = this.history(id), newer = at>this.readAt || (this.thread(id)?.waiting_requests ?? 0)>0;
    return this.waiting(id)[0]?.id ?? (newer ? page?.entries.find(entry=>entry.request_state==='WAITING' && entry.request_id && this.open(entry.request_id))?.request_id : null) ?? null;
  }

  // --- What the owner writes ---
  draft = (id: string) => this.kept.drafts.get(id) ?? '';
  about = (id: string) => this.kept.about.get(id) ?? null;
  write(id: string, text: string, about?: string) {
    this.wroteAt.set(id,performance.now()); if(text) this.kept.drafts.set(id,text); else this.kept.drafts.delete(id);
    if(text && about) this.kept.about.set(id,about); else this.kept.about.delete(id);
    if(id===NEW && !text) this.unpropose(); this.tell();
  }
  // The words of a no that did not arrive go back into their field, with what waited behind them, before what the owner
  // has written there since. So nothing arrives without the words that came before it.
  private giveBack(id: string, message: Message) {
    const all = this.messages(id), at = all.indexOf(message), back = all.filter(({state},index)=>index>=at && state==='waiting');
    this.kept.messages.set(id,all.filter(one=>!back.includes(one))); this.write(id,[...back.map(({text})=>text),this.draft(id)].filter(Boolean).join('\n\n'),message.after);
  }
  // Whether the owner writes there now, also between two messages.
  writing = (id: string) => this.draft(id)!=='' || performance.now()-(this.wroteAt.get(id) ?? -Infinity)<WRITING;
  messages = (id: string): Message[] => this.kept.messages.get(id) ?? [];
  begun = (): Begun[] => [...this.kept.begun.values()].reverse();
  unsent = () => [...this.kept.messages.values()].flat().filter(message=>message.state!=='sent').length+this.kept.drafts.size;
  unread = () => this.kept.wrong.size>0;
  unseen = (id: string): Unseen|null => this.kept.begun.get(id)?.made===false ? null : this.kept.unseen.get(id) ?? null;
  seen(id: string): void {this.kept.unseen.delete(id); this.tell();}
  begin(agent: Agent, folder: string, text: string, handed?: string): string {
    const id = crypto.randomUUID();
    this.kept.begun.set(id,{id,agent,title:named(text),folder,made:false,at:new Date().toISOString(),handed});
    this.say(id,text); return id;
  }
  say(id: string, text: string, after?: string): void {
    this.note = null; if(this.stops.get(id)) this.stops.delete(id);
    this.kept.messages.set(id,[...this.messages(id),{id:crypto.randomUUID(),text,state:'waiting',error:'',confirmed:Infinity,after}]);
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
  // `own` is what the owner has just changed. The rest is only what the page offered.
  choose(choice: Partial<Choice>, own?: 'agent'|'folder') {if(own) this.chose[own]++; Object.assign(this.kept.choice,choice); this.tell();}
  // Takes back what was not sent, with everything that waited behind it, in its order. Only the words of a no that is on
  // its way go on waiting for it, and what is behind them. New work that the server does not have is gone with it.
  takeBack(id: string): string {
    const all = this.messages(id); if(all.some(({state})=>state==='sending')) return '';
    const no = all.findIndex(({state,after})=>state==='waiting' && after), back = all.filter(({state},index)=>state!=='sent' && (no<0 || index<no)), words = back.map(({text})=>text).join('\n\n');
    this.kept.messages.set(id,all.filter(one=>!back.includes(one)));
    if(this.kept.begun.get(id)?.made===false) this.kept.begun.delete(id);
    this.tell(); return words;
  }
  // --- What the Claude app proposes ---
  // What the owner has begun to start is not offered twice.
  proposed = () => {const taken = new Set(this.begun().map(({handed})=>handed)); return (this.view?.handed_over ?? []).filter(({id})=>!taken.has(id));};
  // Claude's words have left the field. The project and the AI that came with them go too, unless the owner chose others since.
  private unpropose() {
    const choice = this.kept.choice, {instead} = choice; choice.handed = choice.instead = undefined; if(!instead) return;
    const {of,by} = instead; if(choice.agent===by.agent) choice.agent = of.agent;
    if(choice.folder===by.folder && choice.typed===by.typed) Object.assign(choice,{folder:of.folder,typed:of.typed});
  }
  // Into the field for new work, where the owner reads it, changes it and starts it. '' is a yes.
  async propose(id: string): Promise<string> {
    const full = 'You have written something below. Start it or clear it first, so that nothing is lost.';
    if(this.draft(NEW)) return full; const before = {...this.chose};
    try {
      const found = await json<Handover>(`/v1/agents/handovers/${id}`,this.end.signal,undefined,undefined,8000,1<<20); if(this.over) return '';
      if(found.id!==id || !found.text) throw new Error('Unconfirmed work.');
      if(this.draft(NEW)) return full;  // Written meanwhile.
      const known = found.folder && this.view?.threads.some(({folder})=>folder===found.folder);
      // What the owner chose while the answer was on its way stays.
      const {agent,folder,typed} = this.choice(), of = {agent,folder,typed}, by: Where = {...of,...(found.agent && this.chose.agent===before.agent && {agent:found.agent}),...(found.folder && this.chose.folder===before.folder && (known ? {folder:found.folder,typed:''} : {folder:'',typed:found.folder}))};
      this.write(NEW,found.text); this.choose({handed:id,...by,instead:{of,by}});
      return '';
    } catch(error) {return this.refused(error) ? '' : lost(error) ? 'Panestria did not answer. Try again.' : reason(error);}
  }
  async dismiss(id: string): Promise<string> {
    try {
      await this.post(`/v1/agents/handovers/${id}/remove`,{});
      if(this.view) this.view = {...this.view,handed_over:(this.view.handed_over ?? []).filter(one=>one.id!==id)};
      this.tell(); return '';
    } catch(error) {return this.refused(error) ? '' : lost(error) ? 'Panestria did not answer, so nobody knows whether this is removed. Look again in a moment.' : reason(error);}
  }
  // The first that was not sent, if it can be sent now. What failed, or waits for a no, holds back what comes after it.
  private next = (id: string): Message|undefined => {const first = this.messages(id).find(({state})=>state!=='sent'); return first?.state==='waiting' && !first.after ? first : undefined;};
  // One after the other, in the order in which they were written.
  private async deliver(id: string): Promise<void> {
    if(this.sending.has(id)) return; this.sending.add(id);
    try {
      while(!this.over && this.next(id)) {
        // It must not overtake a stop. The turn that ends would take it, and never read it.
        let doubtful = false; while(this.halts.has(id)) doubtful = await this.halts.get(id)!;  // The owner can stop again meanwhile.
        const next = this.over ? undefined : this.next(id); if(!next) return;
        if(doubtful) {Object.assign(next,{state:'failed',error:next.unsure ? unknown : 'This was not sent, because nobody knows whether your stop arrived.'}); return;}
        Object.assign(next,{state:'sending',stopped:false}); this.tell();
        try {await this.send(id,next); if(!this.over) Object.assign(next,{state:'sent',confirmed:performance.now(),unsure:false});}
        catch(error) {
          const earlier = !lost(error) && next.unsure && next.kind!==undefined;  // This try did not arrive. That says nothing about the one before it.
          if(!this.over) Object.assign(next,{state:'failed',error:earlier ? `${reason(error)} Nobody knows whether it arrived the first time.` : reason(error),unsure:earlier || lost(error)}); if(this.refused(error)) return;
          const {page,at} = this.history(id); if(page) this.settle(id,page,at);  // It can stand there already.
        }
        if(next.stopped && (next.state==='sent' || next.unsure)) this.halt(id,'INTERRUPT',true);  // It may have come after the stop, and begun a turn.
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
      const {agent,title,folder,handed} = begun;
      try {
        const {open_changes,more_changes} = await this.post<components['schemas']['TakenThread']>('/v1/agents/threads',{thread_id:id,agent,title,folder,...(handed && {handover_id:handed})}); begun.made = true;
        const files = Array.isArray(open_changes) ? open_changes : null;
        if(files?.length===0) this.kept.unseen.delete(id); else this.kept.unseen.set(id,{files,more:more_changes===true});
      } catch(error) {
        // The server may have made the work, and then it is not asked again. If it has not, nothing of this is shown.
        if(!this.kept.unseen.has(id)) this.kept.unseen.set(id,{files:null,more:false}); throw error;
      }
    }
    // Whether it works now, by what was read last, the list or the history. A message that was just handed over, or still
    // waits for the program to start, begins a turn that neither of them shows yet.
    const {page,at} = this.history(id), thread = page && at>this.readAt ? page.thread : this.thread(id);
    const begins = (this.turning.get(id) ?? -Infinity)>Math.max(at,this.readAt) || page?.waiting_orders.some(({text})=>text) || page?.entries.some(({text,order_state})=>text && order_state==='TAKEN');
    const turning = thread && (begins || inTurn(thread));
    if(!message.kind && turning && !thread.can_add)
      throw new Refused('turn_running',`${vendor[thread.agent]} takes no message while it works. Try again when it has finished, or stop it first.`);
    const stopped = () => {if(message.stopped) throw new Refused('stopped',STOPPED);};
    // Once the server may have it, a repeated order has to be the same one.
    const order = (kind: 'MESSAGE'|'STEER') => {stopped(); message.kind ??= kind; return this.post(`/v1/agents/threads/${id}/orders`,{order_id:message.id,kind:message.kind,text:message.text});};
    stopped(); if(!thread || thread.can_start) await this.run(id);
    try {await order(turning ? 'STEER' : 'MESSAGE');}
    catch(error) {
      if(code(error)!=='thread_not_running') throw error;
      message.kind = undefined; message.unsure = false; stopped();  // The server does not have it. Its program ended in the meantime.
      await this.run(id); await order('MESSAGE');
    }
    this.turning.set(id,performance.now());  // The agent works now, also before the next read says so.
  }
  // A stop does not wait for a message that is on its way, and what comes after that message is not sent any more. What
  // the owner writes after the stop is for the time after it, so that waits until the stop has its reply.
  stop(id: string, kind: 'INTERRUPT'|'CLOSE'): void {
    if(this.stops.get(id)==='') return;
    for(const message of this.messages(id)) {
      if(message.state==='waiting') Object.assign(message,{state:'failed',error:message.unsure ? unknown : STOPPED});
      if(message.state==='sending') message.stopped = true;
    }
    this.stops.set(id,''); this.stopped.delete(id); if(kind==='CLOSE') this.closedAt = performance.now(); this.halt(id,kind); this.tell();
  }
  halting = (id: string) => this.halts.has(id);
  // The copy of the project and what the agent remembers. '' is a yes, and anything else says what went wrong.
  async deleteFiles(id: string): Promise<string> {
    try {
      await this.post(`/v1/agents/threads/${id}/delete-files`,{});
      try {const page = await this.read(id,'',this.end.signal), mine = this.history(id); if(!this.over && page.thread.id===id && mine.page) mine.page = {...mine.page,thread:page.thread,files:page.files};} catch {/* The next read says it. */}
      this.tell(); return '';
    } catch(error) {return this.refused(error) ? '' : lost(error) ? 'Panestria did not answer, so nobody knows whether the files are deleted. This can take a while. Look again in a moment.' : reason(error);}
  }
  // What the AI changed in its copy. It is made for this question, so nobody keeps it. A text says what went wrong.
  async changes(id: string, signal: AbortSignal): Promise<Changes|string|null> {
    try {
      const found = await json<Changes>(`/v1/agents/threads/${id}/changes`,AbortSignal.any([signal,this.end.signal]),undefined,undefined,130000,12<<20);
      if(found.thread_id!==id || !Array.isArray(found.files)) throw new Error('Unconfirmed changes.');
      return found;
    } catch(error) {return signal.aborted || this.refused(error) ? null : lost(error) && !(error instanceof Faulted) ? 'Panestria did not answer. Look again in a moment.' : reason(error);}
  }
  // A new branch in the owner's project with exactly the changes that have this name.
  async takeChanges(id: string, tree: string): Promise<{branch:string, error:string}> {
    try {
      const {thread_id,branch} = await json<components['schemas']['TakenChanges']>(`/v1/agents/threads/${id}/take-changes`,this.end.signal,{tree},this.csrf ?? undefined,130000);
      if(thread_id!==id || !branch) throw new Error('Unconfirmed branch.');
      return {branch,error:''};
    } catch(error) {return {branch:'',error:this.refused(error) ? '' : lost(error) ? 'Panestria did not answer, so nobody knows whether this arrived. Look again: if it did, the branch is named here.' : reason(error)};}
  }
  // `again`: for a message that may have come after the stop. Then it is fine if nothing runs any more.
  private halt(id: string, kind: 'INTERRUPT'|'CLOSE', again = false): void {
    const before = this.halts.get(id), done = (async () => {
      let doubtful = false;
      try {await this.post(`/v1/agents/threads/${id}/orders`,{order_id:crypto.randomUUID(),kind,text:''}); this.stopped.set(id,performance.now()); noticeChange();}  // Until the next read, it stops.
      catch(error) {
        if(this.refused(error)) return false;
        doubtful = lost(error); if(!again || !code(error)) {this.closedAt = -Infinity; this.stopped.delete(id); this.stops.set(id,doubtful ? 'Panestria did not answer, so nobody knows whether this arrived. Look again before you repeat it.' : reason(error));}
      }
      this.tell(); return await before || doubtful;
    })();
    this.halts.set(id,done); void done.then(()=>{if(this.halts.get(id)===done) this.halts.delete(id);});
  }

  // Work that gave its place back may need some seconds until its program is gone.
  closing = () => performance.now()-this.closedAt<CLOSING;
  // Finished work, with nothing of the owner on its way to it or begun for it.
  idle = (thread: Thread) => thread.state==='IDLE' && live(thread) && !this.draft(thread.id) && this.messages(thread.id).every(({state,confirmed})=>state==='sent' && confirmed+WRITING<this.readAt);

  // --- What the agents ask ---
  // With `words`, a no also says what the agent should do instead. They are sent when the no has arrived.
  answer(asked: Asked, allow: boolean, words = ''): void {
    if(this.answers.get(asked.id)?.state==='sending' || this.answers.get(asked.id)?.state==='done') return;
    const thread = asked.thread_id, held = () => this.messages(thread).find(({after})=>after===asked.id);
    this.answers.set(asked.id,{allow,thread,state:'sending',error:''}); this.note = null;
    if(words) {this.write(thread,''); this.say(thread,words,asked.id);}
    this.tell();
    void (async () => {
      try {
        await this.post(`/v1/agents/requests/${asked.id}/decision`,{sha256:asked.sha256,allow}); if(this.over) return;
        this.answers.set(asked.id,{allow,thread,state:'done',error:''}); const message = held(); if(message) message.after = undefined;
        if(!this.waiting(thread).length) this.note = {text:allow ? 'Allowed.' : 'Not allowed. The AI is told.',thread,request:asked.id};
        void this.deliver(thread);
      } catch(error) {
        if(this.refused(error)) return;
        this.answers.set(asked.id,{allow,thread,state:'failed',error:reason(error),unsure:lost(error)}); const message = held();
        if(message?.state==='waiting') this.giveBack(thread,message); else if(message) message.after = undefined;
      }
      this.tell();
    })();
  }
  // Read a request until it is there. It never changes. As long as a view wants it, it is kept.
  ask(id: string): () => void {
    this.wanted.set(id,(this.wanted.get(id) ?? 0)+1);
    const stop = new AbortController(), signal = AbortSignal.any([stop.signal,this.end.signal]);
    if(!this.asked.has(id)) void poll(async () => {
      try {
        const value = await json<Asked>(`/v1/agents/requests/${id}`,signal,undefined,undefined,30000,32<<20);
        if(value.id!==id || !/^[0-9a-f]{64}$/.test(value.sha256)) throw new Error('Unconfirmed request.');
        this.asked.set(id,value); stop.abort(); this.tell();
      } catch(error) {if(!signal.aborted) this.refused(error);}
    },signal);
    return () => {stop.abort(); const left = this.wanted.get(id)!-1; if(left) this.wanted.set(id,left); else this.wanted.delete(id);};
  }

  // --- The history of a thread ---
  history = (id: string): History => {
    let found = this.histories.get(id);
    if(!found) this.histories.set(id,found = {page:null,at:-Infinity,older:[],before:null,stale:false,loading:false});
    return found;
  };
  private read = (id: string, path: string, signal: AbortSignal) => json<Page>(`/v1/agents/threads/${id}${path}`,signal,undefined,undefined,8000,4<<20);
  // What the server had is in its history, or among what waits for the program. This page shows it from there.
  private settle(id: string, page: Page, began: number): void {
    const there = new Set([...page.entries.map(entry=>entry.order_id),...page.waiting_orders.map(order=>order.id)]);
    if(this.messages(id).some(message=>message.unsure && there.has(message.id))) this.turning.set(id,performance.now());  // It did arrive.
    const left = this.messages(id).filter(message=>message.state==='sending' || !there.has(message.id) && !(message.confirmed<began));
    if(left.length) this.kept.messages.set(id,left); else this.kept.messages.delete(id);
    if(this.next(id)) void this.deliver(id);  // What waited behind a message that did arrive, as the history says.
  }
  // Whether something arrived although no answer came. The history knows.
  private async check(id: string): Promise<void> {
    if(this.checking.has(id)) return; this.checking.add(id);
    try {const began = performance.now(), page = await this.read(id,'',this.end.signal); if(!this.over && page.thread.id===id && Array.isArray(page.entries)) {this.settle(id,page,began); this.tell();}}
    catch(error) {this.refused(error);} finally {this.checking.delete(id);}
  }
  follow(id: string): () => void {
    const stop = new AbortController(), signal = AbortSignal.any([stop.signal,this.end.signal]); this.followed.add(id);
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
        mine.page = page; mine.at = began; mine.stale = false; this.settle(id,page,began); this.tell();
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
    return () => {stop.abort(); this.followed.delete(id);};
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
