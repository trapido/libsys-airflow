import threading
import time

import pytest

from libsys_airflow.plugins.invoice_loader_approvals import choices


class FakeClient:
    """Only folio_get_all, which is all choices.py uses."""

    def __init__(self, orgs, funds, codes=None, code_types=None):
        self.orgs, self.funds, self.calls = orgs, funds, []
        self.codes = CODES if codes is None else codes
        self.code_types = CODE_TYPES if code_types is None else code_types

    def folio_get_all(self, path, key, **kwargs):
        self.calls.append(path)
        yield from {
            "organizations": self.orgs,
            "funds": self.funds,
            "statisticalCodes": self.codes,
            "statisticalCodeTypes": self.code_types,
        }[key]


ORGS = [
    {"code": "hogarth-sul", "name": "Hogarth", "isVendor": True, "status": "Active"},
    {"code": "BALI-SUL", "name": "Bali Books", "isVendor": True, "status": "Active"},
    {"code": "KEMCO", "name": "No suffix", "isVendor": True, "status": "Active"},
    {"code": "SULPHUR", "name": "Not a suffix", "isVendor": True, "status": "Active"},
    {"code": "OLD-SUL", "name": "Closed", "isVendor": True, "status": "Inactive"},
    {"code": "LIBR-SUL", "name": "Not a vendor", "isVendor": False, "status": "Active"},
    {"name": "No code", "isVendor": True, "status": "Active"},
]
CODE_TYPES = [{"id": "t-inst", "name": "Instance"}, {"id": "t-arl", "name": "ARL"}]
CODES = [
    {
        "id": "c-vr",
        "code": "SULACQ - VR",
        "name": "SULACQ - vendor record",
        "statisticalCodeTypeId": "t-inst",
    },
    {"id": "c-arl", "code": "arl1", "name": "", "statisticalCodeTypeId": "t-arl"},
    {
        "id": "c-bc",
        "code": "SULACQ - BC",
        "name": "SULACQ - bulk",
        "statisticalCodeTypeId": "t-inst",
    },
]
FUNDS = [
    {"code": "MIDEAST-SUL", "name": "Middle East", "fundStatus": "Active"},
    {"code": "FROZEN-SUL", "name": "Frozen", "fundStatus": "Frozen"},
    {"code": "ashenr-sul", "name": "Asia", "fundStatus": "Active"},
    {"code": "MIDEAST-SUL-OLD", "name": "Retired", "fundStatus": "Active"},
    {"code": "GENERAL", "name": "No suffix", "fundStatus": "Active"},
    {"name": "No code", "fundStatus": "Active"},
]


@pytest.fixture(autouse=True)
def fresh_cache():
    choices.clear_cache()
    yield
    choices.clear_cache()


def _held_back(client):
    """A get_client that does not answer until `release` is set, then gives `client`."""
    release = threading.Event()

    def get_client():
        release.wait(5)
        return client

    return get_client, release


def _load(client):
    """Loads the lists the way the background thread does, and waits for it."""
    choices._refresh(lambda: client)
    return choices.load_choices(lambda: client)


def test_only_active_sul_vendors_and_funds_are_offered_sorted_by_code():
    found = _load(FakeClient(ORGS, FUNDS))
    # "KEMCO", "SULPHUR", "GENERAL" and "MIDEAST-SUL-OLD" do not END in -SUL.
    assert [v["code"] for v in found["vendors"]] == ["BALI-SUL", "hogarth-sul"]
    assert [f["code"] for f in found["funds"]] == ["ashenr-sul", "MIDEAST-SUL"]
    assert found["problem"] == ""
    assert found["vendors"][0] == {"code": "BALI-SUL", "name": "Bali Books"}


def test_a_page_never_waits_for_folio():
    get_client, release = _held_back(
        FakeClient(ORGS, FUNDS)
    )  # FOLIO that does not answer
    started = time.time()
    found = choices.load_choices(get_client)
    assert time.time() - started < 0.5  # returned at once
    release.set()
    assert found["vendors"] == [] and found["funds"] == []
    assert "still loading" in found["problem"]
    assert "Type the code instead" in found["problem"]


def test_the_lists_appear_once_the_background_load_finishes():
    client = FakeClient(ORGS, FUNDS)
    thread = choices.warm_choices(lambda: client)
    thread.join(5)
    assert choices.load_choices(lambda: client)["vendors"]


def test_a_good_answer_is_reused_so_folio_is_asked_once():
    client = FakeClient(ORGS, FUNDS)
    _load(client)
    assert choices.warm_choices(lambda: client) is None  # fresh: nothing to start
    choices.load_choices(lambda: client)
    assert client.calls == [
        "/organizations/organizations",
        "/finance/funds",
        "/statistical-code-types",
        "/statistical-codes",
    ]


def test_only_instance_statistical_codes_are_offered_in_code_order():
    codes = _load(FakeClient(ORGS, FUNDS))["statisticalCodes"]
    assert [c["code"] for c in codes] == [
        "SULACQ - BC",
        "SULACQ - VR",
    ]  # not arl1 (ARL)


def test_statistical_codes_failing_to_load_leave_vendors_and_funds_working():
    class NoCodes(FakeClient):
        def folio_get_all(self, path, key, **kwargs):
            if key.startswith("statisticalCode"):
                raise RuntimeError("Access Denied")
            yield from super().folio_get_all(path, key, **kwargs)

    lists = _load(NoCodes(ORGS, FUNDS))
    assert lists["vendors"] and lists["funds"] and lists["statisticalCodes"] == []


class GatedClient(FakeClient):
    """Answers only once `gate` is set, so a test can look at the page before it does."""

    def __init__(self, orgs, funds):
        super().__init__(orgs, funds)
        self.gate = threading.Event()

    def folio_get_all(self, path, key, **kwargs):
        self.gate.wait(5)
        yield from super().folio_get_all(path, key, **kwargs)


def test_an_old_list_is_still_shown_while_a_new_one_loads(monkeypatch):
    _load(FakeClient(ORGS, FUNDS))
    monkeypatch.setattr(choices, "CACHE_SECONDS", -1)  # everything counts as old

    newer = GatedClient([ORGS[1]], FUNDS)  # holds its answer back
    found = choices.load_choices(lambda: newer)  # starts a refresh, does not wait
    assert [v["code"] for v in found["vendors"]] == [
        "BALI-SUL",
        "hogarth-sul",
    ]  # the old list

    newer.gate.set()  # now the refresh can finish
    deadline = time.time() + 5
    while time.time() < deadline:
        monkeypatch.setattr(choices, "CACHE_SECONDS", 600)
        vendors = choices.load_choices(lambda: newer)["vendors"]
        if [v["code"] for v in vendors] == ["BALI-SUL"]:
            break
        time.sleep(0.05)
    assert [v["code"] for v in vendors] == ["BALI-SUL"]  # the new list took over


def test_a_second_visit_does_not_start_a_second_load_while_one_is_running():
    get_client, release = _held_back(FakeClient(ORGS, FUNDS))
    first = choices.warm_choices(get_client)
    assert first is not None
    assert choices.warm_choices(lambda: FakeClient(ORGS, FUNDS)) is None
    release.set()
    first.join(5)


def test_a_load_that_hangs_is_given_up_on_after_the_timeout(monkeypatch):
    monkeypatch.setattr(choices, "FETCH_TIMEOUT", 0.1)
    stuck_client, release = _held_back(FakeClient(ORGS, FUNDS))
    first = choices.warm_choices(stuck_client)
    time.sleep(0.2)

    working = FakeClient(ORGS, FUNDS)
    second = choices.warm_choices(lambda: working)  # a fresh attempt is allowed
    assert second is not None
    second.join(5)
    release.set()
    first.join(5)
    assert choices.load_choices(lambda: working)["vendors"]


def test_a_load_that_was_given_up_on_cannot_overwrite_a_newer_answer(monkeypatch):
    monkeypatch.setattr(choices, "FETCH_TIMEOUT", 0.1)
    slow_client, release = _held_back(FakeClient([ORGS[1]], FUNDS))  # only BALI
    first = choices.warm_choices(slow_client)
    time.sleep(0.2)

    second = choices.warm_choices(lambda: FakeClient(ORGS, FUNDS))  # both vendors
    second.join(5)
    release.set()  # the abandoned load now finishes, late, with different data
    first.join(5)

    codes = [v["code"] for v in choices.load_choices(lambda: None)["vendors"]]
    assert codes == ["BALI-SUL", "hogarth-sul"]  # the newer answer survived


def test_a_slow_load_still_delivers_its_answer_after_the_timeout(monkeypatch):
    # Reading every vendor can take longer than FETCH_TIMEOUT. A retry starts, but the
    # first answer must still be used when it arrives, or the lists never appear.
    monkeypatch.setattr(choices, "FETCH_TIMEOUT", 0.1)
    slow_first, release_first = _held_back(FakeClient(ORGS, FUNDS))
    first = choices.warm_choices(slow_first)
    time.sleep(0.2)
    slow_second, release_second = _held_back(FakeClient(ORGS, FUNDS))
    second = choices.warm_choices(slow_second)  # the retry, also slow
    assert second is not None

    release_first.set()
    first.join(5)
    assert choices.load_choices(lambda: None)["vendors"]  # the late answer was kept

    release_second.set()
    second.join(5)
    assert choices.load_choices(lambda: None)["vendors"]


def test_clearing_the_cache_also_silences_a_load_that_is_still_running():
    get_client, release = _held_back(FakeClient(ORGS, FUNDS))
    thread = choices.warm_choices(get_client)
    choices.clear_cache()
    release.set()
    thread.join(5)
    assert choices._state["value"] is None  # its result was dropped


def test_a_failure_gives_empty_lists_and_a_reason():
    def broken():
        raise RuntimeError("login failed")

    choices._refresh(broken)
    found = choices.load_choices(broken)
    assert found["vendors"] == [] and found["funds"] == []
    assert "could not be loaded" in found["problem"]


def test_after_a_failure_folio_is_left_alone_for_a_while_then_tried_again(monkeypatch):
    attempts = []

    def broken():
        attempts.append(1)
        raise RuntimeError("login failed")

    choices._refresh(broken)
    assert attempts == [1]
    assert choices.warm_choices(broken) is None  # resting: no retry storm
    assert choices.load_choices(broken)["problem"]
    assert attempts == [1]

    monkeypatch.setattr(choices, "RETRY_AFTER", 0)
    thread = choices.warm_choices(broken)  # the rest is over
    thread.join(5)
    assert attempts == [1, 1]


def test_nothing_ending_in_sul_means_both_boxes_fall_back_to_text():
    other = [{"code": "KEMCO", "isVendor": True, "status": "Active"}]
    found = _load(FakeClient(other, [{"code": "GENERAL"}]))
    assert found["vendors"] == [] and found["funds"] == []
    assert "ending in -SUL" in found["problem"]


def test_one_empty_list_does_not_switch_off_the_other():
    no_sul_vendors = [{"code": "KEMCO", "isVendor": True, "status": "Active"}]
    found = _load(FakeClient(no_sul_vendors, FUNDS))
    assert found["vendors"] == []
    assert [f["code"] for f in found["funds"]] == ["ashenr-sul", "MIDEAST-SUL"]
    assert "No vendors with a code ending in -SUL" in found["problem"]

    choices.clear_cache()
    found = _load(FakeClient(ORGS, [{"code": "GENERAL"}]))
    assert found["vendors"] and found["funds"] == []
    assert "No funds with a code ending in -SUL" in found["problem"]


# ---- searching, for the vendor and fund boxes ----------------------------------------

THOUSANDS = [
    {"code": f"V{n:04d}-SUL", "name": f"Vendor number {n}"} for n in range(2739)
]
SOME = [
    {"code": "BALI-SUL", "name": "Bali Books"},
    {"code": "BALI-ARCHIVE-SUL", "name": "Bali Archive"},
    {"code": "KEMCO-SUL", "name": "Kemco Co"},
    {"code": "CLARKES-SUL", "name": "Clarke's Bookshop"},
    {"code": "AB-SUL", "name": "Bali connected"},
    {"code": "HOGARTH-SUL", "name": "Hogarth"},
]


def _codes(found):
    return [item["code"] for item in found]


def test_a_search_never_returns_more_than_fifteen_of_thousands():
    assert len(choices.search(THOUSANDS, "vendor")) == 15
    assert len(choices.search(THOUSANDS, "")) == 15
    assert _codes(choices.search(THOUSANDS, "V2738")) == ["V2738-SUL"]


def test_a_search_matches_the_code_or_the_name_in_any_capitalisation():
    assert "CLARKES-SUL" in _codes(choices.search(SOME, "clarke"))  # code
    assert "CLARKES-SUL" in _codes(choices.search(SOME, "BOOKSHOP"))  # name


def test_the_best_matches_come_first():
    # "bali": a code that is exactly it or starts with it, before a name that merely has it
    assert _codes(choices.search(SOME, "bali")) == [
        "BALI-SUL",
        "BALI-ARCHIVE-SUL",
        "AB-SUL",
    ]


def test_every_word_typed_must_match():
    assert _codes(choices.search(SOME, "bali archive")) == ["BALI-ARCHIVE-SUL"]
    assert choices.search(SOME, "bali hogarth") == []


def test_a_search_with_no_match_is_simply_empty():
    assert choices.search(SOME, "zzz") == []
    assert choices.search([], "bali") == []


def test_a_blank_search_gives_the_first_few_in_order():
    assert _codes(choices.search(SOME, "  ", limit=2)) == [
        "BALI-SUL",
        "BALI-ARCHIVE-SUL",
    ]


# ---- suggesting the vendor from the file ---------------------------------------------


def test_the_file_name_suggests_its_vendor():
    assert _codes(choices.suggest_vendors(["BALI_2026917_2026918"], SOME)) == [
        "BALI-SUL",
        "BALI-ARCHIVE-SUL",
    ]
    assert _codes(choices.suggest_vendors(["KEMCO_10Feb26"], SOME)) == ["KEMCO-SUL"]
    assert _codes(choices.suggest_vendors(["HOGARTH_INVOICES_809936"], SOME)) == [
        "HOGARTH-SUL"
    ]


def test_the_vendor_name_the_pdf_reader_found_suggests_a_vendor_too():
    assert _codes(
        choices.suggest_vendors(["x", "Clarke's Bookshop (Cape Town)"], SOME)
    ) == ["CLARKES-SUL"]


def test_a_file_that_names_no_vendor_suggests_nothing():
    assert (
        choices.suggest_vendors(["Stanford_Blanket_Inv__2026-334_DETAILS"], SOME) == []
    )
    assert choices.suggest_vendors(["invoice", ""], SOME) == []
    assert choices.suggest_vendors([], SOME) == []


def test_a_vendor_with_a_very_short_code_is_never_suggested_by_accident():
    # "AB-SUL" must not match every file name that starts with "ab"
    assert "AB-SUL" not in _codes(choices.suggest_vendors(["abstract_list"], SOME))


def test_at_most_three_suggestions_the_closest_first():
    many = [{"code": f"BALI{x}-SUL", "name": "x"} for x in "ABCDE"] + [
        {"code": "BALI-SUL", "name": "Bali"}
    ]
    found = _codes(choices.suggest_vendors(["BALI_2026"], many))
    assert len(found) == 3 and found[0] == "BALI-SUL"  # the exact one leads
