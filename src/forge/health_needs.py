"""The Excel template partners use to describe health needs (T43).

One row per need, in the shape the later matching with the results map will read. The template asks
for organisations and roles, never for people's names or contacts. A filled row is a statement by a
partner with its source: it becomes a need of the catalogue only after somebody has checked it."""

from __future__ import annotations

import io
from pathlib import Path

import yaml

from .screening import ScreeningError

DARK, REQUIRED, WANTED, OPTIONAL = "1F3A5F", "FFF2CC", "E8F0FA", "F2F2F2"
HEAD, FIRST = 3, 4  # title row and first row to fill in; row 1 = legend, row 2 = field keys (hidden)


def load_needs_config(path: str = "config/health_needs.yaml") -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    for key in ("groups", "lists", "fields", "example", "targets"):
        if not cfg.get(key):
            raise ScreeningError(f"{path}: '{key}' is missing")
    keys = [f["key"] for f in cfg["fields"]]
    if len(set(keys)) != len(keys) or set(cfg["example"]) != set(keys):
        raise ScreeningError(f"{path}: every field needs its own key and one example value")
    return cfg


def options(field: dict, cfg: dict) -> dict[str, str]:
    """key -> label shown in the drop-down."""
    name = field.get("list")
    if not name:
        return {}
    return {str(k): (v["label"] if name == "groups" else v) for k, v in (cfg["groups"] if name == "groups" else cfg["lists"][name]).items()}


def build_template(cfg: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as col
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.worksheet.properties import PageSetupProperties

    fields, last = cfg["fields"], FIRST + int(cfg["rows"]) - 1
    at = {f["key"]: col(i) for i, f in enumerate(fields, 2)}  # column A = check
    wb = Workbook()
    read, needs, example, lists = wb.active, wb.create_sheet("Needs"), wb.create_sheet("Example"), wb.create_sheet("Lists")
    read.title = "Read me"
    font, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    white, wrap = Font(name="Arial", size=10, bold=True, color="FFFFFF"), Alignment(wrap_text=True, vertical="top")
    line = Border(*[Side(style="thin", color="D0D7DE")] * 4)
    fill = {"required": PatternFill("solid", fgColor=REQUIRED), "wanted": PatternFill("solid", fgColor=WANTED),
            "optional": PatternFill("solid", fgColor=OPTIONAL)}

    # lists behind the drop-downs
    where: dict[str, str] = {}
    for f in fields:
        opts = options(f, cfg)
        if opts and f["list"] not in where:
            c = len(where) + 1
            lists.cell(1, c, f["title"]).font = bold
            for r, label in enumerate(opts.values(), 2):
                lists.cell(r, c, label).font = font
            lists.column_dimensions[col(c)].width = 60
            where[f["list"]] = f"Lists!${col(c)}$2:${col(c)}${len(opts) + 1}"

    def sheet_head(ws, legend: str) -> None:
        ws.cell(1, 1, legend).font = bold
        ws.cell(1, 1).alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height, ws.row_dimensions[HEAD].height = 22, 76
        ws.row_dimensions[2].hidden = True
        ws.cell(2, 1, f"template v{cfg['version']}")
        for i, f in enumerate(fields, 2):
            ws.cell(2, i, f["key"])
            h = ws.cell(HEAD, i, f["title"] + (" *" if f["level"] == "required" else ""))
            h.font, h.fill, h.alignment, h.border = white, PatternFill("solid", fgColor=DARK), Alignment(wrap_text=True, vertical="center"), line
            ws.column_dimensions[col(i)].width = f["width"]
        h = ws.cell(HEAD, 1, "Check")
        h.font, h.fill, h.alignment = white, PatternFill("solid", fgColor=DARK), Alignment(vertical="center")
        ws.column_dimensions["A"].width = 24
        ws.freeze_panes = f"C{FIRST}"

    sheet_head(needs, "One need per row. Yellow = required. Blue = useful for the match. Grey = optional. Click a cell for help.")
    must = [at[f["key"]] for f in fields if f["level"] == "required"]
    span = f"{col(2)}{{r}}:{col(len(fields) + 1)}{{r}}"
    labels = options(next(f for f in fields if f["key"] == "grade"), cfg)
    for r in range(FIRST, last + 1):
        empty = "+".join(f'(LEN(TRIM({c}{r}))=0)' for c in must)
        need_org = f'AND(OR({at["grade"]}{r}="{labels["confirmed"]}",{at["grade"]}{r}="{labels["specific"]}"),LEN(TRIM({at["organisation"]}{r}))=0)'
        a = needs.cell(r, 1, f'=IF(COUNTA({span.format(r=r)})=0,"",IF({empty}>0,"Missing: "&({empty})&" required",IF({need_org},"Add the organisation","Complete")))')
        a.font, a.alignment, a.border = font, wrap, line
        for i, f in enumerate(fields, 2):
            c = needs.cell(r, i)
            c.font, c.alignment, c.border, c.fill = font, wrap, line, fill[f["level"]]
            if f.get("date"):
                c.number_format = "yyyy-mm-dd"
    needs.conditional_formatting.add(f"A{FIRST}:A{last}", FormulaRule(formula=[f'A{FIRST}="Complete"'], fill=PatternFill("solid", bgColor="C6EFCE")))
    needs.conditional_formatting.add(f"A{FIRST}:A{last}", FormulaRule(formula=[f'LEN(A{FIRST})>0'], fill=PatternFill("solid", bgColor="FFD9B3")))
    for f in fields:
        rng = f"{at[f['key']]}{FIRST}:{at[f['key']]}{last}"
        if f.get("list"):
            dv = DataValidation(type="list", formula1=where[f["list"]], allow_blank=True, showErrorMessage=True,
                                errorTitle="Choose from the list", error="Please pick one of the values in the list.")
        elif f.get("date"):
            dv = DataValidation(type="date", operator="greaterThan", formula1="36526", allow_blank=True, showErrorMessage=True,
                                errorTitle="Date", error="Please write a date, for example 2027-01-12.")
        else:
            dv = DataValidation(allow_blank=True)
        dv.showInputMessage, dv.promptTitle, dv.prompt = True, f["title"][:32], f["help"][:255]
        dv.add(rng)
        needs.add_data_validation(dv)

    sheet_head(example, "An invented need, only to show the format. Do not write here.")
    for i, f in enumerate(fields, 2):
        value = cfg["example"][f["key"]]
        c = example.cell(FIRST, i, options(f, cfg).get(str(value), value))
        c.font, c.alignment, c.border = Font(name="Arial", size=10, italic=True), wrap, line
        if f.get("date"):
            c.number_format = "yyyy-mm-dd"
        c = example.cell(FIRST + 1, i, f["help"])
        c.font, c.alignment = Font(name="Arial", size=9, color="5F6B7A"), wrap
    example.row_dimensions[FIRST].height = example.row_dimensions[FIRST + 1].height = 110
    example.cell(FIRST, 1, "Example").font = bold
    example.cell(FIRST + 1, 1, "How to fill it in").font = bold

    # first sheet: what to do, and the count by group
    t = cfg["targets"]
    read.column_dimensions["A"].width, read.sheet_view.showGridLines = 34, False
    for c, w in zip("BCDEF", (14, 16, 38, 42, 62)):
        read.column_dimensions[c].width = w
    read["A1"], read["A1"].font = "Health needs: template for partners", Font(name="Arial", size=16, bold=True)
    steps = ["1. Go to the sheet 'Needs' and write one need per row. The sheet 'Example' shows a finished row.",
             "2. Describe the problem, not a solution. Use the words of the people who have it.",
             "3. Give a source for every need. A need without a source cannot enter the catalogue.",
             "4. Write organisations and roles only: no names, e-mails or phone numbers of people, no patient data.",
             "5. Column A tells you what is missing. Leave unknown things empty instead of guessing.",
             "Describing a need is not a commitment to host a test or to buy. The catalogue is public."]
    for i, text in enumerate(steps, 3):
        read.cell(i, 1, text).font = font
    r0 = 11
    for i, title in enumerate(("Who has the problem", "Needs written", f"Still to reach {t['per_group']}", "Who can confirm the need", "Who usually decides and pays", "Examples of themes"), 1):
        c = read.cell(r0, i, title)
        c.font, c.fill, c.alignment, c.border = white, PatternFill("solid", fgColor=DARK), Alignment(wrap_text=True, vertical="center"), line
    g = f"Needs!${at['group']}${FIRST}:${at['group']}${last}"
    for i, x in enumerate(cfg["groups"].values(), r0 + 1):
        row = (x["label"], f"=COUNTIF({g},A{i})", f"=MAX(0,{t['per_group']}-B{i})", x["confirm"], x["decide"], x["examples"])
        for j, v in enumerate(row, 1):
            c = read.cell(i, j, v)
            c.font, c.alignment, c.border = font, wrap, line
        read.row_dimensions[i].height = 40
    end = r0 + len(cfg["groups"])
    q = f"Needs!${at['grade']}${FIRST}:${at['grade']}${last}"
    totals = [("All needs", f"=SUM(B{r0 + 1}:B{end})", f"Target: {t['before_first_call']} before the first call, {t['before_second_call']} before the second (all partners together)."),
              ("Complete rows", f'=COUNTIF(Needs!$A${FIRST}:$A${last},"Complete")', "Rows with every required field."),
              ("Confirmed by an organisation", "=" + "+".join(f'COUNTIF({q},"{labels[k]}")' for k in ("confirmed", "specific")), f"Target: at least {t['confirmed_share']:.0%} of the needs.")]
    for i, (a, b, n) in enumerate(totals, end + 2):
        read.cell(i, 1, a).font, read.cell(i, 2, b).font, read.cell(i, 3, n).font = bold, bold, font
    for ws in wb:
        ws.sheet_properties.tabColor = DARK if ws is needs else "BFC7D1"
        ws.page_setup.orientation, ws.page_setup.paperSize = "landscape", 8  # A3
        ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        ws.page_setup.fitToHeight = 0
    wb.calculation.fullCalcOnLoad = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
