from __future__ import annotations
import logging
import time
import threading
import os
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from bot import Bot

from bot.config.models import YtmModel
from bot.player.enums import TrackType
from bot.player.track import Track
from bot.services import Service as _Service
from bot.services import youtube_search
from bot.services.yt import is_channel_live_url
from bot.services.yt_dlp_client import YtDlpClient
from bot import errors


class YtmService(_Service):
    def __init__(self, bot: Bot, config: YtmModel):
        self.bot = bot
        self.config = config
        self.name = "ytm"
        self.hostnames = ["music.youtube.com", "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"]
        self.is_enabled = self.config.enabled
        self.error_message = ""
        self.warning_message = ""
        self.help = ""
        self.hidden = False
        self.yt_config = bot.config.services.yt
        self._client = None

    def initialize(self):
        # Validate cookie file at startup
        cookie_path = None
        if self.yt_config and self.yt_config.cookiefile_path:
            cookie_path = self.yt_config.cookiefile_path
            if os.path.isfile(cookie_path):
                logging.info(f"YTM Service: Cookie file found at {cookie_path}")
            else:
                logging.warning(
                    f"YTM Service: Cookie file NOT FOUND at '{cookie_path}'. "
                    "YouTube may block requests."
                )

        self._client = YtDlpClient(
            self.yt_config.cookiefile_path,
            ffmpeg_path=getattr(getattr(self.bot.config, "player", None), "ffmpeg_path", "") or "",
        )

    def download(self, track: Track, file_path: str, video: bool = False) -> None:
        start_time = time.perf_counter()
        info = track.extra_info or {}
        video_id = info.get("videoId") or info.get("id")
        source_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else track.url
        self._client.download(source_url, file_path, video=video)
        duration = (time.perf_counter() - start_time) * 1000
        logging.info(f"YTM Download finished in {duration:.2f}ms for {track.name}")

    def get(
        self,
        url: str,
        extra_info: Optional[Dict[str, Any]] = None,
        process: bool = False,
    ) -> List[Track]:
        start_time = time.perf_counter()
        if not (url or extra_info):
            raise errors.InvalidArgumentError()

        # The media link is found by yt-dlp (YtDlpClient); YouTube Music only supplies the metadata.
        if process:
            info = dict(extra_info or {})
            video_id = info.get("videoId") or info.get("id")
            resolved = self._client.resolve(url=url if not video_id else "", video_id=video_id or "")
            stream = {**info, **resolved}
            stream_url = resolved.get("url")
            if not stream_url:
                raise errors.ServiceError("yt-dlp returned no stream URL")

            title = resolved.get("title") or info.get("title") or self.bot.translator.translate("Unknown")
            uploader = resolved.get("uploader")
            if uploader:
                title += f" - {uploader}"

            # No autoplay trigger here: the player starts it after the track produces audio, and
            # never for a live broadcast (Player.autoplay_needed).
            duration = (time.perf_counter() - start_time) * 1000
            logging.info(f"YTM Get (Process/yt-dlp) finished in {duration:.2f}ms for {title}")
            return [
                Track(
                    service=self.name,
                    name=title,
                    url=stream_url,
                    type=TrackType.Live if resolved.get("is_live") else TrackType.Default,
                    format="mp3",
                    extra_info=stream,
                    extracted_at=time.perf_counter(),
                )
            ]

        # If process=False, we are adding to queue (The "Radio" logic)
        if extra_info and not url:
             t_title = extra_info.get("title", "")
             t_vid = extra_info.get("videoId") or extra_info.get("id")
             t_url = f"https://www.youtube.com/watch?v={t_vid}" if t_vid else ""
             return [Track(service=self.name, url=t_url, name=t_title, type=TrackType.Dynamic, extra_info=extra_info)]

        lower_url = url.lower() if url else ""
        # The live page of a channel (/@name/live ...) is one broadcast, not a list of uploads.
        if not is_channel_live_url(url) and (
            "list=" in lower_url
            or "/channel/" in lower_url
            or "/@" in lower_url
            or "/c/" in lower_url
            or "/user/" in lower_url
            or "/playlist" in lower_url
            or (url and url.startswith("UC"))
        ):
            playlist = self._client.playlist(url)
            tracks: List[Track] = []
            for entry in playlist.get("entries", []):
                entry["playlist_title"] = playlist.get("title")
                entry["playlist_uploader"] = playlist.get("uploader")
                tracks.append(
                    Track(
                        service=self.name,
                        url=entry.get("webpage_url", ""),
                        name=entry.get("title", ""),
                        extra_info=entry,
                        type=TrackType.Dynamic,
                    )
                )
            duration = (time.perf_counter() - start_time) * 1000
            logging.info(f"YTM Get (Playlist/Channel) finished in {duration:.2f}ms for {url}")
            return tracks

        video_id = None
        if extra_info and "videoId" in extra_info:
             video_id = extra_info["videoId"]
        elif url:
             if "v=" in url:
                  video_id = url.split("v=")[1].split("&")[0]
             elif "youtu.be" in url:
                  video_id = url.split("/")[-1]
        
        track_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else url
        track_name = (extra_info.get("title") if extra_info else "") or ""
        track = Track(
            service=self.name,
            url=track_url,
            name=track_name,
            type=TrackType.Dynamic,
            extra_info=extra_info or ({"videoId": video_id} if video_id else None),
        )
        duration = (time.perf_counter() - start_time) * 1000
        logging.info(f"YTM Get (Fast Dynamic) finished in {duration:.2f}ms for {track_url}")
        return [track]

    # The player asks for a fetch (through its autoplay gate), a fetch for the same video does not
    # run twice at once, and the result is handed to Player.add_autoplay_tracks, which does the
    # duplicate check and the merge atomically. This service never touches the track list.
    _autoplay_lock = threading.Lock()
    _autoplay_inflight: set = set()

    def _fetch_autoplay_sync(self, video_id: str, generation: Optional[int] = None) -> bool:
        """Fetch recommendations for ``video_id`` and hand them to the player (see YtService)."""
        with self._autoplay_lock:
            if video_id in self._autoplay_inflight:
                logging.debug(f"[YTM] Autoplay fetch for {video_id} is already running")
                return False
            self._autoplay_inflight.add(video_id)
        try:
            return self._fetch_autoplay_unlocked(video_id, generation)
        finally:
            with self._autoplay_lock:
                self._autoplay_inflight.discard(video_id)

    def _fetch_autoplay_unlocked(self, video_id: str, generation: Optional[int] = None) -> bool:
         try:
              player = self.bot.player
              if generation is None:
                  generation = player.autoplay_generation()
              logging.info(f"[YTM] Fetching continuous recommendations for {video_id}")
              recommendation_tracks = self._get_recommendation_tracks(video_id, 50)
              if recommendation_tracks:
                   # The player drops duplicates and the whole result if its session has moved on.
                   return player.add_autoplay_tracks(recommendation_tracks, video_id, generation) > 0
              logging.info(f"[YTM] No recommendations found for video_id {video_id}")
         except Exception as e:
              logging.error(f"[YTM] Autoplay fetch failed: {e}")
         return False

    def search(self, query: str, limit: Optional[int] = None) -> List[Track]:
        if limit is None:
            limit = self.config.search_results
        start_time = time.perf_counter()
        results = youtube_search.search_music(query, limit)
        if not results:
             raise errors.NothingFoundError("")
        
        results = results[:limit]
        
        duration = (time.perf_counter() - start_time) * 1000
        logging.info(f"YTM Search (Fast) finished in {duration:.2f}ms for query: {query}")
        return self._create_tracks_from_results(results)

    def _create_tracks_from_results(self, results: List[Dict[str, Any]]) -> List[Track]:
        tracks: List[Track] = []
        for item in results:
             t_title = item.get("title")
             artists = item.get("artists") or []
             t_artist = ", ".join(
                 artist.get("name", "")
                 for artist in artists
                 if isinstance(artist, dict) and artist.get("name")
             ) or item.get("uploader", "")
             
             full_title = f"{t_title} - {t_artist}" if t_artist else t_title
             t_video_id = item.get("videoId")
             t_url = f"https://www.youtube.com/watch?v={t_video_id}"
             tracks.append(
                 Track(
                     service=self.name,
                     url=t_url,
                     name=full_title,
                     type=TrackType.Dynamic,
                     extra_info=item,
                 )
             )
        return tracks

    def _get_recommendation_tracks(self, video_id: str, limit: int) -> List[Track]:
        entries = youtube_search.music_recommendations(video_id, limit)
        return self._create_tracks_from_results(entries)
