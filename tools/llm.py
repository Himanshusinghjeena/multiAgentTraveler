"""LLM access (Groq via langchain-groq).

When ``GROQ_API_KEY`` is missing the factory returns ``None`` and the graph
uses its deterministic template writer instead, so the whole workflow
(parallel agents, budget loop, human approval) runs offline.
"""

from __future__ import annotations

import config


def get_llm(temperature: float = 0.25):
    """Return a chat model or None when no key is configured."""
    key = config.groq_api_key()
    if not key:
        return None
    from langchain_groq import ChatGroq

    return ChatGroq(
        model=config.groq_model(),
        api_key=key,
        temperature=temperature,
        max_tokens=config.groq_max_tokens(),
        timeout=45,
        max_retries=1,
    )


def generate(llm, system: str, user: str) -> str:
    """Run one system + user chat turn and return the text."""
    from langchain_core.messages import HumanMessage, SystemMessage

    response = llm.invoke([SystemMessage(content=system), HumanMessage(content=user)])
    metadata = getattr(response, "response_metadata", None) or {}
    if metadata.get("finish_reason") == "length":
        # A cut-off answer is worse than the complete template fallback.
        raise RuntimeError("LLM response hit the token limit and was cut off.")
    content = getattr(response, "content", response)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text", "")))
            else:
                parts.append(str(block))
        return "".join(parts)
    return str(content)
