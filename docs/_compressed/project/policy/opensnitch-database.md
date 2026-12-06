---
source_sha256: 41a69bc8faf22523a55c5797506ce579a90e67e30937e26fd77d73ec99204403
model: gemini-4-neon
---
- OpenSnitch DB = SQLite file resolved from `OPENSNITCH_DB` env override, default `/var/lib/opensnitch/opensnitch.sqlite3` (`monitor/constants.py:18`); policy applies to whatever path it resolves to.
- MUST treat OpenSnitch DB as read-only and issue `SELECT` queries only -- durable forensic audit log whose `0-deny-arpa-53` reverse-DNS blocks confirm threats and validate blacklist cleanup.
- NEVER issue `DELETE`, `UPDATE`, `INSERT`, or any schema-altering statement against the OpenSnitch DB.
- NEVER `mv`, `cp`, `rm`, rename, truncate, or otherwise touch the DB file or its journal/WAL siblings -- destroys forensic evidence and breaks monitor confirmation (`monitor/opensnitch.py`, `bin/monitor.py:cleanup_blacklist`).
- MUST handle false positives by editing `data/whitelist/whitelist-outbound-ips.txt`, `data/blacklist/blacklist-outbound-ips.txt`, and iptables rules; NEVER remove rows from the OpenSnitch DB.
- MUST route any new code reading OpenSnitch data through existing `SELECT`-only readers `monitor/opensnitch.py:OpenSnitchIntegration` (`get_recent_block_count`, `get_all_arpa_blocks`, `monitor_blocks`) and `bin/monitor.py:cleanup_blacklist`; any write, move, or delete against the DB file is a policy violation.
- scope = OpenSnitch SQLite DB at default or `OPENSNITCH_DB` path; all agents and operators via monitor code, `--use-opensnitch` integration, or ad-hoc `sqlite3` sessions; no exceptions.
