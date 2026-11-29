import re
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request

ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def valid_id(value: str):
    if not ITEM_ID.fullmatch(value):
        raise HTTPException(422, "Invalid item ID")
    return value


def key(value):
    """Jellyfin GUIDs can arrive with or without separators."""
    return str(value).replace("-", "").lower()


@dataclass
class Identity:
    user_id: str
    headers: dict
    admin: bool = False


class Jellyfin:
    def __init__(self, settings, client, library_members=None):
        self.settings, self.client = settings, client
        # (library_id, ids) -> the ids in that library, or None if unknown. Jellyfin ignores
        # ParentId when Ids is given, so lookups by id are filtered with the catalogue.
        self.library_members = library_members

    async def request(self, method, path, identity, **kwargs):
        try:
            response = await self.client.request(
                method, self.settings.jellyfin_url + path,
                headers=identity.headers, timeout=30, **kwargs,
            )
            if response.status_code in {401, 403, 404}:
                raise HTTPException(response.status_code, "Jellyfin denied this request")
            response.raise_for_status()
            return response.json() if response.content else {}
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "Jellyfin request failed") from None

    async def identity(self, request: Request, *, admin=False):
        headers = {
            name: value for name, value in request.headers.items()
            if name.lower() in {"authorization", "x-emby-authorization", "x-emby-token"}
        }
        # Query tokens keep their style: current Jellyfin servers may reject the legacy
        # forms (X-Emby-Token, api_key), and the gateway must not upgrade them around
        # that server policy. ApiKey is the current query form.
        names = {k.lower() for k in headers}
        modern = request.query_params.get("ApiKey")
        legacy = request.query_params.get("api_key")
        if modern and "authorization" not in names and ITEM_ID.fullmatch(modern):
            headers["Authorization"] = f'MediaBrowser Token="{modern}"'
        elif legacy and "x-emby-token" not in names:
            headers["X-Emby-Token"] = legacy
        if not headers:
            raise HTTPException(401, "Jellyfin authentication required")
        user = await self.request("GET", "/Users/Me", Identity("", headers))
        # Older mocks/accounts without an ID can still be rejected cleanly by admin policy.
        identity = Identity(user.get("Id", ""), headers,
                            bool(user.get("Policy", {}).get("IsAdministrator")))
        if admin and not identity.admin:
            raise HTTPException(403, "Jellyfin administrator required")
        if not identity.user_id and not admin:
            raise HTTPException(401, "Jellyfin user identity is missing")
        return identity

    async def item(self, identity, item_id):
        return await self.request(
            "GET", f"/Users/{quote(identity.user_id, safe='')}/Items/{valid_id(item_id)}", identity
        )

    async def items(self, identity, **params):
        return await self.request(
            "GET", f"/Users/{quote(identity.user_id, safe='')}/Items", identity,
            params={"Recursive": "true", "IncludeItemTypes": "Audio", **params},
        )

    async def hydrate(self, identity, ids, library_id=None):
        """Fetch fresh user-visible DTOs; never return provider/catalogue metadata."""
        ids = list(dict.fromkeys(i for i in ids if ITEM_ID.fullmatch(str(i))))[:1000]
        visible = {}
        for start in range(0, len(ids), 50):
            batch = ids[start:start + 50]
            params = {"Ids": ",".join(batch), "Limit": len(batch),
                      "Fields": "Genres,ProviderIds", "EnableUserData": "true"}
            if library_id:
                params["ParentId"] = valid_id(library_id)
            page = await self.items(identity, **params)
            for item in page.get("Items", []):
                if key(item.get("Id", "")) in {key(i) for i in batch}:
                    # Paths and source URLs do not belong in our recommendation API.
                    visible[key(item["Id"])] = {
                        k: v for k, v in item.items()
                        if k not in {"Path", "MediaSources"}
                    }
        if library_id and self.library_members:
            inside = self.library_members(library_id, list(visible))
            if inside is not None:
                visible = {k: v for k, v in visible.items() if k in inside}
        return [visible[key(i)] for i in ids if key(i) in visible]

    async def native_mix(self, identity, item_id, limit=100):
        data = await self.request(
            "GET", f"/Items/{valid_id(item_id)}/InstantMix", identity,
            params={"UserId": identity.user_id, "Limit": limit, "Fields": "Genres,ProviderIds"},
        )
        return data.get("Items", [])
