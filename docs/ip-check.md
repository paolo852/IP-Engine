# IP check

One file per decision on an asset. It ties what the product does to the rights it needs, the
evidence available and the effect on the price, and says which question deserves the next hours.
It is not a legal opinion and never closes a freedom-to-operate check.

## Working order
1. **Open the check** from the asset page or "IP checks": choose the decision to take.
2. **Describe the product version** and where it is made and sold. Every comparison quotes this text.
3. **Record the rights**: registered holder, who can grant them, the terms of the draft.
4. **Add documents** (our title, third-party titles, prior art) with their claims or passages. A
   publication number can be fetched from the EPO; only the number is sent.
5. **Compare** element by element, by hand or from an Engine proposal. The IP counsel reviews.
6. **Record searches and legal statuses** with their date and source.
7. **Compute the price** and test a design-around.
8. **The committee decides.** With critical points open, a committing decision needs written conditions.

## Searching the EPO
"Search the EPO" (section Searches) needs `FORGE_EPO_OPS_KEY` and `FORGE_EPO_OPS_SECRET`.

1. Write one concept per line, in English, with synonyms separated by `;`. Add patent classes if known.
   "Suggest concepts" drafts them with the language model.
2. Read the exact queries and confirm that the terms reveal nothing confidential. Nothing is sent before.
3. Look at each family found: add it to the comparisons, or exclude it with a reason.
4. The IP counsel confirms the concepts and classes.

The EPO service searches titles and abstracts, not claims. So this search never closes a
freedom-to-operate check: a search of the claims in force stays an open critical point. Documents
already in the file act as a check: if the search does not find them, the page says so.

## Rules applied by the software
| Rule | Effect |
|---|---|
| A match or difference needs a verbatim quote from both texts | otherwise the row is suspended |
| A dependent claim contains its parents' elements | one missing element suspends it |
| A number inside / outside the claimed range | must agree with the stated result |
| Published before the relevant date | counts for novelty and inventive step |
| Earlier European application, published on or after it | novelty only (Art. 54(3), 56 EPC) |
| Status unknown or checked too long ago | stays open, never "clear" |
| New version | keeps matches still in the text; differences are compared again |
| Country or right changed | reopens only the conclusions that depend on it |

Price: probability × discounted (cash with − cash without − royalties) − integration cost. In the
failure case future flows are zero. Before tax; the buyer's limit, not an appraisal of the patent.
Thresholds are in `config/ipcase.yaml`.

## Who does what
`ip_case` (T2M Unit, TTO) builds the file · `ip_review` (role `ip_counsel`) reviews rows and settles
points · `decide` (committee) approves assumptions and decides. A confidential check is visible only to
its author, the IP counsel and `view_confidential`.

## Not built yet
- Articles, theses, full-text and semantic search, and status feeds from the European and national
  registers: these searches are run outside and recorded here.
- Original files with page coordinates and OCR confidence: sources are typed as document + page.
- Separate spaces for Day One, the fund and each project.
- The eight-week test (20 cases, assisted against traditional review, time spent).
- Value of a portfolio of families; comparable licence agreements.
