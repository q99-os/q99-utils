
import os
import httpx

USER_MANAGER_URL = os.getenv("USER_MANAGER_URL")
WELLS_URL = os.getenv("WELLS_URL")
SHARED_SSL_CONTEXT = httpx.create_ssl_context()
