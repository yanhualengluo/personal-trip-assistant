"""Tenant-scoped preference, experience and travel evidence retrieval."""

import json
import math
import re
from collections import Counter
from datetime import date
from hashlib import sha256

import httpx

from .attractions import ADMISSION_POLICIES, CITY_GUIDES
from .domain import TripError


def catalog():
    for (city, name), rule in ADMISSION_POLICIES.items():
        yield f"{city} {name} 预约 {rule.note}", rule.source_url
    for city, guide in CITY_GUIDES.items():
        for name, kind in guide.scenic_interests.items():
            yield f"{city} {name} 景点 {kind}", guide.source_url


def tokens(text):
    for word in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.lower()):
        if word.isascii() or len(word) == 1:
            yield word
        else:
            yield from (word[i : i + 2] for i in range(len(word) - 1))


def bm25(query, docs):
    if not docs:
        return []
    counts = {key: Counter(tokens(doc)) for key, doc in docs.items()}
    average = sum(c.total() for c in counts.values()) / len(counts) or 1
    scores = Counter()
    for term in set(tokens(query)):
        freq = sum(term in c for c in counts.values())
        idf = math.log(1 + (len(counts) - freq + 0.5) / (freq + 0.5))
        for key, c in counts.items():
            if n := c[term]:
                scores[key] += idf * n * 2.2 / (n + 1.2 * (0.25 + 0.75 * c.total() / average))
    return [key for key, _ in scores.most_common(20)]


def rewrite(query):
    query = re.sub("麻烦|请问|帮我|一下|想知道", "", query)
    return re.sub("订票|门票|预订|提前约", "预约", query).replace("紫禁城", "故宫博物院")


def fuse(lists):
    scores = Counter()
    for ranking in lists:
        for rank, key in enumerate(ranking, 1):
            scores[key] += 1 / (60 + rank)
    return [key for key, _ in scores.most_common(12)]


class Library:
    """SQLite lexical mode, or PostgreSQL with optional TEI embedding and reranking."""

    def __init__(self, db, owner, settings, client):
        self.db, self.owner, self.client = db, owner, client
        self.strategy = settings.retrieval_strategy
        self.pg = bool(settings.postgres_dsn)
        self.embed_url = settings.embedding_url
        self.rerank_url = settings.reranker_url
        self.degraded = set()
        if self.pg:
            db.execute("CREATE EXTENSION IF NOT EXISTS vector")
        vector = ", embedding vector(1024)" if self.pg else ""
        db.execute(f"""CREATE TABLE IF NOT EXISTS travel_memory (
            owner TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL,
            version INTEGER NOT NULL, source TEXT, expires DATE, PRIMARY KEY(owner,kind,key)
            {vector})""")
        guides = list(catalog())
        if guides:
            entries = []
            for body, source in guides:
                key = sha256(" ".join(body.split()[:3]).encode()).hexdigest()[:20]
                entries.extend((key, body, source))
            values = ",".join(["('public','guide',?,?,1,?)"] * len(guides))
            reset = ", embedding=NULL" if self.pg else ""
            self.execute(
                f"""INSERT INTO travel_memory(owner,kind,key,body,version,source)
                VALUES {values} ON CONFLICT(owner,kind,key) DO UPDATE SET
                body=excluded.body, source=excluded.source{reset}
                WHERE travel_memory.body<>excluded.body OR travel_memory.source<>excluded.source""",
                entries,
            )

    def execute(self, sql, args=()):
        if not self.pg:
            args = tuple(v.isoformat() if isinstance(v, date) else v for v in args)
        return self.db.execute(sql.replace("?", "%s") if self.pg else sql, args)

    def put(self, kind, key, body, version=0, source=None, expires=None):
        existing = self.execute(
            "SELECT body,version,source,expires FROM travel_memory WHERE owner=? AND kind=? AND key=?",
            (self.owner, kind, key),
        ).fetchone()
        if existing and (existing[0], existing[2], str(existing[3])) == (
            body,
            source,
            str(expires),
        ):
            return existing[1]
        if existing and not existing[0] and version == 0:
            version = existing[1]
        if version == 0:
            row = self.execute(
                """INSERT INTO travel_memory(owner,kind,key,body,version,source,expires)
                VALUES (?,?,?,?,1,?,?) ON CONFLICT DO NOTHING RETURNING version""",
                (self.owner, kind, key, body, source, expires),
            ).fetchone()
        else:
            reset = ",embedding=NULL" if self.pg else ""
            row = self.execute(
                f"""UPDATE travel_memory SET body=?,source=?,expires=?,version=version+1{reset}
                WHERE owner=? AND kind=? AND key=? AND version=? RETURNING version""",
                (body, source, expires, self.owner, kind, key, version),
            ).fetchone()
        if not row:
            raise TripError("memory_conflict", "记录已变化，请读取最新版本后再修改。", 409)
        return row[0]

    def preferences(self):
        return [
            {"key": key, "value": body, "version": v}
            for key, body, v in self.execute(
                "SELECT key,body,version FROM travel_memory WHERE owner=? AND kind='preference' AND body<>'' ORDER BY key",
                (self.owner,),
            )
        ]

    def forget(self, key, version):
        if not self.execute(
            "UPDATE travel_memory SET body='',version=version+1 WHERE owner=? AND kind='preference' AND key=? AND version=? AND body<>''",
            (self.owner, key, version),
        ).rowcount:
            raise TripError("memory_conflict", "请核对偏好和版本。", 409)

    def embeddings(self, texts):
        response = self.client.post(
            str(self.embed_url).rstrip("/") + "/embed", json={"inputs": texts, "truncate": True}
        )
        vectors = response.raise_for_status().json()
        if (
            not isinstance(vectors, list)
            or len(vectors) != len(texts)
            or any(
                not isinstance(v, list)
                or len(v) != 1024
                or not all(math.isfinite(x) for x in v)
                or not any(v)
                for v in vectors
            )
        ):
            raise ValueError("invalid BGE-M3 response")
        return [json.dumps(v) for v in vectors]

    def dense(self, query, where, args):
        missing = self.execute(
            f"SELECT owner,kind,key,body FROM travel_memory WHERE {where} AND embedding IS NULL",
            args,
        ).fetchall()
        for i in range(0, len(missing), 8):
            batch = missing[i : i + 8]
            vectors = self.embeddings([r[3] for r in batch])
            for row, vec in zip(batch, vectors):
                self.execute(
                    "UPDATE travel_memory SET embedding=?::vector WHERE owner=? AND kind=? AND key=? AND body=?",
                    (vec, *row),
                )
        vec = self.embeddings([query])[0]
        return [
            (kind, key)
            for kind, key in self.execute(
                f"""SELECT kind,key FROM travel_memory
            WHERE {where} AND embedding IS NOT NULL ORDER BY embedding <=> ?::vector, key LIMIT 20""",
                (*args, vec),
            )
        ]

    def rerank(self, query, ranked, docs):
        response = self.client.post(
            str(self.rerank_url).rstrip("/") + "/rerank",
            json={"query": query, "texts": [docs[k] for k in ranked], "truncate": True},
        )
        rows = response.raise_for_status().json()
        indices = [item["index"] for item in sorted(rows, key=lambda item: -item["score"])]
        if sorted(indices) != list(range(len(ranked))):
            raise ValueError("invalid ranking")
        return [ranked[i] for i in indices]

    def search(self, query, *, day=None, history=False, limit=4, city=None, grounded=False):
        where = (
            "owner=? AND kind='experience'"
            if history
            else """((owner='public' AND kind='guide') OR
            (owner=? AND kind='document')) AND (expires IS NULL OR expires>=?)"""
        )
        args = (self.owner,) if history else (self.owner, max(day or date.today(), date.today()))
        rows = {
            (k, key): (text, url, expires)
            for k, key, text, url, expires in self.execute(
                f"SELECT kind,key,body,source,expires FROM travel_memory WHERE {where} ORDER BY kind,key",
                args,
            )
        }
        docs = {key: v[0] for key, v in rows.items()}
        q = rewrite(query)
        locations = {city.removesuffix("市")} if city else {c for c in CITY_GUIDES if c in q}
        if locations or grounded:
            docs = {
                k: text
                for k, text in docs.items()
                if k[0] != "guide"
                or (text.split()[0] in locations if locations else text.split()[1] in q)
            }
        vector_only = self.strategy == "vector"
        if vector_only and not (self.pg and self.embed_url):
            raise TripError("vector_unavailable", "纯向量模式需要配置 PostgreSQL 和向量模型。", 503)
        rankings = [] if vector_only else [bm25(q, docs)]
        methods = [] if vector_only else ["bm25"]
        if docs and self.embed_url and self.pg:
            try:
                rankings.append([k for k in self.dense(q, where, args) if k in docs])
                methods.append("pgvector")
            except (httpx.HTTPError, ValueError, TypeError):
                if vector_only:
                    raise TripError("vector_unavailable", "向量模型暂不可用。", 503) from None
                self.degraded.add("embedding")
        ranked = fuse(rankings)
        # A city/interest search identifies a POI, then look for its named admission policy.
        if (
            not vector_only
            and ranked
            and not history
            and any(s in q for s in ("景点", "预约", "参观", "博物馆"))
        ):
            # Free-form personal notes may outrank a named public POI.
            anchor = next((k for k in ranked if k[0] == "guide"), ranked[0])
            parts = docs[anchor].split()
            if len(parts) >= 2:
                rankings.append(bm25(" ".join(parts[:2]) + " 预约", docs))
                ranked = fuse(rankings)
                methods.append("follow_up")
        if ranked and not vector_only and self.rerank_url:
            try:
                ranked = self.rerank(q, ranked, docs)
                methods.append("reranker")
            except (httpx.HTTPError, TypeError, ValueError, KeyError, IndexError):
                self.degraded.add("reranker")
        return {
            "query": q,
            "methods": methods,
            "degraded": sorted(self.degraded),
            "hits": [
                {
                    "id": f"{kind}:{key}",
                    "text": rows[kind, key][0],
                    "source": rows[kind, key][1],
                    "expires": str(rows[kind, key][2]) if rows[kind, key][2] else None,
                }
                for kind, key in ranked[:limit]
            ],
        }
