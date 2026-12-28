"""Dependency-free test of the actual fixed music roster and action planner."""
import ast
from enum import IntFlag
from pathlib import Path
from types import SimpleNamespace
from typing import Any

src = Path(__file__).resolve().parents[1] / "custom_components/smart_glasses/views.py"
names = {"_GLASS_MUSIC_ROOMS", "_GLASS_MUSIC_INDIVIDUALS", "_GLASS_MUSIC_TRANSPORT",
         "_GLASS_MUSIC_VOLUME", "_GLASS_MUSIC_IDLE", "_GLASS_MUSIC_LINK_SOURCE", "_glass_music_available",
         "_glass_music_supports", "_glass_music_members", "_glass_music_plan"}
nodes=[]
for node in ast.parse(src.read_text()).body:
    name=getattr(node,"name","")
    if isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name):
        name=node.targets[0].id
    if name in names:nodes.append(node)
env={"HomeAssistant":Any,"Any":Any}
exec(compile(ast.Module(body=nodes,type_ignores=[]),str(src),"exec"),env)
rooms=env["_GLASS_MUSIC_ROOMS"]
plan=env["_glass_music_plan"]
state_map={}
hass=SimpleNamespace(states=SimpleNamespace(get=state_map.get))
class MediaPlayerEntityFeature(IntFlag):
    PAUSE=1
    VOLUME_SET=4
    PREVIOUS_TRACK=16
    NEXT_TRACK=32
    PLAY_MEDIA=512
    PLAY=16384
    GROUPING=524288

features=(MediaPlayerEntityFeature.PAUSE|MediaPlayerEntityFeature.VOLUME_SET
          |MediaPlayerEntityFeature.PREVIOUS_TRACK|MediaPlayerEntityFeature.NEXT_TRACK
          |MediaPlayerEntityFeature.PLAY_MEDIA|MediaPlayerEntityFeature.PLAY
          |MediaPlayerEntityFeature.GROUPING)
# Test actual HA-style IntFlag values and ordinary JSON integer values.
assert env["_glass_music_supports"](SimpleNamespace(attributes={"supported_features":features}), 4)
assert env["_glass_music_supports"](SimpleNamespace(attributes={"supported_features":int(features)}), 4)
for invalid in (True, False, None, "524288", 4.0):
    assert not env["_glass_music_supports"](SimpleNamespace(attributes={"supported_features":invalid}), 4)
def state(key,status,group=None,leader=None,level=.30,feat=features,source="Music Assistant Queue"):
    eid=rooms[key]
    state_map[eid]=SimpleNamespace(entity_id=eid,state=status,attributes={"supported_features":feat,
        "group_members":group or [],"group_leader":leader,"volume_level":level,"source":source})
def blocked(*args):
    try:plan(hass,*args)
    except ValueError:return
    raise AssertionError(args)
state("living","playing")
state("kitchen","idle")
state("bedroom","unavailable")
state("karson","playing")
assert plan(hass,"living","pause")==("media_pause",rooms["living"],{})
assert plan(hass,"living","link","kitchen")==("join",rooms["living"],{"group_members":[rooms["kitchen"]]})
blocked("living","link","karson")
state("living","idle")
assert plan(hass,"living","play")==("media_play",rooms["living"],{})
assert plan(hass,"living","link","kitchen")==("join",rooms["living"],{"group_members":[rooms["kitchen"]]})
state("living","paused")
assert plan(hass,"living","link","kitchen")[0]=="join"
state("living","buffering")
blocked("living","link","kitchen")
state("living","playing")
state("kitchen","idle",feat=features & ~524288)
blocked("living","link","kitchen")
state("kitchen","idle")
blocked("living","link","bedroom")
blocked("living","link","spotify")
blocked("living","link","lock.front_door")
blocked("living","volume_set")
blocked("bedroom","play")
group=[rooms["living"],rooms["kitchen"]]
state("living","playing",group,rooms["living"])
state("kitchen","playing",group,rooms["living"])
assert plan(hass,"kitchen","pause")==("media_pause",rooms["living"],{})
assert plan(hass,"kitchen","volume-up")==("volume_set",rooms["kitchen"],{"volume_level":.35})
assert plan(hass,"living","disconnect","kitchen")==("unjoin",rooms["kitchen"],{})
blocked("kitchen","disconnect","living")
state("kitchen","playing",[],None)
blocked("living","pause")
state("living","playing",[rooms["living"],"media_player.unapproved"])
blocked("living","next")
state("spotify","playing",source="Music Assistant Playback")
blocked("spotify","pause")
state("spotify","playing",source="Phone")
assert plan(hass,"spotify","next")==("media_next_track",rooms["spotify"],{})
state("kitchen","idle",level=.99)
assert plan(hass,"kitchen","volume-up")[2]=={"volume_level":1}
state("kitchen","idle",level=.01)
assert plan(hass,"kitchen","volume-down")[2]=={"volume_level":0}
state("kitchen","idle",feat=0)
blocked("kitchen","volume-up")
print("PASS: fixed room roster, transport leader, per-room volume bounds, pre-playback and active link, offline/busy rejection, unverified groups and unrelated targets blocked")
