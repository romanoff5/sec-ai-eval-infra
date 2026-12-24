"""Bounded local HTTP transport. No proxies, redirects, remote URLs or credentials."""
import http.client
import json
import time

MAX_BODY = 2 * 1024 * 1024
MAX_LINE = 65536


class ContractError(Exception):
    """Sanitized failure: never include raw response bodies."""


def require(condition, label):
    if not condition:
        raise ContractError(label)


class LocalAPI:
    def __init__(self, timeout=120, port=8080):
        require(type(timeout) is int and 1 <= timeout <= 600, "invalid timeout")
        # Loopback only; the port is configurable because 8080 often hosts a local proxy (e.g. Burp).
        require(type(port) is int and 1024 <= port <= 65535, "invalid local port")
        self.timeout = timeout
        self.port = port
        self.first_token_seconds = None  # Measured on the last streamed reply.

    def request(self, path, body=None, stream=False, allowed=(200,)):
        require(path in ("/health", "/v1/models", "/props", "/v1/messages", "/v1/messages/count_tokens"), "unsupported endpoint")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        start = time.monotonic()
        self.first_token_seconds = None
        try:
            headers = {"Accept": "text/event-stream" if stream else "application/json",
                       "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
            raw = None if body is None else json.dumps(body).encode("utf-8")
            require(raw is None or len(raw) <= MAX_BODY, "request body limit")
            conn.request("GET" if body is None else "POST", path, body=raw, headers=headers)
            response = conn.getresponse()
            require(response.status in allowed, f"HTTP {response.status} at {path}")
            if stream and response.status == 200:
                require(response.getheader("Content-Type", "").split(";")[0].strip().lower() == "text/event-stream", "expected SSE content type")
                return response.status, self.read_events(response, start)
            require(response.getheader("Content-Type", "").split(";")[0].strip().lower() == "application/json", "expected JSON content type")
            chunks = []
            size = 0
            while True:
                require(time.monotonic() - start <= self.timeout, "request deadline exceeded")
                chunk = response.read1(min(65536, MAX_BODY + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                require(size <= MAX_BODY, "response body limit")
                chunks.append(chunk)
            return response.status, json.loads(b"".join(chunks))
        except ContractError:
            raise
        except (OSError, http.client.HTTPException, ValueError, UnicodeError) as exc:
            raise ContractError(f"transport or decoding failure: {type(exc).__name__}") from None
        finally:
            conn.close()

    def read_events(self, response, start):
        events, data = [], []
        event_name = None
        size = 0
        while True:
            require(time.monotonic() - start <= self.timeout, "stream deadline exceeded")
            line = response.readline(MAX_LINE + 1)
            if not line:
                break
            size += len(line)
            require(size <= MAX_BODY and len(line) <= MAX_LINE, "stream size limit")
            line = line.decode("utf-8").rstrip("\r\n")
            if not line:
                if data:
                    obj = json.loads("\n".join(data))
                    require(isinstance(obj, dict), "invalid SSE data")
                    require(event_name == obj.get("type"), "SSE event type mismatch")
                    events.append(obj)
                    if self.first_token_seconds is None and event_name == "content_block_delta":
                        self.first_token_seconds = time.monotonic() - start
                    require(len(events) <= 8192, "too many SSE events")
                    if event_name == "message_stop":
                        return events
                event_name, data = None, []
            elif line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
            elif line.startswith(":"):
                continue
        raise ContractError("stream ended without message_stop")

    def get(self, path):
        return self.request(path)[1]

    def post(self, path, body, stream=False):
        return self.request(path, body, stream=stream)[1]
