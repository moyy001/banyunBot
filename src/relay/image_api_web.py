from __future__ import annotations

import asyncio
import base64
import binascii
from io import BytesIO
from typing import Any

from aiohttp import web
from PIL import Image

from relay.image_api import MAX_IMAGE_BYTES, ImageApiService, rule_options
from relay.models import AuditLog, RelayTask


def register_image_api_routes(app: web.Application, service: ImageApiService | None) -> None:
    preview_lock = asyncio.Lock()

    async def configuration(request: web.Request) -> web.Response:
        if service is None:
            return web.json_response(
                {"ok": False, "error": "请重启服务加载图片 API 功能"}, status=503
            )
        try:
            if request.method == "POST":
                payload = await request.json()
                if not isinstance(payload, dict):
                    raise ValueError("图片 API 配置必须为对象")
                result = await service.store.save(payload)
                async with service.database.session() as session:
                    session.add(
                        AuditLog(
                            admin_user_id=0,
                            action="web.image_api_config",
                            object_type="image_api",
                            object_id="global",
                            after=result,
                        )
                    )
            else:
                result = await service.store.status()
            return web.json_response({"ok": True, "config": result})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def preview(request: web.Request) -> web.Response:
        if service is None:
            return web.json_response(
                {"ok": False, "error": "请重启服务加载图片 API 功能"}, status=503
            )
        if preview_lock.locked():
            return web.json_response(
                {"ok": False, "error": "已有图片正在预览，请等待完成"}, status=409
            )
        async with preview_lock:
            try:
                task_id = int(request.match_info["task_id"])
                async with service.database.session() as session:
                    if await session.get(RelayTask, task_id) is None:
                        return web.json_response({"ok": False, "error": "任务不存在"}, status=404)
                payload = await request.json()
                if not isinstance(payload, dict):
                    raise ValueError("图片预览参数无效")
                encoded = payload.get("image", "")
                if not isinstance(encoded, str) or len(encoded) > (MAX_IMAGE_BYTES * 4 // 3 + 8):
                    raise ValueError("预览图片最大 10 MB")
                raw = base64.b64decode(encoded, validate=True)
                if not raw or len(raw) > MAX_IMAGE_BYTES:
                    raise ValueError("预览图片不能为空或超过 10 MB")
                rules: list[dict[str, object]] = await service.rules(task_id)
                if "rule" in payload:
                    value: Any = payload["rule"]
                    if (
                        not isinstance(value, dict)
                        or not isinstance(value.get("pattern"), str)
                        or not value["pattern"].strip()
                    ):
                        raise ValueError("请填写预览图片的匹配文字")
                    if len(value["pattern"]) > 300:
                        raise ValueError("图片预览匹配文字最多 300 字")
                    options = rule_options("ocr", value)
                    if options["action"] == "notify":
                        raise ValueError("请选择替换文字或清除文字水印")
                    rules = [{"pattern": value["pattern"].strip(), **options}]
                result = await service.process(raw, rules, preview=True)
                image = result["image"]
                with Image.open(BytesIO(image)) as decoded:
                    mime_type = Image.MIME.get(decoded.format or "PNG", "image/png")
                return web.json_response(
                    {
                        "ok": True,
                        "edited": result["edited"],
                        "ocr_text": result["ocr_text"],
                        "result_text": result.get("result_text", ""),
                        "matches": result["matches"],
                        "verified": result.get("verified", True),
                        "warning": result.get("warning", ""),
                        "image": base64.b64encode(image).decode(),
                        "mime_type": mime_type,
                    }
                )
            except (ValueError, TypeError, binascii.Error) as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)

    app.router.add_get("/admin/api/image-api/config", configuration)
    app.router.add_post("/admin/api/image-api/config", configuration)
    app.router.add_post("/admin/api/tasks/{task_id}/image-preview", preview)
