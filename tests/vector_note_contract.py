"""Dependency-free contract test of the actual note view and shared guards.

Execute with python tests/vector_note_contract.py; the HA service registry and
HTTP transport are mocked. The normal integration suite requires HA.
"""
import ast
import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

source = Path(__file__).resolve().parents[1] / "custom_components/smart_glasses/views.py"
tree = ast.parse(source.read_text())
names = {"_VECTOR_BACKLOG", "_VECTOR_NOTE_MAX_ITEMS", "_VECTOR_NOTE_ID",
         "_csrf_guard", "_read_body_capped", "_sliding_window_allow",
         "_require_glasses_pairing", "GlanceVectorNoteView"}
selected = []
for node in tree.body:
    name = getattr(node, "name", "")
    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
        name = node.targets[0].id
    if name in names:
        selected.append(node)


class View:
    def json_message(self, message, status_code):
        return status_code, {"message": message}

    def json(self, value):
        return 200, value


class Request:
    def __init__(self, hass, body, authorized=True, origin="same-origin"):
        self.app = {"hass": hass}
        self.headers = {"Sec-Fetch-Site": origin, "Authorization": "Bearer test" if authorized else ""}
        data = json.dumps(body).encode()
        self.content_length = len(data)

        async def read(n):
            return data[:n]
        self.content = SimpleNamespace(read=read)


class Services:
    def __init__(self):
        self.calls = []
        self.items = []
        self.fail = False

    async def async_call(self, domain, service, data, *, target, blocking, return_response=False):
        assert domain == "todo" and target == {"entity_id": "todo.vector_engineering_backlog"}
        assert blocking
        self.calls.append(service)
        if self.fail:
            raise RuntimeError("mock service unavailable")
        if service == "get_items":
            assert return_response and data == {"status": ["needs_action", "completed"]}
            return {target["entity_id"]: {"items": list(self.items)}}
        assert service == "add_item"
        assert set(data) == {"item", "description"}
        self.items.append({"summary": data["item"], "description": data["description"]})
        await asyncio.sleep(0)


env = {**globals(), "HomeAssistantView": View, "HomeAssistant": Any,
       "web": SimpleNamespace(Request=Request, Response=Any),
       "API_PREFIX": "/api/smart_glasses", "DOMAIN": "smart_glasses",
       "MAX_BODY_BYTES": 4096, "_RATE_LIMIT_WINDOW_SEC": 60,
       "_glasses_pairing": lambda request, hass: {"token_hash": "mock"} if request.headers["Authorization"] and hass.authorized else None}
exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), "exec"), env)


async def main():
    services = Services()
    hass = SimpleNamespace(data={"smart_glasses": {}}, authorized=True, services=services,
                           states=SimpleNamespace(get=lambda _: SimpleNamespace(state="0")))
    view = env["GlanceVectorNoteView"]()
    body = {"id": "a" * 32, "note": "Synthetic observation"}
    async def send(val=body, **kwargs):
        return await view.post(Request(hass, val, **kwargs))
    assert (await send(authorized=False))[0] == 401
    assert (await send(origin="cross-site"))[0] == 403
    assert (await send({**body, "entity_id": "todo.shopping_list"}))[0] == 400
    assert (await send({**body, "note": "x" * 241}))[0] == 400
    assert (await send({**body, "note": "bad\x00note"}))[0] == 400
    assert (await send({**body, "id": "invalid"}))[0] == 400
    assert (await send({**body, "note": "x" * 3000}))[0] == 413
    assert not services.calls
    result = await asyncio.gather(send(), send())
    assert all(code == 200 and val["saved"] for code, val in result)
    assert sorted(val["duplicate"] for _, val in result) == [False, True]
    assert services.calls.count("add_item") == 1
    assert (await send({**body, "note": "different"}))[0] == 409
    assert len(services.items) == 1
    hass.states.get = lambda _: None
    assert (await send())[0] == 503
    hass.states.get = lambda _: SimpleNamespace(state="0")
    services.fail = True
    assert (await send())[0] == 503
    services.fail = False
    for _ in range(35):
        code, _ = await send()
    assert code == 429
    # Backlog is bounded, including completed items retained for deduplication.
    hass.data["smart_glasses"]["vector_note_rates"] = {}
    services.items = [{"description": "other", "summary": "synthetic"}] * 200
    assert (await send())[0] == 409
    print("PASS: paired auth, CSRF, input cap, fixed target, idempotency, conflict, unavailable, rate limit, capacity")


if __name__ == "__main__":
    asyncio.run(main())
