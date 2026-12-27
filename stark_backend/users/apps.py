from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'users'

    def ready(self):
        # Import schema extensions so drf-spectacular can document the custom
        # authentication class without changing runtime authentication.
        from . import schema  # noqa: F401
