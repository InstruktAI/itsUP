---
description: Update a Mac's Little Snitch rule file in the private repository and verify the Mac receives it.
activation_trigger: When a Mac needs a Little Snitch rule file served or updated through itsUP, including after a program changes path or a connection is held back.
---
# Firewall Rule Files — Procedure

## Goal

A Mac on which Little Snitch asks about connections has the rules for the
programs with a lasting signature that agents and services need there, kept in
git. This procedure delivers the file. Little Snitch's own `.lsrules` format
decides what a rule may say.

## Preconditions

- Little Snitch on that Mac asks. Where its silent mode allows and records, no
  rule file is needed and none is made: silent mode lets through what no rule
  matches, and an allow rule that matches a program whose signature does not
  satisfy it still raises an alert and holds the program back.
- The deployment serves its `/file` endpoint over HTTPS to the local network and
  answers `HEAD` as well as `GET` there. Little Snitch asks with `HEAD` whether
  the file changed, and keeps the version it has when that is refused.
- `itsup` works on this machine and both desired-state repositories are clean.
- The `secrets/` repository is private. These files name home directories, so
  they go into no public repository.

## Steps

1. **Find the program Little Snitch judges.** Its alert names the connecting
   program and how that is signed, and the signature decides whether a rule lasts:
   - Signed by Apple or with a team identifier: name its code identity.
   - Signed with one lasting certificate of another authority, such as the
     computer's own: name its resolved path.
   - Signed ad hoc, as programs from Homebrew are, or not at all: add no rule.
     Little Snitch ties it to that one build, and it stops applying at the next
     update. Tell the computer's owner, who chooses between answering after
     updates and having Little Snitch allow and record.
2. **Pull.** Run `itsup pull`.
3. **Change the computer's file.** It is `little-snitch/<computer>.lsrules` in
   the `secrets/` repository. It stays unencrypted, because Little Snitch reads it
   as it is served. Add the program.
4. **Commit and push** with `itsup commit`. The host pulls the repository in its
   reconcile run; confirm that run as `itsup/procedure/gitops-workflow`
   describes.
5. **Confirm what is served.** On the computer itself, fetch
   `https://<itsup-host>/file?path=<host-install-root>/secrets/little-snitch/<computer>.lsrules`,
   with the install root of the container host, and compare the answer with the
   committed file.
6. **Subscribe a new computer once.** Its developer adds that address in Little
   Snitch under **+ → Remote Rule Group**, turns off "Disable new allow rules"
   and chooses the shortest update interval. The address stays the same, so this
   is never repeated.
7. **Confirm the connection.** Once the computer has fetched the file, have the
   program that was held back make its connection again.

## Outputs

- The computer's rule file, committed and served.
- The connection that was held back, made.

## Recovery

- **The address answers not-found:** the host has not pulled yet, or the path
  names another file. Read the reconcile run and the host's checkout.
- **The file is served and the connection is still held:** the computer has not
  fetched it yet, the rule arrived disabled, or the program is signed ad hoc or not at all. The
  access log of the host shows whether the computer fetched it. Its developer
  updates the rule group and turns "Disable new allow rules" off.
- **The Mac is in silent mode and still asks about a program or holds it back:**
  an allow rule matches the program, or the application that starts it, and the
  program's signature does not satisfy the rule. A rule in the served file does
  not help. With their owner's word and after a backup, switch those allow rules
  off on that Mac; `littlesnitch export-model` shows them.
- **The computer is away from the local network:** it keeps the rules it has and
  fetches the next version when it is back.
