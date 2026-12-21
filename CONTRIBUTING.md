# Contributing

Contributions, bug fixes, NSLDS export format fixtures, and servicer-classification improvements are very welcome!

## Privacy Rule for Pull Requests & Issues

- **NEVER include real personal financial documents, unredacted `MyStudentData.txt` exports, real names, SSNs, loan award IDs, EINs, or account numbers** in issues, commits, or pull requests.
- If contributing a new `MyStudentData.txt` parser test fixture (e.g., for an updated FSA export format), replace all personal fields (names, SSNs, DOBs, award IDs, school names, addresses, balances) with clearly synthetic values.

## Development Checklist

1. Keep the runtime **pure Python 3.10+ stdlib** (no required third-party pip packages, no `node_modules`, no bytecode inside cloud-synced folders).
2. Add a regression test in `tests/test_suite.py` for every bug fix or new feature.
3. Preserve all security & audit invariants (loopback `Host` allowlist, session token checks, archived-file CSP/path jail, `vault_lock` around CSV read-modify-write sequences, lossless `append_csv_row`, and `ENUMS` alignment with `AGENTS.md`).
4. Run the full test suite before opening a PR:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_suite.py -v
```
