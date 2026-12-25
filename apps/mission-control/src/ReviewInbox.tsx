import {useEffect,useRef,useState} from 'react';
import {Denied,json,poll} from './client';
import type {components} from './schema';
type Inbox=components['schemas']['ReviewInbox'];
export function ReviewInbox({owner,project,now,paused,canInspectPlan,onPlan,onGoal,deny}:{owner:string,project:string,now:number,paused:boolean,canInspectPlan:boolean,onPlan:(id:string)=>void,onGoal:(id:string)=>void,deny:()=>void}) {
  const [view,setView]=useState<Inbox|null>(null),[after,setAfter]=useState<string|null>(null),[version,setVersion]=useState(0),[at,setAt]=useState(0);
  const [notice,setNotice]=useState('Looking for reviews…');const denyRef=useRef(deny);denyRef.current=deny;
  useEffect(()=>{if(paused)return;const controller=new AbortController();setView(null);setAt(0);setNotice('Looking for reviews…');
    const read=async()=>{try{const value=await json<Inbox>(`/v1/activity/reviews?limit=16${after?`&after=${after}`:''}`,controller.signal);
      if(value.owner_id!==owner || value.project_id!==project || value.view_authority!=='READ_ONLY_METADATA' || value.decision_authority!=='NONE' || !Array.isArray(value.entries) || value.entries.length>16)throw new Error('Unconfirmed inbox');
      if(controller.signal.aborted)return;setView(value);setAt(performance.now());setNotice(value.entries.length?'These plans and approvals are pending.':after?'No more pending reviews.':'No pending reviews.');
    }catch(error){if(controller.signal.aborted)return;setView(null);setAt(0);if(error instanceof Denied)denyRef.current();else setNotice('Pending reviews UNCONFIRMED. Entries hidden; retry or return to first page.');}};
    void poll(read,controller.signal);return()=>controller.abort();
  },[owner,project,after,version,paused]);
  const fresh=!!view && now-at<15000;
  return <section aria-label="Pending review inbox"><h2>Pending reviews</h2><p role="status" data-testid="inbox-notice">{notice}{view && !fresh?' STALE / UNCONFIRMED.':''}</p>
    <p className="muted">Plans that you have not accepted, and actions that need your approval. The first to expire is first. This list decides nothing.</p>
    {fresh && view && <><p className="muted">Read at {new Date(view.observed_at).toLocaleString()}.</p>
      {!!view.entries.length && <div className="scroll"><table><thead><tr><th>Review</th><th>State</th><th>Expires</th><th>Inspect</th></tr></thead><tbody>
        {view.entries.map(entry=><tr key={`${entry.kind}:${entry.id}`} data-review-id={entry.id}>
          <td>{entry.kind==='PLAN'?'Plan consent':'Action approval'}<br/><code>{entry.id}</code><br/>Goal <code>{entry.goal_id}</code></td>
          <td>{entry.canonical_state}<br/>Goal {entry.goal_status}</td><td>{new Date(entry.expires_at).toLocaleString()}{entry.expired && <><br/>EXPIRED · inspect before deciding</>}</td>
          <td>{entry.kind==='PLAN'?(canInspectPlan?<button onClick={()=>onPlan(entry.id)}>Select plan for inspection</button>:<span>Review this plan on the workstation using its ID.</span>):<button onClick={()=>onGoal(entry.goal_id)}>Open approval goal</button>}</td>
        </tr>)}
      </tbody></table></div>}</>}
    <div className="actions"><button onClick={()=>{setAfter(null);setVersion(v=>v+1);}}>First page / refresh reviews</button>
      <button disabled={!fresh || !view?.next_cursor} onClick={()=>setAfter(view?.next_cursor ?? null)}>More pending reviews</button></div>
  </section>;
}
