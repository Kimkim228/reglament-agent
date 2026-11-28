"""Гибридный поиск по пунктам регламентов и разъяснениям службы качества.

BM25 по леммам ловит точные термины и сокращения, эмбеддинги — вопросы «другими словами».
Результаты сливаются по Reciprocal Rank Fusion. Эмбеддинги необязательны: без них работает BM25.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass

import numpy as np
from rank_bm25 import BM25Okapi

from . import db
from .config import settings
from .glossary import load_glossary
from .ingest import load_division_rules
from .textnorm import lemmas

log = logging.getLogger(__name__)

STOPWORDS = frozenset(
    "и в во на по с со для не что как или при к ко от до из за о об а но же ли бы это быть который такой если то так у "
    "его ее их он она они мы вы я ты этот тот весь все свой мочь должный нужно надо можно ли какой какая какие кто где "
    "когда чем чего чему также либо ни да нет уже еще только после перед между через над под без чтобы сам".split()
)
RRF_K = 60
CANDIDATES = 30


def tokenize(text: str) -> list[str]:
    return [token for token in lemmas(text) if token not in STOPWORDS]


@dataclass
class Item:
    key: str            # идентификатор пункта («TD:1.5») или разъяснения («FAQ:12»)
    kind: str           # clause | faq
    division: str
    doc_code: str
    doc_title: str
    section_no: str
    section_title: str
    clause_no: str
    parent_lead: str
    text: str
    position: int = 0
    doc_id: int = 0
    meta: dict | None = None

    @property
    def index_text(self) -> str:
        if self.kind == "faq":
            return self.text
        return f"{self.section_title}. {self.parent_lead} {self.text}"

    @property
    def label(self) -> str:
        if self.kind == "glossary":
            return "Глоссарий сокращений"
        if self.kind == "faq":
            return f"Разъяснение службы качества №{self.key.split(':')[1]}"
        return f"«{self.doc_title}», п. {self.clause_no}"


@dataclass
class Hit:
    item: Item
    score: float


API_PREFIX = "api:"


class Embedder:
    """Эмбеддинги открытой моделью: локально на CPU (fastembed / ONNX) или через OpenAI-совместимый API.

    EMBED_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 — локально;
    EMBED_MODEL=api:BAAI/bge-m3 — через API (та же модель разворачивается и локально).
    """

    def __init__(self, model_name: str):
        self.model_name = model_name
        self.is_api = model_name.startswith(API_PREFIX)
        self.api_model = model_name[len(API_PREFIX):]
        self._model = None
        self._lock = threading.Lock()
        self._query_cache: dict[str, np.ndarray] = {}
        self.is_e5 = "e5" in model_name.lower()

    def encode_queries(self, texts: list[str]) -> list[np.ndarray]:
        """Векторы запросов с кэшем: при поиске по нескольким подразделениям запросы повторяются."""
        missing = [t for t in dict.fromkeys(texts) if t not in self._query_cache]
        if missing:
            for text, vector in zip(missing, self.encode(missing, is_query=True)):
                self._query_cache[text] = vector
            while len(self._query_cache) > 2000:
                self._query_cache.pop(next(iter(self._query_cache)))
        return [self._query_cache[t] for t in texts]

    def _encode_api(self, texts: list[str]) -> np.ndarray:
        import httpx

        headers = {"Content-Type": "application/json"}
        if settings.embed_api_key:
            headers["Authorization"] = f"Bearer {settings.embed_api_key}"
        url = settings.embed_base_url.rstrip("/") + "/embeddings"
        vectors: list[list[float]] = []
        tokens = 0
        for start in range(0, len(texts), 16):
            batch = [t[:6000] for t in texts[start:start + 16]]
            for attempt in range(3):  # сеть может моргнуть: повторяем, прежде чем откатиться на BM25
                try:
                    response = httpx.post(url, headers=headers, json={"model": self.api_model, "input": batch}, timeout=20)
                    response.raise_for_status()
                    break
                except httpx.HTTPError:
                    if attempt == 2:
                        raise
            payload = response.json()
            data = sorted(payload["data"], key=lambda entry: entry.get("index", 0))
            vectors.extend(entry["embedding"] for entry in data)
            tokens += int((payload.get("usage") or {}).get("total_tokens") or 0)
        db.execute(
            "INSERT INTO llm_calls (request_id, step, model, prompt_tokens, completion_tokens, duration_ms, ok, created_at)"
            " VALUES ('', 'эмбеддинги', ?, ?, 0, 0, 1, ?)", (self.api_model, tokens, db.now()))
        return np.array(vectors, dtype=np.float32)

    def _load(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(model_name=self.model_name, cache_dir=settings.embed_cache_dir)
        return self._model

    def encode(self, texts: list[str], is_query: bool) -> np.ndarray:
        if self.is_e5:
            prefix = "query: " if is_query else "passage: "
            texts = [prefix + t for t in texts]
        if self.is_api:
            vectors = self._encode_api(texts)
        else:
            vectors = np.array(list(self._load().embed(texts, batch_size=8)), dtype=np.float32)
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.clip(norms, 1e-9, None)


class SearchIndex:
    def __init__(self) -> None:
        self.items: list[Item] = []
        self.by_key: dict[str, Item] = {}
        self.bm25: BM25Okapi | None = None
        self.vectors: np.ndarray | None = None
        self.embedder: Embedder | None = None
        self.common_division = load_division_rules().common
        self._lock = threading.RLock()
        if settings.embed_model.startswith(API_PREFIX):
            self.embedder = Embedder(settings.embed_model)
        elif settings.embed_model:
            try:
                import fastembed  # noqa: F401

                self.embedder = Embedder(settings.embed_model)
            except ImportError:
                log.warning("fastembed не установлен — поиск работает только на BM25")

    # ------------------------------------------------------------------ построение

    def rebuild(self) -> None:
        items = _load_items()
        tokens = [tokenize(i.index_text) for i in items]
        bm25 = BM25Okapi(tokens) if items else None
        vectors = self._embed_items(items) if (self.embedder and items) else None
        with self._lock:
            self.items, self.bm25, self.vectors = items, bm25, vectors
            self.by_key = {i.key: i for i in items}
        log.info("Индекс построен: %d записей, эмбеддинги: %s", len(items), "да" if vectors is not None else "нет")

    def _embed_items(self, items: list[Item]) -> np.ndarray | None:
        model = self.embedder.model_name
        cached = {r["chunk_key"]: r for r in db.rows("SELECT chunk_key, text_hash, vector FROM embeddings WHERE model = ?", (model,))}
        vectors: list[np.ndarray | None] = []
        missing: list[int] = []
        hashes: list[str] = []
        for n, item in enumerate(items):
            digest = hashlib.sha1(item.index_text.encode("utf-8")).hexdigest()
            hashes.append(digest)
            hit = cached.get(item.key)
            if hit and hit["text_hash"] == digest:
                vectors.append(np.frombuffer(hit["vector"], dtype=np.float32))
            else:
                vectors.append(None)
                missing.append(n)
        if missing:
            try:
                fresh = self.embedder.encode([items[n].index_text for n in missing], is_query=False)
            except Exception:  # модель не скачалась, нет памяти и т.п. — остаёмся на BM25
                log.exception("Не удалось посчитать эмбеддинги, поиск продолжит работать на BM25")
                self.embedder = None
                return None
            with db.tx() as conn:
                for n, vector in zip(missing, fresh):
                    vectors[n] = vector
                    conn.execute(
                        "INSERT OR REPLACE INTO embeddings (chunk_key, model, text_hash, vector) VALUES (?,?,?,?)",
                        (items[n].key, model, hashes[n], vector.astype(np.float32).tobytes()),
                    )
        return np.vstack(vectors)

    # ------------------------------------------------------------------ поиск

    def search(self, queries: list[str], division: str | None = None, k: int | None = None,
               visitor: str = "") -> list[Hit]:
        """Поиск по нескольким формулировкам. division — фильтр по подразделению (None = все).

        visitor — браузер сотрудника: разъяснения, данные с «Демо-почты», видны только тому браузеру, откуда их дали.
        """
        k = k or settings.search_top_k
        with self._lock:
            items, bm25, vectors = self.items, self.bm25, self.vectors
        if not items or bm25 is None:
            return []
        glossary = load_glossary()
        mask = np.array([self._allowed(i, division) and self._visible(i, visitor) for i in items], dtype=bool)
        if not mask.any():
            return []
        fused = np.zeros(len(items), dtype=np.float64)
        expanded = [glossary.expand(q) for q in dict.fromkeys(q.strip() for q in queries) if q]
        query_vectors: list[np.ndarray] = []
        if vectors is not None and self.embedder is not None and expanded:
            try:  # все формулировки одним обращением; сбой эмбеддингов не ломает поиск — остаётся BM25
                query_vectors = self.embedder.encode_queries(expanded)
            except Exception:
                log.exception("Ошибка эмбеддинга запроса, поиск выполнен по BM25")
        for number, query in enumerate(expanded):
            scores = np.where(mask, bm25.get_scores(tokenize(query)), -1.0)
            self._add_ranks(fused, scores, positive_only=True)
            if query_vectors:
                dense = np.where(mask, vectors @ query_vectors[number], -1.0)
                self._add_ranks(fused, dense, positive_only=False)
        order = [int(n) for n in np.argsort(-fused) if fused[n] > 0][:CANDIDATES]
        if not order:
            return []
        picked = self._balanced(order, fused, k, by_doc=bool(division))
        return [Hit(item=items[n], score=float(fused[n])) for n in picked]

    @staticmethod
    def _add_ranks(fused: np.ndarray, scores: np.ndarray, positive_only: bool) -> None:
        top = np.argsort(-scores)[:CANDIDATES]
        for rank, n in enumerate(top):
            if scores[n] < 0 or (positive_only and scores[n] <= 0):
                break
            fused[n] += 1.0 / (RRF_K + rank + 1)

    @staticmethod
    def _visible(item: Item, visitor: str) -> bool:
        owner = (item.meta or {}).get("visitor", "") if item.kind == "faq" else ""
        return not owner or owner == visitor

    def _allowed(self, item: Item, division: str | None) -> bool:
        if not division:
            return True
        return item.division in ("", division, self.common_division)

    def _balanced(self, order: list[int], fused: np.ndarray, k: int, by_doc: bool = False) -> list[int]:
        """Когда подразделение неизвестно, показываем модели лучшие пункты каждого подразделения,
        чтобы она увидела расхождение норм и задала уточняющий вопрос, а не выбрала одну наугад.
        Когда подразделение известно (by_doc), так же балансируем его документы: у Дирекции ИБ их два —
        пресейл и реализация, и пункты одного не должны вытеснять другой."""
        group = (lambda n: self.items[n].doc_code) if by_doc else (lambda n: self.items[n].division)
        picked: list[int] = []
        for key in dict.fromkeys(group(n) for n in order):  # по два лучших пункта каждой группы
            picked += [n for n in order if group(n) == key][:2]
        for n in order:  # остальные места — по общему рангу
            if len(picked) >= k:
                break
            if n not in picked:
                picked.append(n)
        return sorted(picked[:k], key=lambda n: -fused[n])

    # ------------------------------------------------------------------ чтение

    def get(self, key: str) -> Item | None:
        return self.by_key.get(key)

    def neighbors(self, key: str, radius: int = 1) -> list[Item]:
        """Соседние пункты того же документа — инструмент «прочитать контекст»."""
        item = self.by_key.get(key)
        if not item or item.kind != "clause":
            return []
        return [i for i in self.items
                if i.kind == "clause" and i.doc_id == item.doc_id and i.key != key
                and abs(i.position - item.position) <= radius]

    def divisions_present(self) -> list[str]:
        return list(dict.fromkeys(i.division for i in self.items if i.kind == "clause"))


def _load_items() -> list[Item]:
    items: list[Item] = []
    for r in db.rows(
        "SELECT c.*, d.code AS doc_code, d.title AS doc_title FROM chunks c JOIN documents d ON d.id = c.doc_id"
        " ORDER BY d.id, c.position"
    ):
        items.append(Item(
            key=r["id"], kind="clause", division=r["division"], doc_code=r["doc_code"], doc_title=r["doc_title"],
            section_no=r["section_no"], section_title=r["section_title"], clause_no=r["clause_no"],
            parent_lead=r["parent_lead"], text=r["text"], position=r["position"], doc_id=r["doc_id"],
        ))
    for r in db.rows("SELECT * FROM faq WHERE active = 1 ORDER BY id"):
        related = db.row(
            "SELECT c.clause_no, d.title FROM chunks c JOIN documents d ON d.id = c.doc_id WHERE c.id = ?",
            (r["related_chunk_id"],),
        ) if r["related_chunk_id"] else None
        items.append(Item(
            key=f"FAQ:{r['id']}", kind="faq", division=r["division"], doc_code="FAQ",
            doc_title="Разъяснения службы качества", section_no="", section_title="", clause_no=str(r["id"]),
            parent_lead="", text=f"Вопрос: {r['question']}\nОтвет службы качества: {r['answer']}",
            meta={
                "date": r["created_at"][:10], "author": r["author"], "conflict_note": r["conflict_note"],
                "related_chunk_id": r["related_chunk_id"] or "", "visitor": r["visitor"] or "",
                "related_label": f"«{related['title']}», п. {related['clause_no']}" if related else "",
            },
        ))
    return items


_index: SearchIndex | None = None
_index_lock = threading.Lock()


def get_index() -> SearchIndex:
    global _index
    with _index_lock:
        if _index is None:
            _index = SearchIndex()
            _index.rebuild()
        return _index
