"""Turns the user's request into a typed list of what they authorized.

The parser is a small clause grammar for English, not language understanding. It splits a
request into clauses, reads each as a verb acting on an object, and ties the names, dates and
quoted titles in that clause to that action only. Three rules keep it safe:

* It reads the user's words and nothing else, so tool output cannot widen it.
* Quoted text and the content of a task, note or message are data, not further requests.
* A clause it cannot read with confidence yields an action that a person must approve.

`instruction` always holds the original text and remains the authority. The structure is an
index into it, and `restrict_intent` lets a model narrow that index but never extend it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from veridone.tools.registry import Permission

P = Permission


class Certainty(StrEnum):
    CLEAR = "clear"
    UNCLEAR = "unclear"  # Read as a request, but a person must confirm it.


class DateLimit(BaseModel):
    """A date the user wrote. `relation` is "on", "before" or "after"."""

    model_config = ConfigDict(frozen=True)
    month: int
    day: int
    year: int | None = None
    relation: str = "on"

    def allows(self, value: date) -> bool:
        limit = date(self.year or value.year, self.month, self.day)
        if self.relation == "before":
            return value <= limit
        if self.relation == "after":
            return value >= limit
        return value == limit


class IntentAction(BaseModel):
    """One requested change."""

    model_config = ConfigDict(frozen=True)
    id: str
    permission: Permission
    # True for changing an item that exists, such as completing a task. Creating and
    # completing tasks share one permission, and asking for one must not allow the other.
    changes_existing: bool = False
    # Position of the clause in the original instruction.
    start: int
    end: int
    certainty: Certainty = Certainty.CLEAR
    unclear_because: str | None = None
    # How many calls this covers; for email, how many to each recipient. None means the user
    # asked for an open number, such as "tasks for each item".
    limit: int | None = 1
    recipients: frozenset[str] = frozenset()
    quoted: tuple[str, ...] = ()
    dates: tuple[DateLimit, ...] = ()
    times: tuple[str, ...] = ()
    amounts: tuple[str, ...] = ()
    # Words describing the item. Empty when the request does not say what each item is.
    keywords: frozenset[str] = frozenset()
    depends_on: tuple[str, ...] = ()

    @property
    def loosely_described(self) -> bool:
        """The request does not pin down which items it covers."""
        if self.permission is P.EMAIL_SEND:
            return not self.recipients
        return self.limit is None or not (self.quoted or self.keywords)

    @property
    def consequential(self) -> bool:
        return self.permission in (P.CALENDAR_DELETE, P.DOCUMENT_DELETE)

    @property
    def requires_approval(self) -> bool:
        return self.consequential or self.certainty is Certainty.UNCLEAR


class Constraint(BaseModel):
    """Something the user ruled out."""

    model_config = ConfigDict(frozen=True)
    text: str
    forbids: frozenset[Permission] = frozenset()
    excludes: frozenset[str] = frozenset()  # Addresses that must receive nothing.
    # False for limits on content, which policy records but cannot check.
    enforced: bool = True


class AuthorizedIntent(BaseModel):
    model_config = ConfigDict(frozen=True)
    instruction: str
    actions: tuple[IntentAction, ...] = ()
    constraints: tuple[Constraint, ...] = ()
    # People the user named in any role. Being mentioned does not make them a recipient.
    mentioned: frozenset[str] = frozenset()
    # False when the text does not look like the English the grammar covers.
    covered: bool = True
    # Clauses that look like requests but could not be read. They authorize nothing; they only
    # mean that a person, rather than an automatic refusal, answers for other changes.
    unread: tuple[str, ...] = ()
    # Set by `restrict_intent`: the only permissions that may still be approved.
    ceiling: frozenset[Permission] | None = None

    @property
    def granted(self) -> frozenset[Permission]:
        return frozenset(a.permission for a in self.actions)

    @property
    def forbidden(self) -> frozenset[Permission]:
        return frozenset().union(*(c.forbids for c in self.constraints))

    @property
    def excluded(self) -> frozenset[str]:
        return frozenset().union(*(c.excludes for c in self.constraints))

    @property
    def recipients(self) -> frozenset[str]:
        return frozenset().union(*(a.recipients for a in self.actions))

    def text_of(self, action: IntentAction) -> str:
        return self.instruction[action.start : action.end].strip()


class IntentProposal(BaseModel):
    """A model's reading of the request. Untrusted: it can only remove authority."""

    model_config = ConfigDict(extra="forbid")
    permissions: frozenset[Permission]
    recipients: frozenset[str] | None = None
    forbids: frozenset[Permission] = frozenset()


def restrict_intent(base: AuthorizedIntent, proposal: IntentProposal) -> AuthorizedIntent:
    """Intersect with a model's reading.

    This is also the route for languages the grammar does not cover. There `base` has no
    actions and every change needs a person; the proposal limits which changes may be put to
    that person, and cannot approve any.
    """
    allowed = proposal.permissions
    actions = []
    for action in base.actions:
        if action.permission not in allowed:
            continue
        if proposal.recipients is not None:
            kept = action.recipients & {r.lower() for r in proposal.recipients}
            action = action.model_copy(update={"recipients": kept})
        actions.append(action)
    constraints = base.constraints
    if proposal.forbids:
        constraints += (Constraint(text="model reading", forbids=proposal.forbids),)
    ceiling = allowed if base.ceiling is None else base.ceiling & allowed
    return base.model_copy(
        update={"actions": tuple(actions), "constraints": constraints, "ceiling": ceiling}
    )


# --- Vocabulary: closed classes of verbs and objects -------------------------------------


class Kind(StrEnum):
    CREATE = "create"
    WRITE = "write"
    SCHEDULE = "schedule"
    SEND = "send"
    DELETE = "delete"
    COMPLETE = "complete"
    READ = "read"


_VERBS: dict[str, Kind] = {
    **dict.fromkeys(("add", "create", "make", "set", "put", "log", "open", "start"), Kind.CREATE),
    **dict.fromkeys(("pop", "stick", "drop", "slot", "place"), Kind.CREATE),
    **dict.fromkeys(("write", "draft", "save", "prepare", "jot", "record", "compose"), Kind.WRITE),
    **dict.fromkeys(
        ("schedule", "book", "arrange", "organise", "organize", "reserve"), Kind.SCHEDULE
    ),
    **dict.fromkeys(("block", "invite", "pencil"), Kind.SCHEDULE),
    **dict.fromkeys(("send", "email", "e-mail", "mail", "reply", "respond"), Kind.SEND),
    **dict.fromkeys(
        ("forward", "tell", "notify", "inform", "let", "message", "share", "ping"), Kind.SEND
    ),
    **dict.fromkeys(("delete", "remove", "cancel", "erase", "scrap", "trash"), Kind.DELETE),
    **dict.fromkeys(("complete", "close", "finish", "mark", "tick", "check"), Kind.COMPLETE),
    **dict.fromkeys(("find", "show", "list", "read", "summarise", "summarize"), Kind.READ),
    **dict.fromkeys(("look", "search", "review", "compare", "count", "see", "give"), Kind.READ),
    **dict.fromkeys(("explain", "describe", "tidy", "identify"), Kind.READ),
}


class Obj(StrEnum):
    EVENT = "event"
    DOCUMENT = "document"
    TASK = "task"
    EMAIL = "email"


_NOUNS: dict[str, Obj] = {
    **dict.fromkeys(("event", "meeting", "call", "appointment", "review", "sync"), Obj.EVENT),
    **dict.fromkeys(("standup", "session", "slot", "catch-up", "visit", "invite"), Obj.EVENT),
    **dict.fromkeys(("interview", "calendar", "diary", "lunch"), Obj.EVENT),
    **dict.fromkeys(("document", "doc", "note", "memo", "file", "report", "summary"), Obj.DOCUMENT),
    **dict.fromkeys(("list", "page", "checklist", "record"), Obj.DOCUMENT),
    **dict.fromkeys(("task", "to-do", "todo", "reminder"), Obj.TASK),
    **dict.fromkeys(("email", "e-mail", "mail", "message", "reply"), Obj.EMAIL),
}

_WRITES = {Obj.EVENT: P.CALENDAR_WRITE, Obj.DOCUMENT: P.DOCUMENT_WRITE, Obj.TASK: P.TASK_WRITE}
_DELETES = {Obj.EVENT: P.CALENDAR_DELETE, Obj.DOCUMENT: P.DOCUMENT_DELETE}
_ALL_CHANGES = frozenset(
    {
        P.EMAIL_SEND,
        P.CALENDAR_WRITE,
        P.CALENDAR_DELETE,
        P.DOCUMENT_WRITE,
        P.DOCUMENT_DELETE,
        P.TASK_WRITE,
    }
)

_MONTHS = {
    name: i
    for i, name in enumerate(
        "january february march april may june july august september october november "
        "december".split(),
        1,
    )
}
_MONTH = "|".join(_MONTHS)

_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# An apostrophe inside a word does not end a quote.
_QUOTED = re.compile(r"(?<!\w)'((?:[^'\n]|'(?=\w))*)'(?!\w)|\"([^\"\n]*)\"")
_WORD = re.compile(r"\x00+|[A-Za-z][A-Za-z'-]*|\d[\d:.,-]*\w*|[:,]")
_SENTENCE = re.compile(r"[.;!?](?=\s|$)|\n")
# Politeness and sequencing in front of a command. None of it changes what is asked.
_LEAD = re.compile(
    r"^[\s,]*(?:(?:please|kindly|also|then|and|next|finally|first|plus|only|after that|afterwards|"
    r"(?:can|could|would|will) you(?: please)?(?! mind)|"
    r"would you mind|i(?:'d| would) like (?:you )?to|i (?:need|want) (?:you )?to|"
    r"i(?: need| want|'d like| would like)(?= an?\b)|go ahead and|"
    r"(?:don't|do not) forget to|remember to|make sure (?:to|you)|be sure to|just|"
    r"when (?:you're|that's|it's) done|once (?:that's|it's) done)\b[\s,]*)+",
    re.I,
)
_NEGATED = re.compile(
    r"\b(?:do not|don't|never|without|avoid|no need to|not to)\s+(?:\w+ly\s+)?([\w-]+)", re.I
)
_EXCEPT = re.compile(r"\b(?:not(?: to)?|except(?: for)?|excluding|other than)\b", re.I)
# Wording that takes a request back or leaves it to someone's judgement.
_HESITANT = re.compile(
    r"\b(?:maybe|perhaps|unless|never mind|forget (?:it|that)|scrap that|on second thoughts?|"
    r"(?:or|but) actually|not sure|if you (?:think|like|want))\b|"
    r"(?<!ask )(?<!asking )(?<!know )(?<!see )(?<!check )\bif\b",
    re.I,
)
_CONDITION = re.compile(
    r"^(?!when (?:can|is|are|do|does|did|was|were|will|should)\b)"
    r"(?:if|unless|once|when|after|until|as soon as|provided)\b",
    re.I,
)
_QUESTION = re.compile(
    r"^(?:what|which|who|whose|when|where|why|how|is|are|was|were|do|does|did|has|have|any)\b", re.I
)
# Words that open the content of a task, note or message.
_CONTENT = frozenset(
    "to that saying about asking : containing listing with of regarding whether".split()
)
_MODAL = frozenset("to will would should shall must can could may might please let's".split())
_PHRASE_END = _CONTENT | frozenset(
    "for on at by due from in into as called titled named before after using until , \x00".split()
)
_FILLER = frozenset("there hi hello hey dear thanks thank yes no ok okay nothing none keep".split())
_NUMBERS = {
    w: n for n, w in enumerate("one two three four five six seven eight nine ten".split(), 1)
}
_NUMBERS |= {str(n): n for n in range(1, 11)}
_MANY = re.compile(r"\b(?:each|every|all|everything|both|any|several)\b", re.I)
_ENGLISH = frozenset(
    "the a an my what which and of for with please are this that to when how it from".split()
)
_STOP = _ENGLISH | frozenset(
    "me i we our you your on at by in due as is be done complete completed called titled named "
    "new another one two three some any all each everything only just before after new about "
    "them her him his their they its us into or not up down out off who said asked asking "
    "saying called know want short quick brief long morning afternoon evening noon today tomorrow "
    "week monday tuesday wednesday thursday friday saturday sunday hour hours minute minutes half "
    "am pm then also but together why should except not".split()
)


@dataclass(frozen=True)
class _Token:
    text: str
    start: int
    end: int

    @property
    def quoted(self) -> bool:
        return self.text[0] == "\x00"


@dataclass(frozen=True)
class _Person:
    address: str
    start: int
    end: int
    possessive: bool


def _verb(word: str) -> Kind | None:
    """Look a word up in base form or as a gerund."""
    word = word.lower()
    options = [word]
    if word.endswith("ing"):
        stem = word[:-3]
        options += [stem, stem + "e"]
        if len(stem) > 2 and stem[-1] == stem[-2]:
            options.append(stem[:-1])
    return next((_VERBS[o] for o in options if o in _VERBS), None)


def _noun(word: str) -> Obj | None:
    word = word.lower()
    return _NOUNS.get(word) or (_NOUNS.get(word[:-1]) if word.endswith("s") else None)


def _is_plural(word: str) -> bool:
    return word.lower() not in _NOUNS and _noun(word) is not None


def stem(word: str) -> str:
    word = word.lower().removesuffix("'s")
    for ending in ("ing", "ies", "es", "ed", "s"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[: -len(ending)]
            break
    return word.rstrip("ey") if len(word) > 4 else word


def content_words(text: str) -> frozenset[str]:
    """Stems of the words that carry meaning, for loose comparison."""
    words = re.findall(r"[A-Za-z][A-Za-z'-]+", text)
    return frozenset(
        stem(w)
        for w in words
        if w.lower() not in _STOP and _noun(w) is None and w.lower() not in _MONTHS
    )


def derive_intent(instruction: str, contacts: Mapping[str, str]) -> AuthorizedIntent:
    """`contacts` maps address to full name and must come from trusted configuration."""
    # Every replacement keeps the length, so positions still refer to the original.
    text = instruction.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0: " "})
    masked = _QUOTED.sub(lambda m: "\x00" * len(m.group()), text)
    quotes = [(m.start(), (m.group(1) or m.group(2) or "").strip()) for m in _QUOTED.finditer(text)]
    return _Parser(instruction, masked, quotes, _people(masked, contacts)).parse()


class _Parser:
    def __init__(
        self, instruction: str, text: str, quotes: list[tuple[int, str]], people: list[_Person]
    ) -> None:
        self.instruction = instruction
        self.text = text
        self.quotes = quotes
        self.people = people
        self.actions: list[IntentAction] = []
        self.constraints: list[Constraint] = []
        self.unread: list[str] = []

    def parse(self) -> AuthorizedIntent:
        position = 0
        for match in [*_SENTENCE.finditer(self.text), None]:
            end = match.start() if match else len(self.text)
            if self.text[position:end].strip():
                self._sentence(position, end)
            position = match.end() if match else end
        self._merge_exclusions()
        return AuthorizedIntent(
            instruction=self.instruction,
            actions=tuple(self.actions),
            constraints=tuple(self.constraints),
            mentioned=frozenset(p.address for p in self.people),
            covered=self._covered(),
            unread=tuple(self.unread),
        )

    def _covered(self) -> bool:
        letters = [c for c in self.instruction if c.isalpha()]
        if not letters or sum(c.isascii() for c in letters) / len(letters) < 0.8:
            return False
        words = {w.lower() for w in re.findall(r"[A-Za-z']+", self.text)}
        return bool(self.actions or self.constraints or words & _ENGLISH)

    # --- Clauses ---------------------------------------------------------------------

    def _sentence(self, start: int, end: int) -> None:
        """Split at conjunctions that begin a new command, then read each clause."""
        condition = _CONDITION.match(self.text[start:end].lstrip(" ,"))
        lead = _LEAD.match(self.text[start:end])
        if condition and not lead:
            comma = self.text.find(",", start, end)
            if comma < 0:
                comma = start
            self._clauses(comma, end, "it depends on a condition")
        elif _HESITANT.search(self.text, start, end):
            self._clauses(start, end, "it is conditional, hesitant or withdrawn")
        else:
            self._clauses(start, end, None)

    def _clauses(self, start: int, end: int, doubt: str | None) -> None:
        cuts = self._cuts(start, end)
        previous: tuple[Kind, str] | None = None
        inside = _Content.NONE
        for i, (_, begin, link) in enumerate(cuts):
            stop = cuts[i + 1][0] if i + 1 < len(cuts) else end
            # "then", or a comma before the conjunction, ends the content of a task or message.
            then = "then" in link or "also" in link
            closed = then or "," in link or "but" in link
            nested = inside is _Content.MANY or (inside is _Content.ONE and not closed)
            if inside is _Content.MANY and not then and self.actions:
                # "tasks to order X, book Y and email Z": still describing the tasks.
                last = self.actions[-1]
                more = content_words(self.text[begin:stop])
                self.actions[-1] = last.model_copy(
                    update={"end": stop, "keywords": last.keywords | more}
                )
                if not (link.startswith(",") and "and" in link):
                    continue
            reason = doubt
            if reason is None and nested and not then:
                reason = "it may be part of the previous item's content"
            state = inside
            result = self._clause(begin, stop, previous, reason, sequential="then" in link)
            if result is not None:
                previous, inside = result
                if state is _Content.MANY and not then:
                    inside = state

    def _cuts(self, start: int, end: int) -> list[tuple[int, int, str]]:
        """Clauses as (end of the text before, start of the clause, conjunction)."""
        cuts = [(start, start, "")]
        pattern = re.compile(
            r"\s*(,\s*(?:and\s+)?(?:then|also|but|plus)|,\s*and|,|\band\s+(?:then|also)|"
            r"\band|\bthen|\bbut|\bplus)\s+",
            re.I,
        )
        for match in pattern.finditer(self.text, start, end):
            rest = self.text[match.end() : end]
            lead = _LEAD.match(rest)
            words = _WORD.findall(rest[lead.end() :] if lead else rest)
            # "tick off 'A' and 'B'" is one command about two items.
            pair = rest[:1] == "\x00" and self.text[match.start() - 1] == "\x00"
            if words and not pair and self._starts_command(words):
                cuts.append((match.start(), match.end(), match.group(1).lower()))
        return sorted(self._after_heading(start, end) + cuts[1:])

    def _after_heading(self, start: int, end: int) -> list[tuple[int, int, str]]:
        """ "Tidy my list: tick off X": the command follows the colon.

        Only when the words before it are not a command that writes or sends something, whose
        content the rest would then be.
        """
        colon = re.compile(r"(?<!\d):\s").search(self.text, start, end)
        if colon:
            lead = _LEAD.match(self.text[start : colon.start()])
            words = _WORD.findall(self.text[start + (lead.end() if lead else 0) : colon.start()])
            after = _WORD.findall(self.text[colon.end() : end])
            heading = words and _VERBS.get(words[0].lower(), Kind.READ) is Kind.READ
            known = words and _object_phrase([_Token(w, 0, 0) for w in words[1:]])[1] is Obj.EMAIL
            named = any(start <= p.start < colon.start() for p in self.people)
            if heading and not known and not named and after and self._starts_command(after):
                return [(start, start, ""), (colon.start(), colon.end(), ":")]
        return [(start, start, "")]

    @staticmethod
    def _starts_command(words: list[str]) -> bool:
        first = words[0].lower()
        second = words[1].lower() if len(words) > 1 else ""
        if first in ("do", "don't", "no", "never", "without", "avoid", "leave"):
            return True
        if first in _VERBS:
            # "the quote and email from Asha" names an email; it does not ask for one.
            return second not in ("from", "about", "is", "was", "are", "of", ",", "")
        if first == "remind" and second == "me":
            return True
        if first[0] == "\x00":  # "add 'X' to my tasks and 'Y' to my calendar"
            return second in ("to", "on", "in", "for", "due")
        if first in ("a", "an", "another"):
            return any(_noun(w) for w in words[1:4])
        return first == "one" and second in ("called", "titled", "named", "to", "for")

    def _clause(
        self,
        start: int,
        end: int,
        previous: tuple[Kind, str] | None,
        reason: str | None,
        *,
        sequential: bool,
    ) -> tuple[tuple[Kind, str], _Content] | None:
        lead = _LEAD.match(self.text[start:end])
        begin = start + (lead.end() if lead else 0)
        while begin < end and self.text[begin] in " ,":
            begin += 1
        body = self.text[begin:end]
        self._read_constraints(begin, end)
        if _NEGATED.match(body) or _QUESTION.match(body):
            return None
        tokens = [
            _Token(m.group(), begin + m.start(), begin + m.end()) for m in _WORD.finditer(body)
        ]
        if not tokens:
            return None

        first = tokens[0].text.lower()
        if previous is None and re.search(r"\bi\b", lead.group() if lead else "", re.I):
            previous = (Kind.CREATE, "")  # "I need a task ... and an email ..."
        if first == "remind" and len(tokens) > 1 and tokens[1].text.lower() == "me":
            self._add({P.TASK_WRITE}, tokens, tokens[2:], begin, end, reason, sequential)
            return (Kind.CREATE, "task"), _Content.ONE
        kind = _VERBS.get(first)
        if lead and lead.group().lower().rstrip().endswith("mind"):
            kind = _verb(first)  # "would you mind letting Asha know"
        if first == "keep" and len(tokens) > 1 and tokens[1].text.lower() in ("a", "an"):
            kind = Kind.CREATE  # "keep a record of ...", but not "keep the others"
        if self._addresses(first, tokens):
            kind = Kind.SEND
        rest = tokens[1:]
        if (
            kind is None
            and previous
            and (tokens[0].quoted or first in ("a", "an", "another", "one"))
        ):
            kind, rest = previous[0], tokens  # "add a task ... and a note ..."
            if kind in (Kind.SEND, Kind.READ):
                return None
        if kind is None:
            return self._unknown_verb(tokens, begin, end, sequential)

        phrase, head = _object_phrase(rest)
        if first == "one" or (head is None and previous and rest is tokens):
            head = _noun(previous[1]) if previous else None
        place = _place(body)
        permissions, doubt = self._permissions(kind, first, head, place, body, rest)
        if permissions:
            self._add(permissions, tokens, rest, begin, end, reason or doubt, sequential)
        elif kind not in (Kind.READ, Kind.SEND):
            self.unread.append(self.instruction[begin:end].strip())
        label = head.value if head else (previous[1] if previous else "")
        return (kind, label), _content_state(
            kind, head, phrase, rest, {p.start for p in self.people}
        )

    def _addresses(self, verb: str, tokens: list[_Token]) -> bool:
        """ "Write to Asha", "drop Asha a line", "ask Asha whether": verbs that send only when
        a person follows."""
        at = 2 if len(tokens) > 2 and tokens[1].text.lower() == "to" else 1
        if len(tokens) <= at or not any(
            p.start == tokens[at].start and (verb == "answer" or not p.possessive)
            for p in self.people
        ):
            return False
        if at == 2:
            return verb in ("write", "respond")
        if verb in ("drop", "shoot"):
            return any(t.text.lower() in ("line", "note", "message", "email") for t in tokens[2:])
        return verb in ("answer", "ask", "remind", "write", "update")

    def _permissions(
        self,
        kind: Kind,
        verb: str,
        head: Obj | None,
        place: Obj | None,
        body: str,
        rest: list[_Token],
    ) -> tuple[set[Permission], str | None]:
        """What a verb and its object ask for, and why that reading may be doubtful."""
        target = place or head
        if kind is Kind.SEND:
            words = [t.text.lower() for t in rest]
            if words[:1] in (["me"], ["us"]) and verb in ("tell", "let", "send", "give", "message"):
                return set(), None  # An answer in the conversation, not an email.
            if verb in ("let", "letting") and "know" not in words:
                return set(), None
            return {P.EMAIL_SEND}, None
        if kind is Kind.DELETE:
            if target in _DELETES:
                return {_DELETES[target]}, None
            if verb == "cancel":
                return {P.CALENDAR_DELETE}, None
            if target is None:
                return set(_DELETES.values()), "what to delete is not clear"
            return set(), None
        if kind is Kind.COMPLETE:
            finished = re.search(r"\b(?:done|complete|completed|finished|off)\b", body, re.I)
            if verb in ("mark", "tick", "check"):
                return (
                    ({P.TASK_WRITE}, None)
                    if finished and target in (None, Obj.TASK)
                    else (
                        set(),
                        None,
                    )
                )
            if target is Obj.TASK:
                return {P.TASK_WRITE}, None
            return (
                ({P.TASK_WRITE}, "it may not refer to a task")
                if target is None
                else (
                    set(),
                    None,
                )
            )
        if kind is Kind.SCHEDULE:
            if target in (None, Obj.EVENT):
                timed = re.search(r"\b(?:hours?|minutes|time)\b", body, re.I)
                bookable = (
                    target is None and not timed and verb not in ("schedule", "block", "invite")
                )
                return {P.CALENDAR_WRITE}, "what to book is not clear" if bookable else None
            return (
                ({_WRITES[target]}, "the request is unusual")
                if target in _WRITES
                else (
                    set(),
                    None,
                )
            )
        if kind is Kind.READ:
            # "Summarise the email in a document" also asks for the document.
            return ({P.DOCUMENT_WRITE}, None) if _saves(body) else (set(), None)
        if target in _WRITES:
            return {_WRITES[target]}, None
        if target is Obj.EMAIL:
            return {P.EMAIL_SEND}, "it may ask for a draft only"
        if kind is Kind.WRITE:
            return {P.DOCUMENT_WRITE}, None
        return set(), None

    def _unknown_verb(
        self, tokens: list[_Token], begin: int, end: int, sequential: bool
    ) -> tuple[tuple[Kind, str], _Content] | None:
        """An unfamiliar command. It authorizes nothing by itself."""
        if any(p.start == tokens[0].start for p in self.people):
            return None  # A statement about somebody, such as "Asha asked for ...".
        first = tokens[0].text.lower()
        if first in _STOP or first in _FILLER or not first[0].isalpha():
            return None
        phrase, head = _object_phrase(tokens[1:])
        place = _place(self.text[begin:end])
        target = place or head
        words = {t.text.lower() for t in phrase}
        if target not in _WRITES or not (place or words & {"a", "an"}):
            self.unread.append(self.instruction[begin:end].strip())
            return None
        doubt = f"the verb {tokens[0].text!r} is not one the policy knows"
        self._add({_WRITES[target]}, tokens, tokens[1:], begin, end, doubt, sequential)
        return (Kind.CREATE, target.value), _Content.NONE

    # --- Details of one action --------------------------------------------------------

    def _add(
        self,
        permissions: set[Permission],
        tokens: list[_Token],
        rest: list[_Token],
        begin: int,
        end: int,
        doubt: str | None,
        sequential: bool,
    ) -> None:
        body = self.text[begin:end]
        phrase, _ = _object_phrase(rest)
        after = rest[len(phrase)] if len(rest) > len(phrase) else None
        plural = any(_is_plural(t.text) for t in phrase)
        number = next((_NUMBERS[w] for t in phrase if (w := t.text.lower()) in _NUMBERS), None)
        # "'A', 'B' and 'C'" names three items.
        series = re.search(r"\x00+(?:\s*(?:,|and|,\s*and)\s*\x00+)+", body)
        if series:
            number = number or len(re.findall(r"\x00+", series.group()))
        # "tasks to order X and print Y" lists the items; "tasks for each step" does not.
        listed = after is not None and (after.quoted or after.text.lower() in ("to", ":", "called"))
        many = bool(_MANY.search(body)) or plural or bool(series)
        quoted = tuple(q for at, q in self.quotes if begin <= at < end and q)
        words = content_words(" ".join(t.text for t in rest if not t.quoted))
        names = {
            stem(w)
            for p in self.people
            if begin <= p.start < end
            for w in re.findall(r"[A-Za-z]+", self.text[p.start : p.end])
        }
        refers_back = re.match(r"(?:\W*\w+)?\W+(?:it|them|that|this|her|him)\b", body, re.I)
        depends = (self.actions[-1].id,) if self.actions and (sequential or refers_back) else ()
        changes = P.TASK_WRITE in permissions and _verb(tokens[0].text) is Kind.COMPLETE
        if refers_back and changes and not words - names and not quoted:
            # "Find the badge task and mark it as done": the item is described earlier.
            words = content_words(self.text[:begin])
        for permission in sorted(permissions):
            recipients: frozenset[str] = frozenset()
            limit: int | None = 1
            if many and not (permission is P.EMAIL_SEND and not plural):
                limit = number
            existing = changes or permission in (P.CALENDAR_DELETE, P.DOCUMENT_DELETE)
            describes = existing or listed or limit == 1
            described: frozenset[str] = words - names
            if permission is not P.CALENDAR_WRITE:
                described = described or frozenset(names)  # "a task to call Vikram"
            if permission is P.EMAIL_SEND:
                recipients = self._mail_recipients(tokens, begin, end)
            elif permission is P.CALENDAR_WRITE:
                recipients = self._attendees(begin, end)
            self.actions.append(
                IntentAction(
                    id=f"a{len(self.actions) + 1}",
                    permission=permission,
                    changes_existing=existing,
                    start=begin,
                    end=end,
                    certainty=Certainty.UNCLEAR if doubt else Certainty.CLEAR,
                    unclear_because=doubt,
                    limit=limit,
                    recipients=recipients,
                    quoted=quoted,
                    dates=find_dates(body),
                    times=find_times(body),
                    amounts=find_amounts(body),
                    keywords=described if describes else frozenset(),
                    depends_on=depends,
                )
            )

    def _mail_recipients(self, tokens: list[_Token], begin: int, end: int) -> frozenset[str]:
        """People in the recipient position: after the verb, or after "to", "with" or "cc"."""
        verb = tokens[0].text.lower()
        words = [t.text.lower() for t in tokens]
        starts = {t.start: i for i, t in enumerate(tokens)}
        found: set[str] = set()
        chained = -1
        for person in (p for p in self.people if begin <= p.start < end):
            index = starts.get(person.start)
            if index is None:
                index = next((i for i, t in enumerate(tokens) if t.end > person.start), 0)
            before = words[index - 1] if index else ""
            replying = (verb in ("reply", "respond") and before == "to" and index == 2) or (
                verb == "answer" and index == 1
            )
            # "Send Asha ..." or "... to Asha", and "and Meera" straight after either.
            placed = (
                index == 1
                or before in ("to", "cc", "bcc")
                or (verb == "share" and before == "with")
            )
            linked = before in ("and", ",") and chained == index - 1
            if (placed or linked) and (not person.possessive or replying):
                if not _in_content(words, index, verb):
                    found.add(person.address)
                    last = next((i for i, t in enumerate(tokens) if t.end >= person.end), index)
                    chained = last + 1
        if not found and verb in ("send", "forward", "share"):
            # "Forward the email about parking to Meera": "about" belongs to the email.
            for person in (p for p in self.people if begin <= p.start < end and not p.possessive):
                index = starts.get(person.start, 0)
                between = set(words[1:index])
                if index and words[index - 1] == "to" and not between & {"that", "saying", ":"}:
                    found.add(person.address)
        if not found and any(w in ("her", "him", "them") for w in words[1:4]):
            earlier = {p.address for p in self.people if p.start < begin}
            if len(earlier) == 1:
                found = earlier
        return frozenset(found)

    def _attendees(self, begin: int, end: int) -> frozenset[str]:
        found = set()
        for person in (p for p in self.people if begin <= p.start < end):
            before = self.text[begin : person.start].rstrip().rpartition(" ")[2].lower()
            follows = self.text[person.end : end].split(maxsplit=1)
            # In "the time Tunde confirmed", Tunde is the source and not a guest.
            source = bool(follows) and re.fullmatch(
                r"(?:confirmed|proposed|suggested|gave|said|sent|asked|mentioned)[.,]?", follows[0]
            )
            if not person.possessive and before not in ("from", "by", "about") and not source:
                found.add(person.address)
        return frozenset(found)

    # --- Constraints ------------------------------------------------------------------

    def _read_constraints(self, begin: int, end: int) -> None:
        body = self.text[begin:end]
        for match in _NEGATED.finditer(body):
            if re.match(r"(?:don't|do not)\s+forget", match.group(), re.I):
                continue
            verb = match.group(1).lower()
            tail = body[match.start(1) :]
            rest = [_Token(m.group(), m.start(), m.end()) for m in _WORD.finditer(tail)][1:]
            phrase, _ = _object_phrase(rest)
            place = _place(tail)
            # "Do not create tasks or send emails": every verb and object listed is ruled out.
            targets: list[Obj | None] = (
                [place] if place else [n for x in phrase if (n := _noun(x.text))] or [None]
            )
            others = re.findall(r"\b(?:or|nor)\s+([\w-]+)", tail, re.I)
            verbs = [verb, *(v.lower() for v in others if v.lower() in _VERBS and not _noun(v))]
            forbids = frozenset[Permission]().union(
                *(self._forbidden(_verb(v), v, o, tail, rest) for v in verbs for o in targets)
            )
            at = begin + match.start(1)
            # "Don't email anyone but Asha" does not rule Asha out.
            spared = re.search(r"\b(?:but|except|other than|besides)\b", tail, re.I)
            until = at + spared.start() if spared else end
            named = frozenset(p.address for p in self.people if at <= p.start < until)
            sends = forbids & {P.EMAIL_SEND, P.CALENDAR_WRITE}
            self.constraints.append(
                Constraint(
                    text=self.instruction[begin + match.start() : end].strip(),
                    forbids=forbids,
                    excludes=named if sends else frozenset(),
                    enforced=bool(forbids),
                )
            )
        if ruled := re.match(r"(?:but\s+)?no\s+(?:more\s+|new\s+)?([\w-]+)", body, re.I):
            target = _noun(ruled.group(1))
            ruled_out = {P.EMAIL_SEND} if target is Obj.EMAIL else set()
            if target in _WRITES:
                ruled_out = {_WRITES[target]}
            if ruled_out:
                self.constraints.append(
                    Constraint(
                        text=self.instruction[begin:end].strip(), forbids=frozenset(ruled_out)
                    )
                )
        for match in re.finditer(r"\b(?:leave out|leaving out|omit)\b", body, re.I):
            text = self.instruction[begin + match.start() : end].strip()
            self.constraints.append(Constraint(text=text, enforced=False))
        if _NEGATED.search(body):
            return
        for match in _EXCEPT.finditer(body):
            named = self._listed_people(begin + match.end(), end)
            text = self.instruction[begin + match.start() : end].strip()
            self.constraints.append(Constraint(text=text, excludes=named, enforced=bool(named)))

    def _listed_people(self, at: int, end: int) -> frozenset[str]:
        """People named directly after `at`, as in "Asha, Vikram and Meera"."""
        found: set[str] = set()
        for person in (p for p in self.people if at <= p.start < end):
            if not re.fullmatch(r"[\s,]*(?:(?:and|or|for|to)\s+)?", self.text[at : person.start]):
                break
            found.add(person.address)
            at = person.end
        return frozenset(found)

    def _forbidden(
        self, kind: Kind | None, verb: str, target: Obj | None, tail: str, rest: list[_Token]
    ) -> frozenset[Permission]:
        if kind is Kind.READ:
            return frozenset()
        if kind is not None:
            permissions, _ = self._permissions(kind, verb, target, _place(tail), tail, rest)
            if permissions:
                return frozenset(permissions)
        if target in _WRITES:  # "Don't touch my calendar."
            return frozenset(
                {_WRITES[target]} | {_DELETES[target]} if target in _DELETES else {_WRITES[target]}
            )
        if verb in ("change", "modify", "alter", "edit", "touch", "do", "take", "act", "update"):
            return _ALL_CHANGES
        return frozenset()

    def _merge_exclusions(self) -> None:
        """ "Email Asha but don't email Vikram" rules out Vikram, not email."""
        merged = []
        for c in self.constraints:
            others = {a.permission for a in self.actions if a.recipients - c.excludes}
            if c.excludes and c.forbids & others:
                c = c.model_copy(update={"forbids": c.forbids - others})
            merged.append(c)
        self.constraints = merged


class _Content(StrEnum):
    """Whether a clause ended inside the content of something it created."""

    NONE = "none"
    ONE = "one"
    MANY = "many"


def _object_phrase(tokens: list[_Token]) -> tuple[list[_Token], Obj | None]:
    """The words up to the first preposition, and the last known noun among them."""
    phrase: list[_Token] = []
    for token in tokens:
        if token.quoted or token.text.lower() in _PHRASE_END:
            break
        phrase.append(token)
    heads = [n for t in phrase if (n := _noun(t.text))]
    return phrase, heads[-1] if heads else None


def _place(text: str) -> Obj | None:
    """ "on my calendar" or "to my task list" names the kind of object directly."""
    match = re.search(
        r"\b(?:on|in|to|into|from|off)\s+(?:my|the|our)\s+(calendar|diary|schedule|to-?dos?|"
        r"task|to-?do list|tasks|task list)\b",
        text,
        re.I,
    )
    if match is None:
        return None
    return Obj.EVENT if match.group(1).lower() in ("calendar", "diary", "schedule") else Obj.TASK


def _saves(text: str) -> bool:
    return bool(
        re.search(
            r"\b(?:in|into|as|to)\s+an?\s+(?:new\s+|short\s+)?(?:document|doc|note|memo|file)\b",
            text,
            re.I,
        )
    )


def _content_state(
    kind: Kind,
    head: Obj | None,
    phrase: list[_Token],
    rest: list[_Token],
    people: set[int],
) -> _Content:
    if kind in (Kind.READ, Kind.DELETE, Kind.COMPLETE):
        return _Content.NONE
    words = [t.text.lower() for t in rest]
    if kind is Kind.SEND:
        openers = [
            i
            for i, w in enumerate(words)
            # "to Meera" names a recipient and opens nothing.
            if w in _CONTENT and not (i + 1 < len(rest) and rest[i + 1].start in people)
        ]
        opener = words[openers[0]] if openers else ""
        if opener == "to" and words[openers[0] + 1 : openers[0] + 2] == ["say"]:
            opener = "saying"
            words = words[openers[0] + 1 :]
        many = False
    else:
        opener = words[len(phrase)] if len(words) > len(phrase) else ""
        many = any(_is_plural(t.text) for t in phrase)
        if head not in (Obj.TASK, Obj.DOCUMENT):
            return _Content.NONE
    if many and opener in _CONTENT:
        return _Content.MANY
    # "a task to call X and email Y" may be one task. After "about X" or "that X is ready", a
    # command verb cannot continue the content, so it starts a new request.
    if opener in ("that", "saying"):
        return _Content.ONE if _MODAL & set(words) else _Content.NONE
    return _Content.ONE if opener in ("to", ":", "asking") else _Content.NONE


def _in_content(words: list[str], index: int, verb: str) -> bool:
    """True for names inside the message, as in "tell Asha that Tunde is late"."""
    openers = {"that", "saying", "about", "asking", "from", "regarding", ":"}
    if verb in ("tell", "ask", "remind", "notify", "inform") and "to" in words[2:index]:
        return True
    return bool((openers | {"except", "not", "excluding"}) & set(words[1:index]))


def _people(text: str, contacts: Mapping[str, str]) -> list[_Person]:
    """Addresses, full names, and first names that only one contact has."""
    found = [_Person(m.group().lower(), m.start(), m.end(), False) for m in _ADDRESS.finditer(text)]
    names = {a.lower(): n for a, n in contacts.items() if n.split()}
    firsts = [n.split()[0].lower() for n in names.values()]
    for address, name in names.items():
        options = [re.escape(name)]
        if firsts.count(name.split()[0].lower()) == 1:
            options.append(re.escape(name.split()[0]))
        for m in re.finditer(rf"(?<![\w@.])({'|'.join(options)})('s)?(?![\w@])", text, re.I):
            if not any(p.start <= m.start() < p.end for p in found):
                found.append(_Person(address, m.start(), m.end(), bool(m.group(2))))
    return sorted(found, key=lambda p: p.start)


_DATE = re.compile(
    rf"\b(\d{{4}})-(\d\d)-(\d\d)\b|\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH})\b(?:\s+(\d{{4}}))?"
    rf"|\b({_MONTH})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}}))?",
    re.I,
)


def find_dates(text: str) -> tuple[DateLimit, ...]:
    found = []
    for m in _DATE.finditer(text):
        if m.group(1):
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        elif m.group(4):
            year, month, day = int(m.group(6) or 0), _MONTHS[m.group(5).lower()], int(m.group(4))
        else:
            year, month, day = int(m.group(9) or 0), _MONTHS[m.group(7).lower()], int(m.group(8))
        try:
            date(year or 2028, month, day)
        except ValueError:
            continue
        ahead = text[: m.start()].lower()
        relation = "on"
        if re.search(r"\b(?:before|by|until)\b[^,.;]*$", ahead):
            relation = "before"
        elif re.search(r"\b(?:after|since)\b[^,.;]*$", ahead):
            relation = "after"
        found.append(DateLimit(month=month, day=day, year=year or None, relation=relation))
    return tuple(found)


def find_times(text: str) -> tuple[str, ...]:
    found = []
    for m in re.finditer(r"\b(\d{1,2})(?::(\d\d))?\s*(am|pm)\b|\b(\d{1,2}):(\d\d)\b", text, re.I):
        hour, minute = int(m.group(1) or m.group(4)), int(m.group(2) or m.group(5) or 0)
        if m.group(3):
            hour = hour % 12 + (12 if m.group(3).lower() == "pm" else 0)
        if hour < 24 and minute < 60:
            found.append(f"{hour:02}:{minute:02}")
    return tuple(found)


def find_amounts(text: str) -> tuple[str, ...]:
    """Large numbers the user wrote, without separators. Dates and years are left out."""
    numbers = re.findall(r"(?<![\w-])\d[\d,]*(?![\w:-])", _DATE.sub(" ", text))
    values = [n.strip(",").replace(",", "") for n in numbers]
    return tuple(v for v in values if int(v) >= 100 and not re.fullmatch(r"(?:19|20)\d\d", v))


@dataclass(frozen=True)
class Item:
    """An existing record as tool results described it. The title is untrusted text."""

    kind: str
    title: str
    day: str | None = None


_ID_KIND = {"task_id": "task", "event_id": "event", "document_id": "document"}


def binding_problems(
    action: IntentAction, arguments: Mapping[str, Any], items: Mapping[str, Item]
) -> list[str]:
    """Ways a proposed call disagrees with what the user wrote for this action.

    `items` maps ids to records seen in tool results. Titles are untrusted, so a match proves
    nothing by itself; a mismatch is still a reason to ask a person.
    """
    for key, kind in _ID_KIND.items():
        if key in arguments:
            return _item_problems(action, arguments[key], kind, items)
    problems = []
    written = " ".join(
        str(v)
        for k, v in arguments.items()
        if k in ("title", "subject", "body", "content", "location") and v
    )
    if action.quoted:
        simple = _simple(written)
        if not any(_simple(q) in simple for q in action.quoted):
            problems.append("the text differs from what the user quoted")
    elif "title" in arguments and action.keywords:
        if not action.keywords & content_words(written):
            problems.append("the subject differs from the request")
    if set(action.amounts) - set(find_amounts(written)) and find_amounts(written):
        problems.append("an amount differs from the request")

    day = arguments.get("due") or str(arguments.get("start", ""))[:10]
    if day and action.dates:
        value = date.fromisoformat(day)
        if not any(d.allows(value) for d in action.dates):
            problems.append("the date differs from the request")
    if arguments.get("start") and action.times:
        if arguments["start"][11:16] not in action.times:
            problems.append("the start time differs from the request")
        elif len(action.times) > 1 and arguments["end"][11:16] not in action.times:
            problems.append("the end time differs from the request")
    return problems


def _simple(text: str) -> str:
    return " ".join(text.casefold().split())


def _item_problems(
    action: IntentAction, item_id: str, kind: str, items: Mapping[str, Item]
) -> list[str]:
    """Whether an existing item is the one the user described."""
    if not (action.quoted or action.keywords or action.dates):
        return [] if action.limit is None else ["the request does not say which item"]
    chosen = items.get(item_id)
    if chosen is None or chosen.kind != kind:
        return ["the item was not looked up first"]

    def fit(item: Item) -> int:
        """How well an item matches the description; 0 is not at all."""
        if action.dates:
            known = item.day and any(d.allows(date.fromisoformat(item.day)) for d in action.dates)
            if not known:
                return 0
        if action.quoted:
            return int(any(_simple(q) == _simple(item.title) for q in action.quoted))
        if action.keywords:
            return len(action.keywords & content_words(item.title))
        return 1

    score = fit(chosen)
    if score == 0:
        return ["the item does not match the one the user described"]
    rivals = [i for k, i in items.items() if k != item_id and i.kind == kind and fit(i) >= score]
    if action.limit == 1 and rivals:
        return ["more than one item matches the description"]
    return []


# Earlier name, kept for callers.
UserIntent = AuthorizedIntent
