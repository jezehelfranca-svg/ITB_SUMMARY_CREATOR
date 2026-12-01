"""Merge per-document curated ITB summary JSON files into one styled workbook.

Usage:
    python tools/merge_curated.py --curated-dir ../KDOF/docs/itb_summary/curated \
        --raw-coverage ../KDOF/docs/itb_summary/raw/ITB_raw_clauses_coverage.json \
        --output ../KDOF/docs/itb_summary/ITB_Summary_KDOF_Telecom.xlsx

Writes <output>.xlsx (Sheet1 in the ITB_SUMMARY_EXAMPLE format plus Coverage
and Flags sheets), <output>.csv and <output>.json.
"""
import argparse
import glob
import json
import os
import re
import sys

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from extract_to_excel import generate_excel_table  # noqa: E402

HEADERS = ["ITB File Name", "Clause or\nDrawing No.", "Page#", "Item", "Requirement", "상세 내용"]
WIDTHS = {"A": 34, "B": 36, "C": 8, "D": 30, "E": 80, "F": 48}


def clause_key(clause_no):
    """Sort key for clause numbers such as '5.3.2 (b)', 'Appendix-1', '2.3'."""
    parts = []
    for tok in re.findall(r"\d+|[A-Za-z]+", str(clause_no or "")):
        parts.append((0, int(tok), "") if tok.isdigit() else (1, 0, tok.lower()))
    return parts


def page_int(value):
    m = re.search(r"\d+", str(value or ""))
    return int(m.group(0)) if m else 0


def load_curated(curated_dir):
    records, per_doc = [], {}
    for path in sorted(glob.glob(os.path.join(curated_dir, "*.json"))):
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        doc = os.path.splitext(os.path.basename(path))[0]
        for r in rows:
            missing = [h for h in HEADERS if h not in r]
            if missing:
                raise ValueError(f"{path}: row missing {missing}")
            r["Page#"] = str(r["Page#"])
        per_doc[doc] = rows
        records.extend(rows)
    # Document order, then page, then clause number; stable for curated order.
    records.sort(key=lambda r: (r.get("doc_no", ""), page_int(r.get("page_start", r["Page#"])),
                                clause_key(r.get("clause_no"))))
    return records, per_doc


def dedupe(records):
    seen, out, dropped = set(), [], 0
    for r in records:
        # Fall back to the required columns when the optional metadata is absent,
        # so identical text from different documents/clauses is kept.
        key = (r.get("doc_no") or r["ITB File Name"],
               r.get("clause_no") or r["Clause or\nDrawing No."],
               re.sub(r"\s+", " ", r["Requirement"]).strip())
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        out.append(r)
    return out, dropped


def style_workbook(xlsx, records, per_doc, coverage):
    wb = load_workbook(xlsx)
    ws = wb["Sheet1"]
    ws.title = "ITB Summary"
    for col, w in WIDTHS.items():
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=3):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A1:F{ws.max_row}"

    bold = Font(bold=True)
    fill = PatternFill(fill_type="solid", start_color="D9E1F2", end_color="D9E1F2")

    cov = wb.create_sheet("Coverage")
    cov.append(["Doc No.", "ITB File Name", "Rev", "PDF pages", "Rows", "Added", "Edited",
                "Needs verification", "Pages without rows (reason from raw coverage)"])
    cov_docs = {d.get("doc_no", ""): d for d in (coverage or {}).get("files", []) if isinstance(d, dict)}
    for doc, rows in sorted(per_doc.items()):
        c = cov_docs.get(doc, {})
        covered = set()
        for r in rows:
            a = page_int(r.get("page_start", r["Page#"]))
            b = max(a, page_int(r.get("page_end", a)))
            covered.update(range(a, b + 1))
        reasons = c.get("page_reasons", {})
        gaps = []
        for p in range(1, int(c.get("pages") or 0) + 1):
            if p not in covered:
                why = ", ".join(sorted({x.split(":")[0] for x in reasons.get(str(p), [])})) or "no requirement"
                gaps.append(f"p{p} ({why})")
        cov.append([
            doc,
            rows[0]["ITB File Name"] if rows else "",
            rows[0].get("rev", "") if rows else "",
            c.get("pages", ""),
            len(rows),
            sum(1 for r in rows if r.get("source") == "added"),
            sum(1 for r in rows if r.get("source") == "edited"),
            sum(1 for r in rows if "needs verification" in str(r["상세 내용"]).lower()),
            "; ".join(gaps),
        ])

    flags = wb.create_sheet("Flags")
    flags.append(["Doc No.", "Clause", "Page#", "Item", "Requirement", "Note"])
    for r in records:
        if "needs verification" in str(r["상세 내용"]).lower():
            flags.append([r.get("doc_no", ""), r["Clause or\nDrawing No."], r["Page#"], r["Item"],
                          r["Requirement"], r["상세 내용"]])

    for sheet, widths in ((cov, [26, 60, 6, 10, 8, 8, 8, 12, 80]), (flags, [26, 36, 8, 30, 80, 60])):
        for i, w in enumerate(widths, 1):
            sheet.column_dimensions[chr(64 + i)].width = w
        for cell in sheet[1]:
            cell.font, cell.fill = bold, fill
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.freeze_panes = "A2"
    wb.save(xlsx)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--curated-dir", required=True)
    ap.add_argument("--raw-coverage", default=None)
    ap.add_argument("--output", required=True)
    ap.add_argument("--template", default=os.path.join(ROOT, "ITB_SUMMARY_EXAMPLE.xlsx"))
    args = ap.parse_args()

    records, per_doc = load_curated(args.curated_dir)
    records, dropped = dedupe(records)
    coverage = None
    if args.raw_coverage and os.path.exists(args.raw_coverage):
        with open(args.raw_coverage, encoding="utf-8") as f:
            coverage = json.load(f)

    generate_excel_table(records, args.template, args.output)
    style_workbook(args.output, records, per_doc, coverage)
    with open(os.path.splitext(args.output)[0] + ".json", "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
    flagged = sum(1 for r in records if "needs verification" in str(r["상세 내용"]).lower())
    print(f"Merged {len(records)} rows from {len(per_doc)} documents "
          f"({dropped} duplicates removed, {flagged} flagged Needs verification).")


if __name__ == "__main__":
    main()
