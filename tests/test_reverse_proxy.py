"""The addresses that a reverse proxy reports are only believed if TRUSTED_PROXIES contains the proxy."""

import re

import httpx
import pytest

from app.core.config import get_settings
from tests.conftest import REPO
from tests.support import checked, log_in
from tests.test_logging import google, start  # noqa: F401, fixtures
from tests.test_settings import GOOD_KEY, PREPARE_DATABASE, _run
from tests.test_upload_limits import _wait_until

VISITOR = "198.51.100.1"


@pytest.fixture
def seen_address(anonymous, monkeypatch, caplog):
    """Call it with TRUSTED_PROXIES and the X-Forwarded-For headers of a request, to get the address that is logged."""

    def send(proxies, *forwarded_for):
        monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", proxies)
        caplog.clear()
        headers = [("X-Forwarded-For", value) for value in forwarded_for]
        login = {"username": "admin", "password": "wrong"}
        assert anonymous.post("/api/user/login", data=login, headers=headers).status_code == 400
        (address,) = re.findall(r"login attempt from (\S+) for", caplog.text)
        return address

    return send


@pytest.mark.parametrize(
    ("proxies", "forwarded_for", "address"),
    [
        # Nothing is believed unless the request comes from a trusted address, which is always 127.0.0.1 here
        ("", [VISITOR], "127.0.0.1"),
        ("192.0.2.1", [VISITOR], "127.0.0.1"),
        ("127.0.0.0/30,2001:db8::/32", [VISITOR], VISITOR),
        ("127.0.0.1", [f"192.0.2.99 , {VISITOR}"], VISITOR),
        ("127.0.0.1", ["2001:db8::1"], "2001:db8::1"),
        ("127.0.0.1", [f"::ffff:{VISITOR}"], VISITOR),
        # What the visitor sent comes before what the proxy adds
        ("127.0.0.1", [f"192.0.2.99, {VISITOR}"], VISITOR),
        ("127.0.0.1", ["192.0.2.99", VISITOR], VISITOR),
        ("127.0.0.1", [f"made-up, {VISITOR}"], VISITOR),
        # Two proxies
        ("127.0.0.1, 10.0.0.0/8", [f"192.0.2.99, {VISITOR}, 10.1.2.3"], VISITOR),
        ("127.0.0.1", [f"{VISITOR}, 10.1.2.3"], "10.1.2.3"),
        # Without a usable address, the last one that is known counts
        ("127.0.0.1", [""], "127.0.0.1"),
        ("127.0.0.1", ["unknown"], "127.0.0.1"),
        ("127.0.0.1, 10.0.0.0/8", ["made-up, 10.1.2.3"], "10.1.2.3"),
        ("127.0.0.1, 10.0.0.0/8", ["10.1.2.4, 10.1.2.3"], "10.1.2.4"),
    ],
)
def test_the_address_of_the_visitor(seen_address, proxies, forwarded_for, address):
    assert seen_address(proxies, *forwarded_for) == address


@pytest.mark.parametrize("proxies", ["", '""', " ", "192.0.2.1", '"192.0.2.0/24, 2001:db8::1,"'])
def test_headers_from_elsewhere_are_ignored_with_one_hint(start, proxies):  # noqa: F811
    processes = start(TRUSTED_PROXIES=proxies)
    url = processes.web_app()
    checked(httpx.get(f"{url}/health"))
    assert "TRUSTED_PROXIES" not in processes.log
    for _ in range(3):
        headers = {"X-Forwarded-For": VISITOR, "X-Forwarded-Proto": "https"}
        answer = httpx.post(f"{url}/api/user/login", data={"username": "admin", "password": "wrong"}, headers=headers)
        assert answer.status_code == 400
    _wait_until(lambda: processes.log.count('"POST /api/user/login HTTP/1.1" 400') == 3)
    assert processes.log.count("Ignored the X-Forwarded headers in a request from 127.0.0.1") == 1
    assert processes.log.count("isn't in TRUSTED_PROXIES") == 1
    assert VISITOR not in processes.log


def test_the_servers_own_log_shows_the_visitor_too(start):  # noqa: F811
    processes = start(TRUSTED_PROXIES="127.0.0.1")
    checked(httpx.get(f"{processes.web_app()}/health", headers={"X-Forwarded-For": VISITOR}))
    _wait_until(lambda: "GET /health" in processes.log)
    assert f'uvicorn.access: {VISITOR}:0 - "GET /health HTTP/1.1" 200' in processes.log
    assert "TRUSTED_PROXIES" not in processes.log


def test_only_the_app_itself_reads_the_headers():
    """The server would otherwise believe them from 127.0.0.1, whatever TRUSTED_PROXIES is."""
    assert "--no-proxy-headers" in (REPO / "entrypoint.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize("proxies", ["nginx", "*", "172.18.0.1/16", "172.18.0.2 172.18.0.3", "172.18.0.2:80", "1.2.3"])
def test_a_mistake_in_the_list_stops_the_web_app(tmp_path, proxies):
    result = _run("import app.main", tmp_path, SECRET_KEY=GOOD_KEY, TRUSTED_PROXIES=proxies)
    assert result.returncode == 1
    (problem,) = re.findall("The app did not start, because TRUSTED_PROXIES is wrong: (.*)", result.stderr)
    assert proxies in problem
    assert "such as 172.18.0.2 or 172.18.0.0/16" in result.stderr
    assert "Traceback" not in result.stderr


def test_the_worker_does_not_need_the_list(tmp_path):
    result = _run(PREPARE_DATABASE, tmp_path, TRUSTED_PROXIES="nginx")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("headers", [{"X-Forwarded-Proto": "ftp"}, {"X-Forwarded-Proto": ""}, {"Forwarded": "proto=https"}])
def test_only_a_clear_answer_counts_as_https(anonymous, monkeypatch, headers):
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXIES", "127.0.0.1")
    anonymous.headers.update(headers)
    assert "secure" not in checked(log_in(anonymous, "admin", "admin")).headers["set-cookie"].lower()
