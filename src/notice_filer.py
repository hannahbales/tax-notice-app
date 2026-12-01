r"""
File each matched notice in the client's Notices folder; send every
other notice to manual review with a plain-English reason file.

A notice is filed when ALL of these hold:
  - its client was matched (name AND SSN/EIN agree with one client),
  - exactly one client folder was found (exactly or by search),
  - the notice number and tax year were read (they are in the file name),
  - nothing suggests the file holds more than one notice, and its text
    could be read.

Filed as <client folder>\Notices\{First} {Last} {notice} {year}.pdf,
e.g. "John Smith CP2000 2023.pdf"; a second, different notice with the
same name gets " (2)". Everything else is copied to
manual-review\notices\ next to a .reason.txt explaining why.

The notice files in the batch folder are never moved or changed, and an
existing file is never overwritten. Safe to re-run: notices already
filed are recognised and not copied twice.

    python src/notice_filer.py <split batch folder>
"""

import json
import logging
import re
import sys
import textwrap
from datetime import datetime
from pathlib import Path

import config
from file_utils import copy_verified, file_hash
from pdf_splitter import MANIFEST_NAME

# subfolder of the client's folder; an existing "Notice" folder is used too
NOTICES_FOLDER_NAMES = ("Notices", "Notice")

logger = logging.getLogger(__name__)


def review_dir():
    return config.MANUAL_REVIEW_DIR / "notices"


# --- file names -----------------------------------------------------------

INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_filename(text):
    """Windows-safe: no \\ / : * ? " < > |, no trailing dots or spaces."""
    text = " ".join(INVALID_FILENAME_RE.sub(" ", text).split())
    return text.rstrip(". ")


def tax_year_label(extracted):
    """2023, 2021-2023 (consecutive years) or 2019, 2021."""
    years = sorted({int(y) for y in extracted.get("tax_years") or []})
    if not years and extracted.get("tax_period_end"):
        years = [int(extracted["tax_period_end"][:4])]
    if not years:
        return None
    if len(years) == 1:
        return str(years[0])
    if years == list(range(years[0], years[-1] + 1)):
        return f"{years[0]}-{years[-1]}"
    return ", ".join(str(y) for y in years)


def notice_filename(match, extracted):
    """
    "{First} {Last} {notice} {year}.pdf", or None if a part is missing.
    A client with no first/last name (a business) uses its database name.
    """
    first, last = match.get("first_name"), match.get("last_name")
    name = f"{first} {last}" if first and last else match.get("client_name")
    parts = (name, extracted.get("notice_number"), tax_year_label(extracted))
    if not all(parts):
        return None
    return safe_filename(" ".join(parts)) + ".pdf"


def notices_folder(client_folder):
    r"""The client's existing Notices (or Notice) folder, else <folder>\Notices."""
    client_folder = Path(client_folder)
    try:
        existing = {p.name.casefold(): p for p in client_folder.iterdir() if p.is_dir()}
    except OSError:
        existing = {}
    for name in NOTICES_FOLDER_NAMES:
        if name.casefold() in existing:
            return existing[name.casefold()]
    return client_folder / NOTICES_FOLDER_NAMES[0]


def _numbered(path, number):
    return path if number == 1 else path.with_name(f"{path.stem} ({number}){path.suffix}")


def copy_once(source, destination):
    """
    Copy source to destination, or to "name (2).pdf", "(3)", ... if a
    different file already has that name. If an identical copy is
    already there, nothing is copied. Returns the file's path.
    """
    digest = file_hash(source)
    # only the Notices folder itself is ever created, never a client folder
    destination.parent.mkdir(exist_ok=True)
    number = 1
    while True:
        candidate = _numbered(destination, number)
        if not candidate.exists():
            return copy_verified(source, candidate, digest)
        if file_hash(candidate) == digest:
            return candidate  # filed on an earlier run
        number += 1


# --- plain-English reasons ------------------------------------------------

BLOCKING_WARNINGS = ("two notices merged", "unusually long", "OCR failed", "OCR no text found", "no OCR result")


def _client(match):
    return match.get("client_name") or "the client"


def _ending(extracted):
    digits = extracted.get("tin_last4")
    return f" (ending {digits})" if digits else ""


def _explain_match(match, extracted):
    status = match["status"]
    names = "; ".join(c["client_name"] for c in match.get("candidates") or [])
    if status == "no_client_info":
        return "No taxpayer name or SSN/EIN could be read on the notice, so the app couldn't tell whose it is."
    if status == "not_found":
        return (
            "No current client in the database has the name or SSN/EIN on this notice. "
            "It may be a new client who hasn't been entered yet, or a client without a Client Date."
        )
    if status == "suggested":
        if extracted.get("taxpayer_name"):
            return (
                f"Only the taxpayer's name could be read (no SSN/EIN), so the match to "
                f"{_client(match)} needs a person to confirm it."
            )
        return (
            f"Only the SSN/EIN{_ending(extracted)} could be read (no name), so the match to "
            f"{_client(match)} needs a person to confirm it."
        )
    if status == "conflict":
        if match["reason"].startswith("ID"):
            return (
                f"The SSN/EIN on the notice{_ending(extracted)} belongs to {names}, "
                f"but the name on the notice doesn't match that client."
            )
        return (
            f"The name on the notice matches {names}, but the SSN/EIN on the notice"
            f"{_ending(extracted)} doesn't match theirs."
        )
    if status == "ambiguous":
        return f"The notice fits more than one client: {names}. Decide which client it belongs to."
    return match["reason"]


FOLDER_MESSAGES = [
    (
        re.compile(r"several possible client folders in (?P<where>.+?): (?P<names>.+)$"),
        lambda m, match: (
            f"More than one folder could belong to {_client(match)}: {m['names']} "
            f"(in {m['where']}). Decide which one is right; renaming or merging the "
            f"others will stop this happening again."
        ),
    ),
    (
        re.compile(r"client folder not found: cannot open (?P<where>.+)$"),
        lambda m, match: (
            f"The client folders on the server couldn't be opened ({m['where']}). "
            f"The server may have been offline or the network drive disconnected."
        ),
    ),
    (
        re.compile(
            r'client folder not found \(expected "(?P<name>.+?)" in a "(?P<letter>.)" folder under '
            r"(?P<roots>.+?)\)(?:; skipped \(different middle initial or Jr\./Sr\.\): (?P<skipped>.+))?$"
        ),
        lambda m, match: (
            f'No folder was found for {_client(match)}. The app looked for a folder named '
            f'"{m["name"]}" (or close to it) in the "{m["letter"]}" folder and the new-client '
            f"intake folders under {m['roots']}."
            + (
                f" These folders were not used because the middle initial or Jr./Sr. "
                f"is different from the client's: {m['skipped']}."
                if m["skipped"]
                else ""
            )
        ),
    ),
    (
        re.compile(r"CLIENT_FOLDERS_ROOT is not set"),
        lambda m, match: "The location of the client folders isn't set up yet (CLIENT_FOLDERS_ROOT in .env).",
    ),
    (
        re.compile(r"first or last name is missing in the database"),
        lambda m, match: (
            f"{_client(match)}'s first or last name is blank in the database, so their folder can't be looked up."
        ),
    ),
]


def _explain_folder(warning, match):
    for pattern, explain in FOLDER_MESSAGES:
        found = pattern.search(warning)
        if found:
            return explain(found, match)
    return warning


WARNING_MESSAGES = [
    (
        "two notices merged",
        "This file looks like two notices stuck together (two different taxpayer addresses were found). "
        "A separator sheet was probably missed. File each notice by hand, or rescan with a separator sheet "
        "between them.",
    ),
    (
        "unusually long",
        "This notice is unusually long, so a separator sheet may have been missed and it may contain "
        "more than one notice.",
    ),
    ("OCR no text found", "No text could be read from this notice. The scan may be blank or too faint."),
    ("no OCR result", "The notice's text hasn't been read yet, so the app couldn't tell who it belongs to."),
    ("OCR failed", "Reading the notice's text failed, so the app couldn't tell who it belongs to."),
    ("low OCR confidence", "The scan is hard to read, so some details may have been read wrong."),
    ("free tier reads the first 2 pages", "Only the first 2 pages were read (Azure free tier)."),
    ("more than one taxpayer ID number", "More than one SSN/EIN appears on the notice."),
    ("found without a label", "The SSN/EIN was found without a label next to it, so it may be a different number."),
    ("other notice/letter numbers also mentioned", "Other notice numbers are mentioned too, so the notice number may be wrong."),
    ("notice date not found", "The notice date couldn't be read."),
]

MISSING_MESSAGES = {
    "notice_number": "The notice number (for example CP2000 or LTR1058) couldn't be read, so the file can't be named.",
    "tax_period": "The tax year couldn't be read, so the file can't be named.",
}


def _explain_warning(warning):
    for key, text in WARNING_MESSAGES:
        if key in warning:
            return text
    page = re.match(r"(?:OCR )?source page (\d+) (.+)", warning)
    if page:
        return f"Page {page[1]} of the scan {page[2]}."
    return warning


def _warnings(notice):
    return list(notice.get("warnings") or []) + list((notice.get("extracted") or {}).get("warnings") or [])


def reasons_not_filed(notice, batch_warnings=()):
    """Plain-English reasons this notice can't be filed automatically ([] = file it)."""
    reasons = []
    warnings = _warnings(notice) + list(batch_warnings)

    blocking = [w for w in warnings if any(key in w for key in BLOCKING_WARNINGS)]
    if any("No separator sheets found" in w for w in batch_warnings):
        reasons.append(
            "No separator sheets were found in the scan, so the whole scan was kept as one file. "
            "It probably contains several notices."
        )
    reasons += list(dict.fromkeys(_explain_warning(w) for w in blocking))

    extracted = notice.get("extracted")
    match = notice.get("match")
    if not extracted:
        if not blocking:
            reasons.append("The notice's text hasn't been read, so the app couldn't tell who it belongs to.")
        return reasons
    if not match:
        reasons.append("The notice wasn't matched to a client (the client database wasn't available).")
        return reasons

    if match["status"] != "matched":
        reasons.append(_explain_match(match, extracted))
    elif not match.get("folder"):
        folder_warnings = match.get("warnings") or ["client folder not found"]
        reasons += [_explain_folder(w, match) for w in folder_warnings]

    for field in extracted.get("missing") or []:
        if field in MISSING_MESSAGES:
            reasons.append(MISSING_MESSAGES[field])
    return reasons


def other_notes(notice):
    """Non-blocking warnings, in plain English, for context."""
    notes = [w for w in _warnings(notice) if not any(key in w for key in BLOCKING_WARNINGS)]
    return list(dict.fromkeys(_explain_warning(w) for w in notes))


# --- reason file ------------------------------------------------------------

def _pages(numbers):
    if not numbers:
        return "?"
    if numbers == list(range(numbers[0], numbers[-1] + 1)) and len(numbers) > 1:
        return f"pages {numbers[0]}-{numbers[-1]}"
    return ("page " if len(numbers) == 1 else "pages ") + ", ".join(map(str, numbers))


def _wrapped(bullet, text, width=78):
    """A list item wrapped for Notepad, continuation lines indented under the text."""
    indent = "  " + " " * len(bullet)
    return textwrap.fill(text, width, initial_indent="  " + bullet, subsequent_indent=indent,
                         break_long_words=False, break_on_hyphens=False)


def reason_text(notice, manifest, reasons, review_file, intended=None):
    extracted = notice.get("extracted") or {}
    match = notice.get("match") or {}
    position = manifest["notices"].index(notice) + 1

    def row(label, value):
        return f"  {label:<16}{value}" if value else None

    read = [
        row("Taxpayer:", extracted.get("taxpayer_name")),
        row("Spouse:", extracted.get("spouse_name")),
        row("SSN/EIN:", f"ending {extracted['tin_last4']}" if extracted.get("tin_last4") else None),
        row("Notice:", " ".join(filter(None, (extracted.get("notice_number"), extracted.get("agency") and f"({extracted['agency']})")))),
        row("Tax year:", tax_year_label(extracted)),
        row("Notice date:", extracted.get("notice_date")),
    ]
    read = [line for line in read if line] or ["  (nothing could be read)"]

    lines = [
        "NOTICE NEEDS REVIEW",
        "",
        f"  {'File:':<16}{review_file.name}",
        f"  {'From scan:':<16}{manifest['source_filename']}, {_pages(notice.get('source_pages'))} "
        f"(notice {position} of {len(manifest['notices'])})",
        f"  {'Checked:':<16}{datetime.now():%Y-%m-%d %H:%M}",
        "",
        "WHY IT WAS NOT FILED",
        *[_wrapped(f"{n}. ", reason) for n, reason in enumerate(reasons, 1)],
        "",
        "WHAT THE APP READ FROM THE NOTICE",
        *read,
    ]
    if match.get("client_name"):
        lines += ["", f"  {'Best guess:':<16}{match['client_name']} (client ID {match['client_id']})"]
    if intended:
        lines += [f"  {'Would be saved:':<16}{intended}"]

    notes = other_notes(notice)
    if notes:
        lines += ["", "ALSO NOTICED", *[_wrapped("- ", note) for note in notes]]

    lines += [
        "",
        "WHAT TO DO",
        "  Open the PDF and check it. Save it in the right client's Notices folder",
        '  named like "John Smith CP2000 2023.pdf", then delete the PDF and this',
        "  .reason.txt file from this folder.",
        "",
    ]
    return "\n".join(lines)


# --- batch ------------------------------------------------------------------

def review_name(manifest, notice):
    stem = safe_filename(Path(manifest["source_filename"]).stem)
    number = Path(notice["file"]).stem.split("_")[-1]
    return f"{stem} ({manifest['source_sha256'][:8]}) notice {number}.pdf"


def _remove_review_copy(path):
    """A notice filed after a fix no longer needs its old review copy."""
    for stale in (path, path.with_suffix(".reason.txt")):
        stale.unlink(missing_ok=True)


def send_to_review(batch_dir, manifest, notice, reasons, intended=None):
    review_file = review_dir() / review_name(manifest, notice)
    review_file.parent.mkdir(parents=True, exist_ok=True)
    source = batch_dir / notice["file"]
    if not review_file.exists() or file_hash(review_file) != file_hash(source):
        review_file.unlink(missing_ok=True)  # our own earlier copy of this notice
        copy_verified(source, review_file, file_hash(source))
    review_file.with_suffix(".reason.txt").write_text(
        reason_text(notice, manifest, reasons, review_file, intended), encoding="utf-8"
    )
    return review_file


def file_notice(batch_dir, manifest, notice):
    """File one notice, or send it to review. Returns notice["filing"]."""
    batch_warnings = manifest.get("warnings") or []
    reasons = reasons_not_filed(notice, batch_warnings)
    match = notice.get("match") or {}
    filename = notice_filename(match, notice.get("extracted") or {}) if match.get("folder") else None
    review_file = review_dir() / review_name(manifest, notice)

    if not reasons and filename and not Path(match["folder"]).is_dir():
        reasons = [
            f"{_client(match)}'s folder ({match['folder']}) couldn't be opened. It may have been "
            f"moved or renamed, or the server may be offline."
        ]

    if not reasons and filename:
        destination = notices_folder(match["folder"]) / filename
        try:
            filed = copy_once(batch_dir / notice["file"], destination)
        except OSError as error:
            reasons = [
                f"The notice couldn't be saved in the client's folder ({destination.parent}): "
                f"{error.strerror or error}. Check the folder exists and you have access to it."
            ]
        else:
            _remove_review_copy(review_file)
            logger.info("Filed %s -> %s", notice["file"], filed)
            return {"status": "filed", "path": str(filed)}

    intended = str(notices_folder(match["folder"]) / filename) if filename else None
    reasons = reasons or ["The notice couldn't be named automatically."]
    review_file = send_to_review(batch_dir, manifest, notice, reasons, intended)
    logger.warning("Review %s: %s", notice["file"], reasons[0])
    return {"status": "review", "path": str(review_file), "reasons": reasons}


def file_batch(batch_dir):
    """File or send to review every notice in a matched batch. Safe to re-run."""
    batch_dir = Path(batch_dir)
    manifest_path = batch_dir / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    counts = {"filed": 0, "review": 0}
    for notice in manifest["notices"]:
        notice["filing"] = file_notice(batch_dir, manifest, notice)
        counts[notice["filing"]["status"]] += 1

    partial = manifest_path.with_name(manifest_path.name + ".partial")
    partial.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    partial.replace(manifest_path)

    logger.info("Filed %s: %s filed, %s sent to review", batch_dir.name, counts["filed"], counts["review"])
    return manifest


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    if len(sys.argv) != 2:
        sys.exit("usage: python src/notice_filer.py <split batch folder>")
    for item in file_batch(sys.argv[1])["notices"]:
        print(f"== {item['file']}: {item['filing']['status'].upper()} -> {item['filing']['path']}")
