import re
from datetime import datetime, timedelta
from typing import Optional
from .intents import identify_intent, identify_query_type
from .schemas import ParsedIntent, IntentType, TimeRange, QueryType
from .spelling import clean_query

"""
This file handles turning a user's natural language query into something
the backend can actually work with.

It does NOT:
- Talk to the database
- Build responses
- Handle auth or permissions

All it does is figure out what the user is asking for and pull out
useful pieces like intent, time, and category.
"""

CATEGORIES = ['food', 'rent', 'entertainment', 'utilities', 'transportation', 'health', 'shopping']

# Evidence that a question is about spending even when no specific intent matched
SPENDING_WORDS = r'\b(spend|spent|spending|spends|total|cost|costs|expense|expenses|money|much|paid|bought|budget)\b'

# Month names; "may" only counts when it isn't the verb ("how much may I spend")
MONTH_PATTERN = r'\b(january|february|march|april|may(?!\s+(?:i|we|you)\b)|june|july|august|september|october|november|december)\b'

def parse_intent(query: str) -> ParsedIntent:
    """
    Parse the user's query and return a structured ParsedIntent object.
    """
    normalized_query = clean_query(_normalize_query(query))
    intent = _detect_intent(normalized_query)
    time_range = _extract_time(normalized_query)
    category = _extract_category(normalized_query)
    filters = _extract_filters(normalized_query)

    # Nothing recognized: say so instead of falling back to a spending total
    if intent == IntentType.monthly_total and not (time_range or category or re.search(SPENDING_WORDS, normalized_query)):
        intent = IntentType.unknown

    return ParsedIntent(
        intent=intent,
        time=time_range,
        category=category,
        filters=filters,
        raw_query=query,
        query_type=identify_query_type(normalized_query)  # Uses intents.py mapping
    )

# Internal helper
def _normalize_query(query: str) -> str:
    "Normalize the query by lowercasing and removing punctuation."
    query = query.lower().strip()
    query = re.sub(r'[^\w\s]', '', query)  # Remove punctuation
    return query

# Questions about savings-goal progress only. Merely mentioning a goal ("my goal is to spend less
# on food, how did I do?") is a spending question and must not land here.
GOAL_PROGRESS = [
    r'\b(on track|ahead|behind|keeping up)\b.*\b(savings? )?goals?\b',             # am i on track for my goals
    r'\b(how|hows)\b.*\b(savings? goals?|my goals)\b.*\b(doing|going|coming along|looking|progressing)\b',
    r'\b(when|how long|how soon)\b.*\b(reach|hit|meet|achieve|finish|complete|get to)\b.*\bgoals?\b',
    r'\b(progress|status)\b.*\b(savings? goals?|my goals?)\b',                      # progress on my goal(s)
    r'\b(savings? goals?|my goals?)\b\s+(progress|status)\b',
    r'\bwill i (reach|hit|meet|make)\b.*\bgoals?\b',
]
# "my goal is to ...", "goal was to ...": a goal stated as context for some other question
GOAL_AS_CONTEXT = r'\bgoals? (is|was|are|were) to\b'


def is_goal_progress_question(query: str) -> bool:
    if re.search(GOAL_AS_CONTEXT, query):
        return False
    return any(re.search(p, query) for p in GOAL_PROGRESS)


def _detect_intent(query: str) -> IntentType:
    "Determine the user's intent based on keywords in the query. Order matters: most specific first."

    def has(*words):
        return any(re.search(rf'\b{w}\b', query) for w in words)

    # "I spent $45 on lunch" logs an expense; "how much have I spent..." is a question
    is_question = re.match(r'(how|what|when|where|which|why|did|do|have|has|was|is|am|can|could|should)\b', query)
    if not is_question and re.search(r'\b(i spent|i paid|i bought|add (an )?expense|log (an )?expense|log a)\b', query):
        return IntentType.create_expense
    if is_goal_progress_question(query):  # before "on track" (budgets) and "save" (budget tips)
        return IntentType.goal_status
    if has('forecast', 'predict', 'projection', 'next month', 'will i spend'):
        return IntentType.forecast
    if has('trend', 'trends', 'pattern', 'patterns', 'over time', 'month by month', 'monthly spending', 'history', 'each month', 'per month', 'by month', r'\d+ months', 'past months'):
        return IntentType.spending_trend
    if has('compare', 'comparison', 'vs', 'versus'):
        return IntentType.compare_months
    if has('anomaly', 'anomalies', 'unusual', 'weird', 'strange', 'outlier', 'outliers', 'suspicious'):
        return IntentType.detect_anomalies
    # "am i over my budget" / "did i go over budget" ask for status, not tips
    asks_status = re.search(r'\b(am i|did i|have i|was i)\b.*\bbudget\b', query) and not has('suggest', 'recommend', 'should')
    if asks_status or has('over budget', 'budget status', 'budget check', 'check my budget', 'budget progress', 'on track'):
        return IntentType.budget_check
    if has('suggest budget', 'recommend budget', 'budget recommendation', 'what should my budget', 'how much should i budget', 'set a budget'):
        return IntentType.suggest_budget
    if has('budget', 'budgets', 'save', 'saving', 'savings', 'cut back', 'reduce'):
        return IntentType.budget_suggestions
    if has('advice', 'insight', 'insights', 'tip', 'tips', 'recommend', 'recommendations', 'help me'):
        return IntentType.advice
    if has('biggest', 'largest', 'highest', 'most expensive', 'top expense') and not has('category', 'categories'):
        return IntentType.highest_expense
    if has('category', 'categories') and has('most', 'highest', 'top', 'biggest'):
        return IntentType.highest_spend_category
    if has('breakdown', 'category', 'categories', 'where', 'divided', 'split'):
        return IntentType.category_breakdown
    return IntentType.monthly_total

def _extract_time(query: str) -> Optional[TimeRange]:
    "Extract time-related information from the query."
    now = datetime.now()
    time_range = TimeRange()

    if re.search(r'\bthis month\b', query):
        time_range.month, time_range.year = now.month, now.year
    elif re.search(r'\blast month\b', query):
        prev = (now.replace(day=1) - timedelta(days=1))
        time_range.month, time_range.year = prev.month, prev.year
    elif re.search(r'\bthis year\b', query):
        time_range.year = now.year
    elif re.search(r'\blast year\b', query):
        time_range.year = now.year - 1

    month_match = re.search(MONTH_PATTERN, query)
    year_match = re.search(r'\b(20\d{2})\b', query)

    if month_match:
        time_range.month = datetime.strptime(month_match.group(1), '%B').month
        # Default to the most recent occurrence of that month
        time_range.year = time_range.year or (now.year if time_range.month <= now.month else now.year - 1)
    if year_match:
        time_range.year = int(year_match.group(1))

    return time_range if any([time_range.month, time_range.year]) else None

def _extract_filters(query: str) -> Optional[dict]:
    "Extract extra parameters: number of months for trends, and two months to compare."
    filters = {}

    n_match = re.search(r'\b(\d{1,2})\s*months?\b', query)
    if n_match:
        filters["n_months"] = max(1, min(24, int(n_match.group(1))))

    # Month names, each optionally followed by a year ("october 2025")
    months = re.findall(MONTH_PATTERN + r'(?:\s+(20\d{2}))?', query)
    now = datetime.now()
    if len(months) >= 2:
        (n1, y1), (n2, y2) = months[:2]
        m1, m2 = datetime.strptime(n1, '%B').month, datetime.strptime(n2, '%B').month
        default_year = lambda m: now.year if m <= now.month else now.year - 1
        filters.update(month1=m1, year1=int(y1) if y1 else default_year(m1),
                       month2=m2, year2=int(y2) if y2 else default_year(m2))
    elif re.search(r'\b(this|last) month\b', query) and re.search(r'\bcompare|vs|versus\b', query):
        prev = now.replace(day=1) - timedelta(days=1)
        filters.update(month1=prev.month, year1=prev.year, month2=now.month, year2=now.year)

    return filters or None

def _extract_category(query: str) -> Optional[str]:
    "Extract category information from the query."

    # Whole words only, so "seafood" isn't food and "healthy" isn't health
    for category in CATEGORIES:
        if re.search(rf'\b{category}\b', query):
            return category
    return None

def _infer_query_type(query: str) -> QueryType:
    "Infer the query type based on keywords."
    specific_keywords = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december', '20']
    if any(keyword in query for keyword in specific_keywords):
        return QueryType.specific
    return QueryType.general