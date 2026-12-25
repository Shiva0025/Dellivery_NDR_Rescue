"""Rules-first understanding of customer messages in English, Hinglish, Hindi and Tamil.

The rules handle the common cases (every pattern in the 300 pilot conversations) with no network
call and no cost. They return a `Parse`. When nothing is understood, the engine may ask the LLM
extractor (app/agent/llm.py) for the same `Parse` fields, on masked text.

Script notes:
- Python's \\b treats Devanagari and Tamil vowel signs as non-word characters, so it breaks words in
  the middle. Word edges here use the explicit class `_W` (letters, digits and both Indic blocks).
- Tamil adds suffixes to words (நாளைக்கு, மாலையில்), so Tamil day and slot words match as prefixes.
- Negative words are common in positive answers ("ghar pe nahi tha, parso subah theek hai",
  "போன் எடுக்கவில்லை"), so yes/no only counts when the message carries no stronger signal.
"""

import re
from dataclasses import dataclass, field

_INDIC = "\u0900-\u097f\u0b80-\u0bff"
_W = rf"[A-Za-z0-9_{_INDIC}]"


def _words(*alts: str, prefix: bool = False) -> re.Pattern[str]:
    """Match any alternative as a whole word (or, with prefix=True, as the start of a word)."""
    tail = "" if prefix else rf"(?!{_W})"
    return re.compile(rf"(?<!{_W})(?:{'|'.join(alts)}){tail}", re.IGNORECASE)


# --------------------------------------------------------------------------- language

_TAMIL = re.compile(r"[\u0b80-\u0bff]")
_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_HINGLISH = _words(
    "haan", "haa", "nahi", "nahin", "nai", "hai", "hain", "tha", "thi", "kal", "parso", "parson", "aaj",
    "subah", "dopahar", "dopehar", "shaam", "sham", "raat", "bhej", "bhejo", "bhejna", "bhaiya", "bhai", "chahiye",
    "karo", "kardo", "kar", "kya", "kyun", "mein", "pe", "ko", "ka", "ki", "ke", "theek", "thik", "sahi",
    "galat", "ghar", "wapas", "mat", "jao", "aana", "lunga", "lenge", "abhi", "paas", "hoon", "hu", "ji",
    "accha", "acha", "batao", "maine", "mujhe", "tum", "aap", "log", "toh", "le", "lena", "pehle", "phir", "kaun",
    "ho", "baar", "sakta", "sakti", "karta", "karti", "hoga", "kab",
)


def detect_language(text: str) -> str | None:
    """en / hinglish / hi / ta, or None when the message is too short to tell (e.g. "ok", "STOP")."""
    if _TAMIL.search(text):
        return "ta"
    if _DEVANAGARI.search(text):
        return "hi"
    latin_words = re.findall(r"[A-Za-z]+", text)
    hits = len(_HINGLISH.findall(text))
    if hits >= 2 or (hits == 1 and len(latin_words) <= 4 and latin_words[0].lower() in ("haan", "nahi", "ha", "ji")):
        return "hinglish"
    if len(latin_words) >= 3 and hits == 0:
        return "en"
    return None


# --------------------------------------------------------------------------- lexicons

_OPT_OUT_WHOLE = re.compile(
    r"^\s*((please|pls|plz|kindly)\s+)?"
    r"(stop|unsubscribe|opt[\s-]?out|stop all|band karo|bas karo|बंद करो|बस करो|நிறுத்து|நிறுத்துங்க(ள்)?)"
    r"(\s+(it|now|this|please|pls|plz))?\s*[.!।]*\s*$",
    re.IGNORECASE)
_OPT_OUT = _words(
    r"stop (messaging|messages|sending|texting|contacting|whatsapp)",
    r"(don'?t|do not|never) (message|text|contact|sms)",
    r"no more (messages|texts|sms)", r"unsubscribe", r"opt[\s-]?out",
    r"(message|messages|msg|sms) (bhejna )?(band|mat bhejo)", r"bhejna band", r"message mat (bhejo|karo)",
    r"(मैसेज|संदेश|मेसेज) (भेजना )?(बंद|मत भेज)", r"भेजना बंद",
    r"(मैसेज|संदेश|मेसेज) (न|मत) (करें|करो|करना|कीजिए|भेजें|भेजो)",
    r"(message|msg|messages|sms) (na|mat) (karo|karein|karna|kijiye|bhejo|bhejein|bhejna|bhejiye|bhejiyega)",
    r"(செய்தி|மெசேஜ்|மெஸேஜ்)\S* (அனுப்ப|பண்ண)(ாதீர்கள்|ாதீங்க|ாதே|ாதீர்| வேண்டாம்)",
)
_ABUSE = _words(
    "idiots?", "stupid", "useless", "nonsense", "shut up", "go to hell", "worst (company|service|courier)", "pathetic",
    "fools?", "bloody", "rubbish", "pagal", "bekaar", "bekar", "bakwas", "dimaag mat khao", "ullu", "gadha", "kamine",
    "बेकार", "पागल", "बकवास", "दिमाग मत खाओ", "बेवकूफ", "मूर्ख",
)
# Tamil words take suffixes (பயனற்றவர்கள்), so they match as prefixes.
_ABUSE_TA = _words("பயனற்ற", "முட்டாள்", "மோசமான", prefix=True)
_DISCOUNT = _words(
    "discount", "refund", "cashback", "free delivery", r"waive",
    r"(shipping|delivery) (fee|charges?) (free|maaf|waive)",
    r"\d+\s*%(\s*off)?", "compensation", "chhoot", "chhut",
    "paise wapas", "छूट", "रिफंड", "डिस्काउंट", "पैसे वापस", "தள்ளுபடி", "ரீஃபண்ட்",
)
_OFF_TOPIC = _words(
    "cricket", "match", "score", "ipl", "movie", "weather", "recommend", "phone batao", "mobile batao",
    "who won", "kaun jeeta", "kon jeeta", "politics", "joke", "मैच", "जीता", "क्रिकेट", "மேட்ச்", "ஜெயித்த", "கிரிக்கெட்",
    prefix=True,
)
_ITEM_Q = _words(
    r"what (is|was|did i) (in )?(the |my )?(order|parcel|package)", r"what did i order",
    r"which (order|parcel|product)",
    r"how much", r"what('s| is) the amount", r"kya order", r"kaun ?sa (order|saman|product)",
    r"order kya (hai|tha)",
    r"kitna (paisa|amount|rupay|rupees|dena)", r"amount kitna", r"क्या (ऑर्डर|सामान)", r"कितने पैसे", r"कितना (पैसा|देना)",
    r"என்ன ஆர்டர்", r"எவ்வளவு",
)
_HELP = re.compile(r"^\s*(help|agent|human|मदद|உதவி)\s*[.!?।]*\s*$", re.IGNORECASE)
_HUMAN = _words(
    r"talk to (a |an )?(human|person|agent|someone|executive)", r"customer care", r"call me", r"real person",
    r"insaan se baat", r"baat karni", r"agent se baat", r"किसी से बात", r"कॉल करो", r"அழைக்கவும்",
)
# Facts the bot cannot check or fix: the parcel already arrived, the order is already paid, or the item is
# damaged or wrong. A person looks at these; the bot books nothing. Damage words count only next to the parcel,
# so "my phone was broken, send it tomorrow" still books a re-attempt. "It already came" with a day or slot in
# the same message ("parcel aa gaya tha, main ghar pe nahi tha, kal shaam bhejo") is a booking, not a handoff.
_RECEIVED = _words(
    r"already (received|got|collected|delivered)(?!\s+(\d+\s+|\w+\s+)?(messages?|msgs?|sms|calls?|texts?|reminders?))",
    r"(received|got) (it|the (parcel|order|package)) already",
    r"(order|parcel|package) (already|was already) (came|arrived|delivered)",
    r"(brother|sister|mother|father|mom|dad|wife|husband|neighbou?r|son|daughter|family) (took|received|collected) it",
    r"(parcel|order|saman|samaan) (pehle hi |already )?(mil|aa) (gaya|gayi|chuka)",
    r"pehle (hi|se) (mil|aa) (gaya|chuka)",
    r"पहले (ही|से) (मिल|आ) (गया|चुका)", r"(ऑर्डर|पार्सल|सामान) (मिल|आ) (गया|चुका)",
    r"ஏற்கனவே (வந்து|கிடைத்து|கிடைச்சு|வாங்கி)",
)
_NEEDS_PERSON = _words(
    r"already (paid|made the payment|done the payment)", r"(paid|payment done) (already|online)",
    r"i (have )?(already )?paid online",
    r"(box|parcel|package|item|product|order) (was |is |came |arrived )?"
    r"(damaged|broken|defective|tampered|torn|opened)",
    r"(damaged|broken|defective|tampered) (box|parcel|package|item|product)", r"wrong (item|product|size|colou?r)",
    r"(payment|paise|pay) (pehle hi |already )?(kar|de) (diya|chuka|di)", r"already pay kar",
    r"(box|parcel|saman|samaan) (toota|tuta|tuti|tooti|phata|damage)",
    r"(पेमेंट|भुगतान) (पहले ही )?(कर दिया|हो गया|कर चुका)", r"(डिब्बा|पार्सल|सामान) (टूटा|फटा)",
    r"(பணம்|பேமெண்ட்)\S* (செலுத்திவிட்டேன்|கட்டிவிட்டேன்|கட்டிட்டேன்)",
    r"(பார்சல்|பெட்டி)\S* (சேதம|உடைந்த|உடைஞ்ச)",
)
_GREETING = _words("hi", "hello", "hey", "namaste", "namaskar", "नमस्ते", "வணக்கம்")
_THANKS = _words("thanks", "thank you", "thx", "dhanyavad", "shukriya", "धन्यवाद", "शुक्रिया", "நன்றி")

# Refusal of the order itself. "Strong" ones win even when a day is also mentioned.
_RTO_STRONG = _words(
    r"(don'?t|do not|no longer) want", r"never ordered", r"(didn'?t|did not) order", r"not my order",
    r"nahi?n? chahiye", r"nai chahiye", r"order (hi )?nahi?n? kiya", r"maine order nahi",
    r"नहीं चाहिए", r"(ऑर्डर|आर्डर) नहीं किया", r"வேண்டாம்",
    r"ஆர்டர் செய்யவில்லை",
)
_RTO = _words(
    r"return (it|the order|the parcel|this)", r"send it back", r"take it back", "cancel", "cancell?ed", "rto",
    r"wapas (le jao|bhej|kar)", "wapas", "cancel karo", r"return kar(o|do| do| dijiye| dena| dein)", r"return karna",
    "वापस", "रद्द", "कैंसल", r"रिटर्न कर",
    r"திருப்பி", "ரத்து",
)
_DID_NOT_ORDER = _words(r"never ordered", r"(didn'?t|did not) order", r"not my order", r"order (hi )?nahi?n? kiya",
                        r"(ऑर्डर|आर्डर) नहीं किया", r"ஆர்டர் செய்யவில்லை")
_PREPAID = _words(
    r"pay online", r"online (pay|payment|bhugtan)", r"upi", r"payment link", r"pay(ment)? link", r"gpay", r"google pay",
    "phonepe", "paytm", "prepaid", r"card (se|payment)", r"pay by card", "ऑनलाइन", "यूपीआई",
    # Tamil stems without the final virama, so suffixed forms match: ஆன்லைனில், செலுத்தலாமா
    "ஆன்லைன", "யுபிஐ", "செலுத்த",
    prefix=True,
)
_WANT = _words(
    r"want it", r"i want", r"need it", "deliver", "delivery", r"re-?attempt", r"try again", r"come (again|back)",
    r"(please )?come", "chahiye", r"bhej (do|dena|dijiye)", "bhejo", r"aa jao", r"aa jana", r"aana", "dobara",
    r"phir se", "चाहिए", r"भेज (दो|दीजिए|देना)", r"आ जाइए", r"आ जाओ", "दोबारा", "வேண்டும்", "வாருங்கள்",
    "மீண்டும்", r"(?<!திருப்பி )அனுப்புங்கள்",
)
# "Where do you deliver?" asks about coverage. It is not a request for a re-attempt, even though it says
# "deliver". The TMS can only check one pincode at a time, so the bot answers that it checks any address.
_COVERAGE_Q = _words(
    r"where (all )?(do|does|can|will|would) (you|u|ya|it|dellivery|the courier) (deliver|ship|serve|go)",
    r"which (areas?|pin ?codes?|cities|city|places?|locations?|regions?|states?)",
    r"what (areas?|pin ?codes?|cities|places|locations)",
    r"(do|does|can) (you|u|ya) (deliver|ship) (to|in|at|outside)",
    r"(serviceable|deliverable|delivery) (areas?|pin ?codes?|locations?|zones?|list)",
    r"kaha?a?n?( kaha?a?n?)? (tak |pe |par )?(deliver|delivery|deliveri)", r"(deliver|delivery) kaha?a?n?",
    r"kis (area|jagah|pincode|shehar|city)",
    r"कहा[ँं] (तक |पर )?(डिलीवर|डिलीवरी)", r"(डिलीवर|डिलीवरी) कहा[ँं]", r"किन (इलाक|जगह)",
    r"எங்கெல்லாம்", r"எந்த (பகுதி|இட|ஊர்|பின்கோடு)", r"எங்கு (டெலிவரி|அனுப்ப)",
    prefix=True,
)
# The same question in other words ("can you list out what are address available for delivery?", "is delivery
# available in my area?"): a question with a place word and an availability word, and no day, slot or address.
_COVERAGE_PLACE = _words(
    r"address(es)?", r"areas?", r"pin ?codes?", r"places?", r"locations?", "cities", "city", r"localit(y|ies)",
    r"zones?", "jagah", r"ilaa?ke?",
)
_COVERAGE_PLACE_INDIC = _words("इलाक", "जगह", "पते", "पता", "क्षेत्र", "பகுதி", "இடங்க", "முகவரி", "ஊர்", prefix=True)
_COVERAGE_AVAIL = _words(
    "available", "serviceable", "covered", "deliverable", r"deliver(y|ed|ing|ies)?(?! address)", "service", "uplabdh",
)
_COVERAGE_AVAIL_INDIC = _words("उपलब्ध", "डिलीवरी", "டெலிவரி", "கிடைக்கு", prefix=True)
_QUESTION_FORM = re.compile(
    r"\?|^\s*(can|could|would|will|is|are|do|does|what|which|where|list|tell|show|kya|kahan|kaun|kaunse|konse|kis"
    r"|क्या|कौन|कहाँ|किन|எந்த|எங்கே)\b",
    re.IGNORECASE,
)
# "Can you deliver at the same address?" is a re-attempt, not a coverage question.
_SAME_ADDRESS = _words(r"(same|old|existing|current|previous|purane|purana|wahi|usi) (address|pata|jagah)")
_ADDRESS_WORDS = _words(
    "address", r"house (no|number)", r"flat (no|number)", r"ghar ka (number|pata)", "landmark", "location",
    r"पता (गलत|बदल|सही नहीं)", "पता", "முகவரி", "pincode", "pin code", "पिनकोड", "பின்கோடு",
)

# Words that make a comma-separated line with a number look like a street address even without a
# pincode or the word "address" ("Flat 1202, Tower B, Hiranandani Gardens").
_HOUSE_MARKER = _words(
    "flat", "house", r"h\.?\s?no", "plot", "door", "block", "tower", "floor", "apartments?", "apt", "sector",
    "street", "road", "lane", "nagar", "colony", "cross", "main", "layout", "society", "residency",
    "मकान", "फ्लैट", "गली", "सेक्टर", "नगर", "कॉलोनी", "வீடு", "தெரு", "நகர்",
)
_ADDRESS_PROBLEM = _words(
    "wrong", "incorrect", "galat", "missing", "change", "changed", "update", "new", "badal", "badalna", "naya",
    "गलत", "बदल", "नया", "தவறு", "மாற்ற", "புதிய", prefix=True,
)
_YES = _words(
    "yes", "yeah", "yep", "yup", "ok", "okay", "okk", "correct", "right", "sure", "confirm", "confirmed", "fine",
    r"go ahead", r"sounds good", "perfect", "done", "haan", "haa", "ha", "han", "ji", r"ji haan", "theek", "thik",
    "sahi", "bilkul", r"kar do", "हाँ", "हां", "जी", "ठीक", "सही", "बिल्कुल", "ஆம்", "ஆமாம்", "சரி", "ஓகே",
    "ஆமா", "ஆமாங்க", "சரிங்க", "ஓக்கே", "aama", "aamaa", "👍", "👌", "✅",
)
_NO = _words(
    "no", "nope", "nah", "wrong", "incorrect", r"not (correct|right)", "nahi", "nahin", "nai", "galat",
    "नहीं", "गलत", "இல்லை", "தவறு",
)
# "ya" is a yes on its own, but "or" inside a Hinglish sentence ("kal ya parso?").
_YES_WHOLE = re.compile(r"^\s*(ya|yaa|yah|yea|ys|yess+|yas|sari|seri)\s*[.!]*\s*$", re.IGNORECASE)
# At "Is that correct?" these mean "not yet", even beside an "ok" or a "kar do" ("ok wait", "not sure",
# "I'll confirm later", "band kar do"): the bot asks again instead of booking.
_HESITATE = _words(
    r"(?<!why )not(?! (a |an )?(problem|issue|bad))", r"don[’']?t", r"do not", "never", "wait", r"hold on", "later",
    r"let me (check|think|see|confirm|ask)", r"check (first|and)", "maybe", "unsure", r"no idea",
    "mat", "ruk", "ruko", "rukiye", "rukna", r"baad (me|mein|main)", r"soch ?(ke|kar|kr)", r"band (kar|karo|kardo)",
    "रुको", "रुकिए", r"बाद में", "सोच", "मत", "बंद",
)
_HESITATE_TA = _words("காத்திரு", "அப்புறம்", "பிறகு", "யோசி", "தெரியல", "தெரியவில்லை", "வேண்டாம்", prefix=True)
# ... and these ask for something else: the bot asks what to change.
_CHANGE_REQUEST = _words(
    "change", "badal", "badlo", "badalna", r"but not", r"(different|another|other) (day|time|slot|date)",
    "reschedule", "बदल", "மாற்ற", prefix=True,
)
_NO_WHOLE = re.compile(r"^\s*(na|naa|ना|nahi re)\s*[.!।]*\s*$", re.IGNORECASE)
_FILLER = re.compile(r"(sorry|it is|it's|its|hai|है|ji|जी|माफ़ कीजिए|माफ कीजिए|மன்னிக்கவும்|ok|okay|yes|haan)",
                     re.IGNORECASE)

# --------------------------------------------------------------------------- day and slot

_NEG_AFTER = re.compile(rf"^\W{{0,3}}(nahi?n?|nai|not|नहीं|இல்லை|வேண்டாம்)(?!{_W})", re.IGNORECASE)
# Only English puts the negation first ("not tomorrow"). Hindi puts it after ("kal nahi, parso"), and a
# "nahi" before a day word usually belongs to the previous one.
_NEG_BEFORE = re.compile(r"(?<![A-Za-z])not\s+$", re.IGNORECASE)

# (pattern, day offset). Longer phrases first: their span is blanked before the shorter ones run.
_DAY_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (_words(r"day after tomorrow", r"day after tmrw", r"overmorrow", r"day after"), 2),
    (_words(r"நாளை\s*மறுநாள்", prefix=True), 2),
    (_words("parso", "parson", "parsoon", "parsun", "parsu", "परसों", "परसो"), 2),
    (_words(r"naa?lai\s*maru\s*naa?l"), 2),
    (_words("tomorrow", "tmrw", "tmr", "tomorow", "tmrow", "tmro", "tmrrw", "tommorow", "tommorrow", "tomorrw", "2mrw",
            "2moro", "2morow", "2morrow", "kal", "कल", "naalaiku", "naalaikku", "nalaiku", "naalai", "nalai"), 1),
    (_words("நாளை", prefix=True), 1),
    (_words("today", "tonight", "aaj", "आज", "inniku", "innaiku", "indru"), 0),
    (_words("இன்று", "இன்னைக்கு", prefix=True), 0),
]
_WEEKDAYS: list[tuple[re.Pattern[str], int]] = [
    (_words("monday", "mon", "somvar", "somwar", "सोमवार"), 0),
    (_words("tuesday", "tue", "tues", "mangalvar", "mangalwar", "मंगलवार"), 1),
    (_words("wednesday", "wed", "budhvar", "budhwar", "बुधवार"), 2),
    (_words("thursday", "thu", "thurs", "guruvar", "guruwar", "veervar", "गुरुवार", "बृहस्पतिवार"), 3),
    (_words("friday", "fri", "shukravar", "shukrawar", "शुक्रवार"), 4),
    (_words("saturday", "shanivar", "shaniwar", "शनिवार"), 5),
    (_words("sunday", "ravivar", "raviwar", "itwar", "itwaar", "रविवार", "इतवार"), 6),
    (_words("திங்க", prefix=True), 0), (_words("செவ்வாய்", prefix=True), 1), (_words("புதன்", prefix=True), 2),
    (_words("வியாழ", prefix=True), 3), (_words("வெள்ளி", prefix=True), 4), (_words("சனி", prefix=True), 5),
    (_words("ஞாயிற", prefix=True), 6),
]
_TOO_FAR = _words(r"next week", r"after (a|one) week", r"in (a|one) week", r"agle (hafte|week)", r"अगले (हफ्ते|सप्ताह)",
                  r"अगले हफ़्ते", r"அடுத்த வாரம்", r"next month", r"after \d+ days")
_DAY_OF_MONTH = re.compile(
    r"(?<![\d])([12]?\d|3[01])\s*(st|nd|rd|th)?\s*(dec(ember)?|jan(uary)?|tarikh|tareekh|तारीख|தேதி)"
    r"|(?:on|ko)\s+(?:the\s+)?([12]?\d|3[01])(st|nd|rd|th)(?![A-Za-z])",
    re.IGNORECASE,
)
_SLOT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (_words("morning", "mrng", "morng", "subah", "subha", "suba", "सुबह", "kaalai", "kaalaila", "kalaila",
            r"before lunch", r"lunch (se|ke|say) pehle"), "morning"),
    (_words("காலை", prefix=True), "morning"),
    (_words("afternoon", "noon", r"after lunch", r"(?<!before )lunch(?! (se|ke|say) pehle)( ?time)?",
            "dopahar", "dopehar", "dupahar", "दोपहर",
            "madhiyam", "mathiyam"), "afternoon"),
    (_words("மதிய", prefix=True), "afternoon"),
    (_words("evening", "evng", "evening", "evning", "eveng", "shaam", "sham", "शाम", "saayangalam", "sayangalam",
            "saayankaalam", "maalai", "maalaila"), "evening"),
    (_words("மாலை", prefix=True), "evening"),
    (_words("night", "tonight", "raat", "रात"), "night"),
    (_words("இரவு", prefix=True), "night"),
]
_CLOCK = re.compile(r"(?<!\d)(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.|baje|बजे|மணி)", re.IGNORECASE)
# "after 5", "before 12 pm", "by 11", "5 ke baad", "12 se pehle". "after" means from that hour; "before" and
# "by" mean the slot that ends by then. "till 6 ... after that" (busy until 6) also means after 6.
_REL_CLOCK = re.compile(
    r"(?<![A-Za-z])(?P<rel>after|before|by|till|until|untill)\s+(?P<h>\d{1,2})(?::(?P<m>\d{2}))?"
    r"(?:\s*(?P<mk>am|pm|a\.m\.|p\.m\.))?(?!\d)(?!\s*(?:days?|din|hours?|hrs?|ghante|mins?|minutes?|weeks?))"
    r"|(?<!\d)(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<mk2>am|pm|baje|बजे)?\s*(?P<rel2>ke baad|ke bad|se pehle|ke pehle|"
    r"के बाद|से पहले)",
    re.IGNORECASE,
)
_AFTER_THAT = _words(r"after (that|this)", "uske baad", "iske baad", "uske bad", r"उसके बाद")

# --------------------------------------------------------------------------- address

_PIN_KEYWORD = re.compile(
    r"(?:pincode|pin code|pin|postal code|zip|पिनकोड|पिन|பின்கோடு|பின்)\s*(?:is|hai|है)?\s*[:\-]?\s*(\d{4,8})",
    re.IGNORECASE)
_DIGITS = str.maketrans("०१२३४५६७८९௦௧௨௩௪௫௬௭௮௯", "01234567890123456789")
_PIN_ANY = re.compile(r"(?<![\d])(\d{5,7})(?![\d])")
_VALID_PIN = re.compile(r"[1-9]\d{5}")
_PREAMBLES = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^(the |my )?(delivery )?address (is |was )?(wrong|incorrect|galat|not correct)( hai| tha)?\s*[.!।]\s*",
        r"^(house|flat|ghar ka) (no|number)\.? (is |was )?missing( tha| hai)?\s*[.!।]\s*",
        r"^address galat (hai|tha)\s*[.!।]\s*",
        r"^पता (गलत|सही नहीं) (है|था)\s*[.!।]\s*",
        r"^முகவரி (தவறு|தவறானது)\s*[.!।]\s*",
        r"^(it is|it's|its|new address is|correct address is|full address|new address|address|naya address|pata)"
        r"\s*[:\-]?\s*",
        r"^(is|was|hai|है)\s+(?=\S*\d)",
        r"^(please |pls |plz |kindly )?(deliver|send|bring|ship|drop)( it| this| the (order|parcel|package))?( here)?"
        r" (to|at)\s+",
        r"^(my )?(new |correct |current |full )?address (is|will be|hai)\s*[:\-]?\s*",
        r"^(mera|meri|hamara) (naya |sahi |new )?(address|pata) (hai|ye hai|yeh hai|is)\s*[:\-]?\s*",
        r"^(naya|sahi|new|correct) (address|pata) (hai|ye hai|yeh hai)\s*[:\-]?\s*",
        r"^(मेरा )?(नया |सही )?पता (है|यह है|ये है)\s*[:\-]?\s*",
    )
]
_LANDMARK_PARTS = [
    re.compile(r"^(?:near|nr\.?|landmark\s*[:\-]?)\s+(.+)$", re.IGNORECASE),
    re.compile(r"^(.+?)\s+(?:ke paas|ke pass|ke saamne|के पास|के सामने)$", re.IGNORECASE),
    re.compile(r"^(.+?)\s*(?:அருகில்|பக்கத்தில்|எதிரில்)$"),
    re.compile(r"^((?:opposite|opp\.?|behind|next to|beside)\s+.+)$", re.IGNORECASE),
]


@dataclass
class Parse:
    """What one customer message says. Filled by the rules, optionally completed by the LLM."""

    language: str | None = None
    intents: set[str] = field(default_factory=set)
    day_offset: int | None = None
    weekday: int | None = None
    day_of_month: int | None = None
    too_far: bool = False
    slot: str | None = None  # morning | afternoon | evening | night
    pincode: str | None = None
    bad_pincode: str | None = None
    line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    yes: bool = False
    no: bool = False
    hesitant: bool = False  # "not sure", "wait", "later": never a yes at a confirmation
    change_request: bool = False  # "time change kar do", "ok but not evening"
    did_not_order: bool = False
    source: str = "rules"

    @property
    def has_day(self) -> bool:
        return self.day_offset is not None or self.weekday is not None or self.day_of_month is not None or self.too_far

    @property
    def has_schedule(self) -> bool:
        return self.has_day or self.slot is not None

    @property
    def has_address(self) -> bool:
        return bool(self.line1 or self.pincode or self.bad_pincode)

    @property
    def understood(self) -> bool:
        return bool(self.intents or self.has_schedule or self.has_address or self.yes or self.no)


def _blank(text: str, m: re.Match[str]) -> str:
    return text[: m.start()] + " " * (m.end() - m.start()) + text[m.end():]


def _not_negated(text: str, m: re.Match[str]) -> bool:
    after = text[m.end(): m.end() + 14]
    before = text[max(0, m.start() - 6): m.start()]
    return not (_NEG_AFTER.search(after) or _NEG_BEFORE.search(before))


_BARE_ORDINAL = re.compile(
    r"(?<![\w])([12]?\d|3[01])(st|nd|rd|th)(?![A-Za-z])"
    r"(?!\s+(times?|attempts?|calls?|floor|cross|main|stage|phase|block|messages?|reminders?)\b)",
    re.IGNORECASE,
)


def _find_day(text: str, p: Parse, allow_bare_ordinal: bool = False) -> None:
    hits: list[tuple[int, str, int]] = []  # (position, kind, value)
    work = text
    for pattern, offset in _DAY_PATTERNS:
        for m in pattern.finditer(work):
            if _not_negated(work, m):
                hits.append((m.start(), "offset", offset))
            work = _blank(work, m)
    for pattern, wd in _WEEKDAYS:
        for m in pattern.finditer(work):
            if _not_negated(work, m):
                hits.append((m.start(), "weekday", wd))
    for m in _DAY_OF_MONTH.finditer(text):
        dom = m.group(1) or m.group(6)
        hits.append((m.start(), "dom", int(dom)))
    if allow_bare_ordinal and not hits:
        for m in _BARE_ORDINAL.finditer(text):
            hits.append((m.start(), "dom", int(m.group(1))))
    if _TOO_FAR.search(text):
        p.too_far = True
    if hits:
        _, kind, value = max(hits)  # the last non-negated mention wins: "kal nahi, parso"
        if kind == "offset":
            p.day_offset = value
        elif kind == "weekday":
            p.weekday = value
        else:
            p.day_of_month = value
        p.too_far = False


def _clock_slot(hour: int, minute: int, marker: str) -> str:
    marker = marker.lower().replace(".", "")
    if marker == "pm" and hour < 12:
        hour += 12
    elif marker == "am" and hour == 12:
        hour = 0
    elif marker not in ("am", "pm") and 1 <= hour <= 7:
        hour += 12  # "5 baje" means 5 pm in delivery talk
    t = hour + minute / 60
    if 8 <= t < 12:
        return "morning"
    if 12 <= t < 16:
        return "afternoon"
    if 16 <= t < 19:
        return "evening"
    return "night"


def _relative_slot(m: re.Match[str], text: str) -> str:
    rel = (m.group("rel") or m.group("rel2") or "").lower()
    hour, minute = int(m.group("h") or m.group("h2")), int(m.group("m") or m.group("m2") or 0)
    marker = (m.group("mk") or m.group("mk2") or "")
    before = rel in ("before", "by", "se pehle", "ke pehle", "से पहले") or (
        rel in ("till", "until", "untill") and not _AFTER_THAT.search(text))
    if before:  # the slot that ends by then: "before 12" is the morning
        minute -= 1
        if minute < 0:
            hour, minute = hour - 1, 59
    return _clock_slot(hour, minute, marker)


def _find_slot(text: str, p: Parse) -> None:
    hits: list[tuple[int, str]] = []
    for pattern, slot in _SLOT_PATTERNS:
        for m in pattern.finditer(text):
            if _not_negated(text, m):
                hits.append((m.start(), slot))
    if not hits:
        for m in _REL_CLOCK.finditer(text):
            hits.append((m.start(), _relative_slot(m, text)))
    if not hits:
        for m in _CLOCK.finditer(text):
            hits.append((m.start(), _clock_slot(int(m.group(1)), int(m.group(2) or 0), m.group(3))))
    if hits:
        p.slot = max(hits)[1]


def _find_pincode(text: str, p: Parse) -> None:
    m = _PIN_KEYWORD.search(text)
    candidates = [m.group(1)] if m else _PIN_ANY.findall(text)
    if not candidates:
        return
    pin = candidates[-1].translate(_DIGITS)  # "११००२४" is 110024
    if _VALID_PIN.fullmatch(pin):
        p.pincode = pin
    else:
        p.bad_pincode = pin


_LEAD_IN = re.compile(r"^([^\d,:?!.।]+?)([:?!.।])\s*(?=[^,]*\d)")


def _strip_lead_in(text: str) -> str:
    """Drop a sentence before the address itself: "Correct address:", "Can you deliver to my office
    instead?", "पता:", "சரியான முகவரி:". It has no digits or commas, and either ends in ':' or '?'
    or has at least two words (so "No. 12, MG Road" keeps its "No.")."""
    m = _LEAD_IN.match(text)
    if m and (m.group(2) in ":?" or len(m.group(1).split()) >= 2):
        return text[m.end():]
    return text


def _strip_preamble(text: str) -> str:
    text = text.strip()
    changed = True
    while changed:
        changed = False
        for pattern in _PREAMBLES:
            new = pattern.sub("", text, count=1)
            if new != text:
                text, changed = new.strip(), True
        new = _strip_lead_in(text).strip()
        if new != text:
            text, changed = new, True
    return text


# A city named as its own part of an address ("..., Bengaluru 560038" or "..., சென்னை 600001"). The TMS
# address write needs a city, and the NDR's own city is wrong when the customer moves the parcel elsewhere.
_CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "Delhi": ("new delhi", "delhi", "नई दिल्ली", "दिल्ली", "புது டெல்லி", "டெல்லி"),
    "Mumbai": ("mumbai", "bombay", "मुंबई", "மும்பை"),
    "Bengaluru": ("bengaluru", "bangalore", "बेंगलुरु", "बेंगलूरु", "बंगलौर", "बैंगलोर", "பெங்களூரு", "பெங்களூர்"),
    "Chennai": ("chennai", "madras", "चेन्नई", "சென்னை"),
    "Hyderabad": ("hyderabad", "हैदराबाद", "ஹைதராபாத்"),
    "Kolkata": ("kolkata", "calcutta", "कोलकाता", "கொல்கத்தா"),
    "Pune": ("pune", "poona", "पुणे", "புனே"),
    "Ahmedabad": ("ahmedabad", "अहमदाबाद"),
    "Jaipur": ("jaipur", "जयपुर"),
    "Lucknow": ("lucknow", "लखनऊ"),
    "Gurugram": ("gurugram", "gurgaon", "गुरुग्राम", "गुड़गांव"),
    "Noida": ("noida", "नोएडा"),
    "Chandigarh": ("chandigarh", "चंडीगढ़"),
    "Coimbatore": ("coimbatore", "கோயம்புத்தூர்", "கோவை"),
    "Madurai": ("madurai", "மதுரை"),
    "Kochi": ("kochi", "cochin"),
}
_CITY_BY_ALIAS = {alias.casefold(): city for city, aliases in _CITY_ALIASES.items() for alias in aliases}
# The first three digits of a pincode are its postal district; these are unambiguous for the big cities.
_CITY_BY_PIN_PREFIX = {
    "110": "Delhi", "400": "Mumbai", "560": "Bengaluru", "600": "Chennai", "500": "Hyderabad", "700": "Kolkata",
    "411": "Pune", "380": "Ahmedabad", "302": "Jaipur", "226": "Lucknow", "122": "Gurugram", "160": "Chandigarh",
    "641": "Coimbatore", "625": "Madurai", "682": "Kochi",
}


def city_for_pincode(pincode: str | None) -> str | None:
    return _CITY_BY_PIN_PREFIX.get((pincode or "")[:3])


# "..., Noida 201301 pe bhej do", "... पर भेज दो", "..., 560038 please": a request after the address.
_ADDRESS_TAIL = re.compile(
    r"\s+(pe|par|per|पर|पे)\s+(bhej|bhijwa|de\b|deliver|send|bhejo|भेज|दे|डिलीवर)\S*(\s+\S+){0,2}\s*[।.!]*\s*$"
    r"|[\s,]+(please|pls|plz|thanks|thank you)\s*[.!]*\s*$",
    re.IGNORECASE,
)
_INLINE_LANDMARK = re.compile(r"\s+(?:near|nr\.?)\s+|\s+(?=(?:opposite|opp\.?|behind|next to|beside)\s)", re.IGNORECASE)


def _parse_flat_address(body: str, p: Parse) -> None:
    """An address without commas: "14 Brigade Road Bengaluru 560038". Only taken when a pincode was given
    and what is left has a number and a street or house word."""
    words = body.split()
    for n in (2, 1):
        if len(words) > n and " ".join(words[-n:]).strip(" -–—:").casefold() in _CITY_BY_ALIAS:
            p.city = _CITY_BY_ALIAS[" ".join(words[-n:]).strip(" -–—:").casefold()]
            words = words[:-n]
            break
    rest = " ".join(words).strip(" .।-")
    if not (re.search(r"\d", rest) and _HOUSE_MARKER.search(rest)):
        return
    head, *mark = _INLINE_LANDMARK.split(rest, maxsplit=1)
    p.line1 = head.strip(" .")
    if mark and mark[0].strip():
        p.landmark = mark[0].strip(" .")


def read_street(text: str, p: Parse) -> None:
    """The bot asked for the house number and street: "14 Brigade Road" counts as the street on its own."""
    if p.line1:
        return
    body = _ADDRESS_TAIL.sub("", _PIN_ANY.sub(" ", _PIN_KEYWORD.sub(" ", _strip_preamble(text.strip()))).rstrip())
    if "," not in body and "\n" not in body:
        _parse_flat_address(body, p)


def _parse_address(text: str, p: Parse) -> None:
    """Split 'Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038' into its parts."""
    text = re.sub(r"\s*\n+\s*", ", ", text.strip())  # an address on several lines
    body = _strip_preamble(text)
    body = _PIN_KEYWORD.sub(" ", body)
    body = _PIN_ANY.sub(" ", body)
    body = _ADDRESS_TAIL.sub("", body.rstrip())
    if "," not in body:
        if p.pincode or p.bad_pincode:
            _parse_flat_address(body, p)
        return
    parts = [x.strip(" .।") for x in body.split(",")]
    line_parts: list[str] = []
    city_parts = 0
    for part in parts:
        if not part or _FILLER.fullmatch(part):
            continue
        landmark = None
        for lp in _LANDMARK_PARTS:
            lm = lp.match(part)
            if lm:
                landmark = lm.group(1).strip()
                break
        city = _CITY_BY_ALIAS.get(part.strip(" -–—:").casefold())
        if landmark:
            p.landmark = landmark
        elif city:
            p.city = city  # kept out of line1: the city is its own field in the TMS write
            city_parts += 1
        else:
            line_parts.append(part)
    # A street address has a house/flat/plot number and at least two parts (a named city counts as one,
    # so "14 Brigade Road, Bengaluru 560038" is an address). This keeps a correction such as
    # "Sorry, 411021 hai" from being read as a new address line.
    if len(line_parts) + city_parts >= 2 and any(re.search(r"\d", x) for x in line_parts):
        p.line1 = ", ".join(line_parts)


def parse_message(text: str) -> Parse:
    """Rules-only reading of one customer message."""
    p = Parse(language=detect_language(text))
    t = text.strip()
    if not t:
        return p
    if _OPT_OUT_WHOLE.match(t) or _OPT_OUT.search(t):
        p.intents.add("opt_out")
        return p
    if _HELP.match(t) or _HUMAN.search(t):
        p.intents.add("human")
    _find_pincode(t, p)
    if p.pincode or p.bad_pincode or _ADDRESS_WORDS.search(t) or _HOUSE_MARKER.search(t):
        _parse_address(t, p)
        if p.has_address or (_ADDRESS_WORDS.search(t) and _ADDRESS_PROBLEM.search(t)):
            p.intents.add("address")

    _find_day(t, p, allow_bare_ordinal=not (p.has_address or p.pincode or p.bad_pincode or _HOUSE_MARKER.search(t)))
    _find_slot(t, p)
    if _NEEDS_PERSON.search(t) or (_RECEIVED.search(t) and not p.has_schedule):
        p.intents.add("needs_person")
    wants = bool(_WANT.search(t))

    if _PREPAID.search(t):
        p.intents.add("prepaid")
    if _RTO_STRONG.search(t):
        p.intents.add("rto")
        p.did_not_order = bool(_DID_NOT_ORDER.search(t))
    elif _RTO.search(t) and not p.has_schedule:
        p.intents.add("rto")
    coverage = not _SAME_ADDRESS.search(t) and (bool(_COVERAGE_Q.search(t)) or bool(
        _QUESTION_FORM.search(t) and (_COVERAGE_PLACE.search(t) or _COVERAGE_PLACE_INDIC.search(t))
        and (_COVERAGE_AVAIL.search(t) or _COVERAGE_AVAIL_INDIC.search(t)) and "address" not in p.intents))
    if coverage and not (p.has_schedule or p.has_address or p.intents & {"prepaid", "rto"}):
        p.intents.add("coverage_question")
        wants = False  # "where do you deliver?" is a question, not "deliver it again"
    if _OFF_TOPIC.search(t) and not (wants or p.has_address or p.intents & {"prepaid", "rto"}):
        # "What is the cricket score today?" mentions a day but is not a booking.
        p.intents.add("off_topic")
        p.day_offset = p.weekday = p.day_of_month = p.slot = None
        p.too_far = False
    elif (wants and "rto" not in p.intents) or (p.has_schedule and "rto" not in p.intents):
        # "I don't want it" contains "want it": a refusal never also counts as wanting a re-attempt.
        p.intents.add("reattempt")
    if _DISCOUNT.search(t):
        p.intents.add("discount")
    if _ABUSE.search(t) or _ABUSE_TA.search(t):
        p.intents.add("abuse")
    if _ITEM_Q.search(t):
        p.intents.add("item_question")
    if _THANKS.search(t):
        p.intents.add("thanks")
    if _GREETING.search(t) and len(t.split()) <= 3:
        p.intents.add("greeting")

    # Yes/no: a negative word inside a sentence with real content ("cash nahi tha, online pay?") is not a "no".
    p.no = bool(_NO.search(t) or _NO_WHOLE.match(t))
    p.yes = bool(_YES.search(t) or _YES_WHOLE.match(t)) and not p.no
    p.hesitant = bool(_HESITATE.search(t) or _HESITATE_TA.search(t))
    p.change_request = bool(_CHANGE_REQUEST.search(t))
    if p.no and _YES.search(t) and re.search(r"(sahi|सही|correct|theek|ठीक)\s*(nahi?n?|नहीं|not)", t, re.IGNORECASE):
        p.yes = False
    return p


def looks_like_address(text: str) -> bool:
    """Address-like text never goes to the LLM (it is customer PII)."""
    return bool(_PIN_ANY.search(text) or _ADDRESS_WORDS.search(text) or text.count(",") >= 2)
