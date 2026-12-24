from django.core.management.base import BaseCommand

from integration.perione.tasks import reconcile_stuck_submissions


class Command(BaseCommand):
    help = 'Reconcile E-Way Bill and e-Invoice rows stuck in "submitting" status against PeriOne/NIC.'

    def add_arguments(self, parser):
        parser.add_argument('--older-than', type=int, default=60, help='Minimum age in seconds (default: 60).')
        parser.add_argument('--batch-size', type=int, default=50, help='Max rows per model to process.')

    def handle(self, *args, **options):
        summary = reconcile_stuck_submissions(
            older_than_seconds=options['older_than'],
            batch_size=options['batch_size'],
        )
        self.stdout.write(self.style.SUCCESS(f'Reconciliation finished: {summary}'))
