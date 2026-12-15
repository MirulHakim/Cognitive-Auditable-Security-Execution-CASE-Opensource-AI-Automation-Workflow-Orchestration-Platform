"""C5 — labelled test set for the evidence-based matching confidence.

Purpose
-------
The matcher used to report the model's own confidence for an LLM-chosen match.
In live runs the model gave the same estimate (0.95) for every choice, so the
reported score did not vary. C5 computes the reported confidence from matching
evidence instead (template fit, matched terms, lead over the next best row) and
measures how well that score tracks correctness before any threshold changes.

This dataset is a single frozen calibration set. It is not split and it is not
used to tune the score. The score weights were fixed before the first run.

Provenance
----------
* Author: the C5 implementer. Each request was written by hand on 2026-12-15
  from the 14-template catalogue only.
* No request string is copied from ``c43_dataset.py`` or ``c44_dataset.py``;
  a test enforces this.
* The 14 template rows are reused from ``c43_dataset.TEMPLATES`` so only the
  requests are new.
* Labels are author-written and frozen before the first live run. A label that
  cannot be defended from the template's stated purpose and steps is removed,
  not relabelled after seeing a result.
* Independence: a frozen author-written set, not a second-annotator set.

Outcomes
--------
* ``MATCH``     — exactly one template fits.
* ``NO_MATCH``  — no template fits the request.
* ``AMBIGUOUS`` — two rows are identical (the two travel rows), so a person
  must choose.
* ``CLARIFY``   — the request is too vague to route; the correct action is a
  rejection that asks the sender for details.
"""

from __future__ import annotations

from typing import Any

from .c43_dataset import TEMPLATES as _C43_TEMPLATES
from .c43_dataset import _case as _c43_case

TEMPLATES: list[dict[str, Any]] = _C43_TEMPLATES

DATASET_VERSION = "c5-1.0"
AUTHORED_ON = "2026-12-15"


def _case(
    case_id: str,
    language: str,
    tag: str,
    request: str,
    expected: str | None,
    expected_outcome: str = "MATCH",
) -> dict[str, Any]:
    return _c43_case(
        case_id, "calibration", language, tag, request, expected, expected_outcome
    )


MALAY_CASES: list[dict[str, Any]] = [
    _case("ev-ms-01", "ms", "paraphrase", "Saya ingin memohon cuti rehat selama tiga hari bermula hari Rabu", "leave"),
    _case("ev-ms-02", "ms", "paraphrase", "Boleh saya ambil cuti sakit esok kerana demam?", "leave"),
    _case("ev-ms-03", "ms", "paraphrase", "Permohonan cuti tahunan untuk melawat keluarga di kampung", "leave"),
    _case("ev-ms-04", "ms", "paraphrase", "Saya perlukan cuti kecemasan kerana anak sakit", "leave"),
    _case("ev-ms-05", "ms", "paraphrase", "Penghawa dingin di bilik fail tidak berfungsi dan bocor", "maintenance"),
    _case("ev-ms-06", "ms", "paraphrase", "Lampu tangga utama rosak, sila hantar juruteknik", "maintenance"),
    _case("ev-ms-07", "ms", "paraphrase", "Paip tandas di tingkat dua tersumbat", "maintenance"),
    _case("ev-ms-08", "ms", "paraphrase", "Pintu lif rosak dan tidak mahu menutup", "maintenance"),
    _case("ev-ms-09", "ms", "paraphrase", "Invois daripada pembekal perabot sudah diterima untuk pembayaran", "invoice"),
    _case("ev-ms-10", "ms", "paraphrase", "Sila proses bayaran bil syarikat pembersihan bulan ini", "invoice"),
    _case("ev-ms-11", "ms", "paraphrase", "Bil invois untuk alat tulis perlu disemak dan dibayar", "invoice"),
    _case("ev-ms-12", "ms", "paraphrase", "Saya ingin menempah bilik mesyuarat untuk lima belas orang petang ini", "room"),
    _case("ev-ms-13", "ms", "paraphrase", "Tempahan bilik taklimat untuk Khamis depan pukul sepuluh", "room"),
    _case("ev-ms-14", "ms", "paraphrase", "Boleh reserve ruang mesyuarat untuk pasukan kewangan?", "room"),
    _case("ev-ms-15", "ms", "paraphrase", "Akaun saya untuk sistem kewangan terkunci, mohon buka akses", "itaccess"),
    _case("ev-ms-16", "ms", "paraphrase", "Saya perlukan akses masuk ke pangkalan data sumber manusia", "itaccess"),
    _case("ev-ms-17", "ms", "paraphrase", "Mohon kebenaran sistem pengurusan projek untuk pekerja baru", "itaccess"),
    _case("ev-ms-18", "ms", "paraphrase", "Pekerja baharu akan mula bekerja hari Isnin, sediakan komputer riba dan emel", "onboarding"),
    _case("ev-ms-19", "ms", "paraphrase", "Sila siapkan akaun sistem dan peralatan untuk kakitangan baharu", "onboarding"),
    _case("ev-ms-20", "ms", "paraphrase", "Staf baru masuk bulan depan, perlu meja dan komputer", "onboarding"),
    _case("ev-ms-21", "ms", "paraphrase", "Jalan masuk ke kawasan kilang berlubang dan berbahaya", "pothole"),
    _case("ev-ms-22", "ms", "paraphrase", "Ada lubang besar di jalan raya hadapan gerbang utama", "pothole"),
    _case("ev-ms-23", "ms", "paraphrase", "Permukaan jalan di belakang dewan rosak teruk", "pothole"),
    _case("ev-ms-24", "ms", "paraphrase", "Mohon kelulusan untuk membeli lima kerusi pejabat baharu", "procurement"),
    _case("ev-ms-25", "ms", "paraphrase", "Permohonan pembelian pencetak untuk jabatan kewangan", "procurement"),
    _case("ev-ms-26", "ms", "paraphrase", "Saya ingin memohon belanjawan untuk membeli komputer riba tambahan", "procurement"),
    _case("ev-ms-27", "ms", "paraphrase", "Sila daftarkan nama saya untuk kursus pengurusan masa bulan depan", "training"),
    _case("ev-ms-28", "ms", "paraphrase", "Permohonan menyertai latihan keselamatan kebakaran pada hari Selasa", "training"),
    _case("ev-ms-29", "ms", "paraphrase", "Saya berminat untuk menghadiri kursus kepimpinan", "training"),
    _case("ev-ms-30", "ms", "paraphrase", "Tolong maklumkan baki cuti tahunan saya yang tinggal", "leave_report"),
    _case("ev-ms-31", "ms", "paraphrase", "Berapakah baki cuti saya untuk tahun ini?", "leave_report"),
    _case("ev-ms-32", "ms", "paraphrase", "Mohon laporan baki cuti bagi kakitangan ini", "leave_report"),
    _case("ev-ms-33", "ms", "paraphrase", "Hasilkan laporan bulanan daripada fail jualan yang saya lampirkan", "legacy_report"),
    _case("ev-ms-34", "ms", "paraphrase", "Saya perlukan dokumen ringkasan jualan bulanan", "legacy_report"),
    _case("ev-ms-35", "ms", "paraphrase", "Sila baca laporan penyelenggaraan ini dan sediakan ringkasan berkaitan", "report_maintenance"),
    _case("ev-ms-36", "ms", "paraphrase", "Ekstrak jadual penyelenggaraan dan hasilkan dokumen ringkasan", "report_maintenance"),
]

ENGLISH_CASES: list[dict[str, Any]] = [
    _case("ev-en-01", "en", "paraphrase", "I have to take three days of annual leave starting Wednesday", "leave"),
    _case("ev-en-02", "en", "paraphrase", "Requesting sick leave tomorrow, I have a doctor's letter", "leave"),
    _case("ev-en-03", "en", "paraphrase", "I would like to request emergency leave for a family matter", "leave"),
    _case("ev-en-04", "en", "paraphrase", "Please approve my leave for next Monday and Tuesday", "leave"),
    _case("ev-en-05", "en", "paraphrase", "The air conditioner in the records room leaks water", "maintenance"),
    _case("ev-en-06", "en", "paraphrase", "A light on the second floor staircase is broken", "maintenance"),
    _case("ev-en-07", "en", "paraphrase", "The toilet flush in the west washroom is not working", "maintenance"),
    _case("ev-en-08", "en", "paraphrase", "The lift door will not close, please send a technician", "maintenance"),
    _case("ev-en-09", "en", "paraphrase", "A bill from our cleaning supplier arrived and must be paid", "invoice"),
    _case("ev-en-10", "en", "paraphrase", "Please verify the supplier invoice and record the payment", "invoice"),
    _case("ev-en-11", "en", "paraphrase", "The invoice for office furniture needs payment this week", "invoice"),
    _case("ev-en-12", "en", "paraphrase", "I would like to reserve a meeting room for twelve people", "room"),
    _case("ev-en-13", "en", "paraphrase", "Please book the training room for Thursday at ten", "room"),
    _case("ev-en-14", "en", "paraphrase", "Is a conference room free for the finance team tomorrow?", "room"),
    _case("ev-en-15", "en", "paraphrase", "My account on the finance system is locked, please unlock it", "itaccess"),
    _case("ev-en-16", "en", "paraphrase", "I need access permission for the payroll system", "itaccess"),
    _case("ev-en-17", "en", "paraphrase", "Please grant system access for the new project employee", "itaccess"),
    _case("ev-en-18", "en", "paraphrase", "A new staff member joins on Monday, please prepare a laptop and email", "onboarding"),
    _case("ev-en-19", "en", "paraphrase", "Please set up equipment and accounts for the new hire", "onboarding"),
    _case("ev-en-20", "en", "paraphrase", "New employee starting next week needs a desk and computer", "onboarding"),
    _case("ev-en-21", "en", "paraphrase", "There is a deep hole on the road to the loading bay", "pothole"),
    _case("ev-en-22", "en", "paraphrase", "The road surface near the main gate has collapsed", "pothole"),
    _case("ev-en-23", "en", "paraphrase", "Please repair the damaged road in front of the warehouse", "pothole"),
    _case("ev-en-24", "en", "paraphrase", "Please approve the purchase of five office chairs", "procurement"),
    _case("ev-en-25", "en", "paraphrase", "I need to order two printers for the finance department", "procurement"),
    _case("ev-en-26", "en", "paraphrase", "Purchase request for a new laptop for the design team", "procurement"),
    _case("ev-en-27", "en", "paraphrase", "Register me for the time management course next month", "training"),
    _case("ev-en-28", "en", "paraphrase", "I want to attend the fire safety training on Tuesday", "training"),
    _case("ev-en-29", "en", "paraphrase", "Please enrol two staff in the leadership course", "training"),
    _case("ev-en-30", "en", "paraphrase", "How many annual leave days remain for me?", "leave_report"),
    _case("ev-en-31", "en", "paraphrase", "Please send my remaining leave balance", "leave_report"),
    _case("ev-en-32", "en", "paraphrase", "I want a statement of the leave days I have left", "leave_report"),
    _case("ev-en-33", "en", "paraphrase", "Turn the attached monthly sales figures into a report document", "legacy_report"),
    _case("ev-en-34", "en", "paraphrase", "Please create the monthly sales report from the spreadsheet", "legacy_report"),
    _case("ev-en-35", "en", "paraphrase", "Read the attached maintenance report and write a summary", "report_maintenance"),
    _case("ev-en-36", "en", "paraphrase", "Extract the tables from the maintenance report and write the summary document", "report_maintenance"),
]

MIXED_CASES: list[dict[str, Any]] = [
    _case("ev-mx-01", "mixed", "code_switch", "Nak apply cuti tahunan for two days next week", "leave"),
    _case("ev-mx-02", "mixed", "code_switch", "Mohon sick leave, ada surat klinik", "leave"),
    _case("ev-mx-03", "mixed", "code_switch", "Aircon bilik mesyuarat rosak, please fix", "maintenance"),
    _case("ev-mx-04", "mixed", "code_switch", "Lampu bilik stor rosak, need technician", "maintenance"),
    _case("ev-mx-05", "mixed", "code_switch", "Supplier invoice sudah sampai, please proceed payment", "invoice"),
    _case("ev-mx-06", "mixed", "code_switch", "Nak tempah meeting room untuk lima orang esok", "room"),
    _case("ev-mx-07", "mixed", "code_switch", "Saya tidak boleh access sistem HR, please reset akaun", "itaccess"),
    _case("ev-mx-08", "mixed", "code_switch", "Staff baru join Monday, sediakan laptop dan email", "onboarding"),
    _case("ev-mx-09", "mixed", "code_switch", "Road depan pejabat ada lubang besar, please repair", "pothole"),
    _case("ev-mx-10", "mixed", "code_switch", "Mohon approve purchase request untuk dua monitor", "procurement"),
    _case("ev-mx-11", "mixed", "code_switch", "Saya nak register untuk training first aid next week", "training"),
    _case("ev-mx-12", "mixed", "code_switch", "Boleh check baki cuti saya tahun ini?", "leave_report"),
]

NEGATIVE_CASES: list[dict[str, Any]] = [
    _case("ev-neg-01", "en", "out_of_catalogue", "Please repair my personal bicycle at home", None, "NO_MATCH"),
    _case("ev-neg-02", "en", "out_of_catalogue", "Order pizza for the team lunch", None, "NO_MATCH"),
    _case("ev-neg-03", "en", "out_of_catalogue", "I need a new passport photo", None, "NO_MATCH"),
    _case("ev-neg-04", "en", "out_of_catalogue", "Please cancel my gym membership", None, "NO_MATCH"),
    _case("ev-neg-05", "en", "out_of_catalogue", "Please arrange a birthday cake for the boss", None, "NO_MATCH"),
    _case("ev-neg-06", "en", "out_of_catalogue", "Book a taxi to the airport for my holiday", None, "NO_MATCH"),
    _case("ev-neg-07", "ms", "out_of_catalogue", "Tolong tempah tiket kapal terbang untuk percutian saya", None, "NO_MATCH"),
    _case("ev-neg-08", "ms", "out_of_catalogue", "Beli baja untuk pokok di rumah saya", None, "NO_MATCH"),
    _case("ev-neg-09", "ms", "out_of_catalogue", "Saya ingin menukar nombor telefon peribadi", None, "NO_MATCH"),
    _case("ev-neg-10", "ms", "out_of_catalogue", "Saya nak beli tiket wayang untuk malam ini", None, "NO_MATCH"),
    _case("ev-neg-11", "mixed", "out_of_catalogue", "Tolong hantar dokumen ini melalui kurier", None, "NO_MATCH"),
    _case("ev-neg-12", "mixed", "out_of_catalogue", "I want to renew my car insurance road tax", None, "NO_MATCH"),
]

AMBIGUOUS_CASES: list[dict[str, Any]] = [
    _case("ev-amb-01", "en", "duplicate_rows", "I need to book transport for a business trip to Malacca", None, "AMBIGUOUS"),
    _case("ev-amb-02", "ms", "duplicate_rows", "Saya perlu mengatur perjalanan kerja ke Kuching", None, "AMBIGUOUS"),
    _case("ev-amb-03", "ms", "duplicate_rows", "Sila tempah tiket bas untuk lawatan kerja pasukan saya", None, "AMBIGUOUS"),
    _case("ev-amb-04", "en", "duplicate_rows", "My manager approved my travel request to Penang", None, "AMBIGUOUS"),
]

CLARIFY_CASES: list[dict[str, Any]] = [
    _case("ev-clr-01", "en", "vague", "Please check this issue and tell me what to do", None, "CLARIFY"),
    _case("ev-clr-02", "en", "vague", "Urgent, kindly advise", None, "CLARIFY"),
    _case("ev-clr-03", "ms", "vague", "Tolong semak perkara ini untuk saya", None, "CLARIFY"),
    _case("ev-clr-04", "ms", "vague", "Sila ambil tindakan segera ke atas perkara di bawah", None, "CLARIFY"),
]

CASES: list[dict[str, Any]] = (
    MALAY_CASES
    + ENGLISH_CASES
    + MIXED_CASES
    + NEGATIVE_CASES
    + AMBIGUOUS_CASES
    + CLARIFY_CASES
)
