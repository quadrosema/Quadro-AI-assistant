import json
import re


def model_billing_disabled(error):
    """Check the provider's structured reason, including wrapped driver errors."""
    for cause in (error, error.__cause__):
        payload = getattr(cause, 'details', None)
        if getattr(cause, 'code', None) == 403 and isinstance(payload, dict):
            detail = payload.get('error', payload)
            reasons = detail.get('details') if isinstance(detail, dict) else None
            if isinstance(reasons, list) and any(isinstance(item, dict) and
                    item.get('reason') == 'BILLING_DISABLED' for item in reasons):
                return True
    return False

# Standalone affirmative used to confirm a pending action across turns. Broader
# than os_agent._CONFIRMATION_RE (the same-turn S2 gate, which must stay strict /
# start-anchored to defeat buried-"yes" injection). Here the entire short utterance
# IS the reply to "shall I proceed?", so a wider vocab is safe. The (?!\s+not\b)
# lookahead mirrors the S2 gate: a leading affirmative immediately negated
# ("absolutely not") must NOT confirm.
_AFFIRMATION_RE = re.compile(
    r"^\W*(yes|yeah|yep|yup|sure|ok|okay|of course|absolutely|please do|"
    r"confirm|confirmed|affirmative|affirm|"
    r"proceed|terminate|do it|go ahead|go for it|kill it|make it so)\b(?!\s+not\b)",
    re.IGNORECASE,
)

def is_affirmation(text: str) -> bool:
    """True if `text` is a standalone affirmative confirmation (HITL cross-turn)."""
    if has_confirmation_veto(text):
        return False
    remainder = (text or '').strip()
    # A leading yes followed by a new command or changed target must not replay
    # the old action. It goes through ordinary routing with that action cleared.
    found = False
    while remainder:
        match = _AFFIRMATION_RE.match(remainder)
        if not match:
            return found and remainder.strip(' .,!?;:').lower() == 'please'
        found = True
        remainder = remainder[match.end():].strip(' .,!?;:')
    return found


def has_confirmation_veto(text: str) -> bool:
    """A conditional or withdrawn yes never authorizes a destructive replay."""
    normalized = (text or '').replace('’', "'")
    return bool(re.search(
        r"\b(no|not|never|cancel|stop|wait|unless|if|maybe)\b|\bdon['’]?t\b|\bhold on\b",
        normalized, re.IGNORECASE))

def get_text_content(message) -> str:
    """Aggressively extracts text content or tool calls from a LangChain message."""
    # 1. Standard LangChain Tool Calls
    if hasattr(message, "tool_calls") and message.tool_calls:
        return json.dumps(message.tool_calls, indent=2)

    # 2. Google Vertex Native Function Calls (sometimes hide here)
    if hasattr(message, "additional_kwargs") and "function_call" in message.additional_kwargs:
        return str(message.additional_kwargs["function_call"])

    content = message.content
    if isinstance(content, list):
        # 3. Multimodal list payload
        text = "".join([c.get("text", "") if isinstance(c, dict) else str(c) for c in content])
        if text.strip():
            return text
        return json.dumps(content, indent=2)  # Fallback dump

    # 4. If it's literally empty, dump the raw LangChain object
    if not str(content).strip():
        return f"[RAW PAYLOAD DUMP]: {message.model_dump()}"

    return str(content)

def truncate_for_summary(text: str, max_length: int = 1950) -> str:
    """Truncates output to protect the supervisor's context window."""
    if len(text) > max_length:
        return text[:max_length] + "\n... [TRUNCATED DUE TO LENGTH]"
    return text
