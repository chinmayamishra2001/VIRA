"""The numbers side of dashboards (dashboard_module.py): what each column of a table is, which dashboard suits it, and every
figure shown. No AI here and nothing is sent anywhere.

- prepare(tables)      cleans the tables and works out each column's kind: number, date, category, id or text. Total rows are
                       left out (they would be counted twice), months across the columns become rows, different spellings of
                       one value ("LAGOS", "lagos ") are joined, and sheets with the same columns are read as one.
- rule_plan(data)      the dashboard by fixed rules, used when the AI isn't available or its plan doesn't fit the data.
- check_plan(plan)     keeps only what the data can really answer; everything the AI proposes goes through it.
- aggregate/kpi_value  the figures. templates/dashboard.html has the same calculations in JavaScript, so its filters work
                       offline: change both together.
"""
import math
import re
from collections import Counter
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ppt_module import Table

MAX_ROWS = 100_000
MAX_KPIS, MAX_CHARTS, MAX_FILTERS, MAX_POINTS = 6, 12, 4, 200
MAX_PAGES, PAGE_SPLIT = 5, 4             # pages of charts; with more than PAGE_SPLIT charts and no pages chosen, two pages
LAYOUTS = ("two", "three", "one")       # charts a row
MAX_LINES, MAX_STACK, MAX_PARTS, MAX_COLUMNS_SHOWN, MAX_HEAT_ROWS, MAX_HEAT_COLS = 4, 5, 6, 24, 10, 12
AGGS = ("count", "sum", "avg", "min", "max", "distinct")
TYPES = ("trend", "bar", "column", "stacked", "split", "heatmap", "histogram")
GRAINS = ("day", "week", "month", "quarter", "year")
BLANK = {"", "-", "--", "n/a", "na", "#n/a", "null", "nan", "nil", "#ref!", "#value!", "#div/0!"}
EPOCH = date(1970, 1, 1)
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
LEVELS = ("very low", "low", "minor", "medium", "moderate", "normal", "major", "high", "very high", "urgent", "critical")
CURRENCIES = {"₦": "₦", "NGN": "₦", "N": "₦", "$": "$", "USD": "$", "US$": "$", "€": "€", "EUR": "€", "£": "£", "GBP": "£"}

TOTAL_RE = re.compile(r"^(grand|sub|overall|net)?[\s-]*totals?\s*:?$", re.I)
MEASURE_NAME_RE = re.compile(r"\b(no|number|num|nr|count)\.? of\b", re.I)
ID_RE = re.compile(r"\b(id|ids|no|nr|num|number|code|ref|reference|phone|mobile|telephone|serial|sn|imei|zip|postcode|uuid|index)\b|#|\bs/n\b", re.I)
LINE_RE = re.compile(r"\b(line|seq|sequence|row)$", re.I)                       # "PO Line", "Order Seq": whole numbers that only number the rows
MAIN_RE = re.compile(r"\b(amount|cost|value|revenue|spend|spent|sales|budget|paid|total|qty|quantity|hours|units|expenses?|income|profit|volume)\b", re.I)
LEVEL_NAME_RE = re.compile(r"\b(priority|level|grade|tier|stage|year|month|quarter|week|class|band|shift)\b", re.I)
AVERAGE_RE = re.compile(r"\b(avg|average|mean|median|rate|ratio|percent|percentage|pct|price|age|score|rating|temp|temperature|pressure|speed|"
                        r"margin|resolution|response|duration|turnaround|lead time|waiting|utili[sz]ation|efficiency|satisfaction|index|unit cost|tenure|years of)\b|%", re.I)
PERCENT_RE = re.compile(r"%|\b(percent|percentage|pct)\b", re.I)
NUMBER_RE = re.compile(r"^(?P<neg>[-(])?\s*(?P<cur>₦|NGN|N|US\$|\$|USD|€|EUR|£|GBP)?\s*(?P<neg2>-)?(?P<num>(?:\d[\d,]*\.?\d*|\.\d+)(?:e[+-]?\d+)?)\s*"
                       r"(?P<cur2>₦|NGN|USD|€|EUR|GBP|%)?\s*\)?$", re.I)


class TooManyRows(ValueError):
    pass


class Column:
    """kind: number | date | category | id | text. values: float / days since 1970 / text, or None when blank."""

    def __init__(self, name, kind, values, unit="", additive=True, labels=None, ordered=False):
        self.name, self.kind, self.values, self.unit, self.additive = name, kind, values, unit, additive
        self.labels = labels or []          # category, id: the different values (natural order, or most frequent first)
        self.ordered = ordered
        self.size = len(self.labels)


class Data:
    def __init__(self, name, columns, count, notes):
        self.name, self.columns, self.count, self.notes = name, columns, count, notes
        self._by_name = {c.name.lower(): c for c in columns}

    def column(self, name):
        return self._by_name.get(str(name or "").strip().lower())

    def kinds(self, *kinds):
        return [c for c in self.columns if c.kind in kinds]


# ---------------------------------------------------------------- reading values

def words(name) -> str:
    """"EmployeeID" / "employee_id" -> "Employee ID", "PONum" -> "PO Num", so names are recognised by their words."""
    return re.sub(r"\s+", " ", re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z]{2})|[_]+", " ", str(name))).strip()


SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into", "nor", "of", "on", "or", "per", "the", "to",
               "vs", "via", "with"}


def proper(text) -> str:
    """Title Case for names on a dashboard: "total budget by region" -> "Total Budget by Region". Words that already have a
    capital or a digit ("ID", "Q1", "eNPS", "kWh"?) stay as they are, and so do the small joining words after the first."""
    out, first = [], True
    for word in re.split(r"(\s+)", str(text or "")):
        if not word or word.isspace():
            out.append(word)
            continue
        parts = []
        for part in word.split("-"):
            bare = part.strip("()[]\"'“”‘’:,.;!?")
            if bare and bare.islower() and bare.isalpha() and not (bare in SMALL_WORDS and not first and parts == []) \
                    and not (bare in SMALL_WORDS and parts):
                i = part.index(bare[0])
                part = part[:i] + part[i].upper() + part[i + 1:]
            parts.append(part)
        out.append("-".join(parts))
        first = word.endswith(":")                   # "Status: Closed" starts again after a colon
    return "".join(out)


def proper_value(text):
    """A value from the data, as shown: in Title Case only when it is written all in small letters ("on hold" -> "On Hold"),
    so codes and names written with capitals stay exactly as they are."""
    return proper(text) if isinstance(text, str) and text.islower() and re.search(r"[a-z]{2}", text) else text


def _blank(value) -> bool:
    return str(value or "").strip().lower() in BLANK


def parse_number(text):
    """(number, currency or "%") or None."""
    m = NUMBER_RE.match(str(text).strip())
    if not m:
        return None
    digits = m["num"].replace(",", "")
    value = float(digits)
    mark = (m["cur"] or m["cur2"] or "").upper()
    if not math.isfinite(value) or (mark == "N" and len(digits) < 3):      # N5,000 is naira; N5 is more likely a code
        return None
    return (-value if m["neg"] or m["neg2"] else value), CURRENCIES.get(mark, mark)


def _month(text):
    text = text.lower().rstrip(".")
    if text == "sept":
        return 9
    return next((i + 1 for i, name in enumerate(MONTHS) if len(text) >= 3 and name.startswith(text)), None)


def _year(text):
    return int(text) + (2000 if len(text) == 2 else 0)


_TIME = r"(?:[T ,]+\d{1,2}:\d{2}.*)?"
_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})" + _TIME + "$")
_NUM = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4}|\d{2})" + _TIME + "$")
_DMY = re.compile(r"^(?:[a-z]{3,9},? )?(\d{1,2})(?:st|nd|rd|th)?[-/ ]([a-z]{3,9})\.?[-/, ]+(\d{4}|\d{2})" + _TIME + "$", re.I)
_MDY = re.compile(r"^(?:[a-z]{3,9},? )?([a-z]{3,9})\.? (\d{1,2})(?:st|nd|rd|th)?,? (\d{4})" + _TIME + "$", re.I)
_MY = re.compile(r"^([a-z]{3,9})\.?[-/' ]+(\d{4}|\d{2})$", re.I)
_YM = re.compile(r"^(\d{4})[-/](\d{1,2})$")


def _date_parts(text, month_first):
    if m := _ISO.match(text):
        return int(m[1]), int(m[2]), int(m[3])
    if m := _NUM.match(text):
        a, b = int(m[1]), int(m[2])
        return (_year(m[3]), a, b) if month_first else (_year(m[3]), b, a)
    if m := _DMY.match(text):
        return _year(m[3]), _month(m[2]), int(m[1])
    if m := _MDY.match(text):
        return _year(m[3]), _month(m[1]), int(m[2])
    if m := _MY.match(text):
        return _year(m[2]), _month(m[1]), 1
    if m := _YM.match(text):
        return int(m[1]), int(m[2]), 1
    return None


def parse_dates(values) -> tuple:
    """(days since 1970 or None per value, True if the day/month order had to be assumed)."""
    texts = [None if _blank(v) else str(v).strip() for v in values]
    pairs = [(int(m[1]), int(m[2])) for t in texts if t and (m := _NUM.match(t))]
    month_first = any(b > 12 for _, b in pairs) and not any(a > 12 for a, _ in pairs)
    unsure = bool(pairs) and not any(a > 12 or b > 12 for a, b in pairs)
    cache, out = {None: None}, []
    for t in texts:
        if t not in cache:
            parts = _date_parts(t, month_first)
            try:
                cache[t] = (date(*parts) - EPOCH).days if parts and parts[1] and 1900 <= parts[0] <= 2200 else None
            except ValueError:
                cache[t] = None
        out.append(cache[t])
    return out, unsure


def _is_period(header) -> bool:
    """A column heading that is a month, quarter, year or date: "Jan", "March 2026", "Q1", "2025"."""
    text = str(header).strip()
    return bool(_month(text) or re.fullmatch(r"(19|20)\d{2}|q[1-4]([\s'/-]*(20)?\d{2})?", text, re.I) or parse_dates([text])[0][0] is not None)


# ---------------------------------------------------------------- columns

def _order(labels):
    """The natural order of month names, weekdays, quarters, priorities, bands or numbers; None if there isn't one."""
    low = [x.lower() for x in labels]
    if len(labels) < 2:
        return None
    if all(_month(x) for x in low):
        key = _month
    elif all(len(x) >= 3 and any(d.startswith(x) for d in DAYS) for x in low):
        key = lambda x: next(i for i, d in enumerate(DAYS) if d.startswith(x))
    elif all(re.fullmatch(r"q[1-4]", x) for x in low):
        key = lambda x: x
    elif all(re.fullmatch(r"q[1-4][\s'/-]*(?:20)?\d{2}", x) for x in low):
        key = lambda x: (int(re.search(r"\d+$", x)[0]) % 100, x[1])
    elif all(x in LEVELS for x in low):
        key = LEVELS.index
    elif all(parse_number(x) for x in low):
        key = lambda x: parse_number(x)[0]
    elif all(re.fullmatch(r"(?:[<>]=?|under |below |over |above )?\s*\d+(?:\.\d+)?\s*(?:(?:-|–|to)\s*\d+(?:\.\d+)?|\+)?(?:\s*[a-z]+)?", x) for x in low) \
            and any(re.search(r"[-–+<>]| to |under|below|over|above", x) for x in low):
        key = lambda x: (float(re.search(r"\d+(?:\.\d+)?", x)[0]), 0 if re.match(r"<|under|below", x) else 1)
    else:
        return None
    return sorted(labels, key=lambda x: key(x.lower()))


def _category(name, values, notes):
    """(cleaned values, the different values in order, True if that order is natural)."""
    spellings, cleaned = {}, []
    for v in values:
        text = None if _blank(v) else re.sub(r"\s+", " ", str(v)).strip()
        cleaned.append(text)
        if text:
            spellings.setdefault(text.lower(), Counter())[text] += 1
    best = {low: c.most_common(1)[0][0] for low, c in spellings.items()}
    merged = sum(1 for c in spellings.values() if len(c) > 1)
    if merged:
        notes.append(f"{name}: {merged} value(s) written with different capitals were joined.")
    out = [best[t.lower()] if t else None for t in cleaned]
    counts = Counter(v for v in out if v)
    natural = _order(list(counts))
    return out, natural or [v for v, _ in sorted(counts.items(), key=lambda p: (-p[1], p[0].lower()))], bool(natural)


def _column(name, values, notes):
    """The Column for one column of text cells, or None when it is empty."""
    filled = [str(v).strip() for v in values if not _blank(v)]
    if not filled:
        return None
    label = words(name)
    is_id = bool(ID_RE.search(label)) and not MEASURE_NAME_RE.search(label)
    different = len({v.lower() for v in filled})
    numbers = [None if _blank(v) else parse_number(v) for v in values]
    good = [n for n in numbers if n]
    if len(good) >= 0.85 * len(filled):
        whole = all(float(n[0]).is_integer() for n in good)
        years = whole and all(1900 <= n[0] <= 2100 for n in good) and re.search(r"\byear\b|^period$", label, re.I)
        if years or (whole and LEVEL_NAME_RE.search(label) and different <= 31 and not MEASURE_NAME_RE.search(label)):
            out, labels, ordered = _category(name, [str(int(n[0])) if n else None for n in numbers], notes)
            return Column(name, "category", out, labels=labels, ordered=ordered)
        running = whole and len(good) > 3 and not MAIN_RE.search(label) and all(b[0] - a[0] == 1 for a, b in zip(good, good[1:]))     # 1, 2, 3...: a row number
        if is_id or running or (whole and LINE_RE.search(label)):
            out, labels, _ = _category(name, values, [])
            return Column(name, "id", out, labels=labels)
        marks = Counter(n[1] for n in good if n[1])
        if len(marks) > 1:
            notes.append(f"{name} mixes {' and '.join(sorted(marks))}, so it can't be added up and was left out.")
            return Column(name, "text", values)
        if len(good) < len(filled):
            notes.append(f"{name}: {len(filled) - len(good)} cell(s) that aren't numbers were left out.")
        unit, out = next(iter(marks), ""), [n[0] if n else None for n in numbers]
        named = re.search(r"₦|€|£|\$|\b(NGN|USD|EUR|GBP)\b", name)           # "Revenue (NGN)"
        if not unit and named:
            unit = CURRENCIES[named[0]]
        if not unit and PERCENT_RE.search(label):
            unit = "%"
            if all(-1 <= n[0] <= 1 for n in good) and any(n[0] % 1 for n in good):
                out = [None if v is None else v * 100 for v in out]        # Excel keeps 45% as 0.45
        return Column(name, "number", out, unit=unit, additive=unit != "%" and not AVERAGE_RE.search(label))
    days, unsure = parse_dates(values)
    found = sum(1 for d in days if d is not None)
    if found >= 0.8 * len(filled):
        if unsure:
            notes.append(f"{name}: dates such as 03/04/2026 were read as day/month/year.")
        if found < len(filled):
            notes.append(f"{name}: {len(filled) - found} cell(s) that aren't dates were left out.")
        return Column(name, "date", days)
    if sum(map(len, filled)) / len(filled) > 60:
        return Column(name, "text", values)
    ratio = different / len(filled)
    out, labels, ordered = _category(name, values, notes if ratio <= 0.8 else [])
    unique = (is_id and ratio > 0.5) or (ratio > 0.8 and len(filled) > 30)
    return Column(name, "id" if unique else "category", out, labels=labels, ordered=ordered)


# ---------------------------------------------------------------- tables

def _unique_names(header):
    seen, out = {}, []
    for i, h in enumerate(header):
        base = re.sub(r"\s+", " ", str(h)).strip()[:80] or f"Column {i + 1}"
        seen[base.lower()] = n = seen.get(base.lower(), 0) + 1
        out.append(base if n == 1 else f"{base} ({n})")
    return out


def _without_totals(rows, notes):
    firsts = [re.sub(r"\s+", " ", next((c for c in r if not _blank(c)), "")).strip() for r in rows]
    plain = {f.lower() for f in firsts}

    def total(text):                                  # "Total", "Grand total", and "Lagos Total" under the Lagos rows
        return bool(TOTAL_RE.match(text)) or (text.lower().endswith(" total") and text.lower()[:-6] in plain)

    kept = [r for r, f in zip(rows, firsts) if not total(f)]
    if len(kept) < len(rows):
        notes.append(f"{len(rows) - len(kept)} total row(s) were left out so nothing is counted twice.")
    return kept


def _unpivot(header, rows, notes):
    """Months, quarters or years across the columns -> one row for each."""
    periods = [i for i, h in enumerate(header) if _is_period(h)]
    if len(periods) < 3:
        return header, rows
    cells = [r[i] for r in rows for i in periods if not _blank(r[i])]
    if not cells or sum(1 for c in cells if parse_number(c)) < 0.85 * len(cells):
        return header, rows
    keep = [i for i, h in enumerate(header) if i not in periods and not TOTAL_RE.match(h.strip())]
    name = "Year" if all(re.fullmatch(r"\d{4}", header[i].strip()) for i in periods) else "Period"
    notes.append(f"The {len(periods)} period columns ({header[periods[0]]} to {header[periods[-1]]}) were turned into rows to show the trend.")
    return [header[i] for i in keep] + [name, "Value"], [[r[i] for i in keep] + [header[p], r[p]] for r in rows for p in periods
                                                         if not _blank(r[p])]


def _combine(tables):
    """Sheets with the same columns (one per month or site) become one table with a column naming the sheet."""
    groups = {}
    for t in tables:
        groups.setdefault(tuple(h.strip().lower() for h in t.header), []).append(t)
    out = []
    for group in groups.values():
        if len(group) == 1:
            out.append(group[0])
            continue
        biggest = max(group, key=lambda t: len(t.rows))
        everything = {tuple(r) for r in biggest.rows}
        others = [tuple(r) for t in group if t is not biggest for r in t.rows]
        if others and sum(1 for r in others if r in everything) >= 0.9 * len(others):
            out.append(biggest)                      # an "All" sheet plus its parts: adding them would count rows twice
            continue
        names = [t.id.split(" / ", 1)[-1] for t in group]
        if len(set(names)) < len(names):
            names = [t.id for t in group]
        out.append(Table(" + ".join(names)[:120], ["Sheet"] + group[0].header,
                         [[n] + r for n, t in zip(names, group) for r in t.rows]))
    return out


def prepare(tables) -> list:
    """The Data for every usable table, the most useful one first."""
    found = []
    for t in _combine(tables):
        notes = []
        header = _unique_names(t.header)
        rows = _without_totals([r for r in t.rows if not all(_blank(c) for c in r)], notes)
        header, rows = _unpivot(header, rows, notes)
        if not rows:
            continue
        if len(rows) > MAX_ROWS:
            raise TooManyRows(f"{t.id} has {len(rows):,} rows")
        columns = []
        for i, name in enumerate(header):
            column = _column(name, [r[i] if i < len(r) else "" for r in rows], notes)
            if column:
                columns.append(column)
        currency = next((c for c in columns if c.kind == "category" and re.search(r"\bcurrency\b", words(c.name), re.I)), None)
        if currency and currency.size > 1:
            notes.append(f"This data has more than one currency ({', '.join(currency.labels[:4])}). Totals add them together: "
                         f"choose one in the {currency.name} filter.")
        data = Data(t.id, columns, len(rows), notes)
        if data.kinds("number") or [c for c in data.kinds("category") if c.size > 1]:
            found.append(data)
    found.sort(key=lambda d: -(math.log10(d.count + 1) * (1 + min(4, len(d.kinds("number"))) + min(4, len(d.kinds("category")))
                                                          + 2 * bool(d.kinds("date")))))
    return found


def profile(data) -> dict:
    """What the AI sees to choose the dashboard: names, kinds and a summary of each column, not the rows."""
    columns = []
    for c in data.columns:
        entry = {"column": c.name, "kind": c.kind}
        values = [v for v in c.values if v is not None] if c.kind != "text" else []
        if c.kind == "number":
            entry.update(unit=c.unit or None, can_be_added_up=c.additive, min=min(values), max=max(values),
                         average=float(f"{sum(values) / len(values):.6g}"))
        elif c.kind == "date":
            entry.update(first=str(EPOCH + timedelta(min(values))), last=str(EPOCH + timedelta(max(values))))
        elif c.kind == "category":
            entry.update(different_values=c.size, ordered=c.ordered, values=[x[:40] for x in c.labels[:12]])
        elif c.kind == "id":
            entry.update(different_values=c.size)
        if c.kind != "text" and len(values) < data.count:
            entry["blank_cells"] = data.count - len(values)
        columns.append(entry)
    return {"table": data.name, "rows": data.count, "columns": columns}


# ---------------------------------------------------------------- choosing the dashboard

def _count_says_nothing(data, *columns) -> bool:
    """A table that is already a summary (one row per site and month) has the same number of rows everywhere, so counting them
    tells the reader nothing."""
    columns = [c for c in columns if c and c.kind == "category"]
    if not data.kinds("number") or not columns:
        return False
    sizes = Counter(zip(*(c.values for c in columns)))
    return len(sizes) > 1 and len(set(sizes.values())) == 1


def caption(spec, suffix="") -> str:
    """The line under a title: what is shown, without repeating the title when it already says so."""
    text = spec["caption"] + suffix
    return text[len(spec["title"]):].removeprefix(" · ") if text.lower().startswith(spec["title"].lower()) else text


def measure_text(agg, column) -> str:
    name = words(column.name) if column else ""
    lead = {"count": "Number of records", "sum": "Total", "avg": "Average", "min": "Lowest", "max": "Highest", "distinct": "Number of different"}[agg]
    if agg == "count":
        return lead
    if name.lower().startswith(lead.lower() + " "):            # "total_bill": "Total bill", not "Total total bill"
        return name[:1].upper() + name[1:]
    return f"{lead} {name}"


def _where(data, raw):
    """[{column, values}] with only real values of real columns; None if a condition can't be met."""
    out = []
    for item in raw if isinstance(raw, list) else [raw] if raw else []:
        column = data.column(item.get("column")) if isinstance(item, dict) else None
        if not column or column.kind not in ("category", "id"):
            return None
        wanted = item.get("values", item.get("value"))
        wanted = {str(v).strip().lower() for v in (wanted if isinstance(wanted, list) else [wanted])}
        values = [x for x in column.labels if x.lower() in wanted]
        if not values:
            return None
        out.append({"column": column.name, "values": values})
    return out


def _measure(data, raw):
    """(agg, column or None, unit) or None."""
    agg = {"average": "avg", "mean": "avg", "total": "sum"}.get(str(raw.get("agg") or "count").lower(), str(raw.get("agg") or "count").lower())
    column = data.column(raw.get("column"))
    if agg == "count":
        return agg, None, ""
    if not column:
        return None
    if agg == "distinct":
        return (agg, column, "") if column.kind in ("category", "id") else None
    if agg not in AGGS or column.kind != "number":
        return None
    if agg == "sum" and not column.additive:         # adding up percentages, prices or ages means nothing
        agg = "avg"
    return agg, column, column.unit


def _title(raw, fallback) -> str:
    """The AI's title, unless it states figures: those come only from the data."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip()[:90]
    figures = re.sub(r"\btop \d{1,2}\b|\b(19|20)\d\d\b|\bq[1-4]\b", "", text, flags=re.I)
    return fallback if not text or re.search(r"\d", figures) else text


def _only(where) -> str:
    return " · only " + " and ".join(f"{words(w['column'])}: {' or '.join(w['values'][:3])}" for w in where) if where else ""


def _check_kpi(data, raw):
    where = _where(data, raw.get("where"))
    if where is None:
        return None
    asked = {"asked": str(raw["asked"])[:120]} if raw.get("asked") else {}          # the person's own words for this KPI
    if str(raw.get("agg")).lower() == "share":
        if not where:
            return None
        return {"agg": "share", "column": None, "unit": "%", "where": where, "label": proper(_title(raw.get("label"), "Share of records")),
                "caption": "Share of records" + _only(where), **asked}
    if str(raw.get("agg")).lower() == "ratio":          # one total as a percentage of another, e.g. spent as % of budget
        part, whole = data.column(raw.get("column")), data.column(raw.get("of"))
        if not part or not whole or part is whole or part.kind != "number" or whole.kind != "number":
            return None
        text = f"{words(part.name)[:1].upper()}{words(part.name)[1:]} as % of {words(whole.name)}"
        return {"agg": "ratio", "column": part.name, "of": whole.name, "unit": "%", "where": where,
                "label": proper(_title(raw.get("label"), text)), "caption": text + _only(where), **asked}
    measure = _measure(data, raw)
    if not measure:
        return None
    agg, column, unit = measure
    text = measure_text(agg, column)
    return {"agg": agg, "column": column.name if column else None, "unit": unit, "where": where,
            "label": proper(_title(raw.get("label"), text)), "caption": text + _only(where), **asked}


def _check_chart(data, raw):
    kind, where = str(raw.get("type") or "").lower(), _where(data, raw.get("where"))
    if kind not in TYPES or where is None:
        return None
    if kind == "histogram":
        column = data.column(raw.get("column"))
        if not column or column.kind != "number" or len({v for v in column.values if v is not None}) < 8:
            return None
        return {"type": kind, "agg": "count", "column": column.name, "unit": "", "dimension": None, "series": None, "where": where,
                "title": proper(_title(raw.get("title"), f"How {words(column.name)} is spread")),
                "caption": f"Number of records by {words(column.name)}" + _only(where), **_placing(raw)}
    measure, dimension, series = _measure(data, raw), data.column(raw.get("dimension")), data.column(raw.get("series"))
    if not measure or not dimension or dimension.kind not in ("date", "category", "id"):
        return None
    agg, column, unit = measure
    if column is dimension or (agg == "count" and _count_says_nothing(data, dimension)):
        return None
    if series and (series.kind != "category" or series is dimension or series.size < 2 or series is column):
        series = None
    parts = agg == "count" or (agg == "sum" and all(v is None or v >= 0 for v in column.values))     # the pieces make a whole
    if dimension.kind == "date":
        if len({v for v in dimension.values if v is not None}) < 2:
            return None
        kind = "stacked" if kind == "stacked" and series and parts else "trend"
    else:
        if dimension.size < 2:
            return None
        chosen = kind == "bar" or (kind == "column" and dimension.size <= MAX_COLUMNS_SHOWN)   # asked for by name (editing the dashboard)
        if not chosen and ((kind == "heatmap" and not series) or (kind == "stacked" and not (series and parts))
                           or (kind == "split" and not (parts and dimension.size <= MAX_PARTS)) or kind in ("trend", "bar", "column")):
            kind = "column" if dimension.ordered and dimension.size <= MAX_COLUMNS_SHOWN else "bar"
        if kind not in ("stacked", "heatmap"):
            series = None
    try:
        top = min(20, max(3, int(raw.get("top") or 10)))
    except (TypeError, ValueError):
        top = 10
    spec = {"type": kind, "agg": agg, "column": column.name if column else None, "unit": unit, "dimension": dimension.name,
            "series": series.name if series else None, "where": where, "top": top, "measure": proper(measure_text(agg, column)), **_placing(raw)}
    if dimension.kind == "date":
        grain = str(raw.get("grain") or "auto").lower()
        spec["grain"] = grain if grain in GRAINS else "auto"
    if series:                                       # the same series (and colours) whatever is filtered later
        limit = MAX_LINES if kind == "trend" else MAX_STACK if kind == "stacked" else MAX_HEAT_COLS
        if kind == "stacked" and series.size == limit + 1:
            limit += 1                               # "Other" standing for a single name would only hide it
        sizes = Counter(series.values)
        spec["keep"] = sorted(sorted(range(series.size), key=lambda i: -sizes[series.labels[i]])[:limit])
    text = (f"{measure_text(agg, column)} {'over time' if dimension.kind == 'date' else 'by ' + words(dimension.name)}"
            + (f" and {words(series.name)}" if series else ""))
    spec["title"], spec["caption"] = proper(_title(raw.get("title"), text)), text + _only(where)
    return spec


def _placing(raw) -> dict:
    """Where a chart sits: its page (checked against the pages in check_plan) and, when the person chose it, its width
    ("wide": a full row; "normal": never stretched to one)."""
    out = {}
    try:
        out["page"] = max(0, int(raw.get("page") or 0))
    except (TypeError, ValueError):
        out["page"] = 0
    if raw.get("size") in ("wide", "normal"):
        out["size"] = raw["size"]
    return out


def _signature(spec):
    return tuple(str(spec.get(k)) for k in ("type", "agg", "column", "of", "dimension", "series", "where"))


def _main_date(data):
    return max(data.kinds("date"), default=None, key=lambda c: sum(v is not None for v in c.values) * (
        1.2 if re.search(r"creat|rais|open|start|order|invoice|^date$|report", words(c.name), re.I) else 1))


def _filters(data, wanted=(), fill=True):
    options = [c for c in data.kinds("category") if 2 <= c.size <= 60]
    chosen = [c for c in options if re.search(r"\bcurrency\b", words(c.name), re.I)]
    for name in wanted if isinstance(wanted, list) else []:
        column = data.column(name) if isinstance(name, str) else None
        if column in options and column not in chosen:
            chosen.append(column)
    if fill and len(chosen) < 2:
        chosen += [c for c in sorted(options, key=lambda c: abs(c.size - 6)) if c not in chosen][:3 - len(chosen)]
    return [c.name for c in chosen[:MAX_FILTERS]]


def main_numbers(data) -> list:
    """The number columns, those most likely to matter first: what can be added up, money, then amounts and quantities."""
    return sorted(data.kinds("number"), key=lambda c: (not c.additive, c.unit not in ("₦", "$", "€", "£"), not MAIN_RE.search(words(c.name))))


def rule_plan(data) -> dict:
    """The dashboard for this data by fixed rules."""
    when = _main_date(data)
    numbers = main_numbers(data)
    groups = sorted([c for c in data.kinds("category") if c.size > 1], key=lambda c: (c.size > 40, abs(c.size - 6)))
    few = [c for c in groups if c.size <= MAX_PARTS]

    def how(c):
        return {"agg": "sum" if c.additive else "avg", "column": c.name}

    main = how(numbers[0]) if numbers else {"agg": "count"}
    summary = bool(groups) and _count_says_nothing(data, groups[0])
    size = main if summary else {"agg": "count"}                # how big a group is: its records, or its total in a summary
    kpis = ([] if summary else [{"agg": "count"}]) + [how(c) for c in numbers[:3]]
    if summary:
        kpis.append({**main, "agg": "avg", "label": f"Average {words(main['column'])} per row"})
        kpis.append({**main, "agg": "max"})
    state = next((c for c in groups if re.search(r"\b(status|state|stage|result|outcome)\b", words(c.name), re.I)), None)
    if state:
        top = Counter(v for v in state.values if v).most_common(1)[0][0]
        kpis.append({"agg": "share", "where": [{"column": state.name, "values": [top]}], "label": f"{words(state.name)}: {top}"})
    kpis += [{"agg": "distinct", "column": c.name} for c in data.kinds("id")[:1] if c.size < data.count]
    charts = []
    if when:
        charts.append({"type": "trend", "dimension": when.name, **main})
    periods = [c for c in groups if c.ordered and re.search(r"\b(period|year|month|quarter|week)\b", words(c.name), re.I)]
    charts += [{"type": "column", "dimension": c.name, **main} for c in periods[:1] if not when]
    groups = [c for c in groups if c not in periods] + periods
    if groups:
        charts.append({"type": "bar", "dimension": groups[0].name, **main})
    charts += [{"type": "split", "dimension": c.name, **size} for c in few if c is not groups[0] and c not in periods][:1]
    if when and few:
        charts.append({"type": "stacked", "dimension": when.name, "series": few[0].name, **main})
    charts += [{"type": "bar", "dimension": groups[0].name, **how(c)} for c in numbers[1:2] if groups]
    if len(groups) > 1:
        charts.append({"type": "heatmap", "dimension": groups[0].name, "series": groups[1].name, **size})
        charts.append({"type": "bar", "dimension": groups[1].name, **main})
    charts += [{"type": "histogram", "column": c.name} for c in numbers[:2]]
    return {"title": "", "kpis": kpis, "charts": charts[:7]}


THEMES = ("corporate", "ocean", "sunset", "forest")      # colour themes (dashboard_render.THEME_COLOURS)


def check_plan(plan, data, fill=True) -> dict:
    """The plan with only what this data can answer. Whatever had to be dropped is made up from the fixed rules, unless
    fill is False (a person's own changes, made on the dashboard: what they removed stays removed). Key figures the person
    named themselves ("own_kpis") are never topped up with others."""
    plan = plan if isinstance(plan, dict) else {}
    result, dropped = {"kpis": [], "charts": []}, 0

    def take(source, check, key, limit):
        nonlocal dropped
        for raw in source if isinstance(source, list) else []:
            spec = check(data, raw) if isinstance(raw, dict) else None
            if spec is None:
                dropped += 1
            elif len(result[key]) < limit and _signature(spec) not in {_signature(s) for s in result[key]}:
                result[key].append(spec)

    take(plan.get("kpis"), _check_kpi, "kpis", MAX_KPIS)
    take(plan.get("charts"), _check_chart, "charts", MAX_CHARTS)
    if fill and (dropped or not result["charts"]):
        rules = rule_plan(data)
        if len(result["kpis"]) < 3 and not plan.get("own_kpis"):
            take(rules["kpis"], _check_kpi, "kpis", 5)
        if len(result["charts"]) < 4:
            take(rules["charts"], _check_chart, "charts", 6)
    when = _main_date(data)
    file = re.sub(r"\.(xlsx|xlsm|csv|docx|pptx|pdf|txt)\b", "", data.name, flags=re.I).split(" / ")[0]
    file = words(file)[:60]
    result["title"] = proper(_title(plan.get("title"), f"{file[:1].upper()}{file[1:]} dashboard"))
    result["filters"] = _filters(data, plan.get("filters"), fill)
    result["date"] = when.name if when else None
    theme = str(plan.get("theme") or "").lower()
    result["theme"] = theme if theme in THEMES else THEMES[0]
    layout = str(plan.get("layout") or "").lower()
    result["layout"] = layout if layout in LAYOUTS else LAYOUTS[0]
    result["pages"] = _pages(plan.get("pages"), result["charts"])
    if plan.get("own_kpis"):
        result["own_kpis"] = [str(k)[:120] for k in plan["own_kpis"]][:12] if isinstance(plan["own_kpis"], list) else True
    return result


def _pages(names, charts) -> list:
    """The page names, with every chart's "page" pointing at one of them. No pages chosen: one page, or with more than
    PAGE_SPLIT charts an overview of the first three and the rest on a second page. Pages left without a chart are dropped."""
    names = [re.sub(r"\s+", " ", str(n)).strip()[:30] for n in names][:MAX_PAGES] if isinstance(names, list) else []
    if not names:
        for i, c in enumerate(charts):
            c["page"] = 0 if len(charts) <= PAGE_SPLIT or i < 3 else 1
        return ["Overview"] + (["Details"] if len(charts) > PAGE_SPLIT else [])
    names = [proper(n) or f"Page {i + 1}" for i, n in enumerate(names)]
    for c in charts:
        c["page"] = min(c.get("page") or 0, len(names) - 1)
    used = sorted({c["page"] for c in charts} | {0})
    for c in charts:
        c["page"] = used.index(c["page"])
    return [names[i] for i in used]


# ---------------------------------------------------------------- figures (the same in templates/dashboard.html)

def _matching(data, where):
    rows = range(data.count)
    for w in where or []:
        values, wanted = data.column(w["column"]).values, set(w["values"])
        rows = [i for i in rows if values[i] in wanted]
    return rows


class _Acc:
    __slots__ = ("count", "sum", "n", "min", "max", "seen")

    def __init__(self):
        self.count = self.sum = self.n = 0
        self.min = self.max = None
        self.seen = set()

    def add(self, value, agg):
        self.count += 1
        if value is None or agg == "count":
            return
        if agg == "distinct":
            self.seen.add(value)
            return
        self.n += 1
        self.sum += value
        self.min = value if self.min is None or value < self.min else self.min
        self.max = value if self.max is None or value > self.max else self.max

    def result(self, agg):
        if agg == "count":
            return self.count
        if agg == "distinct":
            return len(self.seen)
        if not self.n:
            return None
        return {"sum": self.sum, "avg": self.sum / self.n, "min": self.min, "max": self.max}[agg]


def kpi_value(data, kpi):
    rows = _matching(data, kpi["where"])
    if kpi["agg"] == "share":
        return 100 * len(rows) / data.count if data.count else None
    if kpi["agg"] == "ratio":
        part, whole = data.column(kpi["column"]).values, data.column(kpi["of"]).values
        top = sum(part[i] for i in rows if part[i] is not None and whole[i] is not None)
        bottom = sum(whole[i] for i in rows if part[i] is not None and whole[i] is not None)
        return 100 * top / bottom if bottom else None
    values = data.column(kpi["column"]).values if kpi["column"] else None
    acc = _Acc()
    for i in rows:
        acc.add(values[i] if values else None, kpi["agg"])
    return acc.result(kpi["agg"])


def grain_for(first, last) -> str:
    days = last - first
    return "day" if days <= 45 else "week" if days <= 182 else "month" if days <= 1500 else "quarter" if days <= 3700 else "year"


def bucket(day, grain):
    if grain == "day":
        return day
    if grain == "week":
        return day - (day + 3) % 7                  # the Monday
    d = EPOCH + timedelta(day)
    return d.year * 12 + d.month - 1 if grain == "month" else d.year * 4 + (d.month - 1) // 3 if grain == "quarter" else d.year


def day_text(day) -> str:
    d = EPOCH + timedelta(day)
    return f"{d.day} {MONTHS[d.month - 1][:3].capitalize()} {d.year}"


def bucket_text(key, grain) -> str:
    if grain in ("day", "week"):
        return day_text(key)
    if grain == "month":
        return f"{MONTHS[key % 12][:3].capitalize()} {key // 12}"
    return f"Q{key % 4 + 1} {key // 4}" if grain == "quarter" else str(key)


def _last_day(key, grain):
    if grain in ("day", "week"):
        return key + (6 if grain == "week" else 0)
    months = {"month": key + 1, "quarter": (key + 1) * 3, "year": (key + 1) * 12}[grain]
    return (date(months // 12, months % 12 + 1, 1) - EPOCH).days - 1


def _nice_step(span, parts=8):
    raw = span / parts
    power = 10.0 ** math.floor(math.log10(raw))
    return next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw * 0.999999)


def _histogram(data, spec, rows):
    column = data.column(spec["column"])
    found = sorted(column.values[i] for i in rows if column.values[i] is not None)
    if not found:
        return {"labels": [], "series": [], "suffix": "", "highlight": ""}
    low, high = found[0], found[-1]
    step = _nice_step(high - low) if high > low else 1
    if all(v == math.floor(v) for v in found):
        step = max(1, math.ceil(step))
    start = math.floor(low / step)
    counts = [0] * (math.floor(high / step) - start + 1)
    for v in found:
        counts[math.floor(v / step) - start] += 1
    middle = len(found) // 2
    median = found[middle] if len(found) % 2 else (found[middle - 1] + found[middle]) / 2
    labels = [f"{show((start + i) * step, column.unit)} – {show((start + i + 1) * step, column.unit)}" for i in range(len(counts))]
    return {"labels": labels, "series": [{"name": "Number of records", "color": 0, "values": counts}], "suffix": "",
            "highlight": f"Half of the records are at or below {show(median, column.unit)}"}


def aggregate(data, spec) -> dict:
    """{"labels", "series": [{"name", "color" (-1 = Other), "values"}], "suffix", "highlight"} for one chart."""
    rows, agg = _matching(data, spec["where"]), spec["agg"]
    if spec["type"] == "histogram":
        return _histogram(data, spec, rows)
    dimension, additive = data.column(spec["dimension"]), agg in ("count", "sum")
    values = data.column(spec["column"]).values if spec["column"] else None
    series = data.column(spec["series"]) if spec["series"] else None
    dated, every = dimension.kind == "date", len(rows)
    rows = [i for i in rows if dimension.values[i] is not None]
    if not rows:
        return {"labels": [], "series": [], "suffix": "", "highlight": ""}
    suffix, left = "", []
    if dated:
        first, last = min(dimension.values[i] for i in rows), max(dimension.values[i] for i in rows)
        grain = spec["grain"]
        if grain == "auto" or (last - first) / {"day": 1, "week": 7, "month": 30, "quarter": 91, "year": 365}[grain] > MAX_POINTS:
            grain = grain_for(first, last)
        key_of = [None if v is None else bucket(v, grain) for v in dimension.values]
        keys = list(range(bucket(first, grain), bucket(last, grain) + 1, 7 if grain == "week" else 1))
        labels = [bucket_text(k, grain) for k in keys]
        suffix = f" · by {grain}"
        if grain != "day" and _last_day(keys[-1], grain) - last > 3:       # so a short last month isn't read as a drop
            suffix += f" · data ends {day_text(last)}"
    else:
        key_of = dimension.values

    names = [series.labels[i] for i in spec["keep"]] if series else []
    known, whole, parts = set(names), {}, {}
    for i in rows:
        key, value = key_of[i], values[i] if values else None
        whole.setdefault(key, _Acc()).add(value, agg)
        if series:
            s = series.values[i]
            parts.setdefault((s if s in known else None, key), _Acc()).add(value, agg)       # None: Other, or blank

    if not dated:
        score = {k: a.result(agg) for k, a in whole.items()}
        keys = ([k for k in dimension.labels if k in whole] if dimension.ordered
                else sorted((k for k in whole if score[k] is not None), key=lambda k: -score[k]))
        limit = MAX_HEAT_ROWS if spec["type"] == "heatmap" else MAX_COLUMNS_SHOWN if dimension.ordered and spec["type"] != "bar" else spec["top"]
        keys, left = keys[:limit], keys[limit:]
        if left:
            suffix += f" · {'first' if dimension.ordered else 'top'} {len(keys)} of {len(keys) + len(left)}"
        labels = list(keys)
    if every > len(rows):
        suffix += f" · {every - len(rows):,} without {words(dimension.name)} not shown"
    empty = 0 if additive else None

    def value_of(acc):
        value = acc.result(agg) if acc else None
        return empty if value is None else value

    if series:
        out = [{"name": n, "color": i, "values": [value_of(parts.get((n, k))) for k in keys]} for i, n in enumerate(names)]
        if any(s is None for s, _ in parts):
            if spec["type"] == "stacked":
                out.append({"name": "Other", "color": -1, "values": [value_of(parts.get((None, k))) for k in keys]})
            elif series.size > len(names):
                suffix += f" · {len(names)} largest of {series.size} {words(series.name)}"
        return {"labels": labels, "series": out, "suffix": suffix, "highlight": ""}

    found, highlight = [value_of(whole.get(k)) for k in keys], ""
    total = sum(a.result(agg) or 0 for a in whole.values()) if additive else None
    real = [(v, l) for v, l in zip(found, labels) if v is not None]
    if len(real) > 1:
        best = max(v for v, _ in real)
        share = ""
        if additive and not dated and total > 0 and all((a.result(agg) or 0) >= 0 for a in whole.values()):
            share = f" ({show(100 * best / total, '%')} of the total)"
        highlight = f"Highest: {next(l for v, l in real if v == best)}, {show(best, spec['unit'])}{share}"
    if left and additive:
        labels.append(f"All others ({len(left)})")
        found.append(sum(whole[k].result(agg) or 0 for k in left))
    return {"labels": labels, "series": [{"name": spec["measure"], "color": 0, "values": found}], "suffix": suffix, "highlight": highlight,
            "others": bool(left and additive)}


def show(value, unit="") -> str:
    """A figure as people read it: 1,284 · 12.9K · ₦4.2M · 45.3%"""
    if value is None:
        return "–"
    size, suffix = abs(value), ""
    if size >= 10_000:
        for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
            if size >= limit * 0.99995:
                size /= limit
                break
    digits = 0 if float(size).is_integer() else 1 if suffix or size >= 100 or unit == "%" else 2
    text = f"{Decimal(size).quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP):,}"
    text = (text.rstrip("0").rstrip(".") if "." in text else text) + suffix
    sign = "-" if value < 0 and text.strip("0.,") else ""
    return f"{sign}{text}%" if unit == "%" else f"{sign}{unit}{text}"
