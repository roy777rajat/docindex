import pytest
from pydantic import ValidationError

from cleandocs_shared.graph_privacy import GraphDocument, organization_norm, owner_key, safe_organization, titled_people


@pytest.mark.parametrize("name", ["HDFC Bank Ltd.", "State Bank of India", "Income Tax Department", "LIC", "Infosys Limited", "Tata AIG"])
def test_clear_organisations_pass(name):
    assert safe_organization(name, ["Meera Rao"], "bob")


@pytest.mark.parametrize("name,people,owner", [
    ("Meera Rao", [], "ADMIN"),                          # a person filed as an organisation
    ("Meera Rao Bank", ["Meera Rao"], "ADMIN"),          # a name glued to an organisation word
    ("Rao Hospital", ["Dr Meera Rao"], "ADMIN"),         # the surname alone is enough
    ("Sharma Traders", [], "ADMIN"), ("Gupta Clinic", [], "ADMIN"),
    ("Bob Technologies Ltd", [], "bob"),                 # the owner's own label
    ("HDFC Bank 50100234567", [], "ADMIN"), ("bank@hdfc.example", [], "ADMIN"),
    ("The Bank", [], "ADMIN"), ("Insurance Company Ltd", [], "ADMIN"), ("", [], "ADMIN"), ("X" * 90 + " Ltd", [], "ADMIN"),
])
def test_personal_or_unclear_names_are_refused(name, people, owner):
    assert safe_organization(name, people, owner) is None


def test_spelling_variants_group_and_known_list_extends():
    assert organization_norm("HDFC Bank Ltd.") == organization_norm("The HDFC BANK LIMITED") == "hdfc bank"
    assert safe_organization("Zerodha", [], "bob") is None
    assert safe_organization("Zerodha", [], "bob", frozenset({"zerodha"})) == ("Zerodha", "zerodha")
    assert titled_people("Paid to Smt. Meera Rao by cheque") == ["Meera Rao"]


def test_owner_key_hides_the_label_and_needs_a_real_key():
    a = owner_key("bob", "k" * 32)
    assert a == owner_key("bob", "k" * 32) != owner_key("amy", "k" * 32) and a != owner_key("bob", "j" * 32) and "bob" not in a
    with pytest.raises(ValueError):
        owner_key("bob", "short")


def test_graph_document_refuses_any_extra_field():
    ok = dict(document_id="d", ingestion_id="i", owner_key="0" * 32, doc_type="other", chunks=[], organizations=[])
    GraphDocument(**ok)
    for extra in ({"filename": "x.pdf"}, {"title": "t"}, {"owner": "bob"}, {"doc_type": "Meera Rao"}):
        with pytest.raises(ValidationError):
            GraphDocument(**{**ok, **extra})


def test_grouping_key_ignores_order_and_split_names_need_three_words():
    from cleandocs_shared.graph_privacy import organization_in_text, organization_key
    assert organization_key("University of Technology, West Bengal") == organization_key("West Bengal University of Technology")
    assert organization_key("HDFC Bank Ltd") != organization_key("ICICI Bank Ltd")
    assert organization_in_text("HDFC Bank", "paid to HDFC\nBANK today") == "phrase"
    assert organization_in_text("Bank of India", "India has many a bank") is None          # too short to match on loose words
