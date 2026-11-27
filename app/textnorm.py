"""Нормализация русского текста: токены и леммы. Общая для поиска и глоссария."""
from __future__ import annotations

import re
from functools import lru_cache

RE_TOKEN = re.compile(r"[a-zа-я0-9]+")
RE_LATIN = re.compile(r"[a-z0-9]+")


@lru_cache(maxsize=1)
def _morph():
    import pymorphy3

    return pymorphy3.MorphAnalyzer()


@lru_cache(maxsize=200_000)
def lemma(word: str) -> str:
    if word.isdigit() or RE_LATIN.fullmatch(word):
        return word
    return _morph().parse(word)[0].normal_form.replace("ё", "е")


def words(text: str) -> list[str]:
    return RE_TOKEN.findall(text.lower().replace("ё", "е"))


def lemmas(text: str) -> list[str]:
    return [lemma(w) for w in words(text)]
