from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from cedars.core import engine_docs
from cedars.core import tables as table_sorting
from cedars.services.accounts.service import AccessDenied

from . import changes as changelog
from . import forms, service, value_lists
from . import places as places_of
from .models import CatalogVersion, Code, Field, FieldRename, Usage, ValueList, ValueListVersion

TABLES = {("calculations", "Measure"), ("calculations", "ProgramCost")}


def _version_or_404():
    v = service.current()
    if v is None:
        raise Http404("No dictionary has been published yet.")
    return v


# The two lists' columns: any heading sorts every row the filters keep, before paging (blanks last either way). The Fields tab opens by
# kind, then group, then name; the Platform columns tab by table, then column.
FIELD_COLUMNS = [
    table_sorting.Column("name", "Field", value=lambda f: f.name),
    table_sorting.Column("former", "Previously called", value=lambda f: ", ".join(n for n, _ in f.former)),
    table_sorting.Column("kind", "Kind", value=lambda f: (f.kind, f.group.lower(), f.name.lower())),
    table_sorting.Column("group", "Group", value=lambda f: (f.group.lower(), f.name.lower())),
    table_sorting.Column("used", "Used in", numeric=True, descending_first=True, value=lambda f: len(f.places) or None),
    table_sorting.Column("unit", "Unit", value=lambda f: f.unit),
    table_sorting.Column("definition", "Definition", value=lambda f: f.definition),
    table_sorting.Column("state", "State", value=lambda f: (f.state, f.retired_from or timezone.localdate(), f.name.lower())),
]
COLUMN_COLUMNS = [
    table_sorting.Column("name", "Column", value=lambda f: f.name),
    table_sorting.Column("group", "Table", value=lambda f: (f.group.lower(), f.name.lower())),
    table_sorting.Column("same_as", "Same as", value=lambda f: ", ".join(f.same_as or [])),
    table_sorting.Column("type", "Type", value=lambda f: f.data_type),
    table_sorting.Column("definition", "Definition", value=lambda f: f.definition),
    table_sorting.Column("state", "State", value=lambda f: (f.state, f.retired_from or timezone.localdate(), f.name.lower())),
]
PER_PAGE = 100


def index(request):
    """The data dictionary: every field people file or read, once, with the names it replaced and every place it is used, searchable,
    filtered by kind, group and place, and sorted by any column (?sort=). CPUC staff also have a second tab, the platform's own columns
    (?view=columns), with the field each one stores."""
    v = _version_or_404()
    staff = places_of.sees_columns(request.user)
    # ?kind=record is how links named the platform's columns before they had a tab of their own
    asked = "columns" if request.GET.get("view") == "columns" or request.GET.get("kind") == Field.Kind.RECORD else "fields"
    view = "columns" if asked == "columns" and staff else "fields"
    q = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "")
    state = request.GET.get("state", "")
    group = request.GET.get("group", "")
    place = request.GET.get("place", "")
    fields = Field.objects.filter(version=v).prefetch_related("aliases")
    fields = fields.filter(kind=Field.Kind.RECORD) if view == "columns" else fields.exclude(kind=Field.Kind.RECORD)
    if q:
        fields = fields.filter(Q(name__icontains=q) | Q(definition__icontains=q) | Q(aliases__name__icontains=q)).distinct()
    if view == "fields" and kind in Field.Kind.values and kind != Field.Kind.RECORD:
        fields = fields.filter(kind=kind)
    if group:
        fields = fields.filter(group=group)
    # an upload table's fields ("calculations.Measure"), as the "Before you upload" line under each file control links them: that
    # table's place in the Used in filter
    module, _, table = request.GET.get("table", "").partition(".")
    if table and not place:
        place = places_of.calculation_place(module, table)
    if state == "retired":
        fields = fields.filter(state=Field.State.RETIRED)
    elif state != "all":  # in use, and those retiring later (retired fields stay, shown on request)
        fields = fields.exclude(state=Field.State.RETIRED, retired_from__lte=timezone.localdate())
    rows = list(fields)
    by_place = places_of.places(v) if view == "fields" else {}
    for f in rows:
        f.places = by_place.get(f.name, [])
        f.former = [(a.name, a.system) for a in f.aliases.all()]
    if place and view == "fields":
        rows = [f for f in rows if place in f.places]
    # one row for each output family and, unless a table is chosen, each bookkeeping column many tables share
    if view == "fields":
        rows = places_of.output_families(rows)
    elif not group:
        rows = places_of.bookkeeping_columns(rows)
    columns = COLUMN_COLUMNS if view == "columns" else FIELD_COLUMNS
    sort = table_sorting.sorting(request.GET, columns, "group" if view == "columns" else "kind", drop=("page",))
    rows = sort.rows(rows, columns)
    count = sum(len(r.members) if isinstance(r, places_of.Grouped) else 1 for r in rows)
    page = Paginator(rows, PER_PAGE).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    kinds = [(value, text) for value, text in Field.Kind.choices if value != Field.Kind.RECORD]
    group_kinds = [Field.Kind.RECORD] if view == "columns" else [k for k, _ in kinds]
    return render(
        request,
        "dictionary/index.html",
        {
            "catalog": v,
            "view": view,
            "staff": staff,
            "page": page,
            "sort": sort,
            "q": q,
            "kind": kind,
            "kinds": kinds,
            "group": group,
            "place": place,
            "places": places_of.all_places(by_place) if view == "fields" else [],
            "groups": list(
                Field.objects.filter(version=v, kind__in=group_kinds).order_by("group").values_list("group", flat=True).distinct()
            ),
            "state": state,
            "tables": sorted({(u.module, u.table) for u in Usage.objects.filter(field__version=v)}),
            "query": query.urlencode(),
            "total": count,
            "entries": len(rows),
            "field_count": Field.objects.filter(version=v).exclude(kind=Field.Kind.RECORD).count(),
            "column_count": Field.objects.filter(version=v, kind=Field.Kind.RECORD).count() if staff else 0,
            "today": timezone.localdate(),
            "retired_count": _retired_count(v, view),
        },
    )


def _retired_count(v, view: str) -> int:
    qs = Field.objects.filter(version=v, state=Field.State.RETIRED)
    return qs.filter(kind=Field.Kind.RECORD).count() if view == "columns" else qs.exclude(kind=Field.Kind.RECORD).count()


FIELD_CODES_PER_PAGE = 50


def _field_values(request, f: Field) -> dict | None:
    """The field's value list as shown on its page (the version in force unless another is asked for), or None when it has none."""
    try:
        name = value_lists.list_for_field(f)
        if name is None:
            return None
        return _shown_codes(request, value_lists.get_list(name))
    except (value_lists.ValueListError, value_lists.EngineMissing):
        return None


def _record_table(f: Field) -> dict | None:
    """For a platform record's column: its table (`<app>.<Model>`) and what the table holds. None for the engine's fields."""
    if f.kind != Field.Kind.RECORD or f.name.count(".") != 2:
        return None
    from . import platform

    name = f.name.rsplit(".", 1)[0]
    try:
        return {"name": name, "definition": platform.us(platform.table_definition(name))}
    except LookupError:  # a table a later release dropped: the catalog still describes it
        return {"name": name, "definition": ""}


def detail(request, name):
    v = _version_or_404()
    f = Field.objects.filter(version=v, name=name).prefetch_related("aliases", "usages").first()
    if f is None:  # a name a specification renamed: the field's page under its name now
        former = FieldRename.objects.filter(old_name__iexact=name).last()
        now = former and Field.objects.filter(version=v, identity=former.identity).first()
        if now:
            return redirect("dictionary:field", now.name)
        raise Http404
    staff = places_of.sees_columns(request.user)
    if f.kind == Field.Kind.RECORD and not staff:  # the platform's own columns are for CPUC staff
        raise Http404
    from cedars.services.releases import mandates

    values = _field_values(request, f)
    if values is not None:
        download = _codes_download(request, values)
        if download is not None:
            return download
        values["page"] = Paginator(values.pop("rows"), FIELD_CODES_PER_PAGE).get_page(request.GET.get("page"))
        values["release"] = value_lists.engine_release()
    return render(
        request,
        "dictionary/field.html",
        {
            "catalog": v,
            "f": f,
            "table": _record_table(f),
            "values": values,
            "today": timezone.localdate(),
            "history": changelog.history(f.name),
            "mandates": mandates.for_field(f.name),
            "can_retire": changelog.can_retire(request.user),
            "doc_ref": engine_docs.reference(f.doc_link) if f.doc_link else None,
            "same_as": _same_as(f, v, staff),
            "used_in": places_of.used_in(v, f) if f.kind != Field.Kind.RECORD else [],
        },
    )


def _same_as(f: Field, v, staff: bool = True) -> dict:
    """The fields the column stores (its `same_as`) and the platform columns that store this field, each with whether the catalog has
    it (a name the catalog lacks is shown without a link)."""
    names = list(f.same_as or [])
    known = {x.lower(): x for x in Field.objects.filter(version=v, name__in=names).values_list("name", flat=True)}
    stores = [(n, n.lower() in known) for n in names]
    stored_in = (
        list(Field.objects.filter(version=v, same_as__contains=[f.name]).order_by("name").values_list("name", flat=True)) if staff else []
    )
    return {"stores": stores, "stored_in": stored_in}


# --- retiring a field and the change log


@login_required
def retire(request, name):
    """Retire a field after its usage, audience and regulatory review: a new catalog version with the field marked retired."""
    if not changelog.can_retire(request.user):
        raise PermissionDenied("Only a CPUC system administrator retires a field.")
    v = _version_or_404()
    f = Field.objects.filter(version=v, name=name).prefetch_related("usages").first()
    if f is None:
        raise Http404
    from cedars.services.releases import mandates

    form = forms.RetireForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        c = form.cleaned_data
        try:
            new, _ = changelog.retire(
                request.user,
                f.name,
                retired_from=c["retired_from"],
                reason=c["reason"],
                usage=c["review_usage"],
                audience=c["review_audience"],
                regulatory=c["review_regulatory"],
            )
        except (AccessDenied, changelog.RetirementError) as e:
            form.add_error(None, str(e))
        else:
            messages.success(
                request,
                f"{f.name} is retired from {c['retired_from']:%Y-%m-%d} in catalog version {new.label}. "
                "Announce it in a release note before that day.",
            )
            return redirect("dictionary:field", name=f.name)
    return render(
        request,
        "dictionary/retire.html",
        {"catalog": v, "f": f, "form": form, "held": mandates.requiring_field(f.name)},
    )


@login_required
@require_POST
def reinstate(request, name):
    if not changelog.can_retire(request.user):
        raise PermissionDenied("Only a CPUC system administrator reinstates a field.")
    try:
        new, _ = changelog.reinstate(request.user, name, reason=request.POST.get("reason", ""))
    except (AccessDenied, changelog.RetirementError) as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"{name} is back in use in catalog version {new.label}.")
    return redirect("dictionary:field", name=name)


def changes(request):
    """The specification change log: each catalog version's field changes, and the published value list and rule set versions."""
    from cedars.services.rules.models import RuleSet

    versions = [(c.version, c.previous, c.counts) for c in map(changelog.changes, CatalogVersion.objects.all())]
    lists = ValueListVersion.objects.filter(status="published").select_related("value_list").order_by("-effective_from", "-pk")
    rule_sets = RuleSet.objects.filter(status="published").order_by("-effective_from", "-pk")
    return render(
        request, "dictionary/changes.html", {"versions": versions, "lists": lists, "rule_sets": rule_sets, "current": service.current()}
    )


def changes_csv(request):
    _version_or_404()
    return _download(changelog.log_csv(), "cedars_dictionary_changes.csv", "text/csv; charset=utf-8")


def version_changes(request, pk):
    from cedars.services.releases import mandates

    v = get_object_or_404(CatalogVersion, pk=pk)
    ch = changelog.changes(v)
    return render(
        request,
        "dictionary/version_changes.html",
        {
            "ch": ch,
            "v": v,
            "current": service.current(),
            "mandates": mandates.for_record("catalog", v.pk),
            "first": ch.previous is None,
            "total": v.fields.count(),
        },
    )


def _download(content, filename, content_type):
    r = HttpResponse(content, content_type=content_type)
    r["Content-Disposition"] = f'attachment; filename="{filename}"'
    return r


def catalog_csv(request):
    v = _version_or_404()
    columns = places_of.sees_columns(request.user)
    return _download(service.catalog_csv(v, columns=columns), f"cedars_field_catalog_{v.pk}.csv", "text/csv; charset=utf-8")


def crosswalk_csv(request):
    v = _version_or_404()
    return _download(service.crosswalk_csv(v), f"cedars_field_crosswalk_{v.pk}.csv", "text/csv; charset=utf-8")


def template(request, module, table, fmt):
    v = _version_or_404()
    if (module, table) not in TABLES and not Usage.objects.filter(field__version=v, module=module, table=table).exists():
        raise Http404
    if fmt == "csv":
        return _download(service.template_csv(module, table, v), f"{table}.csv", "text/csv; charset=utf-8")
    if fmt == "xlsx":
        return _download(
            service.template_xlsx(module, table, v), f"{table}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    if fmt == "json":
        return JsonResponse(service.json_schema(module, table, v), json_dumps_params={"indent": 1})
    raise Http404


# --- value lists (code sets), kept by CPUC system administrators as versions


def _shipped_or_empty(name: str) -> list[dict]:
    try:
        return value_lists.shipped(name)
    except (value_lists.EngineMissing, value_lists.ValueListError):
        return []


def lists(request):
    """Every value list the rules and the input editor check against: the version in force, or the engine's list as shipped."""
    try:
        names = value_lists.engine_lists()
        engine = True
    except value_lists.EngineMissing:
        names, engine = [], False
    kept = {vl.name: vl for vl in ValueList.objects.all()}
    rows = []
    for name in sorted(set(names) | set(kept) | set(value_lists.platform_lists())):
        vl = kept.get(name)
        v = value_lists.in_force(vl) if vl else None
        rows.append(
            {
                "name": name,
                "label": vl.label if vl else value_lists.label_for(name),
                "platform": value_lists.is_platform(name),
                "made_for": vl.made_for if vl else "",
                "version": v,
                "codes": v.codes.count() if v else len(_shipped_or_empty(name)),
                "draft": value_lists.draft_of(vl) if vl else None,
                "later": vl.versions.filter(status="published", effective_from__gt=timezone.localdate()).first() if vl else None,
            }
        )
    return render(
        request,
        "dictionary/lists.html",
        {"rows": rows, "engine": engine, "release": value_lists.engine_release(), "can_edit": value_lists.can_edit(request.user)},
    )


def _list_or_404(name: str) -> ValueList:
    try:
        return value_lists.get_list(name)
    except (value_lists.ValueListError, value_lists.EngineMissing) as e:
        raise Http404(str(e)) from e


def _filtered(request, rows):
    """Codes filtered by words, a claim year and active / retired, from the query string."""
    q, year, state = request.GET.get("q", "").strip().lower(), request.GET.get("year", "").strip(), request.GET.get("state", "")
    y = int(year) if year.isdigit() else None

    def active(r):
        if y is None:
            return r["end_year"] is None
        return (r["start_year"] is None or r["start_year"] <= y) and (r["end_year"] is None or r["end_year"] >= y)

    out = [r for r in rows if not q or q in r["code"].lower() or q in (r["description"] or "").lower()]
    if state == "active":
        out = [r for r in out if active(r)]
    elif state == "retired":
        out = [r for r in out if not active(r)]
    query = request.GET.copy()
    query.pop("page", None)
    return out, {"q": request.GET.get("q", ""), "year": year, "state": state, "query": query.urlencode()}


def _code_rows(version) -> list[dict]:
    return [
        {
            "pk": c.pk,
            "code": c.code,
            "description": c.description,
            "start_year": c.start_year,
            "end_year": c.end_year,
            "new": c.added_in_draft,
        }
        for c in version.codes.all()
    ]


def _shown_codes(request, vl: ValueList) -> dict:
    """The codes of the version asked for (`?version=N`, or `shipped` for the engine's list; the version in force when none is), filtered
    by the query string, with the published versions to choose from."""
    versions = list(vl.versions.filter(status="published").order_by("-number"))
    current = value_lists.in_force(vl)
    pick = request.GET.get("version", "")
    shown = next((v for v in versions if str(v.number) == pick), None) if pick and pick != "shipped" else None
    if shown is None and pick != "shipped":
        shown = current
    rows = _code_rows(shown) if shown else [dict(r, pk=None, new=False) for r in _shipped_or_empty(vl.name)]
    rows, filters = _filtered(request, rows)
    return {
        "vl": vl,
        "versions": versions,
        "current": current,
        "shown": shown,
        "rows": rows,
        "total": len(rows),
        "origin": value_lists.origin(vl.name),
        "platform": value_lists.kept_here(vl.name),
        **filters,
    }


def _codes_download(request, codes: dict):
    """The codes shown, as CSV or an accessible workbook, when the query string asks for one (`format=csv` / `format=xlsx`)."""
    fmt = request.GET.get("format")
    if fmt not in ("csv", "xlsx"):
        return None
    vl, shown, rows = codes["vl"], codes["shown"], codes["rows"]
    tag = f"v{shown.number}" if shown else ("first" if codes["platform"] else "shipped")
    filename = f"value_list_{vl.name}_{tag}.{fmt}"
    if fmt == "csv":
        return _download(value_lists.codes_csv(rows), filename, "text/csv; charset=utf-8")
    which = f"version {shown.number}" if shown else f"as in {codes['origin']}"
    content = value_lists.codes_xlsx(rows, title=f"Value list {vl.name}, {which}")
    return _download(content, filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def value_list(request, name):
    """One list: its codes (the version in force, another version, or the engine's list), every version with its date and reason."""
    vl = _list_or_404(name)
    codes = _shown_codes(request, vl)
    download = _codes_download(request, codes)
    if download is not None:
        return download
    shown = codes.pop("shown")
    rows = codes.pop("rows")
    can = value_lists.can_edit(request.user)
    return render(
        request,
        "dictionary/list.html",
        {
            **codes,
            "shown": shown,
            "field_name": value_lists.label_for(vl.name),
            "page": Paginator(rows, 100).get_page(request.GET.get("page")),
            "draft": value_lists.draft_of(vl) if can else None,
            "can_edit": can,
            "release": value_lists.engine_release(),
            "changes": value_lists.changes_in(shown) if shown else None,
            "from_organizations": _organisation_differences(vl),
        },
    )


def _organisation_differences(vl) -> dict | None:
    """For the PA list: how the version in force differs from the organizations (value_lists.organisation_differences)."""
    if vl.name != value_lists.PA_LIST:
        return None
    try:
        return value_lists.organisation_differences()
    except (value_lists.EngineMissing, value_lists.ValueListError):
        return None


@login_required
@require_POST
def follow_organizations(request, name):
    """Open or update the PA list's draft from the organizations."""
    _require_editor(request)
    vl = _list_or_404(name)
    if vl.name != value_lists.PA_LIST:
        raise Http404
    try:
        d = value_lists.follow_organisations(request.user, reason="Drafted from the organizations on the list page.")
    except (AccessDenied, value_lists.ValueListError) as e:
        messages.error(request, str(e))
        return redirect("dictionary:list", name=vl.name)
    if d is None:
        messages.success(request, "The list already matches the organizations: nothing to draft.")
        return redirect("dictionary:list", name=vl.name)
    messages.success(request, f"{d} now follows the organizations. Check it, then publish it with the date it takes effect.")
    return redirect("dictionary:draft", name=vl.name)


def _require_editor(request):
    if not value_lists.can_edit(request.user):
        raise PermissionDenied("Only a CPUC system administrator changes value lists.")


def _draft_or_redirect(request, vl):
    d = value_lists.draft_of(vl)
    if d is None:
        messages.error(request, f"{vl} has no draft: start a new version first.")
    return d


@login_required
@require_POST
def start_version(request, name):
    _require_editor(request)
    vl = _list_or_404(name)
    try:
        d = value_lists.start_draft(request.user, vl)
    except (AccessDenied, value_lists.ValueListError, value_lists.EngineMissing) as e:
        messages.error(request, str(e))
        return redirect("dictionary:list", name=vl.name)
    messages.success(request, f"Started {d}, a copy of {d.based_on}. Change it, then publish it with the date it takes effect.")
    return redirect("dictionary:draft", name=vl.name)


@login_required
def draft(request, name):
    _require_editor(request)
    vl = _list_or_404(name)
    d = _draft_or_redirect(request, vl)
    if d is None:
        return redirect("dictionary:list", name=vl.name)
    rows, filters = _filtered(request, _code_rows(d))
    return render(
        request,
        "dictionary/list_draft.html",
        {
            "vl": vl,
            "draft": d,
            "platform": value_lists.kept_here(vl.name),
            "changes": value_lists.changes_in(d),
            "latest": value_lists.latest_published(vl),
            "page": Paginator(rows, 100).get_page(request.GET.get("page")),
            "total": len(rows),
            "add_form": forms.CodeForm(auto_id="add_%s"),
            "upload_form": forms.UploadForm(auto_id="upload_%s"),
            "publish_form": forms.PublishForm(auto_id="publish_%s"),
            **filters,
        },
    )


def _back_to_draft(vl):
    return redirect("dictionary:draft", name=vl.name)


@login_required
@require_POST
def add_code(request, name):
    _require_editor(request)
    vl = _list_or_404(name)
    d = _draft_or_redirect(request, vl)
    if d is None:
        return redirect("dictionary:list", name=vl.name)
    form = forms.CodeForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Give the code, and years between 1990 and 2100 if any.")
        return _back_to_draft(vl)
    c = form.cleaned_data
    try:
        code = value_lists.add_code(
            request.user, d, c["code"], description=c["description"], start_year=c["start_year"], end_year=c["end_year"], reason=c["reason"]
        )
    except (AccessDenied, value_lists.ValueListError) as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"Added {code.code} to the draft.")
    return _back_to_draft(vl)


@login_required
@require_POST
def upload_codes(request, name):
    _require_editor(request)
    vl = _list_or_404(name)
    d = _draft_or_redirect(request, vl)
    if d is None:
        return redirect("dictionary:list", name=vl.name)
    form = forms.UploadForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "Choose the file and give the reason.")
        return _back_to_draft(vl)
    try:
        out = value_lists.upload_codes(request.user, d, form.cleaned_data["file"].read(), form.cleaned_data["reason"])
    except (AccessDenied, value_lists.ValueListError) as e:
        messages.error(request, f"Nothing was changed: {e}")
    else:
        messages.success(
            request, f"From the file: {out['added']} codes added, {out['changed']} changed, {out['unchanged']} already as given."
        )
    return _back_to_draft(vl)


@login_required
def code(request, name, pk):
    _require_editor(request)
    vl = _list_or_404(name)
    c = get_object_or_404(Code.objects.select_related("version"), pk=pk, version__value_list=vl, version__status="draft")
    carried = not c.added_in_draft
    if request.method == "POST":
        form = forms.ChangeCodeForm(request.POST, carried=carried)
        if form.is_valid():
            v = form.cleaned_data
            changes = {"description": v["description"], "end_year": v["end_year"]}
            if not carried:
                changes["start_year"] = v["start_year"]
            try:
                value_lists.change_code(request.user, c, reason=v["reason"], **changes)
            except (AccessDenied, value_lists.ValueListError) as e:
                form.add_error(None, str(e))
            else:
                messages.success(request, f"Saved {c.code}.")
                return _back_to_draft(vl)
    else:
        form = forms.ChangeCodeForm(
            initial={"description": c.description, "start_year": c.start_year, "end_year": c.end_year}, carried=carried
        )
    return render(request, "dictionary/code.html", {"vl": vl, "c": c, "form": form, "carried": carried})


@login_required
@require_POST
def drop_code(request, name, pk):
    _require_editor(request)
    vl = _list_or_404(name)
    c = get_object_or_404(Code, pk=pk, version__value_list=vl, version__status="draft")
    try:
        value_lists.drop_code(request.user, c, request.POST.get("reason", ""))
    except (AccessDenied, value_lists.ValueListError) as e:
        messages.error(request, str(e))
        return redirect("dictionary:code", name=vl.name, pk=c.pk)
    messages.success(request, f"Took {c.code} out of the draft.")
    return _back_to_draft(vl)


@login_required
@require_POST
def publish_list(request, name):
    _require_editor(request)
    vl = _list_or_404(name)
    d = _draft_or_redirect(request, vl)
    if d is None:
        return redirect("dictionary:list", name=vl.name)
    form = forms.PublishForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Give the date the version takes effect and why the list changes.")
        return _back_to_draft(vl)
    try:
        v = value_lists.publish(request.user, d, form.cleaned_data["effective_from"], form.cleaned_data["reason"])
    except (AccessDenied, value_lists.ValueListError) as e:
        messages.error(request, str(e))
        return _back_to_draft(vl)
    messages.success(request, f"Published {v}. It is in force from {v.effective_from:%Y-%m-%d} until a newer version.")
    return redirect("dictionary:list", name=vl.name)


@login_required
@require_POST
def discard_list_draft(request, name):
    _require_editor(request)
    vl = _list_or_404(name)
    d = _draft_or_redirect(request, vl)
    if d is not None:
        value_lists.discard_draft(request.user, d, request.POST.get("reason", ""))
        messages.success(request, f"The draft of {vl} is discarded.")
    return redirect("dictionary:list", name=vl.name)
