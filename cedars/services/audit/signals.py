"""Sign-ins, sign-outs and failed sign-ins in the audit trail, for every account (Django's authentication signals, which allauth's sign-in
and sign-out send too): who signed in and when, so a CPUC system administrator can see which accounts are used. A failed sign-in names
the address that was typed, never the password; it names the account too when the address is one."""

from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.dispatch import receiver

SIGNED_IN, SIGNED_OUT, SIGN_IN_FAILED = "user.signed_in", "user.signed_out", "user.sign_in_failed"


def _how(request) -> dict:
    if request is None:
        return {}
    agent = request.headers.get("User-Agent", "")[:200]
    return {"browser": agent} if agent else {}


@receiver(user_logged_in, dispatch_uid="audit_signed_in")
def signed_in(sender, request, user, **kwargs):
    from .service import record

    record(SIGNED_IN, obj=user, actor=user, object_repr=user.email, after=_how(request) or None)


@receiver(user_logged_out, dispatch_uid="audit_signed_out")
def signed_out(sender, request, user, **kwargs):
    if user is None:  # signing out of a session that was not signed in
        return
    from .service import record

    record(SIGNED_OUT, obj=user, actor=user, object_repr=user.email)


@receiver(user_login_failed, dispatch_uid="audit_sign_in_failed")
def sign_in_failed(sender, credentials, request=None, **kwargs):
    from django.contrib.auth import get_user_model

    from .service import record

    typed = str(credentials.get("email") or credentials.get("username") or credentials.get("login") or "").strip()[:254]
    user = get_user_model().objects.filter(email__iexact=typed).first() if typed else None
    record(
        SIGN_IN_FAILED,
        actor=user,
        actor_label=typed or "unknown",
        object_type="accounts.user" if user else "",
        object_id=str(user.pk) if user else "",
        object_repr=typed,
        after=_how(request) or None,
    )
