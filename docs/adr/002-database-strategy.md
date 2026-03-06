# ADR-002: SQLite for Development, PostgreSQL for Production

**Status:** Accepted
**Date:** 2026-02-07

## Context

ACP needs a relational database with async support, JSON columns, and ACID transactions.

## Decision

- **Development/Testing:** SQLite via `aiosqlite` with in-memory databases for tests
- **Production:** PostgreSQL 15+ via `asyncpg`
- **ORM:** SQLAlchemy 2.0 async with Alembic migrations

## Rationale

- **Zero-config development:** SQLite requires no external services; `create_all()` auto-creates tables
- **Fast test execution:** In-memory SQLite with `StaticPool` runs 1883 tests in ~50s
- **Production reliability:** PostgreSQL provides true `SELECT FOR UPDATE`, connection pooling, JSON operators, and full ACID guarantees
- **Migration safety:** Alembic handles schema evolution; baseline migration covers 38 tables

## Trade-offs

- **Behavioral differences:** SQLite `SELECT FOR UPDATE` is a no-op; PostgreSQL enforces row locking. Tests don't catch concurrency bugs.
- **JSON handling:** SQLite stores JSON as TEXT (setting `=None` stores `'null'`, not SQL NULL). PostgreSQL has native JSONB.
- **No pg-specific features in tests:** Array types, full-text search, advisory locks not tested in SQLite.

## Mitigations

- Integration tests cover the multi-step workflows most affected by locking
- JSON column gotchas documented in project memory
- CI can optionally run against PostgreSQL for pre-release validation
