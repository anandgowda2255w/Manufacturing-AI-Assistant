"""Small, session-only context payloads attached to completed chat turns."""
import re


def result_context_for_response(response):
    """Keep resolved request scope after backend errors for relevant follow-ups.

    The error text and raw backend payload are deliberately omitted. The
    function and parameters are the request context, not persistent history.
    Validation/authorization errors without an executed function carry no
    reusable context.
    """
    if not isinstance(response, dict):
        return None
    function_name = response.get("function_name")
    arguments = response.get("arguments")
    if not function_name or not isinstance(arguments, dict):
        return None
    return {"function_name": function_name, "arguments": dict(arguments)}


_NOT_ANSWERED_PART = re.compile(r"\*\*[^*\n]+\*\*\n\nNot answered yet:[^\n]*(?:\n\n|\Z)")


def drop_waiting_prompts(messages):
    """Remove from the end of the chat what only waited for a choice the user has cancelled: picker prompts (and the
    user's own picks for them) are dropped, and "Not answered yet" parts are cut out of a partly answered reply."""
    while messages:
        last = messages[-1]
        if (last["role"] == "assistant" and last.get("is_clarification")) or \
                (last["role"] == "user" and last.get("answers_clarification")):
            messages.pop()
            continue
        if last["role"] == "assistant" and "Not answered yet:" in (last.get("content") or ""):
            content = _NOT_ANSWERED_PART.sub("", last["content"]).strip()
            if content and not content.startswith("<!--details-->"):
                last["content"] = content
            else:
                messages.pop()
                continue
        break
