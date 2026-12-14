"""Process-wide counters for what the free providers are doing: calls, 429s, fallbacks, circuit trips.
Process-local counters reset when the service restarts."""
from collections import Counter

counters: Counter = Counter()
