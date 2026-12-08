"""Readers for the formats statements actually arrive in.

The CSV readers in `reconbot.ingest` assume someone has already converted a
statement by hand. These modules remove that step: a password-protected PDF goes
in, `Txn` rows come out, and nothing is typed.

One rule runs through all of them: a row that cannot be parsed is counted and
reported, never silently dropped. A dropped row corrupts every total downstream
while leaving the run looking clean, which is the worst failure a reconciliation
tool can have.
"""
