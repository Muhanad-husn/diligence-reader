"""Exports a run's report.md to Word, PDF and a spreadsheet of its evidence.

`python -m rlm.export <run_dir>` reads <run_dir>/report.md and writes report.docx, report.pdf
and evidence.csv beside it. No model is called and nothing outside the run directory is read.

A report of the levels pipeline keeps its evidence in appendix.md, not under its own Evidence
heading. Where report.md has no Evidence section and appendix.md is there, the Word and PDF
files carry the appendix after the report under APPENDIX_HEADING, and evidence.csv has one row
per evidence line of the appendix: the document its agreement heading names, no date, the quote
and the citations, each as document | anchor, joined by "; ".
"""

import csv
import re
import sys
from pathlib import Path

import pypandoc
import typst

# The Markdown dialect the report is written in. Dollar signs are money in these reports, never
# TeX math, and angle brackets inside a quotation are text, never HTML.
MARKDOWN = "gfm-tex_math_dollars-raw_html"

# Typst hyphenates a long word at a line end, which splits a quoted word in the PDF's text.
NO_HYPHENS = "#set text(hyphenate: false)\n"

CSV_HEADER = ["document", "date", "quote", "citation"]

# The heading the appendix of a levels report is printed under in the Word and PDF files.
APPENDIX_HEADING = "Appendix"

# The appendix of a levels report, and its lines: an agreement's heading, ### A01 doc.txt, and
# an evidence line, - anchor | "quote" | [doc | anchor] [doc | anchor].
APPENDIX = "appendix.md"
_AGREEMENT = re.compile(r"^### A\d+ (.+)$")
_LEVELS_EVIDENCE = re.compile(r'^- (.+?) \| "(.*)" \| ((?:\[[^\[\]]*\]\s*)*)$')
_CITATION = re.compile(r"\[([^\[\]]*)\]")

# A schedule line of the usual shape: date, quoted words, bracketed citation. The first field
# holds no bar, quote or bracket; the quote and the citation may hold bars.
_STANDARD = re.compile(r'^- ([^|"\[\]]*?) \| "(.*)" \| \[(.*)\]$')


def evidence_section(report: str) -> str:
    """The text under the report's `## Evidence` heading, up to the next second level heading."""
    match = re.search(r"^## Evidence[ \t]*$", report, re.M)
    if not match:
        return ""
    rest = report[match.end():]
    following = re.search(r"^## ", rest, re.M)
    return rest[: following.start()] if following else rest


def parse_bullet(line: str) -> tuple[str, str, str]:
    """Splits one schedule bullet into date, quote and citation.

    A line of any other shape, such as a comparison of two documents, comes back whole as the
    quote, minus its bullet marker, with the date and the citation empty.
    """
    match = _STANDARD.match(line)
    if match:
        return match.group(1), match.group(2), match.group(3)
    return "", line[2:], ""


def evidence_rows(report: str) -> list[list[str]]:
    """One row of document, date, quote and citation for every bullet of the Evidence section."""
    rows = []
    document = ""
    for line in evidence_section(report).splitlines():
        if line.startswith("### "):
            document = line[4:].strip()
        elif line.startswith("- "):
            rows.append([document, *parse_bullet(line)])
    return rows


def appendix_rows(appendix: str) -> list[list[str]]:
    """One row of document, date, quote and citation for every evidence line of a levels
    appendix, the document read off the agreement heading above it."""
    rows = []
    document = ""
    for line in appendix.splitlines():
        heading = _AGREEMENT.match(line)
        if heading:
            document = heading.group(1).strip()
            continue
        found = _LEVELS_EVIDENCE.match(line)
        if found:
            cited = "; ".join(part.strip() for part in _CITATION.findall(found.group(3)))
            rows.append([document, "", found.group(2), cited])
    return rows


def levels_appendix(run_dir: Path, report: str) -> str | None:
    """The run's appendix.md where its report keeps no Evidence section of its own, else None."""
    path = Path(run_dir) / APPENDIX
    if evidence_section(report) or not path.exists():
        return None
    return path.read_text(encoding="utf-8")


def evidence_rows_of(run_dir: Path) -> list[list[str]]:
    """The evidence rows of a run: its report's Evidence section, else its levels appendix."""
    report = (Path(run_dir) / "report.md").read_text(encoding="utf-8")
    appendix = levels_appendix(run_dir, report)
    return evidence_rows(report) if appendix is None else appendix_rows(appendix)


def write_csv(report: str, path: Path, rows: list[list[str]] | None = None) -> None:
    """Writes the evidence rows, the Evidence section's where none are given, as a CSV that Excel
    opens: a byte order mark and CRLF ends."""
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(CSV_HEADER)
        writer.writerows(evidence_rows(report) if rows is None else rows)


def write_docx(report: str, path: Path) -> None:
    """Converts the report to a Word file with the pandoc that ships inside pypandoc-binary."""
    pypandoc.convert_text(report, "docx", format=MARKDOWN, outputfile=str(path))


def write_pdf(report: str, path: Path) -> None:
    """Converts the report to Typst with pandoc and compiles that to a PDF, with no system library."""
    source = pypandoc.convert_text(report, "typst", format=MARKDOWN, extra_args=["--standalone"])
    path.write_bytes(typst.compile((NO_HYPHENS + source).encode("utf-8")))


def export(run_dir: Path) -> dict[str, Path]:
    """Writes report.docx, report.pdf and evidence.csv into run_dir from its report.md, and from
    its appendix.md where the report is a levels report."""
    run_dir = Path(run_dir)
    report = (run_dir / "report.md").read_text(encoding="utf-8")
    appendix = levels_appendix(run_dir, report)
    document = report if appendix is None else f"{report.rstrip()}\n\n# {APPENDIX_HEADING}\n\n{appendix}"
    paths = {name: run_dir / name for name in ("report.docx", "report.pdf", "evidence.csv")}
    write_docx(document, paths["report.docx"])
    write_pdf(document, paths["report.pdf"])
    write_csv(report, paths["evidence.csv"], None if appendix is None else appendix_rows(appendix))
    return paths


def main(argv: list[str]) -> int:
    """Exports the run directory named on the command line and prints the files written."""
    if len(argv) != 1:
        print("usage: python -m rlm.export <run_dir>", file=sys.stderr)
        return 2
    for path in export(Path(argv[0])).values():
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
