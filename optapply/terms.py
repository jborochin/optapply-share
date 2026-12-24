"""One definition of "the same term", shared by the checker, the answers file and the question store."""
import re

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9+#]*")


def tokens(s: str) -> list[str]:
    return TOKEN.findall(s)


def norm(token: str) -> str:
    """Lowercase and drop a plural 's', so Kafka/kafka and LLM/LLMs compare equal."""
    t = token.lower()
    return t[:-1] if len(t) > 3 and t.endswith("s") else t


def term_key(term: str) -> str:
    return " ".join(norm(t) for t in tokens(term))
