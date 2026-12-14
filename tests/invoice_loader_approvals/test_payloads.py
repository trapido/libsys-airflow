import pytest

from libsys_airflow.plugins.invoice_loader_approvals import folio_defaults as d
from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
    build_invoice,
    build_invoice_line,
    build_po,
    build_pol,
    make_id,
)

VENDOR = {
    "id": "vendor-1",
    "code": "BALI",
    "paymentMethod": "EFT",
    "exportToAccounting": True,
}
INVOICE = {
    "vendorInvoiceNo": "2026918",
    "invoiceDate": "2026-04-14",
    "currency": "USD",
    "vendorCode": "BALI",
    "fundCode": "MIDEAST-SUL",
    "selector": "",
}


def _line(**overrides):
    line = {
        "isbn": "978-6-2539-6809-0",
        "title": "Bağdat'ta Kölemen Hâkimiyeti",
        "author": "Süleyman Fâik Bey",
        "publisher": "Çizgi Kitabevi",
        "quantity": "1",
        "price": "15.0",
    }
    line.update(overrides)
    return line


def test_ids_are_stable_and_distinct():
    assert make_id("draft", "po", 0) == make_id("draft", "po", 0)
    assert make_id("draft", "po", 0) != make_id("draft", "po", 1)
    assert make_id("draft", "po", 0) != make_id("draft", "pol", 0)
    assert make_id("draft", "po", 0) != make_id("other-draft", "po", 0)


def test_po_has_required_fields_and_no_po_number():
    po = build_po("po-1", "vendor-1")
    assert po["vendor"] == "vendor-1"
    assert po["orderType"] == "One-Time"
    assert "poNumber" not in po  # FOLIO assigns it
    assert po["acqUnitIds"] == [d.ACQUISITIONS_UNIT_ID]
    assert d.TAG in po["tags"]["tagList"]


def test_several_authors_separated_by_semicolons_become_several_contributors():
    line = _line()
    line["author"] = "Aydın, Meltem;  Aydın, Lokman ; ;Aydın, Meltem"
    pol = build_pol("pol-1", "po-1", line, INVOICE, VENDOR, "fund-1")
    assert pol["contributors"] == [
        {
            "contributor": "Aydın, Meltem",
            "contributorNameTypeId": d.PERSONAL_NAME_TYPE_ID,
        },
        {
            "contributor": "Aydın, Lokman",
            "contributorNameTypeId": d.PERSONAL_NAME_TYPE_ID,
        },
    ]  # a comma stays inside a name; blanks and repeats are dropped


def test_pol_for_new_instance_has_no_instance_id():
    pol = build_pol("pol-1", "po-1", _line(), INVOICE, VENDOR, "fund-1")
    assert "instanceId" not in pol  # FOLIO creates the instance when the order opens
    assert pol["titleOrPackage"] == "Bağdat'ta Kölemen Hâkimiyeti"
    assert pol["physical"] == {
        "createInventory": "Instance, Holding, Item",
        "materialType": d.MATERIAL_TYPE_ID,
        "volumes": [],
    }
    assert pol["details"]["productIds"] == [
        {"productId": "9786253968090", "productIdType": d.ISBN_IDENTIFIER_TYPE_ID}
    ]
    assert pol["contributors"][0]["contributor"] == "Süleyman Fâik Bey"
    assert pol["cost"] == {
        "listUnitPrice": 15.0,
        "currency": "USD",
        "quantityPhysical": 1,
    }
    assert pol["locations"][0]["locationId"] == d.LOCATION_ID
    assert pol["fundDistribution"] == [
        {
            "code": "MIDEAST-SUL",
            "fundId": "fund-1",
            "distributionType": "percentage",
            "value": 100.0,
        }
    ]
    assert pol["vendorDetail"]["referenceNumbers"][0]["refNumber"] == "BALI2026918"
    assert "selector" not in pol


def test_pol_never_names_an_instance_folio_makes_a_new_one():
    pol = build_pol("pol-1", "po-1", _line(), INVOICE, VENDOR, "fund-1")
    assert "instanceId" not in pol


def test_pol_quantity_flows_to_cost_and_location():
    pol = build_pol("p", "o", _line(quantity="3"), INVOICE, VENDOR, "f")
    assert pol["cost"]["quantityPhysical"] == 3
    assert pol["locations"][0]["quantityPhysical"] == 3


def test_pol_omits_optional_fields_when_blank():
    line = _line(isbn="", author="", publisher="")
    pol = build_pol("p", "o", line, {**INVOICE, "selector": "KG"}, VENDOR, "f")
    assert "details" not in pol and "contributors" not in pol and "publisher" not in pol
    assert pol["selector"] == "KG"


def test_line_fund_overrides_invoice_fund():
    pol = build_pol("p", "o", _line(fundCode="ASHENR-SUL"), INVOICE, VENDOR, "f2")
    assert pol["fundDistribution"][0]["code"] == "ASHENR-SUL"


def test_invoice_inherits_vendor_settings():
    body = build_invoice("inv-1", INVOICE, VENDOR)
    assert body["paymentMethod"] == "EFT"
    assert body["exportToAccounting"] is True
    assert body["invoiceDate"] == "2026-04-14T00:00:00.000+00:00"
    assert body["status"] == "Open" and body["source"] == "API"
    assert body["batchGroupId"] == d.BATCH_GROUP_ID


def test_invoice_has_no_adjustments_because_staff_add_tax_in_folio():
    assert "adjustments" not in build_invoice("i", INVOICE, VENDOR)


def test_invoice_line_links_pol_and_rounds_subtotal():
    body = build_invoice_line(
        "il-1", "inv-1", "pol-1", _line(quantity="3", price="10.15"), INVOICE, "fund-1"
    )
    assert body["poLineId"] == "pol-1"
    assert body["subTotal"] == pytest.approx(30.45)
    assert body["quantity"] == 3
    assert body["releaseEncumbrance"] is True
    assert body["description"] == "Bağdat'ta Kölemen Hâkimiyeti"
    assert body["fundDistributions"][0]["fundId"] == "fund-1"


# ---- instance_with_details --------------------------------------------------------


def test_instance_details_fill_only_what_is_empty():
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
        instance_with_details,
    )

    instance = {
        "id": "i-1",
        "_version": 3,
        "publication": [{"publisher": "Set by a cataloguer"}],
        "physicalDescriptions": ["xii, 300 pages"],
        "languages": [],
    }
    line = {
        "publisher": "Kriter",
        "place": "İstanbul",
        "year": "2026",
        "pages": "290",
        "languages": ["tur"],
    }
    updated = instance_with_details(instance, line, {})
    assert updated["publication"] == [
        {
            "publisher": "Set by a cataloguer",  # not overwritten
            "place": "İstanbul",
            "dateOfPublication": "2026",
            "role": "Publication",
        }
    ]
    assert updated["physicalDescriptions"] == ["xii, 300 pages"]  # not overwritten
    assert updated["languages"] == ["tur"]
    assert updated["_version"] == 3  # sent back, for FOLIO's optimistic locking
    assert instance["languages"] == []  # the input is not changed
    assert instance_with_details(updated, line, {}) is None  # nothing left to fill


def test_pages_that_are_not_a_number_are_kept_as_written():
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
        instance_with_details,
    )

    updated = instance_with_details({"id": "i-1"}, {"pages": "2 vols."}, {})
    assert updated["physicalDescriptions"] == ["2 vols."]
    assert "publication" not in updated  # nothing to say about the publication


@pytest.mark.parametrize(
    "pages, sent",
    [
        ("476", "476 pages"),
        (" 62 ", "62 pages"),
        ("xii, 300 p.", "xii, 300 p."),
        ("", ""),
    ],
)
def test_a_number_of_pages_gets_a_space_and_the_word_pages(pages, sent):
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import pages_as_sent

    assert pages_as_sent(pages) == sent


def test_the_statistical_code_and_notes_are_added_once_and_never_repeated():
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
        instance_with_details,
    )

    invoice = {"adminNote1": "Bali", "adminNote2": "SUL/Acquisitions/MONOREC/x"}
    instance = {"id": "i-1", "statisticalCodeIds": [], "administrativeNotes": ["Bali"]}
    updated = instance_with_details(instance, {}, invoice)
    assert updated["statisticalCodeIds"] == [d.STATISTICAL_CODE_ID]
    assert updated["administrativeNotes"] == ["Bali", "SUL/Acquisitions/MONOREC/x"]
    assert instance_with_details(updated, {}, invoice) is None
    # empty notes are not sent
    only_code = instance_with_details({"id": "i-2"}, {}, {"adminNote1": ""})
    assert "administrativeNotes" not in only_code


# ---- one person per name, for every reader -------------------------------------------


@pytest.mark.parametrize(
    "cell, people",
    [
        ("Aydın, Meltem; Aydın, Lokman", ["Aydın, Meltem", "Aydın, Lokman"]),
        ("Yeşilbursa, Behçet Kemal (Ed.)", ["Yeşilbursa, Behçet Kemal"]),
        ("Kılıç, Sadık (Eds.)", ["Kılıç, Sadık"]),
        ("McManus, Liz (ed.)", ["McManus, Liz"]),
        ("Duncan, Adrian, et al.", ["Duncan, Adrian"]),
        ("Cotter et al.", ["Cotter"]),
        ("Sozanský, Jiří a kol.", ["Sozanský, Jiří"]),
        ("Boran, Pat; ; Boran, Pat", ["Boran, Pat"]),  # blanks and repeats dropped
        ("", []),
    ],
)
def test_split_authors_gives_one_clean_person_each(cell, people):
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import split_authors

    assert split_authors(cell) == people


@pytest.mark.parametrize(
    "name, several",
    [
        ("Godwin,O. Odeh,Ejemheare J. Igbodalo,Chinenye N. Chibueze", True),
        ("Simbine, Antonia T. & Chete, Louis N.", True),
        ("Afuye, Omotola Deji and Olubiyi, Olaitan", True),
        ("Simbine, Antonia T.", False),
        ("De Obaldia, Vanessa R.", False),
        ("Bambušek Krejzková, Zuzana", False),
        ("Andrews, Sandra", False),  # "and" inside a word is not a joiner
    ],
)
def test_several_people_in_one_name(name, several):
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import several_people

    assert several_people(name) is several


# ---- rules for every reader: ISBNs without hyphens, names with a capital ------------


@pytest.mark.parametrize(
    "isbn, clean",
    [
        ("978-80-7601-900-3", "9788076019003"),
        ("978‐1‐77615‐071‐7", "9781776150717"),  # the Unicode hyphen
        ("978–0–19–953556–9", "9780199535569"),  # an en dash typed instead
        (" 9786258713626 ", "9786258713626"),
        ("", ""),
        (None, ""),
    ],
)
def test_isbn_without_hyphens(isbn, clean):
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
        isbn_without_hyphens,
    )

    assert isbn_without_hyphens(isbn) == clean


@pytest.mark.parametrize(
    "name, capitalized",
    [
        ("van der Watt, Jan", "Van der Watt, Jan"),  # only the first letter changes
        ("de Obaldia, Vanessa R.", "De Obaldia, Vanessa R."),
        ("ʻabd al-Rahman", "ʻAbd al-Rahman"),  # the first letter, after punctuation
        ("çelik, Yakup", "Çelik, Yakup"),
        # the first name too
        ("Oluwafemi, ilesanmi B", "Oluwafemi, Ilesanmi B"),
        (
            "van der Watt, jan pieter",
            "Van der Watt, Jan pieter",
        ),  # only its first letter
        ("watt, Jan", "Watt, Jan"),
        ("Federal ministry of finance", "Federal ministry of finance"),  # no comma
    ],
)
def test_each_authors_first_letter_is_a_capital(name, capitalized):
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import split_authors

    assert split_authors(name) == [capitalized]
    assert split_authors(f"{name}; van Dyke, Ann") == [capitalized, "Van Dyke, Ann"]


# ---- the vendor title number --------------------------------------------------------------


@pytest.mark.parametrize(
    "code, title_number",
    [
        ("BALI-SUL", "BALI256991"),
        ("CLARKES-sul", "CLARKES256991"),
        ("KEMCO", "KEMCO256991"),
    ],
)
def test_the_vendor_title_number_is_the_vendor_code_without_sul_and_the_po_number(
    code, title_number
):
    from libsys_airflow.plugins.invoice_loader_approvals.payloads import (
        vendor_title_number,
    )

    assert vendor_title_number({"code": code}, "256991") == title_number


def test_an_order_with_an_invoice_has_both_reference_numbers():
    vendor = {**VENDOR, "code": "BALI-SUL"}
    pol = build_pol(
        "pol-1", "po-1", _line(), INVOICE, vendor, "fund-1", po_number="256991"
    )
    assert pol["vendorDetail"]["referenceNumbers"] == [
        {"refNumber": "BALI256991", "refNumberType": "Vendor title number"},
        {"refNumber": "BALI-SUL2026918", "refNumberType": "Vendor internal number"},
    ]


def test_an_order_without_an_invoice_still_has_the_vendor_title_number():
    vendor = {**VENDOR, "code": "BALI-SUL"}
    no_invoice = {**INVOICE, "vendorInvoiceNo": ""}
    pol = build_pol(
        "pol-1", "po-1", _line(), no_invoice, vendor, "fund-1", po_number="256991"
    )
    assert pol["vendorDetail"]["referenceNumbers"] == [
        {"refNumber": "BALI256991", "refNumberType": "Vendor title number"}
    ]
