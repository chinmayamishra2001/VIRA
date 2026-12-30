"""Real Excel pivot tables and slicers (click-to-filter buttons) for a workbook made with xlsxwriter, which can't make them.

add_pivots(data, ...) takes the finished .xlsx and adds the pivot parts to it. All pivots read one data sheet and share the
same slicers. The numbers are written into the cells as well, so the tables show in Protected View and in previews; Excel
works them out again when the file is opened for editing.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from xml.sax.saxutils import escape

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
X14 = 'xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main"'
MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL07 = "http://schemas.microsoft.com/office/2007/relationships"
CT = "application/vnd.openxmlformats-officedocument.spreadsheetml"
HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
STYLE, BUTTONS = "VIRA pivot", "VIRA slicer"
EMU = 9525                                        # one pixel


def clean(value):
    """Text a cell and the pivot can both hold: no control characters."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", value) if isinstance(value, str) else value


def _q(value) -> str:
    return escape(str(value), {'"': "&quot;", "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"})


def col(n: int) -> str:
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class Field:
    """One column of the data sheet: its distinct values. Excel treats "Lagos" and "LAGOS" as the same item."""

    def __init__(self, name: str, values: list):
        self.name, self.items, self.index, seen, spelled = name, [], [], {}, Counter()
        for v in values:
            v = None if v in (None, "") else v
            key = v.casefold() if isinstance(v, str) else v
            if key not in seen:
                seen[key] = len(self.items)
                self.items.append(v)
            self.index.append(seen[key])
            spelled[(seen[key], v)] += 1
        for (i, v), _ in sorted(spelled.items(), key=lambda e: (e[1], str(e[0][1]).isupper())):     # shown the way it is written most often
            self.items[i] = v

    def cache_xml(self) -> str:
        nums = [v for v in self.items if isinstance(v, (int, float))]
        texts = [v for v in self.items if isinstance(v, str)]
        blank = None in self.items
        at = ""
        if nums and not texts and not blank:
            at += ' containsSemiMixedTypes="0"'
        if nums and not texts:
            at += ' containsString="0"'
        if blank:
            at += ' containsBlank="1"'
        if nums and texts:
            at += ' containsMixedTypes="1"'
        if nums:
            whole = all(float(v).is_integer() for v in nums)
            at += f' containsNumber="1"{" containsInteger=" + chr(34) + "1" + chr(34) if whole else ""} minValue="{min(nums)!r}" maxValue="{max(nums)!r}"'
        if any(len(v) > 255 for v in texts):
            at += ' longText="1"'
        body = "".join("<m/>" if v is None else f'<s v="{_q(v)}"/>' if isinstance(v, str) else f'<n v="{v!r}"/>' for v in self.items)
        return f'<cacheField name="{_q(self.name)}" numFmtId="0"><sharedItems{at} count="{len(self.items)}">{body}</sharedItems></cacheField>'


def _order(field: Field, fixed: list = None) -> list:
    """The field's items in the order shown: a fixed order, or the most rows first."""
    n = Counter(field.index)
    if fixed:
        rank = {v: i for i, v in enumerate(fixed)}
        return sorted(range(len(field.items)), key=lambda i: rank.get(field.items[i], 99))
    return sorted(range(len(field.items)), key=lambda i: (-n[i], str(field.items[i]).casefold()))


def grid(rows: list, headers: list, row_field: str, col_field: str, col_order: list) -> tuple:
    """What a collapsed pivot shows: (column names, [(name, counts per column, total)], totals)."""
    rf = Field(row_field, [r[headers.index(row_field)] for r in rows])
    cf = Field(col_field, [r[headers.index(col_field)] for r in rows])
    cols, n = _order(cf, col_order), Counter(zip(rf.index, cf.index))
    lines = [(rf.items[i], [n[(i, c)] for c in cols], sum(n[(i, c)] for c in cols)) for i in _order(rf)]
    return [cf.items[c] for c in cols], lines, [sum(l[1][k] for l in lines) for k in range(len(cols))] + [len(rows)]


def _pivot_xml(p: dict, fields: list, headers: list, col_field: str, col_order: list, slicers: list, right: int) -> str:
    r1, r2 = headers.index(p["rows"][0]), headers.index(p["rows"][1])
    c, count = headers.index(col_field), headers.index(p["count"])
    sort = ('<autoSortScope><pivotArea dataOnly="0" outline="0" fieldPosition="0"><references count="1"><reference field="4294967294" '
            'count="1" selected="0"><x v="0"/></reference></references></pivotArea></autoSortScope>')
    out = []
    for i, f in enumerate(fields):
        data = ' dataField="1"' if i == count else ""
        if i in (r1, r2):
            hidden = ' sd="0"' if i == r1 else ""             # closed until its + is clicked
            items = "".join(f'<item{hidden} x="{x}"/>' for x in _order(f))
            out.append(f'<pivotField axis="axisRow"{data} showAll="0" sortType="descending"><items count="{len(f.items) + 1}">{items}'
                       f'<item t="default"/></items>{sort}</pivotField>')
        elif i == c:
            items = "".join(f'<item x="{x}"/>' for x in _order(f, col_order))
            out.append(f'<pivotField axis="axisCol"{data} showAll="0"><items count="{len(f.items) + 1}">{items}<item t="default"/></items></pivotField>')
        elif f.name in slicers:
            items = "".join(f'<item x="{x}"/>' for x in _order(f))
            out.append(f'<pivotField{data} showAll="0"><items count="{len(f.items) + 1}">{items}<item t="default"/></items></pivotField>')
        else:
            out.append(f'<pivotField{data} showAll="0"/>')
    n, k = len(fields[r1].items), len(fields[c].items)

    def lines(tag, count):
        return (f'<{tag} count="{count + 1}">' + "".join("<i><x/></i>" if i == 0 else f'<i><x v="{i}"/></i>' for i in range(count))
                + f'<i t="grand"><x/></i></{tag}>')
    top, left = p["at"]
    ref = f"{col(left)}{top + 1}:{col(left + k + 1)}{top + n + 3}"
    return (f'{HEAD}<pivotTableDefinition {NS} name="{_q(p["name"])}" cacheId="1" applyNumberFormats="0" applyBorderFormats="0" applyFontFormats="0" '
            f'applyPatternFormats="0" applyAlignmentFormats="0" applyWidthHeightFormats="1" dataCaption="Values" updatedVersion="6" minRefreshableVersion="3" '
            f'itemPrintTitles="1" createdVersion="6" indent="0" outline="1" outlineData="1" multipleFieldFilters="0" '
            f'rowHeaderCaption="{_q(p["caption"])}" colHeaderCaption="{_q(col_field)}">'
            f'<location ref="{ref}" firstHeaderRow="1" firstDataRow="2" firstDataCol="1"/>'
            f'<pivotFields count="{len(fields)}">{"".join(out)}</pivotFields>'
            f'<rowFields count="2"><field x="{r1}"/><field x="{r2}"/></rowFields>{lines("rowItems", n)}'
            f'<colFields count="1"><field x="{c}"/></colFields>{lines("colItems", k)}'
            f'<dataFields count="1"><dataField name="{_q(p["value"])}" fld="{count}" subtotal="count" baseField="0" baseItem="0"/></dataFields>'
            f'<formats count="2"><format dxfId="{right}"><pivotArea dataOnly="0" labelOnly="1" fieldPosition="0"><references count="1"><reference field="{c}" count="0"/>'
            f'</references></pivotArea></format><format dxfId="{right}"><pivotArea dataOnly="0" labelOnly="1" grandCol="1" outline="0" fieldPosition="0"/></format></formats>'
            f'<pivotTableStyleInfo name="{STYLE}" showRowHeaders="1" showColHeaders="1" showRowStripes="0" showColStripes="0" showLastColumn="1"/>'
            f'</pivotTableDefinition>')


def _styles(xml: str, dark: str, soft: str) -> str:
    """The pivot look in the report's colours, instead of Excel's light blue."""
    font = lambda colour: f'<font><b/><color rgb="FF{colour}"/></font>'
    fill = lambda colour: f'<fill><patternFill patternType="solid"><fgColor rgb="FF{colour}"/><bgColor rgb="FF{colour}"/></patternFill></fill>'
    line = '<border><bottom style="thin"><color rgb="FFE4E7EC"/></bottom><horizontal style="thin"><color rgb="FFE4E7EC"/></horizontal></border>'
    box = lambda colour: "<border>" + "".join(f'<{e} style="thin"><color rgb="FF{colour}"/></{e}>' for e in ("left", "right", "top", "bottom")) + "</border>"
    ours = [f"<dxf>{line}</dxf>", f"<dxf>{font('FFFFFF')}{fill(dark)}</dxf>", f"<dxf>{font(dark)}{fill(soft)}</dxf>",
            f"<dxf>{box('D0D5DD')}</dxf>", f"<dxf>{font(dark)}</dxf>", '<dxf><alignment horizontal="right"/></dxf>']
    found = re.search(r'<dxfs count="(\d+)"(?:/>|>(.*?)</dxfs>)', xml, re.S)
    n = int(found[1])
    xml = xml.replace(found[0], f'<dxfs count="{n + len(ours)}">{found[2] or ""}{"".join(ours)}</dxfs>')
    style = (f'<tableStyles count="2" defaultTableStyle="TableStyleMedium9" defaultPivotStyle="PivotStyleLight16"><tableStyle name="{STYLE}" table="0" count="3">'
             f'<tableStyleElement type="wholeTable" dxfId="{n}"/><tableStyleElement type="headerRow" dxfId="{n + 1}"/>'
             f'<tableStyleElement type="totalRow" dxfId="{n + 2}"/></tableStyle><tableStyle name="{BUTTONS}" pivot="0" table="0" count="6">'
             f'<tableStyleElement type="wholeTable" dxfId="{n + 3}"/><tableStyleElement type="headerRow" dxfId="{n + 4}"/></tableStyle></tableStyles>')
    xml = re.sub(r"<tableStyles\b[^>]*/>", lambda m: style, xml)
    plain = lambda colour: f'<font><color rgb="FF{colour}"/></font>'
    looks = [("unselectedItemWithData", plain("475467") + fill("FFFFFF") + box("D0D5DD")), ("selectedItemWithData", plain(dark) + fill(soft) + box("C7C7EA")),
             ("unselectedItemWithNoData", plain("98A2B3") + fill("FFFFFF") + box("EAECF0")), ("selectedItemWithNoData", plain("98A2B3") + fill("F9FAFB") + box("EAECF0"))]
    ext = (f'<extLst><ext uri="{{46F421CA-312F-682f-3DD2-61675219B42D}}" {X14}><x14:dxfs count="{len(looks)}">' + "".join(f"<dxf>{x}</dxf>" for _, x in looks)
           + f'</x14:dxfs></ext><ext uri="{{EB79DEF2-80B8-43e5-95BD-54CBDDF9020C}}" {X14}><x14:slicerStyles defaultSlicerStyle="SlicerStyleLight1">'
           f'<x14:slicerStyle name="{BUTTONS}"><x14:slicerStyleElements>' + "".join(f'<x14:slicerStyleElement type="{t}" dxfId="{i}"/>' for i, (t, _) in enumerate(looks))
           + "</x14:slicerStyleElements></x14:slicerStyle></x14:slicerStyles></ext></extLst>")
    return xml.replace("</styleSheet>", ext + "</styleSheet>")


def add_pivots(data: bytes, *, sheet: int, source: int, source_name: str, headers: list, rows: list, pivots: list, col_field: str,
               col_order: list, slicers: list, dark: str = "3E3EA8", soft: str = "ECECF8") -> bytes:
    """Puts `pivots` on sheet number `sheet`, reading sheet number `source` (both counted from 1).

    pivots: {"name", "caption", "rows": [outer field, inner field], "count": field to count, "value": its label, "at": (row, column)}.
    slicers: {"field", "box": (x, y, width, height) in pixels, "columns", "rows" shown}. `sheet` must not have pictures or links."""
    parts = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            parts[name] = z.read(name)
    text = lambda name: parts[name].decode("utf-8")
    fields = [Field(h, [r[i] for r in rows]) for i, h in enumerate(headers)]
    used = [s["field"] for s in slicers]
    new, types = {}, []
    styles = _styles(text("xl/styles.xml"), dark, soft)
    right = int(re.search(r'<dxfs count="(\d+)"', styles)[1]) - 1          # the last style _styles adds: headings above their numbers

    def put(path, xml, kind):
        new[path] = xml
        types.append(f'<Override PartName="/{path}" ContentType="{kind}"/>')

    def rels(path, items):
        new[path] = (f'{HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                     + "".join(f'<Relationship Id="{i}" Type="{t}" Target="{g}"/>' for i, t, g in items) + "</Relationships>")

    # the data, once, for every pivot
    put("xl/pivotCache/pivotCacheDefinition1.xml",
        f'{HEAD}<pivotCacheDefinition {NS} {R} r:id="rId1" refreshOnLoad="1" refreshedBy="VIRA" refreshedDate="45000" createdVersion="6" refreshedVersion="6" '
        f'minRefreshableVersion="3" recordCount="{len(rows)}"><cacheSource type="worksheet"><worksheetSource ref="A1:{col(len(headers) - 1)}{len(rows) + 1}" '
        f'sheet="{_q(source_name)}"/></cacheSource><cacheFields count="{len(fields)}">{"".join(f.cache_xml() for f in fields)}</cacheFields>'
        f'<extLst><ext uri="{{725AE2AE-9491-48be-B2B4-4EB974FC3084}}" {X14}><x14:pivotCacheDefinition pivotCacheId="1"/></ext></extLst></pivotCacheDefinition>',
        f"{CT}.pivotCacheDefinition+xml")
    rels("xl/pivotCache/_rels/pivotCacheDefinition1.xml.rels", [("rId1", f"{REL}/pivotCacheRecords", "pivotCacheRecords1.xml")])
    put("xl/pivotCache/pivotCacheRecords1.xml",
        f'{HEAD}<pivotCacheRecords {NS} {R} count="{len(rows)}">'
        + "".join("<r>" + "".join(f'<x v="{f.index[i]}"/>' for f in fields) + "</r>" for i in range(len(rows))) + "</pivotCacheRecords>",
        f"{CT}.pivotCacheRecords+xml")
    sheet_rels = []
    for i, p in enumerate(pivots, start=1):
        put(f"xl/pivotTables/pivotTable{i}.xml", _pivot_xml(p, fields, headers, col_field, col_order, used, right), f"{CT}.pivotTable+xml")
        rels(f"xl/pivotTables/_rels/pivotTable{i}.xml.rels", [("rId1", f"{REL}/pivotCacheDefinition", "../pivotCache/pivotCacheDefinition1.xml")])
        sheet_rels.append((f"rIdP{i}", f"{REL}/pivotTable", f"../pivotTables/pivotTable{i}.xml"))

    # the slicers: one per field, each filtering every pivot
    book_rels = [("rIdPC", f"{REL}/pivotCacheDefinition", "pivotCache/pivotCacheDefinition1.xml")]
    caches, shown, shapes = [], [], []
    for i, s in enumerate(slicers, start=1):
        f = fields[headers.index(s["field"])]
        name, order = "Slicer_" + re.sub(r"\W", "_", s["field"]), _order(f, col_order if s["field"] == col_field else None)
        put(f"xl/slicerCaches/slicerCache{i}.xml",
            f'{HEAD}<slicerCacheDefinition xmlns="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main" name="{name}" sourceName="{_q(s["field"])}"><pivotTables>'
            + "".join(f'<pivotTable tabId="{sheet}" name="{_q(p["name"])}"/>' for p in pivots)
            + f'</pivotTables><data><tabular pivotCacheId="1"><items count="{len(order)}">' + "".join(f'<i x="{x}" s="1"/>' for x in order)
            + "</items></tabular></data></slicerCacheDefinition>", "application/vnd.ms-excel.slicerCache+xml")
        book_rels.append((f"rIdSC{i}", f"{REL07}/slicerCache", f"slicerCaches/slicerCache{i}.xml"))
        caches.append(f'<x14:slicerCache r:id="rIdSC{i}"/>')
        shown.append(f'<slicer name="{_q(s["field"])}" cache="{name}" caption="{_q(s["field"])}" columnCount="{s.get("columns", 1)}" '
                     f'style="{BUTTONS}" rowHeight="241300"/>')
        x, y, w, h = (v * EMU for v in s["box"])
        shapes.append(
            f'<xdr:absoluteAnchor><xdr:pos x="{x}" y="{y}"/><xdr:ext cx="{w}" cy="{h}"/><mc:AlternateContent {MC}>'
            f'<mc:Choice xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" Requires="a14"><xdr:graphicFrame macro=""><xdr:nvGraphicFramePr>'
            f'<xdr:cNvPr id="{i + 1}" name="{_q(s["field"])}"/><xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/></xdr:xfrm>'
            f'<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/drawing/2010/slicer"><sle:slicer xmlns:sle="http://schemas.microsoft.com/office/drawing/2010/slicer" '
            f'name="{_q(s["field"])}"/></a:graphicData></a:graphic></xdr:graphicFrame></mc:Choice><mc:Fallback><xdr:sp macro="" textlink=""><xdr:nvSpPr>'
            f'<xdr:cNvPr id="0" name=""/><xdr:cNvSpPr/></xdr:nvSpPr><xdr:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:sp></mc:Fallback></mc:AlternateContent><xdr:clientData/></xdr:absoluteAnchor>')
    xml = text(f"xl/worksheets/sheet{sheet}.xml")
    if slicers:
        put("xl/slicers/slicer1.xml", f'{HEAD}<slicers xmlns="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main">{"".join(shown)}</slicers>',
            "application/vnd.ms-excel.slicer+xml")
        put("xl/drawings/drawing90.xml", f'{HEAD}<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
            f'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">{"".join(shapes)}</xdr:wsDr>', "application/vnd.openxmlformats-officedocument.drawing+xml")
        sheet_rels += [("rIdD", f"{REL}/drawing", "../drawings/drawing90.xml"), ("rIdS", f"{REL07}/slicer", "../slicers/slicer1.xml")]
        xml = xml.replace("</worksheet>", f'<drawing r:id="rIdD"/><extLst><ext uri="{{A8765BA9-456A-4dab-B4F3-ACF838C121DE}}" {X14}><x14:slicerList>'
                                          f'<x14:slicer r:id="rIdS"/></x14:slicerList></ext></extLst></worksheet>')
    rels(f"xl/worksheets/_rels/sheet{sheet}.xml.rels", sheet_rels)
    new[f"xl/worksheets/sheet{sheet}.xml"] = xml
    book = text("xl/workbook.xml")
    names = "".join(f'<definedName name="Slicer_{re.sub(chr(92) + "W", "_", s["field"])}">#N/A</definedName>' for s in slicers)
    if names:                                     # Excel keeps a name for each slicer
        book = (book.replace("</definedNames>", names + "</definedNames>") if "</definedNames>" in book
                else book.replace("<calcPr", f"<definedNames>{names}</definedNames><calcPr"))
    ext = (f'<extLst><ext uri="{{BBE1A952-AA13-448e-AADC-164F8A28A991}}" {X14}><x14:slicerCaches>{"".join(caches)}</x14:slicerCaches></ext></extLst>' if caches else "")
    new["xl/workbook.xml"] = book.replace("</workbook>", f'<pivotCaches><pivotCache cacheId="1" r:id="rIdPC"/></pivotCaches>{ext}</workbook>')
    new["xl/_rels/workbook.xml.rels"] = text("xl/_rels/workbook.xml.rels").replace(
        "</Relationships>", "".join(f'<Relationship Id="{i}" Type="{t}" Target="{g}"/>' for i, t, g in book_rels) + "</Relationships>")
    new["xl/styles.xml"] = styles
    new["[Content_Types].xml"] = text("[Content_Types].xml").replace("</Types>", "".join(types) + "</Types>")
    parts.update({k: v.encode("utf-8") for k, v in new.items()})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in parts.items():
            z.writestr(name, content)
    return out.getvalue()
