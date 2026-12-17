"""Knowledge centre: the client's own documents, searched per reply.

Drop plain-text or Markdown files into ``<client>/knowledge/`` (FAQ, pricing rules, security answers,
case studies, onboarding steps, anything a prospect may ask about). For each reply the engine passes the
few most relevant passages to the Reply Handler, next to the business brain. Questions that neither
answers are written to ``knowledge/unanswered.md`` so the client can add the answer once, and every
later lead gets it.

Search is BM25 over words, with no external service: the corpus is small (one client's documents).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

WORD = re.compile(r"[a-z0-9][a-z0-9'+.-]*[a-z0-9]|[a-z0-9]")
STOP = frozenset("""a an and are as at be but by can could do does for from have how i if in is it its me my
of on or our so than that the their them then there these they this to us was we what when where which who
why will with would you your yours hi hello thanks thank regards best re fw fwd""".split())
CHUNK_CHARS = 900
MAX_HEADING = 200
UNANSWERED = "unanswered.md"


def words(text: str) -> list[str]:
    return [w for w in WORD.findall(text.lower()) if w not in STOP and len(w) > 1]


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Split on headings and blank lines, then pack paragraphs up to ``limit`` characters. A heading
    is repeated on every chunk under it, so a passage keeps its topic."""
    out: list[str] = []
    heading = ""
    buf = ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        first, _, rest = para.partition("\n")
        if re.match(r"#{1,6}\s", para) and len(first) <= MAX_HEADING:   # a real Markdown heading
            if buf:
                out.append(buf)
            heading = first.lstrip("#").strip()
            buf = heading
            para = rest.strip()
            if not para:
                continue
        if buf and len(buf) + len(para) + 2 > limit:
            out.append(buf)
            buf = heading
        buf = f"{buf}\n\n{para}".strip() if buf else para
        while len(buf) > limit * 1.5:  # one huge paragraph: cut it
            out.append(buf[:limit])
            buf = (heading + "\n\n" if heading else "") + buf[limit:]
    if buf and buf != heading:
        out.append(buf)
    return out


class Knowledge:
    def __init__(self, client_dir: Path):
        self.dir = Path(client_dir) / "knowledge"
        self.passages: list[dict] = []
        if self.dir.is_dir():
            for f in sorted(self.dir.rglob("*")):
                if f.is_file() and f.suffix.lower() in (".md", ".txt") and f.name != UNANSWERED:
                    rel = str(f.relative_to(self.dir))
                    for text in chunks(f.read_text(errors="replace")):
                        self.passages.append({"source": rel, "text": text})
        self._docs = [Counter(words(p["text"])) for p in self.passages]
        self._lens = [sum(d.values()) for d in self._docs]
        self._avg = (sum(self._lens) / len(self._lens)) if self._lens else 0.0
        df: Counter = Counter()
        for d in self._docs:
            df.update(d.keys())
        n = len(self._docs)
        self._idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}

    def __bool__(self) -> bool:
        return bool(self.passages)

    def search(self, query: str, k: int = 4, k1: float = 1.4, b: float = 0.75) -> list[dict]:
        q = set(words(query))
        if not q or not self.passages:
            return []
        scored = []
        for i, d in enumerate(self._docs):
            s = 0.0
            for w in q & d.keys():
                tf = d[w]
                s += self._idf[w] * tf * (k1 + 1) / (tf + k1 * (1 - b + b * self._lens[i] / (self._avg or 1)))
            if s > 0:
                scored.append((s, i))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [self.passages[i] for _, i in scored[:k]]

    def log_unanswered(self, question: str, lead: str, campaign: str) -> bool:
        """Add an open question for the client, once per question. Returns True when it was new."""
        question = " ".join(question.split())
        if not question:
            return False
        path = self.dir / UNANSWERED
        existing = path.read_text() if path.exists() else ""
        if question.lower() in existing.lower():
            return False
        self.dir.mkdir(parents=True, exist_ok=True)
        if not existing:
            existing = ("# Questions leads asked that the knowledge centre does not answer\n\n"
                        "Add the answer to any file in this folder (or below each question) and the "
                        "Reply Handler will use it from then on.\n\n")
        day = datetime.now(timezone.utc).date().isoformat()
        path.write_text(existing + f"- [ ] {question} ({lead}, {campaign}, {day})\n")
        return True
