"""A dashboard as Power BI's semantic model and report, for "Publish to Power BI" (powerbi_publish.py).

Built from the same data and plan as the PDF (dashboard_module.py), in Microsoft's documented formats: the report in PBIR
(JSON files checked against Microsoft's published schemas) and the data model in TMDL. The records travel inside the
model, compressed, so Power BI loads them without a gateway or credentials; it then calculates every figure itself from
them with the DAX measures written here:
- key figures: cards (count, sum, average, min, max, distinct count, share of records, one total as % of another), "only ..." conditions as filters;
- charts: bar, column, line (dates by day, week, month, quarter or year), stacked column or bar, doughnut, matrix (two
  categories), histogram (ranges of a number);
- the plan's filters: dropdown slicers.
The schema versions are the ones Power BI Desktop itself wrote in mid-2025 (report 1.3.0, page 1.4.0, visual 2.0.0). The
same files opened, refreshed and showed every visual in Power BI Desktop 2.161, as a project (.pbip) folder.
"""
import base64
import csv
import io
import json
import re
import uuid
import zlib
from datetime import timedelta

import dashboard_data as dd

TABLE = "Data"
SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/"
REPORT_SCHEMAS = {"version": "item/report/definition/versionMetadata/1.0.0", "report": "item/report/definition/report/1.3.0",
                  "pages": "item/report/definition/pagesMetadata/1.0.0", "page": "item/report/definition/page/1.4.0",
                  "visual": "item/report/definition/visualContainer/2.0.0", "pbir": "item/report/definitionProperties/2.0.0",
                  "pbip": "pbip/pbipProperties/1.0.0"}
WIDTH, MARGIN, GAP = 1280, 24, 16
CURRENCIES = {"₦", "$", "€", "£"}


def _name(text) -> str:
    """A TMDL object name: quoted unless it is plain letters, digits and underscores."""
    return text if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text) else "'" + text.replace("'", "''") + "'"


def _text(value) -> str:
    """A string in DAX or Power Query M: both double a quote inside it; M writes line breaks as #(lf)."""
    return '"' + str(value).replace('"', '""').replace("\r", "").replace("\n", "#(lf)") + '"'


def _col(name) -> str:
    """A DAX column reference."""
    return f"'{TABLE}'[{name.replace(']', ']]')}]"


def _id() -> str:
    return uuid.uuid4().hex[:20]


def _field(name, measure=False) -> dict:
    return {"Measure" if measure else "Column": {"Expression": {"SourceRef": {"Entity": TABLE}}, "Property": name}}


def _literal(text) -> dict:
    return {"expr": {"Literal": {"Value": "'" + str(text).replace("'", "''") + "'"}}}


def _clean(names) -> list:
    """Column names Power BI accepts, each different (case doesn't count), in the same order."""
    out, used = [], set()
    for raw in names:
        name = re.sub(r"\s+", " ", re.sub(r"[\[\]\x00-\x1f]", " ", str(raw))).strip()[:100] or "Column"
        base, n = name, 2
        while name.lower() in used:
            name, n = f"{base} {n}", n + 1
        used.add(name.lower())
        out.append(name)
    return out


class _Model:
    """The table's columns (with the data), measures, and extra columns for chart axes (date periods, number ranges)."""

    def __init__(self, data):
        self.data = data
        cols = data.columns
        self.names = dict(zip((c.name for c in cols), _clean([c.name for c in cols])))
        self.columns = []             # (name, dataType, values, summarizeBy, sortBy or None, hidden)
        for c in cols:
            if c.kind == "number":
                self.columns.append((self.names[c.name], "double", c.values, "sum" if c.additive else "none", None, False))
            elif c.kind == "date":
                self.columns.append((self.names[c.name], "dateTime", [None if v is None else (dd.EPOCH + timedelta(v)).isoformat() for v in c.values],
                                     "none", None, False))
            else:
                self.columns.append((self.names[c.name], "string", c.values, "none", None, False))
        self.measures = []            # (name, DAX, format)
        self._measure_names = {}
        self._taken = {n.lower() for n, *_ in self.columns}

    def _unique(self, wanted) -> str:
        name, n = _clean([wanted])[0], 2
        base = name
        while name.lower() in self._taken:
            name, n = f"{base} ({n})", n + 1
        self._taken.add(name.lower())
        return name

    def measure(self, spec, label) -> str:
        """The measure for a key figure or chart (one per distinct calculation), by name."""
        key = json.dumps([spec.get("agg"), spec.get("column"), spec.get("of"), spec.get("where")], sort_keys=True)
        if key in self._measure_names:
            return self._measure_names[key]
        agg, column = spec.get("agg") or "count", spec.get("column")
        filters = [f"KEEPFILTERS({_col(self.names[w['column']])} IN {{{', '.join(_text(v) for v in w['values'])}}})"
                   for w in spec.get("where") or []]
        if agg == "share":
            dax = f"DIVIDE(CALCULATE(COUNTROWS('{TABLE}'), {', '.join(filters)}), COUNTROWS('{TABLE}'))"
            fmt = "0.0%"
        elif agg == "ratio":                                # as dashboard_data.kpi_value: only rows that have both numbers
            a, b = _col(self.names[column]), _col(self.names[spec["of"]])
            both = f"FILTER('{TABLE}', NOT ISBLANK({a}) && NOT ISBLANK({b}))"
            dax = f"DIVIDE(SUMX({both}, {a}), SUMX({both}, {b}))"
            dax = f"CALCULATE({dax}, {', '.join(filters)})" if filters else dax
            fmt = "0.0%"
        else:
            base = ("COUNTROWS('{t}')".format(t=TABLE) if agg == "count" else
                    f"{ {'sum': 'SUM', 'avg': 'AVERAGE', 'min': 'MIN', 'max': 'MAX', 'distinct': 'DISTINCTCOUNT'}[agg]}({_col(self.names[column])})")
            dax = f"CALCULATE({base}, {', '.join(filters)})" if filters else base
            unit = spec.get("unit") or ""
            digits = "0.00" if agg == "avg" else "0"
            fmt = (f'"{unit}"#,{digits}' if unit in CURRENCIES else f'#,{digits}"%"' if unit == "%" else f"#,{digits}")
        name = self._unique(label)
        self.measures.append((name, dax, fmt))
        self._measure_names[key] = name
        return name

    def period(self, column, grain) -> str:
        """A column of the date's period, as text that sorts in time order ("2026-03", "2026 Q1"...), for a chart axis."""
        c = self.data.column(column)
        days = [v for v in c.values if v is not None]
        grain = grain if grain in dd.GRAINS else dd.grain_for(min(days), max(days))
        name = f"{self.names[column]} ({grain.capitalize()})"
        if name.lower() in self._taken:
            return name
        def text(v):
            if v is None:
                return None
            d = dd.EPOCH + timedelta(dd.bucket(v, "week") if grain == "week" else v)
            return (d.isoformat() if grain in ("day", "week") else f"{d.year}-{d.month:02d}" if grain == "month" else
                    f"{d.year} Q{(d.month - 1) // 3 + 1}" if grain == "quarter" else str(d.year))
        self._taken.add(name.lower())
        self.columns.append((name, "string", [text(v) for v in c.values], "none", None, False))
        return name

    def ranges(self, column) -> str:
        """Columns with each value's range (about ten equal ranges) and its order, for a histogram."""
        c = self.data.column(column)
        values = [v for v in c.values if v is not None]
        low, high = min(values), max(values)
        step = (high - low) / 10 or 1
        name = self._unique(f"{self.names[column]} (range)")
        order = self._unique(f"{self.names[column]} (range order)")
        def which(v):
            return None if v is None else min(9, int((v - low) / step))
        labels = [None if v is None else f"{dd.show(low + which(v) * step, '')} to {dd.show(low + (which(v) + 1) * step, '')}" for v in c.values]
        self.columns.append((name, "string", labels, "none", order, False))
        self.columns.append((order, "int64", [which(v) for v in c.values], "none", None, True))
        return name

    # ------------------------------------------------------------ TMDL
    def _csv(self) -> str:
        """The records as CSV, raw-deflated and base64: Power Query unpacks it (Binary.Decompress ... Compression.Deflate)."""
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow([n for n, *_ in self.columns])
        values = [col[2] for col in self.columns]
        for i in range(self.data.count):
            writer.writerow(["" if v[i] is None else repr(v[i]) if isinstance(v[i], float) else v[i] for v in values])
        packer = zlib.compressobj(9, zlib.DEFLATED, -15)
        raw = packer.compress(out.getvalue().encode("utf-8")) + packer.flush()
        return base64.b64encode(raw).decode()

    def table_tmdl(self) -> str:
        m_type = {"double": "type number", "int64": "Int64.Type", "dateTime": "type date", "string": "type text"}
        lines = [f"table {_name(TABLE)}", f"\tlineageTag: {uuid.uuid4()}", ""]
        for name, dax, fmt in self.measures:
            lines += [f"\tmeasure {_name(name)} = {dax}", f"\t\tformatString: {fmt}", f"\t\tlineageTag: {uuid.uuid4()}", ""]
        for name, kind, _, summarize, sort_by, hidden in self.columns:
            lines += [f"\tcolumn {_name(name)}", f"\t\tdataType: {kind}"]
            if kind == "dateTime":
                lines.append("\t\tformatString: dd mmm yyyy")
            if hidden:
                lines.append("\t\tisHidden")
            lines += [f"\t\tlineageTag: {uuid.uuid4()}", f"\t\tsummarizeBy: {summarize}", f"\t\tsourceColumn: {name}"]
            if sort_by:
                lines.append(f"\t\tsortByColumn: {_name(sort_by)}")
            lines += ["", "\t\tannotation SummarizationSetBy = Automatic", ""]
        blanks = ", ".join(_text(n) for n, kind, *_ in self.columns if kind != "string")
        types = ", ".join("{" + _text(n) + ", " + m_type[kind] + "}" for n, kind, *_ in self.columns)
        source = [
            "let",
            f'\tSource = Csv.Document(Binary.Decompress(Binary.FromText("{self._csv()}", BinaryEncoding.Base64), Compression.Deflate), '
            f'[Delimiter = ",", Columns = {len(self.columns)}, Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),',
            "\tHeaders = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),",
            f"\tBlanks = Table.ReplaceValue(Headers, \"\", null, Replacer.ReplaceValue, {{{blanks}}})," if blanks else "\tBlanks = Headers,",
            f'\tTyped = Table.TransformColumnTypes(Blanks, {{{types}}}, "en-US")',
            "in",
            "\tTyped"]
        lines += [f"\tpartition {_name(TABLE)} = m", "\t\tmode: import", "\t\tsource ="] + ["\t\t\t\t" + s for s in source]
        lines += ["", "\tannotation PBI_ResultType = Table", ""]
        return "\n".join(lines)


def _position(x, y, w, h, z) -> dict:
    return {"x": x, "y": y, "z": z, "height": h, "width": w, "tabOrder": z}


def _visual(kind, roles, x, y, w, h, z, title=None, sort=None, objects=None) -> dict:
    """roles: {"Category": [(name, is_measure)], ...}."""
    state = {role: {"projections": [{"field": _field(n, m), "queryRef": f"{TABLE}.{n}", "nativeQueryRef": n, **({} if m else {"active": True})}
                                    for n, m in fields]} for role, fields in roles.items() if fields}
    query = {"queryState": state}
    if sort:
        query["sortDefinition"] = {"sort": [{"field": _field(sort[0], sort[1]), "direction": sort[2]}]}
    visual = {"visualType": kind, "query": query, "drillFilterOtherVisuals": True}
    if objects:
        visual["objects"] = objects
    if title:
        visual["visualContainerObjects"] = {"title": [{"properties": {"show": {"expr": {"Literal": {"Value": "true"}}},
                                                                      "text": _literal(title)}}]}
    return {"$schema": SCHEMA + REPORT_SCHEMAS["visual"] + "/schema.json", "name": _id(), "position": _position(x, y, w, h, z),
            "visual": visual}


def _chart(model, spec, x, y, w, h, z):
    kind, dim, series = spec["type"], spec.get("dimension"), spec.get("series")
    if kind == "histogram":
        axis = model.ranges(spec["column"])
        measure = model.measure({"agg": "count", "where": spec.get("where")}, "Number of records" + _only(spec))
        return _visual("clusteredColumnChart", {"Category": [(axis, False)], "Y": [(measure, True)]}, x, y, w, h, z, spec["title"])
    measure = model.measure(spec, spec.get("measure") or spec["title"])
    is_date = model.data.column(dim).kind == "date"
    axis = model.period(dim, spec.get("grain")) if is_date else model.names[dim]
    series_name = model.names[series] if series else None
    by_value = (measure, True, "Descending")
    by_axis = (axis, False, "Ascending")
    if kind == "trend":
        return _visual("lineChart", {"Category": [(axis, False)], "Series": [(series_name, False)] if series else [], "Y": [(measure, True)]},
                       x, y, w, h, z, spec["title"], by_axis)
    if kind == "stacked":
        return _visual("columnChart" if is_date else "barChart",
                       {"Category": [(axis, False)], "Series": [(series_name, False)], "Y": [(measure, True)]},
                       x, y, w, h, z, spec["title"], by_axis if is_date else by_value)
    if kind == "split":
        return _visual("donutChart", {"Category": [(axis, False)], "Y": [(measure, True)]}, x, y, w, h, z, spec["title"], by_value)
    if kind == "heatmap":
        return _visual("pivotTable", {"Rows": [(axis, False)], "Columns": [(series_name, False)], "Values": [(measure, True)]},
                       x, y, w, h, z, spec["title"])
    if kind == "column":
        return _visual("clusteredColumnChart", {"Category": [(axis, False)], "Y": [(measure, True)]}, x, y, w, h, z, spec["title"],
                       by_axis if model.data.column(dim).ordered else by_value)
    return _visual("clusteredBarChart", {"Category": [(axis, False)], "Y": [(measure, True)]}, x, y, w, h, z, spec["title"], by_value)


def _only(spec) -> str:
    where = spec.get("where") or []
    return " (" + "; ".join(f"{w['column']}: {', '.join(w['values'][:3])}" for w in where) + ")" if where else ""


def _dump(obj) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False)


def files(data, plan, title) -> tuple:
    """(folder name, {path: text}): the project's files, under "<name>.SemanticModel/" and "<name>.Report/" (and the .pbip
    that opens them in Power BI Desktop)."""
    model = _Model(data)
    names = plan.get("pages") or ["Overview"]
    charts = plan.get("charts") or []
    if any("span" not in c for c in charts):              # where each chart sits (dashboard_render.arrange)
        import dashboard_render
        dashboard_render.arrange(charts, data, plan.get("layout"))
    kpis, filters = plan.get("kpis") or [], [f for f in plan.get("filters") or [] if data.column(f)][:4]
    layout = []                                           # (page id, its name, its visuals, its height)
    for number, page_name in enumerate(names):            # each page: the key figures and slicers on top, then its charts
        visuals, z, y = [], 1000, MARGIN
        if kpis:
            w = (WIDTH - 2 * MARGIN - GAP * (len(kpis) - 1)) / len(kpis)
            for i, k in enumerate(kpis):
                name = model.measure(k, k["label"])
                visuals.append(_visual("card", {"Values": [(name, True)]}, MARGIN + i * (w + GAP), y, w, 110, z))
                z += 1000
            y += 110 + GAP
        if filters:                                       # dropdown slicers under them
            w = (WIDTH - 2 * MARGIN - GAP * (len(filters) - 1)) / len(filters)
            dropdown = {"data": [{"properties": {"mode": {"expr": {"Literal": {"Value": "'Dropdown'"}}}}}]}
            for i, f in enumerate(filters):
                col = model.names[data.column(f).name]
                visuals.append(_visual("slicer", {"Values": [(col, False)]}, MARGIN + i * (w + GAP), y, w, 64, z,
                                       sort=(col, False, "Ascending"), objects=dropdown))
                z += 1000
            y += 64 + GAP
        h, used, full = 320, 0, WIDTH - 2 * MARGIN + GAP  # rows of charts, each as wide as its share ("span" sixths) of a row
        for spec in [c for c in charts if (c.get("page") or 0) == number]:
            span = spec.get("span") or 3
            if used + span > 6:
                y, used = y + h + GAP, 0
            visuals.append(_chart(model, spec, MARGIN + full * used / 6, y, full * span / 6 - GAP, h, z))
            z += 1000
            used += span
        height = int(y + (h + GAP if used else 0) + MARGIN)
        layout.append((_id(), page_name, visuals, height))
    stem = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _-]+", "", title)).strip()[:60] or "Dashboard"
    rep, sem = f"{stem}.Report", f"{stem}.SemanticModel"
    import dashboard_render                               # the dashboard's colour theme, as a Power BI report theme
    theme = plan.get("theme") if plan.get("theme") in dashboard_render.THEME_COLOURS else "corporate"
    theme_file = f"VIRA_{theme}.json"
    out = {
        f"{stem}.pbip": _dump({"$schema": SCHEMA + REPORT_SCHEMAS["pbip"] + "/schema.json", "version": "1.0",
                               "artifacts": [{"report": {"path": rep}}], "settings": {"enableAutoRecovery": True}}),
        f"{rep}/definition.pbir": _dump({"$schema": SCHEMA + REPORT_SCHEMAS["pbir"] + "/schema.json", "version": "4.0",
                                         "datasetReference": {"byPath": {"path": f"../{sem}"}}}),
        f"{rep}/definition/version.json": _dump({"$schema": SCHEMA + REPORT_SCHEMAS["version"] + "/schema.json", "version": "2.0.0"}),
        f"{rep}/definition/report.json": _dump({
            "$schema": SCHEMA + REPORT_SCHEMAS["report"] + "/schema.json",
            "themeCollection": {"baseTheme": {"name": "CY24SU10", "reportVersionAtImport": "5.61", "type": "SharedResources"},
                                "customTheme": {"name": theme_file, "reportVersionAtImport": "5.61", "type": "RegisteredResources"}},
            "layoutOptimization": "None",
            "resourcePackages": [{"name": "RegisteredResources", "type": "RegisteredResources",
                                  "items": [{"name": theme_file, "path": theme_file, "type": "CustomTheme"}]}],
            "settings": {"useStylableVisualContainerHeader": True, "exportDataMode": "AllowSummarizedAndUnderlying",
                         "defaultDrillFilterOtherVisuals": True, "allowChangeFilterTypes": True, "useEnhancedTooltips": True}}),
        f"{rep}/definition/pages/pages.json": _dump({"$schema": SCHEMA + REPORT_SCHEMAS["pages"] + "/schema.json",
                                                      "pageOrder": [page for page, *_ in layout], "activePageName": layout[0][0]}),
        f"{sem}/definition.pbism": _dump({"version": "4.1", "settings": {}}),
        f"{sem}/definition/database.tmdl": "database\n\tcompatibilityLevel: 1601\n",
        f"{sem}/definition/model.tmdl": ("model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n\tsourceQueryCulture: en-US\n"
                                         "\tdataAccessOptions\n\t\tlegacyRedirects\n\t\treturnErrorValuesAsNull\n\n"
                                         f"annotation PBI_QueryOrder = [\"{TABLE}\"]\n\nref table {_name(TABLE)}\n"),
    }
    out[f"{rep}/StaticResources/RegisteredResources/{theme_file}"] = _dump({"name": f"VIRA {theme.capitalize()}",
                                                                            "dataColors": dashboard_render.theme_colours(theme)[0]})
    for page, page_name, visuals, height in layout:
        shown = (title[:100] or "Dashboard") if len(layout) == 1 else page_name[:100]
        out[f"{rep}/definition/pages/{page}/page.json"] = _dump({"$schema": SCHEMA + REPORT_SCHEMAS["page"] + "/schema.json", "name": page,
                                                                  "displayName": shown, "displayOption": "FitToWidth",
                                                                  "height": max(720, height), "width": WIDTH})
        for v in visuals:
            out[f"{rep}/definition/pages/{page}/visuals/{v['name']}/visual.json"] = _dump(v)
    out[f"{sem}/definition/tables/{TABLE}.tmdl"] = model.table_tmdl()   # last: the charts above add their columns and measures
    return stem, out
