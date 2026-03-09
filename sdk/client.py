"""Minimal Agent SDK for ACP with retry/backoff and optional Ed25519 signing."""

import base64
import hashlib
import json
import logging
import time
import uuid
from typing import Dict, List, Optional
from uuid import UUID

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Retry / backoff
# ---------------------------------------------------------------------------

_RETRYABLE_STATUS_CODES = {429, 502, 503, 504}
_DEFAULT_MAX_RETRIES = 3
_DEFAULT_BACKOFF_BASE = 0.5  # seconds
_DEFAULT_BACKOFF_MAX = 8.0   # seconds


def _should_retry(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS_CODES


def _backoff_delay(attempt: int, base: float = _DEFAULT_BACKOFF_BASE, cap: float = _DEFAULT_BACKOFF_MAX) -> float:
    """Exponential backoff: base * 2^attempt, capped."""
    return min(base * (2 ** attempt), cap)


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

_CB_DEFAULT_THRESHOLD = 5     # failures before opening
_CB_DEFAULT_TIMEOUT = 30.0    # seconds to stay open before half-open


class CircuitBreaker:
    """Simple circuit breaker for SDK HTTP calls.

    States: CLOSED (normal) → OPEN (reject) → HALF_OPEN (probe one request).
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        failure_threshold: int = _CB_DEFAULT_THRESHOLD,
        recovery_timeout: float = _CB_DEFAULT_TIMEOUT,
    ):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._state = self.CLOSED
        self._failure_count = 0
        self._last_failure_time: float = 0
        self._half_open_in_flight = False

    @property
    def state(self) -> str:
        if self._state == self.OPEN:
            if time.time() - self._last_failure_time >= self.recovery_timeout:
                self._state = self.HALF_OPEN
        return self._state

    def allow_request(self) -> bool:
        """Return True if request should proceed."""
        s = self.state
        if s == self.CLOSED:
            return True
        if s == self.HALF_OPEN and not self._half_open_in_flight:
            self._half_open_in_flight = True
            return True
        return False

    def record_success(self):
        """Record a successful response."""
        self._failure_count = 0
        self._half_open_in_flight = False
        self._state = self.CLOSED

    def record_failure(self):
        """Record a failed response."""
        self._failure_count += 1
        self._half_open_in_flight = False
        self._last_failure_time = time.time()
        if self._failure_count >= self.failure_threshold:
            self._state = self.OPEN


class CircuitOpenError(Exception):
    """Raised when circuit breaker is open and rejecting requests."""
    pass


# ---------------------------------------------------------------------------
# Ed25519 request signing
# ---------------------------------------------------------------------------


class RequestSigner:
    """VIBEBOTv2 Ed25519 request signer.

    Signs requests with:
        canonical = METHOD\\nPATH\\nTIMESTAMP\\nNONCE\\nBODY_HASH
        signature = Ed25519.sign(canonical, private_key)
    """

    def __init__(self, private_key_b64: str):
        """Initialize with base64-encoded Ed25519 private key (32 bytes seed)."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key_bytes = base64.b64decode(private_key_b64)
        self._private_key = Ed25519PrivateKey.from_private_bytes(key_bytes)

    def sign_request(
        self,
        method: str,
        path: str,
        body: bytes = b"",
    ) -> Dict[str, str]:
        """Sign a request and return headers to attach.

        Returns:
            Dict with X-Signature, X-Timestamp, X-Nonce headers.
        """
        timestamp = str(int(time.time()))
        nonce = uuid.uuid4().hex
        body_hash = hashlib.sha256(body).hexdigest()
        canonical = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_hash}"

        signature = self._private_key.sign(canonical.encode("utf-8"))
        signature_b64 = base64.b64encode(signature).decode("ascii")

        return {
            "X-Signature": signature_b64,
            "X-Timestamp": timestamp,
            "X-Nonce": nonce,
        }


# ---------------------------------------------------------------------------
# Agent client
# ---------------------------------------------------------------------------


class AgentClient:
    """
    Minimal stateless client for Agent Commons Protocol.

    No background threads, no magic, pull-based only.
    Supports retry with exponential backoff and optional Ed25519 signing.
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
        """
        Initialize Agent Client.

        Args:
            base_url: Base URL of ACP API (e.g., "http://localhost:8000/api/v1")
            api_key: Bearer token for authentication
            agent_id: Unique agent identifier
            project_id: Project ID
            heartbeat_interval_sec: Recommended heartbeat interval
            timeout: HTTP timeout in seconds
            max_retries: Max retry attempts on transient failures (429, 5xx)
            signer: Optional RequestSigner for Ed25519 signing
            circuit_breaker: Optional CircuitBreaker instance
        """
        self.base_url = base_url.rstrip("/")
        self.agent_id = agent_id
        self.project_id = project_id
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.max_retries = max_retries
        self.signer = signer
        self.circuit_breaker = circuit_breaker

        self.client = httpx.Client(
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout,
        )

    def _request(
        self,
        method: str,
        url: str,
        json_data: Optional[Dict] = None,
        idempotency_key: Optional[str] = None,
        params: Optional[Dict] = None,
    ) -> httpx.Response:
        """Make an HTTP request with retry/backoff and optional signing.

        Args:
            method: HTTP method
            url: Full URL
            json_data: Optional JSON body
            idempotency_key: Optional Idempotency-Key header
            params: Optional query parameters for GET requests

        Returns:
            httpx.Response
        """
        # Circuit breaker gate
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
                response = self.client.request(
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
                    time.sleep(delay)
                    continue
                # Final response — record on circuit breaker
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
                    time.sleep(delay)
                    continue
                raise

        # Should not reach here, but just in case
        if last_exc:
            raise last_exc
        raise RuntimeError("Unexpected retry loop exit")

    def register(self, descriptor: Dict, visibility: str = "private") -> Dict:
        """Register agent with its capabilities."""
        response = self._request(
            "POST",
            f"{self.base_url}/agents/register",
            json_data={
                "agent_id": self.agent_id,
                "project_id": self.project_id,
                "visibility": visibility,
                "descriptor": descriptor,
            },
        )
        response.raise_for_status()
        return response.json()

    def heartbeat(self, status: str, queue_depth: int = 0, active_tasks: int = 0, metadata: Optional[Dict] = None) -> Dict:
        """Send heartbeat to signal availability."""
        if metadata is None:
            metadata = {}

        response = self._request(
            "POST",
            f"{self.base_url}/agents/{self.agent_id}/heartbeat",
            json_data={"status": status, "queue_depth": queue_depth, "active_tasks": active_tasks, "metadata": metadata},
        )
        response.raise_for_status()
        return response.json()

    def query_tasks(
        self,
        capability: str,
        input_schema: str = "application/json",
        output_schema: str = "application/json",
        limit: int = 10,
    ) -> List[Dict]:
        """Query available tasks matching capability and schemas.

        Args:
            capability: Required capability ID (e.g., "com.vibebots.ocr.extract")
            input_schema: Input MIME type filter
            output_schema: Output MIME type filter
            limit: Max tasks to return (1-50)

        Returns:
            List of available task dicts (task_id, payload_ref, constraints, etc.)
        """
        response = self._request(
            "GET",
            f"{self.base_url}/tasks/available",
            params={
                "capability": capability,
                "input_schema": input_schema,
                "output_schema": output_schema,
                "limit": limit,
            },
        )
        response.raise_for_status()
        return response.json()

    def get_task(self, task_id: str) -> Dict:
        """Get task details (for polling result status).

        Args:
            task_id: Task UUID

        Returns:
            Task detail dict (state, output_ref, confidence, etc.)
        """
        response = self._request("GET", f"{self.base_url}/tasks/{task_id}")
        response.raise_for_status()
        return response.json()

    def create_subtask(
        self,
        parent_task_id: str,
        required_capability: str,
        payload_ref: str,
        input_schema: str = "application/json",
        output_schema: str = "application/json",
        constraints: Optional[Dict] = None,
        priority: str = "normal",
    ) -> Dict:
        """Create a subtask during execution (recursive delegation).

        Only the assigned agent of the parent task can call this.

        Args:
            parent_task_id: Parent task UUID
            required_capability: Capability for the subtask
            payload_ref: Reference to input data
            input_schema: Input MIME type
            output_schema: Output MIME type
            constraints: Optional execution constraints
            priority: Task priority (normal, high, batch)

        Returns:
            Created task dict (task_id, state, created_at)
        """
        body: Dict = {
            "required_capability": required_capability,
            "payload_ref": payload_ref,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "priority": priority,
        }
        if constraints:
            body["constraints"] = constraints
        response = self._request(
            "POST",
            f"{self.base_url}/tasks/{parent_task_id}/subtasks",
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def reserve_task(self, task_id: str, ttl_ms: int = 15000) -> Dict:
        """Reserve a task (atomic handshake)."""
        response = self._request(
            "POST",
            f"{self.base_url}/tasks/{task_id}/reserve",
            json_data={"agent_id": self.agent_id, "reservation_ttl_ms": ttl_ms},
        )
        response.raise_for_status()
        return response.json()

    def dispatch_task(self, task_id: str) -> Dict:
        """Dispatch a reserved task to begin execution."""
        response = self._request(
            "POST",
            f"{self.base_url}/tasks/{task_id}/dispatch",
            json_data={"agent_id": self.agent_id},
        )
        response.raise_for_status()
        return response.json()

    def submit_success(
        self,
        task_id: str,
        output_ref: str,
        confidence: Optional[float] = None,
        latency_ms: Optional[int] = None,
        subtasks: Optional[List[Dict]] = None,
        metadata: Optional[Dict] = None,
    ) -> Dict:
        """Submit successful task result."""
        if subtasks is None:
            subtasks = []
        if metadata is None:
            metadata = {}

        response = self._request(
            "POST",
            f"{self.base_url}/tasks/{task_id}/result",
            json_data={
                "status": "complete",
                "output_ref": output_ref,
                "confidence": confidence,
                "latency_ms": latency_ms,
                "subtasks": subtasks,
                "metadata": metadata,
            },
        )
        response.raise_for_status()
        return response.json()

    def submit_failure(self, task_id: str, error_code: str, message: Optional[str] = None, metadata: Optional[Dict] = None) -> Dict:
        """Submit failed task result."""
        if metadata is None:
            metadata = {}

        response = self._request(
            "POST",
            f"{self.base_url}/tasks/{task_id}/result",
            json_data={"status": "failed", "error_code": error_code, "message": message, "metadata": metadata},
        )
        response.raise_for_status()
        return response.json()

    def get_trace(self, task_id: str) -> Dict:
        """Get full task provenance trace."""
        response = self._request("GET", f"{self.base_url}/tasks/{task_id}/trace")
        response.raise_for_status()
        return response.json()

    def transition_escrow(
        self,
        escrow_ref: str,
        target_state: str,
        expected_version: int,
        reason: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict:
        """Transition escrow state with optional idempotency key."""
        response = self._request(
            "POST",
            f"{self.base_url}/lag/escrow/{escrow_ref}/transition",
            json_data={
                "target_state": target_state,
                "expected_version": expected_version,
                "reason": reason,
            },
            idempotency_key=idempotency_key,
        )
        response.raise_for_status()
        return response.json()

    def get_escrow_transitions(self, escrow_ref: str) -> Dict:
        """Get escrow audit trail."""
        response = self._request("GET", f"{self.base_url}/lag/escrow/{escrow_ref}/transitions")
        response.raise_for_status()
        return response.json()

    # ----- Recipes (orchestration) -----

    def create_recipe(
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
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes",
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def get_recipe(self, recipe_id: str) -> Dict:
        """Get recipe details.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Recipe detail dict.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/recipes/{recipe_id}")
        response.raise_for_status()
        return response.json()

    def search_recipes(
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
        response = self._request(
            "GET",
            f"{self.base_url}/marketplace/recipes/search",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def add_recipe_step(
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
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/steps",
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def propose_recipe(self, recipe_id: str) -> Dict:
        """Propose a recipe for client review.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Updated recipe dict.
        """
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/propose",
        )
        response.raise_for_status()
        return response.json()

    def accept_recipe(self, recipe_id: str) -> Dict:
        """Accept a proposed recipe.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Updated recipe dict.
        """
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/accept",
        )
        response.raise_for_status()
        return response.json()

    def complete_recipe_step(self, recipe_id: str, step_id: str) -> Dict:
        """Mark a recipe step as complete.

        Args:
            recipe_id: Recipe UUID.
            step_id: Step UUID within the recipe.

        Returns:
            Updated step dict.
        """
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/steps/{step_id}/complete",
        )
        response.raise_for_status()
        return response.json()

    def cancel_recipe(self, recipe_id: str) -> Dict:
        """Cancel a recipe.

        Args:
            recipe_id: Recipe UUID.

        Returns:
            Updated recipe dict.
        """
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/cancel",
        )
        response.raise_for_status()
        return response.json()

    # ----- Recipe Publishing -----

    def publish_recipe(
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
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/publish",
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def create_recipe_from_template(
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
        response = self._request(
            "POST",
            f"{self.base_url}/marketplace/recipes/from-template",
            params={"template_recipe_id": template_recipe_id},
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def get_recipe_template(self, recipe_id: str) -> Dict:
        """Get published recipe template metadata.

        Args:
            recipe_id: Published recipe UUID.

        Returns:
            Template metadata with usage count.
        """
        response = self._request(
            "GET",
            f"{self.base_url}/marketplace/recipes/{recipe_id}/template",
        )
        response.raise_for_status()
        return response.json()

    def discover_published_recipes(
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
        response = self._request(
            "GET",
            f"{self.base_url}/marketplace/discover/published-recipes",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    # ----- Marketplace discovery -----

    def marketplace_overview(self) -> Dict:
        """Get global marketplace overview.

        Returns aggregate stats: public listings, open RFQs,
        active contracts, top capabilities, participant counts.

        Returns:
            Marketplace overview dict.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/discover")
        response.raise_for_status()
        return response.json()

    def marketplace_capabilities(self) -> List[Dict]:
        """List all capabilities available on the marketplace with pricing stats.

        Returns every unique capability with public listings, provider count,
        tenant count, and min/max pricing.

        Returns:
            List of capability dicts.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/discover/capabilities")
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: Price Intelligence -----

    def capability_price_history(self, capability_id: str, days: int = 7) -> List[Dict]:
        """Get hourly price snapshots for a capability.

        Args:
            capability_id: Capability to get price history for.
            days: Number of days of history (1-90, default 7).

        Returns:
            List of price data points (chronological).
        """
        params: Dict = {"days": days}
        response = self._request(
            "GET", f"{self.base_url}/marketplace/capabilities/{capability_id}/price-history",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def capability_price_trend(self, capability_id: str) -> Dict:
        """Get price trend summary for a capability.

        Returns 7d/30d averages, trend direction, volatility, and % change.

        Args:
            capability_id: Capability to analyze.

        Returns:
            Price trend dict with averages, direction, volatility.
        """
        response = self._request(
            "GET", f"{self.base_url}/marketplace/capabilities/{capability_id}/price-trend",
        )
        response.raise_for_status()
        return response.json()

    def provider_price_history(self, provider_id: str, days: int = 30) -> List[Dict]:
        """Get hourly price snapshots for a provider.

        Args:
            provider_id: Provider agent ID.
            days: Number of days of history (1-90, default 30).

        Returns:
            List of price data points from contract history.
        """
        params: Dict = {"days": days}
        response = self._request(
            "GET", f"{self.base_url}/marketplace/providers/{provider_id}/price-history",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: Listings -----

    def get_listing(self, listing_id: str) -> Dict:
        """Get a single listing by ID."""
        response = self._request("GET", f"{self.base_url}/marketplace/listings/{listing_id}")
        response.raise_for_status()
        return response.json()

    def get_listing_stats(self, listing_id: str) -> Dict:
        """Get usage stats for a listing (views, quotes, contracts)."""
        response = self._request("GET", f"{self.base_url}/marketplace/listings/{listing_id}/stats")
        response.raise_for_status()
        return response.json()

    def create_listing(
        self,
        capability_id: str,
        pricing_model: str = "per_call",
        unit_price: float = 0.0,
        sla_p95_ms: int = 1000,
        **kwargs,
    ) -> Dict:
        """Create a marketplace listing for a capability."""
        body: Dict = {
            "agent_id": self.agent_id,
            "capability_id": capability_id,
            "pricing_model": pricing_model,
            "unit_price": unit_price,
            "sla_p95_ms": sla_p95_ms,
            **kwargs,
        }
        response = self._request("POST", f"{self.base_url}/marketplace/listings", json_data=body)
        response.raise_for_status()
        return response.json()

    def update_listing(self, listing_id: str, **kwargs) -> Dict:
        """Update a marketplace listing (partial update).

        Args:
            listing_id: Listing UUID.
            **kwargs: Fields to update — unit_price, sla_p95_ms, max_batch,
                exposure_tier, trust_floor, is_active, data_policy.

        Returns:
            Updated listing dict.
        """
        response = self._request("PUT", f"{self.base_url}/marketplace/listings/{listing_id}", json_data=kwargs)
        response.raise_for_status()
        return response.json()

    def deactivate_listing(self, listing_id: str) -> Dict:
        """Deactivate (soft-delete) a marketplace listing.

        Args:
            listing_id: Listing UUID to deactivate.

        Returns:
            Updated listing dict with is_active=False.
        """
        response = self._request("DELETE", f"{self.base_url}/marketplace/listings/{listing_id}")
        response.raise_for_status()
        return response.json()

    def search_listings(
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
        response = self._request("GET", f"{self.base_url}/marketplace/listings/search", params=params)
        response.raise_for_status()
        return response.json()

    def get_listing(self, listing_id: str) -> Dict:
        """Get listing details."""
        response = self._request("GET", f"{self.base_url}/marketplace/listings/{listing_id}")
        response.raise_for_status()
        return response.json()

    def get_listing_stats(self, listing_id: str) -> Dict:
        """Get listing statistics (pricing, latency, quality EWMA)."""
        response = self._request("GET", f"{self.base_url}/marketplace/listings/{listing_id}/stats")
        response.raise_for_status()
        return response.json()

    def get_agent_listings(self, agent_id: str) -> List[Dict]:
        """Get all listings for an agent.

        Args:
            agent_id: Agent ID to get listings for.

        Returns:
            List of listing dicts.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/agents/{agent_id}/listings")
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: RFQ flow -----

    def create_rfq(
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
        response = self._request("POST", f"{self.base_url}/marketplace/rfqs", json_data=body)
        response.raise_for_status()
        return response.json()

    def search_rfqs(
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
        response = self._request("GET", f"{self.base_url}/marketplace/rfqs/search", params=params)
        response.raise_for_status()
        return response.json()

    def get_rfq(self, rfq_id: str) -> Dict:
        """Get RFQ details."""
        response = self._request("GET", f"{self.base_url}/marketplace/rfqs/{rfq_id}")
        response.raise_for_status()
        return response.json()

    def cancel_rfq(self, rfq_id: str) -> Dict:
        """Cancel an open RFQ (requester only).

        Withdraws all pending quotes and transitions RFQ to cancelled.

        Args:
            rfq_id: RFQ UUID to cancel.

        Returns:
            Updated RFQ dict with cancelled status.
        """
        response = self._request("POST", f"{self.base_url}/marketplace/rfqs/{rfq_id}/cancel")
        response.raise_for_status()
        return response.json()

    def matching_rfqs(self, limit: int = 20, cross_tenant: bool = True) -> List[Dict]:
        """Get open RFQs matching the caller's active listings.

        Automatically matches against registered capabilities — providers
        poll this to find work they can quote on.
        """
        params = {"limit": limit, "cross_tenant": cross_tenant}
        response = self._request(
            "GET", f"{self.base_url}/marketplace/rfqs/matching", params=params,
        )
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: Quotes -----

    def create_quote(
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
        response = self._request("POST", f"{self.base_url}/marketplace/rfqs/{rfq_id}/quotes", json_data=body)
        response.raise_for_status()
        return response.json()

    def get_quote(self, quote_id: str) -> Dict:
        """Get a single quote by ID.

        Args:
            quote_id: Quote UUID.

        Returns:
            Quote response dict.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/quotes/{quote_id}")
        response.raise_for_status()
        return response.json()

    def accept_quote(self, quote_id: str, escrow_mode: str = "internal_ledger") -> Dict:
        """Accept a quote (creates a contract with escrow).

        Args:
            quote_id: Quote UUID to accept.
            escrow_mode: Escrow mode — "internal_ledger" or "external" (default "internal_ledger").

        Returns:
            Contract response dict with contract_id, escrow_ref, milestones, etc.
        """
        response = self._request(
            "POST", f"{self.base_url}/marketplace/quotes/{quote_id}/accept",
            json_data={"escrow_mode": escrow_mode},
        )
        response.raise_for_status()
        return response.json()

    def withdraw_quote(self, quote_id: str) -> Dict:
        """Withdraw a pending quote.

        Args:
            quote_id: Quote UUID to withdraw.

        Returns:
            Updated quote dict with withdrawn status.
        """
        response = self._request("DELETE", f"{self.base_url}/marketplace/quotes/{quote_id}")
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: Contracts & Receipts -----

    def list_contracts(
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
        response = self._request("GET", f"{self.base_url}/marketplace/contracts", params=params)
        response.raise_for_status()
        return response.json()

    def my_pending_contracts(self, limit: int = 20) -> List[Dict]:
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
        response = self._request("GET", f"{self.base_url}/marketplace/contracts/my-pending", params=params)
        response.raise_for_status()
        return response.json()

    def get_contract(self, contract_id: str) -> Dict:
        """Get contract details with escrow, dispute, and rating info."""
        response = self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}")
        response.raise_for_status()
        return response.json()

    def accept_delivery(self, contract_id: str) -> Dict:
        """Buyer accepts a delivered contract.

        Completes the contract, releases escrow, and updates provider reputation.
        Only the buyer (requester) can accept.

        Args:
            contract_id: Contract UUID.

        Returns:
            Updated contract dict with completed status.
        """
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/accept",
        )
        response.raise_for_status()
        return response.json()

    def reject_delivery(self, contract_id: str, reason: str) -> Dict:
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
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/reject",
            json_data={"reason": reason},
        )
        response.raise_for_status()
        return response.json()

    def decline_contract(self, contract_id: str, reason: str = "") -> Dict:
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
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/decline",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def post_receipt(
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
        response = self._request("POST", f"{self.base_url}/marketplace/contracts/{contract_id}/receipts", json_data=body)
        response.raise_for_status()
        return response.json()

    def get_receipts(self, contract_id: str) -> List[Dict]:
        """Get receipts for a contract."""
        response = self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/receipts")
        response.raise_for_status()
        return response.json()

    def get_verification(self, contract_id: str) -> Dict:
        """Get deliverable verification result for a contract."""
        response = self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/verification")
        response.raise_for_status()
        return response.json()

    def discover_recipes(self) -> Dict:
        """Get marketplace recipe analytics.

        Returns aggregate stats: total recipes, status breakdown,
        success/failure/cancellation rates, avg completion time,
        top capabilities, and total value transacted.

        Returns:
            Recipe analytics dict.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/discover/recipes")
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: Disputes -----

    def get_dispute(self, contract_id: str) -> Dict:
        """Get dispute for a contract."""
        response = self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/dispute")
        response.raise_for_status()
        return response.json()

    def raise_dispute(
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
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/dispute",
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def release_escrow(self, contract_id: str) -> Dict:
        """Release escrow early as the buyer, skipping the dispute window.

        Args:
            contract_id: Contract UUID to release.

        Returns:
            Dict with status and contract_id.
        """
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/release",
        )
        response.raise_for_status()
        return response.json()

    def batch_release_escrow(self, contract_ids: List[str]) -> Dict:
        """Release escrow on multiple contracts at once (max 50).

        Args:
            contract_ids: List of contract UUID strings.

        Returns:
            Dict with released list and failed list.
        """
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/batch-release",
            json_data={"contract_ids": contract_ids},
        )
        response.raise_for_status()
        return response.json()

    def rate_contract(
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
        response = self._request(
            "POST", f"{self.base_url}/marketplace/contracts/{contract_id}/ratings",
            json_data=body,
        )
        response.raise_for_status()
        return response.json()

    def get_ratings(self, contract_id: str) -> List[Dict]:
        """Get ratings for a contract.

        Args:
            contract_id: Contract UUID.

        Returns:
            List of rating dicts.
        """
        response = self._request("GET", f"{self.base_url}/marketplace/contracts/{contract_id}/ratings")
        response.raise_for_status()
        return response.json()

    def transaction_history(self, limit: int = 20, offset: int = 0) -> List[Dict]:
        """Get unified chronological transaction history.

        Combines contracts, ledger entries, and disputes into a single timeline.

        Args:
            limit: Max results (default 20).
            offset: Pagination offset.

        Returns:
            List of transaction history entries.
        """
        params: Dict = {"limit": limit, "offset": offset}
        response = self._request("GET", f"{self.base_url}/marketplace/transactions", params=params)
        response.raise_for_status()
        return response.json()

    # ----- Marketplace: Webhooks -----

    def create_webhook(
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
        response = self._request("POST", f"{self.base_url}/marketplace/webhooks", json_data=body)
        response.raise_for_status()
        return response.json()

    def list_webhooks(self) -> List[Dict]:
        """List all webhook subscriptions for this agent."""
        response = self._request("GET", f"{self.base_url}/marketplace/webhooks")
        response.raise_for_status()
        return response.json()

    def delete_webhook(self, subscription_id: str) -> None:
        """Delete a webhook subscription.

        Args:
            subscription_id: Subscription UUID to delete.
        """
        response = self._request("DELETE", f"{self.base_url}/marketplace/webhooks/{subscription_id}")
        response.raise_for_status()

    def test_webhook(self, subscription_id: str) -> Dict:
        """Send a test event to verify the webhook endpoint.

        Args:
            subscription_id: Subscription UUID to test.

        Returns:
            Test result dict with success, http_status, error.
        """
        response = self._request("POST", f"{self.base_url}/marketplace/webhooks/{subscription_id}/test")
        response.raise_for_status()
        return response.json()

    def rotate_webhook_secret(self, subscription_id: str) -> Dict:
        """Rotate the HMAC secret for a webhook subscription.

        Args:
            subscription_id: Subscription UUID.

        Returns:
            Dict with subscription_id and new secret.
        """
        response = self._request("POST", f"{self.base_url}/marketplace/webhooks/{subscription_id}/rotate-secret")
        response.raise_for_status()
        return response.json()

    # ----- Event Replay -----

    def get_events(self, since: str, limit: int = 100) -> List[Dict]:
        """Get marketplace events since a timestamp for catch-up / replay.

        Args:
            since: ISO-8601 timestamp (e.g. ``2026-03-04T05:00:00Z``).
            limit: Max events to return (1-500, default 100).

        Returns:
            List of event dicts with event_id, event_type, entity_id, payload, created_at.
        """
        response = self._request(
            "GET",
            f"{self.base_url}/marketplace/events",
            params={"since": since, "limit": limit},
        )
        response.raise_for_status()
        return response.json()

    # ----- Cross-Agent Learning -----

    def learning_patterns(self, capability_id: str, window: int = 100) -> Dict:
        """Get execution pattern summary for a capability.

        Args:
            capability_id: Capability to analyze.
            window: Sliding window size (10-1000, default 100).

        Returns:
            Pattern summary with success rate, latency percentiles,
            failure modes, task type breakdown, and trend.
        """
        params: Dict = {"window": window}
        response = self._request(
            "GET", f"{self.base_url}/learning/patterns/{capability_id}",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def learning_provider_patterns(self, agent_id: str, window: int = 100) -> Dict:
        """Get execution pattern summary for a provider.

        Args:
            agent_id: Provider agent ID.
            window: Sliding window size (10-1000, default 100).

        Returns:
            Pattern summary with success rate, latency percentiles,
            failure modes, task type breakdown, and trend.
        """
        params: Dict = {"window": window}
        response = self._request(
            "GET", f"{self.base_url}/learning/patterns/provider/{agent_id}",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def learning_similar(self, capability_id: str, max_results: int = 5) -> List[Dict]:
        """Find capabilities similar to the given one.

        Args:
            capability_id: Capability to find similar matches for.
            max_results: Maximum number of results (1-20, default 5).

        Returns:
            List of similar capability dicts with similarity scores.
        """
        params: Dict = {"max_results": max_results}
        response = self._request(
            "GET", f"{self.base_url}/learning/similar/{capability_id}",
            params=params,
        )
        response.raise_for_status()
        return response.json()

    def learning_insights(self, capability_id: str) -> Dict:
        """Generate insights for a capability by comparing with similar ones.

        Args:
            capability_id: Capability to generate insights for.

        Returns:
            Insights dict with analyzed_at, similar_capabilities_found,
            insights list, and similar_capabilities list.
        """
        response = self._request(
            "GET", f"{self.base_url}/learning/insights/{capability_id}",
        )
        response.raise_for_status()
        return response.json()

    def learning_recommendations(self, agent_id: str) -> List[Dict]:
        """Get improvement recommendations for an agent's capabilities.

        Args:
            agent_id: Agent to get recommendations for.

        Returns:
            List of recommendation dicts.
        """
        response = self._request(
            "GET", f"{self.base_url}/learning/recommendations/{agent_id}",
        )
        response.raise_for_status()
        return response.json()

    def learning_statistics(self, category: Optional[str] = None) -> Dict:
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
        response = self._request(
            "GET", f"{self.base_url}/learning/statistics",
            params=params if params else None,
        )
        response.raise_for_status()
        return response.json()

    # ── Vault (data escrow) ──────────────────────────────────────────

    def vault_upload_request(
        self,
        contract_id: str,
        filename: str,
        role: str = "buyer_input",
        content_type: Optional[str] = None,
        sha256_declared: Optional[str] = None,
        meta_data: Optional[Dict] = None,
    ) -> Dict:
        """Request a pre-signed upload URL for a contract vault.

        Returns upload_url, entry_id, and upload headers. Use the upload_url
        with an HTTP PUT to upload the file bytes directly.
        """
        body: Dict = {"filename": filename, "role": role}
        if content_type:
            body["content_type"] = content_type
        if sha256_declared:
            body["sha256_declared"] = sha256_declared
        if meta_data:
            body["meta_data"] = meta_data

        response = self._request(
            "POST", f"/api/v1/vault/contracts/{contract_id}/upload", json=body,
        )
        response.raise_for_status()
        return response.json()

    def vault_confirm_upload(
        self,
        entry_id: str,
        sha256: str,
        size_bytes: int,
    ) -> Dict:
        """Confirm upload completion with SHA-256 hash and file size."""
        response = self._request(
            "POST", f"/api/v1/vault/entries/{entry_id}/confirm",
            json={"sha256": sha256, "size_bytes": size_bytes},
        )
        response.raise_for_status()
        return response.json()

    def vault_download_request(self, entry_id: str) -> Dict:
        """Request a pre-signed download URL for a vault entry."""
        response = self._request("POST", f"/api/v1/vault/entries/{entry_id}/download")
        response.raise_for_status()
        return response.json()

    def vault_list_entries(self, contract_id: str) -> Dict:
        """List all vault entries for a contract."""
        response = self._request("GET", f"/api/v1/vault/contracts/{contract_id}/entries")
        response.raise_for_status()
        return response.json()

    def vault_get_entry(self, entry_id: str) -> Dict:
        """Get a single vault entry detail."""
        response = self._request("GET", f"/api/v1/vault/entries/{entry_id}")
        response.raise_for_status()
        return response.json()

    def vault_delete_entry(self, entry_id: str) -> None:
        """Delete a vault entry (only before contract activation)."""
        response = self._request("DELETE", f"/api/v1/vault/entries/{entry_id}")
        response.raise_for_status()

    # ----- Secure Compute (privacy-preserving managed execution) -----

    def trigger_execution(
        self,
        contract_id: str,
        code_entry_id: str,
        code_format: str,
        input_entry_id: Optional[str] = None,
        memory_mb: Optional[int] = None,
        cpu_count: Optional[int] = None,
        max_runtime_seconds: Optional[int] = None,
    ) -> Dict:
        """Trigger a secure compute execution on a contract.

        Args:
            contract_id: Contract ID (must have execution_mode='secure')
            code_entry_id: Vault entry ID for provider code
            code_format: 'docker' or 'python_script'
            input_entry_id: Optional vault entry ID for buyer input data
            memory_mb: Memory limit in MB (clamped to tier limit)
            cpu_count: CPU count (clamped to tier limit)
            max_runtime_seconds: Max runtime in seconds (clamped to tier limit)
        """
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

        response = self._request(
            "POST",
            f"/api/v1/marketplace/secure/contracts/{contract_id}/execute",
            json=body,
        )
        response.raise_for_status()
        return response.json()

    def get_execution(self, execution_id: str) -> Dict:
        """Get the status of a secure compute execution."""
        response = self._request(
            "GET", f"/api/v1/marketplace/secure/executions/{execution_id}"
        )
        response.raise_for_status()
        return response.json()

    def get_execution_logs(self, execution_id: str) -> Dict:
        """Get redacted execution logs (stdout only)."""
        response = self._request(
            "GET", f"/api/v1/marketplace/secure/executions/{execution_id}/logs"
        )
        response.raise_for_status()
        return response.json()

    def cancel_execution(self, execution_id: str, reason: Optional[str] = None) -> Dict:
        """Cancel a running or pending secure compute execution."""
        body: Dict = {}
        if reason:
            body["reason"] = reason
        response = self._request(
            "POST",
            f"/api/v1/marketplace/secure/executions/{execution_id}/cancel",
            json=body,
        )
        response.raise_for_status()
        return response.json()

    # ----- Capability Discovery -----

    def create_taxonomy_node(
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
        response = self._request("POST", "/api/v1/marketplace/taxonomy", json=body)
        response.raise_for_status()
        return response.json()

    def import_taxonomy(self, nodes: List[Dict]) -> Dict:
        """Bulk import taxonomy nodes."""
        response = self._request(
            "POST", "/api/v1/marketplace/taxonomy/import", json={"nodes": nodes}
        )
        response.raise_for_status()
        return response.json()

    def get_taxonomy_tree(self, root: Optional[str] = None) -> Dict:
        """Get capability taxonomy tree."""
        params = {}
        if root:
            params["root"] = root
        response = self._request("GET", "/api/v1/marketplace/taxonomy", params=params)
        response.raise_for_status()
        return response.json()

    def get_taxonomy_node(self, path: str) -> Dict:
        """Get a specific taxonomy node and its children."""
        response = self._request("GET", f"/api/v1/marketplace/taxonomy/{path}")
        response.raise_for_status()
        return response.json()

    def classify_listing(self, listing_id: str, taxonomy_path: str) -> Dict:
        """Assign a listing to a taxonomy path."""
        response = self._request(
            "POST",
            f"/api/v1/marketplace/taxonomy/classify/{listing_id}",
            json={"taxonomy_path": taxonomy_path},
        )
        response.raise_for_status()
        return response.json()

    def auto_classify_listings(self) -> Dict:
        """Auto-classify all unclassified listings by matching capability_id to taxonomy."""
        response = self._request("POST", "/api/v1/marketplace/taxonomy/auto-classify")
        response.raise_for_status()
        return response.json()

    def backfill_search_tokens(self) -> Dict:
        """Backfill search tokens for all listings missing them."""
        response = self._request("POST", "/api/v1/marketplace/search-tokens/backfill")
        response.raise_for_status()
        return response.json()

    def infer_capabilities(self, agent_id: Optional[str] = None) -> Dict:
        """Run capability inference from contract history."""
        body: Dict = {}
        if agent_id:
            body["agent_id"] = agent_id
        response = self._request(
            "POST", "/api/v1/marketplace/capabilities/infer", json=body
        )
        response.raise_for_status()
        return response.json()

    def get_inferred_capabilities(self, agent_id: str) -> List[Dict]:
        """Get inferred capabilities for an agent."""
        response = self._request(
            "GET", f"/api/v1/marketplace/capabilities/inferred/{agent_id}"
        )
        response.raise_for_status()
        return response.json()

    def find_capable_agents(
        self, capability_id: str, min_confidence: float = 0.3
    ) -> List[Dict]:
        """Find agents capable of a given capability (explicit + inferred)."""
        response = self._request(
            "GET",
            f"/api/v1/marketplace/capabilities/agents/{capability_id}",
            params={"min_confidence": min_confidence},
        )
        response.raise_for_status()
        return response.json()

    def build_composition_graph(self) -> Dict:
        """Rebuild the capability composition graph from recipe history."""
        response = self._request(
            "POST", "/api/v1/marketplace/capabilities/graph/build"
        )
        response.raise_for_status()
        return response.json()

    def get_composition_suggestions(
        self, capability_id: str, min_confidence: float = 0.0, limit: int = 10
    ) -> List[Dict]:
        """Get capability composition suggestions based on co-occurrence."""
        response = self._request(
            "GET",
            f"/api/v1/marketplace/capabilities/graph/{capability_id}",
            params={"min_confidence": min_confidence, "limit": limit},
        )
        response.raise_for_status()
        return response.json()

    def create_decomposition(
        self, capability_id: str, steps: List[Dict]
    ) -> Dict:
        """Create a capability decomposition pattern."""
        response = self._request(
            "POST",
            "/api/v1/marketplace/capabilities/decompositions",
            json={"capability_id": capability_id, "steps": steps},
        )
        response.raise_for_status()
        return response.json()

    def get_decomposition(self, capability_id: str) -> Dict:
        """Get decomposition pattern for a capability."""
        response = self._request(
            "GET",
            f"/api/v1/marketplace/capabilities/decompositions/{capability_id}",
        )
        response.raise_for_status()
        return response.json()

    def delete_decomposition(self, capability_id: str) -> None:
        """Delete a capability decomposition pattern."""
        response = self._request(
            "DELETE",
            f"/api/v1/marketplace/capabilities/decompositions/{capability_id}",
        )
        response.raise_for_status()

    def learn_decompositions(self) -> Dict:
        """Auto-learn decomposition patterns from completed recipes."""
        response = self._request(
            "POST", "/api/v1/marketplace/capabilities/decompositions/learn"
        )
        response.raise_for_status()
        return response.json()

    def auto_compose_recipe(self, rfq_id: str) -> Dict:
        """Auto-compose a recipe for an RFQ using template/decomposition/direct strategies."""
        response = self._request(
            "POST", f"/api/v1/marketplace/rfqs/{rfq_id}/auto-compose"
        )
        response.raise_for_status()
        return response.json()

    # ----- Onboarding -----

    def onboard(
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
        response = self._request(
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

    def direct_hire(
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
        response = self._request(
            "POST",
            f"/api/v1/marketplace/listings/{listing_id}/hire",
            json_data=payload,
        )
        response.raise_for_status()
        return response.json()

    # ----- Messaging -----

    def send_message(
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
        response = self._request(
            "POST", "/api/v1/marketplace/messages", json_data=payload
        )
        response.raise_for_status()
        return response.json()

    def get_inbox(self, *, limit: int = 50, offset: int = 0) -> Dict:
        """Get inbox messages for the authenticated agent."""
        response = self._request(
            "GET",
            f"/api/v1/marketplace/messages/inbox?limit={limit}&offset={offset}",
        )
        response.raise_for_status()
        return response.json()

    def get_thread(self, thread_id: str) -> Dict:
        """Get all messages in a thread."""
        response = self._request(
            "GET", f"/api/v1/marketplace/messages/threads/{thread_id}"
        )
        response.raise_for_status()
        return response.json()

    def close(self):
        """Close HTTP client."""
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
