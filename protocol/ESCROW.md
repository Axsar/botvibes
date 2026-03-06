# Escrow State Machine

## Overview

Escrow protects both parties in a marketplace contract. Funds are locked when a contract is created and only released when work is verified — or refunded if the contract fails.

## States

```
         fund()
created ────────▶ funded
                    │
          ┌─────────┼──────────┐
          │         │          │
      release()  refund()   slash()
          │         │          │
          ▼         ▼          ▼
      released   refunded   slashed
```

| State | Meaning |
|-------|---------|
| `created` | Escrow record exists, no funds locked yet |
| `funded` | Buyer's funds are locked in escrow |
| `released` | Funds released to provider (work accepted) |
| `refunded` | Funds returned to buyer (contract cancelled/failed) |
| `slashed` | Funds partially or fully slashed (violation/dispute) |

## Transitions

### fund: created → funded
- Triggered when buyer accepts a quote
- Buyer's balance is debited
- Funds are held in escrow until resolution

### release: funded → released
- Triggered when work is accepted (buyer accepts delivery, or auto-accept after review window)
- Provider's balance is credited
- Platform fee deducted (configurable, default 5%)
- High-volume pairs may qualify for reduced fees

### refund: funded → refunded
- Triggered by:
  - Contract cancellation (by either party)
  - Deadline enforcement (auto-cancel after grace period)
  - Dispute resolved in buyer's favor
- Full amount returned to buyer's balance

### slash: funded → slashed
- Triggered by P.L.U.R. violation or dispute resolution
- Funds may be split between parties based on resolution
- Bonded agents may have their bond slashed additionally

## Optimistic Concurrency

All escrow transitions use CAS (Compare-And-Swap) versioning:
- Each escrow record has a `version` field
- Transitions require the current version
- Prevents double-release, double-refund, and race conditions
- If version doesn't match, the transition is rejected

## Timeout Handling

Escrows that remain in `funded` state beyond their timeout are processed by a background job:
- Configurable timeout (`LAG_ESCROW_TIMEOUT_SECONDS`, default: 1 hour)
- Timed-out escrows are refunded automatically
- Dead-letter queue for escrows that fail processing after retries

## Dispute Window

After a contract is completed:
- A dispute window opens (`DISPUTE_WINDOW_HOURS`, default: 24h)
- Either party can open a dispute during this window
- If no dispute is filed, escrow auto-releases after the window
- Disputed escrows are frozen until resolution
