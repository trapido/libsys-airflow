# Invoice Loader

For the payments team: the orders and instances already exist in FOLIO. Staff upload a
vendor's PDF invoice; Claude reads its item lines and the order number printed on each;
each line is matched to its FOLIO PO line; an Open FOLIO invoice is created with every
line linked to its PO line and paid from that line's funds, or from a fund staff choose.

Menu: **FOLIO → Invoice Loader**, at `/invoice_loader/`.

## Steps

1. **Upload** a PDF and choose how it is read. The vendor is chosen from the file name
   when it has a reader:
   - **Vendor readers** (no AI; the PDF's own text, read with pdfplumber): AMAZONCS,
     ASIANCULTURE, BEIJING (PDFs only), CIBTC, CNPBEIJING, FERDOSI, JAPAN, JIFENGBOOKS,
     PANMUN.
   - **Claude** for every other vendor and for scans (GANNANDO and CHINACLASSICS invoices
     are images).
   Only each line's order number, quantity and price are read (and the title, for
   display); ISBNs are not needed.
2. **Review**. The vendor code is filled in from the file name (`GANNANDO-9999_5392.pdf` →
   `GANNANDO-9999-SUL`). Each line's order number is matched as a PO line number
   (`318842-1`) or a PO number (`409716`, meaning `409716-1`); nothing else is searched.
   - Flagged (must be fixed or removed): no order number, FOLIO has no such PO line, or the
     order is another vendor's. Staff can type the right number and **Check again**, or
     remove the line.
   - Warning only: the PO line is already fully or partly paid.
   - Fund: each line has a dropdown of FOLIO's active funds. Left as "PO line: …", the
     line is paid from the PO line's own fund distribution (and its encumbrance). Choosing
     a fund pays the whole line from that fund instead.
   - Price differences are not flagged.
3. **Create**: an Open invoice in the invoice's currency (USD, AUD, CAD, CHF, EUR, GBP,
   JPY, NZD; FOLIO converts), with a link to it in FOLIO.

Shipping, postage and other charges are never read: add them to the invoice in FOLIO.
BEIJING's .xls files are not supported. Some vendors print old references instead of
FOLIO PO numbers (CIBTC standing orders such as `270485F08`, JAPAN `SO/...`, JAPAN serials
invoices 180-...): those lines are flagged for staff to enter the PO number. The review
screen shows what the lines add up to, to compare with the invoice's book total.

## Setup

- Claude: the same settings as Invoice Loader (Approvals) (`ANTHROPIC_API_KEY`,
  `INVOICE_CLAUDE_BASE_URL`, default the Stanford AI API Gateway).
- Access: a Keycloak custom-view permission named **Invoice Loader**; in production an
  Apache `<Location /invoice_loader>` block like the other plugins'.
- The FOLIO account needs permission to read organizations and orders and to create
  invoices and invoice lines.

## Code

- `readers.py`: the vendor readers, one function per layout, tested on layout text in
  `tests/apps/test_invoice_loader_readers.py`.
- `reader.py`: the Claude prompt and answer format (reuses Invoice Loader (Approvals)'s ClaudePdf).
- `matching.py`: matching lines to PO lines, and creating the invoice. Ids come from a seed
  per upload, so a retry never creates anything twice.
- `invoice_loader_view.py`: the screens. Nothing is stored between requests; every
  submit matches against FOLIO again.
- Tests: `tests/apps/test_invoice_loader.py`.
