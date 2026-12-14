"""C4.4 — independent matching dataset (author-written, frozen before first run).

Purpose
-------
C4.3 measured matching on 54 cases, and its second set shared vocabulary with the
final lexicon. This dataset gives C4.4 three clean splits:

* ``DEV_CASES``          — 62 cases for development checks. Not used for claims.
* ``VALIDATION_CASES``   — 62 cases used for calibration and threshold checks.
* ``HOLDOUT_CASES``      — 62 cases run once, after all tuning, for the final report.

That is 186 cases in total (`ALL_CASES`).

The holdout set must not be used to change the lexicon, weights or thresholds.

Provenance
----------
* Author: the C4.4 implementer (the same person who wrote the C4.3 lexicon).
* Written: 2026-12-13, from the 14-template catalogue only. No request string is
  copied from ``c43_dataset.py``; a test enforces this.
* Labels: author-written. Each case names one template, or NO_MATCH, AMBIGUOUS,
  or CLARIFY. Labels are frozen before the first evaluation run.
* Independence: this is a frozen author-written holdout, not a second-annotator
  set. The module owner must review the labels. The documents must say so.
* Disagreement policy: a label that cannot be defended from the template's stated
  purpose and steps is removed, not relabelled after seeing a result.

Outcomes
--------
* ``MATCH``    — exactly one template fits.
* ``NO_MATCH`` — no template fits the request.
* ``AMBIGUOUS``— two templates fit equally (the two travel rows, or the two
  report rows), so a person must choose.
* ``CLARIFY``  — the request is too vague to route; the correct action is to ask
  the sender for details, which the matcher must express as a rejection.

CLARIFY is a dataset label only. The product has no clarification status; the
harness scores CLARIFY as a correct rejection.
"""

from __future__ import annotations

from typing import Any

from .c43_dataset import TEMPLATES as _C43_TEMPLATES

# The production catalogue is the same 14 rows. Reusing it keeps the evaluation
# honest: only the requests are new.
TEMPLATES: list[dict[str, Any]] = _C43_TEMPLATES

DATASET_VERSION = "c44-1.0"
AUTHORED_ON = "2026-12-13"


def _case(
    case_id: str,
    split: str,
    language: str,
    tag: str,
    request: str,
    expected: str | None,
    expected_outcome: str = "MATCH",
) -> dict[str, Any]:
    return {
        "id": case_id,
        "split": split,
        "language": language,
        "tag": tag,
        "request": request,
        "expected": expected,
        "expected_outcome": expected_outcome,
    }


DEV_CASES: list[dict[str, Any]] = [
    # Malay — direct requests.
    _case("d-ms-01", "dev", "ms", "malay", "Saya hendak memohon cuti tahunan selama empat hari bulan depan", "leave"),
    _case("d-ms-02", "dev", "ms", "malay", "Cuti sakit dua hari, surat doktor sudah saya lampirkan", "leave"),
    _case("d-ms-03", "dev", "ms", "malay", "Penghawa dingin bilik mesyuarat tidak mengeluarkan udara sejuk", "maintenance"),
    _case("d-ms-04", "dev", "ms", "malay", "Paip sinki di pantri bocor dan air bertakung", "maintenance"),
    _case("d-ms-05", "dev", "ms", "malay", "Ada lubang besar di jalan masuk ke kampus", "pothole"),
    _case("d-ms-06", "dev", "ms", "malay", "Invois pembekal alat tulis sudah diterima, minta proses pembayaran", "invoice"),
    _case("d-ms-07", "dev", "ms", "malay", "Saya ingin memesan kerusi ergonomik untuk bilik kerja", "procurement"),
    _case("d-ms-08", "dev", "ms", "malay", "Tempah bilik mesyuarat untuk mesyuarat bajet hari Khamis", "room"),
    _case("d-ms-09", "dev", "ms", "malay", "Akaun sistem sumber manusia saya terkunci, mohon buka semula", "itaccess"),
    _case("d-ms-10", "dev", "ms", "malay", "Pekerja baharu mula bekerja minggu depan, sediakan akaun dan komputer", "onboarding"),
    _case("d-ms-11", "dev", "ms", "malay", "Daftarkan saya untuk kursus pengurusan risiko bulan hadapan", "training"),
    _case("d-ms-12", "dev", "ms", "malay", "Berapa hari lagi cuti tahunan saya tinggal", "leave_report"),
    # Malay — paraphrase, typo and short forms.
    _case("d-ms-13", "dev", "ms", "paraphrase", "Saya perlukan rehat daripada kerja kerana urusan keluarga", "leave"),
    _case("d-ms-14", "dev", "ms", "typo", "aircond rosak, tolong baiki segera", "maintenance"),
    _case("d-ms-15", "dev", "ms", "short", "mohon cuti", "leave"),
    _case("d-ms-16", "dev", "ms", "ambiguity", "Saya perlu ke Kuala Terengganu untuk urusan kerja minggu depan", None, "AMBIGUOUS"),
    # Malay — rejection and clarification.
    _case("d-ms-17", "dev", "ms", "no_match", "Pesanan makan tengah hari untuk pasukan esok", None, "NO_MATCH"),
    _case("d-ms-18", "dev", "ms", "clarify", "Tolong uruskan permohonan ini segera", None, "CLARIFY"),
    # English — direct requests.
    _case("d-en-01", "dev", "en", "english", "I would like to request annual leave for the first week of January", "leave"),
    _case("d-en-02", "dev", "en", "english", "Please approve my sick leave for two days, the clinic gave me a note", "leave"),
    _case("d-en-03", "dev", "en", "english", "The air conditioning in the meeting room is not cooling", "maintenance"),
    _case("d-en-04", "dev", "en", "english", "The kitchen tap is leaking and water is pooling on the floor", "maintenance"),
    _case("d-en-05", "dev", "en", "english", "There is a deep pothole at the entrance road to the campus", "pothole"),
    _case("d-en-06", "dev", "en", "english", "A supplier invoice for office supplies has arrived, please process the payment", "invoice"),
    _case("d-en-07", "dev", "en", "english", "Please approve the purchase of two laptops for the project team", "procurement"),
    _case("d-en-08", "dev", "en", "english", "Book the meeting room for the budget review on Thursday", "room"),
    _case("d-en-09", "dev", "en", "english", "My HR system account is locked, please unlock it", "itaccess"),
    _case("d-en-10", "dev", "en", "english", "A new employee starts next week, please prepare the account and laptop", "onboarding"),
    _case("d-en-11", "dev", "en", "english", "Sign me up for the risk management course next month", "training"),
    _case("d-en-12", "dev", "en", "english", "How many annual leave days do I have left", "leave_report"),
    _case("d-en-13", "dev", "en", "english", "Summarise the monthly sales figures in a Word document", "legacy_report"),
    _case("d-en-14", "dev", "en", "english", "Create the maintenance summary document from the attached report", "report_maintenance"),
    # English — paraphrase and short forms.
    _case("d-en-15", "dev", "en", "paraphrase", "I need time away from work for a family matter", "leave"),
    _case("d-en-16", "dev", "en", "paraphrase", "Our office air cooler is not producing cold air", "maintenance"),
    _case("d-en-17", "dev", "en", "paraphrase", "Can we book the conference room for the team on Tuesday", "room"),
    _case("d-en-18", "dev", "en", "short", "need leave", "leave"),
    _case("d-en-19", "dev", "en", "short", "book room", "room"),
    # English — ambiguity and rejection.
    _case("d-en-20", "dev", "en", "ambiguity", "I need to book a flight for a client meeting in Penang", None, "AMBIGUOUS"),
    _case("d-en-21", "dev", "en", "ambiguity", "Please arrange my business trip to Singapore next month", None, "AMBIGUOUS"),
    _case("d-en-22", "dev", "en", "ambiguity", "Summarise the attached report for me", None, "AMBIGUOUS"),
    _case("d-en-23", "dev", "en", "no_match", "The office printer is jamming on every page", None, "NO_MATCH"),
    _case("d-en-24", "dev", "en", "no_match", "Please arrange lunch for the project team tomorrow", None, "NO_MATCH"),
    _case("d-en-25", "dev", "en", "no_match", "I need to return a library book", None, "NO_MATCH"),
    _case("d-en-26", "dev", "en", "no_match", "Schedule the annual fire drill", None, "NO_MATCH"),
    _case("d-en-27", "dev", "en", "clarify", "Please handle this for me", None, "CLARIFY"),
    _case("d-en-28", "dev", "en", "clarify", "See attached, urgent request", None, "CLARIFY"),
    # Mixed Malay and English.
    _case("d-mx-01", "dev", "mixed", "mixed", "Nak apply annual leave for next Friday", "leave"),
    _case("d-mx-02", "dev", "mixed", "mixed", "Aircon bilik saya tak sejuk, please check", "maintenance"),
    _case("d-mx-03", "dev", "mixed", "mixed", "Nak book meeting room untuk discussion projek", "room"),
    _case("d-mx-04", "dev", "mixed", "mixed", "Invois vendor dah masuk, please proceed payment", "invoice"),
    _case("d-mx-05", "dev", "mixed", "mixed", "Saya need access to the payroll system", "itaccess"),
    _case("d-mx-06", "dev", "mixed", "mixed", "New staff start Monday, please setup laptop dan email", "onboarding"),
    _case("d-mx-07", "dev", "mixed", "mixed", "Daftar saya untuk training course next week", "training"),
    _case("d-mx-08", "dev", "mixed", "mixed", "Berapa balance leave saya tahun ini", "leave_report"),
    _case("d-mx-09", "dev", "mixed", "mixed", "Road ada pothole besar near the gate, please repair", "pothole"),
    _case("d-mx-10", "dev", "mixed", "mixed", "Tolong check this request untuk saya", None, "CLARIFY"),
    _case("d-ms-19", "dev", "ms", "no_match", "Tolong tempah katering untuk majlis syarikat", None, "NO_MATCH"),
    _case("d-en-29", "dev", "en", "no_match", "Design a poster for the safety campaign", None, "NO_MATCH"),
    _case("d-en-30", "dev", "en", "no_match", "Book a hotel for my personal holiday", None, "NO_MATCH"),
    _case("d-en-31", "dev", "en", "no_match", "Check the status of my visa application", None, "NO_MATCH"),
    _case("d-mx-11", "dev", "mixed", "no_match", "Tolong hantar courier untuk ambil dokumen ini", None, "NO_MATCH"),
    _case("d-mx-12", "dev", "mixed", "no_match", "Update my staff directory photo", None, "NO_MATCH"),
]


VALIDATION_CASES: list[dict[str, Any]] = [
    # Malay.
    _case("v-ms-01", "validation", "ms", "malay", "Saya ingin bercuti selama seminggu pada bulan Mac", "leave"),
    _case("v-ms-02", "validation", "ms", "malay", "Boleh mohon cuti kecemasan esok, ada kematian dalam keluarga", "leave"),
    _case("v-ms-03", "validation", "ms", "malay", "Lampu koridor tingkat tiga rosak sejak semalam", "maintenance"),
    _case("v-ms-04", "validation", "ms", "malay", "Pintu bilik stor tidak boleh ditutup, tolong hantar tukang", "maintenance"),
    _case("v-ms-05", "validation", "ms", "malay", "Jalan di hadapan surau retak dan berbahaya", "pothole"),
    _case("v-ms-06", "validation", "ms", "malay", "Bil daripada syarikat pembersihan perlu dijelaskan minggu ini", "invoice"),
    _case("v-ms-07", "validation", "ms", "malay", "Permohonan beli dua komputer riba untuk pasukan projek", "procurement"),
    _case("v-ms-08", "validation", "ms", "malay", "Kami perlukan ruang mesyuarat untuk lapan orang esok pagi", "room"),
    _case("v-ms-09", "validation", "ms", "malay", "Saya perlukan kebenaran masuk ke pangkalan data kewangan", "itaccess"),
    _case("v-ms-10", "validation", "ms", "malay", "Kakitangan baru masuk Isnin, sediakan komputer dan akaun emel", "onboarding"),
    _case("v-ms-11", "validation", "ms", "malay", "Saya mahu mendaftar untuk latihan keselamatan jalan raya", "training"),
    _case("v-ms-12", "validation", "ms", "malay", "Sila hantar penyata baki cuti saya untuk tahun ini", "leave_report"),
    _case("v-ms-13", "validation", "ms", "paraphrase", "Saya perlukan pelepasan daripada tugas untuk menjaga ibu saya", "leave"),
    _case("v-ms-14", "validation", "ms", "typo", "aircon tak sejuk langsung, repair please", "maintenance"),
    _case("v-ms-15", "validation", "ms", "ambiguity", "Saya ada urusan kerja di Johor, tolong atur perjalanan", None, "AMBIGUOUS"),
    _case("v-ms-16", "validation", "ms", "no_match", "Tolong beli kek untuk sambutan hari jadi", None, "NO_MATCH"),
    _case("v-ms-17", "validation", "ms", "no_match", "Saya perlu memperbaharui pasport saya", None, "NO_MATCH"),
    _case("v-ms-18", "validation", "ms", "clarify", "Mohon tindakan untuk perkara di bawah", None, "CLARIFY"),
    # English.
    _case("v-en-01", "validation", "en", "english", "I want to take my annual leave in the last week of March", "leave"),
    _case("v-en-02", "validation", "en", "english", "My leave application was rejected by mistake, please review it", "leave"),
    _case("v-en-03", "validation", "en", "english", "The office air conditioner is making a loud noise and blows warm air", "maintenance"),
    _case("v-en-04", "validation", "en", "english", "A ceiling light in the reception area is flickering", "maintenance"),
    _case("v-en-05", "validation", "en", "english", "The back lane near the workshop has a large hole", "pothole"),
    _case("v-en-06", "validation", "en", "english", "We received a bill from a supplier and need it paid this month", "invoice"),
    _case("v-en-07", "validation", "en", "english", "I would like to order a standing desk for the office", "procurement"),
    _case("v-en-08", "validation", "en", "english", "Reserve a meeting room for six people on Monday afternoon", "room"),
    _case("v-en-09", "validation", "en", "english", "Please give me access to the project management system", "itaccess"),
    _case("v-en-10", "validation", "en", "english", "We have a new hire joining on the first of next month", "onboarding"),
    _case("v-en-11", "validation", "en", "english", "I want to attend the first aid training in April", "training"),
    _case("v-en-12", "validation", "en", "english", "Tell me how much annual leave I still have", "leave_report"),
    _case("v-en-13", "validation", "en", "english", "Turn the monthly sales spreadsheet into a short report", "legacy_report"),
    _case("v-en-14", "validation", "en", "english", "Read the maintenance report and write the summary document", "report_maintenance"),
    _case("v-en-15", "validation", "en", "paraphrase", "I would like to take a vacation next month", "leave"),
    _case("v-en-16", "validation", "en", "paraphrase", "The air conditioning unit is faulty again", "maintenance"),
    _case("v-en-17", "validation", "en", "paraphrase", "Can we reserve a conference room for the team meeting", "room"),
    _case("v-en-18", "validation", "en", "short", "need a room booking", "room"),
    _case("v-en-19", "validation", "en", "short", "invoice payment please", "invoice"),
    _case("v-en-20", "validation", "en", "ambiguity", "Book transport for my work trip to Ipoh", None, "AMBIGUOUS"),
    _case("v-en-21", "validation", "en", "ambiguity", "I need a summary of the attached report", None, "AMBIGUOUS"),
    _case("v-en-22", "validation", "en", "no_match", "Please water the plants in the lobby", None, "NO_MATCH"),
    _case("v-en-23", "validation", "en", "no_match", "Arrange a team photo for the newsletter", None, "NO_MATCH"),
    _case("v-en-24", "validation", "en", "no_match", "I need to renew my driving licence", None, "NO_MATCH"),
    _case("v-en-25", "validation", "en", "clarify", "Please action the attached item", None, "CLARIFY"),
    _case("v-en-26", "validation", "en", "clarify", "I need help with something urgent", None, "CLARIFY"),
    # Mixed.
    _case("v-mx-01", "validation", "mixed", "mixed", "Saya nak mohon leave for three days", "leave"),
    _case("v-mx-02", "validation", "mixed", "mixed", "AC rosak di bilik saya, please send technician", "maintenance"),
    _case("v-mx-03", "validation", "mixed", "mixed", "Book bilik mesyuarat untuk meeting esok", "room"),
    _case("v-mx-04", "validation", "mixed", "mixed", "Supplier invoice dah sampai, please process", "invoice"),
    _case("v-mx-05", "validation", "mixed", "mixed", "Saya perlu access ke sistem HR", "itaccess"),
    _case("v-mx-06", "validation", "mixed", "mixed", "Staff baru start next week, setup email dan laptop", "onboarding"),
    _case("v-mx-07", "validation", "mixed", "mixed", "Daftar saya untuk safety training", "training"),
    _case("v-mx-08", "validation", "mixed", "mixed", "How many cuti days do I have left", "leave_report"),
    _case("v-mx-09", "validation", "mixed", "mixed", "Pothole besar di road depan office", "pothole"),
    _case("v-mx-10", "validation", "mixed", "mixed", "Tolong arrange my business trip", None, "AMBIGUOUS"),
    _case("v-mx-11", "validation", "mixed", "mixed", "Boleh check this request untuk saya", None, "CLARIFY"),
    _case("v-mx-12", "validation", "mixed", "mixed", "Tolong hantar parcel ini ke pejabat cawangan", None, "NO_MATCH"),
    _case("v-ms-19", "validation", "ms", "no_match", "Saya ingin menempah tiket bas untuk balik kampung", None, "NO_MATCH"),
    _case("v-en-27", "validation", "en", "no_match", "Renew my professional membership", None, "NO_MATCH"),
    _case("v-en-28", "validation", "en", "no_match", "Schedule a dentist appointment for me", None, "NO_MATCH"),
    _case("v-en-29", "validation", "en", "no_match", "Replace the batteries in the wall clock", None, "NO_MATCH"),
    _case("v-mx-13", "validation", "mixed", "no_match", "Tolong booking hotel untuk percutian keluarga", None, "NO_MATCH"),
    _case("v-mx-14", "validation", "mixed", "no_match", "Check my exam results online", None, "NO_MATCH"),
]


HOLDOUT_CASES: list[dict[str, Any]] = [
    # Malay. Vocabulary is deliberately varied; several words are absent from the
    # C4.3 lexicon, so weak generalisation shows up instead of being hidden.
    _case("h-ms-01", "holdout", "ms", "malay", "Saya ingin mengambil cuti tahunan pada minggu pertama Jun", "leave"),
    _case("h-ms-02", "holdout", "ms", "malay", "Permohonan cuti tanpa gaji untuk tiga hari", "leave"),
    _case("h-ms-03", "holdout", "ms", "malay", "Alat hawa dingin di bilik latihan tidak berfungsi", "maintenance"),
    _case("h-ms-04", "holdout", "ms", "malay", "Siling bilik fail bocor dan menitis ke lantai", "maintenance"),
    _case("h-ms-05", "holdout", "ms", "malay", "Terdapat kerosakan jalan di simpang masuk taman perumahan", "pothole"),
    _case("h-ms-06", "holdout", "ms", "malay", "Syarikat pembekal menghantar invois untuk perkhidmatan bulan lepas", "invoice"),
    _case("h-ms-07", "holdout", "ms", "malay", "Saya ingin membuat pesanan lima kerusi pejabat", "procurement"),
    _case("h-ms-08", "holdout", "ms", "malay", "Sila tempahkan dewan mesyuarat untuk taklimat kakitangan", "room"),
    _case("h-ms-09", "holdout", "ms", "malay", "Kata laluan sistem gaji saya tidak diterima", "itaccess"),
    _case("h-ms-10", "holdout", "ms", "malay", "Pekerja baru akan melapor diri pada hari Isnin", "onboarding"),
    _case("h-ms-11", "holdout", "ms", "malay", "Saya berminat menyertai program latihan kepimpinan", "training"),
    _case("h-ms-12", "holdout", "ms", "malay", "Berapakah baki cuti tahunan yang belum saya gunakan", "leave_report"),
    _case("h-ms-13", "holdout", "ms", "paraphrase", "Saya perlukan masa untuk menguruskan hal keluarga di kampung", "leave"),
    _case("h-ms-14", "holdout", "ms", "typo", "penghawa dingin rosak, tolong hantar orang baiki", "maintenance"),
    _case("h-ms-15", "holdout", "ms", "ambiguity", "Saya perlu pergi ke Sabah untuk urusan rasmi", None, "AMBIGUOUS"),
    _case("h-ms-16", "holdout", "ms", "no_match", "Tolong tempah katering untuk mesyuarat", None, "NO_MATCH"),
    _case("h-ms-17", "holdout", "ms", "no_match", "Saya ingin menukar gambar profil saya", None, "NO_MATCH"),
    _case("h-ms-18", "holdout", "ms", "clarify", "Sila ambil tindakan segera", None, "CLARIFY"),
    # English.
    _case("h-en-01", "holdout", "en", "english", "I plan to use my annual leave entitlement in December", "leave"),
    _case("h-en-02", "holdout", "en", "english", "Please record two days of medical leave for me", "leave"),
    _case("h-en-03", "holdout", "en", "english", "The air handler in the server room has failed", "maintenance"),
    _case("h-en-04", "holdout", "en", "english", "A window on the second floor is cracked and lets in rain", "maintenance"),
    _case("h-en-05", "holdout", "en", "english", "Part of the road surface near the bus stop has collapsed", "pothole"),
    _case("h-en-06", "holdout", "en", "english", "The vendor sent a bill for the equipment we ordered", "invoice"),
    _case("h-en-07", "holdout", "en", "english", "We need to buy four monitors for the design team", "procurement"),
    _case("h-en-08", "holdout", "en", "english", "Can I reserve the large meeting room for a workshop", "room"),
    _case("h-en-09", "holdout", "en", "english", "I cannot sign in to the finance reporting system", "itaccess"),
    _case("h-en-10", "holdout", "en", "english", "Please prepare everything for the new joiner on Monday", "onboarding"),
    _case("h-en-11", "holdout", "en", "english", "I want to enrol in the data protection training", "training"),
    _case("h-en-12", "holdout", "en", "english", "What is my remaining leave balance for this year", "leave_report"),
    _case("h-en-13", "holdout", "en", "english", "Turn the monthly sales report into a summary document", "legacy_report"),
    _case("h-en-14", "holdout", "en", "english", "Summarise the tables in the maintenance report", "report_maintenance"),
    _case("h-en-15", "holdout", "en", "paraphrase", "I need some days off to look after my child", "leave"),
    _case("h-en-16", "holdout", "en", "paraphrase", "The office is too warm because the air conditioning is broken", "maintenance"),
    _case("h-en-17", "holdout", "en", "paraphrase", "We need a space for a team discussion on Friday", "room"),
    _case("h-en-18", "holdout", "en", "short", "leave request", "leave"),
    _case("h-en-19", "holdout", "en", "short", "room for meeting", "room"),
    _case("h-en-20", "holdout", "en", "ambiguity", "Please organise travel for the audit visit", None, "AMBIGUOUS"),
    _case("h-en-21", "holdout", "en", "ambiguity", "Give me a summary of the attached document", None, "AMBIGUOUS"),
    _case("h-en-22", "holdout", "en", "no_match", "Replace the toner in the photocopier", None, "NO_MATCH"),
    _case("h-en-23", "holdout", "en", "no_match", "Book a table for the team dinner", None, "NO_MATCH"),
    _case("h-en-24", "holdout", "en", "no_match", "I lost my office access card", None, "NO_MATCH"),
    _case("h-en-25", "holdout", "en", "clarify", "Please look into this matter", None, "CLARIFY"),
    _case("h-en-26", "holdout", "en", "clarify", "Urgent, kindly assist", None, "CLARIFY"),
    # Mixed.
    _case("h-mx-01", "holdout", "mixed", "mixed", "Saya nak apply cuti for next Monday", "leave"),
    _case("h-mx-02", "holdout", "mixed", "mixed", "Aircond rosak lagi, please repair before meeting", "maintenance"),
    _case("h-mx-03", "holdout", "mixed", "mixed", "Tempah meeting room untuk workshop petang", "room"),
    _case("h-mx-04", "holdout", "mixed", "mixed", "Bill dari supplier dah sampai, need payment", "invoice"),
    _case("h-mx-05", "holdout", "mixed", "mixed", "Saya tak boleh login ke system HR", "itaccess"),
    _case("h-mx-06", "holdout", "mixed", "mixed", "New staff next Monday, prepare laptop dan account", "onboarding"),
    _case("h-mx-07", "holdout", "mixed", "mixed", "Nak register untuk course first aid", "training"),
    _case("h-mx-08", "holdout", "mixed", "mixed", "Berapa leave balance saya sekarang", "leave_report"),
    _case("h-mx-09", "holdout", "mixed", "mixed", "Jalan berlubang near guard house, please fix", "pothole"),
    _case("h-mx-10", "holdout", "mixed", "mixed", "Tolong book travel untuk site visit", None, "AMBIGUOUS"),
    _case("h-mx-11", "holdout", "mixed", "mixed", "Boleh handle this untuk saya", None, "CLARIFY"),
    _case("h-mx-12", "holdout", "mixed", "mixed", "Saya perlu tukar nombor telefon dalam profil", None, "NO_MATCH"),
    _case("h-ms-19", "holdout", "ms", "no_match", "Tolong hantar bunga untuk majlis penghargaan", None, "NO_MATCH"),
    _case("h-en-27", "holdout", "en", "no_match", "Create a logo for the new project", None, "NO_MATCH"),
    _case("h-en-28", "holdout", "en", "no_match", "Register for the charity marathon", None, "NO_MATCH"),
    _case("h-en-29", "holdout", "en", "no_match", "Update the office floor plan", None, "NO_MATCH"),
    _case("h-mx-13", "holdout", "mixed", "no_match", "Tolong check my visa status", None, "NO_MATCH"),
    _case("h-mx-14", "holdout", "mixed", "no_match", "Saya perlu tukar tayar kereta", None, "NO_MATCH"),
]


ALL_CASES: list[dict[str, Any]] = DEV_CASES + VALIDATION_CASES + HOLDOUT_CASES

SPLITS: dict[str, list[dict[str, Any]]] = {
    "dev": DEV_CASES,
    "validation": VALIDATION_CASES,
    "holdout": HOLDOUT_CASES,
}


__all__ = [
    "TEMPLATES",
    "DEV_CASES",
    "VALIDATION_CASES",
    "HOLDOUT_CASES",
    "ALL_CASES",
    "SPLITS",
    "DATASET_VERSION",
    "AUTHORED_ON",
]
