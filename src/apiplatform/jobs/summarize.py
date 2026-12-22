"""The one job type: a summary per document, as a single chat call each."""

from __future__ import annotations

from apiplatform.contracts import ChatMessage, ChatRequest

INSTRUCTIONS = "Summarize the document in a few plain sentences. Do not add facts."


def summary_request(model: str, document: str, max_tokens: int) -> ChatRequest:
    return ChatRequest(
        model=model,
        max_tokens=max_tokens,
        messages=[
            ChatMessage(role="system", content=INSTRUCTIONS),
            ChatMessage(role="user", content=document),
        ],
    )
