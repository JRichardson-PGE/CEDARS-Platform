from django.core.management.base import BaseCommand

from cedars.services.refdata import rates


class Command(BaseCommand):
    help = (
        "Publish version 1 of each utility's retail rate set for each of the engine's ACCs: the engine's own (CET's) rates for that ACC. "
        "A set that already has a version is left alone, so running it again changes nothing."
    )

    def add_arguments(self, parser):
        parser.add_argument("--acc", type=int, action="append", help="only this ACC (repeat for more); default every ACC the engine has")

    def handle(self, acc=None, **opts):
        made = rates.load_engine_rates(acc)
        for v in made:
            s = v.rate_set
            self.stdout.write(f"{s.organization.code} {s.acc_year} ACC: version {v.number} published ({v.sha256[:12]})")
        self.stdout.write(f"{len(made)} version(s) published.")
