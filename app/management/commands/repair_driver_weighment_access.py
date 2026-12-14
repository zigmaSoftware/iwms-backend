from django.core.management.base import BaseCommand
from app.services.driver_weighment_access import ensure_driver_weighment_access


class Command(BaseCommand):
    help = 'Seed the weighbridge screen and company/project catalog, then fill missing driver view/add grants.'

    def handle(self, *args, **options):
        count = ensure_driver_weighment_access()
        self.stdout.write(self.style.SUCCESS(f'Weighbridge catalog checked; added {count} driver grants.'))
