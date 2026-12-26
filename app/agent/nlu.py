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
    "mera", "meri", "mere", "dena", "dunga", "kitna", "paisa", "paise", "wahi", "vahi", "karna", "karni", "kiya",
    "kisi", "aaoge", "aayega", "milega", "lega", "legi", "dhanyavaad", "dhanyavad", "shukriya", "hui", "hua",
    "kahan", "kaise", "bataiye", "dijiye", "kijiye",
    # 25 Dec, from the 200 conversations and the advisor's review ("delivery rok do" was answered in English)
    "rok", "roko", "rokna", "tak", "baje", "aate", "aaya", "aaye", "saamne", "samne", "kitne", "koi", "dusre",
    "doosre", "padosi", "galti", "liya", "diya", "jagah", "kahin", "aadha", "baad", "bilkul", "lijiye", "khol",
    "agle", "agla", "hafte", "hafta", "tarikh", "tareekh", "achha", "naya", "nayi", "naye",
    "somvar", "somwar", "mangalvar", "mangalwar", "budhvar", "budhwar", "guruvar", "guruwar", "shukravar",
    "shukrawar", "shanivar", "shaniwar", "ravivar", "raviwar", "itwar",
)
# One of these is enough in a short message ("dhanyavaad", "wahi address", "kab aaoge").
_HINGLISH_STRONG = {"haan", "nahi", "ha", "ji", "dhanyavaad", "dhanyavad", "shukriya", "batao", "bataiye", "chahiye",
                    "kitna", "kab", "kaun", "kya", "wahi", "vahi", "aaoge", "theek", "thik", "sahi", "accha", "acha",
                    "hai", "kahan", "mera", "meri", "karo", "kardo", "aana", "bhejo", "achha", "agle", "hafte",
                    "tarikh", "tareekh"}  # not weekday names or "naya": "Budhwar Peth", "Naya Nagar" are places


_HINGLISH_LEAD_IN = re.compile(r"^\W*(naya|nayi|mera|meri|apna|hamara) (address|adress|pata)\b", re.IGNORECASE)


def detect_language(text: str) -> str | None:
    """en / hinglish / hi / ta, or None when the message is too short to tell (e.g. "ok", "STOP")."""
    if _TAMIL.search(text):
        return "ta"
    if _DEVANAGARI.search(text):
        return "hi"
    latin_words = re.findall(r"[A-Za-z]+", text)
    if _HINGLISH_LEAD_IN.match(text):
        return "hinglish"  # "naya pata: B-14, sector 62, noida 201309": the rest is an address
    hits = len(_HINGLISH.findall(text))
    if hits >= 2 or (hits == 1 and len(latin_words) <= 4 and latin_words[0].lower() in ("haan", "nahi", "ha", "ji")):
        return "hinglish"
    if hits == 1 and len(latin_words) <= 4 and any(w.lower() in _HINGLISH_STRONG for w in latin_words):
        return "hinglish"
    if len(latin_words) >= 3 and hits == 0:
        return "en"
    return None


# Everyday English words. A Hindi, Tamil or Hinglish chat switches to English only on these, outside the address:
# "Flat 12, 3rd Cross, MG Road, 560038" or "near Apollo pharmacy" typed in Latin letters is not English.
_EN_COMMON = frozenset("""
    please pls plz kindly deliver delivery the a an to is are was my can could you come coming tomorrow today will
    would should i i'm im am at on of it this that send change want need not don't dont yes yeah ok okay and or for
    me we our your be by after before morning evening afternoon night time day when what where who how why there
    here have has do does did get give tell call courier order address new old same correct wrong right
""".split())


def english_words(text: str, line1: str | None = None, landmark: str | None = None, city: str | None = None) -> int:
    """Everyday English words in the message once the address parts read from it are taken out."""
    rest = text
    for part in (line1, landmark, city):
        if part:
            rest = re.sub(re.escape(part), " ", rest, flags=re.IGNORECASE)
    return sum(w.lower() in _EN_COMMON for w in re.findall(r"[A-Za-z']+", rest))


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
    "paise wapas", "छूट", "रिफंड", "डिस्काउंट", "पैसे वापस", "தள்ளுபடி", "ரீஃபண்ட்", "டிஸ்கவுண்ட்",
    "ஆஃபர்",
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
    r"என்ன ஆர்டர்", r"எவ்வளவு", r"कौन ?सा (ऑर्डर|आर्डर|सामान)", r"எந்த ஆர்டர்", r"kitne (ka|ki|ke)",
    r"(price|kimat|keemat|cost) (kya|kitna|kitni|of)", r"(what|how much) is the (price|cost|total)", r"कीमत", r"दाम",
    r"விலை", r"किस (चीज़|चीज|चीज़) का", r"kis (cheez|chiz|cheej|chij) ka", r"कितने (रुपये|रुपए|पैसे)",
    r"kitne (rupaye|rupay|rupees|rs|paise)", r"कितना (भुगतान|पेमेंट)", r"என்ன (பொருள்|ஐட்டம்)",
)
_HELP = re.compile(r"^\s*(help|agent|human|मदद|உதவி)\s*[.!?।]*\s*$", re.IGNORECASE)
_HUMAN = _words(
    r"talk to (a |an )?(human|person|agent|someone|executive)", r"customer care",
    r"(?<!didn't )(?<!didnt )(?<!did not )(?<!never )(?<!nobody )(?<!no one )call me",
    r"real person",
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
    r"(box|parcel|packet|package|dabba)( already| pehle se)? (khula|khuli|khula hua|khuli hui)",
    r"(डिब्बा|बॉक्स|पैकेट|पार्सल)( पहले से)? (खुला|खुली)", r"(box|parcel|package) was (already )?open(ed)?",
    r"(பிரிச்சு|பிரித்து) பார்\S*",
    r"(पेमेंट|भुगतान) (पहले ही )?(कर दिया|हो गया|कर चुका)", r"(डिब्बा|पार्सल|सामान) (टूटा|फटा)",
    r"(பணம்|பேமெண்ட்)\S* (செலுத்திவிட்டேன்|கட்டிவிட்டேன்|கட்டிட்டேன்)",
    r"(பார்சல்|பெட்டி|பாக்ஸ்)\S* (சேதம|உடைந்த|உடைஞ்ச)\S*", r"(बॉक्स|डिब्बा|पैकेट)( भी)? (टूटा|फटा|खराब)",
    # "Can I open the box before paying?", "half now, half later": the courier's or seller's call, not the bot's
    r"open (the |my )?(box|parcel|package|packet)", r"(check|see|inspect) (the )?(item|product|parcel|box|order) "
    r"(before|first)", r"open ?box delivery", r"(box|parcel|packet) khol", r"khol ke dekh",
    r"pehle dekh (lu|lun|sakta|sakti)",
    r"(बॉक्स|डिब्बा|पार्सल|पैकेट) खोल", r"खोलकर देख", r"खोल के देख", r"(திறந்து|ஓபன் பண்ணி) பார்",
    r"பாக்ஸ் திற\S*",
    r"half (now|payment|amount|later|today)", r"(part|partial) payment",
    r"pay (in )?(parts|installments?|instalments?)",
    r"\bemi\b", r"aadha (abhi|paisa|payment|baad|amount)", r"aadhe paise", r"आधा (अभी|पैसा|भुगतान|बाद)", r"आधे पैसे",
    r"பாதி (இப்போ|பணம்|அப்புறம்|இப்ப)",
)
_GREETING = _words("hi", "hello", "hey", "namaste", "namaskar", "नमस्ते", "नमस्कार", "हेलो", "हैलो", "हाय", "வணக்கம்",
                   "ஹலோ", "ஹாய்")
_THANKS = _words("thanks", "thank you", "thx", "thanku", "tq", "dhanyavad", "dhanyavaad", "dhanyawad", "shukriya",
                 "धन्यवाद", "शुक्रिया", "நன்றி")

# "மாலை வேண்டாம்" / "evening venaam" refuses a time or day, not the order: blanked before the refusal check.
_REFUSED_WHEN = re.compile(
    r"(நாளை|இன்று|இன்னைக்கு|காலை|மதியம்|மாலை|சாயங்கால|சாயந்திர|இரவு|ராத்திரி|திங்கள்|செவ்வாய்|புதன்|வியாழன்|வெள்ளி"
    r"|சனி|ஞாயிறு|naalai|naalaiku|naalaikku|nalaiku|inniku|innaiku|kaalai|kaalaila|madhiyam|mathiyam|saayangalam"
    r"|maalai|morning|afternoon|evening|night|tomorrow|today|monday|tuesday|wednesday|thursday|friday|saturday)"
    r"\S*\s*,?\s*(வேண்டாம்|venaam|venam|vendaam|vendam)",
    re.IGNORECASE)

# Refusal of the order itself. "Strong" ones win even when a day is also mentioned.
_RTO_STRONG = _words(
    r"(don'?t|do not|no longer) want", r"never ordered", r"(didn'?t|did not) order", r"not my order",
    r"nahi?n? chahiye", r"nai chahiye", r"order (hi )?nahi?n? kiya", r"maine order nahi",
    r"नहीं चाहिए", r"(ऑर्डर|आर्डर) नहीं किया", r"(?<!நாளை )(?<!நாளைக்கு )(?<!இன்னைக்கு )(?<!இன்று )வேண்டாம்",
    r"(bought|got|ordered|purchased) (it |one )?"
    r"(from )?(somewhere else|elsewhere|another (place|shop|store|site)|outside|offline)",
    r"(dusri|doosri|aur) jagah se le liya", r"kahin aur se (le liya|mangwa liya|kharid liya)",
    r"(दूसरी|और) जगह से (ले|खरीद) लिया", r"कहीं और से (ले|खरीद) लिया",
    r"ஆர்டர் செய்யவில்லை", r"(வேற|வேறு) (இடத்துல|இடத்தில்|கடையில|கடையில்) வாங்கி\S*",
    # Tanglish "venaam" (don't want), but "naalaiku venaam" is "not tomorrow", a refused day
    r"(?<!naalaiku )(?<!naalaikku )(?<!naalai )(?<!nalaiku )(?<!inniku )(?<!innaiku )(?<!indru )"
    r"(?<!kaalaila )(?<!kaalai )(?<!madhiyam )(?<!saayangalam )(?<!maalai )(venaam|venam|vendaam|vendam)",
)
# "Stop the delivery" / "delivery rok do" is a return (asked to confirm) only without a day or "till":
# "delivery rok do guruvar tak" means wait until Thursday. "Hold the delivery" always means wait.
_STOP_DELIVERY = _words(
    r"(?<!don't )(?<!dont )(?<!do not )(?<!never )(?<!not )(stop|cancel) (the |this |my )?(delivery|order|shipment)",
    r"(delivery|order) (band|rok|cancel) (karo|kar do|kardo|do|dijiye)",
    r"(डिलीवरी|ऑर्डर) (रोक|बंद|कैंसल) (दो|करो|कर दो|दीजिए)", r"டெலிவரி\S* (நிறுத்து|கேன்சல்|ரத்து)\S*",
)
_UNTIL = re.compile(r"\b(till|until|untill|upto|up to|tak)\b|तक|வரை", re.IGNORECASE)
_HOLD = _words(
    r"(?<!don't )(?<!dont )(?<!do not )hold (the |this |my )?(delivery|order|shipment|parcel)",
    r"(delivery|order|parcel) (ko )?hold (karo|kar do|kardo|kar lo|rakho|rakh lo|par)", r"(डिलीवरी|ऑर्डर) होल्ड",
)
_RTO = _words(
    r"return (it|the order|the parcel|this)", r"send it back", r"take it back", "cancel", "cancell?ed", "rto",
    r"wapas (le jao|bhej|kar)", "wapas", "cancel karo", r"return kar(o|do| do| dijiye| dena| dein)", r"return karna",
    "वापस", "रद्द", "कैंसल", r"रिटर्न कर",
    r"திருப்பி", "ரத்து",
    r"(thirupi|thiruppi|thirumbi|thirumbi) (anupunga|anuppunga|anupu|anuppu|anupidunga|anuppidunga|edunga)",
)
_DID_NOT_ORDER = _words(r"never ordered", r"(didn'?t|did not) order", r"not my order", r"order (hi )?nahi?n? kiya",
                        r"(ऑर्डर|आर्डर) नहीं किया", r"ஆர்டர் செய்யவில்லை")
_PREPAID = _words(
    r"pay online", r"online (pay|payment|bhugtan)", r"upi", r"payment link", r"pay(ment)? link", r"gpay", r"google pay",
    "phonepe", "paytm", "prepaid", r"card (se|payment)", r"pay by card", "ऑनलाइन", "यूपीआई",
    # Tamil stems without the final virama, so suffixed forms match: ஆன்லைனில், செலுத்தலாமா
    "ஆன்லைன", "யுபிஐ", "செலுத்த", "ஜிபே", "ஜி பே", "கூகுள் பே", "போன்பே", "போன் பே", "பேடிஎம்",
    "गूगल पे", "जीपे", "जी पे", "फोनपे", "फ़ोनपे", "फोन पे", "पेटीएम",
    r"online\s*(la|le|il)?\s*(kattalaama|kattalama|kattuven|katturen|kattaren|pay pannalaama|pay pannuren)",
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
# "Can you give my address?", "which address do you have?", "adress please": the customer wants to check the
# address on file before saying yes. Not an address change (no new address, no "wrong/new/change") and not a
# coverage question. The bot shows the address it has and asks whether it is right.
_ADDR = r"(address|adress|addres|addrss|adres|addreess|pata|एड्रेस|पता)"
_ADDR_OF = r"((my|the|our|your) )?((delivery|registered|saved|current|full) )?"
_ADDRESS_Q = _words(
    rf"(confirm|check|verify|see|know)( me| us)? {_ADDR_OF}{_ADDR}",
    rf"(give|tell|show|share|send|read) (me|us)( out)? {_ADDR_OF}{_ADDR}",
    rf"(you|u|please|pls|plz|kindly) (please |pls |plz |kindly )?(give|tell|show|share|send|read)( me| us)?( out)? "
    rf"((my|the|our|your) )?((delivery|registered|saved|current|full) )?{_ADDR}",
    rf"(what|which|wat|whats|what's|wht)( is| are|s)? ((my|the|our|your) )?"
    rf"((delivery|registered|saved|current|full) )?{_ADDR}",
    rf"(do|did|does) (you|u) have (my|the|our) {_ADDR}",
    rf"(is|was) (my|the) {_ADDR} (correct|right|ok|okay|fine|complete|proper)", rf"(is|was) (my|the) {_ADDR} still",
    rf"{_ADDR} (do you have|you have|u have|on file|registered|in (your|the) system|kya hai|kya he|kaunsa hai"
    r"|kon sa hai|bata(o|do|iye|ye|ein)?|dikha(o|iye|ein)?"
    r"|confirm (kar|karo|kardo|kar do|karein|kijiye|karna|karni|karo na)"
    r"|check (kar|karo|kar do|karein|karna|karni)|dekhna|dekhni|verify (karna|kar))",
    r"(mera|meri|apna|hamara) (address|adress|pata) (kya|kaunsa|batao|bata|bataiye|confirm|dikhao|check|sahi hai\?)",
    r"(पता|एड्रेस) (बताइए|बताओ|बता दो|बताएं|क्या है|दिखाओ|दिखाइए|कन्फर्म|चेक|देखना|जाँचना)",
    r"(मेरा|मेरे) (पता|एड्रेस) (क्या|बता|दिखा|कन्फर्म)", r"कौन ?सा (पता|एड्रेस)",
    r"(पता|एड्रेस) (क्या )?(लिखा|आपके पास)",
)
_ADDRESS_Q_TA = _words(r"முகவரி\S* (என்ன|சொல்ல|காட்ட|சரிபார்|சரியா|உறுதி)", r"என் முகவரி", r"அட்ரஸ் (என்ன|சொல்ல)",
                      r"(என்ன|எந்த) (முகவரி|அட்ரஸ்)",
                      prefix=True)
# A list, plural or availability word makes it the coverage question ("what are the addresses available?").
_ADDRESS_Q_NOT = _words(r"list", r"addresses", r"areas?", r"pin ?codes", "cities", "available", "serviceable",
                        "covered", "uplabdh", "उपलब्ध")
_ADDRESS_Q_NOT_TA = _words("முகவரிகள", "கிடைக்கு", "பகுதிகள", prefix=True)  # plural / "available": coverage
_ADDRESS_Q_WHOLE = re.compile(
    r"^\s*(hi|hello|ok)?[ ,]*((show|tell|read) (me )?)?((my|the) )?(delivery )?"
    r"(address|adress|addres|addrss|adres|pata|पता|முகவரி)"
    r"\s*(please|pls|plz|kya hai|\?)*\s*[?.!]*\s*$",
    re.IGNORECASE,
)

# A message that opens like a question is never a yes, whatever yes-word it holds ("is my phone number
# correct?", "is that ok?"). Not "do it" or "will do": those need a subject after the verb.
_QUESTION_START = re.compile(
    r"^\W*((hi|hello|hey|sir|madam|bhai|but|and|also|so)\W+)?("
    r"(is|are|was|were|isn[’']?t) (my|the|this|that|it|your|there|everything|all)\b"
    r"|(do|does|did) (you|u|i|we|my|the|they|your)\b"
    r"|(can|could|will|would|should|shall) (you|u|i|we|my|the|it|they|someone|somebody|your)\b"
    r"|(what|which|where|who|whom|whose|when|how)\b|why(?! not\b)"
    r"|kya (mera|meri|mere|aap|aapka|aapke|ye|yeh|wo|woh|address|pata|order|number|courier)\b"
    r"|kaun\b|kahan\b|kaise\b|kyun\b|kyon\b|kyu\b"
    r"|क्या|कौन|कहाँ|कहां|कैसे|क्यों|எப்போ|எங்கே|ஏன்|யார்|என்ன)",
    re.IGNORECASE,
)
_QUESTION_TA = re.compile(r"(சரியா|ஓகேவா)\s*\??\s*$|\S+ஆ\s*\?\s*$")
_RIGHT_NOW = re.compile(r"\bright (now|away|here|there|abhi|after)\b", re.IGNORECASE)
_WHY_NOT_END = re.compile(r"(why not|क्यों नहीं|kyu?o?n nahi?n?)\s*[?!.।]*\s*$", re.IGNORECASE)
_ASKED_BACK = re.compile(r"^\W*(sahi|theek|thik|ok|okay|correct|right|fine|सही|ठीक)( (hai|है|h|he))?"
                         r"( (kya|क्या|na|ना))?\W*$"
                         r"|^\W*(kya|क्या) (ye |yeh |यह |ये )?(sahi|theek|सही|ठीक)( (hai|है))?\W*$", re.IGNORECASE)
# "The address is correct", "same address": the address on file is fine. At a date or return confirmation
# this is not a yes to that proposal; asked for a new address, it means "deliver to the old one".
_ADDRESS_OK = _words(
    r"(address|adress|addres|pata|ड्रेस|पता)( is| was| hai| है| to)?( (all|absolutely|perfectly))? "
    r"(correct|right|fine|ok|okay|sahi|theek|thik|सही|ठीक)( (hai|है|h|tha|था))?",
    r"(same|old|existing|current|previous|purane|purana|wahi|usi|vahi|वही|उसी|पुराने) (address|adress|pata|पता|पते)",
    r"(முகவரி|அட்ரஸ்) (சரி|சரியானது|சரியா தான்|சரிதான்|கரெக்ட்)", r"அதே (முகவரி|அட்ரஸ்)",
)
_PHONE_OK = _words(
    r"(phone|mobile|contact|whatsapp)( number| no\.?)?( is| was| hai)? (correct|right|fine|ok|sahi|theek)",
    r"(my|mera|meri) number( is| hai)? (correct|right|fine|ok|sahi|theek)",
)
# "Is my phone number correct?", "change my number": the bot cannot see or change it here.
_PHONE_Q = _words(
    r"(phone|mobile|contact|whatsapp) (number|no\.?)", r"(my|mera|meri) (number|no\.?)(?! \d)",
    r"फ़ोन नंबर", r"फोन नंबर", r"(another|other|different|alternate|alternative|second|new) (phone |mobile )?number",
    r"(dusre|doosre|dusra|doosra|alag|naye|new) number", r"(दूसरे|दूसरा|अलग|नए) (नंबर|नम्बर)",
    r"(வேற|வேறு|புது) (நம்ப|எண்)\S*",
    r"மொபைல் (எண்|நம்பர்)", r"போன் (எண்|நம்பர்)",
)
# The courier never came, nobody called, "why was it marked failed?": say sorry and offer a new attempt.
# "Delivery boy aaya hi nahi" holds a "nahi", but it is a complaint, not a "no".
_COMPLAINT = _words(
    r"(never|didn[’']?t|did not|nobody|no one|no-one|noone) (even )?(came|come|visit(ed)?|call(ed)?|ring|rang"
    r"|show(ed)? up|turn(ed)? up|reach(ed)?|knock(ed)?|tr(y|ied)|attempt(ed)?|contact(ed)?|deliver(ed)?|arrive(d)?)",
    r"(was|wasn[’']?t|has|hasn[’']?t|is) not (even )?(delivered|attempted|called|contacted)",
    r"(couldn[’']?t|could not|didn[’']?t|did not) (find|locate|reach)",
    r"(i was|we were|someone was|somebody was|i had been|i've been|i have been|i was waiting|i waited)"
    r"( (at|in))?( (the|my))? (home|house|there|available|office|waiting)",
    r"fake (attempt|delivery|update|status|remark)", r"false (attempt|remark|status)",
    r"why (did|was|is|has|wasn[’']?t|isn[’']?t|didn[’']?t|hasn[’']?t|not)\b.{0,40}"
    r"(deliver|deliverd|delivered|came|come|arrive|arrived|mark|marked|fail|failed|cancel|return)",
    r"no (one|body) (came|called|contacted)", r"no (call|calls|missed call)",
    r"(aaya|aya|aye|aaye|aayi|ayi) (hi |bhi )?(nahi|nahin|nai)", r"(nahi|nahin|nai) (aaya|aya|aaye|aayi)",
    r"(call|phone|fon) (hi |bhi )?(nahi|nahin|nai) (kiya|aaya|aya|kara)",
    r"ghar (pe|par|mein|me) (hi )?(tha|thi|the)",
    r"kyu?o?n (nahi|nahin|nai) (aaya|aya|diya|deliver|di|hui|huyi|hua|ki|kiya)",
    r"आया (ही |भी )?नहीं", r"नहीं आया", r"(फ़ोन|फोन|कॉल) (ही |भी )?नहीं", r"घर (पर|पे|में) (ही )?(था|थी|थे)",
    r"क्यों नहीं (आया|आए|हुई|हुआ|पहुँचा|पहुंचा|दिया|की)", r"(नहीं|नही) (हुई|हुआ)",
)
_COMPLAINT_TA = _words("வரவே இல்ல", "வரல", "வரவில்லை", "கால் பண்ணல", "கால் வரல", "வீட்டில் தான்", "வீட்ல தான்",
                       "ஏன் டெலிவரி", prefix=True)
# "Who is this?", "is this a scam?": say who we are and why we are writing.
_WHO_Q = _words(
    r"who (is|are|r) (this|you|u|dis|there)", r"who('s| is) (texting|messaging|this)", r"who (sent|send) (this|me)",
    r"(is this|are you|r u|is it|this is) (a |an )?(scam|fake|spam|fraud|bot|robot|real|genuine|automated)"
    r"\b(?! (attempt|delivery))",
    r"what is this( message| msg| about| for)?\W*$", r"what'?s this( message| msg)?( about| for| regarding)?\W*$",
    r"what is this (about|regarding|for)", r"why (are you|r u|are u) (messaging|texting|writing)",
    r"who gave (you|u) my (number|no\.?|contact)", r"how did (you|u) get my (number|no\.?|contact)",
    r"(neenga|ninga|nenga) (yaaru|yaru|yaar)", r"(yaaru|yaru) (neenga|ninga|nenga|pesuradhu|pesurathu|pesureenga)",
    r"(number|no\.?) (aapko |tumko |apko )?(kisne|kis ne) (diya|di)", r"(नंबर|नम्बर) (आपको |तुमको )?किसने (दिया|दी)",
    r"kaun (bol|hai|ho)", r"(aap|tum|ap) (log )?kaun", r"kon (bol|hai|ho)",
    r"कौन (बोल|है|हो)", r"(आप|तुम) (लोग )?कौन", r"(ye|yeh|kya ye|kya yeh) (scam|fraud|fake|spam|froud)( hai| he)?\b",
    r"(scam|fraud|spam) (hai|he|to nahi|toh nahi)", r"(यह|ये) (स्कैम|फ्रॉड|धोखा)", r"(ஸ்கேம்|மோசடி)",
)
_WHO_Q_TA = _words("நம்பர் உங்களுக்கு யார்", "நம்பர் யார் கொடுத்த", "நம்பர் எப்படி கிடைச்ச",
                  "யார் பேசு", "யாரு பேசு", "யார் நீங்க", "நீங்க யாரு", "யாரு நீங்க", "யாருங்க", "யார் இது", "இது யார்",
                  prefix=True)
# "7 baje ke baad", "after 9 pm": later than the last delivery window.
_LATE_Q_TA = _words("இரவு", "நைட்", prefix=True)
_SLOTS_Q_TA = _words("எத்தனை மணி", "என்ன நேரம்", "நேரம் என்ன", "டெலிவரி நேரம்", prefix=True)
_LATE_Q = _words(r"([7-9]|1[012]) ?(pm|baje|बजे)? (ke baad|ke bad|के बाद)", r"(after|post) ([89]|1[012]) ?(pm|p\.m\.)?",
                 r"late (night|evening)", r"(raat|night) (ko|mein|me|main)", r"रात (को|में)")
# "Kab aaoge?", "how many days will it take?": asks when, so it wants the delivery.
_WHEN_Q = _words(
    r"kab (tak )?(aaoge|aaogi|aayega|ayega|aaega|aega|aayenge|aaenge|milega|milegi|deliver|delivery|bhejoge|doge)",
    r"how (many days|long)( will| does| would)?( it)?( take)?", r"when (will|can|would|do) (it|you|u|my|the) ",
    r"कब (तक )?(आएगा|आओगे|आएंगे|मिलेगा|डिलीवर|डिलीवरी)",
)
_WHEN_Q_TA = _words(r"எப்போ(து)? (வரு|கிடை|டெலிவரி|கொண்டு)", r"எப்ப (வரு|கிடை|டெலிவரி)", prefix=True)
# "I don't have cash right now": offer online payment or another day.
_NO_CASH = _words(
    r"(don[’']?t|do not|dont|didn[’']?t|did not) have (the |enough )?(cash|money)", r"no (cash|money)",
    r"(cash|paise|paisa|money) (nahi|nahin|nai|not|isn[’']?t) (hai|he|h|tha|available|ready|ready hai)?",
    r"(cash|paise|paisa) (ready )?(nahi|nahin|nai)", r"(पैसे|कैश|नकद) (नहीं|नही)", r"(பணம்|காசு|கேஷ்) இல்ல",
    r"(kaasu|kasu|panam|cash) (illa|illai|ille|kaila illa)",
)
# "My brother will receive it", "leave it with the guard": anyone at the address may take it.
_SOMEONE_ELSE = _words(
    r"(my |our )?(neighbou?r|brother|sister|mother|mom|mum|father|dad|wife|husband|son|daughter|family|friend"
    r"|security|guard|watchman|colleague|reception|receptionist|roommate|flatmate|maid|servant|uncle|aunty|bhai|didi"
    r"|papa|mummy)( will| can| could| may| would)( also)? (take|receive|collect|accept|get)",
    r"(can|could|may) (my |our )?(neighbou?r|brother|sister|mother|father|wife|husband|son|daughter|family|friend"
    r"|security|guard|watchman|colleague|reception|someone|somebody|anyone)( else)? (take|receive|collect|accept)",
    r"(leave|drop|hand|give) (it )?(with|to) (my |our |the )?(neighbou?r|brother|sister|mother|father|wife|husband"
    r"|security|guard|watchman|reception|family|friend)",
    r"someone (else )?(will|can) (take|receive|collect)",
    r"(my|our) (neighbou?r|brother|sister|mother|mom|mum|father|dad|wife|husband|son|daughter|family|friend|guard"
    r"|watchman|maid|roommate|flatmate) (takes|receives|collects|accepts|picks up)( it)?",
    r"(bhai|papa|mummy|wife|husband|guard|watchman|padosi|ghar wale|gharwale) (le lega|le legi|le lenge|lega|legi"
    r"|receive kar)", r"(guard|watchman|padosi|reception) (ko|pe|par) (de|dena|de dena|de do|chhod)",
    r"पड़ोसी", r"(गार्ड|चौकीदार) को", r"(பக்கத்து வீட்டு|வாட்ச்மேன்|செக்யூரிட்டி)",
    r"(भाई|बहन|पापा|मम्मी|माँ|पिताजी|पत्नी|पति|बेटा|बेटी|घरवाले|घर वाले|गार्ड|चौकीदार) (ले लेगा|ले लेगी|ले लेंगे|लेगा|लेगी"
    r"|ले सकता|ले सकती|ले सकते)",
)
_SOMEONE_ELSE_TA = re.compile(
    r"(தம்பி|அண்ணா|அண்ணன்|அக்கா|தங்கை|அம்மா|அப்பா|மனைவி|கணவர்|மகன்|மகள்|வாட்ச்மேன்|செக்யூரிட்டி|பக்கத்து)\S*\s+"
    r"(\S+\s+)?(வாங்கி|பெற்று|வாங்குவ|வாங்கிக்)"
    r"|(வாட்ச்மேன்|செக்யூரிட்டி|பக்கத்து வீட்ட)\S*\s+(கொடுத்து|குடுத்து|கொடுங்க|குடுங்க)")

# "Will the courier call me first?": keep the phone reachable. Not a request for a person.
_COURIER_CALL_Q = _words(
    r"(courier|delivery ?boy|delivery (guy|man|person)|rider|he|they|someone)( is| will| would| going to| gonna)?"
    r"( be)? (call|calling|phone|phoning|ring|ringing)( me| us)?( first| before| beforehand| in advance)",
    r"(call|phone|ring)( me)? (first|before coming|beforehand|in advance)",
    r"pehle (call|phone|fon) (karega|karenge|karna)",
    r"(पहले|आने से पहले) (फ़ोन|फोन|कॉल) (करेगा|करेंगे|करना|करें)", r"(முன்னாடியே|முன்னதாக|வர்றதுக்கு முன்னாடி) கால்",
)
_COURIER_CALL_Q_TA = _words("கால் பண்ணுவா", "போன் பண்ணுவா", "ஃபோன் பண்ணுவா", "கால் செய்வா", "போன் செய்வா", prefix=True)

# The courier's phone number, or collecting the parcel from the hub: the bot cannot arrange either; a person can.
_COURIER_CONTACT = _words(
    r"(delivery ?boy|delivery (guy|man|person|executive|agent)|courier|rider)('?s| ka| ki| ke)? "
    r"(phone |mobile |contact )?(number|no\.?|phone|contact|mobile)",
    r"(number|contact|phone) of (the )?(delivery|courier|rider)",
    r"(डिलीवरी|कूरियर) (वाले|बॉय|ब्वॉय) (का|के) (नंबर|फ़ोन|फोन)", r"(கூரியர்|டெலிவரி பையன்)\S* (நம்பர்|எண்)",
)
_PICKUP = _words(
    r"pick (it |the parcel |the order |my order )?up", r"self[- ]?pick ?up", r"collect (it |the parcel |the order )?"
    r"(from|myself|at|personally|in person)", r"(hub|warehouse|godown|branch|office) (se|से) (le|ले|collect|utha)",
    r"khud (le|aa|aakar)", r"खुद (ले|आकर)", r"(நானே|நேரில்) (வந்து )?(வாங்க|எடுத்து)",
)
_CHARGE_Q = _words(
    r"(delivery|shipping|cod|extra|service|handling) (charge|charges|fee|fees|cost)",
    r"(charges?|fees?) (kitna|kitni|kya)",
    r"(डिलीवरी|शिपिंग) (चार्ज|शुल्क)", r"(டெலிவரி|ஷிப்பிங்) (கட்டணம்|சார்ஜ்)",
)
# "The address is NOT right", "not the same address": a new address is needed.
_ADDRESS_NOT_OK = _words(
    r"(address|adress|pata|पता|முகவரி)( is| hai| है)? (not|nahi|nahin|nai|नहीं|नही)"
    r" (correct|right|sahi|theek|सही|ठीक)",
    r"(address|adress|pata|पता)( is| hai| है)? (sahi|theek|correct|right|सही|ठीक) (nahi|nahin|nai|नहीं|नही|not)",
    r"not (the )?(same|correct|right|old) (address|adress)", r"(address|adress) (isn[’']?t|is not|was not|wasn[’']?t)"
    r" (correct|right|the same)", r"(முகவரி|அட்ரஸ்)\S* (சரி இல்ல|சரியில்ல|தவறு|தப்பு|தப்பா)\S*",
)

# "Where is my parcel now?": after the missed delivery it waits with the courier for a new date.
_WHERE_Q = _words(
    r"where (is|'s|r|are) (my |the )?(order|parcel|package|shipment|item|product|delivery)", r"where is it( now)?\W*$",
    r"track(ing)? (my |the )?(order|parcel|package|shipment)", r"(order|parcel|shipment|delivery) status",
    r"status of (my |the )?(order|parcel|package|shipment|delivery)",
    r"(order|parcel|package|saman|samaan)( abhi| ab)? (kahan|kaha|kidhar|kidhr) (hai|he|h|pahuncha)",
    r"(kahan|kaha|kidhar) (hai|he) (mera|meri) (order|parcel|saman|samaan)",
    r"(ऑर्डर|आर्डर|पार्सल|सामान)( अभी| अब)? (कहाँ|कहां|किधर)", r"(कहाँ|कहां) (है|पहुँचा|पहुंचा) (मेरा|मेरी)",
    r"(பார்சல்|ஆர்டர்)\S*( இப்போ| இப்ப| இப்போது)? (எங்கே|எங்க)",
    r"(parcel|order|package)\S*( ippo| ippa)? (enga|engey|enge) (irukku|iruku|irukudhu|irukkudhu|iruku)",
    r"(parcel|order|saman|samaan) (abhi )?(kis|kiske) (ke )?(paas|pass)", r"(पार्सल|ऑर्डर|सामान) (अभी )?किसके पास",
)

# "Deliver it to my office address": a new address is coming, not a coverage question.
_OTHER_ADDRESS = _words(
    r"(deliver|send|ship|bring)( it| this| the order| my order)? (to|at) (my|our|a|another|other|the|a different)"
    r" (office|work|workplace|new|other|different|friend'?s|parents'?|relative'?s|hostel|college|shop|pg)( address)?",
    r"(office|work|new|other|different) (address|location) (pe|par|par hi|mein)",
)
# "What are the time slots?", "can you come after 8 pm?": tell the delivery windows.
_SLOTS_Q = _words(
    r"time ?slots?", r"timings?", r"time windows?", r"(latest|earliest|last|first) (time|slot)",
    r"(till|until|by|upto|up to) what time", r"kitne baje (tak|se)", r"delivery (time|hours|timing)s?", r"what time",
    r"which time",
    r"(after|post) ([89]|1[012]) ?(pm|p\.m\.|baje|o'?clock)?", r"(before|by) ([5-8]) ?(am|a\.m\.)",
    r"late (night|evening)", r"(raat|night) (ko|mein|me|main)", r"kis (time|samay|waqt)", r"kitne baje", r"kab tak",
    r"कितने बजे", r"किस (समय|टाइम)", r"रात (को|में)", r"(समय|टाइम) क्या", r"डिलीवरी (का|के) (समय|टाइम)",
    r"(time|timing|samay) kya", r"எத்தனை மணி", r"என்ன நேரம்", r"நேரம் என்ன", r"நைட்",
)

# "I'll send the address", "I want to give my new address": a new address is coming.
_OFFER_ADDRESS = _words(
    r"(i|i'll|i will|let me|i want to|i wanna|i can|i'd like to|i would like to|will) (give|send|share|tell|type|write"
    r"|update|provide)( you)?( the| my| a)?( new| correct| right| full| proper| exact| other| another)? "
    r"(address|adress|addres|pata)",
)

# Only a landmark: "landmark is Apollo pharmacy", "near the Hanuman temple", "SBI ATM ke paas".
_LANDMARK_ONLY = re.compile(
    r"^\W*(?:(?:and |also |plus |aur |और )?(?:the |my )?(?:nearest |nearby |near ?by )?(?:landmark|लैंडमार्क)"
    r"(?: is| hai| है|:|-|=)?\s+"
    r"(?P<a>.{3,60}?)(?:\s+(?:hai|है))?"
    r"|(?P<b>(?:near|opposite|opp\.?|behind|next to|beside|in front of)\s+.{3,60}?)"
    r"|(?:landmark\s+|लैंडमार्क\s+|லேண்ட்மார்க்\s+|அடையாளம்\s+)?(?:(?P<c>[^,\d]{3,50}?)\s+(?:ke paas|ke pass|के पास"
    r"|அருகில்|அருகே|பக்கத்தில்|பக்கத்துல)"
    # "opposite" and "behind" stay in the landmark: "शिव मंदिर के सामने" must not become "near the temple"
    r"|(?P<d>[^,\d]{3,50}?\s+(?:ke samne|ke saamne|ke peeche|ke piche|के सामने|के पीछे|எதிரில்|எதிரே|எதிர்ல|பின்னால்)))"
    r"(?:\s+(?:hai|है))?)[\s.!।]*$",
    re.IGNORECASE,
)

# "mera parcel kis ke paas hai" (who has my parcel?), "paise bhai ke paas hai" (my brother has the money): a question
# word, money or the parcel itself is not a landmark.
_NOT_A_LANDMARK = re.compile(
    r"\b(kis|kiske|kaun|kahan|kya)\b|किस|कौन|कहाँ|क्या|யார்|யாரு|என்ன"
    r"|^\W*((mera|meri|mere|my|apna|hamara)\s+)?(paise|paisa|cash|money|parcel|order|saman|samaan|phone|mobile|otp)\b"
    r"(?!\s+(shop|store|dukaan|dukan|centre|center|wala|wale|tower|and|&))"
    r"|^\W*((मेरा|मेरी|मेरे)\s+)?(पैसे|पैसा|पार्सल|ऑर्डर|सामान|फ़ोन|फोन)(?!\s+(शॉप|दुकान|स्टोर))"
    r"|^\W*(பணம்|காசு|பார்சல்|ஆர்டர்)",
    re.IGNORECASE)

# "The address is right, just add the landmark: gurudwara ke saamne": the address on file plus that landmark.
_ADD_LANDMARK = re.compile(
    r"(?:landmark|लैंडमार्क|லேண்ட்மார்க்|அடையாளம்)\S*(?:\s+[^\s:]+){0,3}?\s*[:\-]\s*(?P<a>[^,.!?।:]{3,60}?)[\s.!।]*$"
    r"|\badd (?:a |the |my )?landmark,?\s+(?P<b>[^,.!?]{3,60}?)[\s.!]*$",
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
_STREET_WORDS = _words("road", "rd", "street", "st", "lane", "nagar", "colony", "cross", "main", "layout", "sector",
                       "block", "phase", "stage", "marg", "society", "apartments?", "tower", "chowk", "bazaar",
                       "गली", "सेक्टर", "नगर", "कॉलोनी", "रोड", "मार्ग", "தெரு", "நகர்", "சாலை", "ரோடு", prefix=True)


HOUSE_ONLY = re.compile(
    r"\W*(?=[^,]*\d)((flat|house|h|ghar|makan|door|plot|room|shop|apt|apartment|मकान|घर|फ्लैट|फ़्लैट|வீடு|கதவு)\.?\s*)?"
    r"((no|number|num|nr|नंबर|எண்)\.?\s*)?[:#\-]?\s*[A-Za-z]?[\-/]?\d+[A-Za-z]?([\-/]\d+[A-Za-z]?)?\W*",
    re.IGNORECASE)


def more_street(text: str) -> str | None:
    """The rest of a street sent after the house number ("flat 12", then "mg road, indiranagar"), or None."""
    t = text.strip(" .,।")
    if not t or "?" in t or len(t) > 100 or not re.search(r"[^\W\d_]{2}", t) or not _STREET_WORDS.search(t):
        return None
    return t


_ADDRESS_PROBLEM = _words(
    "wrong", "incorrect", "galat", "missing", "change", "changed", "update", "new", "badal", "badalna", "naya",
    "गलत", "बदल", "नया", "தவறு", "மாற்ற", "புதிய", prefix=True,
)
_YES = _words(
    "yes", "yeah", "yep", "yup", "ok", "okay", "okk", "correct", "right", "sure", "confirm", "confirmed", "fine",
    r"go ahead", r"sounds good", "perfect", "done", r"why not", "haan", "haa", "ha", "han", "ji", r"ji haan", "theek",
    "thik",
    "sahi", "bilkul", r"kar do", "हाँ", "हां", "जी", "ठीक", "सही", "बिल्कुल", "ஆம்", "ஆமாம்", "சரி", "ஓகே",
    "ஆமா", "ஆமாங்க", "சரிங்க", "ஓக்கே", "aama", "aamaa", "👍", "👌", "✅", "சரியாக", r"சரியா (இருக்கு|தான்|உள்ளது)",
)
_NO = _words(
    "no", "nope", "nah", "wrong", "incorrect", r"not (correct|right)", "nahi", "nahin", "nai", "galat",
    "नहीं", "गलत", "இல்லை", "தவறு",
)
# "ya" is a yes on its own, but "or" inside a Hinglish sentence ("kal ya parso?").
_YES_WHOLE = re.compile(r"^\s*(ya|yaa|yah|yea|ys|yess+|yas|sari|seri|k{1,3}|okie|okey|okies|ohk|okkk+)\s*[.!]*\s*$",
                        re.IGNORECASE)
# A yes-word and a question mark only ("yes?", "ok?", "ஆமாம்?"): asking back, not agreeing.
_BARE_YES_Q = re.compile(r"^\W*(yes+|ya|yeah|yep|ok|okay|k|sure|correct|right|haan|haa|ha|han|ji|theek|sahi|हाँ|हां|"
                         r"जी|ठीक|सही|ஆம்|ஆமாம்|ஆமா|சரி|ஓகே)\s*\?+\s*$", re.IGNORECASE)
# "hmm", "?", "...": nothing said yet; the bot repeats its question instead of "didn't understand".
FILLER_WHOLE = re.compile(r"^\s*(h+m+|u+m+|uh+|um+|hm+|हम्म*|हम्\S*|ம்ம்\S*|ம்+|\?+|\.+|!+)\s*$", re.IGNORECASE)
# "bye", "ok bye", "achha bye", "சரி பை": close politely, nothing booked.
_BYE = re.compile(r"^\W*((ok|okay|achha|acha|accha|theek hai|thik hai|ठीक है|अच्छा|சரி|ok then)\s*,?\s*)?"
                  r"(bye+|bye bye|tata|ta ta|alvida|बाय|अलविदा|टाटा|பை|பாய்|bye for now|good ?bye)\W*$", re.IGNORECASE)
# At "Is that correct?" these mean "not yet", even beside an "ok" or a "kar do" ("ok wait", "not sure",
# "I'll confirm later", "band kar do"): the bot asks again instead of booking.
_HESITATE = _words(
    r"(?<!why )not(?! (a |an )?(problem|issue|bad))", r"don[’']?t", r"do not", "never", "wait", r"hold on", "later",
    r"let me (check|think|see|confirm|ask)", r"check (first|and)", "maybe", "unsure", r"no idea",
    "mat", "ruk", "ruko", "rukiye", "rukna", r"baad (me|mein|main)", r"soch ?(ke|kar|kr)", r"band (kar|karo|kardo)",
    "रुको", "रुकिए", r"बाद में", "सोच", "मत", "बंद", r"pata (nahi|nahin|nai)", r"पता (नहीं|नही)",
)
_HESITATE_TA = _words("காத்திரு", "அப்புறம்", "பிறகு", "யோசி", "தெரியல", "தெரியவில்லை", "வேண்டாம்", prefix=True)
# "cancel" said about a delivery, not negated ("don't cancel", "cancel mat karo")
_CANCEL = re.compile(r"(?<!don't )(?<!dont )(?<!do not )(?<!not )(?<!no )(?<!never )\b(cancel|cancell?ed)\b"
                     r"(?! (mat|nahi|nahin|na|मत|नहीं))|कैंसल(?! (मत|नहीं))|रद्द(?! (मत|नहीं))|கேன்சல்|ரத்து",
                     re.IGNORECASE)
# "cancel tomorrow, come thursday instead": a new day is asked for
_COME_INSTEAD = re.compile(r"\b(come|send|deliver|bring|instead|make it|shift|move|bhej|bhejo|bhejna|aana|aao|aa jao"
                           r"|aaiye|aa jana)\b"
                           r"|भेज|आना|आइए|आ जाओ|आ जाइए|அனுப்பு|வாங்க|வாருங்க|கொண்டு வா", re.IGNORECASE)
# "mat bhejna", "don't come", "வர வேண்டாம்": blanked before looking for a request for another day
_NEG_SEND = re.compile(
    r"(don'?t|do not|never|no need to)\s+(come|send|deliver|bring)\w*|\b(mat|nahi|nahin|na)\s+(bhej|aa|la)\w*"
    r"|\b(bhej|aa|la)\w*\s+(mat|nahi|nahin)\b|मत\s+(भेज|आ|ला)\S*|(भेज|आ|ला)\S*\s+(मत|नहीं)|(ना|न)\s+(भेज|आ)\S*"
    r"|(வர|அனுப்ப|கொண்டு வர)\S*\s*(வேண்டாம்|வேணாம்)|வராத\S*|அனுப்பாத\S*|(vara|anuppa)\w*\s*(venaam|vendaam|venam)",
    re.IGNORECASE)
_ANY_TIME = re.compile(
    r"\b(any ?time|whenever|any slot|all day|whole day|time koi bhi|koi bhi time|kisi bhi time|kabhi bhi|jab bhi)\b"
    r"|किसी भी समय|कभी भी|जब भी|पूरे दिन|எப்ப வேணாலும்|எப்போ வேணாலும்|எப்போது வேண்டுமானாலும்|எந்த நேரமும்|எந்த நேரத்திலும்",
    re.IGNORECASE)
# ... and these ask for something else: the bot asks what to change.
_CHANGE_REQUEST = _words(
    "change", "badal", "badlo", "badalna", r"but not", r"(different|another|other) (day|time|slot|date)",
    "reschedule", "बदल", "மாற்ற", prefix=True,
)
_NO_WHOLE = re.compile(r"^\s*(na|naa|ना|nahi re)\s*[.!।]*\s*$", re.IGNORECASE)
_FILLER = re.compile(r"(sorry|it is|it's|its|hai|है|ji|जी|माफ़ कीजिए|माफ कीजिए|மன்னிக்கவும்|ok|okay|yes|haan)",
                     re.IGNORECASE)

# --------------------------------------------------------------------------- day and slot

_NEG_AFTER = re.compile(
    rf"^[\u0b80-\u0bff]*\W{{0,3}}((ko|me|mein|को|में)\s+)?(nahi?n?|nai|not|mat|मत|नहीं|இல்லை|(வர )?வேண்டாம்"
    rf"|வராத\S*|அனுப்பாத\S*|venaam|venam|vendaam|vendam|illa)(?!{_W})",
    re.IGNORECASE)
# Only English puts the negation first ("not tomorrow"). Hindi puts it after ("kal nahi, parso"), and a
# "nahi" before a day word usually belongs to the previous one.
_NEG_BEFORE = re.compile(r"(?<![A-Za-z])(not(\s+(in|on|at))?(\s+the)?"
                         r"|(don'?t|do not|never|pls don'?t)\s+(come|deliver|send|bring)( it)?( on)?)\s+$",
                         re.IGNORECASE)

# (pattern, day offset). Longer phrases first: their span is blanked before the shorter ones run.
_DAY_PATTERNS: list[tuple[re.Pattern[str], int]] = [
    (_words(r"day after tomorrow", r"day after tmrw", r"overmorrow", r"day after"), 2),
    (_words(r"நாளை\s*மறுநாள்", prefix=True), 2),
    (_words("parso", "parson", "parsoon", "parsun", "parsu", "परसों", "परसो"), 2),
    (_words(r"naa?lai\s*maru\s*naa?l"), 2),
    (_words("tomorrow", "tmrw", "tmr", "tomorow", "tmrow", "tmro", "tmrrw", "tommorow", "tommorrow", "tomorrw", "2mrw",
            "2moro", "2morow", "2morrow", "kal", "कल", "naalaiku", "naalaikku", "nalaiku", "naalai", "nalai"), 1),
    (_words("நாளை", prefix=True), 1),
    (_words("today", "tonight", "2day", "tday", "tdy", "todey", "aaj", "आज", "inniku", "innaiku", "indru"), 0),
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
                  r"अगले हफ़्ते", r"அடுத்த வாரம்", r"next month", r"after \d+ days", r"after (christmas|xmas|new year)",
                  r"agle (mahine|mahina|month)", r"अगले (महीने|महीना)", r"அடுத்த (மாசம்|மாதம்)")
# "agle somvar", "अगले सोमवार", "next monday": the weekday of next week when it is today's weekday
_NEXT_BEFORE = re.compile(r"(next|agle|agla|अगले|அடுத்த)\s*$", re.IGNORECASE)
_DAY_OF_MONTH = re.compile(
    r"(?<![\d])([12]?\d|3[01])\s*(st|nd|rd|th|-?ஆம்|-?ம்)?\s*(dec(ember)?|jan(uary)?|tarikh|tareekh|तारीख|தேதி)"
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
    (_words("மாலை", "சாயங்கால", "சாயந்திர", "சாய்ந்தர", "ஈவினிங்", prefix=True), "evening"),
    (_words("night", "tonight", "raat", "रात", "raathiri", "rathiri", "raatri"), "night"),
    (_words("இரவு", "ராத்திரி", "நைட்", prefix=True), "night"),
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
    re.compile(r"^(.+?)\s+(?:ke paas|ke pass|के पास)$", re.IGNORECASE),
    re.compile(r"^(.+?\s+(?:ke saamne|ke samne|ke peeche|ke piche|के सामने|के पीछे))$", re.IGNORECASE),
    re.compile(r"^(.+?)\s*(?:அருகில்|அருகே|பக்கத்தில்|பக்கத்துல)$"),
    re.compile(r"^(.+?\s*(?:எதிரில்|எதிரே|எதிர்ல|பின்னால்))$"),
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
    cancel_word: bool = False  # "cancel": a yes only to a return ("yes, cancel it"), never to a date or payment
    cancel_day: bool = False  # "cancel tomorrow's delivery": not that day; do they still want it?
    hold: bool = False  # "hold the delivery": wait, so which day?
    any_time: bool = False  # "any time", "kabhi bhi": no preferred window
    refused_day: bool = False  # "not tomorrow", "kal nahi", "நாளை வேண்டாம்" and no other day: which day, then?
    refused_offsets: list[int] = field(default_factory=list)  # the refused days, so they are not offered back
    refused_weekdays: list[int] = field(default_factory=list)
    refused_slot: str | None = None  # "not in the evening", "shaam ko nahi", "மாலை வேண்டாம்"
    next_week: bool = False  # "agle somvar": a weekday said with "next"
    day_mentions: int = 0  # days named and not refused ("cancel tomorrow, come thursday" names one, refuses none)
    change_request: bool = False  # "time change kar do", "ok but not evening"
    did_not_order: bool = False
    question: bool = False  # "is my phone number correct?": a yes-word inside a question is not a yes
    asked_back: bool = False  # "correct?", "is that ok?", "சரியா?": a question back about what we proposed
    yes_about: str | None = None  # "the address is correct": the only yes-word is about the address or phone
    address_ok: bool = False  # "same address", "the address is correct": deliver to the address on file
    soft_reattempt: bool = False  # "kab aayega?", "nobody came", "my brother will take it": not an explicit request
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
    after = text[m.end(): m.end() + 20]
    before = text[max(0, m.start() - 24): m.start()]
    return not (_NEG_AFTER.search(after) or _NEG_BEFORE.search(before))


_BARE_ORDINAL = re.compile(
    r"(?<![\w])([12]?\d|3[01])(st|nd|rd|th)(?![A-Za-z])"
    r"(?!\s+(times?|attempts?|calls?|floor|cross|main|stage|phase|block|messages?|reminders?)\b)",
    re.IGNORECASE,
)


# "kal" is both yesterday and tomorrow. With a past-tense verb in its clause and nothing asked for ("koi aaya hi
# nahi kal", "kal shaam ko koi nahi aaya", "मैं कल घर पर नहीं था") it is yesterday: that clause gives no delivery
# day or time. "theek hai" or a request in the clause ("main ghar pe nahi tha, kal dopahar theek hai") keeps it
# tomorrow.
_PAST_VERB = _words("aaya", "aya", "aaye", "aye", "aayi", "aai", "tha", "thi", "gaya", "gayi", "gaye", "kiya",
                    "kia", "hua", "hui", "diya", "liya", "mila", "bola", "आया", "आए", "आई", "था", "थी", "थे", "गया",
                    "गई", "गए", "किया", "हुआ", "हुई", "दिया", "लिया", "मिला", "बोला")
_FUTURE_ASK = re.compile(
    r"\b(aana|aao|aaiye|aaiyega|aa jao|aa jana|aa jaana|aa sakte|aaoge|aayenge|aaenge|bhej|bhejo|dena|de do|de dena"
    r"|karna|kar do|kar dena|chahiye|deliver|lana|le aao|rakhna|hoga|hogi|ho jayega|ho jaega|lunga|lungi|le lunga"
    r"|theek|thik|chalega|sahi|ok)\b"
    r"|आना|आइए|आइएगा|आओ|आ जाओ|आ जाइए|आ सकते|आओगे|आएंगे|आएँगे|भेज|देना|दे दो|दे देना|करना|कर दो|चाहिए|लाना|होगा|होगी"
    r"|हो जाएगा|लूँगा|लूंगा|लूँगी|डिलीवर|ठीक|चलेगा|सही",
    re.IGNORECASE,
)


_CLAUSE_END = re.compile(r"[,.;!?\n।]|\b(lekin|magar|but|aur|and)\b|लेकिन|मगर|और", re.IGNORECASE)


_KAL = _words("kal", "कल")


def _without_yesterday(text: str) -> str:
    """The text with every clause about yesterday blanked, for reading the delivery day and time."""
    ends = list(_CLAUSE_END.finditer(text))
    for m in _KAL.finditer(text):
        start = max((e.end() for e in ends if e.end() <= m.start()), default=0)
        end = min((e.start() for e in ends if e.start() >= m.end()), default=len(text))
        clause = text[start:end]
        if _PAST_VERB.search(clause) and not _FUTURE_ASK.search(clause):
            text = text[:start] + " " * (end - start) + text[end:]
    return text


def _find_day(text: str, p: Parse, allow_bare_ordinal: bool = False) -> None:
    hits: list[tuple[int, str, int]] = []  # (position, kind, value)
    work = text
    refused = False
    for pattern, offset in _DAY_PATTERNS:
        for m in pattern.finditer(work):
            if _not_negated(work, m):
                hits.append((m.start(), "offset", offset))
            else:
                refused = True
                p.refused_offsets.append(offset)
            work = _blank(work, m)
    for pattern, wd in _WEEKDAYS:
        for m in pattern.finditer(work):
            if _not_negated(work, m):
                hits.append((m.start(), "weekday", wd))
                p.next_week = p.next_week or bool(_NEXT_BEFORE.search(text[max(0, m.start() - 8): m.start()]))
            else:
                refused = True
                p.refused_weekdays.append(wd)
    p.refused_day = refused
    for m in _DAY_OF_MONTH.finditer(text):
        dom = m.group(1) or m.group(6)
        hits.append((m.start(), "dom", int(dom)))
    if allow_bare_ordinal and not hits:
        for m in _BARE_ORDINAL.finditer(text):
            hits.append((m.start(), "dom", int(m.group(1))))
    if _TOO_FAR.search(text):
        p.too_far = True
    p.day_mentions = len(hits)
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
            else:
                p.refused_slot = slot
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
    text = join_spaced_pincode(text)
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


def join_spaced_pincode(text: str) -> str:
    """"Noida 201 301" -> "Noida 201301"; phone numbers (5+5 digits) and times are left alone."""
    return _SPACED_PIN.sub(r"\1\2", text)


_SPACED_PIN = re.compile(r"(?<![\d:.])([1-9]\d{2})[ -](\d{3})(?![\d:])")


def parse_message(text: str) -> Parse:
    """Rules-only reading of one customer message."""
    p = Parse(language=detect_language(text))
    t = join_spaced_pincode(text.strip())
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

    when = _without_yesterday(t)
    _find_day(when, p, allow_bare_ordinal=not (p.has_address or p.pincode or p.bad_pincode or _HOUSE_MARKER.search(t)))
    _find_slot(when, p)
    if _NEEDS_PERSON.search(t) or (_RECEIVED.search(t) and not p.has_schedule):
        p.intents.add("needs_person")
    wants = bool(_WANT.search(t))

    if _PREPAID.search(t):
        p.intents.add("prepaid")
    if _RTO_STRONG.search(_REFUSED_WHEN.sub(" ", t)):
        p.intents.add("rto")
        p.did_not_order = bool(_DID_NOT_ORDER.search(t))
    elif _HOLD.search(t) or (_STOP_DELIVERY.search(t) and _UNTIL.search(t)):
        p.intents.add("reattempt")  # wait, then deliver: the day comes from the message or is asked for
    elif (_STOP_DELIVERY.search(t) or _RTO.search(t)) and not p.has_schedule:
        p.intents.add("rto")
    address_q = bool((_ADDRESS_Q.search(t) or _ADDRESS_Q_TA.search(t) or _ADDRESS_Q_WHOLE.match(t))
                     and not (_ADDRESS_Q_NOT.search(t) or _ADDRESS_Q_NOT_TA.search(t)))
    dont_know = bool(re.search(r"(pata|पता) (nahi|nahin|nai|नहीं|नही)", t, re.IGNORECASE))
    coverage = not (address_q or dont_know or _SAME_ADDRESS.search(t)) and (bool(_COVERAGE_Q.search(t)) or bool(
        _QUESTION_FORM.search(t) and (_COVERAGE_PLACE.search(t) or _COVERAGE_PLACE_INDIC.search(t))
        and (_COVERAGE_AVAIL.search(t) or _COVERAGE_AVAIL_INDIC.search(t)) and "address" not in p.intents))
    if coverage and not (p.has_schedule or p.has_address or p.intents & {"prepaid", "rto"}):
        p.intents.add("coverage_question")
        wants = False  # "where do you deliver?" is a question, not "deliver it again"
    elif address_q and not (p.has_address or p.has_schedule or "address" in p.intents
                            or _ADDRESS_PROBLEM.search(t) or p.intents & {"prepaid", "rto"}):
        p.intents.add("address_question")
        wants = False  # "yes, but I want to confirm the address" is not yet "deliver it again"
    if not (p.line1 or p.pincode or p.bad_pincode or p.has_schedule):
        m = _LANDMARK_ONLY.match(t)
        if m and _NOT_A_LANDMARK.search(m.group("c") or m.group("d") or ""):
            m = None
        if m and not _words_any_intent(t):
            p.landmark = (m.group("a") or m.group("b") or m.group("c") or m.group("d")).strip(" .")
            p.intents.add("landmark_only")
        elif (m := _ADD_LANDMARK.search(t)) and not _words_any_intent(t):
            p.landmark = (m.group("a") or m.group("b")).strip(" .")
            p.intents.add("landmark_only")
            p.intents.discard("address_question")
    if _OFFER_ADDRESS.search(t) and not (address_q or p.has_schedule):
        p.intents.add("address")
        p.intents.discard("reattempt")
        wants = False
    complaint = bool(_COMPLAINT.search(t) or _COMPLAINT_TA.search(t))
    if complaint and not (p.intents & {"needs_person"}):
        p.intents.add("complaint")
        if "rto" not in p.intents:
            wants = True
    if _OTHER_ADDRESS.search(t) and not p.has_schedule:
        p.intents.add("address")
        p.intents.discard("coverage_question")
        p.intents.discard("reattempt")
        wants = False
    if (_WHEN_Q.search(t) or _WHEN_Q_TA.search(t)) and not p.intents & {
            "rto", "prepaid", "address", "coverage_question", "address_question"}:
        wants = True
    if _NO_CASH.search(t) and not (p.has_schedule or p.intents & {"prepaid", "rto"}):
        p.intents.add("no_cash")
        wants = False
    if (_SOMEONE_ELSE.search(t) or _SOMEONE_ELSE_TA.search(t)) and not p.intents & {"rto", "prepaid"}:
        p.intents.add("someone_else")
        wants = True
    if _WHERE_Q.search(t) and not (p.has_schedule or p.has_address or p.intents & {"rto", "prepaid"}):
        p.intents.add("where_question")
        wants = False
    if (_WHO_Q.search(t) or _WHO_Q_TA.search(t)) and not (p.has_schedule or p.has_address):
        p.intents.add("who_question")
    if ((_SLOTS_Q.search(t) or _SLOTS_Q_TA.search(t)) and p.slot is None or _LATE_Q.search(t)
            or _LATE_Q_TA.search(t)) and not p.has_address:
        p.intents.add("slots_question")
    p.address_ok = bool(_ADDRESS_OK.search(t)) and not (p.has_address or _ADDRESS_PROBLEM.search(t))
    if _ADDRESS_NOT_OK.search(t):
        p.address_ok = False
        p.intents.add("address")
        p.intents.discard("address_question")
        wants = False
    if _COURIER_CALL_Q.search(t) or _COURIER_CALL_Q_TA.search(t):
        p.intents.add("courier_call_question")
        p.intents.discard("human")  # "is the courier going to call me first?" is not "call me"
        wants = False
    if _COURIER_CONTACT.search(t):
        p.intents.add("courier_contact")
        wants = False
    if _PICKUP.search(t) and not p.intents & {"rto"}:
        p.intents.add("pickup")
        wants = False
    if _CHARGE_Q.search(t) and not p.has_schedule:
        p.intents.add("item_question")
        wants = False
    if _PHONE_Q.search(t) and not (p.has_address or p.has_schedule or p.pincode or "who_question" in p.intents):
        p.intents.add("phone_question")
        wants = False
    if _OFF_TOPIC.search(t) and not (wants or p.has_address or p.intents & {"prepaid", "rto"}):
        # "What is the cricket score today?" mentions a day but is not a booking.
        p.intents.add("off_topic")
        p.day_offset = p.weekday = p.day_of_month = p.slot = None
        p.too_far = False
    elif (wants and "rto" not in p.intents) or (p.has_schedule and "rto" not in p.intents):
        # "I don't want it" contains "want it": a refusal never also counts as wanting a re-attempt.
        p.intents.add("reattempt")
    p.soft_reattempt = "reattempt" in p.intents and not (_WANT.search(t) or p.has_schedule)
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
    if _BYE.match(t):
        p.intents.add("bye")

    # Yes/no: a negative word inside a sentence with real content ("cash nahi tha, online pay?") is not a "no".
    p.no = bool(_NO.search(t) or _NO_WHOLE.match(t))
    ty = _RIGHT_NOW.sub(" ", t)  # "right now", "right away" are not a yes
    if p.intents & {"complaint", "no_cash"} and "address" not in p.intents:
        p.no = False  # "aaya hi nahi" / "cash nahi hai" is a complaint or a reason, not a no
    if _WHY_NOT_END.search(t) and (_YES.search(ty) or _YES_WHOLE.match(ty) or _WHY_NOT_END.match(t)):
        p.no = False  # "हाँ, क्यों नहीं" / "haan, kyun nahi" is a yes
    p.yes = bool(_YES.search(ty) or _YES_WHOLE.match(ty) or _WHY_NOT_END.match(t)) and not p.no
    p.hesitant = bool(_HESITATE.search(t) or _HESITATE_TA.search(t))
    p.any_time = bool(_ANY_TIME.search(t))
    p.cancel_word = bool(_CANCEL.search(t))
    p.hold = bool(_HOLD.search(t))
    p.cancel_day = bool((_CANCEL.search(t) or _STOP_DELIVERY.search(t)) and p.has_schedule
                        and not (p.hold or _UNTIL.search(t) or _COME_INSTEAD.search(_NEG_SEND.sub(" ", t)))
                        and "rto" not in p.intents)
    p.change_request = bool(_CHANGE_REQUEST.search(t))
    if p.no and _YES.search(t) and re.search(r"(sahi|सही|correct|theek|ठीक)\s*(nahi?n?|नहीं|not)", t, re.IGNORECASE):
        p.yes = False
    # A yes-word inside a question is not a yes: "is my phone number correct?", "correct?", "சரியா?".
    p.question = bool(_QUESTION_START.match(t) or _QUESTION_TA.search(t) or _BARE_YES_Q.match(t)
                      or (t.rstrip().endswith("?") and not _starts_with_yes(t)))
    if "bye" in p.intents:
        p.yes = p.no = False  # "ok bye" closes the chat; it is not a yes to the proposal
    # "Kal nahi" alone refuses the day, not the order: its "nahi" is not a no, and the bot asks for another day.
    p.refused_day = p.refused_day and not p.has_schedule and not (p.intents - {"reattempt", "complaint", "greeting",
                                                                                  "thanks"})
    if p.refused_day:
        p.no = p.yes = False
    if p.refused_slot and p.slot is None and not (p.intents - {"reattempt", "complaint", "greeting", "thanks"}):
        p.no = p.yes = False
    if "address_question" in p.intents and not (_starts_with_yes(t) and not _WANTS_TO_SEE.search(t)):
        p.yes = False  # "address confirm karna hai" asks to see the address; it is not a yes to our proposal
    if p.question:
        p.asked_back = bool(p.yes or _QUESTION_TA.search(t) or _ASKED_BACK.match(t)) and not p.intents
        p.yes = False
    if p.yes:
        # "The address is correct" with no other yes-word: a yes about the address, not about the proposal.
        for about, pattern in (("address", _ADDRESS_OK), ("phone", _PHONE_OK)):
            if pattern.search(t) and not (_YES.search(pattern.sub(" ", t)) or _YES_WHOLE.match(pattern.sub(" ", t))):
                p.yes_about = about
                break
    return p


# "...but I want to confirm the address first", "pehle address batao": wants to see it before saying yes.
_WANTS_TO_SEE = _words("karna", "karni", "pehle", "first", "before", "but", "lekin", "want", "wanna", "need",
                       "let me", "chahta", "chahti", "पहले", "करना", "लेकिन", "முதல்ல", "முதலில்")


def _words_any_intent(t: str) -> bool:
    """A landmark message holds no outcome words ("near SBI ATM, return it" is not only a landmark)."""
    return bool(_RTO_STRONG.search(t) or _STOP_DELIVERY.search(t) or _HOLD.search(t) or _RTO.search(t)
                or _PREPAID.search(t) or _HUMAN.search(t))


_STRONG_YES_START = re.compile(
    r"^\W*(yes+|yeah|yep|yup|ya|haan|haa|han|ji haan|ji|sure|confirm(ed)?|हाँ|हां|जी|ஆம்|ஆமாம்|ஆமா)(?!\w)", re.IGNORECASE)


def _starts_with_yes(t: str) -> bool:
    """'correct?', 'theek hai?', 'ok?' ask back; 'yes, can the courier call first?' is a yes with a question."""
    return bool(_STRONG_YES_START.match(t))


def looks_like_address(text: str) -> bool:
    """Address-like text never goes to the LLM (it is customer PII)."""
    return bool(_PIN_ANY.search(text) or _ADDRESS_WORDS.search(text) or text.count(",") >= 2)
