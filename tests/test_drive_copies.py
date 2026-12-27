"""Connecting Google Drive with two copies of the web app, which only share their database, as in Docker Swarm."""

from concurrent.futures import ThreadPoolExecutor

import httpx

from tests.support import answer_from_google, checked, get_json
from tests.test_connecting_drive import _come_back, _result, _start
from tests.test_interrupted_syncs import google, start, temporary_folder, web_apps  # noqa: F401, fixtures


def _connection(client):
    status = get_json(client, "/api/auth/status")
    return status["connected"], status["problem"]


def test_an_attempt_can_move_to_another_copy_but_works_only_once(web_apps, google):  # noqa: F811
    cookies = dict(web_apps[0].client.cookies)
    first, second = [httpx.Client(base_url=copy.client.base_url, cookies=cookies, timeout=30) for copy in web_apps]
    checked(first.post("/api/auth/disconnect"))
    assert _connection(second) == (False, None)

    url = _start(first)
    second.cookies.update(first.cookies)
    assert _come_back(second, url) == "success"
    assert _come_back(first, url) == "expired"
    assert _connection(first) == _connection(second) == (True, None)

    google.requests.clear()
    path = answer_from_google(_start(first))
    second.cookies.update(first.cookies)
    with ThreadPoolExecutor(2) as pool:
        results = pool.map(lambda client: _result(client.get(path)), (first, second))
        assert sorted(results) == ["expired", "success"]
    assert google.requests == ["token"]
