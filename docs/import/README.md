# Importing your portfolio and your company ties (CSV)

The university's IP-management system is the least standardised connector, so the
Engine reads a plain CSV export. Two files:

| File | What it creates | Example |
|---|---|---|
| **portfolio** | one asset per case (patent, project result, software…) | `portfolio_example.csv` |
| **relationships** | the graph's Layer 1: research contracts, spin-offs, licences, industrial PhDs… | `relationships_example.csv` |

Both examples are **synthetic** (invented cases and companies).

## How it works

1. **Preview** — every row is checked; you see what would be created, updated or
   left unchanged, and each problem with its line number. Nothing is written.
2. **Import** — all rows or none.

From the web: *Import* in the sidebar (TTO or analyst). From the command line:

```bash
forge import portfolio docs/import/portfolio_example.csv --licence synthetic --dry-run
forge import portfolio docs/import/portfolio_example.csv --licence synthetic
forge import relationships docs/import/relationships_example.csv --licence synthetic
```

## Rules

- **Column names** are matched in `config/import.yaml` (English and Italian aliases,
  case and punctuation ignored). A different system needs a few aliases there, not code.
- **Separators**: comma, semicolon or tab; UTF-8 or Windows (Excel) encoding.
  Lists inside a cell (inventors, owners, IPC) use `|`.
- **Dates**: `YYYY-MM-DD` or `DD/MM/YYYY` (also `DD.MM.YYYY`).
- **Re-import** the same case reference to update it (status and fees change):
  changed fields get the new file as their source and the old source stays in the
  history. A publication number also links a row to a patent already ingested from EPO OPS.
- **Grounding**: every imported field points to the file, line and reference it came from.
- **Personal data**: a relationships file with email, phone or contact-person
  columns is refused. Contacts go only to the restricted contact register (GDPR).
- **Development mode** accepts only `synthetic` or `public` files. A real export
  (`internal`) enters only in `production_eu`, under the GDPR/EU-hosting protocols.
- Invention disclosures are confidential and are not accepted in development.
