import {memo} from 'react';
import {exact, exactName} from './visible';

// What an AI wrote, exactly as it is.
export const parts = (text: string) => text.replace(/\n$/,'').split('\n');
export const count = (number: number, one: string, more: string) => number===1 ? `1 ${one}` : `${number} ${more}`;
// A long line goes on below itself, and must not look like the next one, nor the next one like a part of it. So the lines
// of a command or a new file have numbers. In a change the signs do the same. What goes on is set in.
export const Exact = memo(function Exact({text}: {text:string}) {
  const found = parts(exact(text));
  return <pre className="exact lines" data-numbers={found.length>1 ? String(found.length).length : undefined}>{found.map((line,index)=><span key={index} data-line={index+1}>{line+'\n'}</span>)}</pre>;
});
// A new file has no signs, so it gets no colours.
export const Diff = memo(function Diff({text}: {text:string}) {
  return <pre className="exact lines">{parts(exact(text)).map((line,index)=><span key={index} data-sign={/^[+-]/.exec(line)?.[0] ?? ''}>{line+'\n'}</span>)}</pre>;
});
export const Name = ({text}: {text:string}) => <code className="exact">{exactName(text)}</code>;
