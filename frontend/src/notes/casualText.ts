// Sticky notes read like a text message, not a letter: a sentence-final period on
// a short note ("Love you.") comes across as curt. Every speech path that feeds a
// note (Azure Speech's display form, Gemini, the voice assistant's `add_note`)
// returns fully punctuated text, so this trims it back to SMS-style conventions.
//
// Deliberately a light touch on the recogniser's *display* text rather than its
// raw lexical form: inverse text normalisation ("1.5", "3:30", "$20"),
// capitalisation and mid-sentence commas all stay. Only a lone trailing period is
// dropped — `?` and `!` carry meaning, an ellipsis is deliberate, and an
// abbreviation's period ("5 p.m.", "etc.") is part of the word.

// Trailing words whose final period belongs to the word itself.
const ABBREVIATION_RE = /(?:^|[\s(])(?:(?:[a-z]\.){2,}|(?:etc|vs|approx|dr|mr|mrs|ms|st|jr|sr|inc|ltd)\.)$/i

export function casualNoteText(text: string): string {
  const trimmed = text.trim()
  if (!trimmed.endsWith('.') || trimmed.endsWith('..') || trimmed.endsWith('…')) return trimmed
  if (ABBREVIATION_RE.test(trimmed)) return trimmed
  return trimmed.slice(0, -1).trimEnd()
}
