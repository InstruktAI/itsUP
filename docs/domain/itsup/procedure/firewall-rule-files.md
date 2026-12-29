---
description: Serve each computer's own Little Snitch rule file from an itsUP deployment — change the file in the private repository, let the host pull it, and confirm that the computer fetches the new version.
activation_trigger: Use when an outbound firewall on a developer's Mac holds back or asks about a connection of a program that agents start or use, or when such a program gets a new version, path or destination.
---
# Firewall Rule Files — Procedure

## Goal

Every Mac with Little Snitch has the rules that agents and their tools need on
it, kept in git, so that nobody answers prompts and the filter stays on. This
procedure delivers the file. Little Snitch's own `.lsrules` format decides what
a rule may say.

## Preconditions

- The deployment serves its `GET /file` endpoint over HTTPS to the local network.
- `itsup` works on this machine and both desired-state repositories are clean.
- The `secrets/` repository is private. These files name home directories, so
  they go into no public repository.

## Steps

1. **Find the program and the destination.** Take the resolved path of the
   program on the computer that has the problem, or its code identity when it is
   signed with a team identifier. Name the program that starts it as well, when
   an application or a service does.
2. **Pull.** Run `itsup pull`.
3. **Change the computer's file.** It is `little-snitch/<computer>.lsrules` in
   the `secrets/` repository. It stays unencrypted, because Little Snitch reads it
   as it is served. Add the rule with its destinations and
   port. Keep the rule of an earlier version of a tool beside the new one.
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
  fetched it yet, or the rule arrived disabled. Its developer updates the rule
  group and turns "Disable new allow rules" off.
- **The computer is away from the local network:** it keeps the rules it has and
  fetches the next version when it is back.
