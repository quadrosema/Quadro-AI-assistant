# config/domain_keywords.py

TECH_KEYWORDS = {"gpu", "nvidia", "cpu", "hardware", "computex", "switch", "playstation", "ps5"}
GAMING_KEYWORDS = {"game", "gaming", "dlc", "release", "trailer", "gameplay", "xbox", "steam", "playstation", "ps5"}
AI_KEYWORDS = {"llm", "model", "training", "agent", "neural", "dataset", "fine-tune", "benchmark"}

REALTIME_KEYWORDS = {
    "weather", "forecast", "will it rain", "is it hot", "is it cold",
    "look up", "lookup", "google",
    "what's happening", "whats happening",
    "last hour", "last 24", "last 48",
    "tonight", "patch notes", "breaking news",
    "news", "released", "announced", "announcement",
    "current price", "stock price", "crypto price", "exchange rate",
}

MEMORY_READ_KEYWORDS = {
    "what do you know about me", "tell me about me", "my profile",
    "what's in my memory", "whats in my memory",
    "what do you remember", "what do you know",
    "what have you stored", "what have you saved",
    "what's in your memory", "whats in your memory",
    "what's in your vault", "whats in your vault",
    "my preferences", "what are my preferences",
    "do you know me", "you know nothing about me",
    "tell me everything you know", "what have i told you",
}

SYSTEM_QUERY_KEYWORDS = {
    "cpu", "ram", "vram", "gpu", "network", "system metrics", "telemetry", "usage"
}

EPHEMERAL_KEYWORDS = {
    "weather", "temperature", "forecast", "humidity", "wind speed",
    "will it rain", "is it hot", "is it cold",
    "who won", "score", "final score", "match result", "game result",
    "standings", "league table",
    "what time is it", "what day is it", "what's the date", "current time",
    "time in", "time zone",
    "price of", "stock price", "exchange rate", "crypto price",
    "how much is", "how much does",
    "how long until", "distance to",
    "capital of", "population of", "who is the president",
}

FORCE_ARCHIVE_KEYWORDS = {"remember", "save this", "note this", "add to vault", "archive this"}
