"""The database answers at most 1,000 rows per request. A list that must be complete (who unsubscribed, who is in an audience) is read
with all_rows()."""


def all_rows(query, order: str = 'id', page: int = 1000) -> list:
    """query is a function that builds the request again (a request object cannot be reused)."""
    out, start = [], 0
    while True:
        rows = query().order(order).range(start, start + page - 1).execute().data or []
        out.extend(rows)
        if len(rows) < page:
            return out
        start += page
