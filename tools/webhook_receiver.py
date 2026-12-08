"""A tiny stand-in for a partner's webhook endpoint (for trying the API locally).

Prints each webhook and whether its signature is valid. Set WEBHOOK_SECRET to the
webhook_secret returned by POST /v1/api-keys to check signatures; without it, it just prints.
Set FAIL_FIRST=N to answer 500 to the first N deliveries, to watch the retries.
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.webhooks import SIGNATURE_HEADER, verify  # noqa: E402

SECRET = os.environ.get("WEBHOOK_SECRET")
fail_remaining = int(os.environ.get("FAIL_FIRST", "0"))


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        global fail_remaining
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        signature = self.headers.get(SIGNATURE_HEADER, "")
        valid = verify(SECRET, body, signature) if SECRET else "not checked (WEBHOOK_SECRET unset)"
        event = json.loads(body)
        data = event["data"]
        print(f"webhook {event['id']} {event['type']} txn={data['id']} status={data['status']} "
              f"decision={data['decision']} model={data['model']['status']} signature_valid={valid}", flush=True)

        code = 200
        if fail_remaining > 0:
            fail_remaining -= 1
            code = 500
        self.send_response(code)
        self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("webhook receiver listening on :9000", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()