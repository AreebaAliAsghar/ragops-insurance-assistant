# Dataset changelog

Every change to `eval_questions.json` is listed here with the reason.

## Page-number corrections (first-pass check)

Each change moves a `sources[].pages` entry to the page where the cited text
actually appears in the PDF. Reference answers, `expected_behavior` and the
`verified` flags were not changed by these corrections.

The check compared each cited page with the PDF text (PyMuPDF) and, for the
scanned Home, Motor and Personal Accident policies, with the rendered page
images and the OCR text stored in Qdrant.

| Row | Policy | Old pages | New pages | Reason |
|---|---|---|---|---|
| S02 | Countries | 2, 12 | 2, 3, 12 | COVID US$ 2,500 and emergency dental wording are on p3 |
| S05 | Domestic | 2, 9 | 3, 10 | 65-year maximum age is on p3 and p10 |
| S07 | Motor | 2 | 1 | Section III Rs. 700 medical limit is on p1 |
| S08 | Domestic | 8 | 9 | CNIC / driving licence PKR 1,000 limit is on p9 |
| S09 | Countries | 5 | 6 | Passport USD 300 limit is on p6 |
| S10 | Home | 12 | 13 | Earthquake deductible Rs. 15,000 is on p13 |
| S15 | Domestic | 6 | 7 | Flight delay (2 hours) wording is on p7 |
| C02 | Home | 11, 12 | 12 | p11 is Form A warranties; burglary wording is on p12 |
| C08 | Motor | 1, 2 | 1, 2, 3 | Driver licence condition and limitations as to use are on p3 |
| X01 | Domestic | 1, 2, 5, 6, 7, 8 | 1, 2, 3, 5, 6, 7, 8, 9, 10 | Age 65 (p3), CNIC (p9), laptop (p10) |
| X01 | Countries | 1, 2, 4, 5, 21 | 1, 2, 3, 4, 5, 6, 12, 21 | COVID / dental (p3), passport (p6), evacuation (p12) |
| X02 | Domestic | 7, 9, 10 | 7, 9, 10, 11 | 12-month abandonment rule is on p11 |
| X03 | Domestic | 2 | 3, 10 | Age 65 is on p3 and p10 |
| X04 | Domestic | 7, 8 | 7, 8, 14 | Claim documents (Property Irregularity Report, proof of ownership) are on p14 |
| X05 | Countries | 10, 19 | 11, 17, 19 | Flood exclusion is on p11, p17 and p19; p10 is the injury table |
| X07 | Domestic | 11 | 12 | Alcohol / drugs exclusion is on p12 |
| X07 | Countries | 10, 17 | 11, 17 | Alcohol / inebriation wording is on p11 and p17 |
| X08 | Domestic | 11, 12 | 10, 12 | Terrorism exclusion is on p10 and p12 |
| X09 | Domestic | 10 | 11 | Arbitration wording is on p11 |
| X10 | Domestic | 12 | 13 | Excluded sports list is on p13 |
| X10 | Countries | 11, 17, 19 | 12, 18, 20 | Excluded sports list is on p12, p18 and p20 |
| E04 | Domestic | 7, 8 | 7, 8, 9 | Wear and tear, vermin, mysterious disappearance and breakage exclusions are on p9 |
| E05 | Countries | 2, 19, 21 | 2, 3, 19, 21 | COVID US$ 2,500 wording is on p3 |

## Not changed (need a human decision)

- **C01:** the motor policy lists no claim documents. The row is marked `answer`, but the policy only gives notice and cooperation duties. Decide whether it should be an abstention.
- **X04:** the domestic policy gives two proof-of-ownership amounts (PKR 10,000 on p8, PKR 2,000 on p14). The reference answer mentions only PKR 10,000.
- **U03:** the domestic policy gives accidental death cover of 100% of the sum insured (p4). The reference says the amount is not stated, which is still true, but the row may need rewording.
- **E05:** the phrase "pay-and-claim basis" in the reference answer was not found in the policy text.

## Pending visual checks

- **X06:** the cancellation wording on Domestic p11 and Home p8 needs a visual check.
- **E01:** the Home exclusions on p7 and p9 need a visual check.
