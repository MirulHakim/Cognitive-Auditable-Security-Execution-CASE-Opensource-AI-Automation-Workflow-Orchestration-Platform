"""C4.4 — holdout v2 (fresh cases, frozen before its first run).

Why this file exists
--------------------
The first holdout (`c44_dataset.HOLDOUT_CASES`) was seen during the C4.4
evaluation and the follow-up review, so it can no longer support a claim about
the near-duplicate guard. This set is new: it was written after the guard was
implemented, from the same 14-template catalogue, and is run once.

Provenance and limits
---------------------
* Author: the C4.4 implementer (not an independent human annotator).
* Written: 2026-12-14. No request string is copied from `c44_dataset.py`.
* Labels: author-written from each template's purpose and steps, frozen before
  the first run. The module owner has not reviewed them; do not describe this
  as independently validated.
* Production contract is unchanged: CLARIFY is a dataset label only. The
  matcher must answer NO_MATCH (with AMBIGUOUS_MATCH where the tie is real).
* Do not tune the matcher against this set. It is not a tuning split.
"""

from __future__ import annotations

from typing import Any

HOLDOUT_V2_VERSION = "c44-holdout-2.0"
AUTHORED_ON = "2026-12-14"


def _case(
    case_id: str,
    language: str,
    tag: str,
    request: str,
    expected: str | None,
    expected_outcome: str = "MATCH",
) -> dict[str, Any]:
    return {
        "id": case_id,
        "split": "holdout_v2",
        "language": language,
        "tag": tag,
        "request": request,
        "expected": expected,
        "expected_outcome": expected_outcome,
    }


HOLDOUT_CASES: list[dict[str, Any]] = [
    # Malay.
    _case("x-ms-01", "ms", "malay",
          "Saya hendak memohon cuti rehat selama tiga hari kerana urusan keluarga",
          "leave"),
    _case("x-ms-02", "ms", "malay",
          "Lampu di bilik persidangan tidak menyala sejak pagi", "maintenance"),
    _case("x-ms-03", "ms", "malay",
          "Invois daripada pembekal perabot perlu dibayar sebelum hujung bulan",
          "invoice"),
    _case("x-ms-04", "ms", "malay",
          "Saya ingin menempah bilik mesyuarat untuk mesyuarat projek esok", "room"),
    _case("x-ms-05", "ms", "malay",
          "Kata laluan akaun e-mel saya tamat tempoh, mohon set semula", "itaccess"),
    _case("x-ms-06", "ms", "malay",
          "Kami menerima pekerja baharu minggu hadapan, sediakan peralatan kerja",
          "onboarding"),
    _case("x-ms-07", "ms", "malay",
          "Jalan masuk ke tempat letak kereta berlubang dan membahayakan", "pothole"),
    _case("x-ms-08", "ms", "malay",
          "Saya ingin menyertai kursus keselamatan kebakaran", "training"),
    _case("x-ms-09", "ms", "malay",
          "Berapa baki cuti tahunan saya pada tahun ini", "leave_report"),
    _case("x-ms-10", "ms", "no_match",
          "Saya ingin menempah tiket kapal terbang ke London untuk percutian peribadi",
          None, "NO_MATCH"),
    _case("x-ms-11", "ms", "ambiguity",
          "Saya perlu mengatur perjalanan rasmi ke Kuching bulan depan",
          None, "AMBIGUOUS"),
    # Mixed Malay and English.
    _case("x-mx-01", "mixed", "mixed",
          "Nak apply cuti kecemasan sebab ada hal keluarga", "leave"),
    _case("x-mx-02", "mixed", "mixed",
          "Aircond bilik meeting rosak, please arrange repair", "maintenance"),
    _case("x-mx-03", "mixed", "mixed",
          "Supplier dah hantar bill, need process payment", "invoice"),
    _case("x-mx-04", "mixed", "mixed",
          "Nak book meeting room untuk workshop safety", "room"),
    _case("x-mx-05", "mixed", "mixed",
          "Saya tak boleh access system payroll, please reset", "itaccess"),
    _case("x-mx-06", "mixed", "mixed",
          "Staff baru masuk esok, setup laptop dan email", "onboarding"),
    _case("x-mx-07", "mixed", "mixed",
          "Ada pothole besar dekat entrance office, please repair", "pothole"),
    _case("x-mx-08", "mixed", "mixed",
          "Nak register untuk training first aid next month", "training"),
    _case("x-mx-09", "mixed", "mixed",
          "Berapa cuti balance saya tinggal", "leave_report"),
    _case("x-mx-10", "mixed", "ambiguity",
          "Tolong book flight untuk business trip ke Bangkok",
          None, "AMBIGUOUS"),
    _case("x-mx-11", "mixed", "clarify",
          "Tolong handle urgent request ini", None, "CLARIFY"),
    # English.
    _case("x-en-01", "en", "english",
          "I would like to apply for unpaid leave for two days", "leave"),
    _case("x-en-02", "en", "english",
          "The water dispenser in the pantry is leaking", "maintenance"),
    _case("x-en-03", "en", "english",
          "Please pay the attached invoice from the cleaning contractor", "invoice"),
    _case("x-en-04", "en", "english",
          "Reserve the board room for the audit meeting on Friday", "room"),
    _case("x-en-05", "en", "english",
          "I need access to the payroll database", "itaccess"),
    _case("x-en-06", "en", "english",
          "A new colleague joins us on Monday, set up the workstation", "onboarding"),
    _case("x-en-07", "en", "english",
          "The road outside the main gate has collapsed", "pothole"),
    _case("x-en-08", "en", "english",
          "Sign me up for the food safety course", "training"),
    _case("x-en-09", "en", "english",
          "What is my leave balance for next year", "leave_report"),
    _case("x-en-10", "en", "no_match",
          "Please order a birthday cake for the office party", None, "NO_MATCH"),
    _case("x-en-11", "en", "no_match",
          "Please book a hotel for my family holiday", None, "NO_MATCH"),
    _case("x-en-12", "en", "ambiguity",
          "Give me a summary of the attached document", None, "AMBIGUOUS"),
    _case("x-en-13", "en", "clarify",
          "Kindly look into the attached matter", None, "CLARIFY"),
]


__all__ = ["HOLDOUT_CASES", "HOLDOUT_V2_VERSION", "AUTHORED_ON"]
