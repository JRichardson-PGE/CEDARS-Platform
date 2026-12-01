import logging
import uuid

from django.conf import settings

from .context import acting_as

logger = logging.getLogger(__name__)


class AuditContextMiddleware:
    """Sets the audit actor for the request: the signed-in user, their active organization and their session's assurance.
    Runs after authentication and after accounts.middleware.ActiveOrganisationMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user if getattr(request, "user", None) is not None and request.user.is_authenticated else None
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        with acting_as(user, getattr(request, "organisation", None), getattr(request, "assurance", ""), request_id):
            response = self.get_response(request)
        response.setdefault("X-Request-Id", request_id)
        return response


class PageViewMiddleware:
    """Records each page a signed-in account opens (a PageView), with the organization it was acting for, where CEDARS_PAGE_VIEWS is on.
    A page is a GET a browser asked for as a page (Accept: text/html), as SessionTimeoutMiddleware counts use, so a page's own background
    requests are left out. Runs after AuditContextMiddleware. Writing the row never stops the page."""

    SKIP = ("/static/", "/healthz", "/favicon")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if getattr(settings, "CEDARS_PAGE_VIEWS", False) and self._is_page(request):
            try:
                from django.db import transaction

                from .models import PageView

                match = getattr(request, "resolver_match", None)
                with transaction.atomic():  # a savepoint: a failed write leaves any enclosing transaction usable
                    PageView.objects.create(
                        user=request.user,
                        organisation=getattr(request, "organisation", None),
                        community=bool(getattr(request, "community_view", False)),
                        path=request.path[:300],
                        view_name=(match.view_name if match else "")[:120],
                        status=response.status_code,
                    )
            except Exception:  # noqa: BLE001 - a page view is never worth a failed page
                logger.exception("could not record a page view")
        return response

    def _is_page(self, request) -> bool:
        user = getattr(request, "user", None)
        return (
            request.method == "GET"
            and user is not None
            and user.is_authenticated
            and "text/html" in request.headers.get("Accept", "")
            and not request.path.startswith(self.SKIP)
        )
