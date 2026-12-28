"""Isolated production catalog route: fake HA services, registry and requests."""
import ast
from enum import IntFlag
import asyncio
import json
import re
import secrets
import time
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

src=Path(__file__).resolve().parents[1]/"custom_components/smart_glasses/views.py"
wanted={"_GLASS_MUSIC_ROOMS","_GLASS_MUSIC_INDIVIDUALS","_glass_music_available",
        "_glass_music_supports","_glass_music_members","_glass_catalog_entry",
        "_glass_catalog_target","_glass_catalog_item","GlanceMusicCatalogView"}
nodes=[]
for n in ast.parse(src.read_text()).body:
    name=getattr(n,"name","")
    if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name):
        name=n.targets[0].id
    if name in wanted or name.startswith("_GLASS_CATALOG_"):nodes.append(n)

class View:
    def json(self,v):return (200,v)
    def json_message(self,msg,status_code):return (status_code,{"message":msg})

class Request:
    def __init__(self,hass,body,pair="a",same=True):
        self.app={"hass":hass};self.pair=pair;self.same=same;self.body=json.dumps(body).encode()
async def read(req,max_bytes):return req.body if len(req.body)<=max_bytes else None
def gate(view,req,hass):
    return ({"token_hash":req.pair},None) if req.pair else (None,view.json_message("invalid token",401))
env={**globals(),"HomeAssistant":Any,"HomeAssistantView":View,"web":NS(Request=Request,Response=Any),
     "API_PREFIX":"/api/smart_glasses","DOMAIN":"smart_glasses","_require_glasses_pairing":gate,
     "_csrf_guard":lambda r:r.same,"_read_body_capped":read,"_sliding_window_allow":lambda *args:True,
     "er":NS(async_get=lambda h:h.registry)}
exec(compile(ast.Module(body=nodes,type_ignores=[]),str(src),"exec"),env)
rooms=env["_GLASS_MUSIC_ROOMS"]
calls=[]
class Services:
    async def async_call(self,domain,service,data,**kwargs):
        calls.append((domain,service,data,kwargs))
        if service=="search":
            kind=data["media_type"][0]
            return {kind+"s":[{"media_type":kind,"uri":"library://"+kind+"/1","name":"Synthetic result","artists":[{"name":"Synthetic artist"}]},
                               {"media_type":kind,"uri":"https://invalid.invalid/song","name":"Bad URI"},
                               {"media_type":[],"uri":"library://track/2","name":"Invalid type"}]}
        if service=="get_library":return {"items":[{"media_type":"playlist","uri":"library://playlist/1","name":"Synthetic playlist"}]}
        assert service=="play_media"
        assert kwargs["target"]["entity_id"] in (rooms["kitchen"],rooms["living"])
        assert data["media_id"].startswith("library://")

class MediaPlayerEntityFeature(IntFlag):
    PLAY_MEDIA=512

def state(key,status,members=None,leader=None):
    return NS(entity_id=rooms[key],state=status,attributes={"supported_features":MediaPlayerEntityFeature.PLAY_MEDIA,"group_members":members or [],"group_leader":leader})
states={rooms["kitchen"]:state("kitchen","playing"),rooms["living"]:state("living","playing")}
reg={eid:NS(platform="music_assistant",config_entry_id="ma-entry",disabled_by=None) for eid in states}
hass=NS(data={"smart_glasses":{}},states=NS(get=states.get),registry=NS(async_get=reg.get),
    config_entries=NS(async_entries=lambda _: [NS(entry_id="ma-entry",state="loaded")]),services=Services())

async def main():
    view=env["GlanceMusicCatalogView"]()
    async def send(body,**kw):return await view.post(Request(hass,body,**kw))
    base={"op":"search","room":"kitchen","kind":"track","q":"synthetic"}
    assert (await send(base,pair=None))[0]==401
    assert (await send(base,same=False))[0]==403
    assert (await send({**base,"q":"x"}))[0]==400
    assert (await send({**base,"target":"media_player.living_room"}))[0]==400
    assert not calls
    code,response=await send(base)
    assert code==200 and len(response["items"])==1 and response["playable"]
    item=response["items"][0]
    assert "uri" not in item and item["name"]=="Synthetic result"
    assert [call[1] for call in calls]==["search"]
    select={"op":"select","room":"kitchen","ticket":item["ticket"],"enqueue":"play"}
    assert (await send({**select,"uri":"library://track/other"}))[0]==400
    assert (await send({**select,"room":"living"}))[0]==409
    assert (await send(select,pair="b"))[0]==409
    assert (await send(select))[0]==200
    assert calls[-1][1]=="play_media" and calls[-1][2]["media_id"]=="library://track/1"
    assert (await send(select))[0]==409
    # A search while offline stays browse-only. Rebind the same exact item
    # when the player returns, without starting playback or extending expiry.
    states[rooms["kitchen"]]=state("kitchen","unavailable")
    _,offline=await send(base)
    assert not offline["playable"]
    old=offline["items"][0]["ticket"]
    refresh={"op":"refresh","room":"kitchen","ticket":old}
    assert (await send(refresh,pair="b"))[0]==409
    assert (await send({**refresh,"room":"living"}))[0]==409
    assert not (await send(refresh))[1]["playable"]
    states[rooms["kitchen"]]=state("kitchen","idle")
    previous=len(calls)
    code,rebound=await send(refresh)
    assert code==200 and rebound["playable"] and not rebound["queue"]
    assert len(calls)==previous
    assert (await send(refresh))[0]==409
    assert (await send({**select,"ticket":rebound["ticket"]}))[0]==200
    states[rooms["kitchen"]]=state("kitchen","playing")
    # A change in group state invalidates an older selection.
    _,response=await send(base);newticket=response["items"][0]["ticket"]
    group=[rooms["living"],rooms["kitchen"]]
    states[rooms["kitchen"]]=state("kitchen","playing",group,rooms["living"])
    states[rooms["living"]]=state("living","playing",group,rooms["living"])
    assert (await send({**select,"ticket":newticket}))[0]==409
    _,response=await send(base)
    assert (await send({**select,"ticket":response["items"][0]["ticket"],"enqueue":"add"}))[0]==200
    assert calls[-1][3]["target"]=={"entity_id":rooms["living"]}
    states[rooms["living"]]=state("living","idle",group,rooms["living"])
    _,response=await send(base)
    assert (await send({**select,"ticket":response["items"][0]["ticket"],"enqueue":"add"}))[0]==409
    code,response=await send({"op":"library","room":"spotify","kind":"playlist","offset":0})
    assert code==200 and not response["playable"] and len(response["items"])==1
    assert (await send({"op":"select","room":"spotify","ticket":response["items"][0]["ticket"],"enqueue":"play"}))[0]==409
    print("PASS: scoped catalog lookup, filtered metadata, no raw URI, pairing/room binding, single-use selection, group change rejection, idle queue guard and browse-only Spotify")
asyncio.run(main())
