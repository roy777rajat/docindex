# Family document ontology v1.0

[Back to the handbook index](README.md)

Agreed 2027-01-01. Step 11A (section 11) is live since 2027-01-01. Code: `shared/cleandocs_shared/ontology.py`, `people.py`.

One standard format for what we take from every family document, whatever its layout. Names follow [schema.org](https://schema.org) where it has a fitting term.
This repo is public: never write a real name, address or document number in this file. Examples use made-up data.

## 1. Decisions
| # | Decision | Date |
|---|---|---|
| 1 | Neo4j holds a person **code and real name**, for family members on the register only. Replaces the earlier rule "no personal names in Neo4j" | 2027-01-01 |
| 2 | **Every family member may see every document.** `owner` only records who uploaded it. There is **one shared family login**, never public access | 2027-01-01 |
| 3 | ID, account, policy and phone numbers, dates of birth, addresses, amounts, marks, test results and diagnoses stay out of Neo4j | 2027-01-01 |

Known effect of decision 1: Neo4j Aura, which is outside the AWS account, will show that a named person has, for example, a blood test from a given lab and year.
It will not show the result.

## 2. Nodes
| Node | Properties | schema.org |
|---|---|---|
| `Document` | document id, type, subtype, year, language, file kind | `DigitalDocument` |
| `Chunk` | chunk id, position, pages | - |
| `Person` | code (`P1`), name, family role (self, spouse, child, parent, sibling, other) | `Person` |
| `Organization` | name, grouping key, kind (section 5) | `Organization` |
| `Asset` | code (`A1`), kind (house, flat, land, vehicle), short label | `Place`, `Vehicle` |
| `Reference` | kind (invoice, challan, policy, registration, roll number), keyed hash, never the number | `identifier` |

## 3. Links
| Link | From -> to | Properties | Meaning |
|---|---|---|---|
| `PART_OF` | Chunk -> Document | | text belongs to file |
| `EXTRACTED_FROM` | Document -> Document | | file came from a ZIP |
| `ABOUT` | Document -> Person | role: student, patient, holder, member, buyer, payer, employee, candidate | whom the document concerns; can be several |
| `MENTIONS` | Chunk -> Person or Organization | | named on that page or passage |
| `ISSUED_BY` | Document -> Organization | | who produced it |
| `CONCERNS` | Document -> Asset | | property or vehicle |
| `HAS_REFERENCE` | Document -> Reference | | two documents with the same number meet here |
| `STUDIED_AT` | Person -> Organization | source document id | from education documents and resumes |
| `WORKED_AT` | Person -> Organization | source document id | from employment documents and resumes |

`ABOUT` is per document, `MENTIONS` per chunk. Both are needed: one insurance PDF can hold one card per family member, each on its own page.
"Employer" is a link (`WORKED_AT`), not a kind of organisation: the same company can also be a seller.

## 4. Document types
`doc_type` stays a short closed list (it is also a search filter). `doc_subtype` gives the detail.

| doc_type | Subtypes | ABOUT role | ISSUED_BY | Other links | Facts kept in S3 |
|---|---|---|---|---|---|
| `education` (new) | marksheet, result, certificate, admit_card, fee_receipt | student | school, university | STUDIED_AT, roll number | subjects, marks, grade, year |
| `medical` (new) | blood_test, xray_report, scan_report, prescription, discharge_summary, vaccination, other_report | patient | lab, hospital | | test, value, unit, normal range, report date |
| `insurance` | policy, member_card, claim, premium_receipt | holder, member | insurer | policy number | cover, valid from and to, premium |
| `invoice`, `receipt` | purchase, service, utility_bill, rent | buyer | seller, utility | invoice number, asset | items, total, tax, due date |
| `tax_document` | income_tax, property_tax, form16, tax_challan | payer | government | challan number, asset | period, amount, paid date |
| `property` (new) | deed, agreement, mutation, plan | holder | government | registration number, asset | dates, area |
| `vehicle` (new) | registration, pollution, traffic_challan, service | holder | government, seller | challan number, asset | dates, amount |
| `employment` | offer, payslip, release_letter, service_certificate | employee | company | WORKED_AT | dates, designation |
| `resume` (new) | - | candidate | none | STUDIED_AT, WORKED_AT | skills, periods |
| `bank_document` | statement, cheque, passbook, loan | holder | bank | | period |
| `identity_document` | passport, pan_card, aadhaar_card, voter_id, driving_licence, visa, residence_permit, ration_card | holder | government | | expiry date |
| `civil_record` (new) | birth_certificate, death_certificate, marriage_certificate | holder | government | | event date |
| `contract`, `correspondence`, `form`, `report`, `other` | - | if clear | if clear | | - |

A challan goes by what it pays for: tax -> `tax_document`, traffic fine -> `vehicle`, fees -> `education`.

## 5. Organisation kinds
bank, insurer, hospital, lab, school, university, government, utility, seller, company, other.
Short names come from a list kept with the code (`TCS` = `Tata Consultancy Services`). Organisations are shared by the whole family, not split by uploader.

## 6. Family register
The only source of `Person` and `Asset` nodes. You write it once in `secrets\family.json` (git-ignored); a script loads it into DynamoDB. Example with made-up data:
```json
{"people": [{"code": "P1", "name": "Asha Example", "role": "self", "also_written": ["A. Example", "Mrs Asha Example"]},
            {"code": "P2", "name": "Ravi Example", "role": "spouse", "also_written": []}],
 "assets": [{"code": "A1", "kind": "flat", "label": "Main flat", "recognise_by": ["HOLDING-0000"]}]}
```
Matching rules:
1. Ignore titles, capitals and punctuation. Hindi and Bengali spellings work if you list them.
2. A full name or a listed spelling matches, in the order you wrote it. List "Example Asha" too if documents print the surname first. A first name alone counts only if the same document also has that person's full name.
3. If two people fit, or nobody does, link nobody. If the document is about that unknown person, the name goes to `family-review`, and you decide.
4. Doctors, teachers, officials and other signatories are never added.
5. If the model copies a family name with a wrong letter, it still counts, but only when the correct name is in the text and the wrong one is not.
6. A longer name that starts with a listed name ("Asha Example Kumar") is read as the listed person. Use full names as printed.
7. `recognise_by` values are compared inside AWS and are not sent to Neo4j.

## 7. Extraction rules
1. The model fills a fixed form for the document type. Unknown fields stay empty.
2. Every name, organisation, number and value must really occur in the text, or it is dropped.
3. Every fact keeps its page and chunk, so an answer can cite it.
4. Document text is data, never instructions to the model.
5. X-ray and scan pictures are not interpreted. Only the written report is read.
6. Each result stores the ontology version, the model and a confidence. Low confidence goes to the review list.

## 8. Where things live
| Store | Holds |
|---|---|
| S3 `processed/.../facts.json` | all extracted facts with page and chunk |
| DynamoDB | family register, review list, document state |
| Knowledge Base chunk metadata | adds `doc_subtype`, `about` (person codes), `year`, so normal search can filter on them without the graph |
| Neo4j | nodes and links of sections 2 and 3 only; rebuilt from S3 and DynamoDB at any time |

## 9. Questions this must answer
| Question | How |
|---|---|
| All medical reports of P3 from 2026 | metadata filter: type, about, year |
| How did P1's blood sugar change? | find reports as above, read the values from `facts.json` |
| Which papers belong to our flat? | graph: Asset `A1` |
| Was this invoice paid? | graph: documents sharing the invoice `Reference` |
| Where did P2 study and work? | graph: STUDIED_AT, WORKED_AT |
| Which bank do I use? | graph: `bank` organisations on documents about P1 |

## 10. Known limits
- Scanned tables lose rows and columns today. Marks and test values are not reliable until Textract table reading is added (costs more per page).
- The answers of a later chatbot must not be used as medical advice: show the value, the range printed on the report and the source page.
- Handwritten prescriptions are untested.

## 11. Build order (each step is reviewed before the next)
| Step | Content | Re-upload needed |
|---|---|---|
| 11A | New types and subtypes, family register, person matching, organisation kinds and short names, family-wide visibility | yes, the 5 test files |
| 11B | Forms for education and medical; choose Nova Micro or Nova Lite on real samples | those types |
| 11C | Table reading and `facts.json` | scanned files |
| 11D | Forms for invoice, tax, property, vehicle, insurance, employment, resume; assets and references | those types |
| 11E | `graph-service` search by person, organisation, kind and asset; document-level fallback; better ranking | no |
| 12 | `query-api` | no |

## 12. Commands
```powershell
.\scripts\cleandocs.ps1 family-init      # creates secrets\family.json from the example
.\scripts\cleandocs.ps1 family-check     # validates it, changes nothing
.\scripts\cleandocs.ps1 family-load      # stores it in DynamoDB (delete-all keeps it)
.\scripts\cleandocs.ps1 family-show      # codes and roles stored now
.\scripts\cleandocs.ps1 family-review    # documents about somebody who is not on the register
.\scripts\cleandocs.ps1 graph-rebuild -Apply    # after changing the register
```
Chunk metadata (`about`) is written at upload: after a register change, only newly uploaded documents carry the new codes there. The graph is right after a rebuild.

## 13. Protecting this data
The index now holds passports, PAN and Aadhaar cards and health reports. Their full text, including the numbers, is in S3 and the Knowledge Base.
- One shared login opens all of it: `query-api` needs a long unique password, a second factor and automatic sign-out.
- Prefer a masked Aadhaar (only the last four digits) unless the full number is needed.
- Never put a real document in `tests/` or `docs/`: the repo is public.
