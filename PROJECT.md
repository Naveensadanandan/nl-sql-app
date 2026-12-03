# Meridian: Project Overview

**Ask your data a question in plain English and get a trustworthy answer.**

> This page explains what the app is and why it exists, without the technical detail.
> For setup, architecture and internals, see [README.md](README.md).

---

## The problem

Most business users can't write SQL, so every data question waits in a queue for an analyst.
Tools that turn questions into SQL exist, but they tend to fail on real business data in two ways:

1. **They can't match how people describe things.** Someone asks about "5l coconut oil", but the
   database stores `5000 ml Coconut Oil`. The query finds nothing, or finds the wrong thing.
2. **They make up business meanings.** Ask for "our best customers" or "super routes" and the tool
   silently invents a definition. Ask again tomorrow and you might get a different one. Nobody can
   tell where the number came from.

An answer you can't trust is worse than no answer.

## What Meridian does

You connect your data, by **uploading CSV files** or **connecting a Postgres database**, and then
ask questions in everyday language:

> *"What were total sales of 5l coconut oil last month?"*
> *"Who are our best customers this year?"*

For each question, Meridian:

- **Returns the answer as a table**, along with the SQL query that produced it.
- **Understands everyday wording.** It matches "5l coconut oil" to the product as it is actually
  stored, and tells you it did.
- **Uses your company's definitions.** Business terms like "best customers" come from a shared
  glossary. If a term isn't defined yet, the app drafts a definition from your actual data and
  shows it to you. If your data can't support the term, it asks you what you mean instead of guessing.
- **Explains how it read your question.** Every answer lists the definitions it used, the values it
  matched, and any assumptions it made, so you can check the logic rather than trust a black box.

## Why you can trust Meridian

- **Consistent.** Once a term has a definition, the same question gets the same answer every time.
- **Traceable.** Every business term in an answer points to a definition you can see.
- **Under your control.** Your team reviews, edits and approves definitions on the
  **Semantic layer** page. Approved definitions become the company's shared vocabulary.
- **Safe.** The app only ever reads data. It can't change or delete anything, and every query is
  checked and limited before it runs.
- **Private.** Each organisation's data, definitions and history are kept separate. Database
  passwords are stored encrypted.

## Who it's for

- **Business users** (sales, operations, finance) who need numbers without writing SQL.
- **Analysts and data owners** who want to define business terms once and have everyone use
  them consistently.
- **Teams** who want self-service answers without giving up accuracy or control.

## How it works, in one picture

```
  Your question ──▶ Understand it ──▶ Match your words  ──▶ Look up your     ──▶ Write and check
  in plain English  (is it a data     to real values in     business           a safe, read-only
                     question?)        your data             definitions        query
                                                                                     │
  Answer table  ◀── Explain how the ◀────────────────────────────────────── Run it ◀─┘
  + explanation     question was read
```

## Where the project stands

The project is at **version 0.1**, an MVP. It already supports:

- Sign-up and login, with a separate workspace for each organisation
- CSV upload and Postgres connections, including choosing which tables can be queried
- Plain-English questions answered with a result table, the SQL, and an explanation
- Matching everyday wording to stored values
- A business glossary that grows with use, and a page to review and approve definitions

Planned next:

- Suggested follow-up questions
- Turning vague questions into a few clear options to choose from
- Follow-up questions in a conversation
- Performance tuning, monitoring and deployment hardening

The phase-by-phase roadmap is in [docs/development-plan.md](docs/development-plan.md).
