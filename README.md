# India Code connector (MCP server)

An MCP connector that lets Claude search and read Indian legislation from
[India Code](https://indiacode.gov.in), the Government of India's official repository of
Central and State Acts and the subordinate legislation made under them.

It uses India Code's public REST API (the site runs on DSpace 7), so it needs no API key
and no login.

## What it can do

| Tool | What it does |
|---|---|
| `search_india_code` | Search Acts, sections, rules, regulations, notifications, orders, ordinances, circulars, statutes, schedules, forms, amending Acts and old repealed Acts. Filter by jurisdiction (Central or any State/UT), year range or parent Act; sort by relevance, newest, oldest or title. |
| `get_act` | An Act's details (number, dates, ministry, repeal status), how current India Code's text is, preamble, summary, official PDFs (English first), chapter outline, a page of its sections (or one chapter's), and counts of linked rules, notifications etc. |
| `get_section` | Full text and amendment footnotes of one section (for example "10", "66A" or "Section 135"). |
| `read_document` | Full text of any document, such as a rule or notification PDF, a repealed Act or a whole Act, returned in pages. Scanned PDFs are read by OCR. |

Every result links to its official PDF on `indiacode.gov.in` so answers can cite the source. A section's link opens its Act's PDF at the page where the section starts (`#page=N`, which most browsers' PDF viewers follow). Each result also carries `india_code_page`, its page on the India Code website.

### How it handles India Code's quirks

- **Short names**: IPC, CrPC, BNS, BNSS, IT Act, GST, IBC, RTI, POCSO, PMLA and about 30
  others are expanded before searching.
- **Ranking**: the top 100 matches are re-ranked by how closely their titles match the
  query, with a small preference for Central Acts when no State is chosen.
- **State copies**: many States host copies of Central Acts. Without a jurisdiction
  filter, each Act is listed once, with the State copies under `also_in`
  (turn off with `group_state_copies: false`).
- **Repealed Acts**: about 5,600 old repealed Acts are stored with no document type or
  State. Search them with `document_type: "repealed"`; the repeal note (e.g.
  "Rep., Act 61 of 1985") is parsed from the title.
- **Currency**: `get_act` returns a `currency` block with India Code's last-modified
  and entry dates and the most recent amending Act cited in the section footnotes.
- **Chapters**: parsed from the "Arrangement of Sections" page of the Act's PDF. Ask for
  one chapter with `chapter: "II"` (or `"2"`); long section lists come in pages.
- **English PDFs first**: when an Act has English and Hindi PDFs, the English one is read.
- **Incomplete text**: India Code's own extracted text sometimes stops at 100,000
  characters; the connector then reads the PDF instead.
- **Scanned PDFs**: pages with no text layer are read with Tesseract OCR (English), and
  the result says which pages were OCR'd.
- **Garbled or incomplete text**: India Code's own text of old scans is often a poor
  machine reading ("Received tlie ccsse~zt of tlze Goves.~zo~~"), or covers only part of
  the PDF. The connector scores how much of the text reads as real words, OCRs garbled
  pages again, and keeps the new text only if it is clearly better. If the text is still
  unreliable, or is Hindi in an old font encoding, `read_document` returns a `warning`.
  Long documents are OCR'd over several requests: each asks again and carries on.
- **Letter case**: jurisdiction matching ignores case (all Puducherry records are stored as
  "puducherry", which an exact match misses).

### Example questions

- "What does section 10 of the Indian Contract Act say?"
- "Find the BNS provisions on murder and show me the full text of the main one."
- "List the rules made under the IT Act, newest first."
- "Show me Chapter II of the Contract Act."
- "Which Central Acts were passed in 2026?"
- "What did the Opium Act, 1878 say, and what repealed it?"
- "How up to date is India Code's text of the Companies Act?"

## Run it locally (Claude Desktop or Claude Code)

You need [uv](https://docs.astral.sh/uv/) installed. For reading scanned PDFs, also install
Tesseract (`apt install tesseract-ocr` or `brew install tesseract`); without it everything
else still works.

```bash
git clone https://github.com/yuvrajkhetan/indiacode-mcp.git
```

**Claude Code:**

```bash
claude mcp add india-code -- uv run --directory /absolute/path/to/indiacode-mcp indiacode-mcp
```

**Claude Desktop:** add this to `claude_desktop_config.json` (Settings > Developer > Edit Config),
then restart Claude Desktop:

```json
{
  "mcpServers": {
    "india-code": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/indiacode-mcp", "indiacode-mcp"]
    }
  }
}
```

## Use it as a custom connector on claude.ai

claude.ai connectors talk to a server over HTTPS, so the server must be hosted somewhere
with a public URL. It serves MCP (Streamable HTTP, stateless) at `/mcp`.

1. Deploy the included `Dockerfile` (it includes Tesseract) to any container host. It
   listens on `$PORT` (default 8000).

   **Google Cloud Run, free:** [docs/cloud-run.md](docs/cloud-run.md) is a step-by-step
   guide. `deploy/cloud-run.sh` sets everything up from Cloud Shell, within Google's free
   allowance, with a budget, a secret address and a kill switch that switches billing off
   if the project ever starts to cost money.

2. In claude.ai, go to **Settings > Connectors > Add custom connector** and enter
   `https://<your-host>/mcp`. Organisation owners can add it for everyone under
   the organisation's connector settings.

No authentication is needed because the server only reads public data. If you want to
restrict who can use your deployment, put it behind your host's access controls.

To run the HTTP server without Docker:

```bash
uv run indiacode-mcp --transport http --port 8000
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `INDIACODE_CACHE_DIR` | `~/.cache/indiacode-mcp` | Where the disk cache lives. `off` keeps it in memory only. |
| `INDIACODE_CACHE_MAX_MB` | `1000` | Disk cache size limit; least recently used entries go first. |
| `INDIACODE_MAX_PDF_MB` | `150` | Largest PDF the connector will download. |
| `INDIACODE_OCR` | `on` | Set `off` to skip OCR on scanned pages. |
| `INDIACODE_OCR_MAX_PAGES` | `60` | Most pages OCR'd per request (about 1 second a page on 4 cores). OCR'd pages are cached, so asking again continues. |
| `INDIACODE_OCR_TIME_BUDGET` | `30` | Seconds of OCR per request, so a long scan can't make a request time out. |
| `INDIACODE_PAGE_LOOKUP_SECONDS` | `10` | How long `get_section` waits for its Act's PDF to be read the first time, to link to the section's page. If it takes longer, the link opens the PDF at the start, and the reading carries on so later requests get the page. |
| `INDIACODE_PAGE_LOOKUP_MAX_MB` | `40` | PDFs larger than this are linked without a page number, rather than downloaded to find it. |
| `INDIACODE_OCR_WORKERS` | CPU count, up to 4 | Scanned pages OCR'd at once across all requests (each uses about 250 MB). |
| `MCP_PATH` | `/mcp` | URL path of the MCP endpoint in HTTP mode. A hard-to-guess path acts as a shared secret. |
| `BILLING_KILL_SWITCH_PATH` | unset | Cloud Run only: path that receives budget alerts from Pub/Sub. See `indiacode_mcp/billing_guard.py`. |
| `BILLING_KILL_AT` | `1` | Cost this month, in the billing account's currency, at which the kill switch disables billing. |

Searches are cached for 6 hours, documents for 24 hours, and extracted text (including
OCR results) for 90 days, keyed to each file's checksum.

## Testing

```bash
uv run pytest
```

runs the unit tests and the tool tests on recorded India Code responses, with no network.

```bash
uv run pytest -m live
```

runs the live checks against indiacode.gov.in: API shape, every jurisdiction, core Acts,
a large Act, long documents, OCR and the HTTP server.

To refresh the recorded responses from the live site:

```bash
INDIACODE_RECORD=1 uv run pytest tests/test_tools.py
```

To report what the connector can read in each State/UT (see `COVERAGE.md`):

```bash
uv run python tests/state_sweep.py COVERAGE.md
```

Once the repository is on GitHub, `.github/workflows/live-check.yml` runs the live checks
and the coverage sweep every morning, so a change on India Code's side is noticed quickly,
and `tests.yml` runs the offline tests on every push.

## Known gaps in India Code's data

The connector works around what it can; these are in India Code itself.

- **Section-wise text is mostly for Central Acts.** Many State Acts (all of Karnataka's,
  for example) have only a PDF; `get_section` can't find their sections, but
  `read_document` reads the whole Act. See `COVERAGE.md`.
- **Some major Acts are incomplete.** The Income-tax Act, 1961 has only its schedules on
  India Code, and the Income-tax Act, 2025 is not there.
- **Only the current version** of each Act; earlier wording is not available.
- **Text can lag recent amendments.** Check the eGazette for anything newer than the
  dates in `get_act`'s `currency` block.
- **OCR is machine-read**, so names and figures should be checked against the PDF; margin
  notes in old Acts can be mixed into the text. Some old scans stay partly garbled even
  after OCR (the `warning` lists those pages). Hindi text is not OCR'd.
