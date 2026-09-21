# Build a persistent task board

Implement `python app.py --port PORT --data PATH` using Python 3.12 standard
library, listening on 127.0.0.1. Serve an HTML task board at GET / with a visible
task title input, add action, and completion controls. It must call the real
API and restore stored tasks after reload. Add usage and tests.

API contract:
- GET /api/tasks returns a JSON list of {id, title, done}.
- POST /api/tasks accepts {"title": "..."}, returns the created task with
  HTTP 201. IDs are unique strings; initial done is false.
- PATCH /api/tasks/ID accepts {"done": true|false}, returns the updated task.
- Unknown task PATCH returns 404. Blank titles, malformed JSON, and nonboolean
  done return 400 and do not mutate data. Other endpoints return 404.
- Titles preserve Unicode; data survives a full process restart using PATH.

Functional acceptance checks HTTP actions, validation, basic HTML delivery and
restart persistence. Browser interaction, accessibility and visual quality need
an additional separate review; this functional corpus does not measure them.
