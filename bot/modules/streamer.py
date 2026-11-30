from __future__ import annotations
import os
from typing import Any, TYPE_CHECKING, List, Optional, Tuple
from urllib.parse import urlparse

from bot import errors
from bot.player.enums import TrackType
from bot.player.track import Track
from bot.modules.stream_resolvers import StreamResolverRegistry

if TYPE_CHECKING:
    from bot import Bot


class Streamer:
    def __init__(self, bot: Bot):
        self.allowed_schemes: List[str] = ["http", "https", "rtmp", "rtsp"]
        self.config = bot.config
        self.service_manager = bot.service_manager
        self.stream_resolvers = StreamResolverRegistry()

    # Hosts that belong to one service before the default one is considered.
    _HOST_OWNERS = {"music.youtube.com": "ytm"}

    def _services_for_host(self, hostname: Optional[str]) -> Tuple[List[Any], List[Any]]:
        """The enabled services that handle ``hostname``, in the order to try them, and the
        disabled ones that would have (a disabled service is never tried).

        Order: the service that owns the host (music.youtube.com is YouTube Music's), then the
        service that is the default now, then the others in the order they are configured.
        """
        matching = [
            service
            for service in self.service_manager.services.values()
            if hostname in service.hostnames
        ]
        enabled = [service for service in matching if service.is_enabled]
        disabled = [service for service in matching if not service.is_enabled]
        owner = self._HOST_OWNERS.get(hostname or "")
        default = getattr(self.service_manager, "service", None)

        def rank(service: Any) -> int:
            if owner is not None and service.name == owner:
                return 0
            if service is default:
                return 1
            return 2

        return sorted(enabled, key=rank), disabled  # sorted is stable: configured order inside a rank

    def get(self, url: str, is_admin: bool) -> List[Track]:
        parsed_url = urlparse(url)
        if parsed_url.scheme in self.allowed_schemes:
            track = Track(url=url, type=TrackType.Direct)
            fetched_data = [track]
            candidates, disabled = self._services_for_host(parsed_url.hostname)
            service_matched = False
            for service in candidates:
                service_matched = True
                try:
                    fetched_data = service.get(url)
                    break
                except errors.ServiceError:
                    continue
                except Exception:
                    return [track]

            if not candidates and disabled:
                # The link belongs to services that are all switched off: say so, instead of
                # handing a YouTube page to ffmpeg as if it were an audio file.
                detail = next((s.error_message for s in disabled if s.error_message), "")
                raise errors.ServiceError(
                    f"The service for {parsed_url.hostname} is disabled" + (f": {detail}" if detail else "")
                )

            if service_matched:
                if (
                    len(fetched_data) == 1
                    and fetched_data[0].url.startswith(str(track.url))
                ):
                    return [track]
                return fetched_data

            resolution = self.stream_resolvers.resolve(url)
            if resolution:
                return [
                    Track(
                        url=resolution.url,
                        name=resolution.name,
                        format=resolution.format,
                        extra_info={"http_headers": resolution.http_headers or {}},
                        type=TrackType.Direct,
                    )
                ]
            return [track]
        elif is_admin:
            if os.path.isfile(url):
                track = Track(
                    url=url,
                    name=os.path.split(url)[-1],
                    format=os.path.splitext(url)[1],
                    type=TrackType.Local,
                )
                return [
                    track,
                ]
            elif os.path.isdir(url):
                tracks: List[Track] = []
                for path, _, files in os.walk(url):
                    for file in sorted(files):
                        url = os.path.join(path, file)
                        name = os.path.split(url)[-1]
                        format = os.path.splitext(url)[1]
                        track = Track(
                            url=url, name=name, format=format, type=TrackType.Local
                        )
                        tracks.append(track)
                return tracks
            else:
                raise errors.PathNotFoundError(f"The path cannot be found: {url}")
        else:
            raise errors.IncorrectProtocolError(
                "Only http, https, rtmp and rtsp links can be played"
            )
