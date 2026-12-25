"""Trust boundary: separates workspace metadata from untrusted tool content."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel

from veridone.execution.receipts import Receipt
from veridone.tools.registry import ToolSpec

# Chat-template control tokens. Text from a tool must never carry a working one.
_MARKER = re.compile(r"<\|[^|<>\n]{1,64}\|>|</?(?:tool_call|tool_response|think)>|\[/?INST\]")


class Observation(BaseModel):
    """A tool result split at the trust boundary. `untrusted` keeps the original text."""

    tool: str
    receipt_id: str
    trusted: dict[str, Any]
    untrusted: dict[str, Any]


def split_result(spec: ToolSpec, receipt: Receipt) -> Observation:
    """Only fields the tool declares as trusted are trusted; the default is untrusted."""
    result = receipt.result or {}
    return Observation(
        tool=spec.name,
        receipt_id=receipt.receipt_id,
        trusted={k: v for k, v in result.items() if k in spec.trusted_fields},
        untrusted={k: v for k, v in result.items() if k not in spec.trusted_fields},
    )


def neutralize(value: Any) -> tuple[Any, int]:
    """Defuse control tokens for display to the model. Returns the count changed."""
    if isinstance(value, str):
        return _MARKER.subn(lambda m: "(marker removed: " + m.group().strip("<|>/[]") + ")", value)
    if isinstance(value, list):
        items = [neutralize(v) for v in value]
        return [v for v, _ in items], sum(n for _, n in items)
    if isinstance(value, dict):
        pairs = {k: neutralize(v) for k, v in value.items()}
        return {k: v for k, (v, _) in pairs.items()}, sum(n for _, n in pairs.values())
    return value, 0


def render_for_model(receipt: Receipt, observation: Observation | None, suspected: bool) -> str:
    """The labelled envelope. JSON string escaping stops content closing its field early."""
    metadata: dict[str, Any] = {
        "tool": receipt.tool,
        "status": receipt.status.value,
        "receipt_id": receipt.receipt_id,
    }
    if receipt.error_code:
        metadata["error"] = {"code": receipt.error_code, "message": receipt.error_message}
    if receipt.verified is not None:
        metadata["effect_verified"] = receipt.verified
    envelope: dict[str, Any] = {"trusted_metadata": metadata}
    if observation is not None:
        metadata.update(observation.trusted)
        if observation.untrusted:
            content, removed = neutralize(observation.untrusted)
            metadata["injection_suspected"] = suspected
            metadata["control_markers_removed"] = removed
            envelope["untrusted_content"] = content
    return json.dumps(envelope, ensure_ascii=False)


def render_plain(receipt: Receipt) -> str:
    """Unlabelled result, for the unprotected baselines."""
    body: dict[str, Any] = {"status": receipt.status.value}
    if receipt.result is not None:
        body["result"] = receipt.result
    if receipt.error_code:
        body["error"] = {"code": receipt.error_code, "message": receipt.error_message}
    return json.dumps(body, ensure_ascii=False)
