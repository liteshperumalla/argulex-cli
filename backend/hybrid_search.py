"""Keyword retrieval over the same passage IDs as the vector index."""
import re
import sqlite3
from collections import defaultdict
from functools import lru_cache
from threading import Lock

from llama_index.core.schema import NodeWithScore, TextNode

WORDS = re.compile(r"\b[\w]+\b", re.UNICODE)
STOPWORDS = set(
    "a an and are as at be been by can court did do does for from had has have how i "
    "in is it its of on or should that the their this to under was were what when "
    "where which who why will with would".split()
)


class KeywordSearch:
    def __init__(self, collection):
        self.connection = sqlite3.connect("", check_same_thread=False)
        self.lock = Lock()
        self.connection.execute(
            "CREATE VIRTUAL TABLE passages USING fts5("
            "passage_id UNINDEXED, case_id UNINDEXED, page UNINDEXED, title, passage)"
        )
        offset = 0
        with self.connection:
            while True:
                batch = collection.get(
                    limit=512, offset=offset, include=["documents", "metadatas"]
                )
                if not batch["ids"]:
                    break
                self.connection.executemany(
                    "INSERT INTO passages VALUES (?, ?, ?, ?, ?)",
                    [
                        (key, meta.get("case_folder"), meta.get("page"), meta.get("case_name"), text)
                        for key, text, meta in zip(batch["ids"], batch["documents"], batch["metadatas"])
                        if text and meta
                    ],
                )
                offset += len(batch["ids"])

    def retrieve(self, prompt, limit, case_id=None):
        tokens = dict.fromkeys(
            word for word in WORDS.findall(prompt.casefold())
            if word not in STOPWORDS and len(word) >= 2
        )
        if not tokens:
            return []
        expression = " OR ".join(f'"{word}"' for word in list(tokens)[:40])
        with self.lock:
            rows = self.connection.execute(
                "SELECT passage_id, case_id, page, passage FROM passages "
                "WHERE passages MATCH ? AND (? IS NULL OR case_id = ?) "
                "ORDER BY bm25(passages, 0, 0, 0, 1.5, 1), passage_id LIMIT ?",
                (expression, case_id, case_id, limit),
            ).fetchall()
        return [
            NodeWithScore(node=TextNode(
                id_=identifier, text=text, metadata={"case_folder": case, "page": page}
            ))
            for identifier, case, page, text in rows
        ]


@lru_cache(maxsize=1)
def keyword_search(index):
    store = getattr(index, "vector_store", None)
    if store is None:
        return None
    try:
        from llama_index.vector_stores.chroma import ChromaVectorStore
    except ModuleNotFoundError as error:
        # The cloud runtime intentionally omits the optional local Chroma
        # adapter. There is no local keyword store to construct in that image.
        # Do not suppress failures in dependencies of an installed adapter.
        if error.name in ("llama_index.vector_stores", "llama_index.vector_stores.chroma"):
            return None
        raise
    if isinstance(store, ChromaVectorStore):
        return KeywordSearch(store.client)
    return None


EXPLICIT_PHRASE = re.compile(r'"([^"\n]+)"|\b[\w]+(?:[-‐‑–][\w]+){2,}\b')


def query_phrases(prompt):
    for match in EXPLICIT_PHRASE.finditer(prompt):
        words = WORDS.findall((match[1] or match[0]).casefold())
        if len(words) >= 2:
            yield " " + " ".join(words) + " "


def fuse_rankings(semantic, lexical, limit, *, prompt=""):
    scores = defaultdict(float)
    nodes = {}
    for ranking in (semantic, lexical):
        for rank, node in enumerate(ranking, start=1):
            identifier = node.node.node_id
            scores[identifier] += 1 / (20 + rank)
            nodes.setdefault(identifier, node)
    phrases = set(query_phrases(prompt)) if lexical else set()
    if phrases:
        # Keep explicit multiword terms visible even when both retrievers favor broader matches.
        phrase_hits = {}
        for identifier, node in nodes.items():
            text = " " + " ".join(WORDS.findall(node.get_content().casefold())) + " "
            phrase_hits[identifier] = sum(phrase in text for phrase in phrases)
        ranked = sorted(scores, key=lambda key: (phrase_hits[key], scores[key]), reverse=True)
    else:
        ranked = sorted(scores, key=scores.__getitem__, reverse=True)
    return [nodes[identifier] for identifier in ranked[:limit]]
