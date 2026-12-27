import {useEffect, useLayoutEffect, useRef, useState, type RefObject} from 'react';
const STEADY_MS = 1000, FADE = 20;  // The shadow above the bar covers this much of the text.
// What the owner sees now. A page that is made bigger with two fingers shows only a part of its window.
const sight = () => {const {offsetLeft:left,offsetTop:top,width,height,scale} = visualViewport!; return {left,top,right:left+width,bottom:top+height,scale};};
// Whether a click answers what the owner has really seen. The button must have stood at one place of the window for a
// second, in a tab that is not hidden, and all of the text above it must have been in view. Everything that moves the
// button or changes what it is about (`about`) starts the second again.
export function useSteady(button: RefObject<HTMLElement|null>, text: RefObject<HTMLElement|null>, about: string) {
  const [still,setStill] = useState(false), [whole,setWhole] = useState(false), [fits,setFits] = useState(true);
  const state = useRef({place:'', painted:false, since:Infinity, width:0, seen:0, whole:false, fits:true}).current;
  const restart = useRef(() => {state.painted = false; state.since = Infinity; state.place = '';}).current;
  const placed = useRef(() => {
    const box = button.current?.getBoundingClientRect(), {left,top,right,bottom,scale} = sight();
    return box && box.width>0 && box.top>=top-1 && box.left>=left-1 && box.bottom<=bottom+1 && box.right<=right+1
      ? [box.left-left,box.top-top,box.width,box.height].map(value=>Math.round(value*scale)).join(' ') : '';
  }).current;
  // How far down the text was in view without a gap, in its whole width. The bar with the buttons covers what is below
  // its upper edge, and its shadow a little more.
  const read = useRef(() => {
    const box = text.current?.getBoundingClientRect(); if(!box) return true;
    const page = text.current!.closest('[data-scrolls]')?.getBoundingClientRect(), bar = button.current?.closest('[data-bar]')?.getBoundingClientRect(), {left,top,right,bottom} = sight();
    if(Math.round(box.width)!==state.width) {state.width = Math.round(box.width); state.seen = 0;}
    const from = Math.max(top,page?.top ?? 0)-box.top, to = Math.min(bottom,(bar?.top ?? Infinity)-FADE,page?.bottom ?? Infinity)-box.top;
    state.fits = box.left>=left-1 && box.right<=right+1;
    if(state.fits && to>from && from<=state.seen+1) state.seen = Math.max(state.seen,to);
    return state.seen>=box.height-1;
  }).current;
  useLayoutEffect(()=>{state.seen = 0; state.whole = false; restart(); setStill(false); setWhole(false);},[about,state,restart]);
  useEffect(()=>{
    if(!button.current) return;  // A phone has none.
    let frame = 0;
    const look = (time: number) => {
      const place = placed(), whole = read();
      // This runs before the page is painted. So what is new now can be seen from the next time on.
      if(!place || document.hidden || place!==state.place || whole!==state.whole) {restart(); state.place = place; state.whole = whole;}
      else if(!state.painted) {state.painted = true; state.since = time;}
      setStill(time-state.since>=STEADY_MS); setWhole(state.whole); setFits(state.fits);
      frame = requestAnimationFrame(look);
    };
    frame = requestAnimationFrame(look);
    document.addEventListener('visibilitychange',restart);  // Nothing is painted in a hidden tab, so `look` does not run.
    return () => {cancelAnimationFrame(frame); document.removeEventListener('visibilitychange',restart);};
  },[about,button,placed,read,restart,state]);
  // The time of the click is when it was made. A page that was busy handles it later, when something else can be there.
  // A no needs no text that was read to its end.
  const counts = (event: {timeStamp:number}, whole: boolean) =>
    placed()!=='' && placed()===state.place && !document.hidden && (!whole || state.whole) && event.timeStamp-state.since>=STEADY_MS;
  return {still, whole, fits, counts, seen: () => state.seen};
}
