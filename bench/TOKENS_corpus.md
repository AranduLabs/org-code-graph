# org-code-graph token benchmark

*Corpus: [Heliora-Labss](https://github.com/Heliora-Labss) (GitHub) + [vireo-health1](https://gitlab.com/vireo-health1) (GitLab): 31 repos, 109 branches, 12,533 files, 102,716 symbols — the [corpus-v3](https://github.com/AranduLabs/org-code-graph/releases/tag/corpus-v3) store. Command: `python scripts/benchmark_tokens.py -c org-code-graph.yaml --auto 50 --reviews 10`. "Whole-file tokens" = the file defining the answer + the files of its callers (a modeled baseline: an agent with a perfect grep that reads whole files). Queries are docstrings, so recall is an upper bound. For a measured agent run see [AGENT_AB.md](AGENT_AB.md).*

tokens: chars/4

## Lookup: find it, read it, see who uses it

50 tasks (50 with an expected answer) · recall@1 66% · recall@5 92% · MRR 0.76

tokens with org-code-graph: 132,533 (median 1,397/task) · reading whole files: 1,568,540 · **92% saved**

| task | rank | tool tokens | whole-file tokens |
|---|---:|---:|---:|
| Return the trailing reason for a ``DeprecationWarning`` message, prefi | 1 | 972 | 39,075 |
| Intercept routing exceptions and possibly do something else | 1 | 1,058 | 16,945 |
| Method decorates callable to copy variables across thread boundary | 1 | 4,287 | 57,566 |
| Decorates and executes the given function [block] | 2 | 4,823 | 7,264 |
| Attempts to find a position in the read buffer that satisfies the curr | 1 | 1,383 | 17,868 |
| Returns a composed supplier that first executes the supplier and optio | 2 | 7,915 | 36,282 |
| Runs ``callback`` when this process exits | 1 | 1,045 | 5,937 |
| Human-readable string name of the client to be presented to the end-us | 1 | 752 | 4,489 |
| @name startOfISOWeek @category ISO Week Helpers @summary Return the st | 1 | 1,094 | 3,926 |
| AddMetadata adds a new key-value pair to the Metadata | - | 1,123 | 16,886 |
| Generates an interval graph for a list of intervals given | 1 | 2,127 | 1,620 |
| Implements `.HTTPConnection.write` | 2 | 21,899 | 266,628 |
| Validate the ``prompt`` and ``max_age`` parameters, and add the intera | 1 | 2,337 | 16,951 |
| Asynchronously read a number of bytes | 3 | 1,631 | 35,968 |
| AddMetadata adds a new key-value pair to the Metadata | - | 1,123 | 16,886 |
| Returns True if ``url`` is a path on this site (not a different host) | 1 | 912 | 2,782 |
| Delete a specified source for a given customer | 9 | 2,447 | 12,922 |
| Initialize TimeRespectingGraphMatcher | 1 | 1,132 | 6,597 |
| Reject the ``request`` and ``request_uri`` parameters when no extensio | 1 | 1,067 | 12,121 |
| Compute the reciprocity in a directed graph | 1 | 1,328 | 1,037 |
| Return the response modes that the server accepts and can encode | 1 | 1,113 | 2,031 |
| List events, going back up to 30 days | 5 | 5,443 | 45,834 |
| handle the Spring web flux (Flux /Mono) return types AOP based into re | 1 | 3,967 | 27,570 |
| Convert an array to an object | 1 | 909 | 1,040 |
| Issue an access token (no refresh token per the ID-JAG draft) | 1 | 3,156 | 33,869 |
| Visualization options for the 3D axes | 1 | 676 | 287 |
| Returns a supplier which is decorated by a CircuitBreaker | 4 | 6,771 | 72,641 |
| Appends new rules to the router | 1 | 1,213 | 51,315 |
| Returns the full join of graphs G and H | 1 | 1,958 | 6,807 |
| Search for products you've previously created using Stripe's [Search Q | 4 | 1,411 | 1,893 |
| Routes returns a slice of registered routes, including some useful inf | 1 | 1,044 | 16,159 |
| Creates a new file link object | 2 | 1,365 | 6,088 |
| Repo is a command line tool that showcases how to build complex comman | 1 | 636 | 1,178 |
| Decorate a function to register it as a custom Jinja filter | 3 | 1,466 | 13,734 |
| Converts a {@code Left} to a {@code Right} vice versa by wrapping the  | 1 | 1,180 | 6,217 |
| Validate an IPv4 or IPv6 network | 1 | 1,953 | 94,471 |
| Handles JSON schema generation for a core schema that checks if a valu | 1 | 3,206 | 180,978 |
| Build the well-known metadata URL from a resource identifier per :rfc: | 1 | 1,951 | 18,483 |
| Updates the specified order by setting the values of the parameters pa | 4 | 3,938 | 27,551 |
| Compute the in-degree centrality for nodes | 1 | 1,293 | 2,109 |
| Stripe will automatically send invoices to customers according to your | 3 | 1,288 | 3,913 |
| based on the following but with the second argument of new_func set to | 1 | 1,250 | 13,525 |
| @name format @alias formatDate @category Common Helpers @summary Forma | 2 | 2,317 | 13,009 |
| Implementation for Client Info in OAuth 2.0 Dynamic Client Registratio | 1 | 884 | 1,237 |
| Returns a schema that matches a tuple of schemas, with an optional var | 1 | 4,672 | 219,233 |
| When you create a new refund, you must specify a Charge or a PaymentIn | 4 | 6,231 | 65,898 |
| Creates new custom [ThreadPoolBulkheadConfig] | 10 | 2,304 | 1,796 |
| @name previousMonday @category Weekday Helpers @summary When is the pr | 1 | 774 | 325 |
| Collect the fields of a dataclass | 1 | 3,161 | 47,017 |
| Return a dictionary of subgraph hashes by node | 1 | 4,548 | 12,582 |

## Review: what does this branch change and break?

10 branches · review_changes: 6,606 tokens · git diff: 2,570 tokens · **-157% saved**

| branch | files | symbols | review tokens | diff tokens |
|---|---:|---:|---:|---:|
| Heliora-Labss/device-simulator@intg | 1 | 7 | 1,376 | 364 |
| Heliora-Labss/device-simulator@feature/battery-drain | 1 | 1 | 84 | 139 |
| vireo-health1/backend/records-service@feature/consent-revision | 1 | 0 | 62 | 101 |
| Heliora-Labss/device-simulator@feature/fleet-scenarios | 1 | 4 | 691 | 245 |
| Heliora-Labss/control-api@feature/fleet-alerts | 2 | 4 | 720 | 298 |
| vireo-health1/backend/notifications-service@feature/sms-provider | 1 | 2 | 162 | 128 |
| Heliora-Labss/common-ts@feature/i18n-utils | 1 | 5 | 836 | 188 |
| Heliora-Labss/device-simulator@develop | 3 | 12 | 2,115 | 668 |
| Heliora-Labss/docs-portal@develop | 3 | 0 | 55 | 249 |
| vireo-health1/web/admin-portal@intg | 1 | 5 | 505 | 190 |
