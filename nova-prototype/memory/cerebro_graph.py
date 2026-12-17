"""
NOVA Project Cerebro — Pure-Python SQLite Knowledge Graph + TF-IDF Cosine + FTS5 Recall
Zero external ML downloads; runs 100% offline in stdlib Python + SQLite.
"""
import contextlib
import hashlib
import json
import math
import re
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_GRAPH_DB = BASE_DIR / "cerebro_graph.db"
CREATOR_PROFILE_PATH = BASE_DIR.parent / "config" / "creator_profile.json"
GRAPH_LOCK = threading.RLock()
VECTOR_DIM = 256
_SEEDED_DBS: set[str] = set()


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _tokenize_with_ngrams(text: str) -> List[str]:
    words = re.findall(r"[a-z0-9\u0900-\u097F]{2,}", (text or "").lower())
    feats: List[str] = []
    for w in words:
        feats.append(f"w:{w}")
        if len(w) >= 4:
            for i in range(len(w) - 2):
                feats.append(f"g:{w[i:i+3]}")
    return feats


def _l2_normalize(vec: List[float]) -> List[float]:
    mag = math.sqrt(sum(v * v for v in vec))
    if mag <= 0.0:
        return vec
    return [round(v / mag, 6) for v in vec]


def _hashed_tfidf_vector(text: str, df_counts: Optional[Counter] = None, total_docs: int = 1) -> List[float]:
    """Fixed-width L2-normalized TF-IDF vector using deterministic BLAKE2b feature hashing."""
    feats = _tokenize_with_ngrams(text)
    if not feats:
        return [0.0] * VECTOR_DIM
    tf = Counter(feats)
    vec = [0.0] * VECTOR_DIM
    max_tf = max(tf.values())
    for feat, count in tf.items():
        tf_weight = 0.5 + 0.5 * (count / max_tf)
        df = df_counts.get(feat, 0) if df_counts else 0
        idf = math.log((1.0 + total_docs) / (1.0 + df)) + 1.0
        idx = int.from_bytes(hashlib.blake2b(feat.encode("utf-8"), digest_size=4).digest(), "little") % VECTOR_DIM
        vec[idx] += tf_weight * idf
    return _l2_normalize(vec)


def _cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


class CerebroGraph:
    def __init__(self, db_path: Path | str = DEFAULT_GRAPH_DB, auto_seed_creator: bool | None = None):
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fts_enabled = False
        self._init_db()
        should_seed = (self.db_path == DEFAULT_GRAPH_DB.resolve()) if auto_seed_creator is None else bool(auto_seed_creator)
        if should_seed:
            self.seed_creator_profile()

    def _open(self):
        return contextlib.closing(sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False))

    def _init_db(self) -> None:
        with GRAPH_LOCK, self._open() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS nodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'concept',
                    content TEXT NOT NULL,
                    tfidf_json TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS edges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    src_id INTEGER NOT NULL,
                    relation TEXT NOT NULL,
                    dst_id INTEGER NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    created_at TEXT NOT NULL,
                    UNIQUE(src_id, relation, dst_id)
                )
            """)
            try:
                conn.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts
                    USING fts5(name, content, tokenize='porter unicode61')
                """)
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False
            conn.commit()

    def seed_creator_profile(self, profile_path: Path = CREATOR_PROFILE_PATH) -> None:
        db_key = str(self.db_path)
        if db_key in _SEEDED_DBS or not profile_path.is_file():
            return
        try:
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
        except Exception:
            return
        name = str(profile.get("name") or "").strip()
        if not name:
            return
        title = str(profile.get("title") or "Boss / Creator of NOVA").strip()
        role = str(profile.get("role") or "").strip()
        location = str(profile.get("location") or "").strip()
        education = str(profile.get("education") or "").strip()
        company = str(profile.get("company") or "Moraa Studios").strip()
        bio = (
            f"{name} is the {title}. Role: {role}. "
            f"Location: {location}. Education: {education}."
        )
        with GRAPH_LOCK:
            if db_key in _SEEDED_DBS:
                return
            _SEEDED_DBS.add(db_key)
            self.upsert_node(name, bio, kind="person")
            self.upsert_node("Creator / Boss of NOVA", bio, kind="identity")
            self.add_edge(name, "boss_and_creator_of", "NOVA", weight=2.0)
            if company:
                self.add_edge(name, "senior_engineer_at", company, weight=1.5)
            if location:
                self.add_edge(name, "located_in", location, weight=1.2)
            if education:
                self.add_edge(name, "educated_at", education, weight=1.2)

    def upsert_node(self, name: str, content: str, kind: str = "concept") -> int:
        clean_name = (name or "").strip()
        clean_content = (content or "").strip()
        if not clean_name:
            raise ValueError("Node name cannot be empty.")
        if not clean_content:
            clean_content = clean_name
        now = datetime.now(timezone.utc).isoformat()
        vec = _hashed_tfidf_vector(f"{clean_name} {clean_content}")

        with GRAPH_LOCK, self._open() as conn:
            existing = conn.execute("SELECT id, content FROM nodes WHERE lower(name) = lower(?)", (clean_name,)).fetchone()
            if existing:
                node_id = existing[0]
                merged_content = clean_content if clean_content in existing[1] else f"{existing[1]} | {clean_content}"
                vec = _hashed_tfidf_vector(f"{clean_name} {merged_content}")
                conn.execute(
                    "UPDATE nodes SET content = ?, kind = ?, tfidf_json = ? WHERE id = ?",
                    (merged_content, kind, json.dumps(vec), node_id),
                )
                if self._fts_enabled:
                    conn.execute("DELETE FROM nodes_fts WHERE rowid = ?", (node_id,))
                    conn.execute(
                        "INSERT INTO nodes_fts(rowid, name, content) VALUES (?, ?, ?)",
                        (node_id, clean_name, merged_content),
                    )
            else:
                cur = conn.execute(
                    "INSERT INTO nodes (name, kind, content, tfidf_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (clean_name, kind, clean_content, json.dumps(vec), now),
                )
                node_id = int(cur.lastrowid)
                if self._fts_enabled:
                    conn.execute(
                        "INSERT INTO nodes_fts(rowid, name, content) VALUES (?, ?, ?)",
                        (node_id, clean_name, clean_content),
                    )
            conn.commit()
            return node_id

    def add_edge(self, src_name: str, relation: str, dst_name: str, weight: float = 1.0) -> Tuple[int, int]:
        src_id = self.upsert_node(src_name, src_name, kind="entity")
        dst_id = self.upsert_node(dst_name, dst_name, kind="entity")
        clean_rel = re.sub(r"\s+", "_", relation.strip().lower()) or "related_to"
        now = datetime.now(timezone.utc).isoformat()
        with GRAPH_LOCK, self._open() as conn:
            existing = conn.execute(
                "SELECT id, weight FROM edges WHERE src_id = ? AND relation = ? AND dst_id = ?",
                (src_id, clean_rel, dst_id),
            ).fetchone()
            if existing:
                conn.execute("UPDATE edges SET weight = ? WHERE id = ?", (existing[1] + weight, existing[0]))
            else:
                conn.execute(
                    "INSERT INTO edges (src_id, relation, dst_id, weight, created_at) VALUES (?, ?, ?, ?, ?)",
                    (src_id, clean_rel, dst_id, weight, now),
                )
            conn.commit()
        return src_id, dst_id

    def recall(self, query: str, top_k: int = 5) -> List[Dict]:
        q_clean = (query or "").strip()
        if not q_clean:
            return []

        with GRAPH_LOCK, self._open() as conn:
            rows = conn.execute("SELECT id, name, kind, content, tfidf_json FROM nodes").fetchall()
            if not rows:
                return []

            fts_scores: Dict[int, float] = {}
            if self._fts_enabled:
                terms = [t for t in re.findall(r"[a-zA-Z0-9\u0900-\u097F]+", q_clean) if len(t) >= 2]
                if terms:
                    fts_query = " OR ".join(f'"{t}"*' for t in terms[:8])
                    try:
                        for rid, rank in conn.execute(
                            "SELECT rowid, bm25(nodes_fts) FROM nodes_fts WHERE nodes_fts MATCH ? LIMIT 20",
                            (fts_query,),
                        ).fetchall():
                            fts_scores[int(rid)] = 1.0 / (1.0 + abs(float(rank)))
                    except sqlite3.OperationalError:
                        pass

        # Recompute query vector against live corpus DF for accurate TF-IDF weighting
        df_counts: Counter = Counter()
        for _, name, _, content, _ in rows:
            for tok in set(_tokenize_with_ngrams(f"{name} {content}")):
                df_counts[tok] += 1

        q_vec = _hashed_tfidf_vector(q_clean, df_counts=df_counts, total_docs=len(rows))
        scored: List[Tuple[float, Dict]] = []

        for nid, name, kind, content, vec_json in rows:
            try:
                node_vec = json.loads(vec_json) if vec_json else _hashed_tfidf_vector(f"{name} {content}")
            except Exception:
                node_vec = _hashed_tfidf_vector(f"{name} {content}")
            cos_sim = _cosine(q_vec, node_vec)
            fts_bonus = fts_scores.get(nid, 0.0) * 0.45
            substr_bonus = 0.25 if q_clean.lower() in f"{name} {content}".lower() else 0.0
            total_score = cos_sim + fts_bonus + substr_bonus
            if total_score >= 0.18:
                scored.append((
                    round(total_score, 4),
                    {"id": nid, "name": name, "kind": kind, "content": content, "score": round(total_score, 3)},
                ))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:top_k]]

    def get_connections(self, entity: str) -> List[Dict]:
        clean = (entity or "").strip().lower()
        if not clean:
            return []
        like_pat = f"%{_escape_like(clean)}%"
        with GRAPH_LOCK, self._open() as conn:
            rows = conn.execute(
                """
                SELECT s.name, e.relation, d.name, e.weight
                FROM edges e
                JOIN nodes s ON s.id = e.src_id
                JOIN nodes d ON d.id = e.dst_id
                WHERE lower(s.name) LIKE ? ESCAPE '\\' OR lower(d.name) LIKE ? ESCAPE '\\'
                ORDER BY e.weight DESC
                LIMIT 20
                """,
                (like_pat, like_pat),
            ).fetchall()
        return [
            {"source": r[0], "relation": r[1], "target": r[2], "weight": r[3]}
            for r in rows
        ]

    def forget(self, target: str) -> int:
        clean = (target or "").strip()
        if not clean or not re.search(r"[a-zA-Z0-9\u0900-\u097F]", clean):
            return 0
        with GRAPH_LOCK, self._open() as conn:
            if clean.isdigit():
                nid = int(clean)
                conn.execute("DELETE FROM edges WHERE src_id = ? OR dst_id = ?", (nid, nid))
                cur = conn.execute("DELETE FROM nodes WHERE id = ?", (nid,))
                if self._fts_enabled:
                    conn.execute("DELETE FROM nodes_fts WHERE rowid = ?", (nid,))
                conn.commit()
                return cur.rowcount

            like_pat = f"%{_escape_like(clean.lower())}%"
            matched = conn.execute(
                "SELECT id FROM nodes WHERE lower(name) = lower(?) OR lower(name) LIKE ? ESCAPE '\\'",
                (clean, like_pat),
            ).fetchall()
            removed = 0
            for (nid,) in matched:
                conn.execute("DELETE FROM edges WHERE src_id = ? OR dst_id = ?", (nid, nid))
                conn.execute("DELETE FROM nodes WHERE id = ?", (nid,))
                if self._fts_enabled:
                    conn.execute("DELETE FROM nodes_fts WHERE rowid = ?", (nid,))
                removed += 1
            conn.commit()
            return removed
