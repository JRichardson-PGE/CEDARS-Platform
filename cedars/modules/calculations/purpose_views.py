"""The run purposes pages (Reference data, Run purposes): the list and each purpose's versions for everyone signed in; adding and
changing one for CPUC system administrators."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from cedars.core.templatetags.ui import date_words
from cedars.services.accounts.service import AccessDenied

from . import purposes, service
from .forms import RunPurposeForm, purpose_initial
from .models import Run, RunPurpose


def _status(p: RunPurpose, today) -> str:
    if p.offered_from and today < p.offered_from:
        return f"Offered from {date_words(p.offered_from)}"
    if p.offered_until and p.offered_until < today:
        return "No longer offered"
    if p.offered_until:
        return f"Offered through {date_words(p.offered_until)}"
    return "Offered"


@login_required
def purposes_list(request):
    today = timezone.localdate()
    runs = dict(
        Run.objects.filter(purpose_version__isnull=False)
        .values_list("purpose_version__purpose")
        .annotate(n=Count("pk"))
        .values_list("purpose_version__purpose", "n")
    )
    rows = []
    for p in RunPurpose.objects.prefetch_related("versions").order_by("position", "name"):
        v = p.current
        st = purposes.full(v.settings if v else {})
        rows.append(
            {
                "purpose": p,
                "version": v,
                "status": _status(p, today),
                "acc": purposes.value_words("acc_version", st["acc_version"]),
                "market_effects": purposes.value_words("market_effects", st["market_effects"]),
                "checks": purposes.value_words("filing_validation", st["filing_validation"]),
                "statewide": purposes.value_words("allocate_statewide", st["allocate_statewide"]),
                "runs": runs.get(p.pk, 0),
            }
        )
    return render(request, "calculations/purposes.html", {"rows": rows, "manager": purposes.can_manage(request.user)})


@login_required
def purpose(request, key):
    p = get_object_or_404(RunPurpose, key=key)
    versions = []
    for v in p.versions.select_related("created_by").order_by("-number"):
        versions.append({"version": v, "settings": purposes.described(v), "runs": v.runs.count()})
    return render(
        request,
        "calculations/purpose.html",
        {
            "purpose": p,
            "versions": versions,
            "status": _status(p, timezone.localdate()),
            "manager": purposes.can_manage(request.user),
            "filing": purposes.filing_words(p),
        },
    )


@login_required
def purpose_edit(request, key=None):
    """Add a purpose (no key), or change one: its settings make a new version when they differ from the current one's."""
    if not purposes.can_manage(request.user):
        raise Http404
    p = get_object_or_404(RunPurpose, key=key) if key else None
    releases = list(service.releases())
    form = RunPurposeForm(
        request.POST or None,
        adding=p is None,
        correcting=p is not None and p.past_due,
        releases=releases,
        initial=purpose_initial(p) if p else {"position": 100, "include_societal": True},
    )
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            if p is None:
                p = purposes.add_purpose(request.user, key=d["key"], settings=form.settings(), reason=d["reason"], **form.details())
                messages.success(request, f"{p.name} is added, at version 1.")
            else:
                v = purposes.change_purpose(request.user, p, settings=form.settings(), reason=d["reason"], **form.details())
                fix = " (a correction after its filing was due)" if v is not None and v.after_due else ""
                messages.success(request, f"{p.name} is now at version {v.number}{fix}." if v else f"{p.name}'s details are changed.")
        except AccessDenied as e:
            form.add_error(None, str(e))
        else:
            return redirect("calculations:purpose", key=p.key)
    return render(request, "calculations/purpose_edit.html", {"form": form, "purpose": p})
