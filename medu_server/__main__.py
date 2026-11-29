import argparse
import asyncio
import copy
import json
import logging
import shutil
from pathlib import Path

import httpx
import uvicorn

from .config import Settings


async def doctor(settings, live):
    report = {
        "indexing_configured": settings.indexing_configured,
        "audiomuse_configured": bool(settings.audiomuse_url),
        "ffmpeg_available": bool(shutil.which(settings.ffmpeg_path)),
        "mapped_roots_exist": {
            target: Path(target).is_dir()
            for target in settings.music_path_map.values()
        },
        "live_checks": "not requested",
    }
    if live:
        report["live_checks"] = {}
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            for name, url, headers in [
                ("jellyfin", settings.jellyfin_url + "/System/Info/Public", {}),
                ("audiomuse", settings.audiomuse_url + "/api/models",
                 {"Authorization": f"Bearer {settings.audiomuse_token}"}),
            ]:
                if name == "audiomuse" and not settings.audiomuse_url:
                    continue
                try:
                    response = await client.get(url, headers=headers)
                    report["live_checks"][name] = {"http_status": response.status_code,
                                                   "reachable": response.is_success}
                except httpx.HTTPError:
                    report["live_checks"][name] = {"reachable": False}
    print(json.dumps(report, indent=2))
    if live and any(not value["reachable"] for value in report["live_checks"].values()):
        return 1
    return 0


def log_config():
    """uvicorn's logging, with timestamps, plus the server's own loggers (Party events from
    `medu_server.party`, warnings from the rest) on the same stream."""
    config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    for formatter in config["formatters"].values():
        formatter["fmt"] = "%(asctime)s " + formatter["fmt"]
    config["formatters"]["medu"] = {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}
    config["handlers"]["medu"] = {"formatter": "medu", "class": "logging.StreamHandler",
                                  "stream": "ext://sys.stderr"}
    config["loggers"]["medu_server"] = {"handlers": ["medu"], "level": "INFO", "propagate": False}
    return config


def main():
    parser = argparse.ArgumentParser(description="MEDU Server: Jellyfin gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Start the gateway and dashboard")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", default=8097, type=int)
    check = sub.add_parser("doctor", help="Check configuration without printing secrets")
    check.add_argument("--live", action="store_true", help="Also probe Jellyfin and AudioMuse")
    args = parser.parse_args()
    if args.command == "doctor":
        raise SystemExit(asyncio.run(doctor(Settings.from_env(), args.live)))
    uvicorn.run("medu_server.app:create_app", factory=True, host=args.host, port=args.port,
                access_log=False, timeout_graceful_shutdown=180, log_config=log_config())


if __name__ == "__main__":
    main()
