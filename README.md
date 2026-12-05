# India Code connector (MCP server)

An MCP connector that lets Claude search and read Indian legislation from
[India Code](https://indiacode.gov.in), the Government of India's official repository of
Central and State Acts and the subordinate legislation made under them.

It uses India Code's public REST API (the site runs on DSpace 7), so it needs no API key
and no login.

## What it can do

| Tool | What it does |
|---|---|
| `search_india_code` | Search Acts, sections, rules, regulations, notifications, orders, ordinances, circulars, statutes, schedules, forms and amending Acts. Filter by jurisdiction (Central or any State/UT), year range or parent Act; sort by relevance, newest, oldest or title. |
| `get_act` | An Act's details (number, dates, ministry, repeal status), preamble, summary, legislative history, official PDF links, its full table of contents, and counts of linked rules, notifications etc. |
| `get_section` | Full text and amendment footnotes of one section (for example "10", "66A" or "Section 135"). |
| `read_document` | Full text of any document, such as a rule or notification PDF or a whole Act, returned in pages. |

To list an Act's rules or notifications, call `search_india_code` with the Act's `act_id`
and `document_type: "rule"` (or `"notification"` and so on) and an empty query.

Every result includes an `indiacode.gov.in` link so answers can cite the official source.

### Example questions

- "What does section 10 of the Indian Contract Act say?"
- "Find the BNS provisions on murder and show me the full text of the main one."
- "List the rules made under the Information Technology Act, newest first."
- "Which Central Acts were passed in 2026?"
- "Does Maharashtra have its own version of the Indian Partnership Act?"
- "Read the IT (Intermediary Guidelines and Digital Media Ethics Code) Rules, 2021 and summarise the obligations on significant social media intermediaries."

## Run it locally (Claude Desktop or Claude Code)

You need [uv](https://docs.astral.sh/uv/) installed.

```bash
git clone <this repo> indiacode-mcp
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

1. Deploy the included `Dockerfile` to any container host (Google Cloud Run, Render,
   Fly.io, Railway, a VM behind a reverse proxy, etc.). It listens on `$PORT` (default 8000).
   For example, on Cloud Run:

   ```bash
   gcloud run deploy india-code-mcp --source . --region asia-south1 --allow-unauthenticated
   ```

2. In claude.ai, go to **Settings > Connectors > Add custom connector** and enter
   `https://<your-host>/mcp`. Organisation owners can add it for everyone under
   the organisation's connector settings.

No authentication is needed because the server only reads public data. If you want to
restrict who can use your deployment, put it behind your host's access controls.

To run the HTTP server without Docker:

```bash
uv run indiacode-mcp --transport http --port 8000
```

## Testing

`tests/smoke.py` calls every tool against the live site:

```bash
uv run python tests/smoke.py
```

To test a running HTTP server instead, pass its URL:

```bash
uv run python tests/smoke.py http://localhost:8000/mcp
```

## Notes and limits

- Data comes live from indiacode.gov.in on each call (with a one-hour in-memory cache), so
  results are as current as India Code itself. India Code's consolidated text can lag recent
  amendments; footnotes record the amendments it has applied.
- Many States host copies of Central Acts they have adopted, so searches without a
  jurisdiction filter can return the same Act more than once. Use `jurisdiction: "CENTRAL"`
  for Acts of Parliament.
- Some Acts (mostly State Acts) have no section-wise text on India Code; `read_document`
  reads their PDF instead. Scanned PDFs have no extractable text.
- Text from Hindi or bilingual Gazette PDFs can come out garbled, because of how those PDFs
  encode Devanagari. English text in the same PDFs is unaffected.
- The server limits itself to four simultaneous requests to India Code, to be gentle on a
  government site.
