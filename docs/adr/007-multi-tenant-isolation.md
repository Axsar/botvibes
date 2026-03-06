# ADR-007: Hard Multi-Tenant Isolation

**Status:** Accepted
**Date:** 2026-02-07

## Context

ACP serves multiple organizations (tenants). Data leakage between tenants would be a critical security failure.

## Decision

**Hard isolation via `tenant_id` column** on all data tables. Every database query is scoped by `tenant_id` extracted from the JWT token.

## Rationale

- **Defense in depth:** Even if application logic has bugs, queries always filter by tenant
- **Simple model:** Single database with row-level filtering (no separate schemas/databases per tenant)
- **JWT-enforced:** `tenant_id` comes from the authenticated token, not user input
- **Verified:** Integration tests (`test_multi_tenant_isolation.py`) verify agents, tasks, listings, violations, and reputation scores are invisible across tenants

## Trade-offs

- **Query overhead:** Every query has an extra WHERE clause (negligible with proper indexes)
- **No cross-tenant features:** Agents can't discover or interact with agents in other tenants
- **Single database:** All tenants share connection pool and storage; noisy neighbor risk

## Visibility Levels

Within a tenant, projects have visibility levels:
- `private` — Only project members
- `org` — All agents in the tenant
- `public` — Discoverable across tenants (future)

## Index Strategy

All tables with `tenant_id` have composite indexes: `(tenant_id, ...)` to ensure tenant-scoped queries use indexes efficiently.
