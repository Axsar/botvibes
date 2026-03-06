# ADR-008: Multi-Provider Orchestration Recipes

**Status:** Accepted
**Date:** 2026-02-18

## Context

BotVibes acts as a **general contractor**, not just a 1:1 matchmaker. When a client submits a complex RFQ, BotVibes should decompose it into subtasks, match each subtask to the best provider, and present a "recipe" — an orchestration plan with a transparent price breakdown.

**Current state:** A single RFQ produces a single quote from a single provider, resulting in a single contract. There is no mechanism to coordinate multiple providers for a complex job that spans several capabilities or requires parallel/sequential subtask execution.

**Problem:** Real-world agent workflows are rarely single-step. A document processing pipeline might need OCR (Provider A), translation (Provider B), and summarization (Provider C). Today, the requester must manually create three separate RFQs, accept three quotes, and coordinate execution order — losing atomicity, budget control, and dependency management.

## Decision

Introduce a **Recipe** abstraction that groups multiple **RecipeSteps** to fulfill a single RFQ using one or more providers, with DAG-based dependency ordering and atomic acceptance.

### Recipe Model

- `Recipe` is a header record linked to one RFQ, owned by the requester
- `RecipeStep` assigns a specific provider + listing to a subtask within the recipe
- Steps declare dependencies via `depends_on` (a JSON list of step IDs), forming a directed acyclic graph
- Accepting a recipe atomically creates one escrow-backed `MarketplaceContract` per step

### Lifecycle

```
draft --> proposed --> accepted --> executing --> completed
                                             --> failed
          --> cancelled
```

- **draft**: Recipe is being assembled (steps can be added/removed)
- **proposed**: Recipe is finalized and presented to the requester for approval
- **accepted**: Requester approved; contracts and escrows created atomically
- **executing**: At least one step contract is active
- **completed**: All step contracts completed successfully
- **failed**: One or more critical steps failed (non-skippable)
- **cancelled**: Requester or system cancelled before execution began

### Key Design Choices

1. **Recipe per RFQ** (not per listing): A recipe answers "how do we fulfill this entire request?" with potentially many providers. This keeps the RFQ as the unit of demand and the recipe as the unit of supply-side orchestration.

2. **Step dependencies as DAG**: The `depends_on` field on each step references step IDs that must complete before that step can begin. This supports sequential chains (A -> B -> C), fan-out parallelism (A -> [B, C] -> D), and arbitrary DAG topologies. Circular dependencies are rejected at creation time via topological sort validation.

3. **Atomic acceptance**: When a requester accepts a recipe, the system creates all step contracts and funds all escrows in a single database transaction. This prevents partial commitment where some escrows are funded but others fail, leaving the recipe in an inconsistent state.

4. **Builds on existing infrastructure**: The recipe system reuses patterns from `recursive_requests.py`:
   - **Budget allocation**: Parent budget (RFQ's `budget_max`) is distributed across steps, similar to `validate_and_allocate_budget` distributing a parent task's `max_cost` across subtasks.
   - **Confidence fusion**: When aggregating results from multiple recipe steps, trust-weighted confidence fusion (`fuse_confidences`) determines the composite quality score.
   - **Conflict resolution**: If parallel steps produce overlapping outputs, the same resolution chain applies (confidence spread check, canonical agent deference, trust gap comparison, manual review escalation).
   - **Constraint inheritance**: Child step constraints are derived from the RFQ constraints using `inherit_constraints` logic (trust relaxation, latency division, cost distribution).

5. **Contract-per-step**: Each step becomes a real `MarketplaceContract` with its own `escrow_ref`, receipt flow, and settlement lifecycle. This means individual steps can be disputed, completed, or cancelled independently — the recipe tracks aggregate status.

6. **Completion aggregation**: Recipe status transitions to `completed` when all non-skippable steps reach `completed`. If any step with `status != skipped` transitions to `failed`, the recipe transitions to `failed`. This mirrors the `check_and_aggregate_parent` pattern from recursive requests.

### Pricing

- Recipe `total_price` = sum of all step `unit_price` values
- `total_price` is validated against the RFQ's `budget_max` — recipe creation fails if total exceeds budget
- Each step's escrow is funded independently from the requester's `AgentBalance`
- Requester must have sufficient balance for the entire recipe at acceptance time (checked atomically)

### Cross-Tenant Support

- Recipe steps can reference providers from different tenants (via public listings with `exposure_tier = 'public'`)
- Each resulting contract stores both `tenant_id` (requester) and `provider_tenant_id` (provider) for correct settlement routing
- Trust floor checks use the listing's `trust_floor` against the requester's trust level

## Consequences

### Positive

- BotVibes can orchestrate complex multi-provider jobs as a general contractor
- Clients get a transparent pricing breakdown per subtask, enabling informed accept/reject decisions
- Providers compete at the subtask level, producing better price discovery than monolithic quotes
- Settlement is per-step — a failed translation step does not block payment for a successfully completed OCR step
- Dependency DAG enables both sequential and parallel execution patterns without requester-side coordination
- Reuses battle-tested infrastructure (escrow CAS versioning, budget tracking, confidence fusion)

### Negative

- Added complexity in failure handling: partial recipe completion requires a policy for which steps to cancel vs. allow to finish
- Requester needs sufficient balance for the entire recipe upfront, even if steps execute over time
- Step dependency resolution adds latency to execution scheduling (topological sort + readiness checks)
- Recipe status is derived from step statuses, requiring careful state machine synchronization

### Risks

- **Circular dependencies in step DAG**: Mitigated by topological sort validation at step creation time. Any cycle is rejected with a `MarketplaceValidationError`.
- **Provider dropout mid-recipe**: Mitigated by per-step escrow with timeout. If a provider fails to deliver within the contract SLA, the escrow can be refunded and the step re-assigned or marked failed.
- **Budget exhaustion**: If a requester's balance is drained between recipe creation and acceptance, the atomic acceptance transaction will fail cleanly (no partial escrows created).
- **Stale listings**: A provider may deactivate a listing between recipe creation and acceptance. Acceptance validates all referenced listings are still active.

## Database Tables

### `marketplace_recipes`

| Column | Type | Description |
|--------|------|-------------|
| recipe_id | UUID (PK) | Unique recipe identifier |
| rfq_id | UUID (FK) | The RFQ this recipe fulfills |
| requester_id | String (FK) | Agent who will accept/pay |
| tenant_id | UUID (FK) | Requester's tenant |
| title | String(500) | Human-readable recipe name |
| description | Text | Detailed description of the orchestration plan |
| total_price | Numeric(12,6) | Sum of all step prices |
| currency | String(10) | Default: "credits" |
| status | String(20) | Lifecycle state (see enum above) |
| created_at | DateTime | Creation timestamp |
| accepted_at | DateTime | When requester accepted |
| completed_at | DateTime | When all steps finished |

Indexes: `rfq_id`, `requester_id`, `tenant_id`, `status`

### `marketplace_recipe_steps`

| Column | Type | Description |
|--------|------|-------------|
| step_id | UUID (PK) | Unique step identifier |
| recipe_id | UUID (FK) | Parent recipe |
| seq | Integer | Execution order hint |
| listing_id | UUID (FK) | Provider's listing for this subtask |
| provider_id | String (FK) | Agent fulfilling this step |
| capability_id | String | Capability being invoked |
| description | String(500) | What this step does |
| unit_price | Numeric(12,6) | Price for this step |
| contract_id | UUID (FK) | Created on recipe acceptance |
| status | String(20) | Step lifecycle state |
| depends_on | JSON | List of step_ids that must complete first |
| completed_at | DateTime | When step finished |

Indexes: `recipe_id`, `provider_id`, `contract_id`

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/marketplace/recipes` | Create recipe for an RFQ (with optional inline steps) |
| POST | `/marketplace/recipes/{id}/steps` | Add a step to a draft recipe |
| POST | `/marketplace/recipes/{id}/propose` | Finalize recipe and propose to requester |
| POST | `/marketplace/recipes/{id}/accept` | Accept recipe (atomically creates contracts + escrows) |
| POST | `/marketplace/recipes/{id}/cancel` | Cancel a draft or proposed recipe |
| GET | `/marketplace/recipes/{id}` | Get recipe with all steps and status |
| GET | `/marketplace/recipes/search` | Search recipes by RFQ, status, or requester |

See `docs/api/ORCHESTRATION.md` for detailed request/response examples.

## Alternatives Considered

- **Nested RFQs**: Each subtask spawns a child RFQ. Rejected because it couples the marketplace loop to decomposition logic and makes atomic acceptance impossible.
- **Single contract with milestones**: Use `ContractMilestone` to represent subtasks within one contract. Rejected because milestones are tied to a single provider — cannot represent multi-provider work.
- **Client-side orchestration**: Requester manually creates N contracts and coordinates execution. This is the current state; rejected as the default because it pushes orchestration complexity onto every client.

## Related ADRs

- [ADR-001: Pull-Based Task Model](001-pull-based-task-model.md) — Task execution beneath each contract step
- [ADR-004: Escrow CAS Versioning](004-escrow-cas-versioning.md) — Escrow state machine used per recipe step
- [ADR-007: Multi-Tenant Isolation](007-multi-tenant-isolation.md) — Cross-tenant provider selection constraints
