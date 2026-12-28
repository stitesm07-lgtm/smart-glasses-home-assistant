"""Dependency-free checks of fixed TV app launch; no real TV is touched."""
import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

src = Path(__file__).resolve().parents[1] / "custom_components/smart_glasses/views.py"
wanted = {"_GLASS_MUSIC_ROOMS", "_GLASS_MUSIC_TVS", "_GLASS_MUSIC_TV_SOURCE",
          "_glass_music_available", "_glass_prepare_music_tv"}
nodes = []
for n in ast.parse(src.read_text()).body:
    name = getattr(n, "name", "")
    if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
        name = n.targets[0].id
    if name in wanted:
        nodes.append(n)
async def sleep(_): pass
env = {"HomeAssistant": Any, "Any": Any, "re": re, "asyncio": NS(sleep=sleep),
       "er": NS(async_get=lambda h: h.registry), "dr": NS(async_get=lambda h: h.devices)}
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(src), "exec"), env)
prepare = env["_glass_prepare_music_tv"]
tv = env["_GLASS_MUSIC_TVS"]["living"]
player = env["_GLASS_MUSIC_ROOMS"]["living"]
states = {}
calls = []
def tv_state(status, source="Live TV"):
    states[tv] = NS(state=status, attributes={"source": source, "source_list": ["Live TV", "Stitchell Music"]})
def player_state(status):
    states[player] = NS(state=status, attributes={})
class Services:
    def has_service(self, domain, service):
        return (domain, service) == ("wake_on_lan", "send_magic_packet")
    async def async_call(self, domain, service, data, **kw):
        calls.append((domain, service, data, kw))
        if domain == "wake_on_lan":
            assert service == "send_magic_packet"
            assert data == {"mac": "02:00:00:00:00:01"}
            tv_state("on")
        else:
            assert (domain, service, data) == ("media_player", "select_source", {"source": "Stitchell Music"})
            assert kw["target"] == {"entity_id": tv}
            tv_state("on", "Stitchell Music")
            player_state("idle")
hass = NS(states=NS(get=states.get), services=Services(),
          registry=NS(async_get=lambda e: NS(platform="webostv", device_id="tv1") if e==tv else None),
          devices=NS(async_get=lambda d: NS(connections={("mac","020000000001"),("mac","bad"),("other","abcdefabcdef")}) if d=="tv1" else None))
async def fail(room,wake):
    try:
        await prepare(hass,room,wake)
    except ValueError:
        return
    raise AssertionError("Expected rejection")
async def main():
    tv_state("off"); player_state("unavailable")
    await fail("living",False); await fail("kitchen",True)
    assert not calls
    tv_state("on")
    await prepare(hass,"living",False)
    assert len(calls)==1
    await prepare(hass,"living",False)
    assert len(calls)==1,"Already-open TV must not be switched"
    tv_state("unavailable"); player_state("unavailable")
    await prepare(hass,"living",True)
    assert [c[1] for c in calls]==["select_source","send_magic_packet","select_source"]
    await fail("bedroom",True)
    assert len(calls)==3,"No unregistered TV wake"
    print("PASS: selected TV app launch, explicit wake, registered TV only, no playback or power toggles")
asyncio.run(main())
