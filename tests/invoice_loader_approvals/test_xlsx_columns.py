import io

import pytest

from openpyxl import Workbook

from libsys_airflow.plugins.invoice_loader_approvals.parsers.base import ParseError
from libsys_airflow.plugins.invoice_loader_approvals.parsers.xlsx_columns import (
    XlsxColumns,
)


def _xlsx(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


BALI = [
    ["No", "Author(s)", "Title", "Publisher", "ISBN", "Price"],
    [1, "Sezer, Cemal", "Esir Yunanlar", "Kriter", 9786258535112, 25],
    [],
    [2, "Karasu, Doğan", "Çewlig I", "Nas", "978-9944-22173-3", 50.5],
]


def test_parses_bali_style_columns():
    contents = _xlsx(BALI)
    parser = XlsxColumns()
    result = parser.parse("list.xlsx", contents)

    assert result.parser == "xlsx-columns"
    assert (
        result.invoice["vendorInvoiceNo"] == ""
    )  # not in this format; the user fills it in
    assert result.charges == []
    assert len(result.lines) == 2
    assert result.lines[0] == {
        "isbn": "9786258535112",  # a number cell, read back as text
        "title": "Esir Yunanlar",
        "author": "Sezer, Cemal",
        "publisher": "Kriter",
        "quantity": 1,
        "price": 25.0,
    }
    assert result.lines[1]["isbn"] == "978-9944-22173-3"


def test_finds_the_header_below_a_title_block():
    contents = _xlsx(
        [
            ["Vendor X"],
            [],
            ["Title", "ISBN", "Qty", "Price"],
            ["A Book", "9780000000002", 3, 4],
        ]
    )
    assert XlsxColumns().parse("x.xlsx", contents).lines[0]["quantity"] == 3


@pytest.mark.parametrize(
    "header, reason",
    [
        (["ISBN", "Title"], "It needs a Title and a Price column"),  # no price column
        (
            ["ISBN", "ISBN2", "Title", "Price in USD"],
            "It needs a Title and a Price column",
        ),
        # Kenny's combined cell: the ISBNs would be lost
        (["ISBN / Author / Publisher", "Title", "Price"], "not a plain ISBN column"),
        # Hogarth: two columns both called ISBN
        (["ISBN", "ISBN", "Title", "Price"], "'ISBN' appears more than once"),
    ],
)
def test_layouts_it_cannot_read_correctly_are_refused(header, reason):
    contents = _xlsx([header, ["9780000000002", "A Book", "x", "4"]])
    parser = XlsxColumns()
    with pytest.raises(ParseError, match=reason) as refused:
        parser.parse("v.xlsx", contents)
    # every refusal tells staff which headers to use
    assert "Required: Title, Price. Optional: ISBN, Author or Author(s)," in str(
        refused.value
    )


def test_isbn_is_an_optional_column():
    contents = _xlsx([["Title", "Price"], ["A Book", 12]])
    parser = XlsxColumns()
    (line,) = parser.parse("list.xlsx", contents).lines
    assert line["isbn"] == "" and line["title"] == "A Book" and line["price"] == 12.0


@pytest.mark.parametrize("header", ["Author", "Author(s)", "AUTHOR(S)", "Authors"])
def test_author_can_be_written_several_ways(header):
    contents = _xlsx([["Title", "Price", header], ["A Book", 12, "Sezer, Cemal"]])
    assert XlsxColumns().parse("x.xlsx", contents).lines[0]["author"] == "Sezer, Cemal"


@pytest.mark.parametrize("header", ["Place", "Location"])
def test_place_can_be_written_as_place_or_as_bali_writes_it(header):
    contents = _xlsx([["Title", "Price", header], ["A Book", 12, "Konya"]])
    assert XlsxColumns().parse("x.xlsx", contents).lines[0]["place"] == "Konya"


def test_the_column_guide_lists_what_staff_are_told():
    from libsys_airflow.plugins.invoice_loader_approvals.parsers.xlsx_columns import (
        column_guide,
    )

    guide = column_guide()
    assert [g["headers"] for g in guide] == [
        ["Title"],
        ["Price"],
        ["ISBN"],
        ["Author", "Author(s)"],
        ["Publisher"],
        ["Place"],
        ["Year"],
        ["Pages"],
        ["Language"],
        ["Quantity", "Qty"],
    ]
    assert [g["headers"][0] for g in guide if g["required"]] == ["Title", "Price"]


def test_not_an_excel_file():
    parser = XlsxColumns()
    with pytest.raises(ParseError, match="Could not read"):
        parser.parse("bad.xlsx", b"not a zip")


def test_a_header_with_no_lines_is_an_error():
    with pytest.raises(ParseError, match="no invoice lines"):
        XlsxColumns().parse("x.xlsx", _xlsx([["Title", "ISBN", "Price"]]))


# ---- placeholders, odd spaces, and the columns for the new instance -----------------


BALI_DETAILS = [
    [
        "No",
        "Author(s)",
        "Title",
        "Publisher",
        "ISBN",
        "Price",
        "Location",
        "Year",
        "Pages",
        "Language",
        "Subject",
        "Comments",
    ],
    [
        1,
        "Sezer, Cemal",
        "Esir\xa0Yunanlar ",
        "Kriter",
        9786258535112,
        25,
        "İstanbul",
        2026,
        290,
        "Turkish",
        "Ottoman History",
        "n/a",
    ],
    [
        2,
        "n/a",
        "Almanac 2025",
        "AA Kitap",
        "n/a",
        100,
        "Ankara",
        2026,
        "n/a",
        "English",
        "Yearbooks",
        "HC",
    ],
    [
        3,
        "Karasu, Doğan",
        "Çewlig I",
        "N/A",
        9789944221733,
        50,
        "n/a",
        "n/a",
        476,
        "Klingon",
        "",
        "",
    ],
]


def test_reads_place_year_pages_and_language_when_the_columns_exist():
    result = XlsxColumns().parse("list.xlsx", _xlsx(BALI_DETAILS))
    first = result.lines[0]
    assert first["place"] == "İstanbul"
    assert first["year"] == "2026"
    assert first["pages"] == "290"
    assert first["languages"] == ["tur"]  # the MARC codes FOLIO keeps
    assert "subject" not in first and "comments" not in first


def test_n_a_cells_are_empty():
    lines = XlsxColumns().parse("list.xlsx", _xlsx(BALI_DETAILS)).lines
    assert lines[1]["author"] == ""
    assert lines[1]["isbn"] == ""  # simply empty: not reported as an invalid ISBN
    assert lines[1]["pages"] == ""
    assert lines[2]["publisher"] == ""  # case does not matter
    assert lines[2]["place"] == "" and lines[2]["year"] == ""


def test_non_breaking_spaces_become_normal_spaces():
    lines = XlsxColumns().parse("list.xlsx", _xlsx(BALI_DETAILS)).lines
    assert lines[0]["title"] == "Esir Yunanlar"


def test_an_unknown_language_is_reported_and_left_out():
    result = XlsxColumns().parse("list.xlsx", _xlsx(BALI_DETAILS))
    assert result.lines[2]["languages"] == []
    assert any("'Klingon'" in w and "Line(s) 3" in w for w in result.warnings)


def test_without_those_columns_the_lines_have_no_such_fields():
    lines = XlsxColumns().parse("list.xlsx", _xlsx(BALI)).lines
    assert not {"place", "year", "pages", "languages"} & lines[0].keys()


@pytest.mark.parametrize(
    "cell, codes, unknown",
    [
        ("Turkish, English", ["tur", "eng"], []),
        ("Turkish, English, Farsi", ["tur", "eng", "per"], []),
        ("Turkish and Ottoman Turkish", ["tur", "ota"], []),
        ("Turkish / English; Turkish", ["tur", "eng"], []),
        ("Turkish, Klingon", ["tur"], ["Klingon"]),
        ("", [], []),
    ],
)
def test_a_book_can_be_in_several_languages(cell, codes, unknown):
    from libsys_airflow.plugins.invoice_loader_approvals.parsers.languages import (
        language_codes,
    )

    assert language_codes(cell) == (codes, unknown)
