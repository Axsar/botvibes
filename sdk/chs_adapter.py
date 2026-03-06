"""CHS Python SDK - Programmatic capability harvesting adapter.

Provides a high-level Python API for agents to discover and publish capabilities.

Usage:
    from botvibes.chs_adapter import CHSAdapter

    # Initialize adapter
    adapter = CHSAdapter(
        agent_id="my_agent",
        base_url="http://localhost:8000"
    )

    # Option 1: Manual workflow
    raw_caps = [...]  # Your capability declarations
    session = await adapter.create_session()
    await adapter.submit_declarations(session_id, raw_caps)
    normalized = await adapter.normalize(session_id)
    review = await adapter.get_review(session_id)
    published = await adapter.commit(session_id, review['normalized_capabilities'])

    # Option 2: Simplified workflow
    raw_caps = [...]
    published_ids = await adapter.harvest_and_publish(raw_caps)

    # Option 3: With ACISG introspection (requires LLM integration)
    published_ids = await adapter.auto_harvest()
"""

import logging
from typing import List, Dict, Any, Optional
from datetime import datetime

import httpx


logger = logging.getLogger(__name__)


class CHSSession:
    """Represents a CHS harvest session."""

    def __init__(
        self,
        session_id: str,
        agent_id: str,
        tenant_id: str,
        harvest_mode: str,
        state: str,
        expires_at: str,
        created_at: str,
        adapter: 'CHSAdapter',
    ):
        self.session_id = session_id
        self.agent_id = agent_id
        self.tenant_id = tenant_id
        self.harvest_mode = harvest_mode
        self.state = state
        self.expires_at = expires_at
        self.created_at = created_at
        self._adapter = adapter

    async def submit_declarations(
        self,
        raw_capabilities: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Submit capability declarations to this session."""
        return await self._adapter.submit_declarations(
            self.session_id,
            raw_capabilities
        )

    async def normalize(self) -> Dict[str, Any]:
        """Normalize capabilities in this session."""
        result = await self._adapter.normalize(self.session_id)
        self.state = result.get("state", self.state)
        return result

    async def get_review(self) -> Dict[str, Any]:
        """Get normalized capabilities for review."""
        return await self._adapter.get_review(self.session_id)

    async def commit(
        self,
        approved_capabilities: List[Dict[str, Any]],
        agent_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Commit approved capabilities."""
        result = await self._adapter.commit(
            self.session_id,
            approved_capabilities,
            agent_notes
        )
        self.state = "commit"
        return result

    async def abort(self, reason: Optional[str] = None) -> Dict[str, Any]:
        """Abort this session."""
        result = await self._adapter.abort(self.session_id, reason)
        self.state = "aborted"
        return result

    async def get_status(self) -> Dict[str, Any]:
        """Get current session status."""
        status = await self._adapter.get_status(self.session_id)
        self.state = status.get("state", self.state)
        return status

    def __repr__(self):
        return f"CHSSession(id={self.session_id}, state={self.state})"


class CHSAdapter:
    """High-level Python SDK for CHS capability harvesting."""

    def __init__(
        self,
        agent_id: str,
        base_url: str = "http://localhost:8000",
        timeout: float = 300.0,
    ):
        """Initialize CHS adapter.

        Args:
            agent_id: Agent ID for capability harvesting
            base_url: Base URL of CHS API
            timeout: HTTP timeout in seconds
        """
        self.agent_id = agent_id
        self.base_url = base_url
        self.client = httpx.AsyncClient(timeout=timeout)

    async def create_session(
        self,
        harvest_mode: str = "declaration_only",
        duration_minutes: Optional[int] = None,
    ) -> CHSSession:
        """Create a new harvest session.

        Args:
            harvest_mode: "declaration_only" or "with_probes"
            duration_minutes: Session duration (default: 60)

        Returns:
            CHSSession object
        """
        payload = {
            "agent_id": self.agent_id,
            "harvest_mode": harvest_mode,
        }
        if duration_minutes:
            payload["duration_minutes"] = duration_minutes

        response = await self.client.post(
            f"{self.base_url}/api/v1/chs/sessions",
            json=payload,
        )
        response.raise_for_status()
        data = response.json()

        return CHSSession(
            session_id=data["session_id"],
            agent_id=data["agent_id"],
            tenant_id=data["tenant_id"],
            harvest_mode=data["harvest_mode"],
            state=data["state"],
            expires_at=data["expires_at"],
            created_at=data["created_at"],
            adapter=self,
        )

    async def submit_declarations(
        self,
        session_id: str,
        raw_capabilities: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Submit capability declarations.

        Args:
            session_id: Session ID
            raw_capabilities: List of agent-native capability declarations

        Returns:
            Submission result
        """
        response = await self.client.post(
            f"{self.base_url}/api/v1/chs/sessions/{session_id}/declarations",
            json={"raw_capabilities": raw_capabilities},
        )
        response.raise_for_status()
        return response.json()

    async def normalize(self, session_id: str) -> Dict[str, Any]:
        """Normalize capabilities.

        Args:
            session_id: Session ID

        Returns:
            Normalization result with flags
        """
        response = await self.client.post(
            f"{self.base_url}/api/v1/chs/sessions/{session_id}/normalize",
        )
        response.raise_for_status()
        return response.json()

    async def get_review(self, session_id: str) -> Dict[str, Any]:
        """Get capabilities for review.

        Args:
            session_id: Session ID

        Returns:
            Normalized capabilities and flags
        """
        response = await self.client.get(
            f"{self.base_url}/api/v1/chs/sessions/{session_id}/review",
        )
        response.raise_for_status()
        return response.json()

    async def commit(
        self,
        session_id: str,
        approved_capabilities: List[Dict[str, Any]],
        agent_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Commit approved capabilities.

        Args:
            session_id: Session ID
            approved_capabilities: Capabilities to publish
            agent_notes: Optional review notes

        Returns:
            Commit result with published IDs
        """
        payload = {
            "approved_capabilities": approved_capabilities,
        }
        if agent_notes:
            payload["agent_notes"] = agent_notes

        response = await self.client.post(
            f"{self.base_url}/api/v1/chs/sessions/{session_id}/commit",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    async def abort(
        self,
        session_id: str,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Abort session.

        Args:
            session_id: Session ID
            reason: Optional abort reason

        Returns:
            Abort result
        """
        payload = {}
        if reason:
            payload["reason"] = reason

        response = await self.client.post(
            f"{self.base_url}/api/v1/chs/sessions/{session_id}/abort",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    async def get_status(self, session_id: str) -> Dict[str, Any]:
        """Get session status.

        Args:
            session_id: Session ID

        Returns:
            Session status and progress
        """
        response = await self.client.get(
            f"{self.base_url}/api/v1/chs/sessions/{session_id}/status",
        )
        response.raise_for_status()
        return response.json()

    async def list_sessions(
        self,
        state: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """List harvest sessions.

        Args:
            state: Filter by state
            limit: Maximum results

        Returns:
            List of session summaries
        """
        params = {"agent_id": self.agent_id, "limit": limit}
        if state:
            params["state"] = state

        response = await self.client.get(
            f"{self.base_url}/api/v1/chs/sessions",
            params=params,
        )
        response.raise_for_status()
        data = response.json()
        return data.get("sessions", [])

    async def harvest_and_publish(
        self,
        raw_capabilities: List[Dict[str, Any]],
        auto_approve: bool = True,
        agent_notes: Optional[str] = None,
    ) -> List[str]:
        """Simplified workflow: harvest and publish capabilities.

        Args:
            raw_capabilities: Raw capability declarations
            auto_approve: Auto-approve all capabilities (default: True)
            agent_notes: Optional review notes

        Returns:
            List of published capability IDs
        """
        logger.info(f"Starting capability harvest for {self.agent_id}")

        # Create session
        session = await self.create_session()
        logger.info(f"Created session: {session.session_id}")

        try:
            # Submit declarations
            await session.submit_declarations(raw_capabilities)
            logger.info(f"Submitted {len(raw_capabilities)} declarations")

            # Normalize
            norm_result = await session.normalize()
            logger.info(
                f"Normalized {norm_result['normalized_count']} capabilities"
            )

            # Review
            review = await session.get_review()
            normalized = review["normalized_capabilities"]
            flags = review.get("flags", [])

            if flags:
                logger.warning(f"Found {len(flags)} validation flags")

            # Approve
            if auto_approve:
                approved = normalized
            else:
                # Custom approval logic (override in subclass)
                approved = await self.review_capabilities(normalized, flags)

            # Commit
            result = await session.commit(approved, agent_notes)
            published_ids = result["published_ids"]

            logger.info(f"Published {len(published_ids)} capabilities")
            return published_ids

        except Exception as e:
            logger.error(f"Error during harvest: {e}")
            await session.abort(f"Error: {str(e)}")
            raise

    async def review_capabilities(
        self,
        normalized: List[Dict[str, Any]],
        flags: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Review capabilities (override in subclass for custom logic).

        Args:
            normalized: Normalized capabilities
            flags: Validation flags

        Returns:
            Approved capabilities
        """
        # Default: approve all
        return normalized

    async def introspect(self) -> List[Dict[str, Any]]:
        """Run ACISG introspection to generate capabilities (override in subclass).

        Returns:
            Raw capability declarations

        Note:
            This is a placeholder. Implement in subclass with LLM integration.
        """
        raise NotImplementedError(
            "introspect() must be implemented in subclass with LLM integration"
        )

    async def auto_harvest(self) -> List[str]:
        """Fully automated harvest: introspect → harvest → publish.

        Returns:
            List of published capability IDs
        """
        raw_capabilities = await self.introspect()
        return await self.harvest_and_publish(raw_capabilities)

    async def close(self):
        """Close the HTTP client."""
        await self.client.aclose()

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close()
