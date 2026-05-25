import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote, urlparse

from fastapi import FastAPI, HTTPException
from google.cloud import storage
from google.oauth2 import service_account
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator


app = FastAPI(title="Video Frame Extractor Worker")

SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
IMAGE_CONTENT_TYPES = {
    "jpg": "image/jpeg",
    "png": "image/png",
}


class FrameSpot(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: Annotated[str | None, Field(min_length=1)] = None
    timestamp_seconds: Annotated[
        float,
        Field(
            ge=0,
            validation_alias=AliasChoices(
                "timestampSeconds",
                "timestamp_seconds",
                "timestamp",
                "seconds",
            ),
            serialization_alias="timestampSeconds",
        ),
    ]


class ExtractFramesRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    uri: str
    extraction_id: Annotated[
        str,
        Field(
            min_length=1,
            validation_alias=AliasChoices("extractionId", "extraction_id"),
            serialization_alias="extractionId",
        ),
    ]
    spots: Annotated[list[FrameSpot], Field(min_length=1)]
    image_format: Annotated[
        Literal["jpg", "png"],
        Field(
            validation_alias=AliasChoices("imageFormat", "image_format"),
            serialization_alias="imageFormat",
        ),
    ] = "jpg"
    jpeg_quality: Annotated[
        int,
        Field(
            ge=2,
            le=31,
            validation_alias=AliasChoices("jpegQuality", "jpeg_quality"),
            serialization_alias="jpegQuality",
        ),
    ] = 2
    output_prefix: Annotated[
        str | None,
        Field(
            validation_alias=AliasChoices("outputPrefix", "output_prefix"),
            serialization_alias="outputPrefix",
        ),
    ] = None

    @field_validator("image_format", mode="before")
    @classmethod
    def normalize_image_format(cls, value: str) -> str:
        if value == "jpeg":
            return "jpg"
        return value


class FrameMetadata(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    spot_id: Annotated[str, Field(serialization_alias="spotId")]
    timestamp_seconds: Annotated[float, Field(serialization_alias="timestampSeconds")]
    size: int


class ExtractFramesResponse(BaseModel):
    frames: list[str]
    metadata: list[FrameMetadata]


def parse_gcs_uri(uri: str) -> tuple[str, str]:
    if uri.startswith("gs://"):
        path = uri[5:]
    else:
        parsed = urlparse(uri)
        if parsed.scheme != "https" or parsed.netloc != "storage.googleapis.com":
            raise ValueError("uri must be gs://... or https://storage.googleapis.com/...")
        path = unquote(parsed.path.lstrip("/"))

    if "/" not in path:
        raise ValueError("uri must include a bucket and object path")

    bucket_name, blob_name = path.split("/", 1)
    if not bucket_name or not blob_name:
        raise ValueError("uri must include a bucket and object path")

    return bucket_name, blob_name


def validate_safe_id(value: str, field_name: str) -> None:
    if not SAFE_ID.fullmatch(value):
        raise ValueError(f"{field_name} can only contain letters, numbers, _ and -")


def normalize_output_prefix(output_prefix: str | None) -> str | None:
    if output_prefix is None:
        return None

    normalized = output_prefix.strip("/")
    if not normalized:
        raise ValueError("outputPrefix must include a GCS object prefix")

    return normalized


def get_storage_client() -> storage.Client:
    credentials_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if credentials_json:
        credentials_info = json.loads(credentials_json)
        credentials = service_account.Credentials.from_service_account_info(
            credentials_info
        )
        return storage.Client(
            credentials=credentials,
            project=credentials.project_id,
        )

    return storage.Client()


def output_blob_name(
    input_blob_name: str,
    extraction_id: str,
    frame_id: str,
    extension: str,
    output_prefix: str | None,
) -> str:
    if output_prefix:
        return f"{output_prefix}/{frame_id}.{extension}"

    source_dir = os.path.dirname(input_blob_name)
    prefix = f"{source_dir}/" if source_dir else ""
    return f"{prefix}frames/{extraction_id}/{frame_id}.{extension}"


def probe_duration_seconds(input_path: str) -> float:
    command = [
        "ffprobe",
        "-loglevel",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        input_path,
    ]

    result = subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    payload = json.loads(result.stdout)
    return float(payload["format"]["duration"])


def format_seconds(value: float) -> str:
    formatted = f"{value:.6f}".rstrip("0").rstrip(".")
    return formatted or "0"


def write_frame(
    input_path: str,
    output_path: str,
    timestamp_seconds: float,
    image_format: Literal["jpg", "png"],
    jpeg_quality: int,
) -> None:
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        format_seconds(timestamp_seconds),
        "-i",
        input_path,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
    ]

    if image_format == "jpg":
        command.extend(["-q:v", str(jpeg_quality)])

    command.append(output_path)
    subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError(f"ffmpeg did not produce a frame at {timestamp_seconds}s")


def subprocess_error_message(error: subprocess.CalledProcessError) -> str:
    if isinstance(error.stderr, bytes):
        return error.stderr.decode("utf-8", errors="replace")

    return str(error.stderr or error)


def frame_ids_for_spots(spots: list[FrameSpot]) -> list[str]:
    frame_ids: list[str] = []
    seen_ids: set[str] = set()

    for index, spot in enumerate(spots):
        frame_id = spot.id or f"{index:06d}"
        validate_safe_id(frame_id, f"spots[{index}].id")
        if frame_id in seen_ids:
            raise ValueError(f"duplicate spot id: {frame_id}")
        frame_ids.append(frame_id)
        seen_ids.add(frame_id)

    return frame_ids


def validate_spots_within_duration(spots: list[FrameSpot], duration: float) -> None:
    for index, spot in enumerate(spots):
        if spot.timestamp_seconds >= duration:
            raise ValueError(
                "spots[{index}].timestampSeconds must be lower than video duration "
                "({duration:.3f}s)".format(index=index, duration=duration)
            )


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/extract", response_model=ExtractFramesResponse)
def extract_frames(request: ExtractFramesRequest) -> ExtractFramesResponse:
    try:
        return process_extract_frames_request(request)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


def process_extract_frames_request(
    request: ExtractFramesRequest,
) -> ExtractFramesResponse:
    try:
        validate_safe_id(request.extraction_id, "extractionId")
        frame_ids = frame_ids_for_spots(request.spots)
        output_prefix = normalize_output_prefix(request.output_prefix)
        bucket_name, input_blob_name = parse_gcs_uri(request.uri)
    except ValueError as error:
        raise ValueError(str(error)) from error

    bucket = get_storage_client().bucket(bucket_name)
    result_uris: list[str] = []
    metadata: list[FrameMetadata] = []

    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = os.path.join(temp_dir, "input_video")
        output_dir = os.path.join(temp_dir, "frames")
        Path(output_dir).mkdir(parents=True, exist_ok=True)

        try:
            bucket.blob(input_blob_name).download_to_filename(input_path)
            duration = probe_duration_seconds(input_path)
            validate_spots_within_duration(request.spots, duration)

            for frame_id, spot in zip(frame_ids, request.spots, strict=True):
                local_frame_path = os.path.join(
                    output_dir,
                    f"{frame_id}.{request.image_format}",
                )
                write_frame(
                    input_path=input_path,
                    output_path=local_frame_path,
                    timestamp_seconds=spot.timestamp_seconds,
                    image_format=request.image_format,
                    jpeg_quality=request.jpeg_quality,
                )

                output_name = output_blob_name(
                    input_blob_name=input_blob_name,
                    extraction_id=request.extraction_id,
                    frame_id=frame_id,
                    extension=request.image_format,
                    output_prefix=output_prefix,
                )

                bucket.blob(output_name).upload_from_filename(
                    local_frame_path,
                    content_type=IMAGE_CONTENT_TYPES[request.image_format],
                )

                result_uris.append(f"gs://{bucket_name}/{output_name}")
                metadata.append(
                    FrameMetadata(
                        spot_id=frame_id,
                        timestamp_seconds=spot.timestamp_seconds,
                        size=os.path.getsize(local_frame_path),
                    )
                )
        except subprocess.CalledProcessError as error:
            stderr = subprocess_error_message(error)
            raise RuntimeError(f"ffmpeg failed: {stderr}") from error

    return ExtractFramesResponse(frames=result_uris, metadata=metadata)
