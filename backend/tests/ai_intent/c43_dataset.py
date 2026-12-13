"""C4.3 — deterministic evaluation dataset for purpose-aware matching.

The dataset is fixed data, not model output. Every case has one explicit
expected result written by hand:

* a template id - the request belongs to that workflow;
* ``None`` with ``expected_outcome="NO_MATCH"`` - no workflow fits;
* ``None`` with ``expected_outcome="AMBIGUOUS"`` - two workflows fit equally.

Cases are split into ``dev`` and ``heldout``. Tuning may look at ``dev`` only;
``heldout`` is used once, to check that an improvement generalises.

The catalogue is shared by every case, so the evaluation measures real routing
against competing workflows, not one-template matching.
"""

from __future__ import annotations

from typing import Any


def _step(
    index: int,
    name: str,
    step_type: str,
    description: str = "",
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"s{index}",
        "name": name,
        "type": step_type,
        "description": description,
        "config": config or {},
    }


def _template(
    template_id: str,
    name: str,
    purpose: str | None,
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "templateId": template_id,
        "name": name,
        "purpose": purpose,
        "version": 1,
        "steps": steps,
        "isActive": True,
        "reviewStatus": "APPROVED",
        "templateHash": "a" * 64,
    }


TEMPLATES: list[dict[str, Any]] = [
    _template(
        "leave",
        "Staff Leave Application",
        "Handle staff leave applications, check the leave balance and send a decision letter.",
        [
            _step(0, "Leave form intake", "intake", "Read the uploaded leave application form.",
                  {"acceptedFileTypes": ["pdf", "jpg"]}),
            _step(1, "Check leave details", "validation",
                  "Check the employee id and the requested leave dates.",
                  {"requiredFields": ["employee_id", "leave_dates"]}),
            _step(2, "Check leave balance", "llm_agent", "",
                  {"instruction": "Check the employee leave balance against the leave policy."}),
            _step(3, "Manager review", "review", "A manager approves or rejects the leave."),
            _step(4, "Decision letter", "document", "",
                  {"outputFormat": "DOCX", "instruction": "Write the leave decision letter."}),
            _step(5, "Send decision", "gmail", "",
                  {"instruction": "Send the leave decision letter by email."}),
        ],
    ),
    _template(
        "maintenance",
        "Facilities Maintenance Request",
        "Handle complaints about broken facilities and dispatch a repair team.",
        [
            _step(0, "Complaint intake", "intake",
                  "Read the uploaded photograph of the broken facility.",
                  {"acceptedFileTypes": ["jpg", "pdf"]}),
            _step(1, "Check the fault", "validation",
                  "Check the building location and the fault details.",
                  {"requiredFields": ["location", "fault_type"]}),
            _step(2, "Choose the repair team", "llm_agent", "",
                  {"instruction": "Decide which facilities repair team must fix the air conditioner or other fault."}),
            _step(3, "Supervisor review", "review", "A supervisor checks the repair plan."),
            _step(4, "Notify facilities", "gmail", "",
                  {"instruction": "Send a maintenance notification to the facilities team."}),
        ],
    ),
    _template(
        "invoice",
        "Supplier Invoice Processing",
        "Process supplier invoices, check the purchase order and record the payment.",
        [
            _step(0, "Invoice intake", "intake", "Read the uploaded supplier invoice.",
                  {"acceptedFileTypes": ["pdf"]}),
            _step(1, "Extract invoice data", "llm_agent", "",
                  {"instruction": "Extract the supplier invoice number, the amount and the payment due date."}),
            _step(2, "Match the purchase order", "validation",
                  "Check the invoice against the purchase order.",
                  {"requiredFields": ["invoice_number", "purchase_order"]}),
            _step(3, "Finance review", "review", "A finance officer approves the payment."),
            _step(4, "Record the payment", "db_query", "Record the supplier payment in the ledger.",
                  {"table": "payments", "filterColumn": "invoice_number"}),
            _step(5, "Send payment notice", "gmail", "",
                  {"instruction": "Send the payment confirmation to the supplier."}),
        ],
    ),
    _template(
        "room",
        "Meeting Room Booking",
        "Book a meeting room for a requested date and time and confirm the booking.",
        [
            _step(0, "Check booking details", "validation",
                  "Check the requested meeting date, time and number of attendees.",
                  {"requiredFields": ["date", "time", "attendees"]}),
            _step(1, "Find a free room", "db_query",
                  "Find a free meeting room with enough seats."),
            _step(2, "Confirm the room", "llm_agent", "",
                  {"instruction": "Confirm the meeting room booking and reply with the room name."}),
            _step(3, "Send the confirmation", "gmail", "",
                  {"instruction": "Send the booking confirmation to the requester."}),
        ],
    ),
    _template(
        "itaccess",
        "IT Access Request",
        "Grant an employee access to a system after manager approval.",
        [
            _step(0, "Check the request", "validation",
                  "Check the employee id, the system name and the manager approval.",
                  {"requiredFields": ["employee_id", "system_name"]}),
            _step(1, "Manager approval", "review", "The manager approves the system access."),
            _step(2, "Create the account", "llm_agent", "",
                  {"instruction": "Create the system account and assign the access role."}),
            _step(3, "Send access details", "gmail", "",
                  {"instruction": "Send the login details to the employee."}),
        ],
    ),
    _template(
        "onboarding",
        "New Employee Onboarding",
        "Set up accounts and equipment for a new employee before their first day.",
        [
            _step(0, "New joiner details", "intake",
                  "Read the new employee start date and the role."),
            _step(1, "Prepare the equipment", "validation",
                  "Check the laptop, the phone and the desk for the new employee.",
                  {"requiredFields": ["start_date", "role"]}),
            _step(2, "Create the accounts", "llm_agent", "",
                  {"instruction": "Create the email account and the system accounts for the new staff member."}),
            _step(3, "HR review", "review", "Human resources checks the onboarding plan."),
            _step(4, "Send the first-day plan", "gmail", "",
                  {"instruction": "Send the onboarding plan to the new employee and the manager."}),
        ],
    ),
    _template(
        "pothole",
        "Road Damage Complaint",
        "Record road damage complaints and send them to the public works team.",
        [
            _step(0, "Damage photo", "intake",
                  "Read the uploaded photograph of the road damage.",
                  {"acceptedFileTypes": ["jpg"]}),
            _step(1, "Check the location", "validation",
                  "Check the road location and the damage details.",
                  {"requiredFields": ["road_name", "location"]}),
            _step(2, "Assess the road damage", "llm_agent", "",
                  {"instruction": "Assess the pothole and decide the repair priority."}),
            _step(3, "Notify public works", "gmail", "",
                  {"instruction": "Send the road damage complaint to the public works team."}),
        ],
    ),
    _template(
        "procurement",
        "Purchase Requisition Approval",
        "Review purchase requisitions and approve spending within the budget.",
        [
            _step(0, "Check the requisition", "validation",
                  "Check the requested items and the budget.",
                  {"requiredFields": ["items", "amount", "cost_center"]}),
            _step(1, "Check the budget", "llm_agent", "",
                  {"instruction": "Check whether the purchase request fits the department budget."}),
            _step(2, "Finance approval", "review", "A finance manager approves the spending."),
            _step(3, "Raise the order", "db_query",
                  "Raise the purchase order for the approved items."),
            _step(4, "Notify the requester", "gmail", "",
                  {"instruction": "Send the purchase order confirmation to the requester."}),
        ],
    ),
    _template(
        "training",
        "Training Registration",
        "Register staff for a training course and send the joining details.",
        [
            _step(0, "Check the registration", "validation",
                  "Check the employee id and the chosen training course.",
                  {"requiredFields": ["employee_id", "course"]}),
            _step(1, "Reserve a seat", "db_query",
                  "Reserve a seat in the training course."),
            _step(2, "Confirm the registration", "llm_agent", "",
                  {"instruction": "Confirm the training registration and the course schedule."}),
            _step(3, "Send the joining details", "gmail", "",
                  {"instruction": "Send the training joining details to the employee."}),
        ],
    ),
    _template(
        "leave_report",
        "Leave Balance Report",
        "Report the remaining leave balance for a staff member.",
        [
            _step(0, "Check the employee", "validation",
                  "Check the employee id for the leave balance report.",
                  {"requiredFields": ["employee_id"]}),
            _step(1, "Read the balance", "db_query",
                  "Read the remaining leave days for the employee."),
            _step(2, "Balance document", "document", "Generate the leave balance report.",
                  {"outputFormat": "PDF"}),
            _step(3, "Send the report", "gmail", "",
                  {"instruction": "Send the leave balance report to the employee."}),
        ],
    ),
    # Legacy template: no purpose, exactly as stored before C4.2.
    _template(
        "legacy_report",
        "Monthly Report Generation",
        None,
        [
            _step(0, "Report intake", "intake",
                  "Read the uploaded monthly sales report.",
                  {"acceptedFileTypes": ["xlsx", "pdf"]}),
            _step(1, "Extract the tables", "llm_agent", "",
                  {"instruction": "Extract the tables and totals from the uploaded report."}),
            _step(2, "Generate the summary", "document",
                  "Generate the monthly report document.", {"outputFormat": "DOCX"}),
        ],
    ),
    _template(
        "report_maintenance",
        "Maintenance Report Summary",
        "Extract the tables from a maintenance report and generate a summary document.",
        [
            _step(0, "Report intake", "intake",
                  "Read the uploaded maintenance report.",
                  {"acceptedFileTypes": ["pdf"]}),
            _step(1, "Extract the tables", "llm_agent", "",
                  {"instruction": "Extract the tables and totals from the maintenance report."}),
            _step(2, "Generate the summary", "document",
                  "Generate the maintenance summary document.", {"outputFormat": "DOCX"}),
        ],
    ),
    # Two identical rows: the only correct answer is "a person must choose".
    _template(
        "travel_a",
        "Travel Request",
        "Handle staff travel requests and book transport.",
        [
            _step(0, "Check travel details", "validation",
                  "Check the destination and the travel date.",
                  {"requiredFields": ["destination", "travel_date"]}),
            _step(1, "Manager review", "review", "A manager approves the travel."),
            _step(2, "Send approval", "gmail", "",
                  {"instruction": "Send the travel approval to the employee."}),
        ],
    ),
    _template(
        "travel_b",
        "Travel Request",
        "Handle staff travel requests and book transport.",
        [
            _step(0, "Check travel details", "validation",
                  "Check the destination and the travel date.",
                  {"requiredFields": ["destination", "travel_date"]}),
            _step(1, "Manager review", "review", "A manager approves the travel."),
            _step(2, "Send approval", "gmail", "",
                  {"instruction": "Send the travel approval to the employee."}),
        ],
    ),
]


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
    # Malay
    _case("dev-ms-01", "dev", "ms", "malay", "Saya ingin memohon cuti selama tiga hari mulai Isnin", "leave"),
    _case("dev-ms-02", "dev", "ms", "malay", "Aircond di pejabat saya rosak dan tidak sejuk", "maintenance"),
    _case("dev-ms-03", "dev", "ms", "malay", "Saya nak tempah bilik mesyuarat untuk sepuluh orang pada hari Jumaat", "room"),
    _case("dev-ms-04", "dev", "ms", "malay", "Invois daripada pembekal sudah sampai, tolong proses bayaran", "invoice"),
    _case("dev-ms-05", "dev", "ms", "malay", "Ada jalan berlubang besar di hadapan pejabat", "pothole"),
    _case("dev-ms-06", "dev", "ms", "malay", "Saya perlukan akses ke sistem kewangan, sudah dapat kelulusan pengurus", "itaccess"),
    _case("dev-ms-07", "dev", "ms", "malay", "Pekerja baru masuk Isnin, sediakan laptop dan emel", "onboarding"),
    _case("dev-ms-08", "dev", "ms", "malay", "Tolong daftar saya untuk kursus latihan keselamatan", "training"),
    _case("dev-ms-09", "dev", "ms", "malay", "Saya nak buat pesanan beli monitor baru untuk pejabat", "procurement"),
    _case("dev-ms-10", "dev", "ms", "malay", "Berapa baki cuti saya? Tolong hantar laporan baki cuti", "leave_report"),
    # English
    _case("dev-en-01", "dev", "en", "english", "I want to apply for annual leave next week", "leave"),
    _case("dev-en-02", "dev", "en", "english", "The air conditioner in the office is broken, please send someone to fix it", "maintenance"),
    _case("dev-en-03", "dev", "en", "english", "Please book a meeting room for ten people on Friday", "room"),
    _case("dev-en-04", "dev", "en", "english", "Process the supplier invoice and pay it before the due date", "invoice"),
    _case("dev-en-05", "dev", "en", "english", "There is a large pothole on the main road near the school", "pothole"),
    _case("dev-en-06", "dev", "en", "english", "I lost access to the finance system, please restore it", "itaccess"),
    _case("dev-en-07", "dev", "en", "english", "A new staff member starts on Monday, set up a laptop and an email account", "onboarding"),
    _case("dev-en-08", "dev", "en", "english", "Register me for the safety training course next month", "training"),
    _case("dev-en-09", "dev", "en", "english", "Please approve my purchase request for new monitors", "procurement"),
    _case("dev-en-10", "dev", "en", "english", "Generate the monthly sales report as a document", "legacy_report"),
    _case("dev-en-11", "dev", "en", "english", "Extract the tables from the maintenance report and produce a summary", "report_maintenance"),
    # Mixed Malay and English
    _case("dev-mx-01", "dev", "mixed", "mixed", "Nak book meeting room untuk meeting hari Jumaat", "room"),
    _case("dev-mx-02", "dev", "mixed", "mixed", "Saya perlu apply leave for next Monday", "leave"),
    _case("dev-mx-03", "dev", "mixed", "mixed", "Aircon rosak, please send a technician", "maintenance"),
    _case("dev-mx-04", "dev", "mixed", "mixed", "Invois supplier dah sampai, proceed with payment", "invoice"),
    # Informal spelling
    _case("dev-inf-01", "dev", "ms", "informal", "aircon rosak gila, tolong baiki segera", "maintenance"),
    _case("dev-inf-02", "dev", "ms", "informal", "cuti urgent esok, boleh approve?", "leave"),
    _case("dev-inf-03", "dev", "mixed", "informal", "cmne nak book room utk meeting", "room"),
    # Equivalent meaning, different vocabulary
    _case("dev-par-01", "dev", "en", "paraphrase", "I need time off for a family matter next week", "leave"),
    _case("dev-par-02", "dev", "en", "paraphrase", "The cooling unit in our office stopped working", "maintenance"),
    _case("dev-par-03", "dev", "en", "paraphrase", "Reserve a conference space for our team on Tuesday", "room"),
]

HELDOUT_CASES: list[dict[str, Any]] = [
    # English
    _case("ho-en-01", "heldout", "en", "paraphrase", "Our supplier sent a bill we must settle this month", "invoice"),
    _case("ho-en-02", "heldout", "en", "paraphrase", "Staff member needs to be away from work for five days", "leave"),
    _case("ho-en-03", "heldout", "en", "paraphrase", "The air conditioning has stopped cooling the office", "maintenance"),
    _case("ho-en-04", "heldout", "en", "english", "New employee needs email and laptop before the first day", "onboarding"),
    _case("ho-en-05", "heldout", "en", "english", "I need a seat in the safety course next month", "training"),
    _case("ho-en-06", "heldout", "en", "english", "Please approve the purchase of new chairs for the office", "procurement"),
    _case("ho-en-07", "heldout", "en", "english", "How many leave days do I have left? Send me a leave balance report", "leave_report"),
    # Malay
    _case("ho-ms-01", "heldout", "ms", "malay", "Tolong mohon cuti sakit untuk saya", "leave"),
    _case("ho-ms-02", "heldout", "ms", "malay", "Sistem kewangan tidak membenarkan saya masuk", "itaccess"),
    _case("ho-ms-03", "heldout", "ms", "malay", "Bilik mesyuarat mana yang kosong untuk mesyuarat petang ini?", "room"),
    _case("ho-ms-04", "heldout", "ms", "malay", "Pembekal menuntut bayaran untuk invois bulan lepas", "invoice"),
    _case("ho-ms-05", "heldout", "ms", "malay", "Lubang di jalan raya perlu dibaiki segera", "pothole"),
    _case("ho-ms-06", "heldout", "ms", "malay", "Kursus keselamatan bulan depan, daftar nama saya", "training"),
    _case("ho-ms-07", "heldout", "ms", "malay", "Mohon kelulusan untuk pembelian kerusi baru", "procurement"),
    _case("ho-ms-08", "heldout", "ms", "malay", "Baki cuti tahunan saya tinggal berapa hari?", "leave_report"),
    # Mixed
    _case("ho-mx-01", "heldout", "mixed", "mixed", "Saya nak request akses ke sistem untuk staff baru", "itaccess"),
    _case("ho-mx-02", "heldout", "mixed", "mixed", "Meeting room booking untuk petang ini, please confirm", "room"),
    # Incomplete requests
    _case("ho-inc-01", "heldout", "en", "incomplete", "Please help me with my request", None, "NO_MATCH"),
    _case("ho-inc-02", "heldout", "en", "incomplete", "I need approval", None, "NO_MATCH"),
    # No suitable template
    _case("ho-non-01", "heldout", "en", "no_match", "The printer prints blank pages", None, "NO_MATCH"),
    _case("ho-non-02", "heldout", "en", "no_match", "Order lunch for the team tomorrow", None, "NO_MATCH"),
    # Equally good candidates: a person must choose
    _case("ho-amb-01", "heldout", "en", "ambiguous", "I need approval for my travel request", None, "AMBIGUOUS"),
    _case("ho-amb-02", "heldout", "en", "ambiguous", "Please review the travel approval for my trip", None, "AMBIGUOUS"),
]

ALL_CASES: list[dict[str, Any]] = DEV_CASES + HELDOUT_CASES


# Purpose-grounding evaluation: (purpose, user request, expected grounded?).
# "True" cases are valid paraphrases written by hand; "False" cases are
# purposes that state something the request never said.
GROUNDING_CASES: list[dict[str, Any]] = [
    {
        "id": "g-exact",
        "purpose": "Handle staff leave applications and send a decision letter.",
        "request": "Draft a workflow that reviews a staff leave application and writes a reply.",
        "expected": True,
    },
    {
        "id": "g-paraphrase-time-off",
        "purpose": "Handle staff time-off requests and send a decision letter.",
        "request": "Draft a workflow for employee vacation requests and an approval letter.",
        "expected": True,
    },
    {
        "id": "g-paraphrase-away",
        "purpose": "Manage requests from staff who need time away from work.",
        "request": "Create a workflow when an employee asks for five days off work.",
        "expected": True,
    },
    {
        "id": "g-paraphrase-cooling",
        "purpose": "Handle complaints about a broken cooling unit and send a repair team.",
        "request": "Draft a workflow for a faulty air conditioner in the office.",
        "expected": True,
    },
    {
        "id": "g-paraphrase-bill",
        "purpose": "Process a supplier bill and record the outgoing payment.",
        "request": "Create a workflow to handle an invoice from a vendor and settle it.",
        "expected": True,
    },
    {
        "id": "g-invented-invoice",
        "purpose": "Process supplier invoices and reconcile payments.",
        "request": "Draft a workflow that reviews a staff leave application and writes a reply.",
        "expected": False,
    },
    {
        "id": "g-invented-travel",
        "purpose": "Book flights and hotels for business travel.",
        "request": "Create a workflow to check a damaged road and notify public works.",
        "expected": False,
    },
    {
        "id": "g-empty",
        "purpose": "",
        "request": "Draft a workflow that reviews a staff leave application.",
        "expected": False,
    },
]


__all__ = ["TEMPLATES", "DEV_CASES", "HELDOUT_CASES", "ALL_CASES", "GROUNDING_CASES"]
