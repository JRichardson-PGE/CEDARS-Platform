"""Open a draft of each filing specification that brings its fields in line with the data dictionary (specifications.alignment), or
list what it would change. Nothing is published: a CPUC administrator reviews each draft and publishes it with its effective date."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from cedars.services.specifications import alignment, service
from cedars.services.specifications.editor import EditError

CODES = ("claims", "budget_filing", "monthly")


class Command(BaseCommand):
    help = "Open drafts that align the filing specifications with the data dictionary (or, with --dry-run, list the changes)."

    def add_arguments(self, parser):
        parser.add_argument("--actor", help="The email of the CPUC administrator the drafts are made by (not needed with --dry-run)")
        parser.add_argument("--name", default="Data dictionary alignment", help="The new versions' name")
        parser.add_argument("--dry-run", action="store_true", help="List the changes; make no draft")
        parser.add_argument("codes", nargs="*", default=CODES, help="The specifications (default: claims, budget_filing, monthly)")

    def handle(self, *args, actor=None, name="", dry_run=False, codes=(), **options):
        reason = "One definition per field, as the data dictionary gives it; the same type for PrgYear and ClaimYearQuarter everywhere."
        user = None
        if not dry_run:
            user = get_user_model().objects.filter(email__iexact=actor or "").first()
            if user is None:
                raise CommandError("Give --actor, the email of a CPUC administrator who may edit specifications.")
        for code in codes:
            spec = service.get(code)
            current = spec and service.current(spec)
            if current is None:
                self.stdout.write(f"{code}: no published version, skipped")
                continue
            if dry_run:
                changes = alignment.plan(current).changes
            else:
                try:
                    draft, made = alignment.align(user, code, name, reason)
                except EditError as e:
                    raise CommandError(f"{code}: {e}") from e
                changes = made.changes
                self.stdout.write(f"{code}: draft {draft.name} opened" if draft else f"{code}: already aligned, no draft")
            self.stdout.write(f"{code}: {len(changes)} field{'s' if len(changes) != 1 else ''} to change")
            for table, field, diff in changes:
                self.stdout.write(f"  {table}.{field}: {', '.join(sorted(diff))}")
