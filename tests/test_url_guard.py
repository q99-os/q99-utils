import ipaddress
import socket
from unittest.mock import patch

import pytest

from q99_utils.url_guard import ALLOWED_PRIVATE_RANGES_VAR, checked_address, is_url_safe


def resolving_to(*addresses):
    def fake_getaddrinfo(host, *args, **kwargs):
        results = []
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if ip.version == 6:
                results.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0)))
            else:
                results.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)))
        return results

    return patch("q99_utils.url_guard.socket.getaddrinfo", fake_getaddrinfo)


def test_a_public_host_is_accepted_at_the_address_it_resolved_to():
    with resolving_to("1.1.1.1"):
        address, reason = checked_address("https://api.openai.com/v1")

    assert (address, reason) == ("1.1.1.1", "")


@pytest.mark.parametrize("resolved", [
    "127.0.0.1",
    "::1",
    "::ffff:127.0.0.1",
    "::127.0.0.1",
    "0.0.0.0",
    "224.0.0.1",
])
def test_a_host_on_our_own_machine_is_refused(resolved):
    with resolving_to(resolved):
        safe, reason = is_url_safe("http://sneaky.example.com/v1")

    assert safe is False
    assert reason


@pytest.mark.parametrize("resolved", [
    "169.254.169.254",
    "168.63.129.16",
    "100.100.100.200",
    "fd00:ec2::254",
    "64:ff9b::a9fe:a9fe",
    "::ffff:169.254.169.254",
])
def test_a_cloud_metadata_address_is_refused_however_it_is_written(resolved):
    with resolving_to(resolved):
        safe, reason = is_url_safe("http://metadata.example.com/latest/meta-data/")

    assert safe is False
    assert reason


@pytest.mark.parametrize("resolved", ["10.1.2.3", "172.16.0.9", "192.168.1.10", "fd00::1",
                                      "100.64.0.1", "fec0::1", "198.18.0.1", "240.0.0.1"])
def test_an_address_outside_the_public_internet_is_refused_by_default(resolved):
    with resolving_to(resolved):
        safe, reason = is_url_safe("http://gateway.internal/v1")

    assert safe is False
    assert reason


def test_a_dual_stack_host_on_public_addresses_is_accepted():
    with resolving_to("2606:4700::1111", "1.1.1.1"):
        address, reason = checked_address("https://api.example.com/v1")

    assert (address, reason) == ("1.1.1.1", "")


def test_a_custom_port_does_not_change_the_verdict():
    with resolving_to("1.1.1.1"):
        safe, _ = is_url_safe("https://api.example.com:8443/v1")

    assert safe is True


def test_a_deployment_can_open_the_one_range_a_client_reaches_over_its_vpn():
    with resolving_to("10.20.102.192"):
        opened, _ = is_url_safe("http://gateway.client/v1", allowed_private_ranges=["10.20.0.0/16"])
        elsewhere, _ = is_url_safe("http://gateway.client/v1", allowed_private_ranges=["192.168.0.0/16"])

    assert (opened, elsewhere) == (True, False)


@pytest.mark.parametrize("resolved", ["::ffff:10.20.102.192", "10.20.102.192"])
def test_an_opened_range_covers_the_address_however_it_is_written(resolved):
    with resolving_to(resolved):
        safe, reason = is_url_safe("http://gateway.client/v1", allowed_private_ranges=["10.20.0.0/16"])

    assert (safe, reason) == (True, "")


def test_the_deployment_opens_a_range_through_the_environment(monkeypatch):
    monkeypatch.setenv(ALLOWED_PRIVATE_RANGES_VAR, " 10.20.0.0/16 , 192.168.5.0/24 ")

    with resolving_to("10.20.102.192"):
        opened, _ = is_url_safe("http://gateway.client/v1")
    with resolving_to("10.99.0.1"):
        outside, _ = is_url_safe("http://gateway.client/v1")

    assert (opened, outside) == (True, False)


def test_without_the_environment_variable_no_private_range_is_reached():
    with resolving_to("10.20.102.192"):
        safe, reason = is_url_safe("http://gateway.client/v1")

    assert safe is False
    assert reason


def test_an_allowed_range_never_opens_metadata_or_loopback():
    for resolved in ("169.254.169.254", "127.0.0.1", "168.63.129.16"):
        with resolving_to(resolved):
            safe, _ = is_url_safe("http://gateway.internal/", allowed_private_ranges=["0.0.0.0/0"])

        assert safe is False, resolved


def test_a_malformed_allowed_range_refuses_instead_of_opening_everything():
    with resolving_to("10.1.2.3"):
        safe, reason = is_url_safe("http://gateway.internal/", allowed_private_ranges=["10.0.0.0/8", "nonsense"])

    assert safe is False
    assert "nonsense" in reason


def test_one_bad_address_among_several_refuses_the_host():
    with resolving_to("1.1.1.1", "127.0.0.1"):
        safe, reason = is_url_safe("http://half-internal.example.com/")

    assert safe is False
    assert reason


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://example.com/", "ftp://example.com/"])
def test_only_http_and_https_are_accepted(url):
    safe, reason = is_url_safe(url)

    assert safe is False
    assert "scheme" in reason


def test_a_url_without_a_host_is_refused():
    safe, reason = is_url_safe("http:///v1")

    assert safe is False
    assert reason


def test_a_host_that_does_not_resolve_is_refused():
    with patch("q99_utils.url_guard.socket.getaddrinfo", side_effect=socket.gaierror("no such host")):
        safe, reason = is_url_safe("https://nowhere.invalid/v1")

    assert safe is False
    assert "nowhere.invalid" in reason
