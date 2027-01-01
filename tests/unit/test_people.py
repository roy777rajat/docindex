import json
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import family_register as fr  # noqa: E402
from cleandocs_shared.ontology import DOC_TYPES, organization_kind  # noqa: E402
from cleandocs_shared.people import FamilyRegister, find_people  # noqa: E402

REG = FamilyRegister(people=[
    {"code": "P1", "name": "Asha Example", "role": "self", "also_written": ["A. Example", "आशा उदाहरण"]},
    {"code": "P2", "name": "Ravi Example", "role": "spouse"}, {"code": "P3", "name": "Mina Example", "role": "child"}])


def test_full_names_spellings_titles_and_hindi_match():
    f = find_people(REG, ["Mrs. ASHA\nEXAMPLE", "signed A. Example", "नाम: आशा उदाहरण", "nobody here"])
    assert f.mentions == {"P1": [0, 1, 2]} and f.about == ["P1"]           # the only family member found


def test_first_name_counts_only_next_to_the_full_name():
    assert find_people(REG, ["Dear Asha,"]).mentions == {}
    assert find_people(REG, ["Ms Asha Example", "Dear Asha, thank you"]).mentions == {"P1": [0, 1]}


def test_neighbouring_names_are_not_glued_together():
    assert find_people(REG, ["Kumar Asha, Example Traders | Ravi: Example"]).mentions == {}


def test_surname_and_first_name_in_separate_boxes_need_the_model_and_the_words():
    text = "Surname EXAMPLE Given Name(s) MINA Nationality INDIAN"
    assert find_people(REG, [text]).mentions == {}
    f = find_people(REG, [text], ["MINA EXAMPLE"], ["EXAMPLE MINA"])
    assert f.mentions == {"P3": [0]} and f.about == ["P3"]
    assert find_people(REG, ["unrelated"], ["Mina Example"], ["Mina Example"]).mentions == {}     # the model alone is never enough


def test_about_is_the_student_not_the_parent_and_unknown_names_go_to_review():
    f = find_people(REG, ["Mina Example, daughter of Ravi Example"], ["Mina Example", "Ravi Example"], ["Mina Example", "Some Body"])
    assert set(f.mentions) == {"P2", "P3"} and f.about == ["P3"] and f.unmatched == ["Some Body"]
    assert find_people(REG, ["Mina Example, daughter of Ravi Example"]).about == []                # two people and no hint: do not guess


@pytest.mark.parametrize("people", [
    [{"code": "P1", "name": "Asha", "role": "self"}],
    [{"code": "P1", "name": "Asha Example", "role": "boss"}],
    [{"code": "X1", "name": "Asha Example", "role": "self"}],
    [{"code": "P1", "name": "Asha Example", "role": "self", "phone": "1"}],
    [{"code": "P1", "name": "Asha Example", "role": "self", "also_written": ["Asha"]}],
    [{"code": "P1", "name": "Asha Example", "role": "self"}, {"code": "P1", "name": "Ravi Example", "role": "spouse"}],
    [{"code": "P1", "name": "Asha Example", "role": "self", "also_written": ["A Example"]},
     {"code": "P2", "name": "Anil Example", "role": "spouse", "also_written": ["A. Example"]}],
])
def test_bad_or_ambiguous_registers_are_refused(people):
    with pytest.raises(ValidationError):
        FamilyRegister(people=people)


def test_register_file_check_refuses_the_example_and_explains_errors(tmp_path):
    with pytest.raises(SystemExit, match="example names"):
        fr.read(ROOT / "scripts" / "family.example.json")
    f = tmp_path / "f.json"
    f.write_text("{nope", encoding="utf-8")
    with pytest.raises(SystemExit, match="line 1"):
        fr.read(f)
    f.write_text(json.dumps({"people": [{"code": "P1", "name": "Meera Rao", "role": "self"}]}), encoding="utf-8-sig")
    assert "Meera" not in fr.summary(fr.read(f))


def test_register_round_trip_and_vocabulary(registry_table):
    from cleandocs_shared.registry import Registry
    r = Registry(registry_table)
    assert r.get_family() is None
    r.put_family(REG)
    assert r.get_family() == REG
    for t in ("identity_document", "civil_record", "education", "medical", "property", "vehicle", "resume"):
        assert t in DOC_TYPES
    kind = lambda n: organization_kind(n.lower(), n.lower().split())  # noqa: E731
    assert [kind(x) for x in ("HDFC Bank", "Medi Assist Insurance TPA", "JIS College of Engineering", "Kolkata Municipal Corporation", "Apollo Diagnostics", "Foo Ltd")] == \
        ["bank", "insurer", "university", "government", "lab", "company"]


def test_a_letter_wrong_in_the_models_copy_is_forgiven_only_when_the_right_name_is_in_the_text():
    text = ["Name: Mina Example Relation: Daughter Primary Member: Ravi Example"]
    f = find_people(REG, text, [], ["Ravi Example", "Mino Example"])                 # seen live: last letter wrong
    assert f.about == ["P2", "P3"] and f.unmatched == []
    assert find_people(REG, ["Ravi Example"], [], ["Mino Example"]).unmatched == ["Mino Example"]        # Mina is not in this text
    other = find_people(REG, ["Mina Example and her cousin Mino Example"], [], ["Mino Example"])         # a real, different person
    assert other.about == [] and other.unmatched == ["Mino Example"]
