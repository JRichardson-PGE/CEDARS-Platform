from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from cedars.modules.calculations import service
from cedars.modules.calculations.models import EngineRelease
from cedars.services.accounts.service import AccessDenied


class Command(BaseCommand):
    help = (
        "Take retired engine releases off the Engine releases list for good: a clean-up for a demo or test site, refused on production "
        "(CEDARS_ENVIRONMENT prod). Without --yes it only lists what it would remove. A release still needed (a specification version "
        "in use or a run purpose names it, or a run or check on it has not ended) is kept. Runs on a removed release keep naming it."
    )

    def add_arguments(self, parser):
        parser.add_argument("releases", nargs="*", help="Release numbers, e.g. 0.1.104 0.1.105 (default: every retired release)")
        parser.add_argument("--yes", action="store_true", help="Remove them; without it, only list them")
        parser.add_argument("--reason", default="Demo site clean-up of retired engine releases.", help="Kept in the audit trail")

    def handle(self, *args, releases, yes, reason, **options):
        if settings.ENVIRONMENT == "prod":
            raise CommandError("Not on production: retire a release there instead, and it stays on the list with its runs.")
        found = EngineRelease.objects.filter(active=False)
        if releases:
            found = found.filter(release__in=releases)
            missing = sorted(set(releases) - set(found.values_list("release", flat=True)))
            if missing:
                self.stderr.write(f"Not retired releases on the list (kept as they are): {', '.join(missing)}")
        found = list(found.order_by("added_at"))
        if not found:
            self.stdout.write("No retired releases to remove.")
            return
        removed = kept = 0
        for r in found:
            if blockers := service.removal_blockers(r):
                kept += 1
                self.stdout.write(f"Kept {r}: {'; '.join(blockers)}.")
                continue
            if not yes:
                self.stdout.write(f"Would remove {r}.")
                continue
            try:
                service.remove_release(None, r, reason)
            except AccessDenied as e:
                kept += 1
                self.stdout.write(f"Kept {r}: {e}")
                continue
            removed += 1
            self.stdout.write(f"Removed {r}.")
        if yes:
            self.stdout.write(self.style.SUCCESS(f"Removed {removed}, kept {kept}."))
        else:
            self.stdout.write("Nothing removed. Run again with --yes to remove them.")
