# Opt-in web tools

Neither web tool is available by default. Configure one or both in the environment that starts `mcode`. Use a standard session with `--permission full` or `--permission off` and the sandbox off. Both permission levels also allow unrestricted shell commands. **The web allowlist limits these two tools only.** Use this mode only with a workspace and provider you trust.

```sh
MCODE_WEB_ORIGINS='https://docs.example.org,https://www.example.org:8443' \
  mcode exec --permission full 'Use web_fetch to read https://docs.example.org/guide'

MCODE_SEARCH_URL='https://search.example.org/search' \
  mcode exec --permission full 'Use web_search for the latest release notes'
```

Replace the example origins and search endpoint with trusted services. Discovery validates the settings without contacting them. A workspace file or tool argument cannot expand these scopes. The runtime skips both tools during plan, review, lightweight, ACP, child, side conversation and sandboxed turns, and for smart, ask or read permission. The implementation checks the session and environment again on each call.

## Fetch a page

`MCODE_WEB_ORIGINS` accepts up to 64 comma-separated HTTPS origins in 16 KiB. An origin consists of scheme, exact host and optional port. A trailing slash is fine. Subdomains and nondefault ports require separate entries. Invalid entries disable the entire fetch list. Use ASCII or Punycode hostnames, canonical IP literals and percent-encoded paths. HTTP is accepted only for explicitly configured loopback fixtures on `127.0.0.1` or `[::1]`.

```json
{"url":"https://docs.example.org/guide","method":"GET"}
```

- `url` is required. `method` defaults to `GET`. Use `HEAD` for HTTP status and media type without a response body. The two older cloud fields `prompt` and `fetch_mode` are ignored, as in the upstream local adapter.
- The URL is limited to 8,192 bytes. Fragments, user information, malformed escapes, control characters, ambiguous authorities, dot segments that normalize to another path and common credential-bearing query keys are rejected. Never include secrets in URLs or queries. A URL filter cannot identify arbitrary sensitive text.
- GET accepts UTF-8 text, HTML, JSON, XML, JavaScript and URL-encoded form media. It rejects missing media types, binary responses and invalid UTF-8. HTML extraction keeps the title and readable text, strips comments and common script or style containers, and decodes common entities. It does not execute JavaScript, render CSS or load linked assets. Malformed markup and dynamic pages may yield incomplete text.
- Results include the source URL. Large results retain the beginning and end with an explicit omission marker. The output budget is 16,000 estimated tokens and 64 KiB, whichever is reached first. CJK characters count as one token each, other characters as one token per four scalars.

## Search a SearXNG instance

Set `MCODE_SEARCH_URL` to the exact search endpoint of a SearXNG instance you are authorized to use. It must support unauthenticated GET requests with JSON output. Specify its path without a query string or fragment. The same HTTPS and loopback rules apply. This setting grants no fetch access. Search results do not trigger page reads.

```json
{"query":"release notes","count":5,"freshness":"month","search_type":"news"}
```

| Argument | Behavior |
| --- | --- |
| `query` | Required nonblank text, up to 2,048 UTF-8 bytes. Sent as a single encoded `q` parameter with `format=json`. |
| `count` | Integer from 1 to 20, default 10. Limits results locally within one response. |
| `freshness` | `noLimit` by default. `day`, `week`, `month` and `year` set `time_range`. |
| `search_type` | `search` uses instance defaults. `places` sets `categories=map`. `videos`, `news` and `shopping` set the matching category. |

Filter coverage depends on the configured instance and engines. The adapter returns JSON with `code`, `results` and `total`. Each result carries `title`, `link` and `snippet`. `total` counts the returned results, without extrapolating to other pages. It scans up to 256 rows, filters invalid or oversized links and bounds titles, snippets and the total output. Treat results as untrusted evidence. A snippet alone cannot confirm the source page was read.

## Transport and differences from upstream

Requests go directly from this machine via `/usr/bin/curl` using an isolated environment, the system trust store and a private input pipe for the URL. No shell, curl startup file, inherited proxy, cookies, custom headers, login or provider credentials are used. Redirects are rejected, including same-origin redirects. Pick the final URL explicitly. HTTP failures return errors without reflecting response bodies, redirect locations or curl diagnostics.

Each request has a 30-second ceiling shortened by the remaining turn timeout. Headers are limited to 64 KiB and downloads to 2 MiB. Oversized responses fail. Cancellation stops curl. Queries and URLs go to the corresponding configured service, and tool results go back to your model provider. Session history can retain both.

This implementation follows the local MiniMax Code argument names, HEAD support, search JSON shape and fetch truncation behavior. It uses direct local HTML extraction and a user-configured SearXNG backend. MiniMax's managed server reader, authenticated search gateway, quota routing, and redirect following are outside this implementation.

## Offline verification

The comparison uses [MiniMax Code revision `17405ed`](https://github.com/MiniMax-AI/minimax-code/tree/17405ed74dc78f592f16e0e486ec6330f31879fc). Under its `packages/` directory, check these sources when updating the fixtures.

| Reference | Observable behavior |
| --- | --- |
| `agent-tools/src/desktop/builtin-defs.ts` and `agent-tools/src/shared/web-search.ts` | Required and optional arguments, methods, filters, default count and ignored legacy fields |
| `agent-tools/src/desktop/local-webfetch.ts` and `local-runtime-v2/src/service/web-fetch/local-web-fetch-client.ts` | HTTP failures, HEAD metadata, media classification, transfer ceiling and middle omission |
| `agent-tools/src/cloud/matrix-tools/client.ts` and `local-runtime/test/unit/local-native-tools.test.ts` | Model-visible search JSON and the `title`, `link` and `snippet` projection |

These are offline contract checks. They do not compare live search rankings or the managed reader's extraction. After building the executable on POSIX, run the focused tests from the project directory.

```sh
blood test src/web/web_tests.blood
python3 -B tests/test_web.py -v
```

Set `MCODE_BIN` to test a different build. The Python suite starts a scripted Chat Completions provider and a second HTTP server on ephemeral loopback ports. It compares advertised schemas, requests and model-visible tool messages and checks denial, timeout, cancellation, redirects, content limits and UTF-8 handling. It needs no external API or credentials.
