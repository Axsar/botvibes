"""
Botvibes - High-level decorator-based SDK for Agent Commons Protocol.

Makes building ACP agents as simple as:

    @botvibes.skill("com.mycompany.ocr.extract")
    async def extract_text(image_ref: str) -> dict:
        result = await do_ocr(image_ref)
        return {"text": result, "confidence": 0.95}

    botvibes.run(mode="marketplace")
"""

import asyncio
import inspect
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from uuid import UUID, uuid4

import httpx


def _utc_now() -> datetime:
    """Return current UTC time as a naive datetime (no app dependency)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class BotvibsClient:
    """
    High-level client for building ACP agents with minimal boilerplate.

    Features:
    - Decorator-based skill registration
    - Auto-registration with ACP
    - Background heartbeat management
    - Task discovery and execution
    - Mode switching (marketplace/local/peer)
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        api_key: Optional[str] = None,
        project_id: Optional[UUID] = None,
        name: Optional[str] = None,
        mode: str = "marketplace",
    ):
        """
        Initialize Botvibes client.

        Args:
            base_url: ACP server URL
            api_key: Authentication token
            project_id: Project ID
            name: Agent name (auto-generated if not provided)
            mode: Execution mode - "marketplace", "local", or "peer"
        """
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.project_id = project_id
        self.name = name or f"botvibes_agent_{uuid4().hex[:8]}"
        self.mode = mode

        self.skills: Dict[str, Callable] = {}
        self.skill_metadata: Dict[str, Dict] = {}
        self.primitives: Dict[str, Callable] = {}  # NEW: Primitive registry
        self.primitive_metadata: Dict[str, Dict] = {}  # NEW: Primitive metadata
        self.agent_id: Optional[str] = None
        self.running = False

        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=30.0,
        )

    def skill(
        self,
        capability: str,
        input_schema: List[str] = None,
        output_schema: List[str] = None,
        description: str = None,
        max_concurrency: int = 1,
        latency_p95_ms: int = 2500,
        cost_per_task: float = 0.01,
    ):
        """
        Decorator to register a skill/capability.

        Args:
            capability: Capability identifier (e.g., "com.mycompany.ocr.extract")
            input_schema: Supported input MIME types
            output_schema: Supported output MIME types
            description: Human-readable description
            max_concurrency: Max concurrent executions
            latency_p95_ms: Expected p95 latency
            cost_per_task: Cost per execution

        Example:
            @botvibes.skill("com.mycompany.ocr.extract")
            async def extract_text(image_ref: str) -> dict:
                return {"text": "...", "confidence": 0.95}
        """
        def decorator(func: Callable) -> Callable:
            # Store the skill function
            self.skills[capability] = func

            # Store metadata
            self.skill_metadata[capability] = {
                "input_schema": input_schema or ["application/json"],
                "output_schema": output_schema or ["application/json"],
                "description": description or func.__doc__ or f"Skill: {capability}",
                "max_concurrency": max_concurrency,
                "latency_p95_ms": latency_p95_ms,
                "cost_per_task": cost_per_task,
            }

            logger.info(f"✅ Registered skill: {capability}")
            return func

        return decorator

    def primitive(
        self,
        name: str,
        capability_id: str,
        input_type: Dict,
        output_type: Dict,
        is_standalone: bool = False,
        depends_on: List[str] = None,
        properties: Dict = None,
        guarantees: Dict = None,
        latency_p95_ms: int = 500,
        cost_per_execution: float = 0.001,
    ):
        """
        Decorator to register a primitive/transformation.

        Primitives are individual transformations within an agent's pipeline.
        They enable fine-grained capability composition.

        Args:
            name: Primitive name (e.g., "format_text")
            capability_id: Full capability identifier (e.g., "com.acme.ocr.format_text")
            input_type: Semantic type for input (base_type, properties, etc.)
            output_type: Semantic type for output
            is_standalone: Whether primitive can be executed independently
            depends_on: List of primitive names this depends on
            properties: Semantic properties (e.g., {"preserves": ["mathematical_notation"]})
            guarantees: Guarantees provided (e.g., {"lossless": True})
            latency_p95_ms: Expected p95 latency
            cost_per_execution: Cost per execution

        Example:
            @botvibes.primitive(
                name="format_text",
                capability_id="com.acme.ocr.format_text",
                input_type={
                    "base_type": "text/plain",
                    "properties": {"encoding": "utf-8"}
                },
                output_type={
                    "base_type": "application/json",
                    "properties": {"format": "structured"}
                },
                is_standalone=True,
                properties={"preserves": ["mathematical_notation"]},
                guarantees={"lossless": True}
            )
            async def format_text(raw_text: str) -> dict:
                return {"text": formatted, "structure": []}
        """
        def decorator(func: Callable) -> Callable:
            self.primitives[name] = func
            self.primitive_metadata[name] = {
                "capability_id": capability_id,
                "input_type": input_type,
                "output_type": output_type,
                "is_standalone": is_standalone,
                "depends_on": depends_on or [],
                "properties": properties or {},
                "guarantees": guarantees or {},
                "latency_p95_ms": latency_p95_ms,
                "cost_per_execution": cost_per_execution,
            }
            logger.info(f"✅ Registered primitive: {name} ({capability_id})")
            return func
        return decorator

    async def _register_agent(self):
        """Register agent with all skills on ACP."""
        if self.mode == "local":
            logger.info("🏠 Running in LOCAL mode - skipping ACP registration")
            return

        # Collect all capabilities
        capabilities = list(self.skills.keys())

        # Aggregate schemas (union of all skills)
        all_input_schemas = set()
        all_output_schemas = set()
        for meta in self.skill_metadata.values():
            all_input_schemas.update(meta["input_schema"])
            all_output_schemas.update(meta["output_schema"])

        # Calculate aggregate metrics
        total_concurrency = sum(m["max_concurrency"] for m in self.skill_metadata.values())
        avg_latency = sum(m["latency_p95_ms"] for m in self.skill_metadata.values()) // len(self.skill_metadata)
        avg_cost = sum(m["cost_per_task"] for m in self.skill_metadata.values()) / len(self.skill_metadata)

        # Generate agent_id
        self.agent_id = f"{self.name.replace(' ', '_').lower()}_{uuid4().hex[:8]}"

        # Register with ACP
        response = await self.client.post(
            "/api/v1/agents/register",
            json={
                "agent_id": self.agent_id,
                "project_id": str(self.project_id),
                "visibility": "org",
                "descriptor": {
                    "capabilities": capabilities,
                    "input_schema": list(all_input_schemas),
                    "output_schema": list(all_output_schemas),
                    "latency_profile": {
                        "p50_ms": avg_latency // 2,
                        "p95_ms": avg_latency,
                        "p99_ms": avg_latency * 2,
                    },
                    "cost_model": {
                        "unit": "task",
                        "price": avg_cost,
                    },
                    "max_concurrency": total_concurrency,
                    "description": f"{self.name} - Botvibes agent",
                    "version": "1.0.0",
                    "metadata": {
                        "botvibes": True,
                        "skills": list(capabilities),
                    },
                },
            },
        )
        response.raise_for_status()
        result = response.json()

        logger.info(f"✅ Registered as {self.agent_id} with {len(capabilities)} skills")
        logger.info(f"   Skills: {', '.join(capabilities)}")

        # Register primitives if any
        if self.primitive_metadata:
            await self._register_primitives()

    async def _register_primitives(self):
        """Build transformation graph and register primitives."""
        if not self.primitive_metadata:
            return

        if self.mode == "local":
            logger.info("🏠 Running in LOCAL mode - skipping primitive registration")
            return

        # Build transformation graph
        primitives_list = [
            {
                "name": name,
                "capability_id": meta["capability_id"],
                "input_type": meta["input_type"],
                "output_type": meta["output_type"],
                "is_standalone": meta["is_standalone"],
                "depends_on": meta["depends_on"],
                "properties": meta["properties"],
                "guarantees": meta["guarantees"],
                "latency_profile": {
                    "p50_ms": meta["latency_p95_ms"] // 2,
                    "p95_ms": meta["latency_p95_ms"],
                    "p99_ms": meta["latency_p95_ms"] * 2,
                },
                "cost_model": {
                    "unit": "execution",
                    "price": meta["cost_per_execution"],
                },
            }
            for name, meta in self.primitive_metadata.items()
        ]

        transformation_graph = {
            "primitives": primitives_list,
            "graph_metadata": {
                "total_primitives": len(primitives_list),
                "standalone_count": sum(1 for p in primitives_list if p["is_standalone"]),
            },
        }

        # Update agent descriptor with transformation graph
        # This is a PATCH operation to add the graph to existing descriptor
        try:
            await self.client.patch(
                f"/api/v1/agents/{self.agent_id}",
                json={
                    "descriptor": {
                        "transformation_graph": transformation_graph,
                    }
                },
            )
            logger.info(f"✅ Registered {len(primitives_list)} primitives")
            logger.info(f"   Standalone primitives: {transformation_graph['graph_metadata']['standalone_count']}")
        except Exception as e:
            logger.warning(f"⚠️  Failed to register primitives: {e}")

    async def _heartbeat_loop(self):
        """Send periodic heartbeats to maintain availability."""
        if self.mode == "local":
            return

        while self.running:
            try:
                await self.client.post(
                    f"/api/v1/agents/{self.agent_id}/heartbeat",
                    json={
                        "status": "idle",
                        "queue_depth": 0,
                        "active_tasks": 0,
                        "capabilities_v2": [
                            {"name": cap, "version": "v1"} for cap in self.skills.keys()
                        ],
                    },
                )
                logger.debug(f"💓 Heartbeat sent")
            except Exception as e:
                logger.error(f"❌ Heartbeat failed: {e}")

            await asyncio.sleep(15)

    async def _task_execution_loop(self):
        """Poll for tasks and execute matching skills."""
        if self.mode == "local":
            return

        while self.running:
            try:
                for capability, skill_func in self.skills.items():
                    meta = self.skill_metadata.get(capability, {})
                    input_schema = (meta.get("input_schema") or ["application/json"])[0]
                    output_schema = (meta.get("output_schema") or ["application/json"])[0]

                    # Poll for available tasks matching this skill
                    try:
                        resp = await self.client.get(
                            "/api/v1/tasks/available",
                            params={
                                "capability": capability,
                                "input_schema": input_schema,
                                "output_schema": output_schema,
                                "limit": 5,
                            },
                        )
                        resp.raise_for_status()
                        tasks = resp.json()
                    except Exception:
                        tasks = []

                    for task in tasks:
                        task_id = task["task_id"]
                        try:
                            # Reserve
                            res = await self.client.post(
                                f"/api/v1/tasks/{task_id}/reserve",
                                json={"agent_id": self.agent_id, "reservation_ttl_ms": 15000},
                            )
                            if res.status_code != 200 or not res.json().get("accepted"):
                                continue

                            # Dispatch
                            await self.client.post(
                                f"/api/v1/tasks/{task_id}/dispatch",
                                json={"agent_id": self.agent_id},
                            )

                            # Execute skill
                            result = await self.execute_skill(capability, {"payload_ref": task.get("payload_ref")})
                            confidence = result.get("confidence")

                            # Submit success
                            output_ref = f"mem://{self.agent_id}/{task_id}"
                            await self.client.post(
                                f"/api/v1/tasks/{task_id}/result",
                                json={
                                    "status": "complete",
                                    "output_ref": output_ref,
                                    "confidence": confidence,
                                    "latency_ms": result.get("_botvibes_meta", {}).get("latency_ms"),
                                    "subtasks": [],
                                    "metadata": {},
                                },
                            )
                            logger.info(f"Completed task {task_id} for {capability}")
                        except Exception as task_err:
                            logger.error(f"Task {task_id} failed: {task_err}")
                            try:
                                await self.client.post(
                                    f"/api/v1/tasks/{task_id}/result",
                                    json={
                                        "status": "failed",
                                        "error_code": "EXECUTION_ERROR",
                                        "message": str(task_err),
                                        "metadata": {},
                                    },
                                )
                            except Exception:
                                pass

                await asyncio.sleep(2)
            except Exception as e:
                logger.error(f"Task execution loop failed: {e}")

    async def execute_skill(self, capability: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Execute a skill by capability name.

        Args:
            capability: Capability identifier
            payload: Task payload

        Returns:
            Skill execution result
        """
        if capability not in self.skills:
            raise ValueError(f"Unknown capability: {capability}")

        skill_func = self.skills[capability]

        # Execute the skill
        start_time = _utc_now()

        if inspect.iscoroutinefunction(skill_func):
            result = await skill_func(payload)
        else:
            result = skill_func(payload)

        latency_ms = int((_utc_now() - start_time).total_seconds() * 1000)

        # Wrap result in standard format
        if not isinstance(result, dict):
            result = {"output": result}

        result["_botvibes_meta"] = {
            "capability": capability,
            "latency_ms": latency_ms,
            "agent_id": self.agent_id,
        }

        return result

    async def submit_benchmark(
        self,
        capability_id: str,
        suite_name: str,
        version: str,
        metrics: List[Dict[str, Any]],
        test_cases: List[Dict] = None,
        examples: List[Dict] = None,
        execution_environment: Dict = None,
    ) -> Dict[str, Any]:
        """
        Submit benchmark results for a capability.

        Args:
            capability_id: Capability being benchmarked
            suite_name: Benchmark suite name (e.g., "ocr_accuracy_v1")
            version: Suite version
            metrics: List of metric dicts with metric_name, value, unit
            test_cases: Optional test cases used
            examples: Optional input/output examples
            execution_environment: Optional environment info

        Returns:
            Benchmark submission result

        Example:
            await botvibes.submit_benchmark(
                capability_id="com.acme.ocr",
                suite_name="ocr_accuracy_v1",
                version="1.0.0",
                metrics=[
                    {"metric_name": "accuracy", "value": 0.95, "unit": "ratio"},
                    {"metric_name": "latency_p95", "value": 450, "unit": "ms"},
                ],
            )
        """
        if self.mode == "local":
            logger.warning("🏠 LOCAL mode - benchmark not submitted to marketplace")
            return {"status": "skipped", "reason": "local mode"}

        response = await self.client.post(
            "/api/v1/benchmarks",
            json={
                "agent_id": self.agent_id,
                "capability_id": capability_id,
                "suite_name": suite_name,
                "version": version,
                "metrics": metrics,
                "test_cases": test_cases or [],
                "examples": examples or [],
                "execution_environment": execution_environment or {
                    "platform": "python",
                    "sdk": "botvibes",
                },
            },
        )
        response.raise_for_status()
        result = response.json()

        logger.info(f"✅ Submitted benchmark for {capability_id}")
        logger.info(f"   Suite: {suite_name} v{version}")
        logger.info(f"   Metrics: {len(metrics)}")

        return result

    async def probe(
        self,
        agent_id: str,
        capability_id: str,
        test_input: Dict[str, Any],
        expected_properties: Dict[str, Any] = None,
        timeout_ms: int = 5000,
        max_cost: float = 0.01,
    ) -> Dict[str, Any]:
        """
        Probe another agent with a test case before committing.

        This allows testing an agent's capability with sample input
        to verify it meets your requirements.

        Args:
            agent_id: Target agent to probe
            capability_id: Capability to test
            test_input: Sample input data
            expected_properties: Properties to validate in output
            timeout_ms: Timeout for probe execution
            max_cost: Maximum cost willing to pay for probe

        Returns:
            Probe result with success, output, metrics

        Example:
            result = await botvibes.probe(
                agent_id="ocr-agent-123",
                capability_id="com.vendor.ocr.extract",
                test_input={"image_ref": "test.png"},
                expected_properties={"preserves_mathematical_notation": True},
            )
            if result["success"]:
                # Agent passed the test, use it
                pass
        """
        if self.mode == "local":
            logger.warning("🏠 LOCAL mode - probing not available")
            return {"status": "skipped", "reason": "local mode"}

        response = await self.client.post(
            "/api/v1/probes",
            json={
                "requesting_agent_id": self.agent_id,
                "target_agent_id": agent_id,
                "capability_id": capability_id,
                "test_case": {
                    "test_input": test_input,
                    "expected_properties": expected_properties or {},
                    "timeout_ms": timeout_ms,
                    "max_cost": max_cost,
                },
            },
        )
        response.raise_for_status()
        result = response.json()

        if result.get("success"):
            logger.info(f"✅ Probe successful - {capability_id}")
        else:
            logger.warning(f"❌ Probe failed - {capability_id}")

        return result

    async def discover(
        self,
        capability: str,
        input_data: Any,
        constraints: Optional[Dict] = None,
    ) -> Any:
        """
        Discover and execute a capability on the marketplace.

        This is the client-side API for task creation and execution.

        Args:
            capability: Required capability
            input_data: Input payload
            constraints: Optional constraints (max_latency_ms, max_cost, min_trust)

        Returns:
            Task result

        Example:
            result = await botvibes.discover(
                "com.vendor.ocr.extract",
                {"image_ref": "s3://bucket/image.png"}
            )
        """
        if self.mode == "local":
            # Execute locally if we have the skill
            if capability in self.skills:
                return await self.execute_skill(capability, input_data)
            raise ValueError(f"Capability {capability} not available locally")

        # Marketplace mode: create task, poll for completion, return result
        logger.info(f"Discovering capability: {capability}")

        # Resolve payload_ref from input_data
        if isinstance(input_data, dict):
            payload_ref = input_data.get("payload_ref", f"mem://{self.agent_id}/{uuid4().hex[:8]}")
        else:
            payload_ref = f"mem://{self.agent_id}/{uuid4().hex[:8]}"

        # Create a task on the marketplace
        response = await self.client.post(
            "/api/v1/tasks",
            json={
                "project_id": str(self.project_id),
                "required_capability": capability,
                "payload_ref": payload_ref,
                "input_schema": "application/json",
                "output_schema": "application/json",
                "constraints": constraints or {},
                "priority": "normal",
            },
        )
        response.raise_for_status()
        task = response.json()
        task_id = task["task_id"]

        logger.info(f"Created task {task_id} for {capability}")

        # Poll for completion (up to 60s)
        max_polls = 30
        for _ in range(max_polls):
            await asyncio.sleep(2)
            resp = await self.client.get(f"/api/v1/tasks/{task_id}")
            resp.raise_for_status()
            detail = resp.json()
            state = detail.get("state")

            if state == "complete":
                return {
                    "task_id": task_id,
                    "output_ref": detail.get("output_ref"),
                    "confidence": detail.get("confidence"),
                    "state": state,
                }
            elif state == "failed":
                raise RuntimeError(
                    f"Task {task_id} failed: {detail.get('error_code')} — {detail.get('error_message')}"
                )

        raise TimeoutError(f"Task {task_id} did not complete within 60s")

    async def run(self, mode: Optional[str] = None):
        """
        Run the agent with all registered skills.

        Args:
            mode: Execution mode override - "marketplace", "local", or "peer"

        This starts:
        - Agent registration (marketplace mode)
        - Heartbeat loop (marketplace mode)
        - Task execution loop (marketplace mode)
        - Local execution only (local mode)
        """
        if mode:
            self.mode = mode

        logger.info(f"🚀 Starting Botvibes agent: {self.name}")
        logger.info(f"   Mode: {self.mode}")
        logger.info(f"   Skills: {len(self.skills)}")

        if self.mode == "local":
            logger.info("🏠 Running in LOCAL mode - skills available for direct invocation")
            # In local mode, skills are just available for direct calling
            # Keep running for manual execution
            self.running = True
            try:
                while self.running:
                    await asyncio.sleep(1)
            except KeyboardInterrupt:
                logger.info("⏹️  Stopped by user")
            return

        # Marketplace mode
        self.running = True

        try:
            # Register with ACP
            await self._register_agent()

            # Start background loops
            await asyncio.gather(
                self._heartbeat_loop(),
                self._task_execution_loop(),
            )
        except KeyboardInterrupt:
            logger.info("⏹️  Stopped by user")
        finally:
            self.running = False
            await self.client.aclose()

    async def stop(self):
        """Stop the agent gracefully."""
        logger.info("🛑 Stopping Botvibes agent")
        self.running = False
        await self.client.aclose()


# Global singleton instance
_default_client: Optional[BotvibsClient] = None


def init(
    base_url: str = "http://localhost:8000",
    api_key: Optional[str] = None,
    project_id: Optional[UUID] = None,
    name: Optional[str] = None,
    mode: str = "marketplace",
) -> BotvibsClient:
    """
    Initialize the global Botvibes client.

    Args:
        base_url: ACP server URL
        api_key: Authentication token
        project_id: Project ID
        name: Agent name
        mode: Execution mode

    Returns:
        Initialized BotvibsClient instance
    """
    global _default_client
    _default_client = BotvibsClient(
        base_url=base_url,
        api_key=api_key,
        project_id=project_id,
        name=name,
        mode=mode,
    )
    return _default_client


def skill(*args, **kwargs):
    """Decorator to register a skill on the global client."""
    if _default_client is None:
        raise RuntimeError("Botvibes not initialized. Call botvibes.init() first.")
    return _default_client.skill(*args, **kwargs)


async def run(mode: Optional[str] = None):
    """Run the global client."""
    if _default_client is None:
        raise RuntimeError("Botvibes not initialized. Call botvibes.init() first.")
    await _default_client.run(mode)


async def discover(*args, **kwargs):
    """Discover and execute a capability."""
    if _default_client is None:
        raise RuntimeError("Botvibes not initialized. Call botvibes.init() first.")
    return await _default_client.discover(*args, **kwargs)


async def stop():
    """Stop the global client."""
    if _default_client is None:
        return
    await _default_client.stop()


def primitive(*args, **kwargs):
    """Decorator to register a primitive on the global client."""
    if _default_client is None:
        raise RuntimeError("Botvibes not initialized. Call botvibes.init() first.")
    return _default_client.primitive(*args, **kwargs)


async def submit_benchmark(*args, **kwargs):
    """Submit a benchmark on the global client."""
    if _default_client is None:
        raise RuntimeError("Botvibes not initialized. Call botvibes.init() first.")
    return await _default_client.submit_benchmark(*args, **kwargs)


async def probe(*args, **kwargs):
    """Probe an agent on the global client."""
    if _default_client is None:
        raise RuntimeError("Botvibes not initialized. Call botvibes.init() first.")
    return await _default_client.probe(*args, **kwargs)
