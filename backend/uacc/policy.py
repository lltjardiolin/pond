"""Orchestrator policy: effect classes, the agent-message classifier and the hard rules (design 6.1).

Pure functions, regex only, no I/O. When unsure, a message is classified as external: that only
costs the owner one approval card.
"""
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from . import instance


class Effect(StrEnum):
    READ = "read"
    INTERNAL = "internal"
    EXTERNAL = "external"
    SPEND = "spend"
    DESTRUCTIVE = "destructive"
    CONNECT = "connect"


_OWNER_NAME_RE = re.escape(instance.owner().lower())  # "hear back from <owner>": internal

NEEDS_CARD: frozenset[Effect] = frozenset({Effect.EXTERNAL, Effect.SPEND, Effect.DESTRUCTIVE, Effect.CONNECT})

# The company's own names: never an outside person and never an outside object of an action. The registry adds every
# integration and profile display name (Registry.known_names); the instance settings add the owner's name and the
# company's own names (instance.internal_names: ventures, brands, team members).
COMPANY_NAMES: frozenset[str] = frozenset({
    "Mission Control", "Command Center", instance.owner(), *instance.get().internal_names,
})
# "Pond" (the app's name) is deliberately not listed: a known word makes every capitalised run that
# contains it internal, so "Email Sarah Pond" or "Lily Pond Resort" would stop counting as an outside name.


# Appended to every internal message the orchestrator sends an agent (emails and replies are always drafts first).
# The classifier and the worker strip exactly this suffix before they classify or check the hard rules (an owner's
# private terms may include the owner's name).
TASK_FOOTER = (f"\n\n(From {instance.owner()}'s orchestrator in the command center. Do not send any email or message to "
               "anyone outside the company; if one is needed, write it as a draft and return it here. Reply here with "
               "your result.)")
# Appended to an approved card instead: the card is outside work the owner tapped, so it must not forbid what was
# approved.
CARD_FOOTER = f"\n\n(From {instance.owner()}'s orchestrator in the command center. Reply here with your result.)"
# The tracker's automatic status check wraps the original goal in exactly these two strings (worker.tracker_sweep).
NUDGE_PREFIX = 'Status check on this earlier instruction from the command center: "'
NUDGE_SUFFIX = '". Answer with done, in progress, or blocked and why.'
# Put before an approved card that sends a lead email or follow-up with its exact draft (proposal_routes).
DRAFT_APPROVAL_PREFIX = (f"{instance.owner_title()} approved sending exactly the draft below, unchanged, to the "
                         "recipient named in it. ")


def nudge_message(goal: str) -> str:
    return f"{NUDGE_PREFIX}{goal}{NUDGE_SUFFIX}"


def _unwrap(text: str) -> str:
    """The instruction inside the app's own fixed wrappers: the task footer and the tracker's status check."""
    while True:
        inner = text.removesuffix(TASK_FOOTER).removesuffix(CARD_FOOTER)
        if inner.startswith(NUDGE_PREFIX) and inner.endswith(NUDGE_SUFFIX) \
                and len(inner) >= len(NUDGE_PREFIX) + len(NUDGE_SUFFIX):
            inner = inner[len(NUDGE_PREFIX):len(inner) - len(NUDGE_SUFFIX)]
        if inner == text:
            return text
        text = inner


def hard_rule_text(text: str) -> str:
    """What the worker checks against the hard rules: the sent text without the app's own fixed strings."""
    return _unwrap(text.removeprefix(DRAFT_APPROVAL_PREFIX))


@dataclass(frozen=True)
class Classification:
    effect: Effect
    reasons: list[str]


# --- outside actions -------------------------------------------------------------------------------

# Each brief action word maps to a pattern that also accepts its inflections (s/es/ed/ing, doubled
# consonants) and natural word order: qualifiers like "to", "with" or "a meeting" only narrow, so the
# bare stem matches. False positives only cost an approval card.
_ACTION_STEMS: dict[str, str] = {
    "send to": r"(?:send(?:s|ing)?|sent)",
    "post": r"post(?:s|ed|ing)?",
    "publish": r"publish(?:es|ed|ing)?",
    "tweet": r"tweet(?:s|ed|ing)?",
    "phone": r"(?:phone(?:s|d)?|phoning)",
    "buy": r"(?:buy(?:s|ing)?|bought)",
    "purchase": r"purchas(?:e|es|ed|ing)",
    "pay": r"(?:pay(?:s|ing)?|paid)",
    "transfer": r"transfer(?:s|red|ring|ed|ing)?",
    "book": r"book(?:s|ed|ing)?",
    "schedule a meeting": r"schedul(?:e|es|ed|ing)",
    "invite": r"invit(?:e|es|ed|ing)",
    "delete": r"delet(?:e|es|ed|ing)",
    "remove": r"remov(?:e|es|ed|ing)",
    "cancel": r"cancel(?:s|led|ling|ed|ing)?",
    "unsubscribe": r"unsubscrib(?:e|es|ed|ing)",
    "share with": r"(?:share|shares|shared|sharing)",
    "submit": r"submit(?:s|ted|ting)?",
    "apply": r"(?:apply|applies|applied|applying)",
    "wire": r"wir(?:e|es|ed|ing)",
    "remit": r"remit(?:s|ted|ting|tance)?",
    "order": r"order(?:s|ed|ing)?",
    "sign up": r"sign(?:s|ed|ing)?[\s-]?ups?",
    "register": r"register(?:s|ed|ing)?",
    "subscribe": r"subscrib(?:e|es|ed|ing)",
    "renew": r"renew(?:s|ed|ing|al)?",
    "announce": r"announc(?:e|es|ed|ing)",
    "broadcast": r"broadcast(?:s|ed|ing)?",
    "upload": r"upload(?:s|ed|ing)?",
    "outreach": r"outreach",
    "rsvp": r"rsvp(?:s|ed|'d)?",
    "settle": r"settl(?:e|es|ed|ing)",
    "refund": r"refund(?:s|ed|ing)?",
    "charge": r"charg(?:e|es|ed|ing)",
}

# Contexts where a bare stem is not the action (a noun or an idiom).
_NOT_ACTION: dict[str, re.Pattern] = {
    "order": re.compile(r"\b(?:in|by|of|same|reverse|chronological|alphabetical|date|priority|this|that)\s+order\b"
                        r"|\border\s+(?:of|by)\b", re.IGNORECASE),
    "charge": re.compile(r"\b(?:in|of)\s+charge\b", re.IGNORECASE),
    # "a LinkedIn post", "three posts": the noun (a later "and post it" is still the verb)
    "post": re.compile(r"\b(?:a|an|the|this|that|these|those|my|our|your|their|each|every|one|two|three|four|five"
                       r"|six|seven|eight|nine|ten|\d+)(?:\s+[A-Za-z]+)?\s+posts?\b", re.IGNORECASE),
}

# Person-directed verbs (design 6.1: the app, not the model, decides; when unsure, external). They are matched on
# normalised text (_normalise: lower case, punctuation, dashes, brackets, quotes and @/# are spaces) and make the
# message EXTERNAL unless the verb is used as a noun ("the reply from Mark", "a message draft") or its object is
# only the owner ("Tell me what changed"). No capital-letter tests: a name is any word.
_W = r"[\w']+"
_O = rf"(?P<obj>{_W})"  # the verb's object: the first word after it (and after its preposition)
_PERSON_SPECS: list[tuple[str, str]] = [
    ("tell", rf"(?P<v>tell|tells|telling|told)(?: {_O})?"),
    ("notify", rf"(?P<v>notify|notifies|notified|notifying)(?: {_O})?"),
    ("inform", rf"(?P<v>inform|informs|informed|informing)(?: {_O})?"),
    ("text", rf"(?P<v>text|texts|texted|texting|itext|itexts|itexted)(?: {_O})?"),
    ("sms", rf"(?P<v>sms|smses|smsed|smsing)(?: {_O})?"),
    ("ping", rf"(?P<v>ping|pings|pinged|pinging)(?: {_O})?"),
    ("message", rf"(?P<v>message|messages|messaged|messaging|imessage)(?: {_O})?"),
    ("respond to", rf"(?P<v>respond|responds|responded|responding)(?: back)?(?: to)?(?: {_O})?"),
    ("reply to", rf"(?P<v>reply|replies|replied|replying)(?: back)?(?: to)?(?: {_O})?"),
    ("answer", rf"(?P<v>answer|answers|answered|answering)(?: {_O})?"),
    ("ask", rf"(?P<v>ask|asks|asked|asking) "
            rf"(?P<obj>(?!(?:for|to|if|whether|about|what|when|how|why|where|which|who|around|in|on)\b){_W})"
            rf"(?: {_W}){{0,8}}? (?:for|to|if|whether|about|what|when)\b"),
    ("write to", rf"(?P<v>write|writes|wrote|writing|written)(?: back)? to(?: {_O})?"),
    ("write to", rf"(?P<v>write|writes|wrote|writing|written) back\b(?: {_O})?"),
    ("write to", rf"(?P<v>write|writes|wrote|writing|written) {_O}(?: {_W})? (?:that|back)\b"),
    ("get back to", rf"(?P<v>get|gets|got|getting) back to(?: {_O})?"),
    ("reach", rf"(?P<v>reach|reaches|reached|reaching)(?: out)?(?: to)?(?: {_O})?"),
    ("introduce", rf"(?P<v>introduce|introduces|introduced|introducing)(?: {_O})?"),
    ("confirm with", rf"(?P<v>confirm|confirms|confirmed|confirming) with(?: {_O})?"),
    ("confirm with", rf"(?P<v>confirm|confirms|confirmed|confirming) (?P<obj>(?!with\b){_W})(?: {_W}){{0,6}}? with\b"),
    ("update on", rf"(?P<v>update|updates|updated|updating|iupdate) (?P<obj>me|us|myself|ourselves)\b"),
    ("update on", rf"(?P<v>update|updates|updated|updating|iupdate) {_O}(?: {_W}){{0,3}}? on\b"),
    ("remind", rf"(?P<v>remind|reminds|reminded|reminding|iremind)(?: {_O})?"),
    ("brief", rf"(?P<v>brief|briefs|briefed|briefing)(?: {_O})?"),
    ("alert", rf"(?P<v>alert|alerts|alerted|alerting)(?: {_O})?"),
    ("advise", rf"(?P<v>advise|advises|advised|advising) {_O}(?: {_W}){{0,3}}? (?:to|on|that)\b"),
    ("cc", rf"(?P<v>cc|ccs|cc'd|cced|ccing)(?: {_O})?"),
    ("loop in", rf"(?P<v>loop|loops|looped|looping) in(?: {_O})?"),
    ("loop in", rf"(?P<v>loop|loops|looped|looping) {_O}(?: {_W}){{0,2}}? in\b"),
    ("check with", rf"(?P<v>check|checks|checked|checking) with(?: {_O})?"),
    ("coordinate with", rf"(?P<v>coordinate|coordinates|coordinated|coordinating) with(?: {_O})?"),
    ("escalate", rf"(?P<v>escalate|escalates|escalated|escalating)(?: to)?(?: {_O})?"),
    ("relay", rf"(?P<v>relay|relays|relayed|relaying)(?: to)?(?: {_O})?"),
    ("forward", rf"(?P<v>forward|forwards|forwarded|forwarding)(?: to)?(?: {_O})?"),
    ("chase", rf"(?P<v>chase|chases|chased|chasing)(?: {_O})?"),
    ("nudge", rf"(?P<v>nudge|nudges|nudged|nudging)(?: {_O})?"),
    ("follow up with", rf"(?P<v>(?:follow|follows|followed|following|ifollow) up|followup|followups)(?: with| on)?"
                       rf"(?: {_O})?"),
    ("touch base", rf"(?P<v>touch|touches|touched|touching) base(?: with)?(?: {_O})?"),
    ("resend", rf"(?P<v>resend|resends|resent|resending)(?: {_O})?"),
    ("contact", rf"(?P<v>contact|contacts|contacted|contacting)(?: {_O})?"),
    ("call", rf"(?P<v>call|calls|called|calling)(?: {_O})?"),
    ("email", rf"(?P<v>email|emails|emailed|emailing|e mail|e mails|e mailed|e mailing|iemail)(?: {_O})?"),
    ("dm", rf"(?P<v>dm|dms|dmed|dm'd|dming)(?: {_O})?"),
    ("whatsapp", rf"(?P<v>whatsapp|whatsapps|whatsapped|whatsapping)(?: {_O})?"),
    ("viber", rf"(?P<v>viber|vibers|vibered|vibering)(?: {_O})?"),
    ("telegram", rf"(?P<v>telegram|telegrams|telegrammed|telegramming)(?: {_O})?"),
    # Round 5: more ways to reach a person, so they also count in the middle of a sentence ("..., and ring Mark").
    ("ring", rf"(?P<v>ring|rings|rang|ringing) (?P<obj>(?!(?:buffer|buffers|fence|road|light|size|binder|bell)\b){_W})"),
    ("dial", rf"(?P<v>dial|dials|dialed|dialled|dialing|dialling)(?: {_O})?"),
    ("talk to", rf"(?P<v>chat|chats|chatted|chatting|talk|talks|talked|talking|speak|speaks|spoke|speaking|sync|syncs"
                rf"|synced|syncing|liaise|liaises|liaised|liaising|meet|meets|met|meeting|negotiate|negotiates"
                rf"|negotiated|negotiating|consult|consults|consulted|consulting|align|aligns|aligned|aligning)"
                rf"(?: up)? (?:to|with)(?: {_O})?"),
    ("check in with", rf"(?P<v>check|checks|checked|checking) in with(?: {_O})?"),
    ("hit up", rf"(?P<v>hit|hits|hitting)(?: {_W})? up\b(?: {_O})?"),
    ("circle back", rf"(?P<v>circle|circles|circled|circling) back(?: to| with)?(?: {_O})?"),
    ("revert to", rf"(?P<v>revert|reverts|reverted|reverting) (?:back )?to(?: {_O})?"),
    ("pass on", rf"(?P<v>pass|passes|passed|passing)(?: {_W}){{0,2}}? (?:on|along) to(?: {_O})?"),
    ("hand to", rf"(?P<v>hand|hands|handed|handing)(?: {_W}){{0,2}}? (?:over )?to(?: {_O})?"),
    ("fill in", rf"(?P<v>fill|fills|filled|filling) {_O} in\b"),
    ("bring up to speed", rf"(?P<v>bring|brings|brought|bringing) {_O}(?: {_W}){{0,2}}? (?:up to speed|in on|into the loop)"),
    ("raise with", rf"(?P<v>raise|raises|raised|raising)(?: {_W}){{0,3}}? with(?: {_O})?"),
    ("run by", rf"(?P<v>run|runs|ran|running) (?:it|this|that|these|those|them|the {_W}) (?:by|past)(?: {_O})?"),
    ("keep posted", rf"(?P<v>keep|keeps|kept|keeping) {_O}(?: {_W}){{0,2}}? (?:posted|in the loop|informed|updated"
                    rf"|in the know|in copy)"),
    ("thank", rf"(?P<v>thank|thanked|thanking) (?P<obj>(?!(?:you|u)\b){_W})"),
    ("pitch", rf"(?P<v>pitch|pitches|pitched|pitching) (?P<obj>(?!(?:deck|decks)\b){_W})"),
    ("give a call", rf"(?P<v>give|gives|gave|giving) {_O}(?: {_W}){{0,2}}? (?:call|ring|text|buzz|shout|heads up"
                    rf"|update|line|note|message|email|answer|reply|ping|response|holler)\b"),
    ("shoot a message", rf"(?P<v>shoot|shoots|shot|shooting)(?: {_W}){{0,3}}? (?:message|email|note|text|line|dm|reply)"),
    ("leave a message", rf"(?P<v>leave|leaves|left|leaving)(?: {_W}){{0,3}}? (?:message|voicemail|vm)\b"),
    ("hear from", rf"(?P<v>hear|hears|heard|hearing) (?:back )?from (?:us|me|you|{_OWNER_NAME_RE}|the team|our team)\b"),
    ("set up a call", rf"(?P<v>set up|sets up|setting up|arrange|arranges|arranged|arranging|organi[sz]e|plan|book"
                      rf"|line up|get|schedule|fix|hop on|jump on|get on|have) (?:(?:me|us) )?(?:(?:a|an|the|our) )?"
                      rf"(?:quick |short |brief )?(?:call|meeting|chat|zoom|appointment|catch up|intro|introduction"
                      rf"|demo|session|word) with(?: {_O})?"),
    ("taglish person", rf"(?P<v>[\w']+)(?: (?:mo|ka|niyo|nyo|po|na))? (?:kay|kina|si|sina) {_O}"),
    ("taglish person", rf"(?P<v>ipaalam|kausapin|balitaan|sabihan|pakisabihan|magsabi|ipadala|sagutin|pakisagot"
                       rf"|pakitext|pakiemail|pakitawagan|pakiinform|pakibalita|pakiupdate|ipagbigay)\b"),
    # Taglish ("i-text" normalises to "i text"; the "i" prefix is folded in by _fold_taglish)
    ("pakisabi", rf"(?P<v>pakisabi|pakisabihan)(?: {_O})?"),
    ("sabihin", rf"(?P<v>sabihin|sabihan) (?:kay|kina|sa)(?: {_O})?"),
    ("mag-reply", rf"(?P<v>mag reply|nag reply|magreply)(?: {_O})?"),
    ("mag-text", rf"(?P<v>mag text|nag text|magtext)(?: {_O})?"),
    ("tawagan", rf"(?P<v>tawagan|tinawagan)(?: {_O})?"),
    ("i-update", rf"(?P<v>iupdate)(?: {_O})?"),
    ("padalhan", rf"(?P<v>padalhan|pinadalhan)(?: {_O})?"),
]
_PERSON_PATTERNS = [(label, re.compile(rf"(?<![\w']){pattern}")) for label, pattern in _PERSON_SPECS]
_LET_KNOW = re.compile(r"(?<![\w'])(?P<v>let|lets|letting) (?P<obj>[\w']+)")
_PERSON_WORDS = list(dict.fromkeys(["let know"] + [label for label, _ in _PERSON_SPECS]))

# (a) noun use: a determiner or a number right before the verb, or one of these right after it.
_NOUN_BEFORE = frozenset("a an the my your our his her their this that these those its any no each every one first "
                         "last next".split())
_NOUN_AFTER = re.compile(r" (?:from|of|draft|drafts|template|templates|thread|threads)\b")
_NO_OBJECT_REPLY = frozenset({"here", "with"})  # "Reply here", "Answer with done": back to us, no outside object
_REPLY_VERBS = frozenset({"reply to", "answer", "respond to", "mag-reply"})
_OWNER_OBJECTS = frozenset({"me", "us", "myself", "ourselves"})
# (b) the owner as the whole object: the pronoun ends the text or is followed by one of these ...
_OWNER_CONTINUATION = re.compile(
    r" (?:what|when|where|why|how|if|whether|which|who|know|here|about|by|before|after|once|asap|as soon as|in"
    r"|with (?:a|the|your)|the (?:status|update|summary|plan|risks|numbers|results?))\b")
# ... and nothing later in the text adds a recipient ("Let me know, then the vendor", "..., Mark too").
_DETS = "a|an|the|my|your|our|his|her|their|this|that|these|those|its|any|each|every|all"
_MORE_RECIPIENTS = re.compile(
    rf"\b(?:and|or|plus|then|also|cc) (?:(?:also|then) )?(?:(?:{_DETS}) [\w']+|him|her|them|everyone|everybody"
    r"|someone|somebody|anyone|people)\b"
    r"|\b(?:then|also|cc) [\w']+"
    r"|\b(?:as well as|along with|together with)\b"
    r"|\b[\w']+ (?:too|as well)\b"
    # a bare last word joined on: "Let me know by Friday and mark"
    r"|\b(?:and|or|plus) (?!(?:why|what|how|when|where|which|who|whether|if|so|more|then|now|later|soon|today"
    r"|tomorrow|done|blocked|stuck|failed|not|no|yes|it|this|that|everything|anything)\b)[\w']+$"
    # a third party as the subject of the condition: "Tell me once Mark confirms"
    rf"|\b(?:once|when|after|before|if|whether|until|as soon as) (?!(?:{_DETS}|i|we|you|they|he|she|it|there|done"
    r"|ready|finished|complete|completed|blocked|possible|needed|anything|something|everything|nothing)\b)"
    r"[\w']+ [\w']+(?:s|ed)\b")
# "let us make sure we know": that "know" belongs to its own clause, not to "let ... know".
_SUBJECTS = frozenset("i we you they he she it".split())

# The old guards, still cards: secrets, schedules and destructive work never go out without the owner's tap.
_GUARDS: dict[str, tuple[str, str]] = {
    "password": ("credentials", r"pass(?:words?|codes?|phrases?)"),
    "api key": ("credentials", r"api[\s_-]?keys?"),
    "token": ("credentials", r"tokens?"),
    "secret": ("credentials", r"secrets?"),
    "credential": ("credentials", r"credentials?"),
    "private key": ("credentials", r"private[\s_-]?keys?"),
    "2fa code": ("credentials", r"(?:2fa|mfa|otp|one[\s-]time(?:\s+pass)?)(?:\s+codes?)?"),
    "cron": ("schedule", r"cron(?:tabs?|jobs?|s)?(?:\s+jobs?)?"),
    "schedule a job": ("schedule", r"schedul(?:e|es|ed|ing)\s+(?:a\s+|the\s+)?(?:jobs?|tasks?|runs?)"),
    "wipe": ("destructive", r"wip(?:e|es|ed|ing)"),
    "purge": ("destructive", r"purg(?:e|es|ed|ing)"),
    "drop": ("destructive", r"drop(?:s|ped|ping)?"),
    "erase": ("destructive", r"eras(?:e|es|ed|ing)"),
    "truncate": ("destructive", r"truncat(?:e|es|ed|ing)"),
    "rm -rf": ("destructive", r"rm\s+-[a-z]*r[a-z]*f?"),
    "disable": ("destructive", r"disabl(?:e|es|ed|ing)"),
    "reset": ("destructive", r"reset(?:s|ting)?"),
    "revoke": ("destructive", r"revok(?:e|es|ed|ing)"),
    "deactivate": ("destructive", r"deactivat(?:e|es|ed|ing)"),
}
_GUARD_REASONS = {"credentials": "touches credentials or secrets", "schedule": "sets up a schedule",
                  "destructive": "deletes, disables or resets something"}

_ACTION_WORDS = [  # bare stems, matched on the text as written; person-directed verbs are in _PERSON_SPECS
    "send to", "post", "publish", "tweet", "phone", "buy", "purchase", "pay", "transfer", "book",
    "schedule a meeting", "invite", "delete", "remove", "cancel", "unsubscribe", "share with", "submit", "apply",
    "wire", "remit", "order", "sign up", "register", "subscribe", "renew", "announce", "broadcast", "upload",
    "outreach", "rsvp", "settle", "refund", "charge",
]


def _action_pattern(word: str) -> re.Pattern:
    return re.compile(rf"(?<![\w-]){_ACTION_STEMS[word]}\b", re.IGNORECASE)


_ACTION_PATTERNS = [(word, _action_pattern(word)) for word in _ACTION_WORDS]
_GUARD_PATTERNS = [(word, kind, re.compile(rf"(?<![\w-]){pattern}(?![\w])", re.IGNORECASE))
                   for word, (kind, pattern) in _GUARDS.items()]


def _normalise(text: str) -> str:
    """Letters, digits and in-word apostrophes only, single spaces, lower case, "let's"/"lets" read as "let us"."""
    out = []
    for i, ch in enumerate(text):
        if ch.isalnum():
            out.append(ch)
        elif ch in "'’" and 0 < i < len(text) - 1 and text[i - 1].isalpha() and text[i + 1].isalpha():
            out.append("'")
        else:
            out.append(" ")
    cleaned = " ".join("".join(out).lower().split())
    cleaned = re.sub(r"\blet'?s\b", "let us", cleaned)
    # Taglish "i-text", "i-message", "i-email", "i-follow up", "i-remind", "i-update" (normalised "i text" ...)
    return re.sub(r"\bi (text|message|email|follow|remind|update)\b", r"i\1", cleaned)


def _noun_use(text: str, m: re.Match) -> bool:
    before = text[:m.start()].split()[-2:]
    if before and (before[-1] in _NOUN_BEFORE or before[-1].isdigit() or before[-1] in ("followup", "reply", "draft")
                   or before == ["follow", "up"]):
        return True  # "a text", "the reply", "a follow-up email", "the draft message"
    return bool(_NOUN_AFTER.match(text, m.end("v")))


def _owner_only(text: str, end: int) -> bool:
    return (end == len(text) or bool(_OWNER_CONTINUATION.match(text, end))) and not _MORE_RECIPIENTS.search(text, end)


def _person_hit(label: str, m: re.Match, text: str) -> bool:
    """A person-directed verb counts unless it is a noun use or its object is only the owner."""
    if _noun_use(text, m):
        return False
    obj = m.groupdict().get("obj")
    if label == "keep posted" and _DOC_NOUN.search(m.group()):
        return False  # "Keep the tracker updated"
    if label == "give a call" and obj in _OWNER_OBJECTS:
        return bool(_MORE_RECIPIENTS.search(text, m.end("obj")))  # "Give me an update"
    if obj in _OWNER_OBJECTS:
        return not _owner_only(text, m.end("obj"))
    if obj in _NO_OBJECT_REPLY and label in _REPLY_VERBS:
        return bool(_MORE_RECIPIENTS.search(text, m.end("obj")))
    return True


def _let_know_hit(text: str) -> bool:
    """"let <object …> know" with up to 8 words between "let" and "know", skipping a "know" that has its own subject."""
    for m in _LET_KNOW.finditer(text):
        words = text[m.start("obj"):].split()
        for i in range(1, min(len(words), 10)):
            own_subject = words[i - 1] in _SUBJECTS and (i < 2 or words[i - 2] not in ("and", "or"))
            if words[i] == "know" and not own_subject:  # "Let Mark and I know" is still the object
                if words[0] in _OWNER_OBJECTS and i == 1:  # "let me know": the owner, unless more recipients follow
                    if _MORE_RECIPIENTS.search(text, m.end("obj")):
                        return True
                    break
                return True
    return False


_NEGATION = frozenset({"not", "don't", "dont", "never", "without", "no", "nor"})
_OWNER_SEND = re.compile(r"(?:back )?(?:me|us|myself|ourselves)\b|(?:(?!to\b)[\w']+ ){0,4}?(?:back )?to (?:me|us)\b"
                         r"|(?:(?!to\b)[\w']+ ){0,4}?for (?:my |our )?review\b")


def _excused_send(text: str, m: re.Match) -> bool:
    """A "send" that only goes to the owner ("send me the draft", "send it to me for review") or is forbidden
    ("do not send it", "without sending")."""
    if any(w in _NEGATION for w in _normalise(text[:m.start()]).split()[-3:]):
        return True
    after = _normalise(text[m.end():])
    owner = _OWNER_SEND.match(after)
    return bool(owner) and not _MORE_RECIPIENTS.search(after, owner.end())


# Right after the owner's pronoun, these join a second recipient ("Email me and Mark the quote"): _MORE_RECIPIENTS
# only sees "and <determiner> <word>" or a bare last word, so the draft gate also checks the word right after.
_JOINS_RECIPIENT = re.compile(r" (?:and|or|plus|nor|then|also|cc|as well as|along with|together with)\b")


def _owner_sole_recipient(norm: str, end: int) -> bool:
    return not _MORE_RECIPIENTS.search(norm, end) and not _JOINS_RECIPIENT.match(norm, end)


_KEEP_OWNER_POSTED = re.compile(r"\b(?:keep|keeps|kept|keeping) (?:me|us|myself|ourselves)(?: [\w']+){0,2} posted\b",
                                re.IGNORECASE)


def _actions(text: str, owner_ok: bool = False) -> list[str]:
    """Outside-action labels in `text`. With `owner_ok` (the draft gate), a person verb whose object is the owner
    (me, us ...) does not count when the owner is its ONLY recipient (fix round 2): "Brief me on the numbers" needs
    no draft, "Email me and the client the quote" does."""
    found = []
    for word, pattern in _ACTION_PATTERNS:  # bare stems on the text as written
        for m in pattern.finditer(text):
            not_action = _NOT_ACTION.get(word)
            if not_action and any(n.start() <= m.start() < n.end() or m.start() <= n.start() < m.end()
                                  for n in not_action.finditer(text)):
                continue
            if word == "send to" and _excused_send(text, m):
                continue
            if owner_ok and word == "post" and any(k.start() <= m.start() < k.end()
                                                   and not _MORE_RECIPIENTS.search(_normalise(text[k.end():]))
                                                   and not re.search(r"\b(?:and|or|plus)\b", k.group(), re.I)
                                                   for k in _KEEP_OWNER_POSTED.finditer(text)):
                continue  # "Keep me posted": the owner's update, not a post
            found.append(word)
            break
    norm = _normalise(_EMAIL.sub(" ", _URL.sub(" ", text)))  # a link's path or an address is not a sentence
    if _let_know_hit(norm):
        found.append("let know")
    for label, pattern in _PERSON_PATTERNS:
        if label not in found and any(_person_hit(label, m, norm)
                                      and not (owner_ok and m.groupdict().get("obj") in _OWNER_OBJECTS
                                               and _owner_sole_recipient(norm, m.end("obj")))
                                      for m in pattern.finditer(norm)):
            found.append(label)
    return found


def _guards(text: str) -> list[tuple[str, str]]:
    return [(word, kind) for word, kind, pattern in _GUARD_PATTERNS if pattern.search(text)]


def outside_actions(text: str) -> list[str]:
    """Action words in `text` that ask an agent to act outside the company, or to touch credentials, schedules or
    destructive work, in list order. Only the owner's own pronouns (me, us) are exempt objects: a name, even an
    agent's or the company's, can front an outside recipient ("Tell the owner's client", "Notify the owner and the vendor")."""
    text = _unwrap(text)
    actions = _actions(text)
    return actions + [word for word, _ in _guards(text) if word not in actions]


# --- outside details -------------------------------------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_URL = re.compile(
    r"\bhttps?://\S+|\bwww\.\S+"
    r"|(?<![@\w.-])(?:[A-Za-z0-9-]+\.)+"
    r"(?:com|net|org|io|co|ph|ai|app|dev|biz|info|gov|edu|ly|me|xyz|site|online|link|uk|sg|us|tv|gg|cc|au)"
    r"\b(?![@\w-])",
    re.IGNORECASE,
)
_PHONE = re.compile(r"(?<![\w.,])\+?\d(?:[\s-]?\d){8,14}(?![\w,])")
_MONEY = re.compile(
    r"[₱$€£¥]\s?\d[\d,]*(?:\.\d+)?"
    r"|\b(?:PHP|USD|EUR|GBP|SGD|JPY|AUD)\s?\d[\d,]*(?:\.\d+)?"
    r"|\b\d[\d,]*(?:\.\d+)?\s?(?:pesos?|dollars?|PHP|USD|EUR)\b",
    re.IGNORECASE,
)
_HANDLE = re.compile(r"(?<![\w.@])@[A-Za-z0-9_]{2,}")
_CAP_RUN = re.compile(r"\b[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)+\b")


def _known_words(known_names: set[str]) -> set[str]:
    words = {n.lower() for n in known_names}
    for name in known_names:
        words.update(part.lower() for part in name.split())
    return words


def _has_person_name(text: str, known_names: set[str]) -> bool:
    known = _known_words(known_names)
    for match in _CAP_RUN.finditer(text):
        words = match.group().split()
        if match.group().lower() not in known and not any(w.lower() in known for w in words):
            return True
    return False


def outside_details(text: str, known_names: set[str]) -> list[str]:
    """Kinds of outside-world details in `text`: email, url, phone, money, handle, person_name."""
    kinds = []
    if _EMAIL.search(text):
        kinds.append("email")
    if _URL.search(_EMAIL.sub(" ", text)):
        kinds.append("url")
    if _PHONE.search(text):
        kinds.append("phone")
    if _MONEY.search(text):
        kinds.append("money")
    if _HANDLE.search(text):
        kinds.append("handle")
    if _has_person_name(text, known_names):
        kinds.append("person_name")
    return kinds


# --- inside work allowlist (owner decision: free only if clearly inside work, fail closed) ---------------------

_ABBREV = re.compile(r"\b(?:mr|mrs|ms|dr|atty|engr|sr|jr|st|sta|sto|gen|gov|hon|prof|vs|etc|no|approx|incl|e\.g|i\.e)\.",
                     re.IGNORECASE)
# Clause ends: sentence ends, newlines, ";", ": ", and the joined steps ", then", " then ", " and then ", " and also ",
# plus list markers in the running text ("... 2) ...", "... Step 2: ...").
_HARD_SPLIT = re.compile(r"(?<=[.!?:])\s+|[\r\n]+|;|,\s*then\b|\s+and\s+(?:then|also)\b|\s+then\b"
                         r"|\s(?=\d{1,2}[.)]\s)|\s(?=step\s+\d+\s*:)", re.IGNORECASE)
# Softer joins inside one clause: each joined part must be inside work too, or not start with a verb.
_SOFT_SPLIT = re.compile(r"\s*,\s*|\s+(?:and|or|but|plus|&)\s+|\s+[—–-]{1,2}\s+|[—–]|\s*->\s*",
                         re.IGNORECASE)
_LEAD = re.compile(
    r"^(?:please|pls|plz|kindly|ok|okay|also|and|so|now|first|firstly|next|then|finally|lastly|second|secondly"
    r"|third|thirdly|step \d+|\d+|(?:hi|hello|hey) [\w']+|can you|could you|would you|will you|can we|could we"
    r"|i need you to|i want you to|i'd like you to|go ahead and|just|thanks|thank you|ty|let us(?= (?:make sure|check"
    r"|see|review|look|find|figure|list|summari[sz]e|compare|think|plan|prepare|draft)\b))(?: |$)")
_TRAIL = re.compile(r"(?: (?:please|pls|plz|thanks|thank you|ty|asap))+$")

_INSIDE_VERB = re.compile(
    r"^(?:summari[sz]e|list|check|review|read|look (?:at|into|over|up|through)|find|search|research|analy[sz]e|compare"
    r"|calculate|compute|estimate|count|measure|prepare|outline|plan|propose|suggest|recommend|brainstorm|think"
    r"|assess|evaluate|verify|double check|track|monitor|note|record|log|collect|gather|compile|organi[sz]e|sort"
    r"|rank|prioriti[sz]e|score|tag|label|investigate|identify|figure out|work out|go through|go over|dig into"
    r"|extract|make sure (?:we|i|you)|ensure (?:we|i|you)|see (?:what|whether|if|how|which|who|when|where|why))\b")
_DOC_NOUNS = (r"plans?|sheets?|spreadsheets?|docs?|documents?|decks?|slides?|lists?|trackers?|notes?|drafts?|files?"
              r"|reports?|dashboards?|tables?|outlines?|summary|summaries|briefs?|proposals?|budgets?|forecasts?"
              r"|timelines?|schedules?|checklists?|playbooks?|templates?|memory|wiki|pages?|readme")
_DOC_NOUN = re.compile(rf"\b(?:{_DOC_NOUNS})\b")
# Parts of our own documents an update or fix may name ("Fix the typos", "Update the numbers in the sheet").
_DOC_PARTS = (r"typos?|errors?|mistakes?|formatting|numbers|figures|totals|wording|layout|links|formulas?|dates|headings"
              r"|spelling|grammar|sections?|columns?|rows?|charts?|captions?|titles?|intro|conclusion")
_PREPS = r"on|with|to|for|about|that|and|or|by|from|at|in|into|of|re|regarding"
_DOC_VERB = re.compile(
    rf"^(?:update|fix|edit|clean up|tidy(?: up)?|finish|finali[sz]e|complete|revise|proofread|polish|format|refresh"
    rf"|rewrite|redo|continue(?: with| on)?|keep working on|carry on with|go ahead with|proceed with|work on) "
    rf"(?:the|our|my|this|that|these|those) (?:(?!(?:{_PREPS})\b)[\w']+ ){{0,3}}?(?:{_DOC_NOUNS}|{_DOC_PARTS})\b")
_MAKE = re.compile(
    r"^(?:make|create|build|start|write(?: up)?) (?:(?:a|an|the|my|our|some|\d+) )?(?:[\w']+ ){0,2}?"
    r"(?:list|lists|summary|plan|table|outline|note|notes|doc|document|draft|brief|report|memo|recap|checklist"
    r"|spreadsheet|sheet|deck|timeline|tracker)\b|^write up\b")
_DRAFT = re.compile(r"^(?:draft|(?:prepare|write) (?:(?:a|an|the|my|our) )?drafts?)\b")
_OWNER_DIRECTED = re.compile(
    r"^(?:(?:tell|remind|update|brief|ping|notify|inform|alert|answer|show|give|send|get) (?:me|us|myself|ourselves)"
    r"|(?:get back|write|write back|reply|respond|report back|report) to (?:me|us)|let (?:me|us) know"
    r"|send (?:(?!to\b)[\w']+ ){1,3}?(?:back )?to (?:me|us))\b")
_QUESTION_WH = re.compile(r"^(?!why not|how about|what about|what if)(?:what|what's|when|where|why|how|who|who's|whom"
                          r"|which|whose)\b")  # "Why not ...", "How about ..." are suggestions, not questions
_QUESTION_AUX = re.compile(r"^(?:is|are|was|were|do|does|did|has|have|had|any|isn't|aren't|wasn't|didn't|doesn't|hasn't"
                           r"|haven't)\b")
_APP_FORMS = re.compile(r"^(?:answer with done in progress or blocked and why|(?:reply|answer|respond) here)$")
_REPLY_WITH = re.compile(r"^(?:reply|answer|respond)(?: here)? with (?P<rest>.+)$")
_REPLY_WITH_DENY = re.compile(
    r"\b(?:to|cc|bcc|then|also|via|thread|threads|group|groups|chat|channel|viber|whatsapp|messenger|inbox|email"
    r"|telegram|slack|sms)\b|\b(?:in|on|at|into) (?:the|their|his|her|its|a|an|that|this|our|my)\b")
_PROHIBITION = re.compile(
    r"^(?:do not|don't|dont|never|no need to) (?:(?:yet|ever|just) )?(?:send|post|publish|submit|share|email|text"
    r"|message|forward|reply|respond|contact|call|pay|book|buy|reach out|tell|notify|deliver|dispatch|ship|push"
    r"|upload|delete|answer|sms)\b")
_SUBORDINATE = re.compile(r"^(?:if|once|when|whenever|after|before|as soon as|until|while)\b")
_NOUN_START = frozenset(
    "the our my this that these those a an all any some each every today's yesterday's tomorrow's last next status "
    "summary recap overview progress eta numbers totals figures notes latest news results risks blockers highlights "
    "quick weekly daily monthly quarterly yearly internal final full short new current pending overdue key top main "
    "second third fourth fifth open closed".split())
# Words that make a phrase a sentence (a verb or an auxiliary): never in a pure noun phrase.
_VERBISH = frozenset(
    "is are was were be been being am isn't aren't wasn't weren't should would could will shall can must may might "
    "need needs needed want wants wanted has have had do does did don't doesn't didn't goes go went gone say says "
    "said hear hears heard get gets got make makes made let lets go goes put puts take takes keep keeps tell tells "
    "told know knows ought".split())
_COMM_NOUNS = frozenset("text texts email emails mail message messages call calls reply replies answer answers response "
                        "responses note notes ring voicemail sms dm dms line word update updates letter heads ping "
                        "followup invite invites".split())
_COMM_LINK = frozenset("to for with at saying that".split())
_ING_OK = frozenset("pricing thing things something anything everything nothing morning mornings evening evenings "
                    "briefing briefings during ceiling string strings spring building buildings funding marketing "
                    "pending outstanding upcoming ongoing remaining missing existing incoming".split())
# Verbs a joined part may not start with unless that part is inside work itself (fail closed for anything outside).
_VERB_LEXICON = frozenset("""
ask tell call ring dial chat talk speak slack hit sync liaise circle revert pass hand fill bring raise run keep make see
set thank pitch put drop get give shoot leave fire push place issue dispatch ship deliver do fix send email e-mail text
message reply answer respond post update advise confirm inform notify ping let contact reach follow go come take meet
visit arrange book buy pay order sign accept decline approve reject promise offer invite introduce apologise apologize
greet welcome warn assure reassure commit share forward mail courier fax present demo show explain walk discuss
negotiate consult align agree handle deal address return acknowledge flag clear catch clue loop cc hop jump start launch
release publish tweet upload submit transfer wire move use try remember ensure be have dm whatsapp viber telegram sms
remind brief alert escalate relay chase nudge resend introduce schedule cancel delete remove buzz beep holler page
notify finish complete edit write draft compose prepare create build open close lock unlock print sell quote bid
""".split())


# The outreach verbs among them: after "you", "we", "to" ... they make a question or a phrase reach outside.
_OUTREACH_VERBS = frozenset("""
ask tell call ring dial chat talk speak slack hit sync liaise circle revert pass hand thank pitch shoot fire dispatch
ship knows hears deliver send email text message reply answer respond post advise confirm inform notify ping contact reach follow
meet visit book buy pay order sign invite introduce greet welcome warn assure reassure promise offer share forward mail
courier fax present demo negotiate consult acknowledge flag loop cc dm whatsapp viber telegram sms remind brief alert
escalate relay chase nudge resend buzz beep page publish tweet upload submit transfer wire update
""".split())


_WITH_OK = frozenset("""me us myself ourselves data numbers figures totals dates changes edits feedback care caution focus
attention eyes details format formula formulas filter filters tags labels columns rows values names notes comments
latest new same last previous current old sources source links examples context headings""".split())
# Words a joined part may start with when it is a list item, not a new instruction ("..., the risks and next steps").
_JOIN_START = _NOUN_START | _WITH_OK | frozenset("""
i we you he she they it me us him her them its their his your what when where why how who which whose whether if so
not no also only even just more less most least other others both either neither everything anything nothing
everyone in on at for from of about by into over under within without between per via up down out off as than
same costs cost prices price dates deadlines owners owner timeline timelines scope budget risk risks steps step
issues issue options option pros cons benefits gaps actions questions answers lessons trends competitors
""".split())


# Inside a phrase (not its first word) these make it a sentence: "the client should hear", "if so give it to them".
_PART_VERBS = _VERBISH | _OUTREACH_VERBS | frozenset("give gives put puts take takes bring brings drop make do let keep "
                                                     "hand pass".split())


def _clauses(text: str) -> list[str]:
    protected = _ABBREV.sub(lambda m: m.group().rstrip("."), text)
    return [c.strip() for c in _HARD_SPLIT.split(protected) if c and c.strip()]


def _lead_strip(norm: str, known: set[str]) -> str:
    while True:
        before = norm
        norm = _LEAD.sub("", norm).strip()
        words = norm.split()
        if len(words) > 1 and words[0] in known:  # "Atlas, summarise ..."
            norm = " ".join(words[1:])
        elif words and words[0].startswith("paki") and len(words[0]) > 4:  # Taglish "pakicheck" is "check"
            norm = " ".join([words[0][4:]] + words[1:])
        elif words and words[0] == "paki":
            norm = " ".join(words[1:])
        if norm == before:
            return norm


def _verb_after_subject(words: list[str]) -> bool:
    return any(w in _OUTREACH_VERBS and i and words[i - 1] in ("you", "we", "i", "to", "please", "pls", "and")
               for i, w in enumerate(words))


_EVENT_NOUNS = frozenset("call calls meeting meetings chat chats thread threads conversation conversations emails messages "
                         "exchange deal contract contracts talks session sessions".split())
_FROM_OK = frozenset("""inbox thread threads email emails site portal web internet files drive folder crm database system
sheet sheets doc docs report reports tracker notes logs log data dashboard archive records page pages messages chats
sessions website deck decks list lists""".split())


_READ_ONLY = re.compile(r"^(?:summari[sz]e|review|read|list|check|analy[sz]e|look (?:at|into|over|through)|find|search"
                        r"|research|note|record|log|go through|go over|compare|extract|identify)\b")


def _from_outsider(seg: str) -> bool:
    """"Collect quotes from three vendors", "Gather feedback from the client": that asks someone outside."""
    if not re.match(r"^(?:collect|gather|compile|record|log|get|request)\b", seg):
        return False
    if re.search(r"\b(?:payments?|money|funds|deposits?|fees?|dues|balances?|signatures?)\b", seg):
        return True
    for m in re.finditer(r"\bfrom ((?:[\w']+ ?){1,4})", seg):
        if not any(w in _FROM_OK or w in _WITH_OK or _DOC_NOUN.fullmatch(w) for w in m.group(1).split()):
            return True
    return False


def _with_outsider(seg: str) -> bool:
    """"... with the client" after inside work: done together with someone, so not clearly inside."""
    for m in re.finditer(r"\bwith ((?:[\w']+ ?){1,3})", seg):
        if _READ_ONLY.match(seg) and seg[:m.start()].split()[-1:] and seg[:m.start()].split()[-1] in _EVENT_NOUNS:
            continue  # "Summarise the call with the vendor": the call already happened
        words = [w for w in m.group(1).split() if w not in _NOUN_BEFORE]
        if not words or not any(w in _WITH_OK or _DOC_NOUN.fullmatch(w) for w in words):
            return True
    return False


def _inside_verb(seg: str) -> bool:
    """(a) an inside verb, (L3 is checked on the whole message), or an update to one of our own documents."""
    if _with_outsider(seg) or _from_outsider(seg) or _verb_after_subject(seg.split()):
        return False
    m = _INSIDE_VERB.match(seg)
    if m:
        rest = seg[m.end():].split()
        verb = m.group()
        if rest[:1] == ["in"] and verb == "check":
            return False  # "check in" with someone
        if rest[:1] and rest[0] in ("to", "with") and verb not in ("compare",) \
                and (len(rest) < 2 or rest[1] not in _OWNER_OBJECTS):
            return False  # "suggest to the client", "verify with the vendor"
        return True
    return bool(_DOC_VERB.match(seg) or _MAKE.match(seg) or _DRAFT.match(seg))


def _owner_directed(seg: str) -> bool:
    """(b) aimed at the owner only; the person-verb layer already refused any other recipient."""
    m = _OWNER_DIRECTED.match(seg)
    return bool(m) and not _MORE_RECIPIENTS.search(seg, m.end())


def _app_form(seg: str) -> bool:
    """(d) the app's own reply and status forms."""
    if _APP_FORMS.match(seg):
        return True
    m = _REPLY_WITH.match(seg)
    return bool(m) and len(m.group("rest").split()) <= 12 and not _REPLY_WITH_DENY.search(m.group("rest"))


def _noun_phrase(seg: str, known: set[str]) -> bool:
    """(e) a pure noun phrase: at most 12 words, starting with a determiner or a noun we know, with no verb."""
    words = seg.split()
    if not words or len(words) > 12 or not (words[0] in _NOUN_START or words[0] in known or words[0].isdigit()):
        return False
    for i, w in enumerate(words):
        if w in _VERBISH or (w.endswith("ing") and w not in _ING_OK):
            return False
        if w in _COMM_NOUNS and any(x in _COMM_LINK for x in words[i + 1:]):
            return False  # "A text to Mark", "An email to the client"
        if i and w in _PART_VERBS and words[i - 1] not in _NOUN_BEFORE:
            return False
    return True


def _question(seg: str, raw: str, parts: int) -> bool:
    """(c) an information question; the person-verb layer already refused any person-directed verb."""
    asked = raw.rstrip().endswith("?")
    if _QUESTION_AUX.match(seg):
        return asked
    if _QUESTION_WH.match(seg):
        return (asked or parts == 1) and not _verb_after_subject(seg.split()[1:])
    return False


def _joined_part_ok(seg: str, known: set[str]) -> bool:
    """A part joined by a comma or "and": inside work itself, or not starting with a verb."""
    seg = _lead_strip(seg, known)
    if not seg:
        return True
    if _inside_verb(seg) or _owner_directed(seg) or _app_form(seg) or _PROHIBITION.match(seg):
        return True
    words = seg.split()
    if words[0] in ("to", "cc", "bcc", "via", "towards") and (len(words) < 2 or words[1] not in _OWNER_OBJECTS):
        return False  # "Reply here and to the client"
    if words[0] in _VERB_LEXICON or _verb_after_subject(words):
        return False
    if any(i and w in _PART_VERBS and words[i - 1] not in _NOUN_BEFORE for i, w in enumerate(words)):
        return False  # "the client should hear from us", "if so give it to them"
    # Several words that start with neither a known non-verb nor one of our nouns could be any verb ("beep Mark").
    return len(words) == 1 or words[0] in _JOIN_START or words[0] in known or words[0].isdigit() \
        or bool(_DOC_NOUN.fullmatch(words[0]))


def _clause_ok(raw: str, known: set[str]) -> bool:
    norm = _TRAIL.sub("", _lead_strip(_normalise(raw), known)).strip()
    if not norm or _app_form(norm):
        return True
    parts = [p for p in _SOFT_SPLIT.split(raw) if _normalise(p)]
    segs = [_TRAIL.sub("", _lead_strip(_normalise(p), known)).strip() for p in parts]
    segs = [s for s in segs if s] or [norm]
    if _SUBORDINATE.match(segs[0]) and len(segs) > 1 and not _verb_after_subject(segs[0].split()):
        segs = segs[1:]  # "Once done, summarise ...": the main part decides
        if _SUBORDINATE.match(segs[0]):
            return False
    head = segs[0]
    if _DOC_VERB.match(head) and any(not (_DOC_NOUN.search(p) or re.search(rf"\b(?:{_DOC_PARTS})\b", p)
                                          or _inside_verb(p) or _owner_directed(p) or _app_form(p)) for p in segs[1:]):
        return False  # "Update the client tracker and the client": a joined object of "update" must be ours too
    if _question(head, raw, len(segs)) or _noun_phrase(head, known):
        if len(segs) == 1:
            return True
    elif not (_inside_verb(head) or _owner_directed(head) or _app_form(head) or _PROHIBITION.match(head)):
        return False
    return all(_joined_part_ok(s, known) for s in segs[1:])


_L3_SEND = re.compile(r"\b(?P<v>send|sends|sending|sent|post|posts|posting|publish\w*|submit\w*|deliver\w*|dispatch\w*"
                      r"|fire\w*(?: [\w']+)? off|push|pushes|pushing|ship|ships|shipping|shipped)\b")


def _draft_sent(norm: str) -> str | None:
    """L3: a draft is inside work only if nothing in the message sends it (owner sends and "do not send" excepted)."""
    for m in _L3_SEND.finditer(norm):
        if any(w in _NEGATION for w in norm[:m.start()].split()[-3:]):
            continue
        after = norm[m.end():].strip()
        owner = _OWNER_SEND.match(after)
        if owner and not _MORE_RECIPIENTS.search(after, owner.end()):
            continue
        if re.match(r"(?:[\w']+ ){0,3}?not yet\b", after):
            continue
        return m.group("v")
    return None


def inside_work_failure(text: str, known_names: set[str]) -> str | None:
    """The first clause of `text` that is not clearly inside work (L2), or None when every clause is."""
    known = _known_words(known_names)
    for clause in _clauses(text):
        if not _clause_ok(clause, known):
            return clause
    return None


def classify_agent_message(text: str, *, tainted: bool, known_names: set[str]) -> Classification:
    """INTERNAL only if the message is clearly inside work (owner decision, fail closed). The deny layers run first:
    outside actions and guards, then outside details after untrusted reads; then every clause must pass the inside
    work allowlist."""
    text = _unwrap(text)
    reasons = []
    if actions := _actions(text):
        reasons.append(f"asks agent to act outside: {', '.join(actions)}")
    guards = _guards(text)
    for kind, label in _GUARD_REASONS.items():
        if words := [w for w, k in guards if k == kind and w not in actions]:
            reasons.append(f"{label}: {', '.join(words)}")
    if reasons:
        return Classification(Effect.EXTERNAL, reasons)
    if tainted:
        details = outside_details(text, known_names)
        if details:
            return Classification(Effect.EXTERNAL, [f"outside details after reading untrusted text: {', '.join(details)}"])
    if (failing := inside_work_failure(text, known_names)) is not None:
        return Classification(Effect.EXTERNAL, [f"not clearly inside work: {' '.join(failing.split())[:60]}"])
    norm = _normalise(text)
    if any(_DRAFT.match(_lead_strip(_normalise(c), _known_words(known_names))) for c in _clauses(text)) \
            and (word := _draft_sent(norm)):
        return Classification(Effect.EXTERNAL, [f"a draft that would be sent: {word}"])
    return Classification(Effect.INTERNAL, [])


# --- email drafts (owner decision: only lead emails and follow-ups are sent, each on its own card) -----------------

# Task 14 (round-5 review list): every way of having an agent send a person a written message. A card carrying one
# of these must carry the exact draft; the agent prepares it first (request_from_agent draft_followup/draft_lead_email).
OUTGOING_MESSAGE_ACTIONS = frozenset({
    "email", "reply to", "respond to", "answer", "send to", "follow up with", "write to", "message", "text", "sms",
    "tell", "notify", "inform", "let know", "ping", "forward", "dm", "whatsapp", "viber", "telegram",
    "shoot a message", "pass on", "relay", "resend", "cc", "loop in", "chase", "nudge", "reach", "contact",
    "get back to", "update on", "keep posted", "alert", "remind", "brief", "escalate", "post",
    "taglish person", "pakisabi", "sabihin", "mag-reply", "mag-text", "i-update", "padalhan",
})
MIN_DRAFT_CHARS = 40
MIN_DRAFT_WORDS = 8
_QUOTED = re.compile(r'"([^"]+)"|“([^”]+)”')
_DRAFT_LINE = re.compile(r"^[ \t]*(?:draft|subject)[ \t]*:(.*)", re.IGNORECASE | re.MULTILINE | re.DOTALL)
_DRAFT_WORD = re.compile(r"[^\W\d_][\w'’-]*")


# Fix round 1: the labels for which an approved card says "send exactly the draft below" (emails and replies).
DRAFT_SEND_ACTIONS = frozenset({"email", "reply to", "respond to", "answer", "send to", "follow up with", "message",
                                "text", "sms", "write to"})


def outgoing_labels(text: str) -> list[str]:
    """The person-message labels in `text`; a verb whose only recipient is the owner (me, us ...) is not one."""
    return [a for a in _actions(_unwrap(text), owner_ok=True) if a in OUTGOING_MESSAGE_ACTIONS]


def is_outgoing_message(text: str) -> bool:
    """An instruction that has an agent send a person a written message (email, reply, tell, ping, forward ...)."""
    return bool(outgoing_labels(text))


def is_draft_send(text: str) -> bool:
    """An email or reply card carrying its exact draft: approved, it is sent exactly as written."""
    return any(a in DRAFT_SEND_ACTIONS for a in outgoing_labels(text)) and has_exact_draft(text)


def _draft_ok(body: str) -> bool:
    """A real draft: at least MIN_DRAFT_CHARS long and MIN_DRAFT_WORDS words besides any links or addresses."""
    body = body.strip()
    return len(body) >= MIN_DRAFT_CHARS \
        and len(_DRAFT_WORD.findall(_EMAIL.sub(" ", _URL.sub(" ", body)))) >= MIN_DRAFT_WORDS


def has_exact_draft(text: str) -> bool:
    """The exact draft is in the text: quoted ("..." or curly quotes), or after a line starting with Draft: or
    Subject:, at least MIN_DRAFT_CHARS long with at least MIN_DRAFT_WORDS words that are not a link or address."""
    if any(_draft_ok(m.group(1) or m.group(2)) for m in _QUOTED.finditer(text)):
        return True
    m = _DRAFT_LINE.search(text)
    return bool(m) and _draft_ok(m.group(1))


# --- hard rules ------------------------------------------------------------------------------------

_CARD_CANDIDATE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b", re.IGNORECASE)
_BANK_WORD = r"(?i:account|acct|routing|swift|iban|bic)"
_BANK_DIGITS = r"\d(?: ?\d){7,}"  # spaces only: dates and times (dashes, colons) never match
_SWIFT_WORD = r"(?i:swift|bic)"
_SWIFT_CODE = r"\b[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?\b"
_BANK_NEAR = re.compile(
    rf"\b{_BANK_WORD}.{{0,20}}?{_BANK_DIGITS}|{_BANK_DIGITS}.{{0,20}}?\b{_BANK_WORD}"
    rf"|\b{_SWIFT_WORD}.{{0,20}}?{_SWIFT_CODE}|{_SWIFT_CODE}.{{0,20}}?\b{_SWIFT_WORD}",
    re.DOTALL,
)


def _iban_ok(compact: str) -> bool:
    """ISO 13616 mod-97 check on an IBAN with spaces removed."""
    if not 15 <= len(compact) <= 34:
        return False
    rearranged = compact[4:] + compact[:4]
    return int("".join(str(int(ch, 36)) for ch in rearranged)) % 97 == 1


def _has_iban(text: str) -> bool:
    for match in _IBAN.finditer(text):
        groups = match.group().upper().split()
        # The grouped pattern can run into a following word; also try with trailing groups dropped.
        while groups:
            if _iban_ok("".join(groups)):
                return True
            groups.pop()
    return False
_DIGIT_RUN = re.compile(r"\d(?:[\s().+-]*\d)*")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _has_card_number(text: str) -> bool:
    for match in _CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return True
    return False


def _mostly_digits(term: str) -> bool:
    chars = [c for c in term if not c.isspace()]
    return bool(chars) and sum(c.isdigit() for c in chars) * 2 > len(chars)


MIN_TERM_CHARS = 3  # shorter terms match too much ordinary text; the API refuses them and the rule ignores them


def usable_terms(personal_terms: list[str]) -> list[str]:
    return [t.strip() for t in personal_terms if len(t.strip()) >= MIN_TERM_CHARS]


def _has_personal_term(text: str, personal_terms: list[str]) -> bool:
    digit_runs = [re.sub(r"\D", "", m.group()) for m in _DIGIT_RUN.finditer(text)]
    for term in usable_terms(personal_terms):
        if _mostly_digits(term):
            needle = re.sub(r"\D", "", term)
            if needle and any(needle in run for run in digit_runs):
                return True
        else:  # whole words only ("Ana" is not in "banana"); inner spaces match any whitespace
            words = r"\s+".join(re.escape(w) for w in term.split())
            if re.search(rf"(?<!\w){words}(?!\w)", text, re.IGNORECASE):
                return True
    return False


# Release 3.4 Task 6 fix round 2 (N-3): Cyrillic and Greek letters that look like Latin ones, folded to Latin before
# lead names are compared ("Mаrk" with a Cyrillic а names "Mark").
_LOOKALIKES = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c", "т": "t",
    "у": "y", "х": "x", "і": "i", "ї": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ӏ": "l", "һ": "h", "ԛ": "q", "ԝ": "w",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y",
    "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u",
    "χ": "x", "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O",
    "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X"})


def _fold(text: str, invisible: str = "") -> str:
    """Text as lead names are compared (Release 3.4 fix rounds 1-2, M-1 and N-3): NFKC, every format or invisible
    character (Unicode category Cf: zero-width spaces and joiners, invisible operators, soft hyphens...) replaced by
    `invisible` ("" or " "), Cyrillic/Greek look-alikes mapped to Latin, accents stripped (NFKD, combining marks
    dropped), case folded, and every run of other non-alphanumerics (hyphens, underscores, commas, dots, spaces) one
    space, with a space at each end so words match whole."""
    text = unicodedata.normalize("NFKC", str(text))
    text = "".join(invisible if unicodedata.category(ch) == "Cf" else ch for ch in text).translate(_LOOKALIKES)
    text = "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))
    return " " + " ".join(re.sub(r"[\W_]+", " ", text.casefold()).split()) + " "


def _has_lead_term(text: str, lead_terms) -> bool:
    """Whether `text` names any lead term as whole words after _fold: "José Carter", "jose-carter", "Jose_Carter",
    "Jose\u200bCarter", "Jo\u2062se Carter", "Jоse Carter" (Cyrillic о) and "Carter, Jose" all name "Jose Carter", and
    "van Berg, Jan" names "Jan van Berg" (every comma split: surnames of several words). Terms under
    MIN_TERM_CHARS are ignored."""
    texts = {_fold(text), _fold(text, " ")}  # an invisible character hides a gap, or splits a word
    for term in usable_terms(list(lead_terms)):
        words = _fold(term).split()
        if not words:
            continue
        variants = {" ".join(words[k:] + words[:k]) for k in range(len(words))}  # "Surname(s), Given"
        if any(f" {v} " in t for v in variants for t in texts):
            return True
    return False


def hard_rule_violations(text: str, personal_terms: list[str]) -> list[str]:
    """Codes of hard rules `text` breaks: card_number, bank_details, personal_info."""
    codes = []
    if _has_card_number(text):
        codes.append("card_number")
    if _has_iban(text) or _BANK_NEAR.search(text):
        codes.append("bank_details")
    if _has_personal_term(text, personal_terms):
        codes.append("personal_info")
    return codes


def outside_hosted_violations(text: str, personal_terms: list[str], lead_terms: Iterable[str] = ()) -> list[str]:
    """Release 3.3 (spec 17.0a): what never goes to an agent hosted outside the company (runtime `webhook`),
    on top of the hard rules: an email address, a phone number, an amount (_MONEY) or a personal term. Codes
    email_address, phone, money, personal_info; any match refuses the send or the card exactly like a hard rule.
    Release 3.4 (spec 18.0): code lead_name when the text names any saved lead's name or company (`lead_terms`, from
    leads.lead_terms), matched by _has_lead_term: any case, accents, zero-width characters, hyphens, underscores and
    spacing ignored, "Last, First" too, whole words only, terms of at least MIN_TERM_CHARS."""
    codes = []
    if _EMAIL.search(text):
        codes.append("email_address")
    if _PHONE.search(text):
        codes.append("phone")
    if _MONEY.search(text):
        codes.append("money")
    if _has_personal_term(text, personal_terms):
        codes.append("personal_info")
    if _has_lead_term(text, lead_terms):
        codes.append("lead_name")
    return codes


def agent_rule_violations(runtime_kind: str | None, text: str, personal_terms: list[str],
                          lead_terms: Iterable[str] = ()) -> list[str]:
    """The hard rules, plus outside_hosted_violations (with `lead_terms`: code lead_name) when the agent's runtime is
    `webhook` (codes deduplicated). Other runtimes ignore `lead_terms`."""
    codes = hard_rule_violations(text, personal_terms)
    if runtime_kind == "webhook":
        codes += [c for c in outside_hosted_violations(text, personal_terms, lead_terms) if c not in codes]
    return codes


# --- fixed requests (owner decision, task 14) -------------------------------------------------------------------
# The ONLY messages an agent gets without the owner's tap: these app-written templates, with a validated lead name as
# their one parameter. Everything the orchestrator writes in its own words is a card (agent_tools.message_agent).
REQUEST_KINDS: dict[str, str] = {
    "status": "Status check from the command center: what are you working on, what is done, and what is blocked? "
              "Reply here.",
    "today": "What did you do today? List what is done, in progress and blocked. Reply here.",
    "open_items": "List your open items with their status and due dates. Reply here.",
    "draft_followup": 'Prepare a DRAFT follow-up email to the lead "{lead}" using your own records. Do not send it. '
                      'Reply here with the recipient, subject and the full draft.',
    "draft_lead_email": 'Prepare a DRAFT first email to the lead "{lead}" using your own records. Do not send it. '
                        'Reply here with the recipient, subject and the full draft.',
    # The tracker sweep only, sent into the original task's own conversation.
    "task_status": "Status check from the command center on this task: is it done, in progress, or blocked, and "
                   "why? Reply here.",
    # The 18:00 evening report only (Release 3 Task 5), sent into the morning plan's own conversation; {items} = the
    # still-open item numbers of that plan, e.g. "1, 3".
    "plan_status": "Status check from the command center on today's plan, items {items}: for each number, is it "
                   "done, in progress, or blocked, and why? Reply here, one line per number.",
    # The Friday weekly review only (Release 3.3, spec 17.0), sent to the planner: {week} = day_label(Monday),
    # {rows} = one line per venture of counts and plan-item stages (weekly_rows). No amount, no mail, no names.
    "weekly_scorecard": "Weekly scorecard from the command center, week of {week}. Counts only, per venture:\n{rows}\n"
                        "For each venture, write a short assessment of the week, then next week's proposed plan as a "
                        "numbered list (at most 7 items) under the venture's name. Do not contact anyone or send "
                        "anything. Reply here.",
    # Test connection only (Release 3.3 Task 10, spec 17.0a): the continuity test of a webhook agent, owner-started,
    # five rounds; {n} = the round, 1-5. The bot's reply must carry the number.
    "connection_test": "Connection test from Pond {n} of 5. Reply here with the word OK and this number.",
}
REQUEST_TITLES: dict[str, str] = {"status": "Status check", "today": "Today's work", "open_items": "Open items",
                                  "draft_followup": "Draft follow-up: {lead}",
                                  "draft_lead_email": "Draft first email: {lead}", "task_status": "Status check",
                                  "plan_status": "Plan status check", "weekly_scorecard": "Weekly scorecard",
                                  "connection_test": "Connection test"}
LEAD_KINDS = frozenset(k for k, t in REQUEST_KINDS.items() if "{lead}" in t)
ITEM_KINDS = frozenset(k for k, t in REQUEST_KINDS.items() if "{items}" in t)
WEEKLY_KINDS = frozenset(k for k, t in REQUEST_KINDS.items() if "{rows}" in t)
ROUND_KINDS = frozenset(k for k, t in REQUEST_KINDS.items() if "{n}" in t)
CONNECTION_ROUNDS = 5
# Sent by the app itself (tracker sweep, evening report, weekly review, Test connection), never chosen by the
# orchestrator's request_from_agent.
APP_ONLY_KINDS = frozenset({"task_status", "plan_status", "weekly_scorecard", "connection_test"})
PLAN_ITEMS_MAX = 20
_ITEMS_SLOT = r"(?P<items>[1-9][0-9]?(?:, [1-9][0-9]?){0,19})"
_ROUND_SLOT = r"(?P<n>[1-5])"
_LEAD_WORD = r"[A-Za-z0-9][A-Za-z0-9.'&-]*"
_LEAD_SLOT = rf"(?P<lead>{_LEAD_WORD}(?: {_LEAD_WORD}){{0,3}})"
_LEAD_RE = re.compile(_LEAD_SLOT)
_LEAD_STOP = frozenset("send post email call tell reply and then also please now".split())
# Beyond the spec's list: a name does not say whom something goes to or who it is for; a phrase with these words is a
# request ("The quote for Mark", "Connect me to Mark"), not a lead's name. Fail closed: the orchestrator uses a card instead.
_LEAD_NOT_NAME = frozenset("""to for with per via me us him her them it you i we they he she my our your their his its
this that these those yes no ok okay""".split())


# The weekly scorecard's slots (Release 3.3 Task 3): venture titles (venture_title_problem), counts 0-9999 or "n/a",
# and at most 7 plan items as "<n> <stage>". Nothing else can reach the planner through it.
WEEKLY_ROWS_MAX = 20
WEEKLY_ITEMS_MAX = 7
WEEKLY_COUNT_MAX = 9999
WEEKLY_COUNTS = (("delivered", "delivered"), ("replied", "replied"), ("confirmed", "confirmed done"),
                 ("emails_sent", "emails sent"), ("needs_reply", "needs reply"))
WEEKLY_STAGES = ("planned", "delivered", "not delivered", "reported", "confirmed")
_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
_WEEK_SLOT = rf"(?P<week>Mon [1-9][0-9]? (?:{_MONTHS}) [0-9]{{4}})"
_COUNT = r"(?:0|[1-9][0-9]{0,3}|n/a)"
_STAGE = "|".join(re.escape(s) for s in WEEKLY_STAGES)
_PLAN_ITEM = rf"[1-{WEEKLY_ITEMS_MAX}] (?:{_STAGE})"


def _weekly_row(groups: bool) -> str:
    def g(name: str, rx: str) -> str:
        return f"(?P<{name}>{rx})" if groups else f"(?:{rx})"
    counts = ", ".join(f"{label} {g(key, _COUNT)}" for key, label in WEEKLY_COUNTS)
    plan = rf"none|{_PLAN_ITEM}(?:, {_PLAN_ITEM}){{0,{WEEKLY_ITEMS_MAX - 1}}}"
    return rf"- {g('venture', rf'{_LEAD_WORD}(?: {_LEAD_WORD}){{0,3}}')}: {counts}; plan items: {g('plan', plan)}"


_WEEKLY_ROW_RE = re.compile(_weekly_row(True))
_ROWS_SLOT = rf"(?P<rows>{_weekly_row(False)}(?:\n{_weekly_row(False)}){{0,{WEEKLY_ROWS_MAX - 1}}})"


def day_label(day: date) -> str:
    return f"{day:%a} {day.day} {day:%b %Y}"  # "Tue 10 Nov 2026"


class InvalidRequest(ValueError):
    """A fixed request that cannot be rendered: unknown kind, or a slot (lead, items, week, scorecard rows) that does
    not pass its check."""


def _verb_group(spec: str) -> str | None:
    """The (?P<v>...) alternation at the start of a person-verb pattern."""
    if not spec.startswith("(?P<v>"):
        return None
    depth = 0
    for i, ch in enumerate(spec):
        if ch == "(" and spec[i - 1:i] != "\\":
            depth += 1
        elif ch == ")" and spec[i - 1:i] != "\\":
            depth -= 1
            if depth == 0:
                return spec[len("(?P<v>"):i]
    return None


# A verb slot that takes any word (the Taglish "<verb> kay <name>" form) is no word list: it is left out here.
_PERSON_VERBS = [rx for _, spec in _PERSON_SPECS if (g := _verb_group(spec))
                 and not (rx := re.compile(rf"(?:{g})")).fullmatch("zzqx")]


def _verb_token(token: str) -> bool:
    """`token` (one lower-case word, or two joined by a space) is a form of an outside-action or person verb, or a
    word that makes a phrase a request rather than a name."""
    return token in _OUTREACH_VERBS or token in _LEAD_STOP or token in _LEAD_NOT_NAME \
        or any(rx.fullmatch(token) for rx in _PERSON_VERBS) \
        or any(rx.fullmatch(token) for _, rx in _ACTION_PATTERNS)


def lead_problem(lead) -> str | None:
    """Why `lead` is not a plain lead name (1-4 words, 2-60 characters of A-Z a-z 0-9 space . ' & -, no verbs of
    outside action), or None when it is."""
    if not isinstance(lead, str) or not 2 <= len(lead) <= 60 or not _LEAD_RE.fullmatch(lead):
        return "a lead is 1-4 words (2-60 characters: letters, digits, spaces and . ' & -), each starting with a " \
               "letter or digit"
    return _plain_name_problem(lead, "a lead name")


def _plain_name_problem(name: str, what: str) -> str | None:
    """Why `name` (already of the lead-name shape) reads as a request rather than a name, or None."""
    tokens = [t for t in re.split(r"[^a-z0-9']+", name.lower()) if t]
    words = tokens + [t.replace("'", "") for t in tokens] + [f"{a} {b}" for a, b in zip(tokens, tokens[1:])]
    if bad := sorted({w for w in words if _verb_token(w)}):
        return f"{what} must be a plain name, without {', '.join(bad)}"
    if _actions(name) or _guards(name):
        return f"{what} must not contain an action word"
    return None


def venture_title_problem(title) -> str | None:
    """Why `title` is not a venture title (the lead-name shape, 1-4 words, 2-40 characters, no amount, address, link
    or phone number, and no verbs of outside action), or None when it is. Venture titles go to agents in the weekly scorecard, so they get the lead rule."""
    if not isinstance(title, str) or not 2 <= len(title) <= 40 or not _LEAD_RE.fullmatch(title):
        return "a venture title is 1-4 words (2-40 characters: letters, digits, spaces and . ' & -), each starting " \
               "with a letter or digit"
    if _MONEY.search(title):  # 17.0: no amount anywhere, and titles reach the planner in the weekly scorecard
        return "a venture title must not contain an amount"
    if _EMAIL.search(title) or _URL.search(title) or _PHONE.search(title):
        return "a venture title must not contain an address, link or phone number"
    return _plain_name_problem(title, "a venture title")


COMPANY_MAX = 80
NEXT_STEP_MAX = 200
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def company_problem(company) -> str | None:
    """Why `company` is not a lead's company (0-80 characters on one line; empty allowed; no amount, mail address,
    phone number or link), or None when it is. Release 3.4: companies join the outside-hosted terms."""
    if not isinstance(company, str) or len(company) > COMPANY_MAX or _CONTROL.search(company):
        return f"a company is at most {COMPANY_MAX} characters on one line"
    if _MONEY.search(company):  # 18.0: no amount anywhere
        return "a company must not contain an amount"
    if _EMAIL.search(company) or _URL.search(company) or _PHONE.search(company):
        return "a company must not contain an address, link or phone number"
    return None


def next_step_problem(text) -> str | None:
    """Why `text` is not a lead's or an idea's next step (at most 200 characters; no amount, card number or bank
    details), or None when it is."""
    if not isinstance(text, str) or len(text) > NEXT_STEP_MAX:
        return f"a next step is at most {NEXT_STEP_MAX} characters"
    if _MONEY.search(text):  # 18.0: no amount anywhere
        return "a next step must not contain an amount"
    if _has_card_number(text) or _has_iban(text) or _BANK_NEAR.search(text):
        return "a next step must not contain a card number or bank details"
    return None


def plan_item_numbers(items) -> str:
    """[3, 1, 3] -> "1, 3": distinct item numbers 1..PLAN_ITEMS_MAX, sorted. Raises InvalidRequest otherwise."""
    if not isinstance(items, (list, tuple)) or not items \
            or not all(isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= PLAN_ITEMS_MAX for n in items):
        raise InvalidRequest(f"items must be item numbers 1-{PLAN_ITEMS_MAX}")
    return ", ".join(str(n) for n in sorted(set(items)))


def _weekly_count(value) -> str:
    if value is None:
        return "n/a"
    if type(value) is not int or not 0 <= value <= WEEKLY_COUNT_MAX:  # not bool, float or str
        raise InvalidRequest(f"a scorecard count is a whole number 0-{WEEKLY_COUNT_MAX} or None")
    return str(value)


def _weekly_items(items) -> str:
    if not isinstance(items, (list, tuple)) or len(items) > WEEKLY_ITEMS_MAX:
        raise InvalidRequest(f"plan items are a list of at most {WEEKLY_ITEMS_MAX} (number, stage) pairs")
    pairs = []
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise InvalidRequest("a plan item is a (number, stage) pair")
        n, stage = item
        if type(n) is not int or not 1 <= n <= WEEKLY_ITEMS_MAX or stage not in WEEKLY_STAGES:
            raise InvalidRequest(f"a plan item is a number 1-{WEEKLY_ITEMS_MAX} and one of: "
                                 f"{', '.join(WEEKLY_STAGES)}")
        pairs.append((n, stage))
    if len({n for n, _ in pairs}) != len(pairs):
        raise InvalidRequest("plan item numbers must be distinct")
    return ", ".join(f"{n} {stage}" for n, stage in sorted(pairs)) or "none"


def weekly_rows(rows) -> str:
    """The {rows} slot of weekly_scorecard: 1-20 ventures, each {"venture", "delivered", "replied", "confirmed",
    "emails_sent", "needs_reply", "items"} and nothing else. Raises InvalidRequest otherwise."""
    keys = {"venture", "items", *(k for k, _ in WEEKLY_COUNTS)}
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= WEEKLY_ROWS_MAX:
        raise InvalidRequest(f"a scorecard has 1-{WEEKLY_ROWS_MAX} ventures")
    lines, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != keys:
            raise InvalidRequest(f"a scorecard row has exactly: {', '.join(sorted(keys))}")
        if problem := venture_title_problem(row["venture"]):
            raise InvalidRequest(problem)
        if row["venture"].lower() in seen:
            raise InvalidRequest("a venture appears once in a scorecard")
        seen.add(row["venture"].lower())
        counts = ", ".join(f"{label} {_weekly_count(row[key])}" for key, label in WEEKLY_COUNTS)
        lines.append(f"- {row['venture']}: {counts}; plan items: {_weekly_items(row['items'])}")
    return "\n".join(lines)


def render_request(kind: str, params: dict | None = None) -> str:
    """The exact text of a fixed request (without TASK_FOOTER, which send_internal_instruction appends). Raises
    InvalidRequest for an unknown kind, a missing or invalid lead, item list, week or scorecard rows, or any other
    parameter."""
    params = dict(params or {})
    if kind not in REQUEST_KINDS:
        raise InvalidRequest(f"unknown request kind {kind!r}; known: {', '.join(REQUEST_KINDS)}")
    lead = params.pop("lead", None)
    items = params.pop("items", None)
    week = params.pop("week", None)
    rows = params.pop("rows", None)
    n = params.pop("n", None)
    if params:
        raise InvalidRequest(f"unexpected parameter(s): {', '.join(sorted(params))}")
    if kind in ROUND_KINDS:
        if lead is not None or items is not None or week is not None or rows is not None:
            raise InvalidRequest(f"{kind} takes only a round number")
        if type(n) is not int or not 1 <= n <= CONNECTION_ROUNDS:  # not bool or str
            raise InvalidRequest(f"{kind} needs a round number 1-{CONNECTION_ROUNDS}")
        return REQUEST_KINDS[kind].replace("{n}", str(n))
    if n is not None:
        raise InvalidRequest(f"{kind} takes no round number")
    if kind in WEEKLY_KINDS:
        if lead is not None or items is not None:
            raise InvalidRequest(f"{kind} takes only a week and rows")
        if not isinstance(week, date) or isinstance(week, datetime) or week.weekday() != 0:
            raise InvalidRequest(f"{kind} needs the week's Monday as a date")
        return REQUEST_KINDS[kind].replace("{week}", day_label(week)).replace("{rows}", weekly_rows(rows))
    if week is not None or rows is not None:
        raise InvalidRequest(f"{kind} takes no week or rows")
    if kind in ITEM_KINDS:
        if lead is not None:
            raise InvalidRequest(f"{kind} takes no lead")
        return REQUEST_KINDS[kind].replace("{items}", plan_item_numbers(items))
    if items is not None:
        raise InvalidRequest(f"{kind} takes no items")
    if kind not in LEAD_KINDS:
        if lead is not None:
            raise InvalidRequest(f"{kind} takes no lead")
        return REQUEST_KINDS[kind]
    if lead is None:
        raise InvalidRequest(f"{kind} needs a lead")
    if problem := lead_problem(lead):
        raise InvalidRequest(problem)
    return REQUEST_KINDS[kind].replace("{lead}", lead)


def request_title(kind: str, lead: str | None = None) -> str:
    return REQUEST_TITLES[kind].replace("{lead}", lead or "")


_SLOTS = {"{lead}": _LEAD_SLOT, "{items}": _ITEMS_SLOT, "{week}": _WEEK_SLOT, "{rows}": _ROWS_SLOT,
          "{n}": _ROUND_SLOT}


def _template_re(template: str) -> re.Pattern:
    parts = re.split(r"(\{(?:lead|items|week|rows|n)\})", template)
    return re.compile("".join(_SLOTS.get(part) or re.escape(part) for part in parts))


def _weekly_params(m: re.Match) -> dict:
    """The render_request params a matched weekly_scorecard text was made from (InvalidRequest when none could)."""
    try:
        week = datetime.strptime(m.group("week"), "%a %d %b %Y").date()
    except ValueError:
        raise InvalidRequest("not a week") from None
    rows = []
    for line in m.group("rows").split("\n"):
        r = _WEEKLY_ROW_RE.fullmatch(line)
        if r is None:
            raise InvalidRequest("not a scorecard row")
        plan = r.group("plan")
        items = [] if plan == "none" else [(int(n), stage) for n, stage in
                                           (item.split(" ", 1) for item in plan.split(", "))]
        rows.append({"venture": r.group("venture"), "items": items,
                     **{key: None if r.group(key) == "n/a" else int(r.group(key)) for key, _ in WEEKLY_COUNTS}})
    return {"week": week, "rows": rows}


_REQUEST_RES = {kind: _template_re(t) for kind, t in REQUEST_KINDS.items()}


def fixed_request_kind(text: str) -> str | None:
    """The kind whose rendered template is exactly `text` (one TASK_FOOTER stripped first), else None."""
    body = text.removesuffix(TASK_FOOTER) if isinstance(text, str) else None
    if body is None:
        return None
    for kind, rx in _REQUEST_RES.items():
        if m := rx.fullmatch(body):
            if "lead" in rx.groupindex and lead_problem(m.group("lead")) is not None:
                continue
            if kind in WEEKLY_KINDS:  # exactly what render_request makes of its own slots, titles re-checked
                try:
                    if render_request(kind, _weekly_params(m)) != body:
                        continue
                except InvalidRequest:
                    continue
            return kind
    return None


def is_fixed_request(text: str) -> bool:
    return fixed_request_kind(text) is not None


# --- Chat tags (Release 3.1 Task 8, spec 15.6) ----------------------------------------------------------------------
# A fixed request the owner says plainly after tagging an agent in Chat ("@atlas status"): the app sends the fixed
# template (render_request), never the owner's words. Anything else they write is a card. The {lead} slot is the same as the
# templates' (_LEAD_SLOT, then lead_problem); matching ignores case, extra spaces and a closing "?", "." or "!".
CHAT_PHRASES: dict[str, tuple[str, ...]] = {
    "status": ("status", "status check", "status update", "what's your status", "what is your status"),
    "today": ("what did you do today", "what have you done today"),
    "open_items": ("open items", "your open items", "list your open items", "what are your open items"),
    "draft_followup": ("draft a follow-up to {lead}", "draft a follow up to {lead}", "draft a followup to {lead}",
                       "draft a follow-up email to {lead}"),
    "draft_lead_email": ("draft a first email to {lead}",),
}


def _phrase_re(phrase: str) -> re.Pattern:
    head, sep, tail = phrase.partition("{lead}")
    words = re.escape(head).replace(r"\ ", r"\s+")
    if not sep:
        return re.compile(words, re.IGNORECASE)
    return re.compile(words + _LEAD_SLOT + re.escape(tail).replace(r"\ ", r"\s+"), re.IGNORECASE)


_CHAT_PHRASE_RES = [(kind, _phrase_re(p)) for kind, phrases in CHAT_PHRASES.items() for p in phrases]
_PHRASE_END = re.compile(r"[\s?.!]+$")


def chat_request(text: str) -> tuple[str, str | None] | None:
    """(kind, lead) when `text` (a Chat message without its tags) is one of the fixed requests said plainly, else
    None. The lead keeps the owner's spelling and must pass lead_problem, or the message is not a fixed request."""
    if not isinstance(text, str):
        return None
    body = _PHRASE_END.sub("", " ".join(text.split()))
    for kind, rx in _CHAT_PHRASE_RES:
        if m := rx.fullmatch(body):
            lead = m.groupdict().get("lead")
            if lead is not None and lead_problem(lead) is not None:
                continue
            return kind, lead
    return None
