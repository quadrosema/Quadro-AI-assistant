# Jarvis Local Search setup

From the repository root, start Docker Desktop and run the following in PowerShell.

```powershell
.\services\searxng\start.ps1
```

The service uses the SearXNG image and a restricted list of engines that require no paid API credentials. Jarvis queries its JSON API. The [live assistant](../../docs/SETUP.md) has separate model requirements. Upstream engines can still fail, rate-limit, or return irrelevant results.

## Start and check

Keep Docker Desktop running. Run `start.ps1` from PowerShell using its full path. It finds Docker, generates a local random secret, validates Compose, starts the container, waits for the search page, and runs six JSON relevance checks. The first run downloads the image. It does not install anything into Jarvis's Python environment.

The browser page is http://127.0.0.1:8888/. Only this PC can connect through the published port. Searches still go to the selected Internet engines. JSON is enabled for the Jarvis adapter.

The report is saved under the project `.benchmarks/searxng_probe.json`, with a timestamped copy for comparison. It includes URLs, timings, engine failures, and simple relevance checks on the first five results. Checks cover topic terms, requested domains, intended engine selection, recent news timestamps, and the known official GitHub repository. A result count alone does not pass. A useful backup can pass relevance while engine coverage is explicitly marked degraded.

These guards are a small smoke test, not semantic ranking, fact checking, or proof of reliable access to every source. News checks require at least one relevant top-five result dated within the previous 48 hours, allowing two hours of future clock tolerance. Date-less sources do not establish freshness. Article access and claims still require page reading.

Run `verify.ps1` again to repeat the checks without restarting the service.

## Engines and observed behavior

- Ordinary web searches use DuckDuckGo and Yahoo. Both passed transport and Python-domain checks. Yahoo also returned relevant MDN results when DuckDuckGo issued a CAPTCHA. They are parallel sources inside SearXNG; the Jarvis adapter preserves engine failures as degraded coverage.
- News defaults to DuckDuckGo News, which returned useful publication timestamps. Its engine reports `time_range_support: false`: requesting `time_range=day` excludes it and can produce empty results. The verifier checks returned timestamps instead.
- General Bing, Google, Brave, Google News, and Brave News were removed from this instance after irrelevant results, access denials, or rate limits. This is based on behavior on this PC, not a claim that these providers never work elsewhere.
- Bing News remains available explicitly with `!bin`, but is disabled by default. Its topical probe returned relevant results without usable timestamps and failed the freshness check. Reading the sources would be needed to verify dates.
- GitHub (`!gh`), arXiv (`!arx`), and Wikipedia (`!wp`) remain loaded but disabled for ordinary searches. Explicit shortcuts select them. GitHub and arXiv passed targeted checks; Wikipedia has not received a dedicated quality probe.
- For repository-name searches, use `in:name`; freeform repository searches can match other metadata. For multiword scientific topics, phrase quoting can improve specificity. These are query choices, not automatic query rewriting implemented in Jarvis.

Run `verify.ps1 -IncludeBackups` to include isolated Yahoo probes and the Bing News freshness probe. The latter currently fails and is optional; its failure is retained in the report. A failed core check causes the script to report failure, rather than silently presenting setup as complete.

Observed core search times were 0.58–1.67 seconds, excluding model calls and page reading. Upstream CAPTCHA failures can recur; no bypass or aggressive retry loop is configured. SearXNG's default cooldown behavior is preserved.

## Manage the service

From this directory:

```powershell
docker compose stop
docker compose up -d
docker compose logs --tail 50 searxng
```

The container restarts with Docker unless explicitly stopped. The official image currently uses the `latest` tag; Compose reuses the downloaded image on subsequent starts. Pinning the recorded verified digest and reviewing upgrades deliberately remains recommended before production use.

Image digest used for this evaluation: `searxng/searxng@sha256:76b0bf285aca014c7191fc4d9234c4bfb358624ac33d8883833d496c059ec072`.

Edit the tracked `settings.yml`, then run `start.ps1` again to copy the settings into the runtime folder and recreate the search container. Local secrets and generated runtime files are ignored by Git. Limiting is disabled because this is a private local instance; this configuration is not for public hosting.

Official references:

- https://docs.searxng.org/admin/installation-docker.html
- https://docs.searxng.org/admin/settings/settings.html
- https://docs.searxng.org/dev/search_api.html
- https://docs.searxng.org/user/search-syntax.html
- https://docs.github.com/en/search-github/searching-on-github/searching-for-repositories
