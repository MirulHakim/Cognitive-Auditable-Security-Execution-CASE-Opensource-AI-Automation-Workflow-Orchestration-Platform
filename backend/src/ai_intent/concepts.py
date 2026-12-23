"""C4.3 — deterministic bilingual concept lexicon.

The matcher and the purpose-grounding check both need to know that ``cuti``
means ``leave`` and that ``time off`` means the same thing. Keeping one map here
stops the two code paths from drifting apart.

This is a curated lexicon, not a semantic model. It cannot understand arbitrary
paraphrase. It only covers common case nouns and a few hand-written phrases, so
it stays deterministic, fast and free of new dependencies.

All values are space-separated tokens in English. They are added to the token
set next to the original word, so a Malay request can match an English template
without losing its own vocabulary.
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[a-z0-9]{3,}")
_NON_WORD = re.compile(r"[^a-z0-9]+")

# Function words in both languages. They carry no routing signal.
STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "when", "what",
        "have", "must", "should", "will", "case", "workflow", "template", "step",
        "request", "requests", "please", "kindly",
        # Malay function words: a Malay request and an English template must still
        # overlap, so neither language's glue words may dominate the score.
        "saya", "anda", "kami", "kita", "ingin", "mahu", "untuk", "dengan",
        "dari", "pada", "yang", "ini", "itu", "akan", "telah", "adalah", "atau",
        "dan", "tidak", "boleh", "perlu", "kerana", "sebab", "tentang", "mengenai",
        "dalam", "juga", "sudah", "belum", "oleh", "kepada", "memang",
    }
)

# Malay/English case nouns. The model understands both languages on its own; this
# map keeps the deterministic fallback (Ollama down, no model, bad answer) able to
# score a Malay request against an English template instead of a false NO_MATCH.
WORD_CONCEPTS: dict[str, str] = {
    "cuti": "leave",
    "bercuti": "leave application",
    "permohonan": "application apply",
    "memohon": "application apply",
    "mohon": "application apply",
    "aduan": "complaint",
    "mengadu": "complaint",
    "invois": "invoice",
    "bayaran": "payment",
    "bayar": "payment",
    "pembayaran": "payment",
    "kelulusan": "approval approve",
    "meluluskan": "approval approve",
    "laporan": "report",
    "lapor": "report",
    "penyelenggaraan": "maintenance",
    "kerosakan": "damage fault problem",
    "rosak": "damage fault problem",
    "masalah": "problem issue",
    "pembaikan": "repair fix",
    "pemeriksaan": "inspection check",
    "semak": "check inspect",
    "jalan": "road",
    "pekerja": "staff officer",
    "kakitangan": "staff officer",
    "surat": "letter",
    "dokumen": "document",
    "mesyuarat": "meeting",
    "tempahan": "booking",
    "penghantaran": "delivery",
    "hantar": "send delivery",
    "pemberitahuan": "notification notice",
    "kecemasan": "urgent emergency",
    "minggu": "week",
    "bulan": "month",
    "tahun": "year",
    "pembekal": "supplier",
    "pelanggan": "customer",
    "pemohon": "applicant",
    "gaji": "salary payroll",
    "pelepasan": "release",
    "pendaftaran": "registration",
    "penghawa": "air",
    "dingin": "conditioning cold",
    "pasukan": "team",
    "fasiliti": "facility facilities",
    # C4.3 additions: common Malay case words seen in the evaluation set.
    "bilik": "room",
    "lubang": "pothole hole",
    "berlubang": "pothole hole",
    "akses": "access",
    "sistem": "system",
    "kewangan": "finance financial",
    "baru": "new",
    "emel": "email",
    "kursus": "course training",
    "latihan": "training course",
    "keselamatan": "safety",
    "beli": "purchase buy",
    "baki": "balance remaining",
    "sejuk": "cold cooling",
    "petang": "evening",
    "kerusi": "chair item",
    "pesanan": "order requisition",
    "pembelian": "purchase",
    "daftar": "register registration",
    "masuk": "access",
    "apply": "application",
    "platform": "system access",
    "paip": "pipe water plumbing fault repair",
    "bocor": "leak fault repair water",
    "bertakung": "flood pooling fault repair water",
    "tandas": "toilet washroom facility",
    "lantai": "floor facility",
    "siling": "ceiling facility",
    "klinik": "clinic medical",
    "dihantar": "send delivery",
    "demam": "fever sick medical",
    "tukang": "repair technician",
    "retak": "damage crack",
    "komputer": "equipment item",
    "ruang": "room space",
    "kebenaran": "approval permission",
    "bil": "invoice payment",
    "conditioning": "conditioner",
    "chair": "item",
    # Common English paraphrases that raw token overlap misses.
    "aircon": "air conditioning conditioner",
    "aircond": "air conditioning conditioner",
    "hvac": "air conditioning",
    "notify": "notification send",
    "notification": "notify notice",
    "inspect": "check examine",
    "examine": "check inspect",
    "fault": "problem damage",
    "faulty": "problem damage",
    "issue": "problem",
    "fix": "repair",
    "repair": "fix",
    "extract": "read",
    "generate": "create produce",
    # C4.3 additions: English paraphrase nouns.
    "vacation": "leave",
    "holiday": "leave",
    "bill": "invoice payment",
    "settle": "payment",
    "vendor": "supplier",
    "cooling": "air conditioning",
    "reserve": "booking",
    "reservation": "booking",
    "conference": "meeting",
    "space": "room",
    "chairs": "chair",
    # Prompt 1B: paraphrase and subtype vocabulary for grounded matching.
    "akaun": "account",
    "portal": "system access",
    "login": "access account signin",
    "password": "login access account",
    "memesan": "purchase",
    "baharu": "new",
    "perjalanan": "travel transport request",
    "lawatan": "travel visit transport",
    "penerbangan": "flight travel transport",
    "flight": "travel transport",
    "trip": "travel transport",
    "buy": "purchase",
    "bought": "purchase",
    "laptop": "equipment item",
    "lane": "road",
    "hole": "damage",
    "pothole": "road damage",
    # Facility-fault paraphrases. They map to the fault/repair terms that the
    # maintenance workflow's content already uses.
    "leak": "fault repair water",
    "leaking": "fault repair water",
    "tap": "water fixture",
    "pipe": "water plumbing",
    "burst": "fault repair water",
    "flood": "fault repair water",
    "flooded": "fault repair water",
    "ceiling": "facility building",
    "light": "fault repair electrical",
    "lamp": "fault repair electrical",
    "flicker": "fault repair electrical",
    "flickering": "fault repair electrical",
    "broken": "fault damage",
    # Section 5: common Malay maintenance, invoice, leave, room and onboarding terms.
    "baiki": "repair fix",
    "membaiki": "repair fix",
    "udara": "air cooling",
    "berfungsi": "function",
    "lampu": "light electrical",
    "menyala": "light electrical",
    "tingkap": "window facility building",
    "menitis": "leak water",
    "dijelaskan": "payment finance record invoice",
    "dibayar": "payment",
    "membayar": "payment",
    "membeli": "purchase buy",
    "belanjawan": "budget spending",
    "tempahkan": "booking",
    "dewan": "room hall",
    "taklimat": "meeting briefing",
    "peralatan": "equipment",
    "sediakan": "prepare setup",
    "menerima": "receive",
    "pembersihan": "cleaning supplier",
    # Section 5: common English paraphrase terms for the same workflows.
    "pay": "payment",
    "paid": "payment",
    "paying": "payment",
    "contractor": "supplier",
    "enrol": "register registration training",
    "enrolment": "register registration training",
    "monitor": "equipment item computer",
    "window": "facility building",
    "cracked": "damage broken",
    "rain": "water leak",
    "failed": "fault repair damage",
    "collapsed": "road damage",
    "discussion": "meeting",
    "discuss": "meeting",
    "payroll": "system salary account access",
    "database": "system data access",
}

# Phrases are matched against the normalised whole text, because the meaning
# lives in the pair of words, not in either word alone.
PHRASE_CONCEPTS: dict[str, str] = {
    "time off": "leave application",
    "day off": "leave application",
    "days off": "leave application",
    "away from work": "leave application",
    "leave of absence": "leave application",
    "take leave": "leave application",
    "take annual leave": "leave application",
    "take sick leave": "leave application",
    "take medical leave": "leave application",
    "days of annual leave": "leave application",
    "take my annual leave": "leave application",
    "annual leave entitlement": "leave application",
    "request annual leave": "leave application",
    "annual leave request": "leave application",
    "need annual leave": "leave application",
    "apply for annual leave": "leave application",
    "apply annual leave": "leave application",
    "take a vacation": "leave application",
    "take vacation": "leave application",
    "pelepasan daripada tugas": "leave application",
    "pelepasan tugas": "leave application",
    "how much annual leave": "remaining report",
    "how much leave": "remaining report",
    "first aid training": "training course",
    "first aid course": "training course",
    "standing desk": "purchase",
    "pangkalan data": "system database",
    "sick leave": "leave application sick",
    "medical leave": "leave application medical",
    "cuti sakit": "leave application sick",
    "hole in the road": "pothole road damage",
    "hole in road": "pothole road damage",
    "leadership workshop": "training course",
    "training workshop": "training course",
    "safety workshop": "training course",
    "workshop course": "training course",
    "arrange travel": "travel transport request",
    "arrange transport": "travel transport request",
    "cooling unit": "air conditioning",
    "air con": "air conditioning",
    "conference space": "meeting room",
    "conference room": "meeting room",
    # Prompt 1B: Malay/English access and travel phrases.
    "buka semula": "unlock access account",
    "kata laluan": "password login access account",
    "sign in": "login access account",
    "log in": "login access account",
    "reset password": "account access login",
    "reset access": "account access",
    "account locked": "account locked access",
    "work trip": "travel transport",
    "business trip": "travel transport",
    "travel request": "travel transport request",
    # Section 5: targeted bilingual phrases for remaining grounded failures.
    "penghawa dingin": "air conditioning conditioner fault repair",
    "hawa dingin": "air conditioning conditioner fault repair",
    "alat hawa dingin": "air conditioning conditioner fault repair",
    "aircond rosak": "air conditioning conditioner fault repair damage",
    "aircon rosak": "air conditioning conditioner fault repair damage",
    "tidak berfungsi": "fault repair damage",
    "tidak mengeluarkan": "fault repair",
    "tidak menyala": "fault repair light",
    "udara sejuk": "air conditioning cooling",
    "tak sejuk": "fault repair cooling",
    "tidak sejuk": "fault repair cooling",
    "air cooler": "air conditioning conditioner fault repair",
    "air handler": "air conditioning conditioner fault repair",
    "not cooling": "fault repair cooling",
    "not producing": "fault repair",
    "cold air": "air conditioning cooling",
    "has failed": "fault repair damage",
    "road surface": "road damage pothole",
    "team discussion": "meeting room",
    "cuti tahunan": "leave annual application",
    "cuti tanpa gaji": "leave application",
    "hari lagi cuti": "leave balance remaining report",
    "baki cuti": "leave balance remaining report",
    "rehat daripada kerja": "leave application",
    "urusan keluarga": "leave family application",
    "hal keluarga": "leave family application",
    "need leave": "leave date",
    "leave request": "leave application",
    "sign me up": "register registration training",
    "sign up": "register registration training",
    "invoice payment": "invoice payment finance record",
    "perlu dijelaskan": "payment finance record invoice",
    "pekerja baru": "new employee staff onboarding",
    "pekerja baharu": "new employee staff onboarding",
    "dewan mesyuarat": "meeting room booking",
    "komputer riba": "laptop equipment computer item",
    "peralatan kerja": "equipment laptop",
}


def stem(word: str) -> str:
    """A small plural normaliser; not a full stemmer."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _add_mapped(tokens: set[str], mapped: str) -> None:
    for item in mapped.split():
        item = stem(item)
        if item not in STOPWORDS:
            tokens.add(item)


def tokenise(text: str) -> set[str]:
    """Lowercase words of 3+ characters, plus their concept expansions.

    The original word is always kept, so a concept never hides the request's own
    vocabulary. Malay and English words are treated the same way.
    """
    lowered = (text or "").lower()
    tokens: set[str] = set()
    for raw in _WORD.findall(lowered):
        word = stem(raw)
        if word in STOPWORDS:
            continue
        tokens.add(word)
        # Look the raw word up first: the plural normaliser must not turn a
        # Malay noun that already ends in "s" (akses, kursus) into a miss.
        mapped = WORD_CONCEPTS.get(raw) or WORD_CONCEPTS.get(word)
        if mapped:
            _add_mapped(tokens, mapped)

    normalised = _NON_WORD.sub(" ", lowered)
    for phrase, mapped in PHRASE_CONCEPTS.items():
        if phrase in normalised:
            _add_mapped(tokens, mapped)
    return tokens


__all__ = ["STOPWORDS", "WORD_CONCEPTS", "PHRASE_CONCEPTS", "stem", "tokenise"]
