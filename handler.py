import runpod
from pydantic import ValidationError

from main import ExtractFramesRequest, process_extract_frames_request


def handler(job: dict) -> dict:
    try:
        request = ExtractFramesRequest.model_validate(job.get("input") or {})
        return process_extract_frames_request(request).model_dump(by_alias=True)
    except ValidationError as error:
        raise ValueError(error.json()) from error


runpod.serverless.start({"handler": handler})
