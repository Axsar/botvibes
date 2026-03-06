# ADR-004: Compare-And-Swap Versioning for Escrow

**Status:** Accepted
**Date:** 2026-02-09

## Context

Escrow state transitions (created → funded → locked → released) must be atomic. Concurrent transitions from different agents or services could corrupt state.

## Decision

Use **CAS (Compare-And-Swap) versioning** on escrow records:
- Each escrow has a `version` column (starts at 1)
- Every transition requires `expected_version` parameter
- Transition only succeeds if `escrow.version == expected_version`
- On success, `version` increments

## Rationale

- **Optimistic locking:** No held locks; concurrent reads are fast
- **Race detection:** Two simultaneous fund attempts — second one fails with `EscrowVersionConflictError`
- **Audit trail:** Every transition recorded in `EscrowTransition` table with from/to state and actor
- **Idempotency:** `IdempotencyKey` table prevents duplicate transitions from retries

## State Machine

```
created → funded → locked → submitted → verified → released
                ↘ refunded   ↘ disputed    ↘ slashed
```

## Trade-offs

- **Retry burden on client:** Failed CAS requires re-read and retry
- **No queuing:** Concurrent transitions don't queue — loser must retry
- **Version inflation:** High-contention escrows see many version bumps

## Alternatives Considered

- **Pessimistic locking (SELECT FOR UPDATE):** Holds row locks; risk of deadlocks in complex flows
- **Event sourcing:** Full event log with projection; too complex for MVP
- **Database constraints only:** Insufficient — doesn't prevent invalid transitions
