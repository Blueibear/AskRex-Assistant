# Spoken-name lexicon (innovation C6)

Status: local implementation with synthetic text tests. Default off.

`rex.voice.lexicon` keeps an owner-private list of unusual words with the ways
speech recognition tends to mishear them. Entries live in
`data/users/<owner>/lexicon/terms.json`, apart from memory. Each entry has a
canonical spelling, up to eight heard forms, a domain (product, business,
place, device, person or other), its provenance and an optional expiry. Each
owner may keep at most 200 entries. Writes are atomic under the shared file
lock. An unreadable file is reported and left untouched, and redirected paths
are refused.

## Applying it

When `innovations.phonetic_lexicon` is exactly `true`, a spoken turn
(`voice_mode=True`) applies the validated owner's lexicon inside the
TurnEngine turn, before intent routing. Typed text is never changed.

A heard form is replaced by its canonical spelling only when it is
unambiguous and safe. These cases stay as suggestions and change nothing:

- digits, negation, an email address or a credential-like word within 24
  characters of the match;
- a request naming a security-sensitive Home target such as a lock, door,
  garage, gate or alarm;
- person names;
- a heard form claimed by more than one canonical term.

The turn emits only counts (`applied`, `suggested`). The lexicon never enters
the model prompt and never grants authority. Turning the flag off keeps the
owner's entries.

## Evidence and limits

`tests/test_c6_phonetic_lexicon.py` corrects 20 of 20 synthetic misheard
phrases and makes no substitution in 19 similar-sounding ordinary phrases. A
twentieth contains a real heard form inside ordinary words, which is corrected
and reported. These are text fixtures, not audio.

Whisper's existing process-wide `initial_prompt` is not fed from the owner
lexicon, because speech recognition runs before the speaker is identified.
Suggestions from a live voice turn are not yet shown to the owner, and there
is no desktop or phone management screen. Real accuracy needs recorded audio
on the desktop.

## Owner CLI

`rex lexicon list`, `add CANONICAL "heard, forms" --domain D`, `update ID`,
`remove ID` and `test "phrase"` act only on the resolved user's lexicon.
`test` previews corrections and suggestion reasons for a typed phrase without
changing anything, whether or not the flag is on.
