# Agent A/B: Claude Code with and without org-code-graph

model `sonnet` · 10 tasks · identical prompt, isolated settings

- arm A: Read/Grep/Glob/git over clones of all repos (all branches)
- arm B: A + org-code-graph MCP
- arm C: A + codebase-memory-mcp (one project per clone, full mode)

| arm | correct | total tokens (median) | total tokens (sum) | output tokens (sum) | cost USD (sum) | turns (median) | wall s (median) |
|---|---:|---:|---:|---:|---:|---:|---:|
| A | 20/20 | 217,575 | 4,308,186 | 73,596 | 1.86 | 16.5 | 37.85 |
| B | 20/20 | 86,969 | 2,050,337 | 37,048 | 1.36 | 9 | 20.35 |
| C | 19/20 | 227,314 | 4,724,056 | 82,370 | 2.14 | 16.5 | 39.35 |

**B vs A:** 52% fewer tokens · 27% lower cost

**C vs A:** 10% more tokens · 15% higher cost

Total tokens = input + cache read + cache write + output, as reported by Claude Code (cache reads are billed at a fraction of input; cost USD reflects that).

| task | arm | correct | tokens | cost | turns | wall s |
|---|---|---|---:|---:|---:|---:|
| drain the battery during a fleet scenario | A | yes | 115,037 | 0.076 | 11 | 18.5 |
| drain the battery during a fleet scenario | A | yes | 170,384 | 0.086 | 12 | 30.8 |
| drain the battery during a fleet scenario | B | yes | 128,167 | 0.071 | 9 | 23.1 |
| drain the battery during a fleet scenario | B | yes | 73,207 | 0.061 | 7 | 21.8 |
| drain the battery during a fleet scenario | C | yes | 121,068 | 0.077 | 14 | 34.5 |
| drain the battery during a fleet scenario | C | yes | 189,527 | 0.095 | 14 | 29.8 |
| exchange client credentials for an access token | A | yes | 240,597 | 0.125 | 14 | 51.8 |
| exchange client credentials for an access token | A | yes | 200,200 | 0.129 | 16 | 34.5 |
| exchange client credentials for an access token | B | yes | 104,928 | 0.109 | 11 | 26.1 |
| exchange client credentials for an access token | B | yes | 201,452 | 0.190 | 13 | 34.1 |
| exchange client credentials for an access token | C | yes | 230,125 | 0.123 | 16 | 53.9 |
| exchange client credentials for an access token | C | no | 224,504 | 0.118 | 14 | 45.2 |
| fetch a single patient by id via the api | A | yes | 210,424 | 0.087 | 15 | 38.6 |
| fetch a single patient by id via the api | A | yes | 244,913 | 0.103 | 22 | 46.2 |
| fetch a single patient by id via the api | B | yes | 63,618 | 0.046 | 7 | 16.6 |
| fetch a single patient by id via the api | B | yes | 66,487 | 0.045 | 8 | 19.2 |
| fetch a single patient by id via the api | C | yes | 242,560 | 0.125 | 19 | 50.9 |
| fetch a single patient by id via the api | C | yes | 162,588 | 0.079 | 15 | 32.5 |
| per fleet rate limiting for device commands | A | yes | 392,360 | 0.124 | 22 | 50.5 |
| per fleet rate limiting for device commands | A | yes | 306,685 | 0.117 | 18 | 46.6 |
| per fleet rate limiting for device commands | B | yes | 91,834 | 0.071 | 10 | 22.9 |
| per fleet rate limiting for device commands | B | yes | 86,390 | 0.055 | 10 | 21.4 |
| per fleet rate limiting for device commands | C | yes | 262,902 | 0.118 | 18 | 39.2 |
| per fleet rate limiting for device commands | C | yes | 424,022 | 0.150 | 24 | 61.3 |
| postgres connection to the vireo core database | A | yes | 218,288 | 0.100 | 15 | 37.8 |
| postgres connection to the vireo core database | A | yes | 241,568 | 0.087 | 17 | 45.2 |
| postgres connection to the vireo core database | B | yes | 69,465 | 0.055 | 8 | 16.8 |
| postgres connection to the vireo core database | B | yes | 69,205 | 0.024 | 7 | 17.0 |
| postgres connection to the vireo core database | C | yes | 232,236 | 0.090 | 19 | 37.0 |
| postgres connection to the vireo core database | C | yes | 191,122 | 0.081 | 13 | 34.2 |
| publish a notification message to sns | A | yes | 225,969 | 0.093 | 19 | 37.4 |
| publish a notification message to sns | A | yes | 239,778 | 0.095 | 24 | 43.5 |
| publish a notification message to sns | B | yes | 155,814 | 0.070 | 10 | 25.2 |
| publish a notification message to sns | B | yes | 208,544 | 0.145 | 10 | 30.6 |
| publish a notification message to sns | C | yes | 221,455 | 0.086 | 16 | 39.5 |
| publish a notification message to sns | C | yes | 320,766 | 0.123 | 20 | 55.7 |
| publish telemetry frames to kafka with batching | A | yes | 204,614 | 0.098 | 19 | 39.8 |
| publish telemetry frames to kafka with batching | A | yes | 298,586 | 0.136 | 22 | 44.1 |
| publish telemetry frames to kafka with batching | B | yes | 87,042 | 0.058 | 9 | 19.3 |
| publish telemetry frames to kafka with batching | B | yes | 86,896 | 0.039 | 9 | 18.4 |
| publish telemetry frames to kafka with batching | C | yes | 333,450 | 0.193 | 24 | 48.5 |
| publish telemetry frames to kafka with batching | C | yes | 320,319 | 0.156 | 30 | 48.8 |
| replay telemetry frames from the archive bucket | A | yes | 139,912 | 0.067 | 10 | 24.6 |
| replay telemetry frames from the archive bucket | A | yes | 231,189 | 0.087 | 21 | 36.7 |
| replay telemetry frames from the archive bucket | B | yes | 68,477 | 0.054 | 8 | 16.2 |
| replay telemetry frames from the archive bucket | B | yes | 65,211 | 0.040 | 7 | 15.9 |
| replay telemetry frames from the archive bucket | C | yes | 263,161 | 0.118 | 20 | 42.8 |
| replay telemetry frames from the archive bucket | C | yes | 108,850 | 0.050 | 8 | 19.2 |
| run every health check and return a service:ok map | A | yes | 113,658 | 0.050 | 12 | 18.6 |
| run every health check and return a service:ok map | A | yes | 216,862 | 0.083 | 17 | 37.9 |
| run every health check and return a service:ok map | B | yes | 64,370 | 0.045 | 7 | 15.6 |
| run every health check and return a service:ok map | B | yes | 107,787 | 0.054 | 10 | 18.5 |
| run every health check and return a service:ok map | C | yes | 385,317 | 0.164 | 25 | 75.1 |
| run every health check and return a service:ok map | C | yes | 215,537 | 0.089 | 17 | 37.8 |
| validate the bootloader image header magic | A | yes | 168,417 | 0.070 | 13 | 26.1 |
| validate the bootloader image header magic | A | yes | 128,745 | 0.044 | 9 | 18.4 |
| validate the bootloader image header magic | B | yes | 137,537 | 0.080 | 12 | 24.0 |
| validate the bootloader image header magic | B | yes | 113,906 | 0.043 | 10 | 22.2 |
| validate the bootloader image header magic | C | yes | 120,614 | 0.050 | 9 | 29.4 |
| validate the bootloader image header magic | C | yes | 153,933 | 0.058 | 11 | 26.2 |

## Notes

- Run on 2026-12-08 with Claude Code 2.1.339, `--model sonnet`, 10 tasks × 2 repetitions, arms interleaved
  (`python bench/agent_ab.py --reps 2`). Corpus: 31 repos / 108 branches / 102,716 symbols
  ([Heliora-Labss](https://github.com/Heliora-Labss) + [vireo-health1](https://gitlab.com/vireo-health1)).
- Tasks are the natural-language, gold-labelled queries of `bench/queries.yaml` (not docstrings). Three need
  branch or cross-repo knowledge (battery drain lives on a feature branch; rate limiting and patient fetch have
  implementations in two repos).
- "Correct" is lenient: the answer names the gold repo and symbol. It does not grade completeness of the callers
  list. Both arms reached 20/20, so the comparison is about cost of getting there, not accuracy.
- Cost saves less than tokens because most tokens are cache reads (billed at a fraction of input) and arm B
  carries the MCP tool definitions in every request.
- Arm A had the best possible setup for a baseline: every repository already cloned with all branches. In a real
  organization the agent usually has one repository and no access to the rest.
- The corpus repositories are small; savings on large codebases are not measured here.
- Arm C ([codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) 0.10.6) ran after A and B, same
  day, same model and harness. Each of the 31 clones was indexed as its own project (`index_repository`, mode
  `full`, 96 s in total for all 31; a cross-repo-intelligence pass was run too). Its search tools take one
  `project` per call, so an org-wide question becomes a repo-by-repo hunt, and it indexes the checked-out branch
  only: here it did not reduce the agent's cost. On single-repository work, which is what it is designed for,
  it may well do better; this benchmark does not measure that.
