---
source_sha256: 31cf59134aa68af353fd062cd2a186f6e84328c9bfbda70775158b895b1ad34e
model: claude-opus-5-5
---
- OpenSnitch DB = SQLite file resolved from `OPENSNITCH_DB` env override, default `/var/lib/opensnitch/opensnitch.sqlite3` (`monitor/constants.py:18`); policy applies to whatever path it resolves to.
- MUST treat OpenSnitch DB as read-only and issue `SELECT` queries only -- durable forensic audit log whose reverse-DNS deny blocks (rule `0-deny-arpa-53`, on host `0-deny-always-arpa-53`) confirm threats and validate blacklist cleanup.
- NEVER issue `DELETE`, `UPDATE`, `INSERT`, or any schema-altering statement against the OpenSnitch DB.
- NEVER `mv`, `cp`, `rm`, rename, truncate, or otherwise touch the DB file or its journal/WAL siblings -- destroys forensic evidence and breaks monitor confirmation (`monitor/opensnitch.py`, `bin/monitor.py:cleanup_blacklist`).
- MUST handle false positives by editing `data/whitelist/whitelist-outbound-ips.txt`, `data/blacklist/blacklist-outbound-ips.txt`, and iptables rules; NEVER remove rows from the OpenSnitch DB.
- MUST route any new code reading OpenSnitch data through existing `SELECT`-only readers `monitor/opensnitch.py:OpenSnitchIntegration` (`get_recent_block_count`, `get_all_arpa_blocks`, `monitor_blocks`) and `bin/monitor.py:cleanup_blacklist`; any write, move, or delete against the DB file is a policy violation.
- scope = OpenSnitch SQLite DB at default or `OPENSNITCH_DB` path; all agents and operators via monitor code, `--use-opensnitch` integration, or ad-hoc `sqlite3` sessions; no exceptions.
