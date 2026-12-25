"""Narrow allow-list for uncited replies that make no factual claim (R1, F1, F4).

The FCT-01 terminal gate requires evidence for factual assertions in the
delivered response.  It must not also refuse ordinary conversation.  This
module is a deliberately small *allow-list*: a reply is accepted without a
citation only when **every** sentence is one of

* a greeting, acknowledgement, apology, or offer of help from a fixed lexicon;
* a clarification question from a fixed set of templates about what the user
  means or wants (never a question that carries its own premise);
* an offer to do something, limited to a fixed verb set and a short object
  with no factual content; or
* a first-person statement about Rex itself with no entity, number (digits or
  spelled out), date, third-party assertion, reported claim, or action claim.

Question syntax alone proves nothing: "Did you know that cats have three
hearts?" asserts a premise, so generic question-starting words are not an
exemption.  Tool output never turns prose into conversation either; local tool
results are rendered by Rex itself (see ``rex.response.canonical_time``).

Anything else, including a harmless first sentence followed by an assertion,
falls back to the evidence requirement.  This is a lexical boundary with known
false negatives (some harmless replies still need evidence); it is never a
blanket trust flag, and user request framing alone grants nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from rex.response.arithmetic import voice_math_expression

# A short utterance can still be a complex task or an instruction to act.
# Only complete, unambiguous read-only expressions qualify for reduced effort.
_ROUTINE_VOICE = re.compile(
    r"(?:hello|hi|thank you|how are you"
    r"|how many (?:seconds|minutes|hours) are in "
    r"(?:[0-9]{1,3}|one|two|three|four|five|six|seven|eight|nine|ten) (?:minutes?|hours?|days?)"
    r")[.?!]?",
    re.IGNORECASE | re.ASCII,
)


def is_routine_voice_request(transcript: str) -> bool:
    """Limit the local speech prompt and reduced effort to the same requests."""
    return (
        _ROUTINE_VOICE.fullmatch(transcript.strip()) is not None
        or voice_math_expression(transcript) is not None
    )


# First-party tools whose typed output Rex renders itself rather than letting
# a model paraphrase it.  Web search and weather are external facts and use
# the FCT-01 receipt/ledger path instead.
LOCAL_AUTHORITATIVE_TEXT_TOOLS = frozenset({"time_now"})

_FICTION_REQUEST_PATTERN = re.compile(
    r"\b(?:fictional|fiction|imaginary|make\s+up|creative\s+(?:story|writing)|"
    r"write\s+(?:a\s+)?(?:story|poem|scene))\b",
    re.IGNORECASE,
)
_OPINION_REQUEST_PATTERN = re.compile(
    r"\b(?:your\s+opinion|what\s+do\s+you\s+think)\b", re.IGNORECASE
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_LEADING_INTERJECTION = re.compile(
    r"^(?:sorry|okay|ok|sure|alright|all right|hmm|well|great|no problem|got it|thanks)"
    r"[,!]\s*(?=\S)",
    re.IGNORECASE,
)
_SOCIAL = re.compile(
    r"^(?:hello|hi|hey|hiya|greetings|good (?:morning|afternoon|evening|night)|"
    r"thanks|thank you|thanks a lot|you're welcome|you are welcome|no problem|of course|"
    r"sure|sure thing|okay|ok|got it|understood|sounds good|alright|all right|"
    r"goodbye|bye|see you|see you later|take care|sorry|my apologies)"
    r"(?: there| again| so much| for asking| for that)?(?:,?\s+[a-z][a-z'-]*)?\s*[!.]*$",
    re.IGNORECASE,
)
_HELP_OFFER = re.compile(
    r"^(?:how (?:can|may|else can) i (?:help|assist)(?: you)?(?: today| now| with that)?|"
    r"what can i (?:do|help with)(?: for you)?(?: today)?|"
    r"what would you like(?: me)? to do(?: next)?|"
    r"is there anything else(?: i can (?:help|do)(?: you)?(?: with)?)?|anything else|what's up)\?$",
    re.IGNORECASE,
)
_LET_ME_KNOW = re.compile(
    r"^(?:just )?(?:let me know|feel free to ask|tell me)(?: if| when| whenever| what| how)\b"
    r"[^.!?]{0,100}[.!]?$",
    re.IGNORECASE,
)
# Clarification questions are matched against whole-sentence templates.  The
# only open slots are a closed noun list and pronouns, so a template cannot
# carry a factual premise.
_CLARIFY_NOUN = (
    r"(?:one|kind|type|time|day|date|room|timer|alarm|reminder|list|item|device|light|"
    r"song|playlist|file|document|city|location|place|person|contact|account|option|"
    r"name|speaker|calendar|event|task|setting|version|format|language|voice)"
)
_CLARIFICATION = re.compile(
    r"^(?:"
    r"(?:which|what)(?:\s+" + _CLARIFY_NOUN + r")?\s+(?:do|did|would|should|could|can)\s+"
    r"(?:you|i)\s+(?:mean|want|like|prefer|need|use|pick|choose|have in mind|"
    r"set (?:it|that|this) for|call (?:it|that|this))"
    r"(?:\s+(?:me\s+)?to\s+(?:do|use|pick|choose|play|open|add|set|check|try))?"
    r"(?:\s+(?:next|instead|for (?:it|that|this)))?"
    r"|(?:could|can|would)\s+you\s+(?:please\s+)?(?:repeat (?:that|it)|"
    r"say (?:that|it) again|rephrase (?:that|it)|clarify(?: (?:that|what you mean))?|"
    r"be more specific|tell me more|give me more details?|confirm(?: (?:that|which one))?)"
    r"|(?:do|did)\s+you\s+mean\s+(?:this|that|it|this one|that one|"
    r"the (?:first|second|last|other) one)"
    r"|(?:is|was)\s+(?:that|this)\s+(?:right|correct|okay|ok|what you meant)"
    r")(?:,?\s+please)?\?$",
    re.IGNORECASE,
)
_OFFER = re.compile(
    r"^(?:would you like me to|do you want me to|want me to|should i|shall i|can i|"
    r"may i|would it help if i)\s+"
    r"(?:check|look (?:that|it|this) up|look up|search(?: for)?|find|try(?: (?:that|it))? again|"
    r"repeat (?:that|it)|continue|go ahead|set (?:that|it|this|one) up|add (?:that|it|this)|"
    r"remind you|start|stop|cancel(?: (?:that|it|this))?|summarize(?: (?:that|it|this))?|"
    r"read (?:that|it|this) (?:back|aloud|again))"
    r"(?P<object>(?:\s+[a-z][a-z'-]*){0,6})\s*\?$",
    re.IGNORECASE,
)
_FIRST_PERSON = re.compile(
    r"^(?:i'm not|i am not|i'm|i am|i was|i can't|i cannot|i can|i could not|i couldn't|"
    r"i could|i don't|i do not|i didn't|i did not|i won't|i will not|i will|i'll|"
    r"i'd|i would|i need|i want|i have not|i haven't)\b(?P<rest>.*)$",
    re.IGNORECASE,
)
# A first-person frame around a reported claim ("I'd say", "I heard") is an
# assertion about the world, not a statement about Rex.
_REPORTING = re.compile(
    r"\b(?:say|said|tell|told|think|thought|believe|believed|guess|bet|know|knew|heard|"
    r"read|recall|remember|suppose|reckon|imagine|assume)\b",
    re.IGNORECASE,
)
_PREMISE_MARKER = re.compile(
    r"\b(?:since|because|given that|now that|as you know|considering|after|before|"
    r"according to)\b",
    re.IGNORECASE,
)
# Introductions that present a claim inside a question or aside.
_PREMISE_INTRO = re.compile(
    r"\b(?:did you know|do you know|have you heard|are you aware|were you aware|"
    r"isn't it|aren't they|wasn't it|weren't they|don't you think|didn't you know|"
    r"fun fact|remember that|you know that|as we know|true that|right that)\b",
    re.IGNORECASE,
)
_THAT_CLAUSE = re.compile(
    r"\b(?:know|heard|aware|realize|realise|true|sure|think|believe|notice|noticed)\s+that\b",
    re.IGNORECASE,
)
_DIGIT = re.compile(r"\d")
_CURRENCY_OR_PERCENT = re.compile(r"[$£€%]")
_SPELLED_NUMBER = re.compile(
    r"\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|"
    r"forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|billion|"
    r"trillion|dozen|dozens|half|twice|thrice|triple|double|percent)\b",
    re.IGNORECASE,
)
_LIVE_ANCHOR = re.compile(
    r"\b(?:today|tonight|yesterday|tomorrow|current(?:ly)?|right now|latest|real(?:-world)?|"
    r"actual|weather|temperature|forecast|stock(?:\s+price)?|share\s+price|ticker|news|"
    r"price|score|election)\b",
    re.IGNORECASE,
)
_CAPITALIZED = re.compile(r"\b[A-Z][a-zA-Z'-]*\b")
_ALLOWED_CAPITALIZED = frozenset({"I", "I'm", "I'll", "I'd", "I've", "Rex", "AskRex"})
_PAST_EVENT = re.compile(
    r"\b(?:opened|hosted|won|lost|served|became|died|happened|occurred|invented|"
    r"founded|discovered|elected|signed|launched|released|built)\b",
    re.IGNORECASE,
)
_DECLARATIVE = re.compile(
    r"\b(?:[A-Za-z][A-Za-z'-]*|\d+)\s+(?:is|are|was|were|has|have|had|"
    r"contains|includes|costs|weighs|lives|works|means|exists|exist|flies|"
    r"live|contain|include|cost|weigh|work|mean|possesses|possess|orbits|orbit|"
    r"causes|cause|belongs|belong|produces|produce|occurs|occur)\b",
    re.IGNORECASE,
)
_WHAT_YOU_MEAN = re.compile(r"\b(?:what|which one) you (?:mean|meant|want|need)\b", re.I)
_QUESTION_WORD = re.compile(r"\b(?:why|how many|how much|how long|how old|how far)\b", re.I)
# Kept in sync with rex.tools.result_handler action-claim detection: a
# first-person success claim is never conversational.
_ACTION_CLAIM = re.compile(
    r"\bi(?:'ve| have| just)?\s+"
    r"(?:added|put|saved|sent|scheduled|set|changed|updated|deleted|removed|turned|"
    r"created|booked|ordered|bought|paid|unlocked|locked|opened|closed|started|stopped)\b",
    re.IGNORECASE,
)


def classify_non_factual_request(text: str) -> str | None:
    """Detect explicit framing; the delivered reply still needs its own check."""
    if _FICTION_REQUEST_PATTERN.search(text):
        return "fiction"
    if _OPINION_REQUEST_PATTERN.search(text):
        return "opinion"
    return None


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT.split(text.strip()) if part.strip()]


def _unexpected_capitals(text: str, *, skip_first: bool) -> list[str]:
    words = _CAPITALIZED.findall(text)
    if skip_first and words and text.lstrip().startswith(words[0]):
        words = words[1:]
    return [word for word in words if word not in _ALLOWED_CAPITALIZED]


def _no_factual_content(text: str, *, skip_first_capital: bool) -> bool:
    return not (
        _DIGIT.search(text)
        or _CURRENCY_OR_PERCENT.search(text)
        or _SPELLED_NUMBER.search(text)
        or _PAST_EVENT.search(text)
        or _PREMISE_INTRO.search(text)
        or _THAT_CLAUSE.search(text)
        or _unexpected_capitals(text, skip_first=skip_first_capital)
    )


def _is_social(sentence: str) -> bool:
    if _SOCIAL.match(sentence) or _HELP_OFFER.match(sentence):
        return True
    return (
        bool(_LET_ME_KNOW.match(sentence))
        and _no_factual_content(sentence, skip_first_capital=True)
        and not _LIVE_ANCHOR.search(sentence)
        and not _DECLARATIVE.search(sentence)
        and not _PREMISE_MARKER.search(sentence)
    )


def _is_clarification_question(sentence: str) -> bool:
    return bool(_CLARIFICATION.match(sentence)) and _no_factual_content(
        sentence, skip_first_capital=True
    )


def _is_offer_question(sentence: str) -> bool:
    match = _OFFER.match(sentence)
    if match is None:
        return False
    obj = match.group("object")
    # An offer asserts nothing, so a live-topic word ("check today's weather")
    # is allowed; numbers, names, premises, and embedded claims are not.
    return (
        _no_factual_content(sentence, skip_first_capital=True)
        and not _DECLARATIVE.search(obj)
        and not _PREMISE_MARKER.search(obj)
        and not _QUESTION_WORD.search(obj)
    )


def _is_first_person_statement(sentence: str) -> bool:
    match = _FIRST_PERSON.match(sentence)
    if match is None or _ACTION_CLAIM.search(sentence):
        return False
    # "what you mean" refers to the user's request, not a claim about the world.
    rest = _WHAT_YOU_MEAN.sub(" ", match.group("rest"))
    return (
        _no_factual_content(rest, skip_first_capital=False)
        and not _LIVE_ANCHOR.search(rest)
        and not _DECLARATIVE.search(rest)
        and not _PREMISE_MARKER.search(rest)
        and not _REPORTING.search(rest)
    )


def _strip_interjection(sentence: str) -> str:
    stripped = _LEADING_INTERJECTION.sub("", sentence, count=1)
    return stripped[:1].upper() + stripped[1:] if stripped != sentence else sentence


def is_conversational_reply(text: str, *, tool_outputs: Iterable[str] = ()) -> bool:
    """Return True only when every sentence is demonstrably non-assertive.

    ``tool_outputs`` is accepted for call-site compatibility and deliberately
    ignored: overlapping digits or names with a tool result do not make a
    sentence supported (F1).  Local tool results are rendered canonically by
    Rex instead of being validated inside model prose.
    """
    del tool_outputs
    sentences = _sentences(text)
    if not sentences:
        return False
    for sentence in sentences:
        candidate = _strip_interjection(sentence)
        if not (
            _is_social(sentence)
            or _is_social(candidate)
            or _is_clarification_question(candidate)
            or _is_offer_question(candidate)
            or _is_first_person_statement(candidate)
        ):
            return False
    return True


__all__ = [
    "LOCAL_AUTHORITATIVE_TEXT_TOOLS",
    "classify_non_factual_request",
    "is_conversational_reply",
]
