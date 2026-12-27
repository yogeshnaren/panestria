// Text of an agent can contain characters that show nothing, that change the order of what is shown, or that cover the
// text around them. Then a command looks like another one. These functions write them out, for example as ⟨U+202E⟩.
const mark = (character: string) => `\u27e8U+${character.codePointAt(0)!.toString(16).toUpperCase().padStart(4,'0')}\u27e9`;
const all = (characters: string) => [...characters].map(mark).join('');
// No script needs more marks on one letter than this. More of them climb over the lines above and below.
const stacked = (text: string, most: number) => text.replace(new RegExp(`(\\p{M}{${most}})(\\p{M}+)`,'gu'), (_, kept: string, more: string) => kept+all(more));
// Many spaces push the rest of a line out of sight, or make it look like a line of its own. At its beginning they indent.
const gaps = (text: string) => text.replace(/ {40,}/g, (found, at: number) => /(^|\n)[+-]?$/.test(text.slice(Math.max(0,at-2),at)) ? found : `\u27e8${found.length} spaces\u27e9`);
// For what the owner decides about: also every space that is not the ordinary one, and everything else that is invisible.
export const exact = (text: string) => stacked(gaps(text.replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Me}\p{Zl}\p{Zp}\p{Zs}\p{Default_Ignorable_Code_Point}\u2800\u{1d159}]/gu,
  character => character===' ' || character==='\n' ? character : character==='\t' ? '\u2192\t' : mark(character))),2);
export const hides = (text: string) => exact(text)!==text.replaceAll('\t','\u2192\t');
// For a folder or a file: a name can contain the end of a line, and must not look like two.
export const exactName = (text: string) => exact(text).replaceAll('\n',mark('\n'));
// The beginning of it, for one line of a list. Nobody decides from there.
export const quote = (text: string) => exactName(text.slice(0,300))+(text.length>300 ? '…' : '');
// For messages: joiners and variation selectors stay, because ordinary emoji and scripts need them.
export const prose = (text: string) => stacked(text.replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/gu,
  character => /[\n\t\u200c\u200d]/.test(character) ? character : character==='\r' ? '' : mark(character)),4);
// For a title, which is one line.
export const line = (text: string) => prose(text).replace(/\s+/g,' ');
