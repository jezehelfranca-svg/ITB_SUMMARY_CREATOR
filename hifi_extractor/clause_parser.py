"""Clause-structured extraction for engineering specifications.

Pipeline per PDF:
  1. read page text (PyMuPDF), strip the repeated title-block header / ``Page n/N``
  2. detect protected (AIP) envelopes
  3. walk the body lines, recognising numbered headings (``5.3.2`` + heading text)
  4. build clauses (heading + body, merged across page breaks)
  5. drop front matter / TOC / overview / definitions, keep clauses with requirement cues

Everything project specific lives in a profile dict (see profiles/kdof.json).
This module deliberately imports nothing heavy (no cv2 / sklearn).
"""
import os
import re
from collections import OrderedDict

NUM_ONLY = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,5})\.?$")
NUM_INLINE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){1,5})\.?\s+([A-Za-z].{2,120})$")
NUM_INLINE_TOP = re.compile(r"^(\d{1,2})\.\s+([A-Z][A-Z0-9 &/,\-()'’:]{3,100})$")
TBL = "\u2063"  # marks a reconstructed table row line
APPENDIX = re.compile(r"^(APPENDIX|ANNEXURE|ANNEX|ATTACHMENT)\s*[-–:]?\s*([A-Z]?\d{0,2}[A-Z]?)\b\s*[-–:]?\s*(.*)$")
DOT_LEADER = re.compile(r"\.{4,}\s*\d*\s*$")
BULLET_START = re.compile(r"^(•|▪|●|-\s|–\s|\(?[a-z]\)\s|\(?[ivx]+\)\s|\d+\)\s)")


# --------------------------------------------------------------------------
# header strip
# --------------------------------------------------------------------------
def compile_profile(profile):
    """Pre-compile regexes of a profile (idempotent)."""
    if "_compiled" in profile:
        return profile["_compiled"]
    c = {
        "header_lines": [re.compile(p, re.I) for p in profile.get("header_line_patterns", [])],
        "header_start": [re.compile(p, re.I) for p in profile.get("header_start_patterns", [])],
        "page_marker": re.compile(profile.get("page_marker_regex", r"^Page\s+(\d+)\s*/\s*(\d+)$")),
        "skip": [re.compile(p, re.I) for p in profile.get("skip_headings", [])],
        "skip_tree": [re.compile(p, re.I) for p in profile.get("skip_subtree_headings", [])],
        "ref": [re.compile(p, re.I) for p in profile.get("reference_headings", [])],
        "cue": re.compile(profile["cue_regex"], re.I) if profile.get("cue_regex") else None,
        "doc_no": re.compile(profile.get("doc_no_regex", r"(.+?)_([A-Z0-9]+)_")) ,
    }
    profile["_compiled"] = c
    return c


def _clean(line):
    return re.sub(r"\s+", " ", line.replace(" ", " ")).strip()


def strip_header(text, profile):
    """Return (body_lines, printed_page, printed_total).

    The title block sits at the top of every page and ends with ``Page n/N``.
    Anything from the start of the page through that marker is dropped when the
    block starts with a header line; remaining stray header lines are removed
    one by one.
    """
    c = compile_profile(profile)
    lines = [_clean(l) for l in text.splitlines()]
    printed = total = None
    start = None
    marker_idx = None
    for i, l in enumerate(lines[:60]):
        m = c["page_marker"].match(l)
        if m:
            marker_idx = i
            printed, total = int(m.group(1)), int(m.group(2))
            break
    if marker_idx is not None:
        first = next((i for i, l in enumerate(lines[: marker_idx + 1]) if l), None)
        if first is not None and any(p.match(lines[j]) for p in c["header_start"]
                                     for j in range(first, marker_idx + 1)):
            start = marker_idx + 1
    body = lines[start:] if start is not None else lines
    out = []
    for l in body:
        if not l:
            continue
        if any(p.match(l) for p in c["header_lines"]):
            m = c["page_marker"].match(l)
            if m and printed is None:
                printed, total = int(m.group(1)), int(m.group(2))
            continue
        out.append(l)
    return out, printed, total


def _table_rows(table):
    rows = []
    for row in table.extract():
        cells = [_clean(c or "") for c in row]
        if any(cells):
            rows.append(" | ".join(cells))
    return rows


def page_body(page, profile):
    """(body_lines, printed_page, total) for a PyMuPDF page, with tables rebuilt as ``a | b`` rows."""
    body, printed, total = strip_header(page.get_text(), profile)
    try:
        tables = page.find_tables().tables
    except Exception:
        tables = []
    for t in tables:
        if t.row_count < 2 or t.col_count < 2:
            continue
        region = [_clean(l) for l in page.get_text("text", clip=t.bbox).splitlines()]
        region = [l for l in region if l]
        rows = _table_rows(t)
        if not region or not rows:
            continue
        if len("".join(rows).replace(" ", "").replace("|", "")) < 0.9 * len("".join(region).replace(" ", "")):
            continue  # table extraction lost text; keep the plain lines
        n = len(region)
        for i in range(len(body) - n + 1):
            if body[i:i + n] == region:
                body[i:i + n] = [TBL + r for r in rows]
                break
    return body, printed, total


def is_protected(text, profile):
    markers = profile.get("protected_markers", ["Azure Information Protection"])
    low = text.lower()
    return any(m.lower() in low for m in markers)


# --------------------------------------------------------------------------
# heading detection
# --------------------------------------------------------------------------
def _upper_ratio(s):
    letters = [ch for ch in s if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for ch in letters if ch.isupper()) / len(letters)


def _path(num):
    return [int(x) for x in num.split(".")]


def _valid_next(path, cur):
    """Is *path* a plausible next heading given the current heading path *cur*?"""
    d = len(path)
    if d == 1:
        return (not cur and path[0] in (1, 2)) or (cur and cur[0] < path[0] <= cur[0] + 4)
    if len(cur) < d - 1:
        return False
    if cur[: d - 1] != path[: d - 1]:
        return False
    if len(cur) >= d:
        return cur[d - 1] < path[-1] <= cur[d - 1] + 5
    return path[-1] in (1, 2)  # first child


def _heading_text_ok(text, depth):
    if not text or len(text) > 120 or not re.match(r"[A-Za-z]", text):
        return False
    if " " not in text and re.search(r"\d", text):
        return False  # document numbers / table cell values, not headings
    if depth == 1 and _upper_ratio(text) < 0.7:
        return False
    if depth >= 2 and text.endswith((".", ",", ";")) and len(text) > 60:
        return False
    return True


def parse_headings(stream, cur_start=None):
    """Yield events from a stream of (page, line).

    Events: ("heading", page, num_str, path, text) | ("body", page, line)
    """
    events = []
    cur = list(cur_start or [])
    i = 0
    n = len(stream)
    while i < n:
        page, line = stream[i]
        m = NUM_ONLY.match(line)
        if m and i + 1 < n:
            num = m.group(1)
            path = _path(num)
            nxt = stream[i + 1][1]
            if _valid_next(path, cur) and not NUM_ONLY.match(nxt) and _heading_text_ok(nxt, len(path)):
                events.append(("heading", page, num, path, nxt))
                cur = path
                i += 2
                continue
        m = APPENDIX.match(line)
        if m and m.group(2):
            label = f"{m.group(1).title()}-{m.group(2)}"
            title = m.group(3).strip()
            skip = 1
            if not title and i + 1 < n and len(stream[i + 1][1]) < 100 \
                    and not stream[i + 1][1].startswith(TBL) and not NUM_ONLY.match(stream[i + 1][1]):
                title = stream[i + 1][1]
                skip = 2
            events.append(("heading", page, label, [0], title or label))
            i += skip
            continue
        m = NUM_INLINE.match(line) or NUM_INLINE_TOP.match(line)
        if m:
            num, text = m.group(1), m.group(2)
            path = _path(num)
            if _valid_next(path, cur) and _heading_text_ok(text, len(path)):
                events.append(("heading", page, num, path, text))
                cur = path
                i += 1
                continue
        events.append(("body", page, line))
        i += 1
    return events


# --------------------------------------------------------------------------
# text assembly
# --------------------------------------------------------------------------
def join_units(items):
    """items: list of (page, line). Returns units [{"text","p0","p1"}].

    Wrapped lines are merged; bullets, list items, table rows and paragraph
    breaks (previous line ends a sentence and is clearly shorter than the
    column width) start a new unit.
    """
    widths = [len(l) for _p, l in items if not l.startswith(TBL)]
    maxlen = max([w for w in widths] + [40])
    units = []
    pending_bullet = False
    last_row = False

    def new(text, page):
        units.append({"text": text, "p0": page, "p1": page})

    for page, l in items:
        if l.startswith(TBL):
            new(l[len(TBL):], page)
            pending_bullet = False
            last_row = True
            continue
        if l in ("•", "▪", "●", "-", "–"):
            pending_bullet = True
            continue
        if pending_bullet:
            l = "• " + l
            pending_bullet = False
        if not units or last_row or BULLET_START.match(l):
            new(l, page)
        else:
            prev = units[-1]["text"]
            lastline_len = units[-1].get("last", len(prev))
            para_break = (prev.endswith((".", ":", ";")) and lastline_len < 0.75 * maxlen
                          and l[:1].isupper())
            if para_break:
                new(l, page)
            elif re.search(r"[A-Za-z]-$", prev) and l[:1].isalpha():
                units[-1]["text"] = prev + l
                units[-1]["p1"] = page
            else:
                units[-1]["text"] = prev + " " + l
                units[-1]["p1"] = page
        units[-1]["last"] = len(l)
        last_row = False
    return units


def join_lines(lines):
    """Text of a clause body (plain lines, no page info)."""
    return "\n".join(u["text"] for u in join_units([(0, l) for l in lines]))


def split_units(units, max_chars):
    """Group units into parts of at most max_chars (a single unit is never cut)."""
    if not max_chars:
        return [units]
    parts, cur, size = [], [], 0
    for u in units:
        if cur and size + len(u["text"]) + 1 > max_chars:
            parts.append(cur)
            cur, size = [], 0
        cur.append(u)
        size += len(u["text"]) + 1
    if cur:
        parts.append(cur)
    return parts


# --------------------------------------------------------------------------
# document level
# --------------------------------------------------------------------------
def parse_filename(filename, profile):
    """Return (doc_no, rev, system_code) from a spec filename."""
    c = compile_profile(profile)
    m = c["doc_no"].search(filename)
    if not m:
        return os.path.splitext(filename)[0], "", ""
    groups = m.groups()
    if len(groups) >= 3:
        return groups[0], groups[2], groups[1]
    return groups[0], groups[1], ""


def item_system(doc_no, profile):
    code = doc_no.rsplit("-", 1)[-1]
    return profile.get("item_prefix_map", {}).get(code, code)


def _is_toc_page(lines):
    leaders = sum(1 for l in lines if DOT_LEADER.search(l))
    head = any(re.match(r"^(TABLE OF CONTENTS|LIST OF (TABLES|FIGURES))", l, re.I) for l in lines[:6])
    return leaders >= 2 or (head and leaders >= 1)


def extract_document_clauses(page_texts, filename, profile):
    """Core: page_texts is a list of raw page strings. Returns (records, coverage).

    Records carry the 6 template columns plus doc_no, rev, clause_no, heading,
    page_start, page_end (and part/parts for split clauses).
    """
    c = compile_profile(profile)
    doc_no, rev, _code = parse_filename(filename, profile)
    system = item_system(doc_no, profile)
    base = os.path.splitext(filename)[0]
    n_pages = len(page_texts)

    cov = {
        "file": filename, "doc_no": doc_no, "rev": rev, "pages": n_pages,
        "status": "ok", "rows": 0, "pages_with_rows": [], "page_reasons": {},
        "gaps": [], "warnings": [],
    }
    records = []

    def rec(clause_no, heading, text, p0, p1, extra=None, detail="", suffix=""):
        label = f"{clause_no} {heading}".strip() + suffix
        r = OrderedDict([
            ("ITB File Name", base),
            ("Clause or\nDrawing No.", f"{doc_no} / {label}" if label else doc_no),
            ("Page#", str(p0)),
            ("Item", f"{system} – {heading}" if heading else system),
            ("Requirement", text),
            ("상세 내용", detail),
            ("doc_no", doc_no), ("rev", rev), ("clause_no", clause_no),
            ("heading", heading), ("page_start", p0), ("page_end", p1),
        ])
        if extra:
            r.update(extra)
        records.append(r)

    # ---- protected envelope --------------------------------------------
    def _as_text(t):
        return t if isinstance(t, str) else "\n".join(t[0])
    first_text = " ".join(_as_text(t) for t in page_texts[:2])
    body_chars = sum(len(_as_text(t).strip()) for t in page_texts)
    if page_texts and is_protected(first_text, profile) and body_chars < 3000:
        cov["status"] = "protected"
        rec("", "Document protected", profile.get(
            "protected_requirement", "Document is AIP-protected; content not extractable in this environment."),
            1, n_pages, detail=profile.get("protected_detail", "Needs verification – obtain unprotected copy."))
        cov["rows"] = 1
        cov["pages_with_rows"] = [1]
        cov["warnings"].append("AIP-protected document; only the notice page is readable.")
        return records, cov

    # ---- strip headers, collect stream ---------------------------------
    stream = []                      # (page, line)
    page_chars = {}
    reasons = {}                     # page -> set of reasons
    toc_pages = set()
    page_lines = {}
    for idx, txt in enumerate(page_texts, 1):
        if isinstance(txt, str):
            body, printed, _total = strip_header(txt, profile)
        else:
            body, printed, _total = txt
        pno = idx                    # physical page; printed page recorded when it differs
        if printed and printed != idx:
            cov["warnings"].append(f"physical page {idx} prints as {printed}")
            pno = printed
        page_lines[pno] = body
        page_chars[pno] = sum(len(l) for l in body)
        if _is_toc_page(body):
            toc_pages.add(pno)
            reasons.setdefault(pno, set()).add("toc")
            continue
        stream.extend((pno, l) for l in body if not DOT_LEADER.search(l))

    # ---- front matter (before first numbered heading) -------------------
    events = parse_headings(stream)
    first_h = next((k for k, e in enumerate(events) if e[0] == "heading"), None)
    if first_h is None:
        cov["warnings"].append("no numbered headings found")
        first_h = len(events)
    front = events[:first_h]
    events = events[first_h:]
    front_pages = sorted({e[1] for e in front})
    for p in front_pages:
        reasons.setdefault(p, set()).add("front_matter")
    # HOLD list items
    hold_lines, in_hold, hold_pages = [], False, set()
    for e in front:
        l = e[2] if e[0] == "body" else f"{e[2]} {e[4]}"
        if re.match(r"^HOLD LIST$", l, re.I):
            in_hold = True
            continue
        if in_hold:
            if l.upper() in ("HOLD", "SECTION", "DESCRIPTION"):
                continue
            hold_lines.append(l)
            hold_pages.add(e[1])
    if hold_lines:
        rec("HOLD", "HOLD LIST", join_lines(hold_lines), min(hold_pages), max(hold_pages))

    # ---- build clauses --------------------------------------------------
    clauses = []
    cur = None
    for e in events:
        if e[0] == "heading":
            cur = {"num": e[2], "path": e[3], "heading": e[4], "page": e[1], "lines": [], "pages": {e[1]}}
            clauses.append(cur)
        else:
            if cur is None:
                continue
            cur["lines"].append((e[1], e[2]))
            cur["pages"].add(e[1])

    skip_depth = None
    ref_depth = None
    ref_clause = None
    for cl in clauses:
        depth = len(cl["path"])
        head = cl["heading"].strip()
        pages = sorted(cl["pages"])
        units = join_units(cl["lines"])
        text = "\n".join(u["text"] for u in units)

        def drop(reason):
            for p in pages:
                reasons.setdefault(p, set()).add(reason)

        # leaving a skipped / reference subtree?
        if skip_depth is not None and depth <= skip_depth:
            skip_depth = None
        if ref_depth is not None and depth <= ref_depth:
            ref_depth = None
        if skip_depth is not None:
            drop(f"skipped_section:{head[:30]}")
            continue
        if any(p.match(head) for p in c["skip_tree"]):
            skip_depth = depth
            drop(f"skipped_section:{head[:30]}")
            continue
        if any(p.match(head) for p in c["skip"]):
            drop(f"skipped_section:{head[:30]}")
            continue
        # A clause inside a reference subtree (e.g. "1.1 International Standards"
        # under "1. REFERENCE DOCUMENTS") is a reference row too.
        is_ref = ref_depth is not None or any(p.match(head) for p in c["ref"])
        if is_ref and not text.strip():
            if ref_depth is None:
                ref_depth = depth
            continue
        if is_ref:
            rec(cl["num"], head, text, cl["page"], pages[-1], {"kind": "reference"})
            for p in pages:
                reasons.setdefault(p, set())
            continue
        if not text.strip():
            continue
        if c["cue"] and not c["cue"].search(text):
            drop("no_requirement_cue")
            continue
        groups = split_units(units, profile.get("max_clause_chars", 0))
        for k, grp in enumerate(groups, 1):
            extra = {"part": k, "parts": len(groups)} if len(groups) > 1 else None
            p0 = cl["page"] if k == 1 else grp[0]["p0"]
            p1 = max(u["p1"] for u in grp)
            rec(cl["num"], head, "\n".join(u["text"] for u in grp), p0, p1, extra,
                suffix=f" [part {k}/{len(groups)}]" if len(groups) > 1 else "")

    # ---- coverage -------------------------------------------------------
    row_pages = set()
    cov["rows"] = len(records)
    produced = {(r["clause_no"], r["heading"]) for r in records}
    for cl in clauses:
        if (cl["num"], cl["heading"].strip()) in produced:
            row_pages.update(cl["pages"])
    for r in records:
        if r["clause_no"] == "HOLD":
            row_pages.update(range(r["page_start"], r["page_end"] + 1))
    cov["pages_with_rows"] = sorted(row_pages)
    for p in sorted(page_lines):
        if p not in row_pages and page_chars.get(p, 0) > 300:
            rs = sorted(reasons.get(p, {"unknown"})) or ["unknown"]
            expected = all(r.split(":")[0] in ("toc", "front_matter", "skipped_section") for r in rs)
            cov["gaps"].append({"page": p, "chars": page_chars[p], "reasons": rs,
                                "expected": expected})
    cov["page_reasons"] = {str(p): sorted(r) for p, r in sorted(reasons.items())}
    return records, cov


def extract_pdf_clauses(pdf_path, profile):
    """Open a PDF with PyMuPDF and run :func:`extract_document_clauses`."""
    import fitz  # local import keeps module import light
    doc = fitz.open(pdf_path)
    try:
        texts = [page_body(doc[i], profile) for i in range(len(doc))]
    finally:
        doc.close()
    return extract_document_clauses(texts, os.path.basename(pdf_path), profile)


def find_pdfs(input_dir, include="*.pdf", recursive=False):
    """List PDFs in *input_dir* whose basename matches the glob *include*."""
    import fnmatch
    found = []
    if recursive:
        for root, _dirs, files in os.walk(input_dir):
            found += [os.path.join(root, f) for f in files]
    else:
        found = [os.path.join(input_dir, f) for f in os.listdir(input_dir)]
    return sorted(p for p in found if p.lower().endswith(".pdf")
                  and fnmatch.fnmatch(os.path.basename(p).lower(), include.lower()))


def run_clause_extraction(input_dir, profile, include=None, recursive=False, log=print):
    """Extract clause records from every matching PDF. Returns (records, coverage_report)."""
    include = include or profile.get("include_glob", "*.pdf")
    files = find_pdfs(input_dir, include, recursive)
    all_records, docs = [], []
    for path in files:
        log(f"Parsing clauses: {os.path.basename(path)}")
        recs, cov = extract_pdf_clauses(path, profile)
        all_records.extend(recs)
        docs.append(cov)
    report = {
        "profile": profile.get("name"),
        "input_dir": input_dir,
        "include": include,
        "documents": len(docs),
        "total_rows": len(all_records),
        "unexpected_gaps": sum(1 for d in docs for g in d["gaps"] if not g["expected"]),
        "files": docs,
    }
    return all_records, report
