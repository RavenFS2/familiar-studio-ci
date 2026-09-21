"""HTTP checker reference, intentionally not a polished UI acceptance example."""

import argparse
import json
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int)
parser.add_argument("--data", type=Path)
args = parser.parse_args()
tasks = json.loads(args.data.read_text(encoding="utf-8")) if args.data.exists() else []


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, html=False):
        raw = (body if html else json.dumps(body)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html" if html else "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/":
            self.reply(
                200, '<html><body><input name="title"><button>Add</button></body></html>', True
            )
        elif self.path == "/api/tasks":
            self.reply(200, tasks)
        else:
            self.reply(404, {"error": "Missing"})

    def change(self, patch=False):
        try:
            value = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if patch:
                record = next((t for t in tasks if self.path == f"/api/tasks/{t['id']}"), None)
                if record is None:
                    self.reply(404, {"error": "Missing"})
                    return
                if type(value.get("done")) is not bool:
                    raise ValueError("Invalid done")
                record["done"] = value["done"]
            else:
                if self.path != "/api/tasks":
                    self.reply(404, {"error": "Missing"})
                    return
                if not isinstance(value.get("title"), str) or not value["title"].strip():
                    raise ValueError("Invalid title")
                record = {"id": uuid.uuid4().hex, "title": value["title"], "done": False}
                tasks.append(record)
            args.data.write_text(json.dumps(tasks), encoding="utf-8")
            self.reply(200 if patch else 201, record)
        except (ValueError, KeyError, TypeError):
            self.reply(400, {"error": "Invalid input"})

    def do_POST(self):
        self.change()

    def do_PATCH(self):
        self.change(True)


HTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
