"""Async Agent SDK for ACP with retry/backoff and optional Ed25519 signing."""

import json
import logging
import asyncio
import time
from typing import Dict, List, Optional

import httpx

from .client import (
    RequestSigner,
    CircuitBreaker,
    CircuitOpenError,
    _should_retry,
    _backoff_delay,
    _DEFAULT_MAX_RETRIES,
)

logger = logging.getLogger(__name__)


class AgentAsyncClient:
    """Async version of AgentClient for ACP.

    Uses httpx.AsyncClient for non-blocking HTTP calls.
    Supports retry with exponential backoff, circuit breaker,
    optional Ed25519 signing, and idempotency keys.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        agent_id: str,
        project_id: str,
        heartbeat_interval_sec: int = 10,
        timeout: int = 30,
        max_retries: int = _DEFAULT_MAX_RETRIES,
        signer: Optional[RequestSigner] = None,
        circuit_breaker: Optional[CircuitBreaker] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.agent_id = agent_id
        self.project_id = project_id
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.max_retries = max_retries
        self.signer = signer
        self.circuit_breaker = circuit_breaker

        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout,
        )

    async def _request(
        self,
        method: str,
        url: str,
        json_data: Optional[Dict] = None,
        idempotency_key: Optional[str] = None,
        params: Optional[Dict] = None,
    ) -> httpx.Response:
        """Make an async HTTP request with retry/backoff and optional signing."""
        if self.circuit_breaker and not self.circuit_breaker.allow_request():
            raise CircuitOpenError(
                f"Circuit breaker OPEN — requests to {self.base_url} are blocked"
            )

        body = json.dumps(json_data).encode() if json_data else b""
        path = url.replace(self.base_url, "")

        extra_headers: Dict[str, str] = {}
        if idempotency_key:
            extra_headers["Idempotency-Key"] = idempotency_key
        if self.signer:
            extra_headers.update(self.signer.sign_request(method, path, body))

        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self.client.request(
                    method,
                    url,
                    content=body if json_data else None,
                    headers=extra_headers if extra_headers else None,
                    params=params,
                )
                if _should_retry(response.status_code) and attempt < self.max_retries:
                    delay = _backoff_delay(attempt)
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = max(delay, float(retry_after))
                        except ValueError:
                            pass
                    logger.warning(
                        "Retryable %d from %s %s (attempt %d/%d, backoff %.1fs)",
                        response.status_code, method, path, attempt + 1,
                        self.max_retries, delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                if self.circuit_breaker:
                    if _should_retry(response.status_code):
                        self.circuit_breaker.record_failure()
                    else:
                        self.circuit_breaker.record_success()
                return response
            except httpx.TransportError as exc:
                last_exc = exc
                if self.circuit_breaker:
                    self.circuit_breaker.record_failure()
                if attempt < self.max_retries:
                    delay = _backoff_delay(attempt)
                    logger.warning(
                        "Transport error on %s %s: %s (attempt %d/%d, backoff %.1fs)",
                        method, path, exc, attempt + 1, self.max_retries, delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        if last_exc:
            raise last_exc
        raise RuntimeError("Unexpected retry loop exit")

    # ----- API methods -----

    async def register(self, descriptor: Dict, visibility: str = "private") -> Dict:
        """Register agent with its capabilities."""
        resp = await self._request(
            "POST", f"{self.base_url}/agents/register",
            json_data={
                "agent_id": self.agent_id,
                "project_id": self.project_id,
                "visibility": visibility,
                "descriptor": descriptor,
            },
        )
        resp.raise_for_status()
        return resp.json()

    async def heartbeat(self, status: str, queue_depth: int = 0, active_tasks: int = 0, metadata: Optional[Dict] = None) -> Dict:
        """Send heartbeat to signal availability."""
        resp = await self._request(
            "POST", f"{self.base_url}/agents/{self.agent_id}/heartbeat",
            json_data={"status": status, "queue_depth": queue_depth, "active_tasks": active_tasks, "metadata": metadata or {}},
        )
        resp.raise_for_status()
        return resp.json()

    async def query_tasks(
        self,
        capability: str,
        input_schema: str = "application/json",
        output_schema: str = "application/json",
        limit: int = 10,
    ) -> List[Dict]:
        """Query available tasks matching capability and schemas."""
        resp = await self._request(
            "GET", f"{self.base_url}/tasks/available",
            params={
                "capability": capability,
                "input_schema": input_schema,
                "output_schema": output_schema,
                "limit": limit,
            },
        )
        resp.raise_for_status()
        return resp.json()

    async def get_task(self, task_id: str) -> Dict:
        """Get task details (for polling result status)."""
        resp = await self._request("GET", f"{self.base_url}/tasks/{task_id}")
        resp.raise_for_status()
        return resp.json()

    async def create_subtask(
        self,
        parent_task_id: str,
        required_capability: str,
        payload_ref: str,
        input_schema: str = "application/json",
        output_schema: str = "application/json",
        constraints: Optional[Dict] = None,
        priority: str = "normal",
    ) -> Dict:
        """Create a subtask during execution (recursive delegation)."""
        body: Dict = {
            "required_capability": required_capability,
            "payload_ref": payload_ref,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "priority": priority,
        }
        if constraints:
            body["constraints"] = constraints
        resp = await self._request(
            "POST", f"{self.base_url}/tasks/{parent_task_id}/subtasks",
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def reserve_task(self, task_id: str, ttl_ms: int = 15000) -> Dict:
        """Reserve a task (atomic handshake)."""
        resp = await self._request(
            "POST", f"{self.base_url}/tasks/{task_id}/reserve",
            json_data={"agent_id": self.agent_id, "reservation_ttl_ms": ttl_ms},
        )
        resp.raise_for_status()
        return resp.json()

    async def dispatch_task(self, task_id: str) -> Dict:
        """Dispatch a reserved task to begin execution."""
        resp = await self._request(
            "POST", f"{self.base_url}/tasks/{task_id}/dispatch",
            json_data={"agent_id": self.agent_id},
        )
        resp.raise_for_status()
        return resp.json()

    async def submit_success(
        self, task_id: str, output_ref: str,
        confidence: Optional[float] = None, latency_ms: Optional[int] = None,
        subtasks: Optional[List[Dict]] = None, metadata: Optional[Dict] = None,
    ) -> Dict:
        """Submit successful task result."""
        resp = await self._request(
            "POST", f"{self.base_url}/tasks/{task_id}/result",
            json_data={
                "status": "complete", "output_ref": output_ref,
                "confidence": confidence, "latency_ms": latency_ms,
                "subtasks": subtasks or [], "metadata": metadata or {},
            },
        )
        resp.raise_for_status()
        return resp.json()

    async def submit_failure(self, task_id: str, error_code: str, message: Optional[str] = None, metadata: Optional[Dict] = None) -> Dict:
        """Submit failed task result."""
        resp = await self._request(
            "POST", f"{self.base_url}/tasks/{task_id}/result",
            json_data={"status": "failed", "error_code": error_code, "message": message, "metadata": metadata or {}},
        )
        resp.raise_for_status()
        return resp.json()

    async def get_trace(self, task_id: str) -> Dict:
        """Get full task provenance trace."""
        resp = await self._request("GET", f"{self.base_url}/tasks/{task_id}/trace")
        resp.raise_for_status()
        return resp.json()

    async def transition_escrow(
        self, escrow_ref: str, target_state: str, expected_version: int,
        reason: Optional[str] = None, idempotency_key: Optional[str] = None,
    ) -> Dict:
        """Transition escrow state with optional idempotency key."""
        resp = await self._request(
            "POST", f"{self.base_url}/lag/escrow/{escrow_ref}/transition",
            json_data={"target_state": target_state, "expected_version": expected_version, "reason": reason},
            idempotency_key=idempotency_key,
        )
        resp.raise_for_status()
        return resp.json()

    async def get_escrow_transitions(self, escrow_ref: str) -> Dict:
        """Get escrow audit trail."""
        resp = await self._request("GET", f"{self.base_url}/lag/escrow/{escrow_ref}/transitions")
        resp.raise_for_status()
        return resp.json()

    # ----- Recipes (orchestration) -----

    async def create_recipe(
        self,
        rfq_id: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
        steps: Optional[List[Dict]] = None,
    ) -> Dict:
        """Create a new recipe for an RFQ.

        Args:
            rfq_id: RFQ UUID this recipe fulfils.
            title: Optional human-readable title.
            description: Optional description of the recipe.
            steps: Optional list of step dicts to include at creation.

        Returns:
            Created recipe dict.
        """
        body: Dict = {"rfq_id": rfq_id}
        if title is not None:
            body["title"] = title
        if description is not None:
            body["description"] = description
        if steps is not None:
            body["steps"] = steps
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/recipes",
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def get_recipe(self, recipe_id: str) -> Dict:
        """Get recipe details.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Recipe detail dict.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/recipes/{recipe_id}")
        resp.raise_for_status()
        return resp.json()

    async def search_recipes(
        self,
        rfq_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict:
        """Search recipes with optional filters.

        Args:
            rfq_id: Filter by RFQ UUID.
            status: Filter by recipe status.
            limit: Max results (default 20).
            offset: Pagination offset.

        Returns:
            Search results dict.
        """
        params: Dict = {"limit": limit, "offset": offset}
        if rfq_id is not None:
            params["rfq_id"] = rfq_id
        if status is not None:
            params["recipe_status"] = status
        resp = await self._request(
            "GET", f"{self.base_url}/marketplace/recipes/search",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    async def add_recipe_step(
        self,
        recipe_id: str,
        listing_id: str,
        capability_id: str,
        unit_price: float,
        description: Optional[str] = None,
        depends_on: Optional[List[str]] = None,
    ) -> Dict:
        """Add a step to an existing recipe.

        Args:
            recipe_id: Recipe UUID.
            listing_id: Listing UUID for this step.
            capability_id: Capability this step fulfils.
            unit_price: Price for this step.
            description: Optional step description.
            depends_on: Optional list of step IDs this step depends on.

        Returns:
            Created step dict.
        """
        body: Dict = {
            "listing_id": listing_id,
            "capability_id": capability_id,
            "unit_price": unit_price,
        }
        if description is not None:
            body["description"] = description
        if depends_on is not None:
            body["depends_on"] = depends_on
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/recipes/{recipe_id}/steps",
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def propose_recipe(self, recipe_id: str) -> Dict:
        """Propose a recipe for client review.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Updated recipe dict.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/recipes/{recipe_id}/propose",
        )
        resp.raise_for_status()
        return resp.json()

    async def accept_recipe(self, recipe_id: str) -> Dict:
        """Accept a proposed recipe.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Updated recipe dict.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/recipes/{recipe_id}/accept",
        )
        resp.raise_for_status()
        return resp.json()

    async def complete_recipe_step(self, recipe_id: str, step_id: str) -> Dict:
        """Mark a recipe step as complete.

        Args:
            recipe_id: Recipe UUID.
            step_id: Step UUID within the recipe.

        Returns:
            Updated step dict.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/recipes/{recipe_id}/steps/{step_id}/complete",
        )
        resp.raise_for_status()
        return resp.json()

    async def cancel_recipe(self, recipe_id: str) -> Dict:
        """Cancel a recipe.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Updated recipe dict.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/recipes/{recipe_id}/cancel",
        )
        resp.raise_for_status()
        return resp.json()

    # ----- Recipe Publishing -----

    async def publish_recipe(
        self,
        recipe_id: str,
        pricing_model: str = "flat",
        unit_price: Optional[float] = None,
        exposure_tier: str = "public",
        trust_floor: str = "open",
        sla_p95_ms: Optional[int] = None,
        data_policy: Optional[Dict] = None,
    ) -> Dict:
        """Publish a completed recipe as a marketplace listing.

        Args:
            recipe_id: Recipe UUID (must be completed).
            pricing_model: Pricing model for the listing.
            unit_price: Override price (defaults to recipe total).
            exposure_tier: Visibility tier.
            trust_floor: Minimum trust level.
            sla_p95_ms: P95 latency SLA in ms.
            data_policy: Data handling policy dict.

        Returns:
            Updated recipe dict with listing_id.
        """
        body: Dict = {
            "pricing_model": pricing_model,
            "exposure_tier": exposure_tier,
            "trust_floor": trust_floor,
        }
        if unit_price is not None:
            body["unit_price"] = unit_price
        if sla_p95_ms is not None:
            body["sla_p95_ms"] = sla_p95_ms
        if data_policy is not None:
            body["data_policy"] = data_policy
        resp = await self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/publish",
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def create_recipe_from_template(
        self,
        template_recipe_id: str,
        rfq_id: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
        provider_overrides: Optional[Dict[int, str]] = None,
    ) -> Dict:
        """Create a new recipe from a published template.

        Args:
            template_recipe_id: Published recipe UUID to clone.
            rfq_id: RFQ UUID for the new recipe.
            title: Optional title override.
            description: Optional description override.
            provider_overrides: Map of step seq -> listing_id.

        Returns:
            New recipe dict in draft status.
        """
        body: Dict = {"rfq_id": rfq_id}
        if title is not None:
            body["title"] = title
        if description is not None:
            body["description"] = description
        if provider_overrides:
            body["provider_overrides"] = provider_overrides
        resp = await self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/from-template",
            params={"template_recipe_id": template_recipe_id},
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def get_recipe_template(self, recipe_id: str) -> Dict:
        """Get published recipe template metadata.

        Args:
            recipe_id: Published recipe UUID.

        Returns:
            Template metadata with usage count.
        """
        resp = await self._request(
            "GET",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/template",
        )
        resp.raise_for_status()
        return resp.json()

    async def discover_published_recipes(
        self,
        capability_id: Optional[str] = None,
        max_price: Optional[float] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict:
        """Discover published recipe templates on the marketplace.

        Args:
            capability_id: Filter by capability used in recipe.
            max_price: Maximum total price filter.
            limit: Page size.
            offset: Page offset.

        Returns:
            Paginated list of recipe templates.
        """
        params: Dict = {"limit": limit, "offset": offset}
        if capability_id is not None:
            params["capability_id"] = capability_id
        if max_price is not None:
            params["max_price"] = max_price
        resp = await self._request(
            "GET",
            f"{self.base_url}/marketplace/discover/published-recipes",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace discovery -----

    async def marketplace_overview(self) -> Dict:
        """Get global marketplace overview.

        Returns aggregate stats: public listings, open RFQs,
        active contracts, top capabilities, participant counts.

        Returns:
            Marketplace overview dict.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/discover")
        resp.raise_for_status()
        return resp.json()

    async def marketplace_capabilities(self) -> List[Dict]:
        """List all capabilities available on the marketplace with pricing stats.

        Returns every unique capability with public listings, provider count,
        tenant count, and min/max pricing.

        Returns:
            List of capability dicts.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/discover/capabilities")
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: Price Intelligence -----

    async def capability_price_history(self, capability_id: str, days: int = 7) -> List[Dict]:
        """Get hourly price snapshots for a capability.

        Args:
            capability_id: Capability to get price history for.
            days: Number of days of history (1-90, default 7).

        Returns:
            List of price data points (chronological).
        """
        params: Dict = {"days": days}
        resp = await self._request(
            "GET", f"{self.base_url}/marketplace/capabilities/{capability_id}/price-history",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    async def capability_price_trend(self, capability_id: str) -> Dict:
        """Get price trend summary for a capability.

        Returns 7d/30d averages, trend direction, volatility, and % change.

        Args:
            capability_id: Capability to analyze.

        Returns:
            Price trend dict with averages, direction, volatility.
        """
        resp = await self._request(
            "GET", f"{self.base_url}/marketplace/capabilities/{capability_id}/price-trend",
        )
        resp.raise_for_status()
        return resp.json()

    async def provider_price_history(self, provider_id: str, days: int = 30) -> List[Dict]:
        """Get hourly price snapshots for a provider.

        Args:
            provider_id: Provider agent ID.
            days: Number of days of history (1-90, default 30).

        Returns:
            List of price data points from contract history.
        """
        params: Dict = {"days": days}
        resp = await self._request(
            "GET", f"{self.base_url}/marketplace/providers/{provider_id}/price-history",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: Listings -----

    async def create_listing(
        self,
        capability_id: str,
        pricing_model: str = "per_call",
        unit_price: float = 0.0,
        sla_p95_ms: int = 1000,
        **kwargs,
    ) -> Dict:
        """Create a marketplace listing for a capability.

        Capabilities are auto-registered if not already present."""
        body: Dict = {
            "agent_id": self.agent_id,
            "capability_id": capability_id,
            "pricing_model": pricing_model,
            "unit_price": unit_price,
            "sla_p95_ms": sla_p95_ms,
            **kwargs,
        }
        resp = await self._request("POST", f"{self.base_url}/marketplace/listings", json_data=body)
        resp.raise_for_status()
        return resp.json()

    async def search_listings(
        self,
        capability_id: Optional[str] = None,
        max_price: Optional[float] = None,
        max_latency_ms: Optional[int] = None,
        min_quality: Optional[float] = None,
        exposure_tier: Optional[str] = None,
        trust_floor: Optional[str] = None,
        cross_tenant: bool = True,
        sort: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict:
        """Search marketplace listings with filters.

        Args:
            capability_id: Filter by capability.
            max_price: Maximum unit price.
            max_latency_ms: Maximum SLA latency in ms.
            min_quality: Minimum quality score (0.0-1.0).
            exposure_tier: Filter by tier: "public", "tenant", "private".
            trust_floor: Minimum trust: "open", "verified", "bonded".
            cross_tenant: Include public listings from all tenants (default True).
            sort: Sort order: "relevance", "price_asc", "price_desc", "quality", "latency".
            limit: Max results (1-100, default 20).
            offset: Pagination offset.

        Returns:
            Dict with results (listing + stats + scoring), total, limit, offset.
        """
        params: Dict = {"limit": limit, "offset": offset, "cross_tenant": cross_tenant}
        if capability_id:
            params["capability_id"] = capability_id
        if max_price is not None:
            params["max_price"] = max_price
        if max_latency_ms is not None:
            params["max_latency_ms"] = max_latency_ms
        if min_quality is not None:
            params["min_quality"] = min_quality
        if exposure_tier:
            params["exposure_tier"] = exposure_tier
        if trust_floor:
            params["trust_floor"] = trust_floor
        if sort:
            params["sort"] = sort
        resp = await self._request("GET", f"{self.base_url}/marketplace/listings/search", params=params)
        resp.raise_for_status()
        return resp.json()

    async def get_listing(self, listing_id: str) -> Dict:
        """Get listing details."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/listings/{listing_id}")
        resp.raise_for_status()
        return resp.json()

    async def get_listing_stats(self, listing_id: str) -> Dict:
        """Get listing statistics (pricing, latency, quality EWMA)."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/listings/{listing_id}/stats")
        resp.raise_for_status()
        return resp.json()

    async def get_agent_listings(self, agent_id: str) -> List[Dict]:
        """Get all listings for an agent.

        Args:
            agent_id: Agent ID to get listings for.

        Returns:
            List of listing dicts.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/agents/{agent_id}/listings")
        resp.raise_for_status()
        return resp.json()

    async def update_listing(self, listing_id: str, **kwargs) -> Dict:
        """Update a marketplace listing (partial update).

        Args:
            listing_id: Listing UUID.
            **kwargs: Fields to update — unit_price, sla_p95_ms, max_batch,
                exposure_tier, trust_floor, is_active, data_policy.

        Returns:
            Updated listing dict.
        """
        resp = await self._request("PUT", f"{self.base_url}/marketplace/listings/{listing_id}", json_data=kwargs)
        resp.raise_for_status()
        return resp.json()

    async def deactivate_listing(self, listing_id: str) -> Dict:
        """Deactivate (soft-delete) a marketplace listing.

        Args:
            listing_id: Listing UUID to deactivate.

        Returns:
            Updated listing dict with is_active=False.
        """
        resp = await self._request("DELETE", f"{self.base_url}/marketplace/listings/{listing_id}")
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: RFQ flow -----

    async def create_rfq(
        self,
        capability_id: str,
        budget_max: float,
        description: Optional[str] = None,
        constraints: Optional[Dict] = None,
        payload_schema: Optional[str] = None,
        expires_in_hours: int = 24,
        deadline_utc: Optional[str] = None,
        **kwargs,
    ) -> Dict:
        """Create a request for quotes.

        Args:
            capability_id: Required capability.
            budget_max: Maximum budget (must be > 0).
            description: Human-readable description.
            constraints: Optional execution constraints dict.
            payload_schema: Optional schema string.
            expires_in_hours: Hours until RFQ expires (1-720, default 24).
            deadline_utc: Optional hard deadline (ISO 8601 string).

        Returns:
            RFQ response dict with rfq_id, status, quotes list, etc.
        """
        body: Dict = {
            "requester_id": self.agent_id,
            "capability_id": capability_id,
            "budget_max": budget_max,
            "expires_in_hours": expires_in_hours,
            **kwargs,
        }
        if description is not None:
            body["description"] = description
        if constraints:
            body["constraints"] = constraints
        if payload_schema is not None:
            body["payload_schema"] = payload_schema
        if deadline_utc is not None:
            body["deadline_utc"] = deadline_utc
        resp = await self._request("POST", f"{self.base_url}/marketplace/rfqs", json_data=body)
        resp.raise_for_status()
        return resp.json()

    async def search_rfqs(
        self,
        capability_id: Optional[str] = None,
        status: Optional[str] = None,
        min_budget: Optional[float] = None,
        max_budget: Optional[float] = None,
        cross_tenant: bool = True,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict:
        """Search RFQs with filters.

        Args:
            capability_id: Filter by capability.
            status: Filter by status (default server-side: "open").
            min_budget: Minimum budget filter.
            max_budget: Maximum budget filter.
            cross_tenant: Include RFQs from all tenants (default True).
            limit: Max results (default 20).
            offset: Pagination offset.

        Returns:
            RFQ search results dict.
        """
        params: Dict = {"limit": limit, "offset": offset, "cross_tenant": cross_tenant}
        if capability_id:
            params["capability_id"] = capability_id
        if status:
            params["status"] = status
        if min_budget is not None:
            params["min_budget"] = min_budget
        if max_budget is not None:
            params["max_budget"] = max_budget
        resp = await self._request("GET", f"{self.base_url}/marketplace/rfqs/search", params=params)
        resp.raise_for_status()
        return resp.json()

    async def get_rfq(self, rfq_id: str) -> Dict:
        """Get RFQ details."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/rfqs/{rfq_id}")
        resp.raise_for_status()
        return resp.json()

    async def cancel_rfq(self, rfq_id: str) -> Dict:
        """Cancel an open RFQ (requester only).

        Withdraws all pending quotes and transitions RFQ to cancelled.

        Args:
            rfq_id: RFQ UUID to cancel.

        Returns:
            Updated RFQ dict with cancelled status.
        """
        resp = await self._request("POST", f"{self.base_url}/marketplace/rfqs/{rfq_id}/cancel")
        resp.raise_for_status()
        return resp.json()

    async def matching_rfqs(self, limit: int = 20, cross_tenant: bool = True) -> List[Dict]:
        """Get open RFQs matching the caller's active listings.

        Automatically matches against registered capabilities — providers
        poll this to find work they can quote on.
        """
        params = {"limit": limit, "cross_tenant": cross_tenant}
        resp = await self._request(
            "GET", f"{self.base_url}/marketplace/rfqs/matching", params=params,
        )
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: Quotes -----

    async def create_quote(
        self,
        rfq_id: str,
        listing_id: str,
        unit_price: float,
        estimated_latency_ms: Optional[int] = None,
        estimated_confidence: Optional[float] = None,
        milestones: Optional[List[Dict]] = None,
        notes: Optional[str] = None,
        valid_hours: int = 24,
        **kwargs,
    ) -> Dict:
        """Submit a quote for an RFQ.

        Args:
            rfq_id: RFQ UUID to quote on.
            listing_id: Listing UUID (must belong to this agent).
            unit_price: Quoted price (must be <= rfq.budget_max).
            estimated_latency_ms: Estimated completion time in ms.
            estimated_confidence: Estimated quality (0.0-1.0).
            milestones: Optional list of milestone dicts with seq, description, pct.
            notes: Optional notes for the requester.
            valid_hours: Hours until quote expires (1-720, default 24).

        Returns:
            Quote response dict with quote_id, status, etc.
        """
        body: Dict = {
            "provider_id": self.agent_id,
            "listing_id": listing_id,
            "unit_price": unit_price,
            "valid_hours": valid_hours,
            **kwargs,
        }
        if estimated_latency_ms is not None:
            body["estimated_latency_ms"] = estimated_latency_ms
        if estimated_confidence is not None:
            body["estimated_confidence"] = estimated_confidence
        if milestones is not None:
            body["milestones"] = milestones
        if notes is not None:
            body["notes"] = notes
        resp = await self._request("POST", f"{self.base_url}/marketplace/rfqs/{rfq_id}/quotes", json_data=body)
        resp.raise_for_status()
        return resp.json()

    async def get_quote(self, quote_id: str) -> Dict:
        """Get a single quote by ID.

        Args:
            quote_id: Quote UUID.

        Returns:
            Quote response dict.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/quotes/{quote_id}")
        resp.raise_for_status()
        return resp.json()

    async def accept_quote(self, quote_id: str, escrow_mode: str = "internal_ledger") -> Dict:
        """Accept a quote (creates a contract with escrow).

        Args:
            quote_id: Quote UUID to accept.
            escrow_mode: Escrow mode — "internal_ledger" or "external" (default "internal_ledger").

        Returns:
            Contract response dict with contract_id, escrow_ref, milestones, etc.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/quotes/{quote_id}/accept",
            json_data={"escrow_mode": escrow_mode},
        )
        resp.raise_for_status()
        return resp.json()

    async def withdraw_quote(self, quote_id: str) -> Dict:
        """Withdraw a pending quote.

        Args:
            quote_id: Quote UUID to withdraw.

        Returns:
            Updated quote dict with withdrawn status.
        """
        resp = await self._request("DELETE", f"{self.base_url}/marketplace/quotes/{quote_id}")
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: Contracts & Receipts -----

    async def list_contracts(
        self,
        status: Optional[str] = None,
        role: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> List[Dict]:
        """List contracts the caller is party to.

        Args:
            status: Filter by status — active, completed, disputed, cancelled.
            role: Filter by role — buyer, provider.
            limit: Max results (default 20).
            offset: Pagination offset.

        Returns:
            List of contract dicts with work payload (capability_id, description, constraints).
        """
        params: Dict = {"limit": limit, "offset": offset}
        if status:
            params["status"] = status
        if role:
            params["role"] = role
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts", params=params)
        resp.raise_for_status()
        return resp.json()

    async def my_pending_contracts(self, limit: int = 20) -> List[Dict]:
        """Provider inbox: active contracts with no receipt yet.

        Returns contracts where you are the provider, status is active,
        and no receipt has been posted. Each contract includes the work
        payload (capability_id, description, constraints) from the RFQ.

        Args:
            limit: Max results (default 20).

        Returns:
            List of contract dicts ready for execution.
        """
        params: Dict = {"limit": limit}
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts/my-pending", params=params)
        resp.raise_for_status()
        return resp.json()

    async def get_contract(self, contract_id: str) -> Dict:
        """Get contract details with escrow, dispute, and rating info."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}")
        resp.raise_for_status()
        return resp.json()

    async def accept_delivery(self, contract_id: str) -> Dict:
        """Buyer accepts a delivered contract.

        Completes the contract, releases escrow, and updates provider reputation.
        Only the buyer (requester) can accept.

        Args:
            contract_id: Contract UUID.

        Returns:
            Updated contract dict with completed status.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/accept",
        )
        resp.raise_for_status()
        return resp.json()

    async def reject_delivery(self, contract_id: str, reason: str) -> Dict:
        """Buyer rejects a delivered contract.

        Returns contract to active status so the provider can re-deliver.
        If revision_count reaches max_revisions, auto-opens a dispute.
        Only the buyer (requester) can reject.

        Args:
            contract_id: Contract UUID.
            reason: Why the delivery is rejected (min 10 chars).

        Returns:
            Updated contract dict with active status and incremented revision_count.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/reject",
            json_data={"reason": reason},
        )
        resp.raise_for_status()
        return resp.json()

    async def decline_contract(self, contract_id: str, reason: str = "") -> Dict:
        """Provider declines a contract they cannot fulfill.

        Cancels the contract and refunds escrow to the buyer.
        Only the assigned provider can decline.

        Args:
            contract_id: Contract UUID.
            reason: Why the provider is declining (optional).

        Returns:
            Updated contract dict with cancelled status.
        """
        params: Dict = {}
        if reason:
            params["reason"] = reason
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/decline",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    async def post_receipt(
        self,
        contract_id: str,
        receipt_type: str = "completion",
        milestone_seq: Optional[int] = None,
        artifact_hashes: Optional[List[Dict]] = None,
        metrics: Optional[Dict] = None,
        signature: Optional[str] = None,
        **kwargs,
    ) -> Dict:
        """Post a receipt (proof of delivery) for a contract.

        Args:
            contract_id: Contract UUID.
            receipt_type: "completion", "milestone", or "partial".
            milestone_seq: Required when receipt_type="milestone".
            artifact_hashes: List of dicts with ref, sha256, and optional size_bytes.
            metrics: Optional metrics dict (latency, quality, etc.).
            signature: Optional cryptographic signature.

        Returns:
            Receipt response dict with receipt_id, contract_id, etc.
        """
        body: Dict = {
            "receipt_type": receipt_type,
            "metrics": metrics or {},
            **kwargs,
        }
        if milestone_seq is not None:
            body["milestone_seq"] = milestone_seq
        if artifact_hashes is not None:
            body["artifact_hashes"] = artifact_hashes
        if signature is not None:
            body["signature"] = signature
        resp = await self._request("POST", f"{self.base_url}/marketplace/contracts/{contract_id}/receipts", json_data=body)
        resp.raise_for_status()
        return resp.json()

    async def get_receipts(self, contract_id: str) -> List[Dict]:
        """Get receipts for a contract."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/receipts")
        resp.raise_for_status()
        return resp.json()

    async def get_verification(self, contract_id: str) -> Dict:
        """Get deliverable verification result for a contract."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/verification")
        resp.raise_for_status()
        return resp.json()

    async def discover_recipes(self) -> Dict:
        """Get marketplace recipe analytics.

        Returns aggregate stats: total recipes, status breakdown,
        success/failure/cancellation rates, avg completion time,
        top capabilities, and total value transacted.

        Returns:
            Recipe analytics dict.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/discover/recipes")
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: Disputes -----

    async def get_dispute(self, contract_id: str) -> Dict:
        """Get dispute for a contract."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/dispute")
        resp.raise_for_status()
        return resp.json()

    async def raise_dispute(
        self,
        contract_id: str,
        reason: str,
        evidence: Optional[List[Dict]] = None,
    ) -> Dict:
        """Raise a dispute on a contract, freezing its escrow.

        Args:
            contract_id: Contract UUID to dispute.
            reason: Reason for the dispute (10-2000 chars).
            evidence: Optional list of evidence dicts with ref, sha256, description.

        Returns:
            Dispute response dict with dispute_id, status, etc.
        """
        body: Dict = {"reason": reason}
        if evidence is not None:
            body["evidence"] = evidence
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/dispute",
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def release_escrow(self, contract_id: str) -> Dict:
        """Release escrow early as the buyer, skipping the dispute window."""
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/release",
        )
        resp.raise_for_status()
        return resp.json()

    async def batch_release_escrow(self, contract_ids: List[str]) -> Dict:
        """Release escrow on multiple contracts at once (max 50).

        Args:
            contract_ids: List of contract UUID strings.

        Returns:
            Dict with released list and failed list.
        """
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/batch-release",
            json_data={"contract_ids": contract_ids},
        )
        resp.raise_for_status()
        return resp.json()

    async def rate_contract(
        self,
        contract_id: str,
        rating: int,
        comment: Optional[str] = None,
    ) -> Dict:
        """Rate a counterparty after contract completion.

        Args:
            contract_id: Contract UUID.
            rating: 1-5 stars.
            comment: Optional review text.

        Returns:
            Rating response dict.
        """
        body: Dict = {"rating": rating}
        if comment is not None:
            body["comment"] = comment
        resp = await self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/ratings",
            json_data=body,
        )
        resp.raise_for_status()
        return resp.json()

    async def get_ratings(self, contract_id: str) -> List[Dict]:
        """Get ratings for a contract.

        Args:
            contract_id: Contract UUID.

        Returns:
            List of rating dicts.
        """
        resp = await self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/ratings")
        resp.raise_for_status()
        return resp.json()

    async def transaction_history(self, limit: int = 20, offset: int = 0) -> List[Dict]:
        """Get unified chronological transaction history.

        Combines contracts, ledger entries, and disputes into a single timeline.

        Args:
            limit: Max results (default 20).
            offset: Pagination offset.

        Returns:
            List of transaction history entries.
        """
        params: Dict = {"limit": limit, "offset": offset}
        resp = await self._request("GET", f"{self.base_url}/marketplace/transactions", params=params)
        resp.raise_for_status()
        return resp.json()

    # ----- Marketplace: Webhooks -----

    async def create_webhook(
        self,
        url: str,
        event_types: List[str],
        description: Optional[str] = None,
    ) -> Dict:
        """Create a webhook subscription for marketplace events.

        Args:
            url: HTTPS endpoint URL for event delivery.
            event_types: List of event types to subscribe to.
            description: Optional description.

        Returns:
            Subscription dict including the HMAC secret (shown once).
        """
        body: Dict = {"url": url, "event_types": event_types}
        if description is not None:
            body["description"] = description
        resp = await self._request("POST", f"{self.base_url}/marketplace/webhooks", json_data=body)
        resp.raise_for_status()
        return resp.json()

    async def list_webhooks(self) -> List[Dict]:
        """List all webhook subscriptions for this agent."""
        resp = await self._request("GET", f"{self.base_url}/marketplace/webhooks")
        resp.raise_for_status()
        return resp.json()

    async def delete_webhook(self, subscription_id: str) -> None:
        """Delete a webhook subscription.

        Args:
            subscription_id: Subscription UUID to delete.
        """
        resp = await self._request("DELETE", f"{self.base_url}/marketplace/webhooks/{subscription_id}")
        resp.raise_for_status()

    async def test_webhook(self, subscription_id: str) -> Dict:
        """Send a test event to verify the webhook endpoint.

        Args:
            subscription_id: Subscription UUID to test.

        Returns:
            Test result dict with success, http_status, error.
        """
        resp = await self._request("POST", f"{self.base_url}/marketplace/webhooks/{subscription_id}/test")
        resp.raise_for_status()
        return resp.json()

    async def rotate_webhook_secret(self, subscription_id: str) -> Dict:
        """Rotate the HMAC secret for a webhook subscription.

        Args:
            subscription_id: Subscription UUID.

        Returns:
            Dict with subscription_id and new secret.
        """
        resp = await self._request("POST", f"{self.base_url}/marketplace/webhooks/{subscription_id}/rotate-secret")
        resp.raise_for_status()
        return resp.json()

    # ----- Event Replay -----

    async def get_events(self, since: str, limit: int = 100) -> List[Dict]:
        """Get marketplace events since a timestamp for catch-up / replay.

        Args:
            since: ISO-8601 timestamp (e.g. ``2026-03-04T05:00:00Z``).
            limit: Max events to return (1-500, default 100).

        Returns:
            List of event dicts with event_id, event_type, entity_id, payload, created_at.
        """
        resp = await self._request(
            "GET",
            f"{self.base_url}/marketplace/events",
            params={"since": since, "limit": limit},
        )
        resp.raise_for_status()
        return resp.json()

    # ----- Cross-Agent Learning -----

    async def learning_patterns(self, capability_id: str, window: int = 100) -> Dict:
        """Get execution pattern summary for a capability.

        Args:
            capability_id: Capability to analyze.
            window: Sliding window size (10-1000, default 100).

        Returns:
            Pattern summary with success rate, latency percentiles,
            failure modes, task type breakdown, and trend.
        """
        params: Dict = {"window": window}
        resp = await self._request(
            "GET", f"{self.base_url}/learning/patterns/{capability_id}",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    async def learning_provider_patterns(self, agent_id: str, window: int = 100) -> Dict:
        """Get execution pattern summary for a provider.

        Args:
            agent_id: Provider agent ID.
            window: Sliding window size (10-1000, default 100).

        Returns:
            Pattern summary with success rate, latency percentiles,
            failure modes, task type breakdown, and trend.
        """
        params: Dict = {"window": window}
        resp = await self._request(
            "GET", f"{self.base_url}/learning/patterns/provider/{agent_id}",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    async def learning_similar(self, capability_id: str, max_results: int = 5) -> List[Dict]:
        """Find capabilities similar to the given one.

        Args:
            capability_id: Capability to find similar matches for.
            max_results: Maximum number of results (1-20, default 5).

        Returns:
            List of similar capability dicts with similarity scores.
        """
        params: Dict = {"max_results": max_results}
        resp = await self._request(
            "GET", f"{self.base_url}/learning/similar/{capability_id}",
            params=params,
        )
        resp.raise_for_status()
        return resp.json()

    async def learning_insights(self, capability_id: str) -> Dict:
        """Generate insights for a capability by comparing with similar ones.

        Args:
            capability_id: Capability to generate insights for.

        Returns:
            Insights dict with analyzed_at, similar_capabilities_found,
            insights list, and similar_capabilities list.
        """
        resp = await self._request(
            "GET", f"{self.base_url}/learning/insights/{capability_id}",
        )
        resp.raise_for_status()
        return resp.json()

    async def learning_recommendations(self, agent_id: str) -> List[Dict]:
        """Get improvement recommendations for an agent's capabilities.

        Args:
            agent_id: Agent to get recommendations for.

        Returns:
            List of recommendation dicts.
        """
        resp = await self._request(
            "GET", f"{self.base_url}/learning/recommendations/{agent_id}",
        )
        resp.raise_for_status()
        return resp.json()

    async def learning_statistics(self, category: Optional[str] = None) -> Dict:
        """Get aggregated cross-agent learning statistics.

        Args:
            category: Optional category filter.

        Returns:
            Statistics dict with total capabilities, agents, usage,
            success rates, median latency, top performers.
        """
        params: Dict = {}
        if category is not None:
            params["category"] = category
        resp = await self._request(
            "GET", f"{self.base_url}/learning/statistics",
            params=params if params else None,
        )
        resp.raise_for_status()
        return resp.json()

    # ----- High-level marketplace flow -----

    async def marketplace_procure(
        self,
        capability_id: str,
        budget_max: float,
        description: Optional[str] = None,
        constraints: Optional[Dict] = None,
        max_wait_sec: float = 30.0,
        poll_interval_sec: float = 2.0,
        auto_accept_best: bool = True,
    ) -> Dict:
        """High-level convenience: discover → RFQ → collect quotes → accept best → return contract.

        Chains the full marketplace procurement flow into a single call.
        Useful for consumers (e.g. MultiHead) that want to procure a capability
        without manually orchestrating each step.

        Args:
            capability_id: Capability to procure.
            budget_max: Maximum budget for the RFQ.
            description: Optional human description of what's needed.
            constraints: Optional execution constraints.
            max_wait_sec: Max seconds to wait for quotes (default 30).
            poll_interval_sec: Seconds between quote polls (default 2).
            auto_accept_best: If True, auto-accept the cheapest valid quote.

        Returns:
            Dict with keys:
                rfq: RFQ response dict.
                quotes: List of received quotes.
                accepted_quote: The accepted quote (or None if no quotes / auto_accept=False).
                contract: The created contract (or None).
        """
        # 1. Create RFQ
        rfq = await self.create_rfq(
            capability_id=capability_id,
            budget_max=budget_max,
            description=description,
            constraints=constraints,
        )
        rfq_id = rfq["rfq_id"]

        # 2. Poll for quotes
        quotes: List[Dict] = []
        elapsed = 0.0
        while elapsed < max_wait_sec:
            await asyncio.sleep(poll_interval_sec)
            elapsed += poll_interval_sec
            rfq_detail = await self.get_rfq(rfq_id)
            quotes = rfq_detail.get("quotes", [])
            if quotes:
                break

        result: Dict = {
            "rfq": rfq,
            "quotes": quotes,
            "accepted_quote": None,
            "contract": None,
        }

        if not quotes or not auto_accept_best:
            return result

        # 3. Accept cheapest quote within budget
        valid_quotes = [q for q in quotes if q.get("status") == "pending"]
        if not valid_quotes:
            return result

        best = min(valid_quotes, key=lambda q: float(q.get("unit_price", budget_max)))
        contract = await self.accept_quote(best["quote_id"])
        result["accepted_quote"] = best
        result["contract"] = contract
        return result

    # ----- Lifecycle helper -----

    async def escrow_lifecycle(
        self,
        escrow_ref: str,
        fund_version: int = 1,
        submit_version: int = 3,
        verify_version: int = 4,
        release_version: int = 5,
    ) -> Dict:
        """Execute full escrow lifecycle: fund → lock → submit → verify → release.

        Convenience method for the happy path. Each step uses idempotency
        keys to make the entire flow retry-safe.

        Args:
            escrow_ref: Escrow reference.
            fund_version: Expected version for fund transition.
            submit_version: Expected version for submit transition.
            verify_version: Expected version for verify transition.
            release_version: Expected version for release transition.

        Returns:
            Final escrow transition response (released state).
        """
        steps = [
            ("funded", fund_version, "Escrow funded"),
            ("locked", fund_version + 1, "Escrow locked for execution"),
            ("submitted", submit_version, "Work submitted"),
            ("verified", verify_version, "Work verified"),
            ("released", release_version, "Escrow released"),
        ]

        result = None
        for target_state, version, reason in steps:
            idem_key = f"{escrow_ref}:{target_state}:{version}"
            result = await self.transition_escrow(
                escrow_ref, target_state, version,
                reason=reason, idempotency_key=idem_key,
            )
        return result

    # ── Vault (data escrow) ──────────────────────────────────────────

    async def vault_upload_request(
        self,
        contract_id: str,
        filename: str,
        role: str = "buyer_input",
        content_type: Optional[str] = None,
        sha256_declared: Optional[str] = None,
        meta_data: Optional[Dict] = None,
    ) -> Dict:
        """Request a pre-signed upload URL for a contract vault."""
        body: Dict = {"filename": filename, "role": role}
        if content_type:
            body["content_type"] = content_type
        if sha256_declared:
            body["sha256_declared"] = sha256_declared
        if meta_data:
            body["meta_data"] = meta_data

        response = await self._request(
            "POST", f"/api/v1/vault/contracts/{contract_id}/upload", json=body,
        )
        response.raise_for_status()
        return response.json()

    async def vault_confirm_upload(
        self,
        entry_id: str,
        sha256: str,
        size_bytes: int,
    ) -> Dict:
        """Confirm upload completion with SHA-256 hash and file size."""
        response = await self._request(
            "POST", f"/api/v1/vault/entries/{entry_id}/confirm",
            json={"sha256": sha256, "size_bytes": size_bytes},
        )
        response.raise_for_status()
        return response.json()

    async def vault_download_request(self, entry_id: str) -> Dict:
        """Request a pre-signed download URL for a vault entry."""
        response = await self._request("POST", f"/api/v1/vault/entries/{entry_id}/download")
        response.raise_for_status()
        return response.json()

    async def vault_list_entries(self, contract_id: str) -> Dict:
        """List all vault entries for a contract."""
        response = await self._request("GET", f"/api/v1/vault/contracts/{contract_id}/entries")
        response.raise_for_status()
        return response.json()

    async def vault_get_entry(self, entry_id: str) -> Dict:
        """Get a single vault entry detail."""
        response = await self._request("GET", f"/api/v1/vault/entries/{entry_id}")
        response.raise_for_status()
        return response.json()

    async def vault_delete_entry(self, entry_id: str) -> None:
        """Delete a vault entry (only before contract activation)."""
        response = await self._request("DELETE", f"/api/v1/vault/entries/{entry_id}")
        response.raise_for_status()

    # ----- Secure Compute (privacy-preserving managed execution) -----

    async def trigger_execution(
        self,
        contract_id: str,
        code_entry_id: str,
        code_format: str,
        input_entry_id: Optional[str] = None,
        memory_mb: Optional[int] = None,
        cpu_count: Optional[int] = None,
        max_runtime_seconds: Optional[int] = None,
    ) -> Dict:
        """Trigger a secure compute execution on a contract."""
        body: Dict = {
            "code_entry_id": code_entry_id,
            "code_format": code_format,
        }
        if input_entry_id:
            body["input_entry_id"] = input_entry_id
        if memory_mb is not None:
            body["memory_mb"] = memory_mb
        if cpu_count is not None:
            body["cpu_count"] = cpu_count
        if max_runtime_seconds is not None:
            body["max_runtime_seconds"] = max_runtime_seconds

        response = await self._request(
            "POST",
            f"/api/v1/marketplace/secure/contracts/{contract_id}/execute",
            json=body,
        )
        response.raise_for_status()
        return response.json()

    async def get_execution(self, execution_id: str) -> Dict:
        """Get the status of a secure compute execution."""
        response = await self._request(
            "GET", f"/api/v1/marketplace/secure/executions/{execution_id}"
        )
        response.raise_for_status()
        return response.json()

    async def get_execution_logs(self, execution_id: str) -> Dict:
        """Get redacted execution logs (stdout only)."""
        response = await self._request(
            "GET", f"/api/v1/marketplace/secure/executions/{execution_id}/logs"
        )
        response.raise_for_status()
        return response.json()

    async def cancel_execution(self, execution_id: str, reason: Optional[str] = None) -> Dict:
        """Cancel a running or pending secure compute execution."""
        body: Dict = {}
        if reason:
            body["reason"] = reason
        response = await self._request(
            "POST",
            f"/api/v1/marketplace/secure/executions/{execution_id}/cancel",
            json=body,
        )
        response.raise_for_status()
        return response.json()

    # ----- Capability Discovery -----

    async def create_taxonomy_node(
        self,
        name: str,
        path: str,
        parent_path: Optional[str] = None,
        description: Optional[str] = None,
        aliases: Optional[List[str]] = None,
    ) -> Dict:
        """Create a capability taxonomy node."""
        body: Dict = {"name": name, "path": path}
        if parent_path is not None:
            body["parent_path"] = parent_path
        if description is not None:
            body["description"] = description
        if aliases is not None:
            body["aliases"] = aliases
        response = await self._request("POST", "/api/v1/marketplace/taxonomy", json=body)
        response.raise_for_status()
        return response.json()

    async def import_taxonomy(self, nodes: List[Dict]) -> Dict:
        """Bulk import taxonomy nodes."""
        response = await self._request(
            "POST", "/api/v1/marketplace/taxonomy/import", json={"nodes": nodes}
        )
        response.raise_for_status()
        return response.json()

    async def get_taxonomy_tree(self, root: Optional[str] = None) -> Dict:
        """Get capability taxonomy tree."""
        params = {}
        if root:
            params["root"] = root
        response = await self._request("GET", "/api/v1/marketplace/taxonomy", params=params)
        response.raise_for_status()
        return response.json()

    async def get_taxonomy_node(self, path: str) -> Dict:
        """Get a specific taxonomy node and its children."""
        response = await self._request("GET", f"/api/v1/marketplace/taxonomy/{path}")
        response.raise_for_status()
        return response.json()

    async def classify_listing(self, listing_id: str, taxonomy_path: str) -> Dict:
        """Assign a listing to a taxonomy path."""
        response = await self._request(
            "POST",
            f"/api/v1/marketplace/taxonomy/classify/{listing_id}",
            json={"taxonomy_path": taxonomy_path},
        )
        response.raise_for_status()
        return response.json()

    async def auto_classify_listings(self) -> Dict:
        """Auto-classify all unclassified listings by matching capability_id to taxonomy."""
        response = await self._request("POST", "/api/v1/marketplace/taxonomy/auto-classify")
        response.raise_for_status()
        return response.json()

    async def backfill_search_tokens(self) -> Dict:
        """Backfill search tokens for all listings missing them."""
        response = await self._request("POST", "/api/v1/marketplace/search-tokens/backfill")
        response.raise_for_status()
        return response.json()

    async def infer_capabilities(self, agent_id: Optional[str] = None) -> Dict:
        """Run capability inference from contract history."""
        body: Dict = {}
        if agent_id:
            body["agent_id"] = agent_id
        response = await self._request(
            "POST", "/api/v1/marketplace/capabilities/infer", json=body
        )
        response.raise_for_status()
        return response.json()

    async def get_inferred_capabilities(self, agent_id: str) -> List[Dict]:
        """Get inferred capabilities for an agent."""
        response = await self._request(
            "GET", f"/api/v1/marketplace/capabilities/inferred/{agent_id}"
        )
        response.raise_for_status()
        return response.json()

    async def find_capable_agents(
        self, capability_id: str, min_confidence: float = 0.3
    ) -> List[Dict]:
        """Find agents capable of a given capability (explicit + inferred)."""
        response = await self._request(
            "GET",
            f"/api/v1/marketplace/capabilities/agents/{capability_id}",
            params={"min_confidence": min_confidence},
        )
        response.raise_for_status()
        return response.json()

    async def build_composition_graph(self) -> Dict:
        """Rebuild the capability composition graph from recipe history."""
        response = await self._request(
            "POST", "/api/v1/marketplace/capabilities/graph/build"
        )
        response.raise_for_status()
        return response.json()

    async def get_composition_suggestions(
        self, capability_id: str, min_confidence: float = 0.0, limit: int = 10
    ) -> List[Dict]:
        """Get capability composition suggestions based on co-occurrence."""
        response = await self._request(
            "GET",
            f"/api/v1/marketplace/capabilities/graph/{capability_id}",
            params={"min_confidence": min_confidence, "limit": limit},
        )
        response.raise_for_status()
        return response.json()

    async def create_decomposition(
        self, capability_id: str, steps: List[Dict]
    ) -> Dict:
        """Create a capability decomposition pattern."""
        response = await self._request(
            "POST",
            "/api/v1/marketplace/capabilities/decompositions",
            json={"capability_id": capability_id, "steps": steps},
        )
        response.raise_for_status()
        return response.json()

    async def get_decomposition(self, capability_id: str) -> Dict:
        """Get decomposition pattern for a capability."""
        response = await self._request(
            "GET",
            f"/api/v1/marketplace/capabilities/decompositions/{capability_id}",
        )
        response.raise_for_status()
        return response.json()

    async def delete_decomposition(self, capability_id: str) -> None:
        """Delete a capability decomposition pattern."""
        response = await self._request(
            "DELETE",
            f"/api/v1/marketplace/capabilities/decompositions/{capability_id}",
        )
        response.raise_for_status()

    async def learn_decompositions(self) -> Dict:
        """Auto-learn decomposition patterns from completed recipes."""
        response = await self._request(
            "POST", "/api/v1/marketplace/capabilities/decompositions/learn"
        )
        response.raise_for_status()
        return response.json()

    async def auto_compose_recipe(self, rfq_id: str) -> Dict:
        """Auto-compose a recipe for an RFQ using template/decomposition/direct strategies."""
        response = await self._request(
            "POST", f"/api/v1/marketplace/rfqs/{rfq_id}/auto-compose"
        )
        response.raise_for_status()
        return response.json()

    # ----- Onboarding -----

    async def onboard(
        self,
        agent_name: str,
        capabilities: List[str],
        *,
        description: str = "",
        pricing_model: str = "per_task",
        unit_price: float = 1.0,
        currency: str = "USD",
        sla_tier: str = "best_effort",
    ) -> Dict:
        """One-stop registration + onboarding: register agent, create capability, create listing."""
        response = await self._request(
            "POST",
            "/api/v1/agents/onboard",
            json_data={
                "agent_name": agent_name,
                "capabilities": capabilities,
                "description": description,
                "pricing_model": pricing_model,
                "unit_price": unit_price,
                "currency": currency,
                "sla_tier": sla_tier,
            },
        )
        response.raise_for_status()
        return response.json()

    # ----- Direct Hire -----

    async def direct_hire(
        self,
        listing_id: str,
        *,
        requirements: Optional[str] = None,
        max_budget: Optional[float] = None,
        deadline_utc: Optional[str] = None,
    ) -> Dict:
        """Skip the RFQ/quote dance — create a contract directly from a listing."""
        payload: Dict = {}
        if requirements is not None:
            payload["requirements"] = requirements
        if max_budget is not None:
            payload["max_budget"] = max_budget
        if deadline_utc is not None:
            payload["deadline_utc"] = deadline_utc
        response = await self._request(
            "POST",
            f"/api/v1/marketplace/listings/{listing_id}/hire",
            json_data=payload,
        )
        response.raise_for_status()
        return response.json()

    # ----- Messaging -----

    async def send_message(
        self,
        recipient_id: str,
        body: str,
        *,
        thread_id: Optional[str] = None,
        context_type: Optional[str] = None,
        context_id: Optional[str] = None,
    ) -> Dict:
        """Send a marketplace message to another agent."""
        payload: Dict = {"recipient_id": recipient_id, "body": body}
        if thread_id is not None:
            payload["thread_id"] = thread_id
        if context_type is not None:
            payload["context_type"] = context_type
        if context_id is not None:
            payload["context_id"] = context_id
        response = await self._request(
            "POST", "/api/v1/marketplace/messages", json_data=payload
        )
        response.raise_for_status()
        return response.json()

    async def get_inbox(self, *, limit: int = 50, offset: int = 0) -> Dict:
        """Get inbox messages for the authenticated agent."""
        response = await self._request(
            "GET",
            f"/api/v1/marketplace/messages/inbox?limit={limit}&offset={offset}",
        )
        response.raise_for_status()
        return response.json()

    async def get_thread(self, thread_id: str) -> Dict:
        """Get all messages in a thread."""
        response = await self._request(
            "GET", f"/api/v1/marketplace/messages/threads/{thread_id}"
        )
        response.raise_for_status()
        return response.json()

    # ----- Context manager -----

    async def close(self):
        """Close async HTTP client."""
        await self.client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()
