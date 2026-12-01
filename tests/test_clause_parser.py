import json
import os
import tempfile
import unittest

import fitz

import extract_to_excel
from hifi_extractor import clause_parser as cp

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KDOF = extract_to_excel.load_profile("kdof")

HEADER_FULL = """
DORRA FIELD DEVELOPMENT PROGRAM (DFDP)
FEED STUDY FOR KGOC ONSHORE PROCESSING FACILITIES (OPF) PROJECT
CONTRACT NO: HO/A124/SPM23
SERVICE ORDER NO: KGOC-TEN-OPF-SO-001 & 002
Document Title: SPECIFICATION FOR CCTV SYSTEM
Company Doc. No.: P124OPF-0000-10-71-028

  All rights reserved. No part of this document may be reproduced, stored in a retrieval system, published or transmitted in any form or by any means,
without the prior written permission of COMPANY.
   Page {n}/{total}
"""

HEADER_SPLIT = """


FEED STUDY FOR KGOC ONSHORE
PROCESSING FACILITIES (OPF) PROJECT

DOC TITLE: SPECIFICATION FOR CCTV
SYSTEM
COMPANY DOC. NO.: P124OPF-0000-
10-71-028
Rev. C

All rights reserved. No part of this document may be reproduced, stored in a retrieval system, published or transmitted in any form or by any means,
without the prior written permission of COMPANY.
  Page {n}/{total}

"""


def page(n, body, total=9, header=HEADER_SPLIT):
    return header.format(n=n, total=total) + body


class HeaderStripTests(unittest.TestCase):
    def test_split_header_removed_and_page_recorded(self):
        lines, printed, total = cp.strip_header(page(6, "1.\nPROJECT OVERVIEW\nSome text.\n"), KDOF)
        self.assertEqual(lines, ["1.", "PROJECT OVERVIEW", "Some text."])
        self.assertEqual((printed, total), (6, 9))

    def test_full_header_removed(self):
        lines, printed, _ = cp.strip_header(page(2, "REVISION HISTORY\n", header=HEADER_FULL), KDOF)
        self.assertEqual(lines, ["REVISION HISTORY"])
        self.assertEqual(printed, 2)

    def test_no_header_text_survives(self):
        lines, _, _ = cp.strip_header(page(3, "Body line shall be kept.\n"), KDOF)
        joined = " ".join(lines)
        for bad in ("All rights reserved", "DOC TITLE", "Rev. C", "COMPANY DOC", "Page 3/9", "10-71-028"):
            self.assertNotIn(bad, joined)


class ClauseParserTests(unittest.TestCase):
    def build(self, extra_pages=()):
        toc = "TABLE OF CONTENTS\n1.\nPROJECT OVERVIEW ........ 5\n1.1\nPurpose ........ 5\n3.\nGENERAL REQUIREMENTS ........ 6\n"
        body1 = ("1.\nPROJECT OVERVIEW\nThe project is located in Kuwait and shall not appear.\n"
                 "1.1\nPurpose\nThis document defines requirements.\n"
                 "2.\nTERMINOLOGY\n2.1\nDefinitions\nCOMPANY means the owner.\n"
                 "2.3\nCodes, Standards and COMPANY Specifications\nIEC 62443-3-3 Security\nISO 9001 Quality\n"
                 "3.\nGENERAL REQUIREMENTS\nThe CCTV shall be based on colour\ncameras installed in the plant\n")
        body2 = ("and shall be IP66 rated.\n"
                 "3.1\nDesign Life\nThe system shall have a design life of at least 25 years.\n"
                 "3.2\nBackground\nThis text only describes the history of the site.\n"
                 "4.\nCAMERAS\n4.1\nHousing\nHousing shall be stainless steel.\n"
                 "•\nIP66 minimum\n•\nExplosion proof\n")
        pages = [page(1, "SPECIFICATION FOR CCTV SYSTEM\nHOLD LIST\nHOLD\nSection\nDescription\n3.2\nTBC vendor data\n"),
                 page(2, toc), page(3, body1), page(4, body2)]
        pages += list(extra_pages)
        return pages

    def test_clauses_and_pages(self):
        pages = [p for p in self.build()]
        recs, cov = cp.extract_document_clauses(pages, "P124OPF-0000-10-71-028_C_SPEC FOR CCTV SYSTEM.pdf", KDOF)
        by_no = {r["clause_no"]: r for r in recs}
        self.assertNotIn("1", by_no)
        self.assertNotIn("1.1", by_no)
        self.assertNotIn("2.1", by_no)
        self.assertNotIn("3.2", by_no)  # no requirement cue
        self.assertIn("2.3", by_no)     # reference list kept
        self.assertIn("HOLD", by_no)
        r3 = by_no["3"]
        self.assertEqual(r3["Page#"], "3")
        self.assertEqual(r3["page_end"], 4)
        self.assertEqual(by_no["3.1"]["Page#"], "4")  # merged across the page break
        self.assertEqual(r3["Requirement"], "The CCTV shall be based on colour cameras installed in the plant and shall be IP66 rated.")
        self.assertEqual(by_no["3.1"]["Clause or\nDrawing No."],
                         "P124OPF-0000-10-71-028 / 3.1 Design Life")
        self.assertEqual(by_no["3.1"]["Item"], "CCTV – Design Life")
        self.assertEqual(by_no["3.1"]["ITB File Name"], "P124OPF-0000-10-71-028_C_SPEC FOR CCTV SYSTEM")
        self.assertEqual(by_no["3.1"]["상세 내용"], "")
        for k in ("doc_no", "rev", "clause_no", "heading", "page_start", "page_end"):
            self.assertIn(k, by_no["3.1"])
        self.assertEqual(by_no["3.1"]["rev"], "C")
        self.assertIn("• IP66 minimum", by_no["4.1"]["Requirement"])
        for r in recs:
            self.assertNotIn("All rights reserved", r["Requirement"])

    def test_headings_need_sequence_and_uppercase_top_level(self):
        stream = [(1, "1."), (1, "PROJECT OVERVIEW"), (1, "1."), (1, "Item description text"),
                  (1, "5.3"), (1, "Out of order heading"), (1, "2."), (1, "Terminology")]
        heads = [e for e in cp.parse_headings(stream) if e[0] == "heading"]
        self.assertEqual([h[2] for h in heads], ["1"])

    def test_coverage_lists_dropped_pages(self):
        long_pages = [page(5, "5.\nRANDOM\n" + ("No cue words here. " * 40) + "\n")]
        recs, cov = cp.extract_document_clauses(self.build(long_pages), "P124OPF-0000-10-71-028_C_X.pdf", KDOF)
        self.assertTrue(any(g["page"] == 5 and "no_requirement_cue" in g["reasons"] for g in cov["gaps"]))

    def test_filename_parsing(self):
        self.assertEqual(cp.parse_filename("P124OPF-0000-10-71-011_C_SPEC.pdf", KDOF),
                         ("P124OPF-0000-10-71-011", "C", "011"))
        self.assertEqual(cp.item_system("P124OPF-0000-10-71-011", KDOF), "PA & Paging")


class ProtectedTests(unittest.TestCase):
    def test_aip_detected_and_single_row(self):
        txt = "Microsoft Azure Information Protection\nThis is a protected document.\nYou can view it using a supported PDF reader app."
        self.assertTrue(cp.is_protected(txt, KDOF))
        self.assertFalse(cp.is_protected("Normal text", KDOF))
        recs, cov = cp.extract_document_clauses([txt], "P124OPF-0000-10-71-024_C_CCSMS.pdf", KDOF)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["Requirement"], "Document is AIP-protected; content not extractable in this environment.")
        self.assertEqual(recs[0]["상세 내용"], "Needs verification – obtain unprotected copy.")
        self.assertEqual(recs[0]["Item"], "CCSMS – Document protected")
        self.assertEqual(cov["status"], "protected")


class CliTests(unittest.TestCase):
    def test_flags_parse_and_profile_defaults(self):
        args = extract_to_excel.build_parser().parse_args([])
        self.assertEqual(args.profile, "ctgu")
        self.assertIsNone(args.mode)
        self.assertEqual(extract_to_excel.load_profile("ctgu")["default_mode"], "keywords")
        self.assertTrue(extract_to_excel.load_profile("ctgu")["anonymize"])
        self.assertEqual(KDOF["default_mode"], "clauses")
        self.assertFalse(KDOF["anonymize"])
        args = extract_to_excel.build_parser().parse_args(
            ["--profile", "kdof", "--mode", "clauses", "--output", "x.xlsx", "--include", "*.pdf"])
        self.assertEqual((args.profile, args.mode, args.output, args.include), ("kdof", "clauses", "x.xlsx", "*.pdf"))

    def test_clause_mode_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in")
            os.makedirs(src)
            doc = fitz.open()
            p = doc.new_page()
            p.insert_text((50, 80), "1. PROJECT OVERVIEW", fontsize=11)
            p.insert_text((50, 100), "Overview text.", fontsize=11)
            p.insert_text((50, 130), "2.", fontsize=11)
            p.insert_text((50, 145), "GENERAL REQUIREMENTS", fontsize=11)
            p.insert_text((50, 165), "The camera shall be IP66 rated.", fontsize=11)
            doc.save(os.path.join(src, "P124OPF-0000-10-71-099_A_TEST.pdf"))
            doc.close()
            other = fitz.open()
            other.new_page().insert_text((50, 80), "plot plan", fontsize=11)
            other.save(os.path.join(src, "Overall Plot Plan.pdf"))
            other.close()
            out = os.path.join(tmp, "out", "raw.xlsx")
            extract_to_excel.main(["--profile", "kdof", "--mode", "clauses", "--input-dir", src, "--output", out])
            for ext in (".xlsx", ".csv", ".json"):
                self.assertTrue(os.path.exists(os.path.splitext(out)[0] + ext), ext)
            cov = json.load(open(os.path.splitext(out)[0] + "_coverage.json", encoding="utf-8"))
            self.assertEqual(cov["documents"], 1)  # plot plan excluded by profile glob
            rows = json.load(open(os.path.splitext(out)[0] + ".json", encoding="utf-8"))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["clause_no"], "2")
            self.assertIn("IP66", rows[0]["Requirement"])
            from openpyxl import load_workbook
            ws = load_workbook(out).active
            self.assertEqual([c.value for c in ws[1]][:3], ["ITB File Name", "Clause or\nDrawing No.", "Page#"])
            self.assertEqual(ws.max_column, 6)


class ReviewFixTests(unittest.TestCase):
    def tearDown(self):
        extract_to_excel.ANONYMIZE_ENABLED = True

    def test_reference_subtree_children_are_reference_rows(self):
        body = ("2.\nREFERENCE DOCUMENTS\n2.1\nInternational Standards\n"
                "ISO 9001 Quality management systems\n"
                "3.\nGENERAL REQUIREMENTS\nThe camera shall be IP66 rated.\n")
        recs, _ = cp.extract_document_clauses([page(3, body)], "P124OPF-0000-10-71-028_C_X.pdf", KDOF)
        by_no = {r["clause_no"]: r for r in recs}
        self.assertIn("2.1", by_no)
        self.assertEqual(by_no["2.1"].get("kind"), "reference")
        self.assertIn("ISO 9001", by_no["2.1"]["Requirement"])
        self.assertNotEqual(by_no["3"].get("kind"), "reference")

    def test_clause_mode_applies_profile_anonymisation(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "in")
            os.makedirs(src)
            doc = fitz.open()
            p = doc.new_page()
            p.insert_text((50, 130), "2.", fontsize=11)
            p.insert_text((50, 145), "GENERAL REQUIREMENTS", fontsize=11)
            p.insert_text((50, 165), "The Simhadri camera shall be IP66 rated.", fontsize=11)
            doc.save(os.path.join(src, "P124OPF-0000-10-71-099_A_TEST.pdf"))
            doc.close()
            prof = dict(json.load(open(os.path.join(PROJECT, "profiles", "kdof.json"), encoding="utf-8")), anonymize=True)
            prof_path = os.path.join(tmp, "anon.json")
            with open(prof_path, "w", encoding="utf-8") as f:
                json.dump(prof, f)
            out = os.path.join(tmp, "out", "raw.xlsx")
            extract_to_excel.main(["--profile", prof_path, "--mode", "clauses", "--input-dir", src, "--output", out])
            rows = json.load(open(os.path.splitext(out)[0] + ".json", encoding="utf-8"))
            self.assertIn("Site Alpha", rows[0]["Requirement"])
            self.assertNotIn("Simhadri", open(os.path.splitext(out)[0] + ".csv", encoding="utf-8").read())

    def test_merge_dedupe_keeps_same_text_from_different_sources(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("merge_curated", os.path.join(PROJECT, "tools", "merge_curated.py"))
        mc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mc)
        base = {"Page#": "1", "Item": "x", "Requirement": "Shall comply with IEC 60529.", "상세 내용": "n"}
        rows = [dict(base, **{"ITB File Name": "A", "Clause or\nDrawing No.": "A / 3.2"}),
                dict(base, **{"ITB File Name": "B", "Clause or\nDrawing No.": "B / 3.2"}),
                dict(base, **{"ITB File Name": "B", "Clause or\nDrawing No.": "B / 3.2"})]
        out, dropped = mc.dedupe(rows)
        self.assertEqual((len(out), dropped), (2, 1))


if __name__ == "__main__":
    unittest.main()
