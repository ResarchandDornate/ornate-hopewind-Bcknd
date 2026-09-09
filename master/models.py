from django.db import models


class BaseModel(models.Model):
    """Created/updated stamps shared by every domain model in the project."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
