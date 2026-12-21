"""Structural OpenAPI schemas for legacy JSON response shapes.

Only top-level types observed in endpoint responses are declared; the schemas
do not invent field names or affect runtime behavior.
"""
from drf_spectacular.utils import OpenApiResponse
from drf_spectacular.types import OpenApiTypes

_JSON_OBJECT_SCHEMA = {"type": "object", "additionalProperties": True}
_JSON_OBJECT_ARRAY_SCHEMA = {"type": "array", "items": _JSON_OBJECT_SCHEMA}
JSON_OBJECT_REQUEST = OpenApiTypes.OBJECT
JSON_OBJECT = OpenApiResponse(response=_JSON_OBJECT_SCHEMA)
JSON_OBJECT_ARRAY = OpenApiResponse(response=_JSON_OBJECT_ARRAY_SCHEMA)
JSON_OBJECT_OR_ARRAY = OpenApiResponse(response={"oneOf": [_JSON_OBJECT_SCHEMA, _JSON_OBJECT_ARRAY_SCHEMA]})

JSON_OBJECT_CREATED = {201: JSON_OBJECT, 400: JSON_OBJECT, 403: JSON_OBJECT}
