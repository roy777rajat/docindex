"""Family document ontology (docs/ontology.md): the closed vocabularies every service uses. Change the document first, then this file."""
from __future__ import annotations

ONTOLOGY_VERSION = "1.0"

# doc_type -> subtypes. Both are closed lists and search filters.
DOC_TYPES: dict[str, tuple[str, ...]] = {
    "identity_document": ("passport", "pan_card", "aadhaar_card", "voter_id", "driving_licence", "visa", "residence_permit", "ration_card"),
    "civil_record": ("birth_certificate", "death_certificate", "marriage_certificate"),
    "education": ("marksheet", "result", "certificate", "admit_card", "fee_receipt"),
    "medical": ("blood_test", "xray_report", "scan_report", "prescription", "discharge_summary", "vaccination", "other_report"),
    "insurance": ("policy", "member_card", "claim", "premium_receipt"),
    "bank_document": ("statement", "cheque", "passbook", "loan"),
    "tax_document": ("income_tax", "property_tax", "form16", "tax_challan"),
    "property": ("deed", "agreement", "mutation", "plan"),
    "vehicle": ("registration", "pollution", "traffic_challan", "service"),
    "employment": ("offer", "payslip", "release_letter", "service_certificate"),
    "resume": (),
    "invoice": ("purchase", "service", "utility_bill", "rent"),
    "receipt": ("purchase", "service", "utility_bill", "rent"),
    "contract": (), "report": (), "correspondence": (), "form": (), "other": (),
}
SUBTYPES = frozenset(s for v in DOC_TYPES.values() for s in v)

ABOUT_ROLES = {"education": "student", "medical": "patient", "insurance": "member", "employment": "employee", "resume": "candidate",
               "invoice": "buyer", "receipt": "buyer", "tax_document": "payer"}   # everything else: holder
FAMILY_ROLES = ("self", "spouse", "child", "parent", "sibling", "grandparent", "grandchild", "other")
ASSET_KINDS = ("house", "flat", "land", "vehicle")

ORG_KINDS = ("bank", "insurer", "hospital", "lab", "school", "university", "government", "utility", "seller", "company", "other")
# first match wins, so the specific words come before the general ones
_KIND_WORDS = (
    ("insurer", "insurance assurance tpa"), ("bank", "bank"),
    ("hospital", "hospital healthcare"), ("lab", "laboratory laboratories diagnostics"),
    ("university", "university college institute polytechnic"), ("school", "school vidyalaya academy"),
    ("government", "ministry department municipality municipal panchayat government authority commission council embassy consulate registrar board"),
    ("utility", "telecom electricity"), ("company", "ltd limited inc llc llp plc corp corporation technologies airlines"),
)
# short name -> (full name, kind). Only names with one clear meaning: KMC or HDFC alone are ambiguous and stay as written.
ORG_ALIASES: dict[str, tuple[str, str]] = {
    "tcs": ("Tata Consultancy Services", "company"), "sbi": ("State Bank of India", "bank"), "pnb": ("Punjab National Bank", "bank"),
    "lic": ("Life Insurance Corporation of India", "insurer"), "wbut": ("West Bengal University of Technology", "university"),
    "uidai": ("Unique Identification Authority of India", "government"), "epfo": ("Employees Provident Fund Organisation", "government"),
    "cbse": ("Central Board of Secondary Education", "government"), "bsnl": ("Bharat Sanchar Nigam Limited", "utility"),
}
_KNOWN_KINDS = {"tata consultancy services": "company", "infosys": "company", "wipro": "company", "tata aig": "insurer", "bajaj allianz": "insurer",
                "star health": "insurer", "amazon": "seller", "flipkart": "seller", "google": "company", "microsoft": "company"}


def about_role(doc_type: str) -> str:
    return ABOUT_ROLES.get(doc_type, "holder")


def valid_subtype(doc_type: str, subtype: object) -> str | None:
    return subtype if isinstance(subtype, str) and subtype in DOC_TYPES.get(doc_type, ()) else None


def organization_kind(norm: str, tokens: list[str]) -> str:
    """`norm` is the name without legal suffix; `tokens` are all its words."""
    if norm in ORG_ALIASES:
        return ORG_ALIASES[norm][1]
    if norm in _KNOWN_KINDS:
        return _KNOWN_KINDS[norm]
    have = set(tokens)
    return next((kind for kind, words in _KIND_WORDS if have & set(words.split())), "other")
