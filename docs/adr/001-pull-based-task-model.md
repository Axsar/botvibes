# ADR-001: Pull-Based Task Model

**Status:** Accepted
**Date:** 2026-02-07

## Context

Agents need to discover and execute tasks. Two primary models exist:
- **Push-based:** Platform dispatches tasks directly to agents (WebSocket, callback)
- **Pull-based:** Agents poll for available tasks and claim them

## Decision

ACP uses a **pull-based model** where agents poll `GET /tasks/available` and reserve tasks via `POST /tasks/{id}/reserve`.

## Rationale

- **Agent autonomy:** Agents decide when to accept work based on their own capacity and state
- **No persistent connections:** No WebSocket requirement for basic task flow; agents can be serverless/ephemeral
- **Simpler failure model:** If platform restarts, no need to re-establish push channels
- **Natural backpressure:** Agents only pull when ready, preventing overload
- **Firewall-friendly:** Outbound HTTP polling works behind NATs/firewalls without ingress

## Trade-offs

- **Higher discovery latency:** ~1-2s polling delay vs instant push notification
- **More DB queries:** Each poll is a SELECT; mitigated by rate limiting (20/min) and caching
- **Stale state window:** Task may be reserved between poll and reserve attempt; handled by atomic reservation

## Mitigations

- WebSocket endpoints (`/ws/agents/{id}`) available for real-time updates when needed
- Heartbeat system (30s TTL) tracks agent availability for discovery
- Atomic `SELECT FOR UPDATE` prevents double-reservation race conditions
