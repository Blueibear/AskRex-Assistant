"""Deterministic verification of plain arithmetic replies.

A calculation is its own epistemic kind: it needs no external source, but it
must be correct. A model reply passes the factual-evidence gate through this
module only when every delivered sentence is an arithmetic statement whose
stated result exact rational arithmetic reproduces, or a bare result that
matches the arithmetic expression the user actually asked about. Any other
text, a wrong result, rounding, division by zero or an oversized expression
fails closed to the ordinary evidence requirement.

No expression is ever passed to ``eval``; operands are parsed as exact
fractions and combined by a fixed two-level precedence evaluator.
"""

from __future__ import annotations

import re
from fractions import Fraction

_MAX_REPLY_CHARS = 240
_MAX_SENTENCES = 3
_MAX_OPERANDS = 8
_NUMBER = r"\d{1,15}(?:\.\d{1,6})?"
_RESULT = rf"-?{_NUMBER}"
_OPERATOR_WORDS = (
    (re.compile(r"\bmultiplied\s+by\b"), "*"),
    (re.compile(r"\bdivided\s+by\b"), "/"),
    (re.compile(r"\btimes\b"), "*"),
    (re.compile(r"\bplus\b"), "+"),
    (re.compile(r"\bminus\b"), "-"),
    (re.compile(r"(?<=\d)\s*x\s*(?=\d)"), " * "),
)
_EXPRESSION = rf"{_NUMBER}(?:\s*[-+*/]\s*{_NUMBER}){{1,{_MAX_OPERANDS - 1}}}"
_EQUATION_RE = re.compile(
    rf"^(?:so\s+|and\s+)?(?P<expr>{_EXPRESSION})\s+"
    rf"(?:is\s+equal\s+to|is|equals|=|makes)\s+(?P<result>{_RESULT})$"
)
_BARE_RESULT_RE = re.compile(
    rf"^(?:(?:it\s+is|it's|that\s+is|that's|the\s+answer\s+is|the\s+result\s+is)\s+)?"
    rf"(?P<result>{_RESULT})$"
)
_QUESTION_RE = re.compile(
    rf"^(?:what\s+is|what's|how\s+much\s+is|calculate|compute)\s+(?P<expr>{_EXPRESSION})$"
)
_TOKEN_RE = re.compile(rf"{_NUMBER}|[-+*/]")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _normalize(text: str) -> str:
    lowered = text.strip().lower().replace("×", "*").replace("÷", "/")
    lowered = lowered.replace("−", "-").replace("’", "'")
    for pattern, symbol in _OPERATOR_WORDS:
        lowered = pattern.sub(f" {symbol} ", lowered)
    return re.sub(r"\s+", " ", lowered).strip()


def _strip_terminal(sentence: str) -> str:
    return sentence.rstrip(" .!?").strip()


def _evaluate(expression: str) -> Fraction | None:
    tokens = _TOKEN_RE.findall(expression)
    if len(tokens) % 2 == 0 or len(tokens) > 2 * _MAX_OPERANDS - 1:
        return None
    operands = [Fraction(tokens[0])]
    operators: list[str] = []
    for operator, raw in zip(tokens[1::2], tokens[2::2], strict=True):
        value = Fraction(raw)
        if operator in "*/":
            if operator == "/":
                if value == 0:
                    return None
                operands[-1] /= value
            else:
                operands[-1] *= value
        else:
            operators.append(operator)
            operands.append(value)
    total = operands[0]
    for operator, value in zip(operators, operands[1:], strict=True):
        total = total + value if operator == "+" else total - value
    return total


def _question_value(transcript: str) -> Fraction | None:
    match = _QUESTION_RE.fullmatch(_strip_terminal(_normalize(transcript)))
    return _evaluate(match["expr"]) if match else None


def calculate_direct_reply(transcript: str) -> str | None:
    """Calculate complete explicit questions with exactly representable results.

    Reuse the verifier's bounded rational parser; do not guess intent, round,
    or bypass evidence for mixed requests or unsupported expressions.
    """
    if len(transcript) > _MAX_REPLY_CHARS:
        return None
    value = _question_value(transcript)
    if value is None:
        return None
    scaled = value * 1_000_000
    if scaled.denominator != 1:
        return None
    whole, decimal = divmod(abs(scaled.numerator), 1_000_000)
    sign = "-" if scaled.numerator < 0 else ""
    answer = f"{sign}{whole}"
    if decimal:
        answer += f".{decimal:06d}".rstrip("0")
    return answer if re.fullmatch(_RESULT, answer) else None


_SPOKEN_NUMBERS = {
    word: str(number)
    for number, word in enumerate("zero one two three four five six seven eight nine ten".split())
}
_VOICE_OPERAND = r"(?:[0-9]{1,4}|" + "|".join(_SPOKEN_NUMBERS) + ")"
_VOICE_MATH = re.compile(
    r"(?P<prefix>(?:what is|what'?s|how much is|calculate|compute) )?"
    rf"(?P<left>{_VOICE_OPERAND}) *(?P<op>[-+*/]) *(?P<right>{_VOICE_OPERAND})[.?!]?",
    re.ASCII,
)


def voice_math_expression(transcript: str) -> str | None:
    """Recognize one complete spoken calculation without rewriting the transcript."""
    if len(transcript) > _MAX_REPLY_CHARS:
        return None
    match = _VOICE_MATH.fullmatch(_normalize(transcript))
    if not match:
        return None
    # Dates, ranges and dimensions are ambiguous without a question prefix.
    if not match["prefix"] and re.search(r"[-/×]|\d\s*[xX]\s*\d", transcript):
        return None
    left = _SPOKEN_NUMBERS.get(match["left"], match["left"])
    right = _SPOKEN_NUMBERS.get(match["right"], match["right"])
    return f"{left} {match['op']} {right}"


def _complete_voice_echo(question: str, transcript: str) -> str:
    """Calculate from the parsed question when the model supplied no result."""
    value = _evaluate(question)
    if value is None or value.denominator != 1:
        return question
    equation = f"{question} = {value.numerator}."
    return equation if is_verified_arithmetic_reply(equation, transcript) else question


def format_voice_equation(reply: str, transcript: str) -> str:
    """Complete an exact echo or shorten a repeated answer matching the question."""
    if len(reply) > _MAX_REPLY_CHARS or len(transcript) > _MAX_REPLY_CHARS:
        return reply
    question = voice_math_expression(transcript)
    if not question:
        return reply
    if reply == question:
        return _complete_voice_echo(question, transcript)
    # Some local models say "12 (7 + 5 = 12)". Accept only a complete,
    # matching two-operand expression. Never strip trailing claims or commands.
    match = re.fullmatch(
        r"(?:(?P<echo>-?[0-9]{1,9})\s*\()?"
        r"(?P<left>[0-9]{1,4})\s*(?P<op>[-+*/])\s*(?P<right>[0-9]{1,4})"
        r"\s*=\s*(?P<answer>-?[0-9]{1,9})(?(echo)\))\.?",
        _normalize(reply),
    )
    if not match or match["echo"] not in (None, match["answer"]):
        return reply
    expr = f"{match['left']} {match['op']} {match['right']}"
    if expr != question:
        return reply
    equation = f"{expr} = {match['answer']}."
    return equation if is_verified_arithmetic_reply(equation, transcript) else reply


def is_verified_arithmetic_reply(reply: str, transcript: str = "") -> bool:
    """Return True only for a reply made entirely of verified arithmetic."""
    if not reply or len(reply) > _MAX_REPLY_CHARS:
        return False
    sentences = [part for part in _SENTENCE_SPLIT_RE.split(reply.strip()) if part.strip()]
    if not sentences or len(sentences) > _MAX_SENTENCES:
        return False
    asked: Fraction | None = None
    asked_checked = False
    question = voice_math_expression(transcript)
    for sentence in sentences:
        normalized = _strip_terminal(_normalize(sentence))
        equation = _EQUATION_RE.fullmatch(normalized)
        if equation is not None:
            # A true equation can still answer a different question.
            if question and _TOKEN_RE.findall(equation["expr"]) != _TOKEN_RE.findall(question):
                return False
            value = _evaluate(equation["expr"])
            if value is None or value != Fraction(equation["result"]):
                return False
            continue
        bare = _BARE_RESULT_RE.fullmatch(normalized)
        if bare is None:
            return False
        if not asked_checked:
            asked = _question_value(transcript)
            asked_checked = True
        if asked is None or asked != Fraction(bare["result"]):
            return False
    return True


__all__ = [
    "calculate_direct_reply",
    "format_voice_equation",
    "is_verified_arithmetic_reply",
    "voice_math_expression",
]
