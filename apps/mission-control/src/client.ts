import type { components } from './schema';
export type Activity = components['schemas']['ProjectActivity'];
export type Timeline = components['schemas']['ActivityTimeline'];
export type Event = components['schemas']['ActivityEvent'];
export type Scope = 'agents'|'activity'|'ask'|'build';
// A 401/403 refusal. Only the server's fixed code is kept (for example
// session_scope_denied: paired, but for another scope); the body is never shown.
export class Denied extends Error {
  constructor(readonly code = 'denied') {super('Pairing required or access denied.');}
}
export class NotCommitted extends Error {}
// The server took nothing from this request and says when to come back.
export class Busy extends Error {
  constructor(readonly seconds: number) {super(`The server is busy. Try again in ${seconds} seconds.`);}
}
let quietUntil = -Infinity;
const quiet = () => Math.max(0, quietUntil - performance.now());
// For how long no view of this page reads anything.
export const quietSeconds = () => Math.ceil(quiet() / 1000);
// Every view of this page waits as long: the server counts their requests together. Only attempts to pair have a budget
// of their own, so a refused one says nothing about the others.
function busy(response: Response, path: string): Busy | undefined {
  const seconds = Number(response.headers.get('Retry-After'));
  if (![429,503].includes(response.status) || !(seconds >= 1 && seconds <= 3600)) return undefined;
  if (response.status === 503 || !/^\/v1\/session\/(?:[a-z]+\/)?pair$/.test(path))
    quietUntil = Math.max(quietUntil, performance.now() + seconds * 1000);
  return new Busy(Math.ceil(seconds));
}
// The server refused a request, or has ended it, and says why: a fixed code, and a sentence for people if it has one.
export class Refused extends Error {
  constructor(readonly code: string, sentence = code) {
    super(sentence === code ? `The server refused this (${code}).` : sentence.slice(0, 500));
  }
}
// After a fault, and without its database, the server does not know here what it has recorded. So this is no refusal.
export class Faulted extends Error {}
const refusal = ({code, message}: {code?: unknown, message?: unknown}) => {
  if (typeof code !== 'string' || !/^[a-z0-9_]{1,80}$/.test(code)) return null;
  const refused = new Refused(code, typeof message === 'string' ? message : code);
  return /^(internal_error|database_(or_resource_)?unavailable)$/.test(code) ? new Faulted(refused.message) : refused;
};
const decimal = /^(0|[1-9][0-9]{0,18})$/;
export function cursor(value: unknown): value is string {
  return typeof value === 'string' && decimal.test(value) && BigInt(value) <= 9223372036854775807n;
}
export function event(value: unknown): value is Event {
  if (!value || typeof value !== 'object') return false;
  const x = value as Event;
  return cursor(x.seq) && typeof x.id === 'string' && /^[0-9a-f-]{36}$/.test(x.id) &&
    typeof x.kind === 'string' && x.kind.length <= 128 && typeof x.privacy_label === 'string';
}
export async function json<T>(path: string, signal: AbortSignal, body?: object, csrf?: string, timeoutMs = 8000, limit = 262144): Promise<T> {
  try {return JSON.parse(await bounded(await send(path, signal, body, csrf, timeoutMs), limit)) as T;}
  // Also after a failure: it may have been recorded. The views that read again show no session, loaded model or memory.
  finally {if (body && !/^\/(v1\/session|v1\/ask\/load|v2\/memory)/.test(path)) noticeChange();}
}
// The complete answer to a question. Until it is there, `onText` gets every new part of what the model writes. That is
// neither complete nor confirmed, and like every answer it is untrusted: show it as text, never as HTML.
export async function ask<T>(signal: AbortSignal, body: object, csrf: string, timeoutMs: number, onText: (text: string) => void): Promise<T> {
  try {
    const response = await send('/v1/ask', signal, body, csrf, timeoutMs, 'text/event-stream');
    // Without any text, for example for a request that is already known, the reply is an ordinary one.
    if (!streams(response)) return JSON.parse(await bounded(response, 262144)) as T;
    let size = 0;
    for await (const frame of frames(response, 262144)) {
      const [name, data] = frame.split('\ndata: ');
      if (name === 'event: answer') return JSON.parse(data) as T;
      if (name === 'event: error') {
        const body = JSON.parse(data) as {code?: unknown}, {code} = body;
        if (code === 'unauthorized' || code === 'csrf_denied') throw new Denied(code);
        throw refusal(body) ?? new Error('Server unavailable or request denied.');
      }
      if (name !== 'event: text') continue;
      const {text} = JSON.parse(data) as {text: string};
      size += text.length; if (size > 262144) throw new Error('Response exceeds local view limit.');
      onText(text);
    }
    throw new Error('The answer broke off.');
  } finally {noticeChange();}
}
async function send(path: string, signal: AbortSignal, body: object | undefined, csrf: string | undefined, timeoutMs: number, accept?: string): Promise<Response> {
  const response = await fetch(path, {method: body ? 'POST' : 'GET', credentials: 'same-origin',
    mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: AbortSignal.any([signal,AbortSignal.timeout(timeoutMs)]), headers: {
      ...(body ? {'Content-Type': 'application/json', ...(csrf ? {'X-Panestria-CSRF': csrf} : {})} : {}), ...(accept ? {Accept: accept} : {})},
    body: body ? JSON.stringify(body) : undefined});
  const wait = busy(response, path); if (wait) throw wait;
  if (response.status === 401 || response.status === 403) throw await denial(response);
  if (!response.ok) {
    if(body && /^\/v1\/mission\/build\/plans(?:\/[0-9a-f-]{36}\/accept)?$/.test(path) &&
       [409,422].includes(response.status) && response.headers.get('X-Panestria-Mutation')==='NOT_COMMITTED')
      throw new NotCommitted('This request was rejected before commit.');
    const refused = /^\/(v1\/a(sk|gents)|v2\/memory)/.test(path) ? refusal(JSON.parse(await bounded(response, 4096))) : null;
    if (refused) throw refused;
    throw new Error('Server unavailable or request denied.');
  }
  return response;
}
const streams = (response: Response) => response.headers.get('content-type')?.startsWith('text/event-stream') ?? false;
// The events of a stream, one after the other.
async function* frames(response: Response, limit: number): AsyncGenerator<string> {
  const reader = response.body?.getReader(); if (!reader) throw new Error('Missing event connection.');
  const decoder = new TextDecoder(); let pending = '';
  try {
    for (;;) {
      const {value, done} = await reader.read(); if (done) return;
      pending += decoder.decode(value, {stream:true});
      if (pending.length > limit) throw new Error('Event exceeds local view limit.');
      let end: number;
      while ((end = pending.indexOf('\n\n')) >= 0) {
        const frame = pending.slice(0,end); pending = pending.slice(end+2);
        yield frame;
      }
    }
  } finally {await reader.cancel().catch(() => {});}
}
// Bounded response retention; error messages never echo bodies, URLs or private data.
async function bounded(response: Response, limit: number): Promise<string> {
  const reader = response.body?.getReader();
  if (!reader) throw new Error('Missing response.');
  let size = 0, text = '';
  const decoder = new TextDecoder();
  try {
    for (;;) { const {value, done} = await reader.read(); if (done) break;
      size += value.length; if (size > limit) throw new Error('Response exceeds local view limit.');
      text += decoder.decode(value, {stream: true});
    }
    return text + decoder.decode();
  } finally { await reader.cancel(); }
}
async function denial(response: Response): Promise<Denied> {
  try {
    const code: unknown = JSON.parse(await bounded(response, 4096))?.code;
    return new Denied(typeof code === 'string' && /^[a-z_]{1,64}$/.test(code) ? code : undefined);
  } catch { return new Denied(); }
}
export function validateTimeline(value: Timeline, goal: string, scope: Activity): Timeline {
  if (value.owner_id !== scope.owner_id || value.project_id !== scope.project_id ||
      value.snapshot?.goal_id !== goal || value.view_authority !== 'READ_ONLY_METADATA' ||
      value.acceptance_authority !== 'NONE' || !cursor(value.next_cursor) || !cursor(value.snapshot.cursor) ||
      !Array.isArray(value.events) || value.events.length > 50 || !value.events.every(event) ||
      !Array.isArray(value.snapshot.tasks) || typeof value.snapshot.status !== 'string' ||
      typeof value.resync !== 'boolean') throw new Error('Unconfirmed timeline response.');
  return value;
}
export function mergeEvents(prior: Event[], page: Timeline): Event[] {
  const entries = new Map((page.resync ? [] : prior).map(e => [e.id, e]));
  for (const item of page.events) entries.set(item.id, item);
  const bySequence = new Map<string, Event>();
  for (const item of entries.values()) {
    const same = bySequence.get(item.seq);
    if (same && same.id !== item.id) throw new Error('Ambiguous timeline sequence.');
    bySequence.set(item.seq, item);
  }
  return [...bySequence.values()].sort((a,b) => BigInt(a.seq) < BigInt(b.seq) ? -1 : 1).slice(-200);
}
const hidden = () => document.visibilityState === 'hidden';
const page = new EventTarget();
// The open goal has changed or this page sent something, so everything on the page may be out of date.
export function noticeChange(): void {page.dispatchEvent(new Event('change'));}
// Waits `ms`, or less if `signal` aborts or, with `early`, if the page changed or is shown again.
export function pause(ms: number, signal: AbortSignal, early = false): Promise<void> {
  return new Promise(resolve => {
    const done = () => {clearTimeout(timer); signal.removeEventListener('abort', done);
      page.removeEventListener('change', done); document.removeEventListener('visibilitychange', shown); resolve();};
    const shown = () => {if (!hidden()) done();};
    const timer = setTimeout(done, ms);
    signal.addEventListener('abort', done);
    if (early) {page.addEventListener('change', done); document.addEventListener('visibilitychange', shown);}
    if (signal.aborted) done();
  });
}
// A hidden tab reads nothing. Its last view goes stale as usual, and is read again at once when the tab is shown.
// Nor does any tab while the server wants none of it.
export async function whenReadable(signal: AbortSignal): Promise<void> {
  while ((hidden() || quiet()) && !signal.aborted) await pause(hidden() ? 3600000 : quiet(), signal, hidden());
}
const FLOOR = 2000;
// Reads now, and again after `next()` ms or as soon as the page changed, but never twice within `floor` ms.
export async function poll(read: () => Promise<void>, signal: AbortSignal, next: () => number = () => 10000, floor = FLOOR): Promise<void> {
  for (;;) {
    await whenReadable(signal); if (signal.aborted) return;
    let changed = false; const mark = () => {changed = true;}; page.addEventListener('change', mark);
    try {await read(); await pause(floor, signal);} finally {page.removeEventListener('change', mark);}
    if (!changed) await pause(Math.max(0, next() - floor), signal, true);
    if (signal.aborted) return;
  }
}
// For views that check protected evidence. The server locks the Build's tasks for that, so a running Build may have to
// wait. So these views read every ten seconds, and never earlier. Only opening one, or a logout, starts it anew.
export async function pollEvidence(read: () => Promise<void>, signal: AbortSignal): Promise<void> {await poll(read, signal, undefined, 10000);}
// SSE is a change notification. Only a fresh canonical JSON snapshot advances the
// display/cursor. Reconnect/backfill uses that cursor, never optimistic events.
// Tells whether there was a change; after ten seconds without one the caller reads a new snapshot anyway.
export async function waitForChange(path: string, after: string, signal: AbortSignal): Promise<boolean> {
  const timeout = new AbortController();
  const timer = setTimeout(() => timeout.abort(), 10000);
  try {
    const response = await fetch(`${path}?after=${after}`, {credentials: 'same-origin', cache: 'no-store',
      headers: {Accept: 'text/event-stream'}, signal: AbortSignal.any([signal, timeout.signal])});
    const wait = busy(response, path); if (wait) throw wait;
    if (response.status === 401 || response.status === 403) throw await denial(response);
    if (!response.ok || !streams(response)) throw new Error('Event connection unavailable.');
    for await (const frame of frames(response, 131072)) {
      if (frame.includes('event: error')) {
        const refused = /"code":"?(unauthorized|origin_denied)/.exec(frame.replaceAll(' ',''));
        if (refused) throw new Denied(refused[1]);
        throw new Error('Event connection unavailable.');
      }
      if (/^event: (task-event|resync)$/m.test(frame)) return true;
    }
    return false;
  } catch (error) { if (!timeout.signal.aborted || signal.aborted) throw error; return false;
  } finally { clearTimeout(timer); }
}
