"""Static Meta launcher identity contract, no Home Assistant required."""
import ast
import asyncio
import json
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

root = Path(__file__).resolve().parents[1]
component = root / "custom_components/smart_glasses"
frontend = component / "frontend"
views = ast.parse((component / "views.py").read_text())
classes = {"MetaWearablesManifestView", "MetaWearablesIconView", "StitchellPngIconView"}
registered = next(
    node for node in views.body
    if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "ALL_VIEWS"
)
assert classes.issubset({node.id for node in registered.value.elts})

def response(path, headers):
    assert path.parent == frontend and path.is_file()
    return SimpleNamespace(path=path, headers=headers, body=path.read_bytes())

env = {
    "HomeAssistantView": object,
    "web": SimpleNamespace(Request=object, StreamResponse=object, FileResponse=response),
    "DOMAIN": "smart_glasses",
    "GLASSES_APP_URL": "/smart-glasses-app",
    "FRONTEND_DIR": frontend,
}
exec(compile(ast.Module(body=[n for n in views.body if getattr(n, "name", None) in classes], type_ignores=[]), str(component / "views.py"), "exec"), env)

async def main():
    manifest_view, icon_view, fallback_view = (
        env[name]() for name in ("MetaWearablesManifestView", "MetaWearablesIconView", "StitchellPngIconView")
    )
    for view in (manifest_view, icon_view, fallback_view):
        assert view.requires_auth is False
        assert "{" not in view.url  # Fixed safe static paths only.
        assert not hasattr(view, "post")
    assert manifest_view.url == "/.well-known/meta-wearables-manifest.json"
    assert manifest_view.extra_urls == ["/smart-glasses-app/.well-known/meta-wearables-manifest.json"]
    manifest_response = await manifest_view.get(None)
    assert manifest_response.headers["content-type"] == "application/json"
    assert "no-store" in manifest_response.headers["cache-control"]
    manifest = json.loads(manifest_response.body)
    assert set(manifest) == {"version", "name", "description", "appearance"}
    assert manifest["version"] == 1 and manifest["name"] == "Stitchell Glass"
    assert manifest["appearance"] == {
        "theme_color": "#E5BC56",
        "icon": {"src": icon_view.url},
    }
    icon = await icon_view.get(None)
    assert icon.headers["content-type"] == "image/svg+xml"
    svg = ET.fromstring(icon.body)
    assert svg.attrib["viewBox"] == "0 0 192 192"
    assert all(el.tag.split("}")[-1] in {"svg", "title", "path"} for el in svg.iter())
    assert [el.get("fill") for el in svg.iter() if el.tag.endswith("path")] == ["#FFFFFF"]
    assert b"script" not in icon.body and b"href" not in icon.body
    fallback = await fallback_view.get(None)
    assert fallback.headers["content-type"] == "image/png"
    assert fallback.body[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", fallback.body[16:24]) == (192, 192)
    html = (frontend / "glasses.html").read_text()
    assert f'href="{fallback_view.url}"' in html
    print("Meta launcher manifest, public static routes, transparent glyph and PNG fallback: PASS")

asyncio.run(main())
