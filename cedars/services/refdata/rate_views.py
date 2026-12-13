"""Retail rates pages: every utility's rate set per ACC, one set's versions, and uploading a new version (rates.py)."""

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from cedars.services.accounts import permissions as perms
from cedars.services.accounts.models import Organisation
from cedars.services.accounts.service import AccessDenied

from . import rates
from .models import RateSet, RateSetVersion

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class UploadForm(forms.Form):
    file = forms.FileField(
        label="Rates file",
        help_text="The template workbook (ElectricRates, GasRates, ElectricMapping, GasMapping), CET's own CSV exports in a zip, "
        "or one table. A table the file leaves out is kept from the version in force.",
    )
    reason = forms.CharField(label="Reason", max_length=500, help_text="What this version changes, e.g. the source of the new rates")
    in_force_from = forms.DateField(
        label="In force from (optional)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text="Blank: from the day it is published. A later day lets you publish ahead: runs before then keep the version in "
        "force now.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].help_text += f" At most {settings.RETAIL_RATES_MAX_MB} MB."


def _utility(code: str) -> Organisation:
    org = Organisation.objects.filter(code=code.upper()).first()
    if org is None or org.code not in rates.UTILITIES:
        raise Http404
    return org


def _set(code: str, acc: int):
    org = _utility(code)
    if acc not in rates.acc_years():
        raise Http404
    return org, RateSet.objects.filter(organization=org, acc_year=acc).first()


@login_required
def index(request):
    rows = rates.grid(request.user)
    return render(
        request,
        "refdata/rates.html",
        {
            "rows": rows,
            "years": rates.acc_years(),
            "manage": perms.label(perms.RATES_MANAGE),
            "publish": perms.label(perms.RATES_PUBLISH),
            "stand_ins": rates.NOT_KEPT,
        },
    )


@login_required
def rate_set(request, code, acc):
    org, s = _set(code, acc)
    own = rates.sees_drafts(request.user, org)
    if request.method == "POST":
        v = get_object_or_404(RateSetVersion, pk=request.POST.get("version"), rate_set__organization=org, rate_set__acc_year=acc)
        action, reason = request.POST.get("action"), request.POST.get("reason", "")
        try:
            if action == "publish":
                v = rates.publish(request.user, v)
                d = rates.starts(v)
                messages.success(request, f"Version {v.number} published. Runs on the {acc} ACC use it from {d.month}/{d.day}/{d.year}.")
            elif action == "discard":
                rates.discard(request.user, v, reason)
                messages.success(request, f"Draft version {v.number} discarded.")
            elif action == "withdraw":
                rates.withdraw(request.user, v, reason)
                messages.success(request, f"Version {v.number} withdrawn. Runs that used it still name it.")
            else:
                raise Http404
        except AccessDenied as e:
            messages.error(request, str(e))
        return redirect("refdata:rate_set", code=org.code, acc=acc)
    versions = []
    now = later = None
    if s is not None:
        now = rates.in_force(org, acc)
        later = rates.in_force(org, acc, include_future=True)
        later = later if later is not None and later != now else None
        qs = s.versions.select_related("created_by", "published_by", "withdrawn_by").order_by("-number")
        if not own:
            qs = qs.exclude(status=RateSetVersion.Status.DRAFT)
        versions = list(qs)
    shown = now or later
    drafts = [v for v in versions if v.status == RateSetVersion.Status.DRAFT]
    newest_draft = drafts[0] if drafts else None
    compared = newest_draft or shown
    base = rates.previous(compared) if compared else None
    changes = rates.compare(compared, base) if compared else []
    top = max((abs(c["change"]) for c in changes), default=0) or 1
    for c in changes:
        c["width"] = round(abs(c["change"]) / top * 100)
        c["pct"] = f"{c['change']:+.1%}"
    for v in versions:
        v.lines = [
            f"{rates.TABLES[k][2].capitalize()}: {t['rows']:,} rows"
            + (f", {t['schedules']} schedules, {t['first']}-{t['last']}" if t.get("schedules") else "")
            for k, t in v.summary.items()
            if k in rates.TABLES
        ]
    return render(
        request,
        "refdata/rate_set.html",
        {
            "org": org,
            "acc": acc,
            "set": s,
            "now": now,
            "later": later,
            "versions": versions,
            "newest_draft": newest_draft,
            "compared": compared,
            "base": base,
            "changes": changes,
            "can_manage": rates.can_manage(request.user, org),
            "can_publish": rates.can_publish(request.user, org),
            "can_withdraw": rates.can_withdraw(request.user),
            "not_kept": rates.NOT_KEPT.get(org.code),
            "publish": perms.label(perms.RATES_PUBLISH),
            "now_starts": rates.starts(now) if now else None,
        },
    )


@login_required
def upload(request, code, acc):
    org, s = _set(code, acc)
    if not rates.can_manage(request.user, org):
        raise Http404
    form = UploadForm(request.POST or None, request.FILES or None)
    checks = []
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        f = d["file"]
        try:
            v = rates.upload(request.user, org, acc, f.read(), f.name, reason=d["reason"], in_force_from=d["in_force_from"])
        except rates.RateError as e:
            messages.error(request, str(e))
            checks = e.checks
        except AccessDenied as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"Version {v.number} saved as a draft. Check it below, then publish it.")
            return redirect(reverse("refdata:rate_set", kwargs={"code": org.code, "acc": acc}) + "#versions-h")
    return render(
        request,
        "refdata/rate_upload.html",
        {
            "org": org,
            "acc": acc,
            "set": s,
            "form": form,
            "checks": checks,
            "now": rates.in_force(org, acc),
            "not_kept": rates.NOT_KEPT.get(org.code),
        },
    )


@login_required
def version_file(request, code, acc, number):
    org, s = _set(code, acc)
    v = get_object_or_404(RateSetVersion, rate_set=s, number=number)
    if v.status == RateSetVersion.Status.DRAFT and not rates.sees_drafts(request.user, org):
        raise Http404
    response = HttpResponse(rates.workbook(v), content_type=XLSX)
    response["Content-Disposition"] = f'attachment; filename="{org.code}_{acc}_ACC_rates_v{v.number}.xlsx"'
    return response


@login_required
def template(request, code, acc):
    """The rates in force as a workbook to edit (a set with no version: the sheets' headers only)."""
    org, _s = _set(code, acc)
    v = rates.in_force(org, acc, include_future=True)
    response = HttpResponse(rates.workbook(v, org, acc), content_type=XLSX)
    response["Content-Disposition"] = f'attachment; filename="{org.code}_{acc}_ACC_rates_template.xlsx"'
    return response
