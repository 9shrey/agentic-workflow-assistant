"""Rule-based invoice extraction for real email threads.

The demo threads come with hand-written summaries (see mock_tools). Real Gmail
threads need their details read from the email itself. This module does that
with fixed rules rather than an LLM, like the planner and router: the same
email always gives the same result, and nothing leaves the machine.
"""

import html
import re
from datetime import datetime
from email.utils import parseaddr
from typing import Optional

from app.schemas.tool_schemas import SummarizeThreadInput, SummarizeThreadOutput

# "Invoice #INV-2026-0042", "invoice no. 4471", "Invoice number: A-19". The
# reference must contain a digit, so "invoice for" or "invoice is" never match.
_INVOICE_NUMBER = re.compile(
    r"\binvoice\s*(?:no\.?|number|num\.?)?\s*[:#]?\s*"
    r"([A-Z0-9][A-Z0-9/_-]*\d[A-Z0-9/_-]*)",
    re.IGNORECASE,
)
# A bare reference such as "INV-2291" when the word "invoice" is absent.
_INV_REFERENCE = re.compile(r"\b(INV[-_/]?\d[A-Z0-9/_-]*)", re.IGNORECASE)

_AMOUNT = re.compile(
    r"(?:[$€£₹]\s?\d[\d,]*(?:\.\d{1,2})?"
    r"|\b(?:USD|EUR|GBP|INR|CAD|AUD)\s?\d[\d,]*(?:\.\d{1,2})?)",
    re.IGNORECASE,
)

_DAYS_OVERDUE = re.compile(
    r"\b(\d{1,3})\s+days?\s+(?:past\s+due|overdue|late)\b", re.IGNORECASE
)

_DATE = r"(\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [A-Za-z]{3,9},? \d{4})"
_DUE_DATE = re.compile(r"\bdue(?:\s+date)?\s*(?:on|by)?\s*:?\s*" + _DATE, re.IGNORECASE)
_DATE_FORMATS = ("%Y-%m-%d", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y")

# Display names that say which department wrote, not which company.
_GENERIC_NAMES = {
    "accounts",
    "accounts payable",
    "accounts receivable",
    "ap",
    "ar",
    "billing",
    "finance",
    "invoice",
    "invoices",
    "no-reply",
    "noreply",
    "payments",
}
# Second-level labels that belong to a country suffix, as in "acme.co.uk".
_SUFFIX_LABELS = {"ac", "co", "com", "edu", "gov", "net", "org"}


def _vendor_name(display_name: str, address: str) -> str:
    """The sender's display name, or the company part of their domain."""
    name = display_name.strip().strip('"').strip()
    if name and name.lower() not in _GENERIC_NAMES:
        return name
    labels = address.rpartition("@")[2].lower().split(".")
    if len(labels) >= 3 and labels[-2] in _SUFFIX_LABELS and len(labels[-1]) == 2:
        labels = labels[:-1]
    company = labels[-2] if len(labels) >= 2 else labels[0]
    return company.replace("-", " ").title()


def _amount_value(amount: str) -> float:
    digits = re.sub(r"[^\d.]", "", amount)
    try:
        return float(digits)
    except ValueError:
        return 0.0


def _largest_amount(text: str) -> Optional[str]:
    """The largest money amount mentioned. A reminder usually names the
    invoice total alongside smaller figures such as late fees."""
    amounts = [m.group(0).strip() for m in _AMOUNT.finditer(text)]
    return max(amounts, key=_amount_value) if amounts else None


def _due_date(text: str) -> Optional[str]:
    match = _DUE_DATE.search(text)
    if not match:
        return None
    raw = match.group(1).replace(",", "").replace(".", "")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def extract_invoice_details(subject: str, sender: str, text: str) -> dict:
    """Invoice details from one email, or {} if it does not look like an invoice.

    An email counts as an invoice when the sender has an address and the
    email names an invoice reference or an amount of money.
    """
    display_name, address = parseaddr(sender or "")
    if "@" not in address:
        return {}

    content = html.unescape(f"{subject}\n{text}")
    number_match = _INVOICE_NUMBER.search(content) or _INV_REFERENCE.search(content)
    invoice_number = number_match.group(1) if number_match else None
    amount = _largest_amount(content)
    if not invoice_number and not amount:
        return {}

    overdue = _DAYS_OVERDUE.search(content)
    return {
        "vendor": _vendor_name(display_name, address),
        "vendor_email": address,
        "amount": amount,
        "invoice_number": invoice_number,
        "due_date": _due_date(content),
        "days_overdue": int(overdue.group(1)) if overdue else 0,
    }


def summarize_invoice_thread(input_data: SummarizeThreadInput) -> SummarizeThreadOutput:
    """Summarize a real email thread from its subject, sender and text."""
    details = extract_invoice_details(
        input_data.subject, input_data.sender, input_data.thread_content
    )
    if not details:
        return SummarizeThreadOutput(
            thread_id=input_data.thread_id,
            summary="No invoice details found in this thread.",
            suggested_action="Manual review required",
        )

    reference = (
        f"invoice {details['invoice_number']}" if details["invoice_number"] else "an invoice"
    )
    amount = f" for {details['amount']}" if details["amount"] else ""
    key_points = []
    if details["amount"]:
        key_points.append(f"Amount: {details['amount']}")
    if details["days_overdue"]:
        status = f"is {details['days_overdue']} days overdue"
        key_points.append(f"{details['days_overdue']} days overdue")
    elif details["due_date"]:
        status = f"is due {details['due_date']}"
        key_points.append(f"Due: {details['due_date']}")
    else:
        status = "has no due date stated"

    return SummarizeThreadOutput(
        thread_id=input_data.thread_id,
        summary=f"{details['vendor']} {reference}{amount} {status}.",
        key_points=key_points,
        invoice_details=details,
        suggested_action=(
            "Draft a reminder and schedule a follow-up"
            if details["days_overdue"] > 14
            else "Draft a reminder"
        ),
    )
