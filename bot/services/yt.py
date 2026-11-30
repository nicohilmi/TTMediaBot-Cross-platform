from __future__ import annotations
import http.cookiejar
import logging
import re
import time
import os
import threading
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from bot import Bot

from bot.config.models import YtModel

from bot.player.enums import TrackType
from bot.player.track import Track
from bot.services import Service as _Service
from bot.services.result_filter import looks_like_collection, pick_single_track_index
from bot.services import youtube_search
from bot.services.yt_dlp_client import YtDlpClient, is_auth_error
from bot import errors


# /@handle/live, /channel/UC.../live, /c/name/live, /user/name/live: "the broadcast this channel has
# on air right now" (a TV channel, for example). It is one video, not the channel's list of uploads.
CHANNEL_LIVE_URL = re.compile(
    r"^https?://(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|channel/UC[\w-]{22}|c/[^/?#]+|user/[^/?#]+)/live/?(?:[?#].*)?$",
    re.IGNORECASE,
)


# Keys of a resolved stream that expire or describe one particular media link. They are not kept in
# a track that is only waiting in the queue: the link is asked for again when the track is played.
_STREAM_ONLY_KEYS = ("url", "http_headers", "protocol", "format", "ext", "cache_expires_at_ms")


def _metadata_only(info: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in info.items() if key not in _STREAM_ONLY_KEYS}


def is_channel_live_url(url: str) -> bool:
    return bool(url) and CHANNEL_LIVE_URL.match(url.strip()) is not None


class YtService(_Service):
    def __init__(self, bot: Bot, config: YtModel):
        self.bot = bot
        self.config = config
        self.name = "yt"
        self.hostnames = ["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"]
        self.is_enabled = self.config.enabled
        self.error_message = ""
        self.warning_message = ""
        self.help = ""
        self.hidden = False
        self._cookie_lock = threading.Lock()
        self._max_retries = 2
        self._client = None

    def initialize(self):
        # Validate cookie file at startup
        if self.config.cookiefile_path:
            if os.path.isfile(self.config.cookiefile_path):
                logging.info(f"YT Service: Cookie file found at {self.config.cookiefile_path}")
            else:
                logging.warning(
                    f"YT Service: Cookie file NOT FOUND at '{self.config.cookiefile_path}'. "
                    "YouTube may block requests. Please provide a valid cookies.txt file."
                )
        else:
            logging.warning(
                "YT Service: No cookie file configured (cookiefile_path is empty). "
                "YouTube may block requests requiring authentication."
            )

        self._client = YtDlpClient(
            self.config.cookiefile_path,
            ffmpeg_path=getattr(getattr(self.bot.config, "player", None), "ffmpeg_path", "") or "",
        )

    def download(self, track: Track, file_path: str, video: bool = False) -> None:
        start_time = time.perf_counter()
        info = track.extra_info or {}
        video_id = info.get("videoId") or info.get("id") or info.get("contentId")
        source_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else track.url
        self._client.download(source_url, file_path, video=video)
        duration = (time.perf_counter() - start_time) * 1000
        logging.info(f"YT Download finished in {duration:.2f}ms for {track.name}")

    def get(
        self,
        url: str,
        extra_info: Optional[Dict[str, Any]] = None,
        process: bool = False,
    ) -> List[Track]:
        start_time = time.perf_counter()
        if not (url or extra_info):
            raise errors.InvalidArgumentError()
        
        last_error = None
        for attempt in range(self._max_retries + 1):
            if attempt > 0:
                wait_time = 2 ** attempt
                logging.warning(f"YT Get: Retry {attempt}/{self._max_retries} for '{url}' after {wait_time}s delay")
                time.sleep(wait_time)

            try:
                return self._get_inner(url, extra_info, process, start_time)
            except errors.ServiceError as e:
                last_error = e
                error_msg = str(e)
                if not is_auth_error(error_msg) or attempt >= self._max_retries:
                    raise
                logging.warning(f"YT Get: Auth-related error, will retry: {error_msg[:100]}")
        
        raise last_error or errors.ServiceError("Max retries exceeded")

    def _get_inner(
        self,
        url: str,
        extra_info: Optional[Dict[str, Any]],
        process: bool,
        start_time: float,
    ) -> List[Track]:
        info = dict(extra_info or {})
        video_id = info.get("videoId") or info.get("contentId") or info.get("id")

        if not process:
            if extra_info:
                if video_id and not info.get("webpage_url"):
                    info["webpage_url"] = f"https://www.youtube.com/watch?v={video_id}"
                return [Track(service=self.name, url=info.get("webpage_url", url), extra_info=info, type=TrackType.Dynamic)]

            lower_url = url.lower() if url else ""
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
                logging.info(f"YT Get (Playlist/Channel) finished in {duration:.2f}ms for {url}")
                return tracks

            info = self._client.resolve(url=url)
            video_id = info.get("id") or info.get("videoId")
            title = info.get("title") or self.bot.translator.translate("Unknown Title")
            if info.get("uploader"):
                title += f" - {info['uploader']}"
            original_track = Track(
                service=self.name,
                url=info.get("webpage_url", url),
                name=title,
                type=TrackType.Dynamic,
                extra_info=_metadata_only(info),
            )
            duration = (time.perf_counter() - start_time) * 1000
            logging.info(f"YT Get (Dynamic) finished in {duration:.2f}ms for {title}")
            return [original_track]

        if not video_id:
            if not url:
                raise errors.ServiceError("No YouTube video ID available for stream resolution")
            resolved = self._client.resolve(url=url)
        else:
            resolved = self._client.resolve(video_id=video_id)

        stream = {**info, **resolved}
        stream_url = resolved.get("url")
        if not stream_url:
            raise errors.ServiceError("yt-dlp returned no stream URL")
        title = resolved.get("title") or info.get("title") or self.bot.translator.translate("Unknown")
        uploader = resolved.get("uploader") or info.get("uploader")
        if uploader:
            title += f" - {uploader}"
        track_type = TrackType.Live if resolved.get("is_live") else TrackType.Default
        current_video_id = resolved.get("id") or video_id

        # No autoplay trigger here: a recommendation fetch starts from the player, after the track
        # really produces audio, and never for a live broadcast (Player.autoplay_needed).
        duration = (time.perf_counter() - start_time) * 1000
        logging.info(f"YT Get (Process/yt-dlp) finished in {duration:.2f}ms for {title}")
        return [
            Track(
                service=self.name,
                url=stream_url,
                name=title,
                format="mp3",
                type=track_type,
                extra_info=stream,
                extracted_at=time.perf_counter(),
            )
        ]

    def _get_recommendations(self, video_id: str, limit: int = 15) -> List[Track]:
        try:
             logging.info(f"[YT] Fetching recommendations for {video_id}")
             url = f"https://www.youtube.com/watch?v={video_id}"
             headers = {
                 "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36",
                 "Accept-Language": "en-US,en;q=0.9"
             }
             
             import httpx
             import re
             import json
             import http.cookiejar
             
             jar = None
             if self.config.cookiefile_path and os.path.isfile(self.config.cookiefile_path):
                 try:
                     jar = http.cookiejar.MozillaCookieJar(self.config.cookiefile_path)
                     jar.load(ignore_discard=True, ignore_expires=True)
                     logging.info(f"[YT] Recommendations: Loaded cookies from {self.config.cookiefile_path}")
                 except Exception as e:
                     logging.warning(f"[YT] Recommendations: Could not load cookies from {self.config.cookiefile_path}: {e}")
                     jar = None

             with httpx.Client(http2=True, follow_redirects=True, timeout=10.0, cookies=jar) as client:
                 response = client.get(url, headers=headers)
             if response.status_code != 200:
                 logging.error(f"[YT] Recommendations fetch failed: HTTP {response.status_code}")
                 return []
                 
             pattern = r"var ytInitialData = ({.*?});"
             match = re.search(pattern, response.text)
             if not match:
                 pattern = r"window\[['\"]ytInitialData['\"].*? = ({.*?});"
                 match = re.search(pattern, response.text)
                 
             if not match:
                 logging.error("[YT] Recommendations fetch failed: Could not find ytInitialData")
                 return []
                 
             data = json.loads(match.group(1))
             
             # Extract both compactVideoRenderer and lockupViewModel items
             items = []
             def find_videos_and_lockups(obj):
                 if isinstance(obj, dict):
                     if 'compactVideoRenderer' in obj:
                         items.append(('video', obj['compactVideoRenderer']))
                     elif 'lockupViewModel' in obj:
                         items.append(('lockup', obj['lockupViewModel']))
                     else:
                         for v in obj.values():
                             find_videos_and_lockups(v)
                 elif isinstance(obj, list):
                     for item in obj:
                         find_videos_and_lockups(item)
             
             try:
                 find_videos_and_lockups(data)
             except Exception as ex:
                 logging.debug(f"[YT] Recursive search error: {ex}")
             
             new_tracks = []
             count = 0
             for kind, item in items:
                  if count >= limit:
                      break
                  if not item or not isinstance(item, dict):
                      continue
                      
                  v_id = None
                  title = ""
                  channel = ""
                  
                  if kind == 'video':
                      v_id = item.get('videoId')
                      if not v_id:
                          continue
                      title_obj = item.get('title', {})
                      if 'simpleText' in title_obj:
                          title = title_obj['simpleText']
                      elif 'runs' in title_obj and isinstance(title_obj['runs'], list) and len(title_obj['runs']) > 0:
                          title = title_obj['runs'][0].get('text', '')
                          
                      channel_obj = item.get('longBylineText', {}) or item.get('shortBylineText', {})
                      if 'runs' in channel_obj and isinstance(channel_obj['runs'], list) and len(channel_obj['runs']) > 0:
                          channel = channel_obj['runs'][0].get('text', '')
                  
                  elif kind == 'lockup':
                      v_id = item.get('contentId')
                      content_type = item.get('contentType')
                      if content_type != 'LOCKUP_CONTENT_TYPE_VIDEO':
                          continue
                      if not v_id:
                          continue
                      
                      metadata = item.get('metadata', {}).get('lockupMetadataViewModel', {})
                      title = metadata.get('title', {}).get('content', '')
                      
                      rows = metadata.get('metadata', {}).get('contentMetadataViewModel', {}).get('metadataRows', [])
                      if len(rows) > 0:
                          parts = rows[0].get('metadataParts', [])
                          if len(parts) > 0:
                              txt_obj = parts[0].get('text', {})
                              if isinstance(txt_obj, dict):
                                  channel = txt_obj.get('content', '')
                              elif isinstance(txt_obj, str):
                                  channel = txt_obj
                  
                  if not v_id:
                      continue
                      
                  full_title = f"{title} - {channel}" if channel else title
                  
                  track = Track(
                       service=self.name,
                       name=full_title,
                       url=f"https://www.youtube.com/watch?v={v_id}",
                       type=TrackType.Dynamic,
                       extra_info=item
                  )
                  new_tracks.append(track)
                  count += 1
             
             return new_tracks
        except Exception as e:
             logging.error(f"[YT] Recommendations fetch error: {e}")
             return []

    # The player asks for a fetch (through its autoplay gate), a fetch for the same video does not
    # run twice at once, and the result is handed to Player.add_autoplay_tracks, which does the
    # duplicate check and the merge atomically. This service never touches the track list.
    _autoplay_lock = threading.Lock()
    _autoplay_inflight: set = set()

    def _fetch_autoplay_sync(self, video_id: str, generation: Optional[int] = None) -> bool:
        """Fetch recommendations for ``video_id`` and hand them to the player.

        ``generation`` is the playback session the request was made for (the player passes it);
        without one, the session that is current when the fetch starts is used.
        """
        with self._autoplay_lock:
            if video_id in self._autoplay_inflight:
                logging.debug(f"[YT] Autoplay fetch for {video_id} is already running")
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
              logging.info(f"[YT] Fetching continuous recommendations for {video_id}")
              recs: List[Track] = []
              try:
                  entries = youtube_search.music_recommendations(video_id, 50)
                  for item in entries:
                      t_vid = item.get("videoId")
                      if not t_vid:
                          continue
                      title = item.get("title", "")
                      uploader = item.get("uploader", "")
                      full_title = f"{title} - {uploader}" if uploader else title
                      recs.append(
                          Track(
                              service=self.name,
                              name=full_title,
                              url=item.get("webpage_url") or f"https://www.youtube.com/watch?v={t_vid}",
                              type=TrackType.Dynamic,
                              extra_info=item,
                          )
                      )
              except Exception as ex:
                  logging.debug(f"[YT] Recommendations query failed: {ex}")

              if len(recs) < 5:
                  try:
                      fallback_recs = self._get_recommendations(video_id, limit=20)
                      if fallback_recs:
                          recs.extend(fallback_recs)
                  except Exception as ex:
                      logging.debug(f"[YT] Web scraping fallback error: {ex}")

              if recs:
                   # The player drops duplicates and the whole result if its session has moved on.
                   return player.add_autoplay_tracks(recs, video_id, generation) > 0
              logging.info(f"[YT] No recommendations found for video_id {video_id}")
         except Exception as e:
              logging.error(f"[YT] Autoplay fetch failed: {e}")
         return False


    def search(self, query: str, limit: Optional[int] = None) -> List[Track]:
        if limit is None:
            limit = self.config.search_results
        start_time = time.perf_counter()
        try:
            entries = youtube_search.search_videos(query, limit)
            entries = self._prefer_single_track(query, limit, entries)
            tracks = []
            for video in entries:
                if not video.get("webpage_url"):
                    continue
                title = video.get("title") or self.bot.translator.translate("Unknown Title")
                uploader = video.get("uploader")
                if uploader and uploader not in title:
                    title += f" - {uploader}"
                tracks.append(
                    Track(
                        service=self.name,
                        url=video.get("webpage_url", ""),
                        name=title,
                        type=TrackType.Dynamic,
                        extra_info=video,
                    )
                )
            if not tracks:
                raise errors.NothingFoundError("")
            duration = (time.perf_counter() - start_time) * 1000
            logging.info(f"YT Search (py-yt-search) finished in {duration:.2f}ms for query: {query}")
            return tracks
        except errors.NothingFoundError:
            raise
        except Exception as e:
            # A network or parser failure is not "nothing found"; say what failed.
            logging.error(f"YT Search failed: {e}")
            raise errors.ServiceError(f"YouTube search failed: {e}") from e

    def _prefer_single_track(self, query: str, limit: int, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """When one song is wanted, do not play a FULL ALBUM or non stop upload."""
        if limit != 1 or len(entries) != 1:
            return entries
        if entries[0].get("is_live"):
            return entries  # a broadcast (a TV channel, a 24/7 stream) is the thing that was asked for
        if not looks_like_collection(entries[0].get("title") or "") or looks_like_collection(query):
            return entries
        try:
            more = youtube_search.search_videos(query, 8)
        except Exception as e:
            logging.debug(f"[YT] Second search for a single track failed: {e}")
            return entries
        if not more:
            return entries
        index = pick_single_track_index(query, [item.get("title") or "" for item in more])
        logging.info(
            f"[YT] Top result {entries[0].get('title')!r} is a multi-song upload; "
            f"playing {more[index].get('title')!r} instead"
        )
        return [more[index]]
