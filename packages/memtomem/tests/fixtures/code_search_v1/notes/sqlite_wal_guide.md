> Synthetic content for search regression testing (code_search_v1).

# Storage Architecture

Overview of local write-ahead logging settings for synthetic workloads.

## SQLite Busy Timeout

Configure the connection busy timeout before starting concurrent readers:

```python
def apply_sqlite_pragmas(connection) -> None:
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 10000")
```
