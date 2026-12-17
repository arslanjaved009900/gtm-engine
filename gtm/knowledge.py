"""Knowledge centre: the client's own documents, searched per reply.

Drop plain-text or Markdown files into ``<client>/knowledge/`` (FAQ, pricing rules, security answers,
case studies, onboarding steps, anything a prospect may ask about). For each reply the engine passes the
few most relevant passages to the Reply Handler, next to the business brain. Questions that neither
answers are written to ``knowledge/unanswered.md`` so the client can add the answer once, and every
later lead gets it.

Search is BM25 over words, with no external service: the corpus is small (one client's documents).
"""

from __future__ import annotations

import json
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


# --------------------------------------------------------------------------- company knowledge
COMPANY_JSON = "company.json"     # the app's "Company knowledge" (the app writes it; the engine only reads it)
COMPANY_MD = "company.md"
MAX_PRODUCTS = 3
MAX_CUSTOMERS = 3
MAX_ITEMS = 4                     # pain points or features per product
MAX_TEXT = 300                    # characters per value
MAX_MD = 2500                     # characters of company.md when company.json is missing or unreadable


def _text(value, limit: int = MAX_TEXT) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1].rsplit(" ", 1)[0] + "…"


def _texts(value) -> list[str]:
    if isinstance(value, str):
        value = [x for x in re.split(r"\n|;|•", value)]
    if not isinstance(value, list):
        return []
    out = [_text(x, 200) for x in value]
    return [x for x in out if x][:MAX_ITEMS]


def _dicts(value) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def company_knowledge(client_dir: Path) -> dict | str | None:
    """A compact version of the client's Company knowledge for the Copywriter, the Personalizer and the Reply
    Handler: its products (value proposition, pain points, key features), up to three customer results and the
    ideal customer in a line. From knowledge/company.json; a short excerpt of knowledge/company.md when the
    JSON is missing or unreadable; None when there is neither (or nothing useful in them)."""
    folder = Path(client_dir) / "knowledge"
    try:
        data = json.loads((folder / COMPANY_JSON).read_text()) if (folder / COMPANY_JSON).is_file() else None
    except (ValueError, OSError, UnicodeDecodeError):
        data = None
    if isinstance(data, dict):
        out: dict = {}
        company = data.get("company")
        if isinstance(company, dict):
            facts = {k: _text(company.get(k)) for k in ("name", "website", "industry", "size")}
            facts = {k: v for k, v in facts.items() if v}
            if facts:
                out["company"] = facts
        elif _text(company):
            out["company"] = {"name": _text(company)}
        products = []
        for p in _dicts(data.get("products"))[:MAX_PRODUCTS]:
            row = {"name": _text(p.get("name"), 120), "value_proposition": _text(p.get("value_proposition")),
                   "pain_points": _texts(p.get("pain_points")), "features": _texts(p.get("features"))}
            row = {k: v for k, v in row.items() if v}
            if set(row) - {"name"}:
                products.append(row)
        if products:
            out["products"] = products
        customers = []
        for c in _dicts(data.get("customers")):
            result = _text(c.get("result"))
            if not result:
                continue
            row = {"name": _text(c.get("name"), 120), "industry": _text(c.get("industry"), 120), "result": result}
            customers.append({k: v for k, v in row.items() if v})
            if len(customers) >= MAX_CUSTOMERS:
                break
        if customers:
            out["customer_results"] = customers
        icp = data.get("icp")
        if isinstance(icp, dict):
            icp = "; ".join(f"{k}: {_text(v, 160) if not isinstance(v, list) else ', '.join(_texts(v))}"
                            for k, v in icp.items() if (_text(v, 160) if not isinstance(v, list) else _texts(v)))
        if _text(icp):
            out["ideal_customer"] = _text(icp, 400)
        if set(out) - {"company"}:
            return out
    try:
        md = (folder / COMPANY_MD).read_text(errors="replace").strip() if (folder / COMPANY_MD).is_file() else ""
    except OSError:
        md = ""
    if md:
        return md if len(md) <= MAX_MD else md[:MAX_MD].rsplit("\n", 1)[0] + "\n…"
    return None
