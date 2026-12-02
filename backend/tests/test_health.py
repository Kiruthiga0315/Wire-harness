import asyncio

import httpx

from app.main import app


def test_health_endpoint() -> None:
    async def request_health() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/health")

    response = asyncio.run(request_health())

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "healthy"
    assert payload["database"] == "connected"
    assert payload["camera_mode"] == "UNAVAILABLE"
    assert payload["production_release_eligible"] is False


def test_demo_image_endpoint_preserves_source_bytes_and_media_type() -> None:
    async def request_demo_image() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/test-images/harness_sample_01.jpeg")

    response = asyncio.run(request_demo_image())

    assert response.status_code == 200
    from app.services.active_image_service import resolve_demo_image
    fixture = resolve_demo_image()
    assert fixture is not None
    mime = "image/png" if fixture.suffix == ".png" else "image/jpeg"
    assert response.headers["content-type"] == mime
    assert response.headers["x-image-source"].endswith("/" + fixture.name)
    assert response.content == fixture.read_bytes()
