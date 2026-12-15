from urllib.parse import urlsplit

from pydantic import ValidationError

from app.core.models import ImportBundle
from app.core.network import MAX_DOCUMENT, SourceError


def read_bundle(network, url):
    response = network.get(str(url), limit=MAX_DOCUMENT)
    try:
        return ImportBundle.model_validate_json(response.content)
    except ValidationError as exc:
        fields = [".".join(str(part) for part in error["loc"]) for error in exc.errors()[:8]]
        raise SourceError(f"Формат ленты не соответствует ImportBundle: {', '.join(fields)}") from None


def source_key(kind, url, index):
    return f"{kind} {index} · {urlsplit(str(url)).hostname}"
