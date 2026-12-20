import hashlib
import logging
from ipaddress import ip_address

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from redis.exceptions import RedisError
from rest_framework.exceptions import APIException
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle, UserRateThrottle

logger = logging.getLogger(__name__)


def trusted_client_ip(request):
    remote_addr = request.META.get("REMOTE_ADDR", "")
    try:
        remote_ip = ip_address(remote_addr)
    except ValueError:
        return remote_addr or "unknown"

    if any(remote_ip in network for network in settings.TRUSTED_PROXY_NETWORKS):
        forwarded_ip = request.META.get("HTTP_CF_CONNECTING_IP", "").strip()
        try:
            return str(ip_address(forwarded_ip))
        except ValueError:
            pass

    return str(remote_ip)


class ThrottleCacheUnavailable(APIException):
    status_code = 503
    default_detail = "Request rate limiting is temporarily unavailable."
    default_code = "rate_limit_unavailable"


class RedisThrottleMixin:
    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except RedisError as exc:
            logger.exception("Redis unavailable while enforcing API rate limits.")
            raise ThrottleCacheUnavailable() from exc


class TrustedProxyIdentMixin:
    def get_ident(self, request):
        return trusted_client_ip(request)


class TrustedClientAnonRateThrottle(
    RedisThrottleMixin,
    TrustedProxyIdentMixin,
    AnonRateThrottle,
):
    pass


class SharedUserRateThrottle(RedisThrottleMixin, UserRateThrottle):
    pass


class TrustedClientScopedRateThrottle(
    RedisThrottleMixin,
    TrustedProxyIdentMixin,
    ScopedRateThrottle,
):
    pass


class ApiRequestRateLimitMiddleware:
    requests_per_minute = 300
    window_seconds = 60

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith("/api/"):
            return self.get_response(request)

        identity = trusted_client_ip(request)
        identity_hash = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        key = f"api-ip-rate:{identity_hash}"
        try:
            if cache.add(key, 1, timeout=self.window_seconds):
                request_count = 1
            else:
                try:
                    request_count = cache.incr(key)
                except ValueError:
                    cache.set(key, 1, timeout=self.window_seconds)
                    request_count = 1
        except RedisError as exc:
            logger.exception("Redis unavailable while enforcing API request limits.")
            response = JsonResponse(
                {"detail": "Request rate limiting is temporarily unavailable."},
                status=503,
            )
            response["Retry-After"] = str(self.window_seconds)
            return response

        if request_count > self.requests_per_minute:
            response = JsonResponse(
                {
                    "detail": (
                        "Request was throttled. Expected at most "
                        f"{self.requests_per_minute} requests per minute."
                    )
                },
                status=429,
            )
            response["Retry-After"] = str(self.window_seconds)
            return response

        return self.get_response(request)
