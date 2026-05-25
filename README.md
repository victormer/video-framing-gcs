# Video Frame Extractor Worker

Python serverless worker for extracting still frames from a Google Cloud Storage
video with `ffmpeg`, then uploading the generated images back to GCS.

## Input

RunPod Serverless expects the payload inside `input`:

```json
{
  "input": {
    "uri": "gs://my-bucket/videos/source.mp4",
    "extractionId": "extraction_123",
    "spots": [
      { "id": "intro", "timestampSeconds": 1.5 },
      { "timestampSeconds": 42 }
    ],
    "imageFormat": "jpg",
    "jpegQuality": 2
  }
}
```

The internal worker input is the object inside `input`. `uri` can be
`gs://bucket/path/video.mp4` or
`https://storage.googleapis.com/bucket/path/video.mp4`.

`spots` must contain at least one timestamp. Each spot can include an optional
`id`; if omitted, the worker uses sortable IDs like `000000`, `000001`, etc.
Spot IDs and `extractionId` can only contain letters, numbers, `_`, and `-`.

`imageFormat` defaults to `jpg` and can also be `png`. `jpegQuality` is only
used for JPG output, where `2` is high quality and `31` is low quality.

Optional `outputPrefix` can override where frames are written in the bucket.
Without it, frames are stored beside the source video:

```text
gs://bucket/path/to/frames/{extractionId}/{spotId}.jpg
```

## Output

```json
{
  "frames": [
    "gs://my-bucket/videos/frames/extraction_123/intro.jpg",
    "gs://my-bucket/videos/frames/extraction_123/000001.jpg"
  ],
  "metadata": [
    { "spotId": "intro", "timestampSeconds": 1.5, "size": 12345 },
    { "spotId": "000001", "timestampSeconds": 42, "size": 12345 }
  ]
}
```

In RunPod, this object is returned as the job output.

## How It Works

1. Downloads the source video from GCS to `/tmp`.
2. Probes video duration with `ffprobe`.
3. Validates every requested spot is inside the video duration.
4. Extracts one frame per spot with `ffmpeg`.
5. Uploads each frame to GCS.
6. Returns GCS URIs and metadata for the generated frames.

## Local

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```

Example:

```bash
curl -X POST http://localhost:8080/extract \
  -H 'Content-Type: application/json' \
  -d '{
    "uri": "gs://my-bucket/videos/source.mp4",
    "extractionId": "extraction_123",
    "spots": [
      { "id": "intro", "timestampSeconds": 1.5 },
      { "timestampSeconds": 42 }
    ]
  }'
```

## RunPod Serverless

The `Dockerfile` starts `handler.py`, which uses the native RunPod contract.

Build and push:

```bash
docker build --platform linux/amd64 -t your-docker-user/video-frame-extractor:latest .
docker push your-docker-user/video-frame-extractor:latest
```

In RunPod, configure the `GOOGLE_CREDENTIALS_JSON` secret with the full service
account JSON. The worker also supports `GOOGLE_APPLICATION_CREDENTIALS` if you
prefer mounting a credentials file.

Example request to `/runsync`:

```json
{
  "input": {
    "uri": "https://storage.googleapis.com/my-bucket/videos/source.mp4",
    "extractionId": "extraction_123",
    "spots": [{ "timestampSeconds": 1.5 }]
  }
}
```

## Docker Local

```bash
docker build -t video-frame-extractor .
docker run --rm -e GOOGLE_CREDENTIALS_JSON="$GOOGLE_CREDENTIALS_JSON" video-frame-extractor
```

To test the HTTP API locally, run `uvicorn main:app --host 0.0.0.0 --port 8080`
instead of the RunPod handler.
