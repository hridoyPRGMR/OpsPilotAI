"""A tiny OpenAI-compatible stub for end-to-end tests: scripted SQL answers and hash embeddings.

No model, no network, no quota: the point is to exercise the engine's and gateway's *policy*
(guard, masking, allowlists, roles) with exactly the SQL a model might produce, including bad SQL.

    python stub_llm.py 18080 scenarios.json

scenarios.json: {"<substring of the question>": [<answer for attempt 1>, <attempt 2>, ...]}
An answer is {"sql": "...", "tables": [...]} or {"clarify": "..."}.  The attempt number is the number
of earlier assistant messages in the conversation (the engine adds one per rejected attempt).
"""

import hashlib
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIMENSIONS = 8


def embed(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode()).digest()
    return [(b - 127.5) / 127.5 for b in digest[:DIMENSIONS]]


def completion(scenarios: dict, messages: list[dict]) -> dict:
    question = next((m["content"] for m in reversed(messages) if m["role"] == "user"
                     and not m["content"].startswith(("Your previous answer was rejected", "The database rejected that query"))), "")
    if question == "Write the questions.":  # the starter-question request has its own reply shape
        return {"id": "stub", "object": "chat.completion", "created": 0, "model": "stub", "choices": [{
            "index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({"questions": [
                "How many bookings are there?", "Which hotels earn the most?", "Show bookings per month"]})}}]}
    attempt = sum(1 for m in messages if m["role"] == "assistant")
    script = next((v for k, v in scenarios.items() if k in question), None)
    if script is None:
        body = {"sql_query": "", "tables_used": [], "confidence_score": 0.2,
                "clarification_needed": True, "clarification_question": "Which data do you mean?"}
    else:
        step = script[min(attempt, len(script) - 1)]
        if "clarify" in step:
            body = {"sql_query": "", "tables_used": [], "confidence_score": 0.3,
                    "clarification_needed": True, "clarification_question": step["clarify"]}
        else:
            body = {"sql_query": step["sql"], "tables_used": step.get("tables", ["Bookings"]),
                    "confidence_score": 0.95, "clarification_needed": False, "clarification_question": "",
                    "presentation": step.get("presentation", "auto"), "intent": step.get("intent", "data"),
                    "assumptions": step.get("assumptions", []), "refusal_reason": step.get("refusal_reason", ""), "growth_factor": step.get("growth_factor", 1),
                    "columns": step.get("columns", []), "based_on_turn": step.get("based_on_turn", 0)}
    return {"id": "stub", "object": "chat.completion", "created": 0, "model": "stub",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(body)}}]}


def main() -> None:
    port = int(sys.argv[1])
    scenarios = json.load(open(sys.argv[2], encoding="utf-8")) if len(sys.argv) > 2 else {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(size) or b"{}")
            if self.path.endswith("/embeddings"):
                inputs = payload["input"] if isinstance(payload["input"], list) else [payload["input"]]
                out = {"object": "list", "model": "stub", "usage": {"prompt_tokens": 0, "total_tokens": 0},
                       "data": [{"object": "embedding", "index": i, "embedding": embed(t)}
                                for i, t in enumerate(inputs)]}
            elif self.path.endswith("/chat/completions"):
                out = completion(scenarios, payload["messages"])
            else:
                self.send_error(404)
                return
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
