import {useEffect, useMemo, useState, type ReactNode} from 'react';
import {inTurn, type ChangedFile, type Changes, type Fleet, type Thread} from './fleet';
import {Diff, Name, count, parts} from './Texts';
import {exact, exactName, hides} from './visible';

const OPEN = 60_000;  // So much is open at once, as `size` counts it. A page with very much of it stands still.

// What an AI changed in its copy of the project, and the button that brings it into the owner's.
export function Results({fleet, thread, name, title, code, close}: {fleet:Fleet, thread:Thread, name:string, title:string, code:ReactNode, close:()=>void}) {
  const {id} = thread, [round,setRound] = useState(0), [found,setFound] = useState<Changes|null>(null), [wrong,setWrong] = useState('');
  const [taking,setTaking] = useState(false), [stale,setStale] = useState(false), works = inTurn(thread);
  useEffect(()=>{
    const stop = new AbortController(); setFound(null); setWrong(''); setStale(false);
    void fleet.changes(id,stop.signal).then(value=>{if(stop.signal.aborted || value===null) return; if(typeof value==='string') setWrong(value); else setFound(value);});
    return () => stop.abort();
  },[fleet,id,round]);
  useEffect(()=>{if(works) setStale(true);},[works,found]);  // It goes on, so this is a picture of an earlier moment.
  const take = async () => {
    if(!found || taking || !fleet.csrf) return; setTaking(true); setWrong('');
    const {branch,error} = await fleet.takeChanges(id,found.tree); setTaking(false);
    if(branch) setFound({...found,branch}); else setWrong(error);
  };
  const again = <button className="btn" disabled={taking} onClick={()=>setRound(round+1)}>Look again</button>;
  return <div className="question changes">
    <button className="btn" onClick={close}>Back to the conversation</button>
    <h1 tabIndex={-1}>What {name} changed</h1>
    <p className="lead">For “{title}”.{found && found.count>0 && ` ${count(found.count,'file','files')}. Nobody has checked them, so look at them before you use them.`}</p>
    {!found ? !wrong && <p role="status">Panestria looks through the files. That can take some seconds…</p> : <All found={found} name={name}/>}
    <div className="bar" data-bar>{code}
      {wrong && <p role="alert">{wrong}</p>}
      {stale && found && <p className="small soft">{name} has worked on since you opened this, so there may be more now.</p>}
      {found?.branch ? <div role="status"><p><strong>This is in your project now,</strong> on the branch <Name text={found.branch}/>. Your files are as they were. To bring it into them, run this in the folder of your project:</p>
          <pre className="exact">git merge {exactName(found.branch)}</pre><p className="acts">{again}</p></div> :
        found && found.count>0 ? <><p className="why small soft">It makes a new branch in your project. Your own files and branches stay as they are.</p>
          <p className="acts"><button className="btn main" aria-disabled={taking || !fleet.csrf} onClick={()=>void take()}>{taking ? 'One moment…' : 'Put it into my project'}</button>{again}</p></> :
        (found || wrong) && <p className="acts">{again}</p>}</div>
  </div>;
}

const kinds = {ADDED:'New file',CHANGED:'Change',DELETED:'Deleted file'};
// The first lines of Git are about the names, which stand above it already. A name cannot look like the beginning of a
// part, because Git writes the end of a line in a name as two letters. Only a real end of a line counts here: `^` would
// also take others, and then an AI could make a text disappear.
const hunks = (text: string) => `\n${text}`.split(/\n(?=@@ )/).slice(1).map(part=>{const end = part.indexOf('\n'); return {line:/ \+(\d+)/.exec(part.slice(0,end))?.[1] ?? '',text:part.slice(end+1)};});
const size = (file: ChangedFile) => (file.text?.length ?? 0)+40*parts(file.text ?? '').length;

function All({found, name}: {found:Changes, name:string}) {
  // The first ones are open, and the others one click away. What is closed is not built.
  const first = useMemo(()=>{let room = OPEN; return new Set(found.files.filter(file=>{const fits = size(file)<=room; if(fits) room -= size(file); return fits;}));},[found]);
  if(!found.count && !found.left_out.length) return <p className="part">{name} has not changed any file that can be brought into your project.</p>;
  return <>
    {found.files.some(file=>hides(file.path) || hides(file.text ?? '')) && <p className="part warn">Careful: this has characters that you would not see. They are written out here, like ⟨U+202E⟩. They can make a text look harmless.</p>}
    {found.left_out.length>0 && <div className="part warn"><p><strong>This cannot be brought into your project:</strong></p><ul>{found.left_out.map((path,index)=><li key={index}><Name text={path}/></li>)}</ul>
      <p className="small">{found.more_left_out && 'And more. '}For example a repository inside of your project, or a file that Panestria may not read.</p></div>}
    {found.files.map((file,index)=><File key={index} file={file} begins={first.has(file)}/>)}
    {found.count>found.files.length && <p className="part"><strong>And {count(found.count-found.files.length,'more file','more files')} that {found.count-found.files.length===1 ? 'is' : 'are'} not shown here.</strong> The button below brings them too.</p>}
    <p className="part small soft">New files that <code>.gitignore</code> names are not listed, and they are not brought into your project.</p>
  </>;
}
function File({file, begins}: {file:ChangedFile, begins:boolean}) {
  const [open,setOpen] = useState(begins), found = useMemo(()=>open && file.text ? hunks(file.text) : [],[open,file]);
  return <div className="part">
    <h2>{kinds[file.kind]}{file.added!==null && file.removed!==null && file.added+file.removed>0 && <small> {file.added>0 && `+${file.added}`} {file.removed>0 && `−${file.removed}`}</small>}</h2>
    <p><Name text={file.path}/></p>
    {file.link && <p><strong>It is a link to another place. Below is where it leads.</strong></p>}
    {file.runs && <p><strong>It can be run as a program now.</strong></p>}
    {file.added===null ? <p><strong>It is not a text, or it is too big, so it cannot be shown here.</strong></p> : file.text===null ? <p><strong>It is too long to be shown here.</strong></p> :
      !file.text.includes('\n@@ ') ? file.kind!=='CHANGED' && <p className="small soft">It is empty.</p> :
      <details open={open} onToggle={event=>setOpen(event.currentTarget.open)}><summary className="small">{open ? 'Hide the text' : 'Show the text'}</summary>
        {found.map((part,index)=><div key={index}>{file.kind==='CHANGED' && <p className="small soft">Line {part.line}</p>}<Diff text={part.text}/></div>)}</details>}
  </div>;
}
