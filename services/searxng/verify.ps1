[CmdletBinding()]
param([switch]$IncludeBackups)

$ErrorActionPreference = 'Stop'
# Limited relevance checks, not factual verification.
# Shortcuts isolate specialists: categories + engines can expand scope.
$queries = @(
    @{ Label = 'General transport'; Query = 'Amman public transport bus routes'; Category = 'general';
       ExpectedEngines = @('duckduckgo', 'yahoo'); TopicPatterns = @('Amman', 'bus|transport|route'); MinimumRelevant = 3; Required = $true },
    @{ Label = 'Python source restriction'; Query = 'site:docs.python.org asyncio TaskGroup'; Category = 'general';
       ExpectedEngines = @('duckduckgo', 'yahoo'); Domain = 'docs.python.org'; TopicPatterns = @('asyncio|TaskGroup'); MinimumRelevant = 4; Required = $true },
    @{ Label = 'JavaScript source restriction'; Query = 'site:developer.mozilla.org JavaScript AbortController'; Category = 'general';
       ExpectedEngines = @('duckduckgo', 'yahoo'); Domain = 'developer.mozilla.org'; TopicPatterns = @('AbortController|AbortSignal'); MinimumRelevant = 3; Required = $true },
    # DuckDuckGo News does not support SearXNG time_range. Verify returned
    # timestamps instead of requesting a filter that silently excludes it.
    @{ Label = 'Recent news'; Query = 'artificial intelligence'; Category = 'news';
       ExpectedEngines = @('duckduckgo news'); TopicPatterns = @('artificial intelligence|\bAI\b'); MinimumRelevant = 3; RequireRecentDate = $true; Required = $true },
    @{ Label = 'Research papers'; Query = '!arx "retrieval augmented generation"';
       ExpectedEngines = @('arxiv'); Domain = 'arxiv.org'; TopicPatterns = @('retrieval[\s-]+augmented[\s-]+generation'); MinimumRelevant = 4; Required = $true },
    @{ Label = 'GitHub repositories'; Query = '!gh searxng in:name';
       ExpectedEngines = @('github'); Domain = 'github.com'; TopicPatterns = @('searxng'); MinimumRelevant = 3; ExpectedUrl = 'https://github.com/searxng/searxng'; Required = $true }
)
if ($IncludeBackups) {
    $queries += @(
        @{ Label = 'Yahoo backup: transport'; Query = '!yh Amman public transport bus routes';
           ExpectedEngines = @('yahoo'); TopicPatterns = @('Amman', 'bus|transport|route'); MinimumRelevant = 3; Required = $false },
        @{ Label = 'Yahoo backup: source restriction'; Query = '!yh site:docs.python.org asyncio TaskGroup';
           ExpectedEngines = @('yahoo'); Domain = 'docs.python.org'; TopicPatterns = @('asyncio|TaskGroup'); MinimumRelevant = 4; Required = $false },
        @{ Label = 'Bing News backup'; Query = '!bin artificial intelligence'; TimeRange = 'day';
           ExpectedEngines = @('bing news'); TopicPatterns = @('artificial intelligence|\bAI\b'); MinimumRelevant = 3; RequireRecentDate = $true; Required = $false }
    )
}
$checks = @()
foreach ($query in $queries) {
    $parameters = @('format=json', ('q=' + [Uri]::EscapeDataString($query.Query)), 'language=en')
    if ($query.Category) { $parameters += 'categories=' + $query.Category }
    if ($query.TimeRange) { $parameters += 'time_range=' + $query.TimeRange }
    $uri = 'http://127.0.0.1:8888/search?' + ($parameters -join '&')
    $timer = [Diagnostics.Stopwatch]::StartNew()
    try {
        $response = Invoke-RestMethod -Uri $uri -TimeoutSec 15
        $timer.Stop()
        $results = @($response.results | Where-Object { $_.url })
        $topResults = @($results | Select-Object -First 5)
        $evaluated = @()
        $recentCount = 0
        foreach ($result in $topResults) {
            $resultUri = $null
            $validUrl = [Uri]::TryCreate([string]$result.url, [UriKind]::Absolute, [ref]$resultUri)
            $domainMatches = $validUrl -and $resultUri.Scheme -in @('http', 'https')
            if ($domainMatches -and $query.Domain) {
                $domainMatches = $resultUri.Host -eq $query.Domain -or $resultUri.Host.EndsWith('.' + $query.Domain)
            }
            $engineMatches = @($result.engines).Count -gt 0
            foreach ($engine in @($result.engines)) {
                if ($engine -notin $query.ExpectedEngines) { $engineMatches = $false }
            }
            $text = [string]$result.title + ' ' + [string]$result.content
            $topicMatches = $true
            foreach ($pattern in $query.TopicPatterns) {
                if ($text -notmatch $pattern) { $topicMatches = $false }
            }
            $parsedDate = [DateTimeOffset]::MinValue
            $hasDate = $false
            if ($result.publishedDate) {
                $hasDate = [DateTimeOffset]::TryParse([string]$result.publishedDate,
                    [Globalization.CultureInfo]::InvariantCulture,
                    [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$parsedDate)
            }
            $recent = $hasDate -and $parsedDate -ge [DateTimeOffset]::UtcNow.AddHours(-48) -and $parsedDate -le [DateTimeOffset]::UtcNow.AddHours(2)
            if ($recent -and $topicMatches) { $recentCount++ }
            $evaluated += [ordered]@{
                title = $result.title; url = $result.url; engines = @($result.engines)
                published_date = $result.publishedDate; content = $result.content
                domain_matches = $domainMatches; engine_matches = $engineMatches
                topic_matches = $topicMatches; recent_date = $recent
            }
        }
        $relevantCount = @($evaluated | Where-Object { $_.domain_matches -and $_.engine_matches -and $_.topic_matches }).Count
        $reasons = @()
        $warnings = @()
        if ($relevantCount -lt $query.MinimumRelevant) { $reasons += 'Too few relevant results among the first five.' }
        if (@($evaluated | Where-Object { -not $_.domain_matches }).Count) { $reasons += 'A result violates the requested domain restriction or has an invalid URL.' }
        if (@($evaluated | Where-Object { -not $_.engine_matches }).Count) { $reasons += 'Unexpected engine results; engine isolation failed.' }
        if ($query.RequireRecentDate -and $recentCount -eq 0) { $reasons += 'No relevant result among the first five has a usable recent publication timestamp.' }
        if ($query.ExpectedUrl -and $query.ExpectedUrl -notin @($results.url)) { $reasons += 'The known official repository was not returned.' }
        # A useful backup can satisfy the request while another engine fails.
        # Record degraded coverage explicitly without calling it healthy.
        if ($response.unresponsive_engines) { $warnings += 'Degraded coverage: one or more selected engines failed.' }
        $check = [ordered]@{
            label = $query.Label; query = $query.Query; required = $query.Required
            seconds = [Math]::Round($timer.Elapsed.TotalSeconds, 2)
            status = $(if ($results.Count -gt 0) { 'results_returned' } else { 'no_results' })
            relevance_check_passed = $reasons.Count -eq 0; reasons = $reasons; warnings = $warnings
            engine_coverage_healthy = -not [bool]$response.unresponsive_engines
            count = $results.Count; checked_count = $topResults.Count; relevant_count = $relevantCount
            recent_dated_count = $recentCount; failed_engines = @($response.unresponsive_engines)
            results = $evaluated
        }
        $verdict = if ($check.relevance_check_passed) { 'PASS' } else { 'FAIL' }
        Write-Host ("{0}: {1}; {2}/{3} relevant; {4} results in {5}s" -f $query.Label, $verdict, $relevantCount, $topResults.Count, $results.Count, $check.seconds)
        foreach ($result in ($topResults | Select-Object -First 3)) {
            Write-Host ('  ' + $result.title)
            Write-Host ('  ' + $result.url)
        }
        foreach ($reason in $reasons) { Write-Host ('  ' + $reason) -ForegroundColor Yellow }
        foreach ($warning in $warnings) { Write-Host ('  ' + $warning) -ForegroundColor Yellow }
        if ($response.unresponsive_engines) {
            Write-Host ('  Failed engines: ' + (ConvertTo-Json -InputObject $response.unresponsive_engines -Compress -Depth 6))
        }
    } catch {
        $timer.Stop()
        $check = [ordered]@{
            label = $query.Label; query = $query.Query; required = $query.Required
            seconds = [Math]::Round($timer.Elapsed.TotalSeconds, 2)
            status = 'error'; error = $_.Exception.Message; count = 0; relevance_check_passed = $false
        }
        Write-Host ($query.Label + ': FAIL; ' + $_.Exception.Message) -ForegroundColor Yellow
    }
    $checks += $check
    # Keep probes sequential and spaced rather than flooding free upstreams.
    Start-Sleep -Milliseconds 600
}
$requiredChecksPassed = @($checks | Where-Object { $_.required -and -not $_.relevance_check_passed }).Count -eq 0
$projectRoot = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$reportDirectory = Join-Path $projectRoot '.benchmarks'
New-Item -ItemType Directory -Path $reportDirectory -Force | Out-Null
$reportPath = Join-Path $reportDirectory 'searxng_probe.json'
$report = [ordered]@{
    tested_at = (Get-Date).ToUniversalTime().ToString('o'); required_checks_passed = $requiredChecksPassed
    note = 'Small relevance smoke test only. Does not verify source claims, article access, or broad search reliability.'
    checks = $checks
}
$serialized = ConvertTo-Json -InputObject $report -Depth 12
[IO.File]::WriteAllText($reportPath, $serialized, (New-Object Text.UTF8Encoding $false))
$stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfffZ')
[IO.File]::WriteAllText((Join-Path $reportDirectory ('searxng_probe_' + $stamp + '.json')), $serialized, (New-Object Text.UTF8Encoding $false))
Write-Host ('Required relevance checks passed: ' + $requiredChecksPassed)
Write-Host ('Detailed report saved to: ' + $reportPath)
if (-not $requiredChecksPassed) { throw 'Search quality checks failed. Review the report before connecting Jarvis.' }
