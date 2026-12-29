from pydantic import BaseModel, Field, field_serializer, field_validator
from typing import Optional, Dict, Any, Literal, List
from datetime import datetime
from decimal import Decimal
from enum import Enum

# This file contains the Pydantic schemas for the AI functionality of SpendSense. It defines the request and response models, time ranges, intent types, and parsed intent structures used for interpreting and handling user queries through the AI system.


# AI Request Schema
class AIRequest(BaseModel):
    query: str  # Natural language query
    context: Optional[List[str]] = None  # Conversation history
    filters: Optional[Dict[str, Any]] = None  # Additional context for the AI
    top_n: Optional[int] = Field(1, ge=1, le=10)  # Number of suggestions/responses
    household_id: Optional[int] = None  # which view to answer for; membership is checked on the server

    @field_validator("query")
    @classmethod
    def query_not_empty(cls, v: str):
        if not v.strip():
            raise ValueError("Query cannot be empty")
        return v

# AI Response Schema
class AIResponse(BaseModel):
    response: str
    data: Optional[Dict[str, Any]] = None
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)
    suggestions: Optional[List[str]] = None  # Optional alternative responses or actions
    next_action: Optional[str] = None  # AI suggested next action
    execution_status: Optional[str] = None  # e.g., "success", "failed"
    timestamp: datetime = Field(default_factory=datetime.utcnow)

    @field_serializer("data")
    def _money_as_numbers(self, data):
        # Database sums come back as Decimal; send them as JSON numbers, not strings
        def plain(v):
            if isinstance(v, Decimal):
                return float(v)
            if isinstance(v, dict):
                return {k: plain(x) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [plain(x) for x in v]
            return v
        return plain(data)

# Time range for intents
class TimeRange(BaseModel):
    day: Optional[int] = Field(None, ge=1, le=31)
    month: Optional[int] = Field(None, ge=1, le=12)
    year: Optional[int] = Field(None, ge=2000, le=2100)
    week: Optional[int] = Field(None, ge=1, le=53)
    quarter: Optional[int] = Field(None, ge=1, le=4)
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None

# Supported intent types
class IntentType(str, Enum):
    monthly_total = "monthly_total"
    category_breakdown = "category_breakdown"
    spending_trend = "spending_trend"
    highest_spend_category = "highest_spend_category"
    compare_months = "compare_months"
    forecast = "forecast"
    detect_anomalies = "detect_anomalies"
    budget_suggestions = "budget_suggestions"
    highest_expense = "highest_expense"
    advice = "advice"
    budget_check = "budget_check"
    goal_status = "goal_status"  # progress / forecast for savings goals
    suggest_budget = "suggest_budget"
    create_expense = "create_expense"
    unknown = "unknown"  # query didn't match anything the app can answer

class QueryType(str, Enum):
    summary = "summary"
    advice = "advice"
    forecast = "forecast"

# Parsed intent structure
class ParsedIntent(BaseModel):
    intent: IntentType
    time: Optional[TimeRange] = None
    category: Optional[str] = None
    filters: Optional[Dict[str, Any]] = None  # e.g., merchant, tag, payment method
    raw_query: Optional[str] = None  # Original user query for debugging
    query_type: Optional[QueryType] = QueryType.summary

    @field_validator("category")
    @classmethod
    def normalize_category(cls, v: Optional[str]):
        """Normalize category names to lowercase and remove extra whitespace."""
        return v.strip().lower() if v else v