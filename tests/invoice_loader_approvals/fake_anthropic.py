"""
A stand-in for the Claude API, for tests. The REAL anthropic SDK is used, pointed at a
canned local server, so a test exercises the request our code really builds (a typo in a
parameter name fails here, not in production) and the SDK's real response handling.

    fake = FakeClaude("reply text")            # or several, one per request
    result = ClaudePdf(client=fake.client()).parse("x.pdf", pdf_bytes)
    fake.requests[0]                           # the JSON body that was sent
"""

import json

import anthropic
import httpx2


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def stream_body(
    text: str, stop_reason: str = "end_turn", input_tokens=1200, output_tokens=300
) -> bytes:
    events = [
        _sse(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-test",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": input_tokens, "output_tokens": 1},
                },
            },
        ),
        _sse(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        _sse(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ),
        _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": output_tokens},
            },
        ),
        _sse("message_stop", {"type": "message_stop"}),
    ]
    return "".join(events).encode()


class FakeClaude:
    """Each argument is one reply: a string, a (text, stop_reason) pair, or an HTTP status int."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, int):
            return httpx2.Response(
                reply,
                json={
                    "type": "error",
                    "error": {
                        "type": "authentication_error",
                        "message": "invalid x-api-key",
                    },
                },
            )
        text, stop_reason = reply if isinstance(reply, tuple) else (reply, "end_turn")
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=stream_body(text, stop_reason),
        )

    def client(self) -> anthropic.Anthropic:
        return anthropic.Anthropic(
            api_key="test-key",
            base_url="https://claude.test",
            max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self._handle)),
        )
