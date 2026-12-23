import httpx2
import pytest

from portal_assistant.http_client import HostNotAllowed, build_http_client


def client_with(handler):
    return build_http_client({"app.kolberg.uz"}, transport=httpx2.MockTransport(handler))


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/",
        "https://app.kolberg.uz.example.com/",
        "https://sub.app.kolberg.uz/",
        "http://app.kolberg.uz/",
        "https://app.kolberg.uz:8443/",
        "https://app.kolberg.uz@example.com/",
        "https://127.0.0.1/",
    ],
)
async def test_other_address_is_refused_before_network(url):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx2.Response(200)

    async with client_with(handler) as client:
        with pytest.raises(HostNotAllowed) as error:
            await client.get(url + "secret-path")
    assert seen == []
    assert "secret-path" not in str(error.value)


async def test_allowed_host_passes():
    async with client_with(lambda request: httpx2.Response(200, text="ok")) as client:
        assert (await client.get("https://app.kolberg.uz/mcp")).text == "ok"


async def test_redirect_is_not_followed():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx2.Response(302, headers={"location": "https://app.kolberg.uz/other"})

    async with client_with(handler) as client:
        response = await client.get("https://app.kolberg.uz/mcp")
    assert response.status_code == 302
    assert seen == ["https://app.kolberg.uz/mcp"]


async def test_forced_redirect_cannot_leave_the_list():
    def handler(request):
        return httpx2.Response(302, headers={"location": "https://example.com/"})

    async with client_with(handler) as client:
        with pytest.raises(HostNotAllowed):
            await client.get("https://app.kolberg.uz/mcp", follow_redirects=True)
