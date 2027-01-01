import {useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode} from 'react';
import {inTurn, type ChangedFile, type Changes, type Fleet, type Thread} from './fleet';
import {Diff, Name, count, parts} from './Texts';
import {exact, exactName, hides} from './visible';

const OPEN = 60_000;  // So much is open at once, as `size` counts it. A page with very much of it stands still.

// What an AI changed in its copy of the project, and the button that brings it into the owner's.
export function Results({fleet, thread, name, title, code, close}: {fleet:Fleet, thread:Thread, name:string, title:string, code:ReactNode, close:()=>void}) {
  const {id} = thread, [round,setRound] = useState(0), [found,setFound] = useState<Changes|null>(null), [wrong,setWrong] = useState('');
  // `seen` is how much had happened in this work when Panestria looked. If it is more now, this shows an earlier moment.
  const [taking,setTaking] = useState(false), [seen,setSeen] = useState(thread.events), looking = !found && !wrong;
  const running = inTurn(thread) || thread.state==='STILL_RUNNING', root = useRef<HTMLDivElement>(null), held = root.current?.contains(document.activeElement);
  useEffect(()=>{
    const stop = new AbortController(); setFound(null); setWrong('');
    void fleet.changes(id,stop.signal).then(value=>{if(stop.signal.aborted || value===null) return; if(typeof value==='string') setWrong(value); else setFound(value);});
    return () => stop.abort();
  },[fleet,id,round]);
  // The button that had the focus may be gone. The next key must not start at the top of the page.
  useLayoutEffect(()=>{if(held && document.activeElement===document.body) (root.current?.querySelector<HTMLElement>('[data-taken]') ?? root.current?.querySelector('h1'))?.focus({preventScroll:true});});
  const take = async () => {
    if(!found || taking || !fleet.csrf) return; setTaking(true); setWrong('');
    const {branch,error} = await fleet.takeChanges(id,found.tree); setTaking(false);
    if(branch) setFound({...found,branch}); else setWrong(error);
  };
  return <div ref={root} className="question changes">
    <button className="btn" onClick={close}>Back to the conversation</button>
    <h1 tabIndex={-1}>What {name} changed</h1>
    <p className="lead">For “{title}”.{found && found.count>0 && ` ${count(found.count,'file','files')}. Nobody has checked them, so look at them before you use them.`}</p>
    {looking && <p role="status">Panestria looks through the files. That can take a while in a big project…</p>}
    {found && <All found={found} name={name}/>}
    <div className="bar" data-bar>{code}
      {wrong && <p role="alert">{wrong}</p>}
      {found && (running || thread.events!==seen) && <p className="small soft">This work went on after Panestria had looked, so there may be more now.</p>}
      {found?.branch ? <div role="status" tabIndex={-1} data-taken><p><strong>This is in your project now,</strong> on the branch <Name text={found.branch}/>. Your files are as they were. To bring it into them, run this in the folder of your project:</p>
          <pre className="exact">git merge {exactName(found.branch)}</pre></div> :
        found && found.count>0 && <p className="why small soft">It makes a new branch in your project. Your own files and branches stay as they are.</p>}
      <p className="acts">{found && found.count>0 && !found.branch && <button className="btn main" aria-disabled={taking || !fleet.csrf} onClick={()=>void take()}>{taking ? 'One moment…' : 'Put it into my project'}</button>}
        <button className="btn" aria-disabled={taking || looking} onClick={()=>{if(taking || looking) return; setSeen(thread.events); setRound(round+1);}}>Look again</button></p></div>
  </div>;
}

const kinds = {ADDED:'New file',CHANGED:'Change',DELETED:'Deleted file'};
// The first lines of Git are about the names, which stand above it already. A name cannot look like the beginning of a
// part, because Git writes the end of a line in a name as two letters. Only a real end of a line counts here: `^` would
// also take others, and then an AI could make a text disappear.
// If a file became a link or the other way round, there are two parts of Git, each with such lines at its beginning.
const hunks = (text: string) => `\n${text}`.split(/\n(?=@@ )/).slice(1).map(part=>{const [head='',...rest] = part.split('\ndiff --git ')[0]!.split('\n'); return {line:/^@@ -\S+ \+([1-9]\d*)/.exec(head)?.[1],text:rest.join('\n')};});
// Every line of a file from Windows ends with a sign that shows nothing. If all of them have it, it hides nothing. The
// last line can be without an end. Then Git says so below it, and such a sign there belongs to the text.
const windows = (text: string) => {const lines = hunks(text).flatMap(part=>parts(part.text)).filter((line,index,all)=>line[0]!=='\\' && all[index+1]?.[0]!=='\\'); return lines.length>0 && lines.every(line=>line.endsWith('\r'));};
const plain = (text: string|null) => text!==null && windows(text) ? text.replace(/\r(?=\n(?!\\)|$)/g,'') : text ?? '';
const size = (file: ChangedFile) => (file.text?.length ?? 0)+40*parts(file.text ?? '').length;

function All({found, name}: {found:Changes, name:string}) {
  // The first ones are open, and the others one click away. What is closed is not built.
  const first = useMemo(()=>{let room = OPEN; return new Set(found.files.filter(file=>{const fits = size(file)<=room; if(fits) room -= size(file); return fits;}));},[found]);
  if(!found.count && !found.left_out.length) return <p className="part">{name} has not changed any file that can be brought into your project.</p>;
  return <>
    {found.files.some(file=>hides(file.path) || hides(plain(file.text))) && <p className="part warn">Careful: this has characters that you would not see. They are written out here, like ⟨U+202E⟩. They can make a text look harmless.</p>}
    {found.left_out.length>0 && <div className="part warn"><p><strong>This cannot be brought into your project:</strong></p><ul>{found.left_out.map((path,index)=><li key={index}><Name text={path}/></li>)}</ul>
      <p className="small">{found.more_left_out && 'And more. '}For example a repository inside of your project, or a file that Panestria may not read.</p></div>}
    {found.files.map((file,index)=><File key={index} file={file} begins={first.has(file)}/>)}
    {found.count>found.files.length && <p className="part"><strong>And {count(found.count-found.files.length,'more file','more files')} that {found.count-found.files.length===1 ? 'is' : 'are'} not shown here.</strong> The button below brings them too.</p>}
    <p className="part small soft">New files that <code>.gitignore</code> names are not listed, and they are not brought into your project.</p>
  </>;
}
const unseen = {NO_TEXT:'It is not a text, or it is too big, so it cannot be shown here.',LONG:'It is too long to be shown here.',TOGETHER:'It is not shown here, because all the changes together are too long.'};
// What is more than another text. Nobody may have to guess it from a sign.
function become({was, is_now, text}: ChangedFile) {
  if(was===is_now) return [];
  return [was==='LINK' && 'It was a link to another place before.',is_now==='LINK' && `It is a link to another place.${text ? ' Below is where it leads.' : ''}`,is_now==='PROGRAM' && 'It can be run as a program now.',
    was==='PROGRAM' && is_now==='FILE' && 'It can no longer be run as a program.',was==='REPOSITORY' && 'It was another repository inside of your project.'].filter(text=>text!==false);
}
function File({file, begins}: {file:ChangedFile, begins:boolean}) {
  const [open,setOpen] = useState(begins), found = useMemo(()=>open ? hunks(plain(file.text)) : [],[open,file]);
  return <div className="part">
    <h2>{kinds[file.kind]}{file.added!==null && file.removed!==null && file.added+file.removed>0 && <small> {file.added>0 && `+${file.added}`} {file.removed>0 && `−${file.removed}`}</small>}</h2>
    <p><Name text={file.path}/></p>
    {become(file).map(text=><p key={text}><strong>{text}</strong></p>)}
    {file.text!==null && windows(file.text) && <p className="small soft">Its lines end as they do on Windows.</p>}
    {file.text===null ? <p><strong>{unseen[file.unseen ?? 'LONG']}</strong></p> :
      !file.text.includes('\n@@ ') ? <p className="small soft">{file.kind==='CHANGED' ? 'Its text is as it was.' : 'It is empty.'}</p> :
      <details open={open} onToggle={event=>setOpen(event.currentTarget.open)}><summary className="small">{open ? 'Hide the text' : 'Show the text'}</summary>
        {found.map((part,index)=><div key={index}>{file.kind==='CHANGED' && part.line && <p className="small soft">Line {part.line}</p>}<Diff text={part.text}/></div>)}</details>}
  </div>;
}
