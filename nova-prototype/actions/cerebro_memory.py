"""
NOVA Phase B Action: Project Cerebro Memory
Knowledge-graph + TF-IDF + FTS5 semantic memory for remember, recall, forget, and connections.
"""
import re
from typing import Optional

from memory.cerebro_graph import CerebroGraph

TOOL_NAME = "cerebro_memory"
DESCRIPTION = "Store, fuzzy-recall, forget, and inspect entity connections in Project Cerebro's SQLite knowledge graph."

PATTERNS = [
    re.compile(r"^\s*(?:cerebro\s+)?(?:remember|memorize|store\s+fact)\s+(?:that\s+)?(.+)$", re.IGNORECASE),
    re.compile(r"^\s*(?:cerebro\s+)?(?:recall|what\s+do\s+you\s+know\s+about)\s+(.+)$", re.IGNORECASE),
    re.compile(r"^\s*(?:cerebro\s+)?forget\s+(.+)$", re.IGNORECASE),
    re.compile(r"^\s*(?:cerebro\s+)?connections\s+(?:for|of)\s+(.+)$", re.IGNORECASE),
]

_GRAPH: Optional[CerebroGraph] = None


def _get_graph() -> CerebroGraph:
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = CerebroGraph()
    return _GRAPH


def run(args: str, graph: Optional[CerebroGraph] = None) -> str:
    g = graph or _get_graph()
    text = (args or "").strip()

    # 1. connections for <entity>
    m_conn = re.match(r"^(?:cerebro\s+)?connections\s+(?:for|of)\s+(.+)$", text, re.IGNORECASE)
    if m_conn:
        entity = m_conn.group(1).strip().rstrip(".!?")
        conns = g.get_connections(entity)
        if not conns:
            return f"[Cerebro] No graph edges found for '{entity}'."
        lines = [f"[Cerebro] Connections for '{entity}':"]
        for c in conns:
            lines.append(f"  • {c['source']} --[{c['relation']} (w={c['weight']:.1f})]--> {c['target']}")
        return "\n".join(lines)

    # 2. forget <entity_or_id>
    m_forget = re.match(r"^(?:cerebro\s+)?forget\s+(.+)$", text, re.IGNORECASE)
    if m_forget:
        target = m_forget.group(1).strip().rstrip(".!?")
        removed = g.forget(target)
        if removed:
            return f"[Cerebro] Forgot {removed} node(s) matching '{target}'."
        return f"[Cerebro] No matching memory node found for '{target}'."

    # 3. recall <query> / what do you know about <query>
    m_recall = re.match(r"^(?:cerebro\s+)?(?:recall|what\s+do\s+you\s+know\s+about)\s+(.+)$", text, re.IGNORECASE)
    if m_recall:
        query = m_recall.group(1).strip().rstrip(".!?")
        hits = g.recall(query, top_k=5)
        if not hits:
            return f"[Cerebro] No relevant memories found for '{query}'."
        lines = [f"[Cerebro] Recalled {len(hits)} match(es) for '{query}':"]
        for h in hits:
            lines.append(f"  • [{h['name']}] (score={h['score']}): {h['content']}")
        return "\n".join(lines)

    # 4. remember <fact / relation>
    m_rem = re.match(r"^(?:cerebro\s+)?(?:remember|memorize|store\s+fact)\s+(?:that\s+)?(.+)$", text, re.IGNORECASE)
    if m_rem:
        fact = m_rem.group(1).strip()
        # Check explicit triple: A -> rel -> B
        m_triple = re.match(r"^(.+?)\s*->\s*(.+?)\s*->\s*(.+)$", fact)
        if m_triple:
            src, rel, dst = m_triple.group(1).strip(), m_triple.group(2).strip(), m_triple.group(3).strip()
            g.add_edge(src, rel, dst)
            g.upsert_node(src, f"{src} {rel} {dst}", kind="entity")
            return f"[Cerebro] Stored graph relation: {src} --[{rel}]--> {dst}"

        # Check "X is Y" / "X uses Y" / "X prefers Y"
        m_svo = re.match(r"^([A-Za-z0-9_.\s-]{2,40}?)\s+(is|uses|prefers|works\s+on|lives\s+in|owns)\s+(.+)$", fact, re.IGNORECASE)
        if m_svo:
            src, rel, dst = m_svo.group(1).strip(), m_svo.group(2).strip(), m_svo.group(3).strip().rstrip(".!?")
            g.add_edge(src, rel, dst)
            nid = g.upsert_node(src, fact, kind="entity")
            return f"[Cerebro] Stored node #{nid} & edge: {src} --[{rel}]--> {dst}"

        title = " ".join(fact.split()[:4]).rstrip(".,:;")
        nid = g.upsert_node(title, fact, kind="concept")
        return f"[Cerebro] Memorized node #{nid} ('{title}'): {fact}"

    return "[Cerebro] Usage: remember <fact>, recall <query>, forget <entity>, or connections for <entity>."
