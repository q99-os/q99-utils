import ssl

from q99_utils.environment import SHARED_SSL_CONTEXT
from q99_utils.um_sdk import UserManagerSDK
from q99_utils.wells_sdk import WellsSDK


def _context(sdk):
    return sdk._client._transport._pool._ssl_context


def test_the_clients_built_per_request_share_one_ssl_context():
    clients = [UserManagerSDK(access_token="t"), UserManagerSDK(api_key="k"), WellsSDK(api_key="k")]
    assert all(_context(sdk) is SHARED_SSL_CONTEXT for sdk in clients)


def test_the_shared_context_still_checks_certificates_and_hostnames():
    assert SHARED_SSL_CONTEXT.verify_mode == ssl.CERT_REQUIRED
    assert SHARED_SSL_CONTEXT.check_hostname
