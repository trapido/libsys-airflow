import io

import pytest

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals.parsers import parse_invoice
from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.kennys_xlsx import (
    KennysXlsx,
    split_combined,
)


def _xlsx():
    wb = Workbook()
    ws = wb.active
    ws.append(
        [
            "Stanford University Libraries\nAcquisitions",
            "\nInvoice Date: 29 May 2026\nInvoice Number: INV-1067",
            "Kennys Bookshop & Art Galleries Ltd.",
        ]
    )
    ws.append([])
    ws.append(
        [
            "ISBN / Author / Publisher",
            "Title",
            "Quantity",
            "Unit Price (USD)",
            "FUND",
            "LOCATION",
        ]
    )
    ws.append(
        [
            "9780993172670, Boran, Pat - Orange Crate Books",
            "Love, A Story",
            1,
            10.15,
            "WIEL",
            "SAL3",
        ]
    )
    ws.append(
        [
            "9781835940303, Joyce, James; O'Connor, Nuala - New Island Books ",
            "The Dead ",
            1,
            14.27,
            "HAUGH",
            "GREEN STACKS",
            "Note: new edition",
        ]
    )
    ws.append(
        [
            "9781915629388, McCarrick, Jaki - Dedalus Press",
            "Sweeney as a Girl\nReplacement copy",
            1,
            0,
        ]
    )
    ws.append(
        [
            "9781915022950, Kitt, Tony - Salmon Poetry",
            "Sky Sailing",
            2,
            16.72,
            "ASHENR",
            "MEDIA ROOM",
        ]
    )
    ws.append([])
    ws.append(["Postage & packaging:", None, None, 189.16])
    ws.append([])
    ws.append(["Total due (USD):", None, None, 247.46])
    ws.append(["Total items:", None, None, 5])
    ws.append(["Bank Details"])
    ws.append(["ACCOUNT NUMBER: 1001095761"])
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


SAMPLE = _xlsx()


def test_reads_the_invoice_number_and_date_from_the_top_block():
    result = KennysXlsx().parse("KENNYS_INV-1067.xlsx", SAMPLE)
    assert result.invoice["vendorInvoiceNo"] == "INV-1067"
    assert result.invoice["invoiceDate"] == "2026-05-29"
    assert result.invoice["currency"] == "USD"


def test_splits_the_combined_cell_and_cleans_the_title():
    first, second = KennysXlsx().parse("KENNYS.xlsx", SAMPLE).lines[:2]
    assert (first["isbn"], first["author"], first["publisher"]) == (
        "9780993172670",
        "Boran, Pat",
        "Orange Crate Books",
    )
    assert (second["author"], second["publisher"]) == (
        "Joyce, James; O'Connor, Nuala",
        "New Island Books",
    )
    assert second["title"] == "The Dead"  # trailing space removed
    assert "note" not in second and "Note: new edition" not in str(second)  # ignored


def test_sets_each_lines_fund_and_location():
    lines = KennysXlsx().parse("KENNYS.xlsx", SAMPLE).lines
    assert [x["fundCode"] for x in lines] == ["WIEL-SUL", "HAUGH-SUL", "", "ASHENR-SUL"]
    assert [x.get("location") for x in lines] == [
        "SAL3-STACKS",
        "GRE-STACKS",
        None,
        None,
    ]


def test_an_unknown_location_is_reported_and_the_default_used():
    result = KennysXlsx().parse("KENNYS.xlsx", SAMPLE)
    assert "location" not in result.lines[3]
    assert any("Line 4" in w and "'MEDIA ROOM'" in w for w in result.warnings)


def test_a_replacement_copy_is_kept_with_a_warning_for_staff_to_decide():
    line = KennysXlsx().parse("KENNYS.xlsx", SAMPLE).lines[2]
    assert line["title"] == "Sweeney as a Girl" and line["price"] == 0
    assert line["warning"].startswith("At no charge (Replacement copy).")


def test_postage_is_a_reminder_and_the_books_subtotal_is_checked():
    result = KennysXlsx().parse("KENNYS.xlsx", SAMPLE)
    assert result.charges == [{"description": "Postage & packaging", "amount": 189.16}]
    assert result.printed_subtotal == 58.3  # 247.46 - 189.16
    assert len(result.lines) == 4  # nothing read from the totals or bank details
    assert result.lines[3]["quantity"] == 2


@pytest.mark.parametrize(
    "cell, parts",
    [
        (
            "9781068213991, Cotter et al. - Revival Press",
            ("9781068213991", "Cotter et al.", "Revival Press"),
        ),
        (
            "9781851323654, McManus, Liz (ed.) - Arlen House ",
            ("9781851323654", "McManus, Liz (ed.)", "Arlen House"),
        ),
        ("9781919526201, Conlon, Cathy", ("9781919526201", "Conlon, Cathy", "")),
        ("Anonymous - Some Press", ("", "Anonymous", "Some Press")),
    ],
)
def test_split_combined(cell, parts):
    assert split_combined(cell) == parts


def test_another_layout_is_refused_with_a_reason():
    wb = Workbook()
    wb.active.append(["Title", "Price"])
    buffer = io.BytesIO()
    wb.save(buffer)
    with pytest.raises(ParseError, match="This is not Kenny's layout"):
        KennysXlsx().parse("KENNYS.xlsx", buffer.getvalue())


def test_is_offered_as_a_vendor_reader():
    result = parse_invoice("KENNYS_INV-1067.xlsx", SAMPLE, parser="kennys-xlsx")
    assert result.parser == "kennys-xlsx" and not result.parts
