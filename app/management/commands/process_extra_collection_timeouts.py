from django.core.management.base import BaseCommand

from app.services.extra_collection_service import process_timeouts


class Command(BaseCommand):
    help = "Expire extra-collection requests past their decision window."

    def handle(self, *args, **options):
        result = process_timeouts()
        self.stdout.write(
            self.style.SUCCESS(f"Extra collection timeouts processed: {result['expired']} expired.")
        )
