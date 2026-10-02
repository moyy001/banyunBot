from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from relay.detectors import DetectionPipeline
from relay.domain import DetectionHit, MediaRef, SourceMessage
from relay.telegram_gateway import TelethonGateway


@pytest.mark.asyncio
async def test_snapshot_image_reaches_detection_without_telegram_download(tmp_path) -> None:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    image_bytes = buffer.getvalue()
    path = tmp_path / "snapshot.png"
    path.write_bytes(image_bytes)
    message = SourceMessage(
        -1001, 1, datetime.now(UTC), media=MediaRef("snapshot", str(path), "image/png")
    )
    gateway = TelethonGateway.__new__(TelethonGateway)
    gateway.client = AsyncMock()

    class Detector:
        name = "qr"

        async def detect(self, message, image_bytes, rules):
            with Image.open(BytesIO(image_bytes)) as image:
                assert image.size == (8, 8)
            return [DetectionHit(self.name, rules[0], "detected", message.message_id)]

    data = await gateway.read_media_bytes(message)
    hits = await DetectionPipeline([Detector()]).inspect(message, data, {"qr": ["*"]})
    assert data == image_bytes
    assert len(hits) == 1
    gateway.client.download_media.assert_not_called()


@pytest.mark.asyncio
async def test_missing_snapshot_is_reported_instead_of_downloaded(tmp_path) -> None:
    gateway = TelethonGateway.__new__(TelethonGateway)
    gateway.client = AsyncMock()
    message = SourceMessage(
        -1001, 1, datetime.now(UTC), media=MediaRef("snapshot", str(tmp_path / "missing.png"))
    )
    with pytest.raises(FileNotFoundError):
        await gateway.read_media_bytes(message)
    gateway.client.download_media.assert_not_called()
