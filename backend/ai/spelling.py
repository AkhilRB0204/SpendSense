import re
import difflib
from functools import lru_cache

"""
Cleans up a user's query before the parser reads it, so typos and missing
spaces don't send the question down the wrong path.

- Splits run-together words: "thismonth" -> "this month", "categorybreakdown" -> "category breakdown"
- Corrects misspelled keywords: "budjet" -> "budget", "octobr" -> "october"

Only words the parser acts on (KEYWORDS) are correction targets, and a correction
must keep the first letter, so ordinary words like "doctor" aren't turned into "october".
"""

MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august',
          'september', 'october', 'november', 'december']

CATEGORIES = ['food', 'rent', 'entertainment', 'utilities', 'transportation', 'health', 'shopping']

# Words the parser looks for; misspellings get corrected to these
KEYWORDS = set(MONTHS) | set(CATEGORIES) | {
    'forecast', 'predict', 'projection', 'trend', 'trends', 'pattern', 'patterns', 'history',
    'compare', 'comparison', 'versus', 'anomaly', 'anomalies', 'unusual', 'weird', 'strange',
    'outlier', 'outliers', 'suspicious', 'budget', 'budgets', 'save', 'saving', 'savings',
    'reduce', 'advice', 'insight', 'insights', 'tip', 'tips', 'recommend', 'recommendations',
    'biggest', 'largest', 'highest', 'expensive', 'expense', 'expenses', 'category',
    'categories', 'breakdown', 'divided', 'split', 'spent', 'paid', 'bought', 'spend',
    'spending', 'total', 'month', 'months', 'year', 'check', 'status', 'progress', 'track',
    'transactions', 'costs', 'cost', 'money', 'groceries', 'suggest', 'should', 'most',
}

# Common words that are never corrected, but can be pieces when splitting run-together text
FILLER = {
    'i', 'a', 'an', 'the', 'my', 'me', 'on', 'in', 'of', 'for', 'to', 'and', 'or', 'is', 'am',
    'are', 'was', 'how', 'much', 'did', 'do', 'does', 'have', 'has', 'what', 'whats', 'where',
    'which', 'when', 'why', 'this', 'last', 'next', 'over', 'past', 'some', 'any', 'show', 'give',
    'tell', 'go', 'goes', 'vs', 'per', 'each', 'by', 'can', 'could', 'will', 'it', 'be', 'up',
    'out', 'back', 'cut', 'help', 'set', 'log', 'add', 'top', 'so', 'far', 'with', 'from', 'at',
    'that', 'you', 'we', 'your', 'our', 'there', 'all', 'about',
    'rest',  # "the rest of the month" must not be corrected to "rent"
}

VOCAB = KEYWORDS | FILLER

# Common misspellings of everyday words that fuzzy matching can't safely fix
# (correcting them in general would also turn "list" into "last", "nest" into "next")
TYPOS = {
    'ovr': 'over', 'ths': 'this', 'thsi': 'this', 'tihs': 'this', 'lst': 'last', 'lsat': 'last',
    'nxt': 'next', 'mch': 'much', 'muhc': 'much', 'payed': 'paid', 'pyed': 'paid', 'hwo': 'how',
}


@lru_cache(maxsize=4096)
def _correct(word: str) -> str:
    """Return the closest keyword with the same first letter, or the word unchanged."""
    if word in TYPOS:
        return TYPOS[word]
    if word in VOCAB or not word.isalpha() or len(word) < 3:
        return word
    # A keyword plus an ending is a different real word ("healthy", "budgeted"), not a typo
    if any(word == k + end for k in KEYWORDS for end in ('y', 's', 'es', 'ed', 'er', 'ing', 'ly')):
        return word
    candidates = [k for k in KEYWORDS if k[0] == word[0]]
    if len(word) <= 3:
        # too little to go on: "mch" must not become "march" and silently filter by month
        candidates = [k for k in candidates if k not in MONTHS]
    match = difflib.get_close_matches(word, candidates, n=1, cutoff=0.75)
    return match[0] if match else word


@lru_cache(maxsize=4096)
def _split(word: str) -> str:
    """Split run-together text into known words, using as few pieces as possible."""
    if word in VOCAB or word in TYPOS or not word.isalpha() or len(word) < 5:
        return word
    n = len(word)
    best = [None] * (n + 1)  # best[i] = shortest list of known words spelling word[:i]
    best[0] = []
    for i in range(1, n + 1):
        for j in range(max(0, i - 15), i):
            piece = word[j:i]
            known = piece in VOCAB or piece in TYPOS
            if best[j] is not None and known and (len(piece) > 1 or piece in ('i', 'a')):
                if best[i] is None or len(best[j]) + 1 < len(best[i]):
                    best[i] = best[j] + [piece]
    if best[n] and len(best[n]) > 1:
        return ' '.join(TYPOS.get(piece, piece) for piece in best[n])  # "ovrbudget" -> "over budget"
    return word


def clean_query(query: str) -> str:
    """Split run-together words and fix misspelled keywords in an already-normalized query."""
    # "october2026" -> "october 2026"
    query = re.sub(r'(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])', ' ', query)
    words = []
    for token in query.split():
        # split first, so "thismonth" isn't mistaken for a typo of "months"
        fixed = _split(token)
        words.append(fixed if fixed != token else _correct(token))
    return ' '.join(words)
