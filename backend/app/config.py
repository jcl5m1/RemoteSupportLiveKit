"""Application settings, loaded from environment. See backend/.env.example."""

import base64
from functools import lru_cache
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- LiveKit -------------------------------------------------------
    livekit_url: str
    livekit_api_key: str
    livekit_api_secret: str
    livekit_agent_name: str = "support-agent"
    # The backend sends a new agent into a live call that lost its agent for this
    # long (#2689). LiveKit can be faster: then there is nothing to do.
    agent_return_seconds: float = 12.0
    # The same for a call that never got one (#2685): no worker was free.
    agent_first_seconds: float = 5.0

    # --- Database ------------------------------------------------------
    database_url: str

    # --- Google Cloud Storage ------------------------------------------
    gcs_bucket: str
    # Base64 of the service-account JSON. LiveKit Egress needs the credential
    # itself, because *it*, not this backend, writes the objects.
    #
    # Base64 rather than raw JSON: the private key contains escaped newlines
    # that .env files and shell tooling readily expand into real newlines,
    # which silently truncates the value at the first line break.
    gcp_credentials_b64: str
    signed_url_ttl_seconds: int = 900
    # Photo links in the call chat; long enough for one meeting.
    call_photo_link_ttl_seconds: int = 4 * 3600

    # --- Auth ----------------------------------------------------------
    caller_jwt_secret: str
    caller_jwt_ttl_seconds: int = 3600
    service_api_key: str

    # Support operators sign in with Google SSO via Firebase Auth. Firebase
    # issues the token; the ``admin`` custom claim gates the purge endpoint.
    firebase_project_id: str
    # Firebase Web SDK API key for browser Google sign-in (served to the web
    # client via /v1/public-config). Not a secret -- it ships in client JS.
    firebase_web_api_key: str = ""
    # Comma-separated. At least one of domains/emails MUST be set -- an empty
    # allowlist would let any Google account claim the trusted support role.
    support_allowed_domains: str = ""
    support_allowed_emails: str = ""
    support_admin_emails: str = ""

    # --- Session policy ------------------------------------------------
    join_code_length: int = 6
    join_code_ttl_seconds: int = 1800
    # Wrong join codes in one hour (services/join_guard.py): from one address
    # without sign-in, and from all addresses before supporters must sign in.
    join_max_wrong_per_address: int = 10
    join_max_wrong_total: int = 50
    # A caller asks for a person (#2666, services/support_requests.py). After this
    # time without an answer, the caller hears it and can send the next alert.
    support_answer_seconds: int = 120
    # Limits of the alerts: one call; then in one hour from one address and in all.
    support_alerts_per_call: int = 3
    support_alerts_per_address: int = 3
    support_alerts_total: int = 30
    # Private VAPID key for web push. Empty: alerts only ring in the open page.
    # To make one, see .env.example.
    web_push_private_key: str = ""
    # Email to the support team when a caller asks for an appointment (#2909,
    # services/appointments.py). Without all of host, from and mailbox, email is off:
    # the requests stay pending, and the questions page shows them.
    smtp_host: str = ""
    smtp_port: int = 587  # always with STARTTLS and a check of the certificate
    smtp_user: str = ""  # empty: no login, the server permits our address
    smtp_password: str = ""
    smtp_ehlo_name: str = ""  # empty: the name of this host
    mail_from: str = ""
    support_mailbox: str = ""
    livekit_token_ttl_seconds: int = 900
    room_empty_timeout_seconds: int = 300
    room_departure_timeout_seconds: int = 60
    room_max_duration_seconds: int = 7200
    idle_session_timeout_seconds: int = 900

    # --- Failure log (#2616) --------------------------------------------
    # A person must be in the call this long before a missing recording or a
    # missing agent counts as a failure.
    failure_min_call_seconds: float = 10.0
    # The log stops at this number of failures for one session.
    failure_max_per_session: int = 100

    # --- Recording files (docs/06) ---------------------------------------
    # The file with both people and the agent. False: no composite; the person
    # files and the agent voice file (#2632) stay. Only switch it off after a
    # production call proved the agent voice file.
    room_composite_enabled: bool = True
    # Largest agent voice file. Two hours are about 43 MB.
    agent_voice_max_bytes: int = 64 * 1024 * 1024
    # The agent sends its voice after the call. Later than this, it is missing.
    agent_voice_grace_seconds: int = 900

    # Our own recorder (#2635): "cloud" (LiveKit egress only), "both" or "own"
    # (LiveKit egress only as the fallback). See services/recorder.py.
    recorder_mode: Literal["cloud", "both", "own"] = "cloud"
    # Time for the recorder to confirm a person who joined, and the longest
    # time without a new confirmation. Later, LiveKit egress takes over.
    recorder_confirm_seconds: float = 6.0
    recorder_silence_seconds: float = 10.0
    # Two hours of 1.7 Mbit/s video are about 1.5 GB.
    recorder_max_file_bytes: int = 4 * 1024 * 1024 * 1024

    # --- Consent & retention -------------------------------------------
    # The consent text and its version are in services/consent.py, on purpose
    # not in the environment.
    # The retention periods are settings of scripts/retention.py.
    allow_caller_download: bool = False

    # --- App links -----------------------------------------------------
    app_link_host: str = "support.example.com"
    deep_link_scheme: str = "remotesupport"

    # --- Local development ---------------------------------------------
    # When true, the backend starts even if LiveKit/GCS credentials are missing,
    # using stub clients that fail on actual API calls. /readyz then reports
    # those dependencies unhealthy while postgres can still be healthy.
    allow_degraded_start: bool = False

    # --- Internal test endpoints ---------------------------------------
    # When true, exposes /internal/test/* endpoints used by the automated
    # regression harness. These endpoints bypass production auth and must never
    # be enabled in a public-facing deployment.
    allow_test_endpoints: bool = False

    # Local test environment (scripts/testenv/) only -- never in production:
    # store objects on disk instead of GCS (app/local_storage.py), with signed
    # URLs served at <local_storage_url>/local-storage/...
    local_storage_dir: str = ""
    local_storage_url: str = "http://127.0.0.1:8000"
    # Comma-separated URL prefixes /show may fetch even though they resolve to
    # private/loopback addresses (the local test assets, e.g.
    # "http://127.0.0.1:8000/support-web/test-assets/"). Keep empty in production.
    media_check_private_url_allowlist: str = ""

    # Optional path prefix when served behind a shared hostname, e.g.
    # "/livekit" for https://gx10-645d.lgitech.net/livekit/. The proxy forwards
    # the prefix unchanged; the app serves both prefixed and bare paths.
    public_base_path: str = ""

    # --- Open calls ----------------------------------------------------
    # When true, anyone with a /call/<call_id> link can join a plain
    # multi-party A/V room (no sign-in, no agent).
    # Open-call rooms use a separate ``call_`` prefix so a guest token can never
    # reach a support session room (``rs_``).
    open_calls_enabled: bool = False
    open_call_max_participants: int = 12
    # Joins per minute from one IP (an office behind one NAT joins together).
    open_call_join_rate_limit: int = 120
    # When true, any open-call participant can start/stop recording; while on,
    # every published audio/video track is saved as its own file in GCS_BUCKET
    # under calls/<call_id>/.
    open_call_recording_enabled: bool = False
    # Google Maps JavaScript API for "/show <maps link>" (one-finger drag,
    # Map/Satellite). A *browser* key: it is served to clients, so restrict it
    # to the site's HTTP referrers + the Maps JavaScript API in Cloud Console.
    # Empty -> the OpenStreetMap (Leaflet) viewer is used instead.
    google_maps_api_key: str = ""
    google_maps_map_id: str = ""

    # --- Translation calls (docs/13) -------------------------------------
    # Audio-only rooms (``tr_`` prefix) with the translation worker. Keep off in
    # production until the user accepts the consent text (services/consent.py,
    # TRANSLATION); a call also spends the quota of the worker's AI services.
    translation_calls_enabled: bool = False
    translation_agent_name: str = "translation-agent"
    translation_call_max_participants: int = 12

    # --- Rate limits ---------------------------------------------------
    utterance_rate_limit: int = 600
    utterance_rate_limit_window_seconds: int = 60

    # --- Misc ----------------------------------------------------------
    log_level: str = "INFO"
    # "development" writes each SQL statement with its values to the log.
    environment: str = "development"
    # Serve /docs, /redoc and /openapi.json. Keep off in production; the schema
    # is in docs/openapi.json.
    api_docs_enabled: bool = False

    @field_validator("smtp_port", mode="before")
    @classmethod
    def _empty_port(cls, value: object) -> object:
        """``SMTP_PORT=`` must not stop the backend."""
        return 587 if isinstance(value, str) and not value.strip() else value

    @staticmethod
    def _csv_set(raw: str) -> frozenset[str]:
        return frozenset(p.strip().lower() for p in raw.split(",") if p.strip())

    @property
    def firebase_auth_domain(self) -> str:
        return f"{self.firebase_project_id}.firebaseapp.com"

    @property
    def support_allowed_domain_set(self) -> frozenset[str]:
        return self._csv_set(self.support_allowed_domains)

    @property
    def support_allowed_email_set(self) -> frozenset[str]:
        return self._csv_set(self.support_allowed_emails)

    @property
    def support_admin_email_set(self) -> frozenset[str]:
        return self._csv_set(self.support_admin_emails)

    @property
    def gcp_credentials_json(self) -> str:
        """Raw service-account JSON, as LiveKit Egress' GCPUpload expects it."""
        return base64.b64decode(self.gcp_credentials_b64).decode()


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
