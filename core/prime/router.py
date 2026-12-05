"""Conservative domain and task intent matching for desktop and voice."""
from dataclasses import dataclass
from functools import lru_cache
from collections import Counter
import math
import re

from core.command_router import route as desktop_route
from .registry import VERSIONS


@dataclass(frozen=True)
class Route:
    category: str
    agents: tuple[str, ...] = ()
    query: str = ""


PATTERNS = {agent: re.compile(pattern, re.I) for agent, pattern in {
    "atlas": r"\b(compound interest|cash flow|interest rates?|discounted cash|budget analysis|profit margin|financial|inflation|break.even|investment return)\b",
    "titan": r"\b(start.?up|business (?:idea|model|plan|strategy)|commercial (?:product|viability)|market siz(?:e|ing)|customer segments?|pricing strategy)\b",
    "forge": r"\b(debug(?:ging)?|traceback|exception|(?:python|programming) recursion|code review|refactor|bug in|software architecture|review (?:my |this )?code)\b",
    "oracle": r"\b(research|fact.check|verify (?:this|the) claim|find sources|literature review|scientific papers)\b",
    "nexus": r"\b(trade.offs?|critical review|compare .*strategies|challenge .*assumptions|second opinion|best approach|conflicting findings|decision matrix)\b",
    "athena": r"\b(hyperconjugation|rotational motion|angular (?:velocity|momentum)|derive|ellipse|calculus|quadratic|derivative|photosynthesis|chemistry|newton.s laws?|physics|stoichiometry)\b",
    "quantum": r"\b(csv|dataset|data science|model (?:evaluation|drift)|benchmark models|statistical (?:test|analysis)|data quality|correlation)\b",
    "muse": r"\b(wireframe|user interface|visual identity|design system|color palette|brand identity|design .*?(?:website|interface|dashboard)|ui/ux)\b",
    "sentinel": r"\b(authentication|authorization|permission[s]?|privacy|security audit|security review|defensive security)\b",
    "chronos": r"\b(milestones?|workflow|project roadmap|(?:exam|study) revision|revision (?:plan|schedule)|plan (?:the )?development|project schedule|coordinate .*project)\b",
}.items()}
EXPLICIT = re.compile(r"^(?:@|(?:ask|talk to)\s+)?(" + "|".join(VERSIONS) + r")\b(?:\s*[:,]\s*|\s+|$)(.*)$", re.I | re.S)
ACTION = re.compile(r"^(?:please\s+)?(?:open|launch|send|delete|move|rename|purchase|buy|install|download|run|execute|email|turn|mute|play|schedule|remind me|show my|save|remember)\b", re.I)
PREFIX = re.compile(r"^(?:(?:hey|ok)\s+)?jarvis\s*[,!:]\s*", re.I)
REQUEST_PREFIX = re.compile(r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?", re.I)
NON_EXECUTION = re.compile(r"\b(?:do\s+not|don['’]t|never|not\s+yet|instead\s+of)\b", re.I)
BUILD_UI = re.compile(r"\b(?:build|create|implement|develop|make)\b.{0,80}\b(?:ui|user interface|front.?end|web(?:site|page)|dashboard|web app|interface prototype)\b", re.I)
HEAVY = re.compile(r"^heavy(?: mode)?\s*[:,]|\b(?:comprehensive|multi.stage|deep research|full report|detailed report|audit (?:the|my|this) (?:repository|codebase)|question bank|feasibility report)\b", re.I)
PROJECT_LIST = {"what tasks are running","list tasks","list projects","show projects","what projects are running"}
RUN_ANALYSIS = re.compile(r"^run (?:an? )?(?:statistical analysis|data analysis)\b", re.I)


def wants_ui(text):
    command = REQUEST_PREFIX.sub("", PREFIX.sub("", text.strip()))
    return (not NON_EXECUTION.search(command) and BUILD_UI.match(command) is not None
            and not re.match(r"^(?:build|make|create|develop) (?:a |an |the )?(?:guide|tutorial|plan|list|explanation)\b", command, re.I))


def discussing_project(text):
    return bool(BUILD_UI.search(text) and not wants_ui(text))


def project_route(text):
    """Only explicitly requested builds and substantive deliverables enter the project queue."""
    q = PREFIX.sub("", text.strip())
    if not q or len(q) > 8000 or ACTION.search(q) and not re.match(r"^run (?:an? )?(?:analysis|audit|statistical analysis)\b", q, re.I):
        return None
    command = REQUEST_PREFIX.sub("", q)
    if NON_EXECUTION.search(q) or re.match(r"^(?:how|why|what|when|where|if|explain|discuss|describe|should|is|could|can|would|teach)\b", command, re.I):
        return None
    if wants_ui(q):
        return Route("project", ("chronos", "muse", "forge", "sentinel"), q)
    if HEAVY.search(q) and re.match(r"^(?:heavy|write|prepare|create|produce|generate|audit|analy[sz]e|research|run|build|make|give|develop|design|plan|comprehensive|deep research)\b", command, re.I):
        query = re.sub(r"^heavy(?: mode)?\s*[:,]\s*", "", q, flags=re.I)
        agents = [a for a, pattern in PATTERNS.items() if pattern.search(query)]
        if re.search(r"repository|codebase", query, re.I) and "forge" not in agents:
            agents.append("forge")
        if re.search(r"question bank", query, re.I) and "athena" not in agents:
            agents.append("athena")
        if not agents:
            return Route("clarify", (), query)
        return Route("project" if len(agents) > 1 else "heavy", tuple(agents), query)
    return None

# Short intent examples support local similarity scoring when exact phrases miss.
# Generic verbs alone should never select a specialist.
EXAMPLES = {
    "atlas": ("interest earns interest principal savings growth", "cash expenses margin revenue finance"),
    "athena": ("angular torque momentum spinning rotating wheel", "differentiate polynomial equation derivative"),
    "forge": ("python stack trace crashes function debugging", "inspect source imports circular dependency"),
    "titan": ("paying customers viable product demand pricing", "market launch customers competitors idea"),
    "oracle": ("find published studies verify claims citations", "check sources evidence supporting claim"),
    "quantum": ("summarize rows columns missing values", "statistical distribution outliers numerical observations"),
    "nexus": ("weigh competing alternatives risks assumptions decision", "weigh advantages disadvantages tradeoffs options"),
    "muse": ("layout typography colors navigation website", "mockup visual style mobile interface"),
    "sentinel": ("audit login access controls privacy", "review privileges personal data permissions"),
    "chronos": ("sequence deliverables deadlines dependencies", "arrange tasks priority schedule deadlines"),
}


@lru_cache(maxsize=1)
def _vectors():
    examples = [(agent, set(example.split())) for agent, rows in EXAMPLES.items() for example in rows]
    counts = Counter(word for _, row in examples for word in row)
    weights = {word: 1 + math.log(len(examples) / count) for word, count in counts.items()}
    return examples, weights


def closest(query):
    examples, weights = _vectors()
    tokens = {w for w in re.findall(r"[a-z]+", query.lower()) if w in weights}
    if len(tokens) < 2:
        return []
    scores = {}
    for agent, row in examples:
        overlap = tokens & row
        if len(overlap) >= 2:
            score = sum(weights[w] for w in overlap) / math.sqrt(
                sum(weights[w] for w in tokens) * sum(weights[w] for w in row))
            scores[agent] = max(scores.get(agent, 0), score)
    best = sorted(scores, key=scores.get, reverse=True)
    return best[:1] if best and scores[best[0]] >= .47 and (
        len(best) == 1 or scores[best[0]] - scores[best[1]] >= .12) else []


def classify(text, *, desktop_checked=False):
    q = PREFIX.sub("", text.strip())
    if not q or len(q) > 8000 or q.startswith("["):
        return Route("A")
    explicit = EXPLICIT.match(q.rstrip(".!?"))
    if explicit:
        agent, question = explicit.groups()
        return Route("C" if question.strip() else "clarify", (agent.lower(),), question.strip())
    project = project_route(q)
    if project:
        return project
    language = {"athena": r"(?:गणित|बीजगणित|ಗಣಿತ|ಬೀಜಗಣಿತ)", "chronos": r"(?:पढ़ाई की योजना|अध्ययन योजना|ಓದುವ ವೇಳಾಪಟ್ಟಿ)",
                "forge": r"(?:recursion (?:समझाओ|समझाइए|ವಿವರಿಸಿ|samjhao))"}
    for name, pattern in language.items():
        if re.search(pattern, q, re.I):
            return Route("C" if name != "chronos" else "E", (name,), q)
    if RUN_ANALYSIS.match(q):
        return Route("C", ("quantum",), q)
    if ACTION.search(q) or (not desktop_checked and desktop_route(q)):
        return Route("B")
    hits = [name for name, pat in PATTERNS.items() if pat.search(q)] or closest(q)
    if "titan" in hits and re.search(r"\b(?:feasib\w*|opportunity|commercial (?:product|viability)|evaluate my ai business idea)\b", q, re.I):
        hits = ["titan", "atlas", "oracle", *[a for a in hits if a not in ("titan", "atlas", "oracle")]]
    if not hits:
        return Route("clarify" if re.fullmatch(r"(?:please )?(?:analy[sz]e|evaluate|review|compare) (?:it|this|these)[.!?]?", q, re.I) else "A")
    if "sentinel" in hits:
        hits = ["sentinel"]  # security reviews receive no general engineering tool capability
    if "nexus" in hits and len(hits) > 1:
        hits.remove("nexus")
        hits.append("nexus")
    category = "D" if len(hits) > 1 else {"sentinel": "G", "nexus": "F", "chronos": "E"}.get(hits[0], "C")
    return Route(category, tuple(hits), q)
