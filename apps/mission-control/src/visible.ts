// Text of an agent can contain characters that show nothing or that change the order of what is shown. Then a command
// looks like another one. Both functions write them out, for example as \u27e8U+202E\u27e9.
const mark = (character: string) => `\u27e8U+${character.codePointAt(0)!.toString(16).toUpperCase().padStart(4,'0')}\u27e9`;
// For what the owner decides about: also every space that is not the ordinary one, and everything else that is invisible.
export const exact = (text: string) => text.replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}\p{Default_Ignorable_Code_Point}\u2800\u{1d159}]/gu,
  character => character===' ' || character==='\n' ? character : character==='\t' ? '\u2192\t' : mark(character));
// For a folder or a file: a name can contain the end of a line, and must not look like two.
export const exactName = (text: string) => exact(text).replaceAll('\n',mark('\n'));
// For messages: joiners and variation selectors stay, because ordinary emoji and scripts need them.
export const prose = (text: string) => text.replace(/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/gu,
  character => /[\n\t\u200c\u200d]/.test(character) ? character : character==='\r' ? '' : mark(character));
