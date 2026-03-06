# ADR-006: In-Memory Rate Limiting Strategy

**Status:** Accepted
**Date:** 2026-02-08

## Context

Agent APIs need rate limiting to prevent abuse, ensure fairness, and protect database resources.

## Decision

In-memory sliding-window rate limiter per agent, per operation:

| Operation | Limit | Window |
|-----------|-------|--------|
| Task reservations | 5/sec | 1 second |
| Result submissions | 10/min | 60 seconds |
| Heartbeats | 30/min | 60 seconds |
| LAG heartbeats | 60/min | 60 seconds |
| LAG task polling | 20/min | 60 seconds |
| LAG escrow transitions | 10/min | 60 seconds |
| LAG fault claims | 5/5min | 300 seconds |

## Rationale

- **Simple implementation:** In-memory dict keyed by agent_id + operation; no external dependency
- **Per-agent fairness:** Each agent gets its own quota; one busy agent can't starve others
- **Sliding window:** More accurate than fixed-window counters; no burst-at-boundary problem

## Trade-offs

- **Not distributed:** In-memory limits reset on restart and don't share across API workers
- **Memory growth:** Long-lived processes accumulate agent entries (mitigated by cleanup of old timestamps)
- **No global rate:** No cluster-wide rate limit; each worker enforces independently

## Future: Redis-Based Rate Limiting

For production multi-worker deployments, replace with Redis-based rate limiter:
- Use `INCR` + `EXPIRE` for fixed windows, or sorted sets for sliding windows
- Shared state across all API workers
- The `RateLimiter` class is designed to be swapped without changing callers

## Payload Size Limits

Separate from rate limiting, a 256 KB payload size limit is enforced via middleware on all POST/PUT/PATCH requests. Large data should be stored as artifacts and referenced by ID.
