from enum import Enum


class ErrorCode(str, Enum):
    NO_AUDIO = "no_audio"
    NO_SPEECH = "no_speech"
    NOT_ENGLISH = "not_english"
    LINK_BLOCKED = "link_blocked"
    TOO_LONG = "too_long"
    TOO_LARGE = "too_large"
    UNSUPPORTED_MEDIA = "unsupported_media"
    RATE_LIMITED = "rate_limited"
    MEDIA_ALLOWANCE = "media_allowance"
    ALL_PROVIDERS_DOWN = "all_providers_down"
    INTERNAL = "internal_error"


# code -> (what happened, what to do next). Shown to the user as-is.
MESSAGES: dict[ErrorCode, tuple[str, str]] = {
    ErrorCode.NO_AUDIO: ("The file has no audio track.", "Upload a video that contains sound."),
    ErrorCode.NO_SPEECH: (
        "No speech was found (silent or music only).",
        "Upload a video with spoken content.",
    ),
    ErrorCode.NOT_ENGLISH: (
        "The speech is not English; only English is supported.",
        "Upload an English-language video.",
    ),
    ErrorCode.LINK_BLOCKED: (
        "The link could not be fetched (blocked, private or unsupported).",
        "Download the video yourself and upload the file instead.",
    ),
    ErrorCode.TOO_LONG: ("The video is longer than the allowed limit.", "Upload a shorter video."),
    ErrorCode.TOO_LARGE: ("The file is larger than the allowed limit.", "Upload a smaller file."),
    ErrorCode.UNSUPPORTED_MEDIA: (
        "This is not a readable audio or video file.",
        "Upload a common format such as MP4, MOV, MKV, MP3 or WAV.",
    ),
    ErrorCode.RATE_LIMITED: ("Too many requests right now.", "Wait a few minutes and try again."),
    ErrorCode.MEDIA_ALLOWANCE: (
        "This recording would exceed your monthly processing allowance.",
        "Try a shorter recording or use an existing source.",
    ),
    ErrorCode.ALL_PROVIDERS_DOWN: (
        "All AI providers are unavailable at the moment.",
        "Try again later; finished work is kept.",
    ),
    ErrorCode.INTERNAL: ("Something went wrong on our side.", "Try again; if it repeats, report the job id."),
}


class PipelineError(Exception):
    """Raised by a stage to fail the job with a typed, user-facing error."""

    def __init__(self, code: ErrorCode, detail: str = ""):
        super().__init__(detail or code.value)
        self.code = code
        self.detail = detail

    @property
    def message(self) -> str:
        return MESSAGES[self.code][0]

    @property
    def next_step(self) -> str:
        return MESSAGES[self.code][1]
