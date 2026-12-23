"""Fixed cases for prompt regression tests.

The deterministic tests use these cases with stub models. The opt-in live
tests use the same cases against the local Ollama model.
"""

from __future__ import annotations

from typing import Any

DRAFT_CASES: list[dict[str, Any]] = [
    {
        "id": "leave-application",
        "request": (
            "Draft a workflow where the applicant uploads a leave letter PDF, an "
            "officer reviews the leave application, and the workflow generates a "
            "DOCX reply letter."
        ),
        "answer": {
            "name": "Leave application review",
            "purpose": "Review a leave application and write a reply from the uploaded letter.",
            "reason": "The workflow accepts the letter, checks the application and writes the reply.",
            "steps": [
                {
                    "id": "step-1",
                    "name": "Upload the letter",
                    "type": "intake",
                    "description": "The applicant uploads the leave letter.",
                    "config": {"acceptedFileTypes": ["pdf"]},
                },
                {
                    "id": "step-2",
                    "name": "Notify the officer",
                    "type": "notification",
                    "description": "A simulated notice is recorded for the officer.",
                    "config": {"channel": "email"},
                },
                {
                    "id": "step-3",
                    "name": "Write the reply",
                    "type": "document",
                    "description": "Generate the leave decision letter.",
                    "config": {"title": "Leave decision", "outputFormat": "DOCX"},
                },
            ],
        },
        "expected_step_types": ["intake", "notification", "document"],
    },
    {
        "id": "invoice-payment",
        "request": (
            "Draft a workflow where an officer uploads an unpaid invoice PDF, "
            "reviews the invoice, and the workflow sends a payment confirmation email."
        ),
        "answer": {
            "name": "Invoice payment confirmation",
            "purpose": "Check an uploaded unpaid invoice and send a payment confirmation email.",
            "reason": "The workflow accepts the invoice, checks it and sends the confirmation.",
            "steps": [
                {
                    "id": "step-1",
                    "name": "Upload the invoice",
                    "type": "intake",
                    "description": "The officer uploads the unpaid invoice.",
                    "config": {"acceptedFileTypes": ["pdf"]},
                },
                {
                    "id": "step-2",
                    "name": "Notify the officer",
                    "type": "notification",
                    "description": "A simulated notice is recorded for the officer.",
                    "config": {"channel": "email"},
                },
                {
                    "id": "step-3",
                    "name": "Send confirmation",
                    "type": "gmail",
                    "description": "Send the payment confirmation email.",
                    "config": {"recipientMode": "ai"},
                },
            ],
        },
        "expected_step_types": ["intake", "notification", "gmail"],
    },
]

TEMPLATE_CASES: list[dict[str, Any]] = [
    {
        "id": "invoice-docx",
        "format": "DOCX",
        "schema": {
            "format": "DOCX",
            "placeholders": [
                {"key": "customer_name", "label": "Customer", "type": "string", "required": True},
                {"key": "invoice_number", "label": "Invoice number", "type": "string", "required": True},
                {"key": "amount", "label": "Amount", "type": "string", "required": True},
                {"key": "due_date", "label": "Due date", "type": "string", "required": True},
            ],
            "loops": [
                {
                    "name": "items",
                    "fields": [
                        {"key": "description"},
                        {"key": "quantity"},
                        {"key": "price"},
                    ],
                }
            ],
        },
        "context": {
            "case": {
                "customer_name": "Acme Logistics",
                "invoice_number": "INV-1042",
                "amount": "250.00",
                "due_date": "2026-12-31",
                "items": [{"description": "Delivery", "quantity": 1, "price": "250.00"}],
            }
        },
        "instructions": "Use the invoice facts exactly.",
        "answer": {
            "customer_name": "Acme Logistics",
            "invoice_number": "INV-1042",
            "amount": "250.00",
            "due_date": "2026-12-31",
            "items": [{"description": "Delivery", "quantity": 1, "price": "250.00"}],
        },
        "expected_placeholders": ["customer_name", "invoice_number", "amount", "due_date"],
    },
    {
        "id": "leave-html",
        "format": "HTML",
        "schema": {
            "format": "HTML",
            "placeholders": [
                {"key": "applicant_name", "label": "Applicant", "type": "string", "required": True},
                {"key": "leave_days", "label": "Days", "type": "string", "required": True},
            ],
            "loops": [],
        },
        "context": {"case": {"applicant_name": "A. Rahman", "leave_days": "3"}},
        "instructions": "Write a short leave summary.",
        "answer": {"applicant_name": "A. Rahman", "leave_days": "3"},
        "expected_placeholders": ["applicant_name", "leave_days"],
    },
]

XLSX_CASES: list[dict[str, Any]] = [
    {
        "id": "three-sheet-report",
        "instructions": (
            "Create three worksheets named Employees, Expenses, and Summary. Put "
            "employee rows in Employees, expense rows in Expenses, and totals in Summary."
        ),
        "context": {
            "case": {
                "employees": [{"name": "A. Rahman", "role": "Clerk"}],
                "expenses": [{"item": "Travel", "amount": "50"}],
                "summary": [{"label": "Total", "value": "50"}],
            }
        },
        "answer": {
            "title": "Monthly report",
            "sheets": [
                {
                    "name": "Employees",
                    "headers": ["Name", "Role"],
                    "rows": [["A. Rahman", "Clerk"]],
                },
                {
                    "name": "Expenses",
                    "headers": ["Item", "Amount"],
                    "rows": [["Travel", "50"]],
                },
                {
                    "name": "Summary",
                    "headers": ["Label", "Value"],
                    "rows": [["Total", "50"]],
                },
            ],
        },
        "expected_sheets": [
            {"name": "Employees", "headers": ["Name", "Role"]},
            {"name": "Expenses", "headers": ["Item", "Amount"]},
            {"name": "Summary", "headers": ["Label", "Value"]},
        ],
    },
    {
        "id": "two-sheet-audit",
        "instructions": "Create two worksheets: Findings and Actions.",
        "context": {
            "case": {
                "findings": [{"code": "F-1", "note": "Missing signature"}],
                "actions": [{"owner": "Admin", "status": "Open"}],
            }
        },
        "answer": {
            "title": "Audit report",
            "sheets": [
                {
                    "name": "Findings",
                    "headers": ["Code", "Note"],
                    "rows": [["F-1", "Missing signature"]],
                },
                {
                    "name": "Actions",
                    "headers": ["Owner", "Status"],
                    "rows": [["Admin", "Open"]],
                },
            ],
        },
        "expected_sheets": [
            {"name": "Findings", "headers": ["Code", "Note"]},
            {"name": "Actions", "headers": ["Owner", "Status"]},
        ],
    },
]
