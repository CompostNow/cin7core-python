import os

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import errors
from .endpoints import Sale, Webhook


# (connect, read) seconds
DEFAULT_TIMEOUT = (5, 30)

# Connection failures are retried for every method since the request never
# reached the server. Rate limiting (429) and transient server errors are only
# retried for idempotent methods so a POST/PUT is never applied twice.
DEFAULT_RETRY = Retry(
    total=4,
    connect=4,
    read=2,
    status=4,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({"GET", "HEAD", "DELETE"}),
    backoff_factor=1,  # 0s, 2s, 4s, 8s
    respect_retry_after_header=True,
    raise_on_status=False,  # Return the final response so endpoint errors are raised
)


class Cin7Core(object):
    def __init__(
        self,
        api_url=None,
        account_id=None,
        app_key=None,
        timeout=DEFAULT_TIMEOUT,
        retry=DEFAULT_RETRY,
    ):
        self.api_url = (
            api_url
            or os.environ.get(
                "CIN7CORE_API_URL", "https://inventory.dearsystems.com/ExternalApi/v2"
            )
        ).rstrip("/")

        self.account_id = account_id or os.environ.get("CIN7CORE_ACCOUNT_ID")
        self.app_key = app_key or os.environ.get("CIN7CORE_APP_KEY")

        if not self.account_id:
            raise errors.AuthenticationError(
                "No Cin7 Core API account id. Pass it into client constructor or "
                "set env var CIN7CORE_ACCOUNT_ID"
            )
        if not self.app_key:
            raise errors.AuthenticationError(
                "No Cin7 Core API app key. Pass it into client constructor or "
                "set env var CIN7CORE_APP_KEY"
            )

        self.headers = {
            "Content-Type": "application/json",
            "api-auth-accountid": self.account_id,
            "api-auth-applicationkey": self.app_key,
        }

        self.timeout = timeout

        # Reuse connections across calls and retry transient failures
        self.session = Session()
        self.session.headers.update(self.headers)
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

        # Endpoints
        self.sale = Sale(client=self)
        self.webhook = Webhook(client=self)

    def _request(self, method, resource, data=None, params=None):
        response = self.session.request(
            method,
            self.api_url + "/" + resource,
            json=data,
            params=params,
            timeout=self.timeout,
        )

        if response.status_code == 401:
            raise errors.AuthenticationError(
                message="Authentication failed",
                response=response,
            )

        return response
