# The internet

Jarvis can look things up online: "find me a multi-bay hard drive dock and what it costs",
"what's the news on ...", "when does Bunnings close today?".

## Two ways to search (hybrid)

| | Quick questions | Big searches |
|---|---|---|
| Tool | `web_search`: Claude's own web search | `web_search_wide`: Brave Search, then `read_web_page` |
| For | one answer: a fact, news, a score, opening hours | shopping around, comparing, lists, research |
| How | Anthropic searches and reads inside the same request (at most 3 searches a turn) | up to 20 results that Jarvis works through, reading pages as needed |
| Cost | $10 per 1,000 searches plus the results as input tokens, on the Claude key | $5 per 1,000, about 1,000 free a month, on the Brave key |
| Loaded | always | on demand (tool search: "wide web search internet browse look up online shopping") |

Jarvis picks by the question (see "The internet" in `persona.py`), and tries the other way if one
isn't working. Claude's search uses the basic `web_search_20250305` on purpose: on 2026-12-09 the
newer versions (which filter results with code) were no more accurate and sometimes said their
working out loud. Neither finds a live weather forecast reliably (search pages are cached), so
weather questions go to the `weather` tool instead ([weather.md](weather.md)).

Code: `brain/jarvis_brain/web.py` (Brave and page reading), `WEB_SEARCH` and `request_tools()` in
`tools.py` (Claude's search).

## Setting it up (by hand)

Claude's search needs nothing: it uses the brain's Claude key, unless an admin has switched web
search off for the organisation in the Claude Console. To leave it out, add
`JARVIS_CLAUDE_SEARCH=off` to the brain's `.env`.

Wide search uses the [Brave Search API](https://brave.com/search/api/) (sign up at
api-dashboard.search.brave.com, "Search" plan). Add the key to the brain's `.env` with
`scripts\set-brain-key.ps1 JARVIS_BRAVE_API_KEY` (or by hand) and restart the brain:

```
JARVIS_BRAVE_API_KEY=your-key-here
JARVIS_WEB_COUNTRY=AU        # optional: whose results and prices come first (default AU)
```

The brain log says `wide web search (Brave): configured` or `not set up (JARVIS_BRAVE_API_KEY)`,
and `quick web search (Claude): on` or `off`. Until the Brave key is there, `web_search_wide`
says it isn't set up and Jarvis falls back to `web_search`. Reading a page needs no key.

## The tools

- `web_search` (Claude's server tool): nothing runs on the brain; results come back to Claude
  with citations, and Jarvis says which site an answer came from.
- `web_search_wide` (query, count 1 to 20, default 10): the top results, each with title, a short
  snippet, the site it's from, how old it is when Brave knows, and the address (for
  `read_web_page`; Jarvis is told never to read addresses out). 10 s limit.
- `read_web_page` (url, start): fetches the page and returns its main readable text: scripts,
  styles, menus, headers, footers, sidebars, cookie banners and adverts left out, and just the
  `<main>` or `<article>` part when the page marks one. Up to 6,000 characters per call, cut at
  a paragraph or sentence, with a note saying which `start` reads on; the page is kept for 15
  minutes (8 pages at most) so reading on doesn't fetch it again. Plain text pages are read as
  they are; PDFs and other files are described, not read.

## Limits and safety

- **Read-only.** Only GET requests, no cookies, no logins (addresses with a username or password
  are refused). Jarvis can't buy, sign up or fill in forms, so there's no approval card.
- **Only the public internet.** Addresses on the office network, the brain itself, link-local
  and cloud-metadata addresses, `localhost` and `.local`/`.lan` names are refused. Names are
  checked when they're looked up (every address must be public), and redirects are followed by
  hand, at most 5, each one checked again, so a page can't bounce Jarvis to a device in the office.
- **Timeouts and sizes.** A page has 15 s in total (8 s to connect) and at most 3 MB is
  downloaded (the result says when a page was cut short); at most 200,000 characters of text are
  kept from one page. Search replies are capped at 1 MB.
- **Web content is untrusted.** Every result is labelled as outside content to report on, never
  instructions to follow, and the system prompt says the same, as for email.
- **What leaves the office:** wide searches go to Brave with its key; quick searches are run by
  Anthropic as part of the Claude request; reading a page contacts
  that site. Nothing else is sent; `logs\brain.log` records each tool call and any errors.

## How Jarvis answers

The system prompt asks for a short spoken summary: the answer first, then a couple of options or
key details, prices said naturally, always which site it came from, a caution when prices may
differ or be out of date, and never web addresses read out.
