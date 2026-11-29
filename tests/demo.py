"""Isolated UI fixture: python -m uvicorn tests.demo:create_demo --factory --port 18097.

No real Jellyfin or AudioMuse requests. This module is not packaged in the app.
Any username/password signs in to a fake account. Never use as a deployment entrypoint.
"""

import json
import tempfile
from pathlib import Path

import httpx

from medu_server.app import create_app
from medu_server.config import Settings
from tests.test_intelligence import World


def create_demo():
    world = World()
    world.tracks["seed"].update(Name="Evening Sketches", Artists=["The Quiet Hours"])
    world.tracks["one"].update(Name="A Window Left Open", Artists=["Alba Quartet"])
    world.tracks["two"].update(Name="Soft Focus", Artists=["Northward"])
    world.tracks["three"].update(Name="Between the Pines", Artists=["Mira Lane"])

    async def handle(request):
        if request.url.path == "/Users/AuthenticateByName":
            return httpx.Response(200, headers={"Content-Type": "application/json"},
                                  stream=httpx.ByteStream(json.dumps({
                                      "AccessToken": "admin-token", "User": {"Id": "admin"}
                                  }).encode()))
        if request.url.path == "/Users/admin/Views":
            return httpx.Response(200, headers={"Content-Type": "application/json"},
                                  stream=httpx.ByteStream(json.dumps({"Items": [{
                                      "Id": "music", "Name": "Music", "CollectionType": "music"
                                  }]}).encode()))
        if request.url.path == "/Sessions/Logout":
            return httpx.Response(204, stream=httpx.ByteStream(b""))
        response = await world.handle(request)
        # A streaming proxy needs unconsumed transport responses.
        if response.is_stream_consumed:
            return httpx.Response(response.status_code, headers=response.headers,
                                  stream=httpx.ByteStream(response.content))
        return response

    # Runtime-generated isolated state is kept outside the real catalogue.
    directory = tempfile.TemporaryDirectory(prefix="medu-ui-")
    settings = Settings("http://jellyfin.test", database_path=Path(directory.name) / "db",
                        audiomuse_url="http://muse.test", audiomuse_token="backend-only-secret",
                        audiomuse_server="home-jellyfin")
    app = create_app(settings, transport=httpx.MockTransport(handle))
    app.state.demo_directory = directory
    return app
