"""The quick Jellyfin song-count check that lets new downloads sync within minutes."""
import httpx
import pytest

from medu_server.catalogue import Catalogue
from medu_server.config import Settings


def jellyfin(total, calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/Users/AuthenticateByName":
            return httpx.Response(200, json={"AccessToken": "t", "User": {"Id": "u"}})
        if request.url.path == "/Users/u/Items":
            assert request.url.params["Limit"] == "0"
            return httpx.Response(200, json={"Items": [], "TotalRecordCount": total})
        return httpx.Response(204)
    return httpx.MockTransport(handler)


@pytest.mark.anyio
async def test_upstream_count_reports_jellyfin_total_and_logs_out(tmp_path):
    calls = []
    settings = Settings("http://jf.test", database_path=tmp_path / "db",
                        jellyfin_username="svc", jellyfin_password="pw")
    async with httpx.AsyncClient(transport=jellyfin(11029, calls)) as client:
        catalogue = Catalogue(settings, client)
        assert await catalogue.upstream_count() == 11029
        assert catalogue.status()["upstream"]["tracks"] == 11029
    assert calls[-1] == "/Sessions/Logout"


@pytest.mark.anyio
async def test_upstream_count_is_none_when_jellyfin_fails(tmp_path):
    settings = Settings("http://jf.test", database_path=tmp_path / "db",
                        jellyfin_username="svc", jellyfin_password="pw")
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    async with httpx.AsyncClient(transport=transport) as client:
        catalogue = Catalogue(settings, client)
        assert await catalogue.upstream_count() is None
        assert catalogue.status()["upstream"] is None
