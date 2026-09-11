from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image

from relay.contracts import Detector
from relay.domain import DetectionHit, SourceMessage


def _matches(text: str, pattern: str) -> bool:
    return re.search(re.escape(pattern), text, re.IGNORECASE) is not None


class OcrDetector:
    name = "ocr"

    def __init__(self, language: str = "eng") -> None:
        self.language = language

    async def detect(
        self, message: SourceMessage, image_bytes: bytes, rules: Sequence[str]
    ) -> list[DetectionHit]:
        import pytesseract

        def recognize() -> str:
            with Image.open(BytesIO(image_bytes)) as image:
                return str(pytesseract.image_to_string(image.convert("RGB"), lang=self.language))

        text = await asyncio.to_thread(recognize)
        return [
            DetectionHit(self.name, rule, f"OCR 命中: {rule}", message.message_id)
            for rule in rules
            if _matches(text, rule)
        ]


class QrDetector:
    name = "qr"

    async def detect(
        self, message: SourceMessage, image_bytes: bytes, rules: Sequence[str]
    ) -> list[DetectionHit]:
        from pyzbar.pyzbar import decode

        def scan() -> list[str]:
            with Image.open(BytesIO(image_bytes)) as image:
                return [item.data.decode("utf-8", errors="replace") for item in decode(image)]

        values = await asyncio.to_thread(scan)
        hits: list[DetectionHit] = []
        for value in values:
            matching = [rule for rule in rules if rule in ("*", "<any>") or _matches(value, rule)]
            # An empty QR rule list means "alert on any QR".
            if not rules:
                matching = ["<any-qr>"]
            hits.extend(
                DetectionHit(self.name, rule, f"二维码内容: {value[:500]}", message.message_id)
                for rule in matching
            )
        return hits


@dataclass(slots=True, frozen=True)
class LogoTemplate:
    name: str
    image_bytes: bytes
    minimum_matches: int = 12


class LogoDetector:
    """ORB template matcher for configured logos/patterns.

    V1 may replace this adapter with an ONNX embedding model without changing the pipeline.
    """

    name = "logo"

    async def detect(
        self, message: SourceMessage, image_bytes: bytes, rules: Sequence[str]
    ) -> list[DetectionHit]:
        return await asyncio.to_thread(self._detect_sync, message, image_bytes, rules)

    def _detect_sync(
        self, message: SourceMessage, image_bytes: bytes, rules: Sequence[str]
    ) -> list[DetectionHit]:
        import cv2
        import numpy as np

        query = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if query is None:
            return []
        orb = cv2.ORB_create(nfeatures=1000)  # type: ignore[attr-defined]
        _, query_desc = orb.detectAndCompute(query, None)
        if query_desc is None:
            return []

        hits: list[DetectionHit] = []
        for rule in rules:
            template_path = Path(rule)
            if not template_path.is_file():
                continue
            template = LogoTemplate(template_path.stem, template_path.read_bytes())
            reference = cv2.imdecode(
                np.frombuffer(template.image_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE
            )
            if reference is None:
                continue
            _, reference_desc = orb.detectAndCompute(reference, None)
            if reference_desc is None:
                continue
            matches = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True).match(
                reference_desc, query_desc
            )
            good = [match for match in matches if match.distance < 55]
            if len(good) >= template.minimum_matches:
                hits.append(
                    DetectionHit(
                        self.name,
                        template.name,
                        f"Logo 特征匹配点: {len(good)}",
                        message.message_id,
                    )
                )
        return hits


class DetectionPipeline:
    def __init__(self, detectors: Sequence[Detector]) -> None:
        self.detectors = {detector.name: detector for detector in detectors}

    async def inspect(
        self,
        message: SourceMessage,
        image_bytes: bytes,
        rules: Mapping[str, Sequence[str]],
    ) -> list[DetectionHit]:
        hits: list[DetectionHit] = []
        for name, detector_rules in rules.items():
            detector = self.detectors.get(name)
            if detector is None:
                continue
            hits.extend(await detector.detect(message, image_bytes, detector_rules))
        return hits
