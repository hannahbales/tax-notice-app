import json
from pathlib import Path

import pytest

import client_db
import config
import intake_watcher
import notice_filer
from client_db import ClientDbNotConfigured
from client_matcher import match_batch
from extractor import extract_batch
from generate_test_batch import build_batch
from notice_filer import (
    file_batch,
    notice_filename,
    notices_folder,
    reasons_not_filed,
    safe_filename,
    tax_year_label,
)
from ocr import ocr_batch
from pdf_splitter import batch_dir, split_pdf
from processing_history import initialize_database


# --- names --------------------------------------------------------------------

@pytest.mark.parametrize(
    "extracted, label",
    [
        (dict(tax_years=[2023]), "2023"),
        (dict(tax_years=[2023, 2021, 2022]), "2021-2023"),
        (dict(tax_years=[2019, 2021]), "2019, 2021"),
        (dict(tax_years=[], tax_period_end="2024-03-31"), "2024"),
        (dict(tax_years=[]), None),
    ],
)
def test_tax_year_label(extracted, label):
    assert tax_year_label(extracted) == label


def test_file_name_format():
    match = dict(first_name="John", last_name="Smith", client_name="Smith, John")
    assert notice_filename(match, dict(notice_number="CP2000", tax_years=[2023])) == "John Smith CP2000 2023.pdf"
    assert notice_filename(match, dict(notice_number="CP2000", tax_years=[])) is None
    assert notice_filename(match, dict(notice_number=None, tax_years=[2023])) is None

    business = dict(first_name=None, last_name=None, client_name="Bright Futures Foundation")
    assert notice_filename(business, dict(notice_number="CP14", tax_years=[2023])) == (
        "Bright Futures Foundation CP14 2023.pdf"
    )


def test_file_names_are_windows_safe():
    assert safe_filename('O\'Brien: "Pat"/Kim? CP14 2023.') == "O'Brien Pat Kim CP14 2023"


def test_existing_notice_folder_is_used(tmp_path):
    client = tmp_path / "Smith, John"
    client.mkdir()
    assert notices_folder(client) == client / "Notices"

    (client / "NOTICE").mkdir()
    assert notices_folder(client) == client / "NOTICE"


# --- which notices are filed ---------------------------------------------------

def notice(status="matched", folder="X:/Smith, John", warnings=(), missing=(), extracted_warnings=(),
           match_warnings=(), reason="name and ID match", candidates=()):
    return {
        "file": "notice_001.pdf",
        "warnings": list(warnings),
        "extracted": {"taxpayer_name": "JOHN SMITH", "tin_last4": "1234", "notice_number": "CP14",
                      "tax_years": [2023], "missing": list(missing), "warnings": list(extracted_warnings)},
        "match": {"status": status, "reason": reason, "client_id": "1", "client_name": "Smith, John",
                  "first_name": "John", "last_name": "Smith", "folder": folder,
                  "warnings": list(match_warnings), "candidates": list(candidates)},
    }


def test_matched_notice_with_a_folder_is_filed():
    assert reasons_not_filed(notice()) == []
    # notes that don't stop filing
    assert reasons_not_filed(notice(extracted_warnings=["notice date not found"],
                                    warnings=["OCR low OCR confidence (60%) - poor scan quality?"])) == []


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        (dict(status="suggested", reason="only the name was on the notice"), "needs a person to confirm"),
        (dict(status="not_found", folder=None), "No current client in the database"),
        (dict(status="no_client_info", folder=None), "No taxpayer name or SSN/EIN could be read"),
        (dict(status="conflict", folder=None, reason="ID ending 1234 belongs to Doe, Ann, but ...",
              candidates=[{"client_name": "Doe, Ann"}]),
         "The SSN/EIN on the notice (ending 1234) belongs to Doe, Ann, but the name"),
        (dict(status="ambiguous", folder=None, candidates=[{"client_name": "Smith, John"}, {"client_name": "Smith, Jon"}]),
         "fits more than one client: Smith, John; Smith, Jon"),
        (dict(missing=["tax_period"]), "The tax year couldn't be read"),
        (dict(missing=["notice_number"]), "The notice number (for example CP2000"),
        (dict(extracted_warnings=["more than one taxpayer address found - two notices merged (missing separator?)"]),
         "two notices stuck together"),
        (dict(warnings=["22 pages - unusually long; a separator sheet may be missing"]), "unusually long"),
        (dict(folder=None, match_warnings=[
            'client folder not found (expected "Smith, John" in a "S" folder under R:\\Resolution); '
            "skipped (different middle initial or Jr./Sr.): Smith, John G"]),
         'No folder was found for Smith, John. The app looked for a folder named "Smith, John"'),
        (dict(folder=None, match_warnings=["several possible client folders in R:\\S: Smith, John; Smith, Johnny"]),
         "More than one folder could belong to Smith, John: Smith, John; Smith, Johnny"),
        (dict(folder=None, match_warnings=["client folder not found: cannot open R:\\S"]),
         "The client folders on the server couldn't be opened"),
    ],
)
def test_reasons_are_plain_english(kwargs, expected):
    reasons = reasons_not_filed(notice(**kwargs))
    assert any(expected in r for r in reasons), reasons


def test_skipped_folders_are_explained():
    reasons = reasons_not_filed(notice(folder=None, match_warnings=[
        'client folder not found (expected "Smith, John" in a "S" folder under R:\\Resolution); '
        "skipped (different middle initial or Jr./Sr.): Smith, John G"]))
    assert "middle initial or Jr./Sr. is different from the client's: Smith, John G." in reasons[0]


def test_scan_without_separators_is_not_filed():
    reasons = reasons_not_filed(notice(), ["No separator sheets found - the whole batch was saved as one notice"])
    assert "No separator sheets were found" in reasons[0]


# --- batches --------------------------------------------------------------------

@pytest.fixture
def matched_batch():
    path = config.INTAKE_DIR / "variety.pdf"
    with build_batch("batch_17_notice_variety") as doc:
        doc.save(path)
    folder = batch_dir(split_pdf(path))
    ocr_batch(folder)
    extract_batch(folder)
    match_batch(folder)
    return folder


def review_files():
    return sorted(p.name for p in notice_filer.review_dir().iterdir())


def test_batch_filing(matched_batch, fake_clients):
    notices = file_batch(matched_batch)["notices"]

    assert [n["filing"]["status"] for n in notices] == ["filed"] * 4 + ["review", "filed", "review"]
    garcia = Path(fake_clients[1].folder) / "Notices" / "Maria Garcia CP2000 2022.pdf"
    assert notices[1]["filing"]["path"] == str(garcia)
    assert garcia.read_bytes() == (matched_batch / "notice_002.pdf").read_bytes()

    # the CP575 (no tax year) and the notice with no client go to review
    assert review_files() == [
        f"variety ({_hash(matched_batch)}) notice 005.pdf",
        f"variety ({_hash(matched_batch)}) notice 005.reason.txt",
        f"variety ({_hash(matched_batch)}) notice 007.pdf",
        f"variety ({_hash(matched_batch)}) notice 007.reason.txt",
    ]
    reason = (notice_filer.review_dir() / review_files()[1]).read_text(encoding="utf-8")
    assert "WHY IT WAS NOT FILED\n  1. The tax year couldn't be read, so the file can't be named." in reason
    assert "From scan:      variety.pdf, page" in reason
    assert "Best guess:" in reason
    assert "WHAT TO DO" in reason


def _hash(folder):
    return json.loads((folder / "manifest.json").read_text())["source_sha256"][:8]


def test_filing_twice_does_not_copy_twice(matched_batch, fake_clients):
    file_batch(matched_batch)
    file_batch(matched_batch)

    assert sorted(p.name for p in (Path(fake_clients[1].folder) / "Notices").iterdir()) == [
        "Maria Garcia CP2000 2022.pdf"
    ]
    assert len(review_files()) == 4


def test_a_different_notice_with_the_same_name_gets_a_number(matched_batch, fake_clients):
    notices = Path(fake_clients[1].folder) / "Notices"
    notices.mkdir()
    (notices / "Maria Garcia CP2000 2022.pdf").write_bytes(b"an older CP2000 for the same year")

    filed = file_batch(matched_batch)["notices"][1]["filing"]

    assert filed["path"] == str(notices / "Maria Garcia CP2000 2022 (2).pdf")
    assert (notices / "Maria Garcia CP2000 2022.pdf").read_bytes() == b"an older CP2000 for the same year"


def test_unwritable_client_folder_goes_to_review(matched_batch, monkeypatch):
    def denied(_source, destination):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(notice_filer, "copy_once", denied)
    filing = file_batch(matched_batch)["notices"][1]["filing"]

    assert filing["status"] == "review"
    assert "couldn't be saved in the client's folder" in filing["reasons"][0]
    assert "Access is denied" in filing["reasons"][0]


def test_notice_filed_after_a_fix_leaves_review(matched_batch, fake_clients):
    folder = Path(fake_clients[1].folder)
    folder.rename(folder.with_name("moved"))
    match_batch(matched_batch)
    assert file_batch(matched_batch)["notices"][1]["filing"]["status"] == "review"
    assert len(review_files()) == 6

    folder.with_name("moved").rename(folder)  # someone fixes the folder
    match_batch(matched_batch)
    assert file_batch(matched_batch)["notices"][1]["filing"]["status"] == "filed"
    assert len(review_files()) == 4


# --- watcher --------------------------------------------------------------------

@pytest.fixture
def watcher(monkeypatch):
    initialize_database()
    monkeypatch.setattr(intake_watcher, "STABLE_SECONDS", 0)
    monkeypatch.setattr(intake_watcher, "sleep", lambda _seconds: None)
    monkeypatch.setattr(intake_watcher, "_paused_until", 0.0)
    intake_watcher._known_files.clear()
    intake_watcher._settled.clear()

    path = config.INTAKE_DIR / "variety.pdf"
    with build_batch("batch_17_notice_variety") as doc:
        doc.save(path)
    return path


def test_watcher_files_notices(watcher, fake_clients):
    intake_watcher.process_file(watcher)

    assert (Path(fake_clients[1].folder) / "Notices" / "Maria Garcia CP2000 2022.pdf").is_file()
    assert len(review_files()) == 4


def test_watcher_does_not_file_until_database_is_set_up(watcher, monkeypatch):
    def not_configured():
        raise ClientDbNotConfigured("ACCESS_DB_PATH is not set in .env")

    monkeypatch.setattr(client_db, "load_clients", not_configured)
    intake_watcher.process_file(watcher)

    assert not notice_filer.review_dir().exists()


# --- one notice by hand -------------------------------------------------------

@pytest.fixture
def two_page_notice(tmp_path):
    """Maria Garcia's CP2000 plus a second page, with no separator sheet."""
    import pymupdf

    path = config.INTAKE_DIR / "variety.pdf"
    with build_batch("batch_17_notice_variety") as doc:
        doc.save(path)
    first = batch_dir(split_pdf(path)) / "notice_002.pdf"

    notice = tmp_path / "garcia notice.pdf"
    with pymupdf.open(first) as doc:
        page = doc.new_page()
        page.insert_text((72, 100), "Page 2 of 2. If you agree with the proposed changes, sign and return.")
        doc.save(notice)
    return notice


def test_one_notice_is_filed_without_a_separator_sheet(two_page_notice, fake_clients, monkeypatch, capsys):
    import process_one_notice

    monkeypatch.setattr(process_one_notice, "folders_root", lambda: "R:\Resolution")

    assert process_one_notice.main([str(two_page_notice)]) == 0
    output = capsys.readouterr().out

    filed = Path(fake_clients[1].folder) / "Notices" / "Maria Garcia CP2000 2022.pdf"
    assert filed.is_file()
    assert f"FILED:   {filed}" in output
    assert "Notice 1 of 1 (pages 1-2)" in output
    assert two_page_notice.is_file()  # the original stays put

    assert process_one_notice.main([str(two_page_notice)]) == 0  # again: not filed twice
    assert len(list(filed.parent.iterdir())) == 1


def test_one_notice_stops_early_without_setup(two_page_notice, capsys):
    import process_one_notice

    assert process_one_notice.main([str(two_page_notice)]) == 1
    assert "CLIENT_FOLDERS_ROOT is not set" in capsys.readouterr().out
