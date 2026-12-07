from django.db import migrations


def backfill_subuser_usernames(apps, schema_editor):
    User = apps.get_model('users', 'User')
    subusers = User.objects.filter(parent__isnull=False).exclude(email='')
    for user in subusers.iterator():
        email = (user.email or '').strip().lower()
        if not email:
            continue
        target_username = f"{user.parent_id}:{email}"
        if user.username == target_username:
            continue
        if User.objects.filter(username=target_username).exclude(pk=user.pk).exists():
            continue
        user.username = target_username
        user.email = email
        user.save(update_fields=['username', 'email'])


class Migration(migrations.Migration):

    dependencies = [
        ('users', '0025_user_gst_status_confirmed'),
    ]

    operations = [
        migrations.RunPython(backfill_subuser_usernames, migrations.RunPython.noop),
    ]
