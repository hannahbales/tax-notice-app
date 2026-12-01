r"""
Run every step on ONE already-separated notice PDF: split (archive),
OCR, extract, match the client, and file it in the client's Notices
folder - or send it to manual review with a reason file.

    python scripts/process_one_notice.py "C:\path\to\notice.pdf"

The PDF is treated as a single notice, so the "no separator sheets"
check is skipped (if it does contain separator sheets, each part is
handled as its own notice). Your PDF is not moved or changed.

Safe to run again on the same PDF (e.g. after fixing a client folder):
the saved OCR is reused, so no extra Azure pages are used, and nothing
is filed twice.

A matched notice IS copied into the real client folder on the server.
The output shows client names: it's for your own screen only.
"""

import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import client_db  # noqa: E402
from client_matcher import folders_root, match_batch  # noqa: E402
from extractor import extract_batch  # noqa: E402
from notice_filer import file_batch, tax_year_label  # noqa: E402
from ocr import OcrUnavailable, ocr_batch  # noqa: E402
from pdf_splitter import MANIFEST_NAME, BatchRejected, batch_dir, split_pdf  # noqa: E402

NO_SEPARATORS = "No separator sheets found"


def treat_as_one_notice(folder):
    """Drop the batch's "no separator sheets" warning: the user says this PDF is one notice."""
    path = Path(folder) / MANIFEST_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["warnings"] = [w for w in manifest.get("warnings") or [] if NO_SEPARATORS not in w]
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    partial.replace(path)
    return manifest


def _pages(numbers):
    if len(numbers) > 1:
        return f"pages {numbers[0]}-{numbers[-1]}"
    return f"page {numbers[0]}"


def describe(notice, position, total):
    extracted = notice.get("extracted") or {}
    match = notice.get("match") or {}
    filing = notice.get("filing") or {}

    read = ", ".join(
        filter(
            None,
            (
                " ".join(filter(None, (extracted.get("notice_number"), extracted.get("agency") and f"({extracted['agency']})"))),
                tax_year_label(extracted) and f"tax year {tax_year_label(extracted)}",
                extracted.get("taxpayer_name") and f"taxpayer {extracted['taxpayer_name']}",
                extracted.get("tin_last4") and f"SSN/EIN ending {extracted['tin_last4']}",
            ),
        )
    )
    lines = [f"\nNotice {position} of {total} ({_pages(notice.get('source_pages') or [1])})"]
    lines.append(f"  Read:    {read or '(nothing could be read)'}")
    if match.get("client_name"):
        lines.append(f"  Client:  {match['client_name']} (client ID {match['client_id']}) - {match['status'].replace('_', ' ')}")
    else:
        lines.append(f"  Client:  none - {(match.get('status') or 'not matched').replace('_', ' ')}")

    if filing.get("status") == "filed":
        lines.append(f"  FILED:   {filing['path']}")
    else:
        lines.append(f"  SENT TO REVIEW: {filing.get('path')}")
        lines += [f"    {n}. {reason}" for n, reason in enumerate(filing.get("reasons") or [], 1)]
    return "\n".join(lines)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print('usage: python scripts/process_one_notice.py "C:\\path\\to\\notice.pdf"')
        return 2

    pdf = Path(argv[0].strip().strip('"'))
    if not pdf.is_file():
        print(f"ERROR: file not found: {pdf}")
        return 1
    if pdf.suffix.lower() != ".pdf":
        print(f"ERROR: not a PDF: {pdf}")
        return 1

    # check the setup before spending any Azure pages
    if not folders_root():
        print("ERROR: CLIENT_FOLDERS_ROOT is not set in .env, so the client folders can't be found.")
        return 1
    try:
        clients = client_db.load_clients()
    except (client_db.ClientDbNotConfigured, client_db.ClientDbUnavailable) as error:
        print(f"ERROR: the client database can't be read: {error}")
        return 1

    try:
        folder = batch_dir(split_pdf(pdf))
        manifest = treat_as_one_notice(folder)
        if len(manifest["notices"]) > 1:
            print(f"Note: this PDF has separator sheets, so it was split into {len(manifest['notices'])} notices.")
        ocr_batch(folder)
        extract_batch(folder)
        match_batch(folder, clients)
        manifest = file_batch(folder)
    except BatchRejected as error:
        print(f"ERROR: the PDF can't be processed: {error}")
        return 1
    except OcrUnavailable as error:
        print(f"ERROR: Azure OCR is unavailable: {error}")
        return 1

    notices = manifest["notices"]
    for position, notice in enumerate(notices, 1):
        print(describe(notice, position, len(notices)))
    print(f"\nWorking files: {folder}")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    sys.exit(main())
