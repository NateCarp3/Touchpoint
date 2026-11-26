"""Core logic: read the HealthSherpa export, group households, work out who is due which message."""
import csv
import datetime as dt
import io
import re

OCCASIONS = [
    ("bday", "Birthday wishes"),
    ("thanks", "Thanksgiving"),
    ("holiday", "Holiday season"),
    ("newyear", "New Year"),
    ("qtr", "Quarterly check-in"),
]
OCC_LABEL = dict(OCCASIONS)

# Plain hyphens only: a single "–" or curly quote makes every text cost 2-3x more.
DEFAULT_TEMPLATES = {
    "bday": {
        "text": "Happy birthday, {first}! Wishing you a healthy and happy year ahead. - {agent}",
        "subj": "Happy birthday, {first}!",
        "email": "Hi {first},\n\nWishing you a very happy birthday! I hope your day is full of good company and good food.\n\nWarm regards,\n{agent}\n{phone}",
    },
    "thanks": {
        "text": "Happy Thanksgiving, {first}! I'm grateful to have you as a client. Enjoy the day. - {agent}",
        "subj": "Happy Thanksgiving from {agent}",
        "email": "Hi {first},\n\nWishing you and your family a happy Thanksgiving. Thank you for trusting me with your Medicare coverage. It means a lot.\n\nWarm regards,\n{agent}\n{phone}",
    },
    "holiday": {
        "text": "Happy holidays, {first}! Wishing you a peaceful season with the people you love. - {agent}",
        "subj": "Happy holidays, {first}",
        "email": "Hi {first},\n\nWishing you a warm and peaceful holiday season. Thank you for being a client this year.\n\nWarm regards,\n{agent}\n{phone}",
    },
    "newyear": {
        "text": "Happy New Year, {first}! Wishing you all the best in {year}. - {agent}",
        "subj": "Happy New Year, {first}!",
        "email": "Hi {first},\n\nHappy New Year! Wishing you good health and happiness in {year}.\n\nIf your new plan year brings any questions about your cards, doctors or prescriptions, I'm just a call away at {phone}.\n\nWarm regards,\n{agent}",
    },
    "qtr": {
        "text": "Hi {first}, it's {agent}. Just checking in. Any changes to your doctors, prescriptions or pharmacy lately? Call or text me anytime at {phone}.",
        "subj": "Checking in, {first}",
        "email": "Hi {first},\n\nI'm checking in to see how everything is going with your coverage. Have there been any changes to your doctors, prescriptions or pharmacy? Any trouble with a bill or a claim?\n\nIf anything has changed, or you just have a question, reply here or call me at {phone}. Happy to help.\n\nBest,\n{agent}",
    },
}


def digits(s):
    d = re.sub(r"\D", "", s or "")
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    return d if len(d) == 10 else ""


def fmt_phone(p):
    return f"({p[:3]}) {p[3:6]}-{p[6:]}" if len(p) == 10 else p


def contact_id(first, last, dob):
    return re.sub(r"\W", "", f"{first}{last}{dob}".lower())[:120]


def parse_csv(text):
    """Return contacts with only the fields messaging needs. Everything else in the export is dropped."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    fields = {f.strip().lower(): f for f in (reader.fieldnames or [])}
    need = ["first_name", "birth_date", "phone", "email"]
    if any(n not in fields for n in need):
        raise ValueError("This doesn't look like a HealthSherpa client export (needs first_name, birth_date, phone and email columns).")
    get = lambda row, n: (row.get(fields.get(n, ""), "") or "").strip()
    out = []
    for row in reader:
        first = get(row, "first_name")
        if not first:
            continue
        last, dob = get(row, "last_name"), get(row, "birth_date")
        out.append({
            "id": contact_id(first, last, dob),
            "first": first, "last": last, "dob": dob,
            "phone": digits(get(row, "phone")),
            "email": get(row, "email").lower(),
        })
    return out


def parse_dob(s):
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", (s or "").strip())
    return (int(m[3]), int(m[1]), int(m[2])) if m else None


def bday_in(dob, year):
    y, m, d = dob
    if m == 2 and d == 29:
        try:
            return dt.date(year, 2, 29)
        except ValueError:
            return dt.date(year, 2, 28)
    return dt.date(year, m, d)


def thanksgiving(year):
    first = dt.date(year, 11, 1)
    return first + dt.timedelta(days=(3 - first.weekday()) % 7 + 21)


def group_dates(year):
    return [
        ("newyear", dt.date(year, 1, 1)),
        ("qtr", dt.date(year, 1, 15)),
        ("qtr", dt.date(year, 4, 15)),
        ("qtr", dt.date(year, 7, 15)),
        ("qtr", dt.date(year, 10, 1)),
        ("thanks", thanksgiving(year)),
        ("holiday", dt.date(year, 12, 20)),
    ]


def join_names(names):
    return " and ".join(names) if len(names) < 3 else ", ".join(names[:-1]) + " and " + names[-1]


def households(contacts):
    """Couples who share a phone or email get one holiday/check-in message."""
    parent = list(range(len(contacts)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen = {}
    for i, c in enumerate(contacts):
        for k in (c["phone"] and "p" + c["phone"], c["email"] and "e" + c["email"]):
            if k:
                if k in seen:
                    parent[find(i)] = find(seen[k])
                else:
                    seen[k] = i
    groups = {}
    for i, c in enumerate(contacts):
        groups.setdefault(find(i), []).append(c)
    homes = []
    for ps in groups.values():
        homes.append({
            "id": "+".join(sorted(p["id"] for p in ps)),
            "people": ps,
            "phones": list(dict.fromkeys(p["phone"] for p in ps if p["phone"])),
            "emails": list(dict.fromkeys(p["email"] for p in ps if p["email"])),
        })
    return homes


def events_between(contacts, start, end, enabled=None):
    enabled = enabled or {}
    homes = households(contacts)
    ev = []
    for year in range(start.year, end.year + 1):
        for c in contacts:
            dob = parse_dob(c["dob"])
            if not dob:
                continue
            d = bday_in(dob, year)
            ev.append({"occ": "bday", "date": d, "key": f"bday|{d}|{c['id']}", "names": [c["first"]],
                       "who": f"{c['first']} {c['last']}".strip(), "phones": [c["phone"]] if c["phone"] else [],
                       "emails": [c["email"]] if c["email"] else [], "age": year - dob[0]})
        for occ, d in group_dates(year):
            for h in homes:
                ev.append({"occ": occ, "date": d, "key": f"{occ}|{d}|{h['id']}", "names": [p["first"] for p in h["people"]],
                           "who": join_names([f"{p['first']} {p['last']}".strip() for p in h["people"]]),
                           "phones": h["phones"], "emails": h["emails"], "age": None})
    ev = [e for e in ev if start <= e["date"] <= end and enabled.get(e["occ"], True)]
    ev.sort(key=lambda e: (e["date"], e["occ"], e["who"]))
    return ev


def fill(template, values):
    def rep(m):
        v = values.get(m.group(1))
        if v not in (None, ""):
            return str(v)
        return {"agent": "[your name]", "phone": "[your phone]"}.get(m.group(1), m.group(0))
    return re.sub(r"\{(\w+)\}", rep, template)


def render_messages(event, templates, settings):
    t = templates[event["occ"]]
    v = {"first": join_names(event["names"]), "agent": settings.get("agent", ""),
         "phone": settings.get("phone", ""), "year": event["date"].year}
    text = fill(t["text"], v)
    if settings.get("stop_line"):
        text += "\nReply STOP to opt out."
    return {"text": text, "subj": fill(t["subj"], v), "email": fill(t["email"], v)}
