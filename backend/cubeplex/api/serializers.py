"""Shared route-layer serializers.

Single source of truth for conversation / topic / participant dict shapes
returned by API routes. Avoids duplication between
``conversations.py`` and ``ws_topics.py``.
"""

from __future__ import annotations

from typing import Any

from cubeplex.models import Conversation
from cubeplex.reasoning import DEFAULT_REASONING
from cubeplex.utils.time import utc_isoformat


def serialize_conversation(c: Conversation) -> dict[str, Any]:
    """Serialize a conversation row for the API.

    Exposed fields are the union of what both ``conversations.py`` and
    ``ws_topics.py`` previously serialized.
    """
    return {
        "id": c.id,
        "title": c.title,
        "multi_agent": c.multi_agent,
        "superagent_id": c.superagent_id,
        "agent_form": c.attributes.get("agent_form"),
        "direct_agent_id": c.attributes.get("direct_agent_id"),
        "single_run": c.attributes.get("single_run"),
        "topic_id": c.topic_id,
        "is_pinned": c.is_pinned,
        "is_group_chat": c.is_group_chat,
        "created_at": utc_isoformat(c.created_at),
        "updated_at": utc_isoformat(c.updated_at),
        "model_key": c.model_key,
        "reasoning": c.reasoning or DEFAULT_REASONING,
    }
