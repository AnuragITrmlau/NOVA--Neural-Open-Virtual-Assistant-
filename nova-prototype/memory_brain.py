"""
NOVA Self-Learning Local Brain (SQLite + Local Ollama Embeddings)
Stores verified website UI maps, user preferences, and high-priority corrections.
Zero cloud cost — runs 100% offline on Linux / WSL.
"""
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
import requests

OLLAMA_URL = "http://localhost:11434"
EMBED_MODEL = "nomic-embed-text"
DB_PATH = Path("nova_brain.db")
EXPORT_PATH = Path("training_data.jsonl")


def cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(y * y for y in b))
    return dot / (mag_a * mag_b) if mag_a and mag_b else 0.0


class NovaMemoryBrain:
    def __init__(self, db_path: Path = DB_PATH):
        self.conn = sqlite3.connect(db_path)
        self._init_tables()

    def _init_tables(self) -> None:
        cur = self.conn.cursor()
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
        self.conn.commit()

    def _embed(self, text: str) -> List[float]:
        try:
            resp = requests.post(
                f"{OLLAMA_URL}/api/embeddings",
                json={"model": EMBED_MODEL, "prompt": text},
                timeout=20,
            )
            resp.raise_for_status()
            return resp.json().get("embedding", [])
        except Exception:
            return []

    def remember_correction(self, trigger: str, correction: str, category: str = "correction") -> None:
        """Save a permanent user correction and log it for future LoRA distillation."""
        now = datetime.now(timezone.utc).isoformat()
        vec = self._embed(f"{trigger} {correction}")
        self.conn.execute(
            "INSERT INTO learned_rules (trigger_text, learned_rule, category, embedding_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (trigger.strip(), correction.strip(), category, json.dumps(vec), now),
        )
        self.conn.commit()

        sample = {
            "instruction": trigger.strip(),
            "preferred_behavior": correction.strip(),
            "recorded_at": now,
        }
        with EXPORT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def list_rules(self) -> List[Dict]:
        rows = self.conn.execute(
            "SELECT id, trigger_text, learned_rule, category, times_applied FROM learned_rules ORDER BY id DESC"
        ).fetchall()
        return [
            {"id": r[0], "trigger": r[1], "rule": r[2], "category": r[3], "hits": r[4]}
            for r in rows
        ]

    def forget_rule(self, rule_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM learned_rules WHERE id = ?", (rule_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def recall_relevant_rules(self, user_query: str, top_k: int = 3) -> List[Dict]:
        """Find the closest learned preferences/corrections for the current user request."""
        query_vec = self._embed(user_query)
        rows = self.conn.execute(
            "SELECT id, trigger_text, learned_rule, category, embedding_json, times_applied FROM learned_rules"
        ).fetchall()

        scored = []
        query_words = set(user_query.lower().split())
        for row in rows:
            rule_id, trigger, rule, cat, emb_json, applied = row
            score = 0.0
            if query_vec and emb_json:
                score = cosine_similarity(query_vec, json.loads(emb_json))
            overlap = len(query_words & set(f"{trigger} {rule}".lower().split()))
            score = max(score, min(0.95, overlap * 0.25))
            if score >= 0.45:
                scored.append((score, {"id": rule_id, "trigger": trigger, "rule": rule, "category": cat}))

        scored.sort(key=lambda item: item[0], reverse=True)
        top_matches = [item[1] for item in scored[:top_k]]
        for match in top_matches:
            self.conn.execute(
                "UPDATE learned_rules SET times_applied = times_applied + 1 WHERE id = ?",
                (match["id"],),
            )
        self.conn.commit()
        return top_matches

    def update_site_map(self, url: str, elements: List[Dict]) -> Optional[List[Dict]]:
        """Compare live scanned elements against previous snapshot and update cache."""
        row = self.conn.execute("SELECT elements_json FROM site_maps WHERE url = ?", (url,)).fetchone()
        previous = json.loads(row[0]) if row else None
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR REPLACE INTO site_maps (url, elements_json, scanned_at) VALUES (?, ?, ?)",
            (url, json.dumps(elements, ensure_ascii=False), now),
        )
        self.conn.commit()
        return previous

