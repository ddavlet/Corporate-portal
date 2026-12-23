"""Speech to text by ElevenLabs. The only client that may talk to its host."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

import httpx2

from ..config import ELEVENLABS_HOST
from ..log_redaction import redact

MODEL = "scribe_v3"
_URL = f"https://{ELEVENLABS_HOST}/v1/speech-to-text"
# The answer comes only when the whole recording is recognized.
_TIMEOUT = httpx2.Timeout(60.0, connect=10.0, read=150.0)
_DELETE_TIMEOUT = httpx2.Timeout(20.0, connect=10.0)
_TEMPORARY_CODES = (408, 409, 425, 429)
_TEXT_LIMIT = 300

# key and limit wait for the owner, rejected is about this recording, temporary may be repeated.
Kind = Literal["key", "limit", "rejected", "temporary"]


class SpeechError(Exception):
    """A failed call. The text never contains the key."""

    def __init__(self, kind: Kind, description: str, *, retry_after: int | None = None) -> None:
        super().__init__(f"{kind}: {description}")
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class Transcript:
    text: str = field(repr=False)
    language: str | None = None
    # By this id the provider deletes its copy.
    external_id: str | None = None


class ElevenLabs:
    def __init__(self, api_key: str, http: httpx2.AsyncClient) -> None:
        self._headers = {"xi-api-key": api_key}
        self._http = http

    async def transcribe(self, audio: bytes, keyterms: Sequence[str] = ()) -> Transcript:
        fields: dict[str, Any] = {"model_id": MODEL, "tag_audio_events": "false", "diarize": "false"}
        if keyterms:
            # A list is a repeated form field, as in the official SDK.
            fields["keyterms"] = list(keyterms)
        response = await self._request(
            "POST", _URL, data=fields, files={"file": ("voice.ogg", audio, "audio/ogg")}, timeout=_TIMEOUT
        )
        if response.status_code != 200:
            raise _error_of(response)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise SpeechError("temporary", "the answer has no text")
        language, external_id = body.get("language_code"), body.get("transcription_id")
        return Transcript(body["text"].strip(), str(language) if language else None, str(external_id) if external_id else None)

    async def delete(self, external_id: str) -> None:
        """Delete a transcript; one that is not there any more counts as deleted."""
        url = f"{_URL}/transcripts/{quote(external_id, safe='')}"
        response = await self._request("DELETE", url, timeout=_DELETE_TIMEOUT)
        if response.status_code not in (200, 404):
            raise _error_of(response)

    async def _request(self, method: str, url: str, **options: Any) -> httpx2.Response:
        try:
            return await self._http.request(method, url, headers=self._headers, **options)
        except httpx2.RequestError as error:
            # `from None`: the original exception holds the request with the key.
            raise SpeechError("temporary", redact(f"{type(error).__name__}: {error}")) from None


def _error_of(response: httpx2.Response) -> SpeechError:
    code = response.status_code
    description = f"HTTP {code} {redact(response.text)[:_TEXT_LIMIT]}"
    if code == 402 or (code == 401 and _is_quota(response)):
        return SpeechError("limit", description)
    if code in (401, 403):
        return SpeechError("key", description)
    if code in _TEMPORARY_CODES or code >= 500:
        seconds = response.headers.get("retry-after") or ""
        return SpeechError("temporary", description, retry_after=int(seconds) if seconds.isdecimal() else None)
    return SpeechError("rejected", description)


def _is_quota(response: httpx2.Response) -> bool:
    """An exhausted limit of a key may come as 401 too: {"detail": {"status": "quota_exceeded"}}."""
    try:
        detail = response.json()["detail"]
        return "quota_exceeded" in (detail.get("status"), detail.get("code"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
