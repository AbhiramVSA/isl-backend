from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Equal"
    environment: str = "development"
    secret_key: str = "development-only-change-me"
    database_url: str = "sqlite+aiosqlite:///./incident.db"
    access_token_minutes: int = 15
    refresh_token_days: int = 14
    cors_origins: str = "http://localhost:5173"
    upload_dir: Path = Path("uploads")
    max_upload_bytes: int = 25 * 1024 * 1024
    livekit_url: str = "ws://localhost:7880"
    # Server-side LiveKit API address, e.g. a private-network URL; defaults to
    # livekit_url (which is also handed to clients, so must stay public).
    livekit_api_url: str = ""
    livekit_api_key: str = "devkey"
    livekit_api_secret: str = "secret"
    recording_dir: Path = Path("recordings")
    # When egress cannot share a disk with the API (e.g. separate Railway
    # services), it uploads recordings here and the API pulls them into
    # recording_dir on first use. Unset keeps the shared-volume behaviour.
    recording_s3_bucket: str = ""
    recording_s3_endpoint: str = ""
    recording_s3_region: str = "auto"
    recording_s3_access_key_id: str = ""
    recording_s3_secret_access_key: str = ""
    development_global_officer_queue: bool = True

    # Recognition backend points at the isl-recognition-safety service.
    isl_recognition_url: str = "http://isl:8000"
    isl_recognition_timeout_seconds: float = 180.0
    isl_recognition_poll_seconds: float = 0.5
    # Background audio is sent to the same service for scream/fear scoring.
    audio_analysis_enabled: bool = True
    audio_analysis_timeout_seconds: float = 120.0
    # A clip at or above either score raises the report one priority level. AudioSet sound
    # scores are independent probabilities: real screams scored 0.25-0.58, speech 0.001.
    audio_scream_threshold: float = 0.2
    audio_fear_threshold: float = 0.5
    # The service's own combined score (sounds, voice, spoken keywords).
    audio_distress_threshold: float = 0.55
    # /predict answers "Unknown" below this, so a guess is never shown as a translation.
    predict_min_confidence: float = 0.35

    # --- Equal mobile app live streaming --------------------------------------
    # The /app clip endpoint (POST /app/api/v1/predict) uploads a finished
    # file and waits for a batch job. The streaming endpoints below instead
    # bridge a phone-side WebSocket to the recognition service's own live
    # socket, so glosses arrive while the user is still signing.
    # Explicit URL (rather than deriving from isl_recognition_url) so tests
    # and single-process deployments can point the bridge at a fake server.
    isl_ws_url: str = "ws://isl:8000/ws/stream"
    isl_stream_connect_timeout_seconds: float = 8.0
    # Unauthenticated by design (like /predict: record before login), so the
    # caps below — not identity — are the abuse control. Separate budgets:
    # landmarks JSON is cheap, server-side JPEG decode is CPU-hot.
    stream_max_landmark_streams: int = 50
    stream_max_video_streams: int = 10
    stream_max_streams_per_ip: int = 2
    stream_max_in_fps_landmarks: float = 15.0
    stream_max_in_fps_video: float = 10.0
    stream_max_message_bytes_landmarks: int = 256 * 1024
    stream_max_message_bytes_video: int = 512 * 1024
    stream_max_minutes: float = 10.0
    stream_max_bytes_mb: float = 200.0
    stream_idle_seconds: float = 30.0
    stream_draft_ttl_hours: float = 24.0

    # --- Equal mobile app ---------------------------------------------------
    # The console rotates a 15-minute token against /auth/refresh. The app holds
    # a single token and has no refresh flow, so it gets a long-lived one rather
    # than signing someone out in the middle of an emergency.
    mobile_access_token_days: int = 30
    # Set to hold the NIM key server-side; without it /api/v1/llm/chat answers
    # 503 and the app goes on calling NIM directly with its bundled key.
    nvidia_nim_api_key: str = ""
    nim_base_url: str = "https://integrate.api.nvidia.com/v1"
    nim_default_model: str = "meta/muse-glimmer-30b"
    nim_timeout_seconds: float = 120.0
    # Push notifications (FCM HTTP v1). Without a service account every push is a no-op.
    # The JSON may be raw or base64 and wins over the file; the project id is read from
    # the credentials when blank.
    fcm_enabled: bool = True
    fcm_project_id: str = ""
    fcm_service_account_file: str = ""
    fcm_service_account_json: str = ""
    google_maps_server_key: str = ""
    google_maps_timeout_seconds: float = 1.5
    google_maps_retries: int = 1
    routing_shortlist_size: int = 5
    # Face sign-in. Empty collection = mock matcher. boto3 reads AWS_ACCESS_KEY_ID /
    # AWS_SECRET_ACCESS_KEY from the environment.
    face_rekognition_collection: str = ""
    face_rekognition_region: str = "ap-south-1"
    face_match_threshold: float = 95.0
    # The mock accepts any photo, so it must be asked for (local demos only).
    face_allow_mock: bool = False
    auth_requests_per_minute: int = 30
    read_requests_per_minute: int = 1200
    write_requests_per_minute: int = 240
    allowed_media_types: set[str] = Field(
        default={"image/jpeg", "image/png", "image/webp", "video/mp4", "video/webm"}
    )

    @property
    def livekit_server_url(self) -> str:
        url = self.livekit_api_url or self.livekit_url
        return url.replace("ws://", "http://").replace("wss://", "https://")

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
