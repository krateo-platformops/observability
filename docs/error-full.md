---
type: Configuration
title: The error_full field
description: What the platform does with the log field error_full, once, for every program that handles logs.
tags: [observability, logs]
timestamp: 2026-12-23T00:00:00Z
---

# The error_full field

This page is the one definition of the log field `error_full` and of what is done with it. A program may write a longer diagnostic text into this field; it is meant for short-term debugging and off by default.

The programs that handle logs carry the same sample lines (`tests/fixtures/error-full-lines.json`) and check against them.

## The rule

**The field** is any JSON object key named exactly `error_full`, at any depth, in a log line that is JSON text, written plainly or with `\uXXXX` escapes for any of its letters; and any log or resource attribute named `error_full`, at any depth, and a body that is a map.

**Its value is never stored and never leaves the cluster.** It is removed at intake, before anything is written, so every later reader is covered at once:

| Where | What happens |
|---|---|
| attribute `error_full` on a record or its resource | deleted; inside a group or a map (`a.error_full`, a nested value) it is deleted too, the attributes of that record being flattened first; if the name is still in them (a list holding a map, a value) all the record's attributes are deleted and the record stays |
| line is a JSON object with `error_full` at the top level | the key is removed; the other fields stay (the line comes out compact, keys sorted) |
| the name still appears after that: nested key, JSON that does not parse (cut, colour codes, stack trace), the name inside another field's text, plain text | the Body is replaced by `log line withheld: it contained a field that is not stored`; time, resource and level stay, so the error line is not lost |

Where: the node agent's `transform` processor (`charts/otel-collector-daemonset`), for every log pipeline and for the tenant shippers, which copy its statements. Built in, always, not a value. The export collector (`charts/otel-collector-export`) has a second, built-in check on every destination: a log record that still carries the field is **dropped**, because it did not come through the node agent's rules.

Cost: every log line passes two plain substring searches (`error_full`, `\u00`); only a line holding one of them is parsed. Measured in `tests/error-full-docker.py --cost`.

## What this does not cover

- **Metrics and traces.** The rule is for logs.
- **Rows stored before the rule.** The field is new: no released program writes it yet.

## Programs other than the collector

A program that reads container logs from somewhere else (the pod log, a file) and passes them on must apply this rule to what it passes on: remove the key, withhold what still holds the name, and cut only after removing.
