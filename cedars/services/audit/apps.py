from django.apps import AppConfig


class AuditConfig(AppConfig):
    name = "cedars.services.audit"
    label = "audit"
    verbose_name = "Audit and change log"

    def ready(self):
        from cedars.services.retention.service import register_purger

        from . import signals  # noqa: F401 - sign-ins, sign-outs and failed sign-ins
        from .service import expired_page_views

        register_purger("page_view", expired_page_views)
