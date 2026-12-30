"""Answers about a table, worked out from its rows (data_questions.py). No AI here: it runs a small query that names columns,
filters and a calculation, checks every part of it against the data, and writes the answer with how it was worked out.

run(query, data) -> {"text", "rows"}; raises Problem with a sentence for the person when the data can't answer it.
overview(data)   -> what is in the table: columns, dates, totals, common values.
"""
import difflib
import re
import statistics
from collections import Counter

import dashboard_data as dd

MOST_GROUPS, MOST_ROWS, MOST_MEASURES, MOST_COLUMNS = 25, 5000, 5, 6
AGGS = dd.AGGS + ("median", "share")
OPS = {"is": "is", "equals": "is", "=": "is", "in": "is", "is_not": "is_not", "not_equals": "is_not", "!=": "is_not", "contains": "contains", "gt": "gt", ">": "gt",
       "after": "gt", "gte": "gte", ">=": "gte", "lt": "lt", "<": "lt", "before": "lt", "lte": "lte", "<=": "lte", "between": "between", "blank": "blank",
       "not_blank": "not_blank"}
SAY = {"gt": "over", "gte": "at least", "lt": "under", "lte": "at most"}
SAY_DATE = {"gt": "after", "gte": "from", "lt": "before", "lte": "up to"}


class Problem(Exception):
    """Why the data can't answer it, in words for the person."""


def figure(value, unit="") -> str:
    """The exact figure: 1,234,567.89. Answers aren't shortened to 1.2M as on a dashboard."""
    if value is None:
        return "none"
    text = f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"
    text = "0" if text in ("-0", "") else text
    if unit == "%":
        return text + "%"
    return f"-{unit}{text[1:]}" if text.startswith("-") else unit + text


def _cell(column, value) -> str:
    if value is None:
        return ""
    return dd.day_text(value) if column.kind == "date" else figure(value, column.unit) if column.kind == "number" else str(value)


def _column(data, name):
    column = data.column(name)
    if column:
        return column
    close = difflib.get_close_matches(str(name or "").lower(), [c.name.lower() for c in data.columns], 1, 0.75)
    if close:
        return data.column(close[0])
    raise Problem(f"There is no column for \"{str(name)[:60]}\". The columns are: {', '.join(c.name for c in data.columns[:25])}.")


# ---------------------------------------------------------------- filters

def _number(column, value) -> float:
    found = dd.parse_number(str(value))
    if not found:
        raise Problem(f"I need a number to compare {column.name} with, but got \"{str(value)[:40]}\".")
    return found[0]


def _day(column, value) -> int:
    day = dd.parse_dates([str(value)])[0][0]
    if day is None:
        raise Problem(f"I need a date to compare {column.name} with, but got \"{str(value)[:40]}\".")
    return day


def _known_values(column, wanted) -> list:
    """The values in the data for what the person wrote: exact, or the only one containing it, or a near spelling."""
    if column.kind == "text":
        labels = list(dict.fromkeys(str(v).strip() for v in column.values if not dd._blank(v)))
    else:
        labels = column.labels
    out = []
    for w in wanted:
        low = re.sub(r"\s+", " ", str(w)).strip().lower()
        found = [x for x in labels if x.lower() == low]
        if not found and len(low) >= 3:
            found = [x for x in labels if re.search(rf"\b{re.escape(low)}\b", x.lower())]
        if not found:
            near = difflib.get_close_matches(low, [x.lower() for x in labels], 1, 0.8)
            found = [x for x in labels if x.lower() in near]
        if not found:
            some = f" It has: {', '.join(labels[:15])}{'…' if len(labels) > 15 else ''}." if column.kind == "category" else ""
            raise Problem(f"I couldn't find \"{str(w)[:60]}\" in {column.name}.{some}")
        out += [x for x in found if x not in out]
    return out


def _filter(data, raw) -> tuple:
    """(test for one row number, the condition in words)."""
    if not isinstance(raw, dict):
        raise Problem("I couldn't work out that question. Please ask it in another way.")
    column, op = _column(data, raw.get("column")), OPS.get(str(raw.get("op") or "is").lower().replace(" ", "_"))
    value = raw.get("values", raw.get("value"))
    values, name = value if isinstance(value, list) else [value], dd.words(column.name)
    rows = column.values
    if op is None:
        raise Problem("I couldn't work out one of the conditions. Please ask it in another way.")
    if op in ("blank", "not_blank"):
        empty = [v is None or (column.kind == "text" and dd._blank(v)) for v in rows]
        return (lambda i: empty[i]) if op == "blank" else (lambda i: not empty[i]), f"{name} is {'empty' if op == 'blank' else 'filled in'}"
    if not values or all(v is None or str(v).strip() == "" for v in values):
        raise Problem(f"I didn't catch what {name} should be. Please say it again.")
    if column.kind in ("number", "date"):
        read, say, words = (_number, lambda v: figure(v, column.unit), SAY) if column.kind == "number" else (_day, dd.day_text, SAY_DATE)
        points = [read(column, v) for v in values]
        if op == "between":
            if len(points) != 2:
                raise Problem(f"I need a start and an end for {name}.")
            low, high = sorted(points)
            return lambda i: rows[i] is not None and low <= rows[i] <= high, f"{name} from {say(low)} to {say(high)}"
        if op in ("is", "is_not"):
            kept = set(points)
            return (lambda i: rows[i] in kept) if op == "is" else (lambda i: rows[i] is not None and rows[i] not in kept), \
                f"{name} is {'' if op == 'is' else 'not '}{' or '.join(map(say, points))}"
        if op == "contains":
            raise Problem(f"{name} holds {column.kind}s, so it can't be searched for text.")
        p = points[0]
        test = {"gt": lambda v: v > p, "gte": lambda v: v >= p, "lt": lambda v: v < p, "lte": lambda v: v <= p}[op]
        return lambda i: rows[i] is not None and test(rows[i]), f"{name} {words[op]} {say(p)}"
    if op == "contains":
        parts = [str(v).strip().lower() for v in values]
        return lambda i: rows[i] is not None and any(p in str(rows[i]).lower() for p in parts), f"{name} contains {' or '.join(str(v) for v in values)}"
    if op not in ("is", "is_not"):
        raise Problem(f"{name} isn't a number or a date, so it can't be compared that way.")
    found = _known_values(column, values)
    kept, short = {x.lower() for x in found}, " or ".join(found[:5]) + (f" or {len(found) - 5} more" if len(found) > 5 else "")
    clean = [None if v is None else str(v).strip().lower() for v in rows]
    return (lambda i: clean[i] in kept) if op == "is" else (lambda i: clean[i] is not None and clean[i] not in kept), f"{name} is {'' if op == 'is' else 'not '}{short}"


# ---------------------------------------------------------------- calculations

def _measures(data, raw) -> list:
    """[(agg, column or None, name)]"""
    out = []
    for m in (raw if isinstance(raw, list) and raw else [{"agg": "count"}])[:MOST_MEASURES]:
        m = m if isinstance(m, dict) else {}
        agg = {"average": "avg", "mean": "avg", "total": "sum", "percentage": "share", "percent": "share"}.get(str(m.get("agg") or "count").lower(), str(m.get("agg") or "count").lower())
        if agg not in AGGS:
            raise Problem("I can count, add up, average, and find the highest, lowest, middle value or share. Please ask for one of those.")
        if agg in ("count", "share"):
            out.append((agg, None, "Number of records" if agg == "count" else "Share of all records"))
            continue
        column = _column(data, m.get("column"))
        name = dd.words(column.name)
        if agg == "distinct":
            out.append((agg, column, f"Number of different {name}"))
        elif column.kind == "number":
            if agg == "sum" and not column.additive and column.unit == "%":
                raise Problem(f"Adding up {name} wouldn't mean anything, because it holds percentages. You can ask for its average.")
            out.append((agg, column, f"Middle value (median) of {name}" if agg == "median" else dd.measure_text(agg, column)))
        elif column.kind == "date" and agg in ("min", "max"):
            out.append((agg, column, f"{'Earliest' if agg == 'min' else 'Latest'} {name}"))
        else:
            raise Problem(f"{name} isn't a column of numbers, so I can't work out its {({'sum': 'total', 'avg': 'average'}).get(agg, agg)}. I can count its values instead.")
    return out


def _calculate(agg, column, rows, every):
    if agg == "count":
        return len(rows)
    if agg == "share":
        return 100 * len(rows) / every if every else None
    values = [v for v in (column.values[i] for i in rows) if v is not None and not (column.kind == "text" and dd._blank(v))]
    if agg == "distinct":
        return len({str(v).strip().lower() for v in values})
    if not values:
        return None
    return {"sum": sum, "avg": lambda v: sum(v) / len(v), "min": min, "max": max, "median": statistics.median}[agg](values)


def _say(agg, column, value) -> str:
    if value is None:
        return "none"
    if column and column.kind == "date":
        return dd.day_text(value)
    return figure(round(value, 1) if agg == "share" else value, "%" if agg == "share" else column.unit if column and agg != "distinct" else "")


def _title(query, fallback) -> str:
    return dd._title(query.get("title"), fallback)


def _basis(data, count, scope) -> str:
    if not scope:
        return f"_From all {data.count:,} records._"
    return f"_From {count:,} of {data.count:,} records, where {' and '.join(scope)}._"


# ---------------------------------------------------------------- the query

def run(query, data) -> dict:
    """{"text": the answer, "rows": (title, header, rows) when it is a list of records, otherwise None}"""
    tests, scope = [], []
    for raw in (query.get("filters") if isinstance(query.get("filters"), list) else [])[:8]:
        test, words = _filter(data, raw)
        tests.append(test)
        scope.append(words)
    rows = [i for i in range(data.count) if all(t(i) for t in tests)]
    kind = str(query.get("kind") or "figure").lower()
    if not rows:
        return {"text": f"**None.** No records match {' and '.join(scope)}." if scope else "There are no records.", "rows": None}
    if kind == "rows":
        return _rows(query, data, rows, scope)
    if kind == "groups":
        return _groups(query, data, rows, scope)
    measures = _measures(data, query.get("measures"))
    lines = []
    for agg, column, name in measures:
        value = _calculate(agg, column, rows, data.count)
        line = f"**{name}: {_say(agg, column, value)}**"
        if agg == "distinct" and value and value <= 15 and column.kind != "text":
            here = Counter(column.values[i] for i in rows if column.values[i] is not None)
            line += f" ({', '.join(x for x in column.labels if x in here)})"
        blank = sum(1 for i in rows if column.values[i] is None) if column and column.kind in ("number", "date") else 0
        if blank and value is not None:
            line += f" ({blank:,} without a value left out)"
        lines.append(line)
    text = lines[0] if len(lines) == 1 else "\n".join(f"- {line}" for line in lines)
    return {"text": f"{text}\n\n{_basis(data, len(rows), scope)}", "rows": None}


def _groups(query, data, rows, scope) -> dict:
    column, measures = _column(data, query.get("group_by")), _measures(data, query.get("measures"))
    name, grain = dd.words(column.name), ""
    if column.kind == "number":
        raise Problem(f"{name} is a column of numbers, so it doesn't make groups. You can ask for its total, average, highest or lowest.")
    if column.kind == "date":
        days = [column.values[i] for i in rows if column.values[i] is not None]
        if not days:
            raise Problem(f"None of those records has a date in {name}.")
        grain = str(query.get("grain") or "auto").lower()
        grain = grain if grain in dd.GRAINS else dd.grain_for(min(days), max(days))
        key_of = lambda i: None if column.values[i] is None else dd.bucket(column.values[i], grain)
    else:
        key_of = lambda i: None if column.kind == "text" and dd._blank(column.values[i]) else column.values[i]
    groups = {}
    for i in rows:
        groups.setdefault(key_of(i), []).append(i)
    blank = len(groups.pop(None, []))
    agg, measured, _ = measures[0]
    score = {k: _calculate(agg, measured, v, data.count) for k, v in groups.items()}
    having = query.get("having") if isinstance(query.get("having"), dict) else None
    if having and OPS.get(str(having.get("op"))) in ("gt", "gte", "lt", "lte"):
        limit, op = dd.parse_number(str(having.get("value"))), OPS[str(having["op"])]
        if limit:
            test = {"gt": lambda v: v > limit[0], "gte": lambda v: v >= limit[0], "lt": lambda v: v < limit[0], "lte": lambda v: v <= limit[0]}[op]
            groups = {k: v for k, v in groups.items() if score[k] is not None and test(score[k])}
            scope = scope + [f"the {name} has {measures[0][2].lower()} {SAY[op]} {figure(limit[0])}"]
            if not groups:
                return {"text": f"**None.** No {name} has {measures[0][2].lower()} {SAY[op]} {figure(limit[0])}.", "rows": None}
    sort = str(query.get("sort") or "").lower()
    natural = column.kind == "date" or column.ordered
    if sort not in ("asc", "desc"):
        order = sorted(groups) if column.kind == "date" else [k for k in column.labels if k in groups] if natural else sorted(groups, key=lambda k: -(score[k] if score[k] is not None else float("-inf")))
    else:
        order = sorted(groups, key=lambda k: (score[k] is None, (score[k] or 0) * (-1 if sort == "desc" else 1)))
    try:
        limit = max(1, min(MOST_GROUPS, int(query.get("limit") or (MOST_GROUPS if natural else 15 if len(order) <= 15 else 10))))
    except (TypeError, ValueError):
        limit = 10
    while (sort or not natural) and limit < min(len(order), MOST_GROUPS) and score[order[limit]] == score[order[limit - 1]]:
        limit += 1                                       # equal to the last one shown: "the most" can be more than one
    shown, text_of = order[:limit], (lambda k: dd.bucket_text(k, grain)) if grain else str
    whole = sum(v or 0 for v in score.values()) if agg in ("count", "sum") and (agg == "count" or all((v or 0) >= 0 for v in score.values())) else 0
    lines = []
    for n, k in enumerate(shown, 1):
        if len(measures) == 1:
            part = f" ({figure(round(100 * score[k] / whole, 1), '%')})" if whole and score[k] is not None and len(score) > 1 else ""
            lines.append(f"{'-' if natural and not sort else str(n) + '.'} **{text_of(k)}**: {_say(agg, measured, score[k])}{part}")
        else:
            lines.append(f"- **{text_of(k)}**: " + " · ".join(f"{m[2].lower() if m[1] is None else m[2]} {_say(m[0], m[1], _calculate(m[0], m[1], groups[k], data.count))}" for m in measures))
    title = _title(query, f"{measures[0][2]} by {f'{grain} of ' if grain else ''}{name}")
    text = f"**{title}**\n\n" + "\n".join(lines)
    if len(order) > len(shown):
        text += f"\n\nShowing {len(shown)} of {len(order):,}."
    if len(groups) == 2 and len(shown) == 2 and len(measures) == 1 and None not in (score[shown[0]], score[shown[1]]) and not (measured and measured.kind == "date"):
        high, low = sorted(shown, key=lambda k: -score[k])
        gap = score[high] - score[low]
        more = f" ({figure(round(100 * gap / score[low], 1), '%')} more)" if score[low] > 0 and gap and agg != "share" and not (measured and measured.unit == "%") else ""
        text += f"\n\nThe difference is **{_say(agg, measured, gap)}**: {text_of(high)} is higher{more}." if gap else "\n\nThey are the same."
    if blank:
        text += f"\n\n{blank:,} record(s) without {name} aren't in this list."
    return {"text": f"{text}\n\n{_basis(data, len(rows), scope)}", "rows": None}


def _rows(query, data, rows, scope) -> dict:
    named = query.get("columns") if isinstance(query.get("columns"), list) else []
    columns = list(dict.fromkeys(_column(data, c) for c in named))[:MOST_COLUMNS] or data.columns[:MOST_COLUMNS]
    by = query.get("sort_by")
    if by:
        key = _column(data, by)
        if key.kind in ("number", "date"):
            place = lambda i: (key.values[i] is None, (key.values[i] or 0) * (-1 if str(query.get("sort") or "desc").lower() == "desc" else 1))
        else:
            place = lambda i: (key.values[i] is None, str(key.values[i] or "").lower())
        rows = sorted(rows, key=place)
        if key not in columns:
            columns = columns[:MOST_COLUMNS - 1] + [key]
    asked = query.get("limit")
    picked = rows[:max(1, min(MOST_ROWS, int(asked) if str(asked or "").isdigit() and int(asked) > 0 else MOST_ROWS))]
    title = _title(query, "Matching records")
    if len(picked) == 1:
        lines = "\n".join(f"- {dd.words(c.name)}: **{_cell(c, c.values[picked[0]]) or 'empty'}**" for c in columns)
        more = f"\n\n{len(rows):,} records match; this is the first{f' by {dd.words(data.column(by).name) if data.column(by) else by}' if by else ''}." if len(rows) > 1 else ""
        return {"text": f"**{title}**\n\n{lines}{more}\n\n{_basis(data, len(rows), scope)}", "rows": None}
    text = f"**{title}**: {len(rows):,} record(s){f', here are {len(picked):,}' if len(picked) < len(rows) else ''}.\n\n{_basis(data, len(rows), scope)}"
    return {"text": text, "rows": (title, [c.name for c in columns], [[_cell(c, c.values[i]) for c in columns] for i in picked])}


# ---------------------------------------------------------------- what is in the table

def overview(data, most=10) -> str:
    lines = []
    for c in data.columns[:most]:
        if c.kind == "text":
            filled = sum(1 for v in c.values if not dd._blank(v))
            lines.append(f"- **{dd.words(c.name)}**: text, filled in for {filled:,}")
            continue
        values = [v for v in c.values if v is not None]
        missing = f"; {data.count - len(values):,} empty" if len(values) < data.count else ""
        if c.kind == "date":
            said = f"dates from {dd.day_text(min(values))} to {dd.day_text(max(values))}"
        elif c.kind == "number":
            said = (f"total {figure(sum(values), c.unit)}, " if c.additive else "") + f"average {figure(sum(values) / len(values), c.unit)}, from {figure(min(values), c.unit)} to {figure(max(values), c.unit)}"
        elif c.kind == "id":
            said = f"{c.size:,} different"
        else:
            top = c.labels if c.ordered else [v for v, _ in Counter(values).most_common()]
            said = f"{c.size:,} different: {', '.join(top[:6])}{'…' if c.size > 6 else ''}"
        lines.append(f"- **{dd.words(c.name)}**: {said}{missing}")
    if len(data.columns) > most:
        lines.append(f"- and {len(data.columns) - most} more: {', '.join(c.name for c in data.columns[most:most + 15])}")
    return f"**{data.count:,} records** and **{len(data.columns)} columns**:\n\n" + "\n".join(lines)


def suggestions(data) -> list:
    """Three questions this data can answer."""
    numbers = dd.main_numbers(data)
    groups = sorted([c for c in data.kinds("category") if c.size > 1], key=lambda c: abs(c.size - 6))
    dates, out = data.kinds("date"), []
    if numbers:
        out.append(f"What is the {'total' if numbers[0].additive else 'average'} {dd.words(numbers[0].name)}?")
    if groups and numbers:
        out.append(f"{'Total' if numbers[0].additive else 'Average'} {dd.words(numbers[0].name)} by {dd.words(groups[0].name)}")
    if groups:
        out.append(f"Which {dd.words(groups[0].name)} has the most records?")
    if dates:
        out.append(f"How many records per month by {dd.words(dates[0].name)}?")
    return out[:3]
