"""Private language identification for text titles."""

import os
import secrets
from functools import lru_cache
from threading import Lock
from typing import TYPE_CHECKING, Annotated

import pycountry
from fastapi import Header, HTTPException
from pydantic import BaseModel, Field, TypeAdapter

if TYPE_CHECKING:
    from transformers import TextClassificationPipeline

_inference_lock = Lock()


class LanguageRequest(BaseModel):
    """A title to classify."""

    title: str = Field(min_length=1, max_length=4096, pattern=r".*\S.*")


class LanguageSuggestion(BaseModel):
    """A model prediction and the corresponding language code."""

    language: str
    label: str
    score: float


class _Prediction(BaseModel):
    label: str
    score: float


def require_internal_token(authorization: Annotated[str | None, Header()] = None) -> None:
    """Reject requests without the configured service credential."""
    token = os.environ.get("THEATERDB_INTERNAL_API_TOKEN")
    if not token:
        raise HTTPException(status_code=503, detail="Internal API token is not configured")
    if not authorization or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=401, detail="Invalid internal API token")


@lru_cache(maxsize=1)
def _pipeline() -> TextClassificationPipeline:
    from transformers import pipeline  # ruff: ignore[import-outside-top-level]

    return pipeline("text-classification", model="Horizon-Labs/language-detection-small", top_k=3)


def detect_language(title: str) -> list[LanguageSuggestion]:
    """Classify a title and translate model labels to valid text language codes."""
    with _inference_lock:
        result = _pipeline()(title, truncation=True, max_length=512)
    predictions = TypeAdapter(list[list[_Prediction]]).validate_python(result)[0]
    suggestions = []
    for prediction in predictions:
        label = prediction.label
        code = label.split("_", 1)[0]
        language = pycountry.languages.get(alpha_3=code)
        code = getattr(language, "alpha_2", code)
        suggestions.append(LanguageSuggestion(language=code, label=label, score=prediction.score))
    return suggestions
