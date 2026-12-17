"""
NOVA Self-Learning Local Brain (SQLite + Local Ollama Embeddings)
Stores verified website UI maps, user preferences, and high-priority corrections.
Zero cloud cost — runs 100% offline on Linux / WSL.
"""
import contextlib
import json
import math
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
import requests

OLLAMA_URL = "http://localhost:11434"
EMBED_MODEL = "nomic-embed-text"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "nova_brain.db"
EXPORT_PATH = BASE_DIR / "training_data.jsonl"

DB_TIMEOUT = 15.0
DB_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()

STOPWORDS = {
    # English stopwords & generic prompt fillers
    "the", "and", "for", "that", "this", "with", "from", "your", "you", "are",
    "was", "were", "have", "has", "had", "not", "but", "what", "who", "how",
    "why", "when", "where", "can", "could", "would", "should", "will", "just",
    "into", "about", "like", "more", "some", "than", "then", "them", "they",
    "their", "there", "here", "does", "did", "doing", "done", "make", "made",
    "use", "using", "used", "also", "only", "very", "much", "many", "such",
    "each", "other", "any", "all", "both", "his", "her", "its", "our", "out",
    "over", "under", "again", "further", "once", "user", "preference", "general",
    "please", "kindly", "nova", "tell", "give", "show", "explain", "help",
    # Hinglish / Hindi stopwords
    "hai", "hain", "tha", "thi", "kya", "kaun", "kon", "kaise", "kaisa", "kaisi",
    "kyu", "kyun", "mera", "meri", "mere", "mujhe", "tum", "tumhara", "aap",
    "aapka", "karo", "kar", "karna", "batao", "bata", "aur", "mein", "par",
    "nahi", "haan", "achha", "accha", "bhai", "yaar", "uska", "uske", "unka",
    "unke", "iska", "iske", "baare", "liye", "क्या", "कैसे", "और", "है", "हैं", "मेरा", "मुझे",
}


def open_db(db_path: Path | str = DB_PATH):
    """Open a short-lived SQLite connection with a 15s busy timeout wrapped in contextlib.closing."""
    return contextlib.closing(sqlite3.connect(str(db_path), timeout=DB_TIMEOUT, check_same_thread=False))


def _tokenize_meaningful(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9\u0900-\u097F]+", text.lower())
    return {tok for tok in tokens if len(tok) >= 3 and tok not in STOPWORDS}


def cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(y * y for y in b))
    return dot / (mag_a * mag_b) if mag_a and mag_b else 0.0


class NovaMemoryBrain:
    def __init__(self, db_path: Path | str = DB_PATH):
        self.db_path = Path(db_path).resolve()
        self._init_tables()

    def _init_tables(self) -> None:
        db_key = str(self.db_path)
        with DB_LOCK:
            if db_key in _INITIALIZED_DBS and self.db_path.exists():
                return
            with open_db(self.db_path) as conn:
                cur = conn.cursor()
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS learned_rules (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        trigger_text TEXT NOT NULL,
                        learned_rule TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'correction',
                        embedding_json TEXT,
                        times_applied INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS site_maps (
                        url TEXT PRIMARY KEY,
                        elements_json TEXT NOT NULL,
                        scanned_at TEXT NOT NULL
                    )
                """)
                conn.commit()
            _INITIALIZED_DBS.add(db_key)

    def close(self) -> None:
        """Connections are short-lived per operation via contextlib.closing; kept for API compatibility."""
        return None

    def _embed(self, text: str) -> List[float]:
        try:
            resp = requests.post(
                f"{OLLAMA_URL}/api/embed",
                json={"model": EMBED_MODEL, "input": text, "keep_alive": 0},
                timeout=20,
            )
            resp.raise_for_status()
            payload = resp.json()
            embeddings = payload.get("embeddings")
            if isinstance(embeddings, list) and embeddings:
                return embeddings[0]
            return payload.get("embedding", [])
        except Exception:
            return []

    def remember_correction(self, trigger: str, correction: str, category: str = "correction") -> None:
        """Save a permanent user correction and log it for future LoRA distillation."""
        now = datetime.now(timezone.utc).isoformat()
        vec = self._embed(f"{trigger} {correction}")
        sample = {
            "instruction": trigger.strip(),
            "preferred_behavior": correction.strip(),
            "recorded_at": now,
        }
        with DB_LOCK:
            with open_db(self.db_path) as conn:
                conn.execute(
                    "INSERT INTO learned_rules (trigger_text, learned_rule, category, embedding_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (trigger.strip(), correction.strip(), category, json.dumps(vec), now),
                )
                conn.commit()
            with EXPORT_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def list_rules(self) -> List[Dict]:
        with DB_LOCK, open_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, trigger_text, learned_rule, category, times_applied FROM learned_rules ORDER BY id DESC"
            ).fetchall()
        return [
            {"id": r[0], "trigger": r[1], "rule": r[2], "category": r[3], "hits": r[4]}
            for r in rows
        ]

    def forget_rule(self, rule_id: int) -> bool:
        with DB_LOCK, open_db(self.db_path) as conn:
            cur = conn.execute("DELETE FROM learned_rules WHERE id = ?", (rule_id,))
            conn.commit()
            return cur.rowcount > 0

    def recall_relevant_rules(self, user_query: str, top_k: int = 3) -> List[Dict]:
        """Find the closest learned preferences/corrections, skipping Ollama when DB is empty."""
        with DB_LOCK, open_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, trigger_text, learned_rule, category, embedding_json, times_applied FROM learned_rules"
            ).fetchall()

        if not rows:
            return []

        has_stored_embeddings = any(r[4] and r[4] != "[]" for r in rows)
        query_vec = self._embed(user_query) if has_stored_embeddings else []

        scored = []
        query_words = _tokenize_meaningful(user_query)
        for row in rows:
            rule_id, trigger, rule, cat, emb_json, _ = row
            score = 0.0
            if query_vec and emb_json:
                try:
                    score = cosine_similarity(query_vec, json.loads(emb_json))
                except Exception:
                    score = 0.0

            rule_words = _tokenize_meaningful(f"{trigger} {rule}")
            if query_words and rule_words:
                overlap_count = len(query_words & rule_words)
                if overlap_count > 0:
                    jaccard = overlap_count / len(query_words | rule_words)
                    lex_score = max(jaccard, min(0.95, overlap_count * 0.25))
                    if len(query_words) == 1 and overlap_count == 1 and len(rule_words) <= 4:
                        lex_score = max(lex_score, 0.5)
                    score = max(score, lex_score)

            if score >= 0.45:
                scored.append((score, {"id": rule_id, "trigger": trigger, "rule": rule, "category": cat}))

        scored.sort(key=lambda item: item[0], reverse=True)
        top_matches = [item[1] for item in scored[:top_k]]
        if top_matches:
            with DB_LOCK, open_db(self.db_path) as conn:
                for match in top_matches:
                    conn.execute(
                        "UPDATE learned_rules SET times_applied = times_applied + 1 WHERE id = ?",
                        (match["id"],),
                    )
                conn.commit()
        return top_matches

    def update_site_map(self, url: str, elements: List[Dict]) -> Optional[List[Dict]]:
        """Compare live scanned elements against previous snapshot and update cache."""
        now = datetime.now(timezone.utc).isoformat()
        with DB_LOCK, open_db(self.db_path) as conn:
            row = conn.execute("SELECT elements_json FROM site_maps WHERE url = ?", (url,)).fetchone()
            previous = json.loads(row[0]) if row else None
            conn.execute(
                "INSERT OR REPLACE INTO site_maps (url, elements_json, scanned_at) VALUES (?, ?, ?)",
                (url, json.dumps(elements, ensure_ascii=False), now),
            )
            conn.commit()
        return previous
