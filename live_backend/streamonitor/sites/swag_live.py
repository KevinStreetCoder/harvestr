"""
SWAG Live (swag.live) — Taiwanese adult live-streaming + VOD platform.

Status/discovery is implemented and verified live (logged OUT) against
api.swag.live on 2026-12-04. Live VIDEO is deliberately NOT wired, because
SWAG does not serve live over HLS:

    • Live playback is WebRTC — BytePlus RTC (primary, SDP `_sdp.sdp` with an
      HTTP-FLV fallback `{base}/{app}/{stream}.flv`), with Agora RTC and Tencent
      WebRTC (`webrtc://…7umom.cn`) as the other providers
      (liveStreamConstants: x={BYTEPLUS,SWAG,TENCENT,AGORA}).
    • `BYTEPLUS_RTM_HLS_URL_TEMPLATE` in the site config (env JS) is EMPTY —
      there is no live `.m3u8` manifest at all.
    • The pull domains (watch-bp.swag.live / watch.swag.live) are token-gated
      behind LOGIN (token types `paid-stream-token` / `agora-recuring-token`;
      the "觀看直播 / Watch livestream" control is disabled when logged out) and
      block cross-origin XHR — the page drives them through the BytePlus/Agora
      SDKs, not a plain fetch.

So `getVideoUrl()` cannot resolve a recordable manifest and returns None (see
below). Recording SWAG live would require a logged-in SWAG account, fetching a
per-stream token, and a WebRTC / HTTP-FLV capture path — well outside the
standard HLS/ffmpeg contract this recorder is built on. This module therefore
gives the fleet accurate *live-status* visibility for tracked SWAG models and is
honest about not being able to capture them.

VOD/archive note: SWAG also has VOD (`/video`, getMediaAsset JS references
m3u8), but that is paid/token-gated (and likely encrypted) too, so it is NOT
trivial. If ever wanted it belongs in universal_downloader.py / custom_scrapers.py,
not here. Not implemented.

── Verified API (api.swag.live, unauthenticated, 2026-12-04) ──────────────────
  GET /u/{username}
      200 → {id, username, displayName, biography, badges, hashtags, …}
            `id` is the streamerId (24-hex Mongo ObjectId) used below.
      404 → user does not exist.
  GET /users/{streamerId}/livestream
      200 → {id, streamerId, timestamp, mode, title, streamType, crowdfunding}
            = currently LIVE. mode ∈ {free, show, 1v1, 1vN};
            streamType ∈ {normal, audio}.
      404 → not streaming (offline).
  GET /feeds/user_livestream-v2?limit=100&page=N&sorting=desc:s_score
      → array of the models that are live right now (public feed). limit max 100
        (≥200 → HTTP 422). Enumerates every live model in a few calls → used for
        bulk status. May include advertiser/promo cards that are not actually
        streaming (verified: `daxiangtw` is listed but /users/{id}/livestream 404s).
  Rate limit: 120 requests / window per IP (x-ratelimit-* headers) → per-model
  polling of a large fleet is infeasible; the feed is the bulk source.
"""

import time
from typing import Optional, Set, List, Dict, Any

from streamonitor.bot import RoomIdBot, is_network_error, exc_text
from streamonitor.enums import Status


class SwagLive(RoomIdBot):
    site: str = 'SwagLive'
    siteslug: str = 'SW'
    aliases: List[str] = ['swag', 'swaglive', 'swag.live']

    # Bulk status comes from the public livestream feed (a few calls cover the
    # whole fleet), which matters given the 120-req/window rate limit.
    bulk_update: bool = True
    # getStatus resolves a missing streamerId itself, so a boot restore can skip
    # the per-model lookup in __init__ (RoomIdBot.defer_room_id_lookup path).
    lazy_room_id: bool = True

    API_BASE: str = 'https://api.swag.live'
    SITE_BASE: str = 'https://swag.live'

    # Feed paging. limit max is 100 (≥200 → 422); cap pages so an unexpectedly
    # huge feed can't turn one poll into a rate-limit burst.
    _FEED_LIMIT: int = 100
    _FEED_MAX_PAGES: int = 12

    # livestream `mode` values that mean a publicly-watchable broadcast vs a
    # private one (liveStreamConstants P={ONE_VS_ONE:'1v1',ONE_VS_N:'1vN',
    # FREE:'free',SHOW:'show'}). `show` is the crowdfunded/scheduled public show;
    # 1v1/1vN are private. Assumption not exhaustively verified live: only `free`
    # and `show` modes were observed in the public feed (1v1/1vN never surfaced
    # there, as expected for private sessions).
    _PUBLIC_MODES = frozenset({'free', 'show'})
    _PRIVATE_MODES = frozenset({'1v1', '1vN'})

    def __init__(self, username: str, room_id: Optional[str] = None) -> None:
        super().__init__(username, room_id=room_id)
        self.vr = False
        self.lastInfo: Dict[str, Any] = {}
        # One-time guard so the "no recordable stream" explanation is logged once
        # per bot, not on every PUBLIC poll.
        self._novideo_logged = False
        # The API answers JSON to a normal browser request; send a site Referer/
        # Origin and ask for JSON. UA is inherited from the base `headers`.
        self.headers = dict(self.headers or {})
        self.headers.update({
            'Accept': 'application/json, text/plain, */*',
            'Referer': self.SITE_BASE + '/',
            'Origin': self.SITE_BASE,
        })
        # NOTE: self.getVideo is intentionally left at the base ffmpeg downloader
        # and never invoked — getVideoUrl() returns None, so the run loop never
        # reaches a recording attempt with a real URL. See module docstring.

    def get_site_color(self):
        return ("red", [])

    def getWebsiteURL(self) -> str:
        return f"{self.SITE_BASE}/u/{self.username}"

    # ──────────────── id resolution ────────────────
    def _lookupStreamerId(self) -> tuple:
        """Resolve username → streamerId via /u/{username}.

        Returns (http_status, streamer_id_or_None). http_status is 0 on a
        network/transport failure so the caller can treat it as transient.
        Also captures country from the profile badges when present.
        """
        try:
            r = self.session.get(
                f"{self.API_BASE}/u/{self.username}",
                headers=self.headers, timeout=30, bucket='api')
        except Exception as e:
            self.logger.debug(f"streamer-id lookup failed: {exc_text(e)}")
            return 0, None
        if r.status_code != 200:
            return r.status_code, None
        try:
            data = r.json() or {}
        except Exception:
            return r.status_code, None
        self._applyBadges(data.get('badges'))
        sid = data.get('id')
        return 200, (str(sid) if sid else None)

    def getRoomIdFromUsername(self, username: str) -> Optional[str]:
        """RoomIdBot hook: numeric streamerId (ObjectId) for a username."""
        if (self.room_id and username
                and username.lower() == (self.username or '').lower()):
            return self.room_id
        _code, sid = self._lookupStreamerId()
        return sid

    def _applyBadges(self, badges) -> None:
        """Pull `country:xx` out of the badge list into self.country.

        (SWAG responses carry no gender field, so gender is left UNKNOWN.)
        """
        if not isinstance(badges, list):
            return
        for b in badges:
            if isinstance(b, str) and b.startswith('country:'):
                code = b.split(':', 1)[1].strip().upper()
                if code:
                    self.country = code
                break

    # ──────────────── status mapping ────────────────
    def _mapMode(self, info: Dict[str, Any]) -> Status:
        mode = (info.get('mode') or '').strip()
        if mode in self._PRIVATE_MODES:
            return Status.PRIVATE
        # free / show (and anything else a live object reports) = a public
        # broadcast. An unknown future mode defaults to PUBLIC rather than
        # hiding a live model; it's logged so it can be mapped properly later.
        if mode and mode not in self._PUBLIC_MODES:
            self.logger.debug(f"Unknown livestream mode {mode!r} — treating as PUBLIC")
        return Status.PUBLIC

    def getStatus(self) -> Status:
        """Per-model status via /users/{streamerId}/livestream.

        Used for freshly-added/NOTRUNNING bots and the record-time refresh; the
        steady-state fleet is driven by getStatusBulk (the feed).
        """
        if not self.room_id:
            code, sid = self._lookupStreamerId()
            if code == 404:
                return Status.NOTEXIST
            if sid is None:
                # Transient lookup failure (network, or a non-404 HTTP hiccup):
                # back off rather than mislabel the model.
                return Status.RATELIMIT if code in (0, 429) or code >= 500 \
                    else Status.ERROR
            self.room_id = sid

        try:
            r = self.session.get(
                f"{self.API_BASE}/users/{self.room_id}/livestream",
                headers=self.headers, timeout=30, bucket='status')
        except Exception as e:
            # curl_cffi/requests transport failures are OSError subclasses →
            # transient, back off like the other sites.
            if is_network_error(e):
                self.logger.debug(f"status fetch failed: {exc_text(e)}")
                return Status.RATELIMIT
            self.logger.warning(f"status fetch error: {exc_text(e)}")
            return Status.ERROR

        if r.status_code == 404:
            # Not streaming.
            self.lastInfo = {}
            return Status.OFFLINE
        if r.status_code == 429 or r.status_code >= 500:
            return Status.RATELIMIT
        if r.status_code != 200:
            self.logger.debug(f"status HTTP {r.status_code}")
            return Status.ERROR
        try:
            info = r.json() or {}
        except Exception as e:
            self.logger.debug(f"status JSON error: {exc_text(e)}")
            return Status.ERROR
        self.lastInfo = info
        return self._mapMode(info)

    @classmethod
    def getStatusBulk(cls, streamers: Set['SwagLive']) -> None:
        """One pass over the public livestream feed sets every tracked model.

        A tracked model present in the feed is live/PUBLIC; absent → OFFLINE.
        The feed can't distinguish private (1v1/1vN) modes, but those don't
        appear in the public feed anyway, and it can carry the odd advertiser
        card that isn't truly streaming (harmless here — getVideoUrl records
        nothing regardless). This is ~2-3 calls total, well under the
        120-req/window limit, no matter how many SWAG models are tracked.
        """
        if not streamers:
            return
        # Any running streamer's session (curl_cffi w/ TLS impersonation).
        sess = headers = None
        for s in streamers:
            if getattr(s, 'session', None):
                sess, headers = s.session, s.headers
                break
        if sess is None:
            return

        live: Dict[str, Dict[str, Any]] = {}
        try:
            for page in range(1, cls._FEED_MAX_PAGES + 1):
                r = sess.get(
                    f"{cls.API_BASE}/feeds/user_livestream-v2"
                    f"?limit={cls._FEED_LIMIT}&page={page}&sorting=desc:s_score",
                    headers=headers, timeout=30, bucket='status')
                if r.status_code != 200:
                    # Can't trust a partial view — leave statuses as they are and
                    # let the next cycle (or per-bot poll) sort it out.
                    if r.status_code == 429 or r.status_code >= 500:
                        return
                    return
                rows = r.json() or []
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    uname = (row.get('username') or '')
                    if uname:
                        live[uname.lower()] = row
                if len(rows) < cls._FEED_LIMIT:
                    break
        except Exception as e:
            # Transport failure mid-enumeration: mark nobody (avoid a false
            # OFFLINE sweep of the whole fleet on a network blip).
            if streamers:
                next(iter(streamers)).logger.debug(
                    f"SWAG feed poll failed: {exc_text(e)}")
            return

        for s in streamers:
            # Don't disturb an already-PUBLIC model mid-cycle (parity with the
            # other bulk sites; the record loop owns PUBLIC transitions).
            if s.sc == Status.PUBLIC:
                continue
            row = live.get((s.username or '').lower())
            if row is not None:
                s._applyBadges(row.get('badges'))
                s.lastInfo = row
                s.setStatus(Status.PUBLIC)
            else:
                s.setStatus(Status.OFFLINE)

    # ──────────────── video (intentionally none) ────────────────
    def getVideoUrl(self) -> Optional[str]:
        """No recordable stream — SWAG live is token-gated WebRTC, not HLS.

        Returns None (never raises, no network call). See the module docstring
        for the full reasoning. The run loop treats a None URL as "no stream
        right now" and backs off; we log the real reason once so the log isn't
        mistaken for a transient CDN blip.
        """
        if not self._novideo_logged:
            self._novideo_logged = True
            self.logger.warning(
                "SWAG live is served over token-gated WebRTC (BytePlus/Agora/"
                "Tencent), not HLS - no recordable manifest exists, so this "
                "model's live stream cannot be captured by this recorder.")
        return None

    def isMobile(self) -> bool:
        return False
