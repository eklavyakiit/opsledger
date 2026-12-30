
import re
from pathlib import Path
from collections import Counter

POLICY_DIR = Path(__file__).parent / "policies"

SYNONYMS = {
    "broken": ["defective", "damaged", "malfunctioning"],
    "damaged": ["defective", "broken"],
    "malfunctioning": ["defective", "broken"],
    "refund": ["reimbursement", "money back"],
    "reimbursement": ["refund"],
    "cancel": ["cancellation"],
    "cancelled": ["cancellation"],
    "late": ["delayed"],
    "delay": ["delayed"],
    "enterprise": ["account tier"],
    "restocking": ["restocking fee"],
}

STOPWORDS = {
    "the", "is", "a", "an", "and", "or", "to", "of",
    "in", "on", "for", "can", "be", "my", "i", "we",
    "what", "how", "does", "do", "are", "was", "it",
    "this", "that", "with", "by", "from", "customer"
}

REGIONAL_TERMS = {"regional", "jurisdiction", "jurisdictions", "region"}
REGIONAL_PAIRS = (
    {"local", "law"}, {"local", "laws"}, {"consumer", "protection"},
    {"shipping", "region"}, {"statutory", "rights"},
)


def is_regional_topic(words):
    return bool(words & REGIONAL_TERMS) or any(pair <= words for pair in REGIONAL_PAIRS)


def tokenize(text):
    """
    Convert text into normalized searchable tokens.
    """
    return re.findall(r"\b[a-z0-9]+\b", text.lower())


def expand_query(query):
    """
    Expand query terms using a small synonym dictionary.
    """
    words = tokenize(query)
    expanded = set(words)

    for word in words:
        if word in SYNONYMS:
            for synonym in SYNONYMS[word]:
                expanded.update(tokenize(synonym))
    if is_regional_topic(set(words)):
        expanded.update(("regional", "verification", "precedence", "protection", "unclear"))

    return expanded


def load_policies():
    """
    Load Markdown documents and split them into sections.
    """
    documents = []

    for path in sorted(POLICY_DIR.glob("*.md")):
        content = path.read_text(encoding="utf-8")

        current_section = path.stem.replace("_", " ").title()
        section_content = []

        for line in content.splitlines():
            heading = re.match(r"^#{1,2}\s+(.+)", line)

            if heading:
                if section_content:
                    text = "\n".join(section_content).strip()

                    if text:
                        documents.append({
                            "document": path.name,
                            "section": current_section,
                            "content": text
                        })

                current_section = heading.group(1).strip()
                section_content = []

            else:
                if line.strip():
                    section_content.append(line.strip())

        if section_content:
            text = "\n".join(section_content).strip()

            if text:
                documents.append({
                    "document": path.name,
                    "section": current_section,
                    "content": text
                })

    return documents


def score_section(query, query_terms, section):
    content_tokens = tokenize(
        section["section"] + " " + section["content"]
    )

    content_counts = Counter(content_tokens)
    score = 0

    for term in query_terms:
        if term not in STOPWORDS:
            score += min(content_counts[term], 3)

    normalized_content = " ".join(
        tokenize(section["content"])
    )
    normalized_query = " ".join(tokenize(query))

    if normalized_query and normalized_query in normalized_content:
        score += 3

    return score


def retrieve_policy(query, top_k=5):
    """
    Retrieve the most relevant policy sections.
    """
    sections = load_policies()
    query_terms = expand_query(query)

    # Show both clauses of a known overlap even when only one matches keywords.
    required = set()
    regional = is_regional_topic(set(tokenize(query)))
    if query_terms & {"window", "enterprise", "tier"} and query_terms & {"refund", "return", "enterprise"}:
        required.update({
            ("return_policy.md", "Section 1: Return Window"),
            ("refund_policy.md", "Section 1: Standard Refund Window"),
            ("account_tiers.md", "Section 3: Enterprise"),
        })
    if query_terms & {"restocking", "fee", "defective", "damaged"}:
        required.update({
            ("refund_policy.md", "Section 2: Restocking Fee"),
            ("warranty_policy.md", "Section 3: Restocking Fee Exception"),
            ("policy_addendum.md", "Section 1: Amendment Date"),
            ("policy_addendum.md", "Section 2: Defective Product Fee Exception"),
            ("policy_addendum.md", "Section 3: Scope"),
        })
    results = []

    for section in sections:
        score = score_section(query, query_terms, section)

        direct_regional = regional and section["document"] == "regional_exceptions.md"
        if score > 0 or direct_regional or (section["document"], section["section"]) in required:
            results.append({
                **section,
                "score": score,
                "citation": (
                    f"[{section['document']}, "
                    f"{section['section']}]"
                )
            })

    results.sort(
        key=lambda item: (regional and item["document"] == "regional_exceptions.md",
                          (item["document"], item["section"]) in required, item["score"]),
        reverse=True
    )

    return results[:max(top_k, len(required), 3 if regional else 0)]


if __name__ == "__main__":
    query = input("Enter your policy question: ")

    results = retrieve_policy(query)

    if not results:
        print("\nNo relevant policy sections found.")
    else:
        for result in results:
            print("\n" + "=" * 60)
            print("Document:", result["document"])
            print("Section:", result["section"])
            print("Score:", result["score"])
            print("Citation:", result["citation"])
            print("\nContent:\n", result["content"])
