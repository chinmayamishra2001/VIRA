"""Checks for a platform access request made on the Access Request page (platform_access.py), before the ticket is raised.

The page's form has: access type, who it is for, their current location, start date and expiration date. check() applies the same rules as
create_ticket (tickets.py), so the person sees a problem before anything is raised:
  - who it is for: empty = the person filling it in; a name must match exactly one person (else: give their email),
  - the Head of Department type (HOD Access) only for a Head of Department; HR-only types only for HR staff
    (a Head of Department always gets HOD Access),
  - dates: not needed for a Head of Department, or for HR staff on the types marked "no dates for HR"; otherwise both
    are required, the start date can't be in the past, the expiration date must be after today, and the start date
    must be earlier than the expiration date,
  - current location: the office (and building, where the office has buildings) from Freshservice's list; when left empty,
    the one saved from the person's earlier tickets or the staff directory (tickets.access_location).

In chat there is no form: the AI raises the ticket with create_ticket, which applies the same rules and asks for dates
only when they are needed. Requests from chat and from the page both appear in the page's History.
"""

import re
from datetime import datetime, timedelta, timezone

import tickets as T
from clients import find_people_by_name
from employees import fetch_employee_details

FIELDS = ("access_type", "requested_for", "office", "building", "start_date", "expiration_date")


def TYPES() -> list:
    """The enabled access types, as administrators configured them (platform_access.py)."""
    import platform_access
    return platform_access.names(enabled_only=True)


def _today():
    return datetime.now(timezone(timedelta(hours=1))).date()                         # Lagos time, as in tickets.py


async def _beneficiary(requested_for: str, me: str) -> tuple:
    """(email, error)."""
    who = requested_for.strip()
    if not who or who.lower() == (me or "").lower() or who.lower() in ("me", "myself", "self"):
        return me, ""
    if "@" in who:
        return who.lower(), ""
    people = await find_people_by_name(who)
    if people is None:
        return "", f"I could not look up '{who}' in the company directory right now. Please enter their email address."
    if not people:
        return "", f"No one named '{who}' was found. Check the name or enter their email address."
    if len(people) > 1:
        names = "; ".join(f"{x['name']} ({x['job_title'] or 'no title'}, {x['department'] or 'no department'}) {x['email']}" for x in people[:5])
        return "", f"Several people match '{who}': {names}. Enter the email of the one you mean."
    return people[0]["email"].lower(), ""


async def check(form: dict, me: str) -> tuple:
    """(error, details for the review step). Same rules as tickets.handle_create_ticket."""
    if not me:
        return "I could not verify who you are. Please sign in to VIRA (in Microsoft Teams or the web app) and try again.", None
    if form["access_type"] not in TYPES():
        return "Choose the access needed.", None
    email, error = await _beneficiary(form["requested_for"], me)
    if error:
        return error, None
    emp = await fetch_employee_details(email) or {}
    if not emp:
        return f"{email} was not found in the company directory. Check the name or email.", None
    email = str(emp.get("company_email_id") or email).strip().lower()
    is_hod = T.is_head_of_department(emp.get("job_title"))
    is_hr = T.is_hr_department(emp.get("department_name"))
    who = "you" if email == me else (emp.get("full_name") or email)
    is_ = "you are" if who == "you" else f"{who} is"
    access, raised_as, notes = form["access_type"], form["access_type"], []
    hod = T.hod_access_type()
    if access == hod and not is_hod:
        return (f"HOD Access is only for a Head of Department, and {is_} not one. To raise it for a Head of Department, "
                "enter their name or email in 'Who is it for?'."), None
    if is_hod and access != hod:
        raised_as = hod
        notes.append(f"Raised as HOD Access, because {is_} a Head of Department.")
    elif access in T.hr_only_types() and not is_hr:
        return f"{access} access is only for HR staff, and {is_} not in HR.", None
    dates_optional = is_hod or (is_hr and access in T.hr_date_exempt_types())
    error = T.validate_access_dates(form["start_date"], form["expiration_date"], dates_optional=dates_optional)
    if error:
        # The tool messages speak to the AI ("Ask the user ..."): keep only the part for the person.
        return re.sub(r"\s*Ask the user.*$|\s*Do not guess\.?$", "", error).strip(), None
    place, error = await T.access_location(email, me, form.get("office"), form.get("building"), emp)
    if error:
        return re.sub(r"\s*Ask the user.*$", "", error).strip().replace(email, who) + " Choose it under Current location.", None
    if dates_optional and not (form["start_date"] or form["expiration_date"]):
        notes.append(f"No dates needed: {is_} {'a Head of Department' if is_hod else 'in HR'}.")
    return "", {"email": email, "name": emp.get("full_name") or email, "job_title": emp.get("job_title") or "",
                "department": emp.get("department_name") or "", "raised_as": raised_as, "notes": notes,
                "office": place["office"] or place["country"], "building": place["building"],
                "location": ", ".join(x for x in (place["building"], place["office"], place["country"]) if x)}
