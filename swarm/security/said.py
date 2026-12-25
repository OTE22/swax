"""Personal data in ordinary sentences, for `masking.py`: "my name is karim haddad and id 818272636".

    introduced   after "my name is", "I am", "اسمي", "je m'appelle", a title, "ask", "Dear ..." or in a signature
    known names  a common first name with a family name after it, anywhere in a text
    told         numbers, dates, addresses and passwords after the word that says what they are

A name in small letters looks like any other word, so the word lists in `people.py` decide: "I am tired" stays, "I am karim"
does not. In doubt, words after "my name is" are hidden and words elsewhere are not.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Sequence

from swarm.security.people import ARABIC_STOP, COMMON, FAMILY, FAMILY_AR, GIVEN, MAYBE_AR

Span = tuple[int, int, str]

# --------------------------------------------------------- kinds in the user's list ---

# What people write into the list when they mean a kind of data and not that very word.
_KINDS = {
    "name": "name names full_name people person persons customer customers client clients employee employees patient patients الاسم الاسماء الزبائن",
    "phone": "phone phones phone_number phone_numbers telephone telephone_number telephone_numbers mobile mobile_number tel number numbers whatsapp الهاتف رقم_الهاتف",
    "email": "email emails e-mail e-mails mail email_address email_addresses", "id": "id ids id_number id_numbers national_id identity passport passports الهوية رقم_الهوية",
    "address": "address addresses home_address العنوان", "born": "birthday birthdays birth_date birth_dates date_of_birth dob",
    "secret": "password passwords secret secrets key keys api_key api_keys token tokens pin", "card": "card cards bank_card bank_cards credit_card credit_cards", "iban": "iban ibans bank_account bank_accounts",
    "ssn": "ssn social_security social_security_number", "ip": "ip ips ip_address ip_addresses", "money": "salary salaries wage wages income pay money الراتب راتب",
}
_KIND_OF = {word.replace("_", " "): kind for kind, words in _KINDS.items() for word in words.split()}


def understood(words: Sequence[str]) -> tuple[tuple[str, ...], frozenset[str]]:
    """The user's list as (words to hide, kinds of data to hide). One entry may hold several, with commas between them."""
    parts = [" ".join(p.split()) for w in words for p in re.split(r"[,;،\n]", w)]
    kinds = frozenset(_KIND_OF[p.casefold()] for p in parts if p.casefold() in _KIND_OF)
    return tuple(dict.fromkeys(p for p in parts if len(p) > 1 and p.casefold() not in _KIND_OF)), kinds


# ------------------------------------------------------------------- one spelling ---

_SAME = {ord(c): str(i % 10) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹")} | {ord(c): " " for c in "\u00a0\u2007\u2009\u202f\u3000"} | {ord(c): "ا" for c in "أإآٱ"} | {ord("’"): "'", ord("‘"): "'"} | {
    ord(c): s for a, b in ((0xFB50, 0xFDFC), (0xFE80, 0xFEF5)) for c in map(chr, range(a, b)) if len(s := unicodedata.normalize("NFKC", c)) == 1}   # the letter shapes in a PDF
_SAME = {c: {"ی": "ي", "ى": "ي", "ک": "ك", "أ": "ا", "إ": "ا", "آ": "ا"}.get(s, s) for c, s in _SAME.items()} | {ord("ی"): "ي", ord("ک"): "ك"}
_UNSEEN = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\u00ad\u064b-\u0652\u0640]|(?<=\\S )  *(?=\\S)")          # and the second of two spaces


_WRITTEN = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([nrt\"'/\\]))")            # inside JSON and code: \n, \u0643
_WITH = re.compile(r"[^\n\\]*\\[^\n]*(?:\n|$)")
_CHARS = {"n": "\n", "r": " ", "t": "\t"}


def plain(text: str) -> tuple[str, list[int] | None, list[int] | None]:
    """The text in one spelling: usual digits, single spaces, no invisible characters. With the place where each character begins
    and ends in the text, or None if they all stand where they stood."""
    text = text.translate(_SAME)
    if not _UNSEEN.search(text):
        return text, None, None
    at, last = [], 0
    for m in _UNSEEN.finditer(text):
        at.extend(range(last, m.start()))
        last = m.end()
    at.extend(range(last, len(text)))
    return "".join(text[i] for i in at), at, [i + 1 for i in at]


def read(text: str) -> tuple[str, list[int], list[int]] | None:
    """As `plain`, for a text that holds written-out characters, such as "name\\nkarim" in the JSON of a tool. None if it holds none."""
    out: list[str] = []
    begin: list[int] = []
    end: list[int] = []

    def take(a: int, b: int) -> None:
        out.append(text[a:b])
        begin.extend(range(a, b))
        end.extend(range(a + 1, b + 1))
    for line in _WITH.finditer(text):               # the other lines read the same either way
        at = line.start()
        for m in _WRITTEN.finditer(text, at, line.end()):
            take(at, m.start())
            out.append(chr(int(m[1], 16)) if m[1] else _CHARS.get(m[2], m[2]))
            begin.append(m.start())
            end.append(m.end())
            at = m.end()
        take(at, line.end())
    if not out:
        return None
    clear, a, b = plain("".join(out))
    return clear, begin if a is None else [begin[i] for i in a], end if b is None else [end[i - 1] for i in b]


# -------------------------------------------------------------------------- names ---

_LETTER = r"[^\W\d_]"
_WORD = re.compile(rf"{_LETTER}\.(?=\s?{_LETTER})|{_LETTER}+(?:['-]{_LETTER}+)*")
_OPEN = re.compile(r"\s*[\"'*_`“«(]{0,3}")
_LINKS = frozenset("el al bin ibn bint abu abou van von der den de da di del della la le bou ben dos san mac".split())
_MAYBE = frozenset("amber angel april art ash august autumn bill brook buck chance chase christian clay cliff crystal curt dale dawn don drew duke earl ernest faith flora frank gene ginger glen grace grant hazel "
                   "heath hope hunter iris ivy jack jade jasper jay jewel jordan joy june king lance lane lily major mark mason max may melody mercy miles misty nick olive pat patience pearl penny pierce poppy ray reed "
                   "rich rob robin rock rocky rose ruby rusty savannah skip sue summer sunny terry trace tucker violet wade will woody young brown white black green".split())
_FIRM = FAMILY - COMMON - frozenset("cook price wood bell ford butler walker parker baker fisher cooper turner park carter foster ward gray brooks cox barnes ross scott wright lee powell costa wolf klein simon koch noun aziz li wu xu kim simon".split())
_ENDINGS = re.compile(r".{2,}(?:ing|ed|ly|ous|ful|able|ible|tion|sion|ment|ness|less|ity|ism|ize|ise)")
_PEOPLES = re.compile(r".{2,}(?:ese|ish|ian|ean|ist)")
_CODE_AFTER = re.compile(r"[_(\[{=/\\@<>$%]|\.\w|:\w|-\w")


def _is_name(word: str) -> bool:
    return word in GIVEN or word in FAMILY


def _usual(word: str, capital: bool = False) -> bool:
    """An ordinary word, not a name."""
    if word in COMMON or word in ARABIC_STOP or word.split("'")[0] in COMMON and "'" in word:
        return True
    if word[0] == "و" and (word[1:] in ARABIC_STOP or word[1:4] == "رقم"):          # "and" is written together with the next word
        return True
    return not capital and not _is_name(word) and (len(word) < 2 or _ENDINGS.fullmatch(word) is not None)


def _name(text: str, at: int, sure: str, most: int = 4) -> tuple[int, int] | None:
    """The name that begins at `at`. `sure`: "yes" after "my name is", "maybe" after "I am", "listed": only a known name."""
    at = _OPEN.match(text, at).end()
    begin = at
    words: list[tuple[int, int, str, bool]] = []            # start, end, in small letters, written with a capital
    count = 0
    while count < most and (m := _WORD.match(text, at)):
        raw, low = m[0], m[0].casefold()
        capital = raw[0].isupper() and not (raw.isupper() and len(raw) > 2)
        after = text[m.end():m.end() + 2]
        if _CODE_AFTER.match(after):
            if not words:
                return None
            break
        link = low in _LINKS and bool(re.match(rf"\s+{_LETTER}", text[m.end():m.end() + 4]))
        initial = raw.endswith(".")
        if not link and not initial:
            if words and words[0][3] and not capital and not _is_name(low):
                break                                       # Karim wants ...
            if _usual(low, capital) and not (low in _MAYBE and (words or sure == "yes")) and not (words and capital and low in FAMILY):
                break
        words.append((m.start(), m.end(), low, capital))
        count += not (link or initial)
        at = m.end()
        gap = re.match(r"[ \t]{1,4}", text[at:at + 5])
        if not gap:
            break
        at += gap.end()
    while words and (words[-1][2] in _LINKS or words[-1][2].endswith(".")) and len(words) > 1:
        words.pop()
    if not words or words[0][0] != begin:
        return None
    first, capital = words[0][2], words[0][3]
    if len(words) == 1 and first in _LINKS and first not in GIVEN:
        return None
    if first in _MAYBE and len(words) == 1:                 # "my name is may be wrong"
        if re.match(rf"[ \t]+{_LETTER}", text[words[0][1]:words[0][1] + 4]) and not re.match(r"[ \t]+(?:and|from|i|my|who|with|for|but|please)\b", text[words[0][1]:words[0][1] + 9], re.I):
            return None
    known = first in GIVEN and first not in _MAYBE
    pair = len(words) > 1 and words[1][2] in _FIRM | GIVEN and words[1][2] not in _MAYBE
    if sure == "listed" and not known:
        return None
    if sure == "maybe" and not known and not pair:
        ends = not re.match(r"[ \t]+\w", text[words[-1][1]:words[-1][1] + 3]) or bool(re.match(r"[ \t]+(?:and|from|of|with|i|my|here|speaking|id|phone|email|tel)\b", text[words[-1][1]:words[-1][1] + 10], re.I))
        if not capital and len(words) in (2, 3) and ends and not any(w[3] for w in words) and len(first) > 2:
            return words[0][0], words[-1][1]                # two words that are in no list, and nothing after them
        if not capital or _PEOPLES.fullmatch(first) or not ends or len(words) > 1 and not words[1][3] and words[1][2] not in _LINKS:
            return None
    return words[0][0], words[-1][1]


_PERSON = (r"(?:customer|client|patient|employee|user|person|man|woman|guy|girl|boy|friend|boss|manager|teacher|student|doctor|lawyer|wife|husband|son|daughter|kid|child|baby|mother|father|mom|mum|dad|brother|sister|uncle|aunt|cousin|"
           r"neighbou?r|colleague|partner|owner|tenant|driver|contact|member|guest|candidate|applicant|girlfriend|boyfriend|fianc[ée]e?|cardholder|account holder|contact person)")
_AR_PERSON = "(?:الزبون|الزبونة|العميل|العميلة|المريض|المريضة|الموظف|الموظفة|الطالب|الطالبة|المدير|الشخص|زوجتي|زوجي|ابني|ابنتي|اخي|اختي|امي|ابي|والدي|والدتي|صديقي|صديقتي|الاب|الام)"
_IS = r"(?:'s|\s+is|\s+was|\s*[:=])"

_INTRO = [(sure, re.compile(pattern, re.I)) for sure, pattern in (
    ("yes", rf"(?<!\w)(?:(?:my|his|her|your)\s+(?:(?:full|first|last|middle|family|real|legal)\s+)?name|{_PERSON}(?:'?s)?\s+(?:(?:full|first|last)\s+)?name|(?:full|first|last|family|middle|maiden)\s+name|surname){_IS}(?=\W)(?:\s+called)?"),
    ("yes", rf"(?<!\w){_PERSON}(?:\s+is|\s+was)?\s+(?:named|called)(?=\s)"),
    ("yes", r"(?<!\w)(?:je\s+m'?\s?appelle|(?:il|elle)\s+s'appelle|mon\s+(?:nom|pr[ée]nom)(?:\s+complet)?\s+(?:est|c'est)|me\s+llamo|mi\s+nombre\s+es|mi\s+chiamo|ich\s+hei(?:ß|ss)e|mein\s+name\s+ist|benim\s+ad[ıi]m|2?[ie]sm[ei])(?=\s)"),
    ("yes", rf"(?<!\w)(?:اسمي|اسمه|اسمها|ادعى|الاسم(?:\s+الكامل)?|اسم\s+{_AR_PERSON})(?:\s*:|\s+هو|\s+هي)?(?=\s)"),
    ("maybe", r"(?<!\w)(?:i\s+am|i'm|im|call\s+me|je\s+suis|ich\s+bin|انا|السيدة?|الاستاذة?|الدكتورة?|سيد|استاذ|دكتور)(?=\s)"),
    ("listed", r"(?<!\w)(?:this\s+is|it'?s|it\s+is|name\s*[:=-]?|ana|hi|hello|hey|dear|here\s+is),?(?=\s)"),
    ("listed", rf"(?<!\w)(?:e-?mail|mail|message|text|tell|ask|contact|call|invite|remind|inform|notify|meet|thank|to|with|(?<!import )from|for|by|cc|of|{_PERSON})(?=\s+{_LETTER})(?!\s+\w+\s+import\b)"),
)]
_TITLE = re.compile(r"(?<!\w)(?:Mr|Mrs|Ms|Dr|Prof|Miss|Mme|Mlle|MR|MRS|DR|mr|mrs|dr)\.?(?=\s)")
_DEAR = re.compile(rf"(?<!\w)Dear\s+(?P<v>[^\W\d_a-z]{_LETTER}+)(?=\s*[,!\n])")
_SIGNED = re.compile(rf"(?im)^[ \t]*(?:(?:best|kind|warm)\s+)?(?:regards|sincerely|cheers|thanks|thank you|best|yours|cordialement|تحياتي)(?:\s+\w+)?[ \t]*[,.!]?[ \t]*\n+[ \t]*(?P<v>(?-i:[^\W\d_a-z]){_LETTER}+(?:[ \t]+(?-i:[^\W\d_a-z])[\w'.-]+){{0,3}})[ \t]*$")
_FIRST = re.compile(rf"(?<![\w/\\.@#$-])(?=({_LETTER}[^\W\d_]+(?:-{_LETTER}+)?)(?:[ \t]{{1,4}}{_LETTER}|\s))(?:{_LETTER}+(?:-{_LETTER}+)?)")


_TURNED = re.compile(rf"(?<![\w/\\.@-])({_LETTER}{{3,}}), ({_LETTER}{{3,}})(?=\W|$)")


def _names(text: str) -> Iterator[Span]:
    for sure, pattern in _INTRO:
        for m in pattern.finditer(text):
            if found := _name(text, m.end(), sure):
                yield *found, "person"
    for m in _TITLE.finditer(text):
        if (found := _name(text, m.end(), "yes", 3)) and (text[found[0]].isupper() or _is_name(_WORD.match(text, found[0])[0].casefold())):
            yield *found, "person"
    for m in _DEAR.finditer(text):
        if not _usual(m["v"].casefold(), True) and not _ENDINGS.fullmatch(m["v"].casefold()):
            yield *m.span("v"), "person"
    for m in _SIGNED.finditer(text):
        if not any(_usual(w.casefold(), True) for w in m["v"].split()):
            yield *m.span("v"), "person"
    for m in _TURNED.finditer(text):                        # Haddad, Karim
        if m[1][0].isupper() and m[2][0].isupper() and m[1].casefold() in _FIRM and m[1].casefold() not in _MAYBE and m[2].casefold() in GIVEN and m[2].casefold() not in _MAYBE:
            yield *m.span(), "name"
    done = 0
    for m in _FIRST.finditer(text):                         # Leila Khoury, leila khoury
        low = m[0].casefold()
        if m.start() < done or low.split("-")[0] not in GIVEN and not (m[0][0].isupper() and low not in COMMON):
            continue
        found = _name(text, m.start(), "yes")
        if not found:
            continue
        words = _WORD.findall(text[found[0]:found[1]])
        if len(words) < 2:
            continue
        given = (low in GIVEN or low.split("-")[0] in GIVEN) and low not in _MAYBE
        second = next((w for w in words[1:] if w.casefold() not in _LINKS), "").casefold()
        # Two names, or a first name before a word with a capital. Not "Total Smith" and not "ali needs".
        arabic = "\u0600" < low[0] < "\u0700"           # no capitals to go by
        if arabic and given and second and (second in FAMILY_AR or second in GIVEN and second not in MAYBE_AR or low not in MAYBE_AR and len(second) > 2):
            done = found[1]
            yield *found, "name"
        elif given and (second in FAMILY or second in GIVEN or m[0][0].isupper() and all(w[0].isupper() or w.casefold() in _LINKS for w in words)) or m[0][0].isupper() and second in _FIRM and not _ENDINGS.fullmatch(low):
            done = found[1]
            yield *found, "name"


# -------------------------------------------------------- what a word before it says ---

_SO = r"(?:\s*(?:\bis\b|\bwas\b|\bare\b|\best\b|\bes\b|\bist\b|هو|هي|[:=#–-])\s*|\s+){1,3}[\"'*_`“«]{0,3}"       # is, :, = or only a space
_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[ûu]t|septembre|octobre|novembre|d[ée]cembre)"
_DATE = rf"(?:\d{{1,4}}[./-]\d{{1,2}}[./-]\d{{1,4}}|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\.?,?\s+\d{{2,4}}|{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{2,4}})"
_NUMBER = r"\+?\(?\d(?:[ ./()-]{0,2}\d){5,14}"
_REST = r"[^\n;!?،\"|]{3,90}"
_KEY = r"[^\s\"'`(){}\[\]<>,;]"
_STREET = r"(?:street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|highway|hwy|square|terrace|court|building|bldg|floor|apartment|apt|rue|شارع|بناية|طابق)"

_TOLD = [(kind, re.compile(pattern, re.I)) for kind, pattern in (
    ("phone", rf"(?<!\w)(?:(?:my|his|her|their|our)\s+(?:new\s+)?(?:number|num|cell)|(?:phone|mobile|cell(?:\s?phone)?|tel(?:ephone)?|t[ée]l(?:[ée]phone)?|whats\s?app|viber|fax|gsm|num[ée]ro(?:\s+de\s+t[ée]l[ée]phone)?)(?:\s+(?:number|num|no|nr))?|(?:call|text|reach|contact|ring)(?:(?:\s+{_LETTER}+){{1,3}}(?=\s+(?:at|on)\s))?(?=\s)"
              rf"|ra[2qk]e?mi|telefoni|و?(?:رقمي|رقمه|رقمها)|و?(?:رقم\s+)?(?:هاتفي|الهاتف|هاتفه|هاتفها|تلفوني|التلفون|موبايلي|الموبايل|جوالي|الجوال)|واتساب)\b\.?(?:[\s:=#*\"'–-]|\b(?:me|him|us|on|at|is|est|le|to|it|هو|على)\b){{1,12}}(?P<v>(?!{_DATE}){_NUMBER})(?![\w])"),
    ("phone", r"(?<![\w)])(?P<v>\((?:\+|00)?\d{2,3}\)[ -]?\d{1,3}[ -]?\d{3}[ -]?\d{3,4})(?![\w-])"),
    ("id", rf"(?<![\w-])(?:id|identity|identification)\s+(?:(?:card\s+)?(?:number|num|no)|of\s+(?:my\s+)?{_LETTER}+(?:\s+{_LETTER}+)?)\.?{_SO}(?P<v>[A-Z]{{0,3}}[ -]?\d(?:[ .-]?\d){{4,19}})(?![\w-]|\.\d)"),
    ("id", rf"(?<![\w-])(?:{_PERSON}|national|resident|personal|tax|civil|citizen|emirates|my|his|her|identity|card)\s+(?:id|i\.d\.?|identity|identification)(?:\s+(?:number|card|num|no))?\.?{_SO}(?P<v>[A-Z]{{0,3}}[ -]?\d(?:[ .-]?\d){{3,19}})(?![\w-]|\.\d)"),
    ("id", rf"(?<!\w)و?(?:passport|iqama|national\s+insurance|driver'?s?\s+licen[sc]e|driving\s+licen[sc]e|permit|matricule|passeport|(?:رقم\s+)?(?:هويتي|الهوية|هويته|جوازي|الجواز|جواز\s+السفر))(?:\s+(?:number|num|no))?\.?{_SO}(?P<v>[A-Z]{{0,3}}[ -]?\d(?:[ .-]?\d){{4,19}})(?![\w-]|\.\d)"),
    ("id", rf"(?<!\w)(?:ssn|social\s+security(?:\s+(?:number|no))?){_SO}(?P<v>\d{{9}})(?!\w)"),
    ("id", rf"(?<!\w)(?:{_PERSON}|member|invoice\s+customer|account)\s*(?:(?:number|num|no)\.?|#)\s*(?:is|:|=|#)?\s*(?P<v>[A-Z]{{0,3}}-?\d{{4,18}})(?![\w-]|\.\d)"),
    ("id", rf"(?<!\w)(?:my|his|her|their|bank)\s+account{_SO}(?P<v>\d(?:[ -]?\d){{5,19}})(?![\w-]|\.\d)"),
    ("born", rf"(?<!\w)(?:born|birth\s?day|birth\s?date|date\s+of\s+birth|d\.?o\.?b|n[ée]e?\s+le|date\s+de\s+naissance|ولدت|مواليد|تاريخ\s+(?:ميلادي|الميلاد|ولادتي|الولادة))\b\.?(?:[\s:=–-]|\b(?:is|was|on|in|at|the|est|le|هو)\b|في){{1,10}}(?P<v>{_DATE})(?!\w)"),
    ("secret", rf"(?<![\w-])(?:password|passwd|passcode|pwd|pass|passphrase|mot\s+de\s+passe|mdp|كلمة\s+(?:السر|المرور)|الرقم\s+السري)\b(?!\s*#){_SO}(?P<v>(?={_KEY}{{0,64}}\d)(?={_KEY}{{0,64}}[^\W\d_])(?![a-z_]+=){_KEY}{{4,64}})(?![\[(])"),
    ("secret", rf"(?<![\w-])(?:my|his|her|the)\s+(?:password|passcode|passphrase)\s+is\s+[\"'*`]{{0,3}}(?P<w>{_KEY}{{4,64}})"),
    ("secret", rf"(?<![\w-])(?:pin|pin\s+code|cvv|cvc|otp|verification\s+code|security\s+code)\b{_SO}(?P<v>\d{{3,8}})(?![\w.-]\w|\w)"),
    ("secret", rf"(?<![\w-])(?:api[ -]?key|access[ -]?key|secret(?:[ -]key)?|access[ -]token|auth[ -]token|bearer|token)\b{_SO}(?P<v>(?=[\w+/=.-]{{0,200}}\d)(?=[\w+/=.-]{{0,200}}[a-z])(?![a-z_]+\.[a-z_]+)[\w+/=.-]{{12,200}})(?![\w(\[])"),
    ("address", rf"(?<!\w)(?:(?:live|lives|living|reside|resides|stay|staying)\s+(?:at|in|on)|(?:ship|deliver|send|mail)\s+(?:{_LETTER}+\s+){{1,3}}to|(?:deliver|ship|post)\s+to|add?ress(?:\s+is|\s*:)|j'habite(?:\s+(?:au|[àa]))?|(?:mon\s+)?adresse(?:\s+est|\s*:))\s+(?:the\s+)?(?P<v>\d{{1,5}} ?[a-z]?,?[ \t]+[^\W\d_]{_REST})"),
    ("address", rf"(?<!\w)(?:address\s+is|address\s*:|adresse\s+est|adresse\s*:|(?:live|lives|living|reside|stay|staying)\s+(?:at|in|on))[ \t]+(?P<v>(?=[^\n]{{0,120}}\d)(?=[^\n]{{0,120}}\b{_STREET}\b)[^\W\d_]{{2,}},?[ \t]+{_REST})"),
    ("address", r"(?<![\w.])(?P<v>\d{1,5} ?[a-z]?,?[ \t]+(?-i:[^\W\d_a-z])[\w'.-]*[ \t]+(?:[^\W\d_][\w'.-]*[ \t]+){0,3}(?:street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|highway|hwy|square|terrace)\b(?:(?:, ?| )(?-i:[A-Z0-9])[\w'.-]*(?: (?-i:[A-Z0-9])[\w'.-]*){0,3}){0,4})"),
    ("address", r"(?<![\w.])(?P<v>\d{1,5}(?: ?(?:bis|ter))?,?[ \t]+(?:rue|avenue|boulevard|chemin|impasse|all[ée]e|calle)[ \t]+[^\n;.!?\"]{3,70})"),
    ("address", rf"(?<!\w)(?:عنواني|العنوان|عنوانه|عنوانها)(?:\s*:|\s+هو)?\s+(?P<v>(?!غير)[^\W\d_]{_REST})"),
    ("address", rf"(?<!\w)(?:اسكن|ساكن|ساكنة|اعيش)\s+في\s+(?P<v>(?=[^\n]{{0,120}}(?:شارع|بناية|طابق|حي|\d))[^\W\d_]{_REST})"),
    ("email", r"(?<![\w.+-])(?P<v>[\w.+-]{1,64}\s*(?:\(at\)|\[at\]|\{at\})\s*[\w-]{1,63}(?:\s*(?:\(dot\)|\[dot\]|\{dot\}|\.|\sdot\s)\s*[\w-]{1,63}){1,5})"),
    ("email", r"(?<![\w.+-])(?P<v>[\w+-][\w.+-]{0,63}(?: ?\. ?[\w+-]{1,30}){0,3}(?: @ ?| ?@ )[\w-]{1,63}(?: ?\. ?[\w-]{1,63}){0,3} ?\. ?(?:com|net|org|edu|gov|io|co|me|info|[a-z]{2}))(?![\w-])"),
    ("email", r"(?<![\w.+-])(?P<v>[\w.+-]{1,64}\s+at\s+[\w-]{1,63}(?:\s+dot\s+[\w-]{1,63})*\s+dot\s+[a-z]{2,10})(?!\w)"),
    ("email", r"(?<![\w.+%-])(?P<v>[\w.+-]{1,64}%40[\w-]{1,63}(?:\.[\w-]{1,63}){1,5})"),
)]
_ID = re.compile(rf"(?<![\w.-])(?:(?P<before>{_LETTER}+)\s+)?id(?:\s+(?:number|num|no|card))?\.?{_SO}(?P<v>[A-Z]{{0,3}}[ -]?\d(?:[ .-]?\d){{5,19}})(?![\w-]|\.\d)", re.I)
_NOT_PERSONAL = frozenset("process task commit order session build job run issue ticket message chat request trace thread row app application project product item post group channel object device tweet video parent page file model node "
                          "where instance container image block transaction event class element category article comment question span batch".split())
_CUT = re.compile(r"\s+(?:and|but|please|my|i|check|with|can|so|for|then|where|because|et|mon|ma|ورقم|وهاتف|و)\s", re.I)

_WANTED = {
    "ip": [re.compile(r"(?<![\w.])(?P<v>(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d))(?![\w]|\.\d)"),
           re.compile(r"(?<![\w:])(?P<v>(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|(?:[0-9a-f]{1,4}:){1,6}(?::[0-9a-f]{1,4}){1,6})(?![\w:])", re.I)],
    "money": [re.compile(rf"(?<!\w)[\"']?(?:salary|salaries|wage|income|pay|earns?|earning|makes?|paid|salaire|راتبي|راتبه|راتبها|الراتب|راتب)[\"']?(?:[\s:=]|\b(?:is|was|of|me|him|her|about|around|est|de|هو)\b){{1,8}}(?P<v>(?:[$€£]|usd|eur|lbp|sar|aed)?\s?\d[\d,. ]*\d(?:\s?k)?(?:\s?(?:usd|eur|lbp|sar|aed|dollars?|euros?|[$€£]))?)", re.I),
              re.compile(r"(?<!\w)(?P<v>(?:[$€£]|USD |EUR |LBP |SAR |AED )\d[\d,.]*\d(?:\s?[kK])?(?=\s*(?:/|a|per|par)\s*(?:month|year|mois|an|hour)))")],
    "id": [re.compile(r"(?<![\w-])[\"']?(?:\w+[_ -])?id[\"']?\s*(?:[:=]|\bis\b|\s)\s*[\"']?(?P<v>[A-Z]{0,3}\d{4,20})(?![\w-]|\.\d)", re.I)],
}


def _told(text: str, wanted: frozenset[str]) -> Iterator[Span]:
    for kind, pattern in _TOLD:
        for m in pattern.finditer(text):
            group = "w" if "w" in m.re.groupindex else "v"
            start, end = m.span(group)
            value = m[group]
            if group == "w" and (_usual(value.strip(".,!").casefold()) or value.strip(".,!").casefold() in ("incorrect", "expired", "string")):
                continue
            if kind == "address":
                if cut := _CUT.search(value):
                    end = start + cut.start()
                if not any(c.isalpha() for c in text[start:end]) or end - start < 6:
                    continue
            while end > start and text[end - 1] in " \t.,:*\"'`)":
                end -= 1
            yield start, end, kind
    for m in _ID.finditer(text):
        if (m["before"] or "").casefold() not in _NOT_PERSONAL:
            yield *m.span("v"), "id"
    for kind in wanted & _WANTED.keys():
        for pattern in _WANTED[kind]:
            for m in pattern.finditer(text):
                yield *m.span("v"), kind


def find(text: str, wanted: frozenset[str] = frozenset()) -> Iterator[Span]:
    """In a text as `plain` gives it."""
    yield from _names(text)
    yield from _told(text, wanted)


def alone(name: str) -> set[str]:
    """The parts of an introduced name that are safe to hide by themselves: Karim and Haddad, but not "will" or "de"."""
    return {w for w in _WORD.findall(name) if len(w) > 2 and w.casefold() not in COMMON and w.casefold() not in _LINKS and w.casefold() not in ARABIC_STOP}
