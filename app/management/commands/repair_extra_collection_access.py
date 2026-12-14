from django.core.management.base import BaseCommand
from app.services.extra_collection_access import ensure_extra_collection_access


class Command(BaseCommand):
    help = 'Prepare Extra Collection Requests permissions and missing driver/operator/supervisor grants.'

    def handle(self, *args, **options):
        count = ensure_extra_collection_access()
        self.stdout.write(self.style.SUCCESS(f'Extra collection catalog checked; added {count} staff grants.'))
