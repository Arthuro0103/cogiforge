---
type: worksheet
status: in-progress
---

# Worksheet: consult-notes, without finding the note, it does not answer

## What it does

Answers a practical day-to-day question **only with what your notes say**, citing the note behind each
claim and its grade of evidence. If the notes do not cover it, it says "your notes do not cover this", and any common
sense that comes along is **labeled** as common sense. Each answer that passes the citation check is logged without the question, so you can
measure which notes were used for anything.

## The pain it solves

Whoever takes many notes and consults few accumulates notes that "are not used for anything". Worse: when the assistant
answers from memory, it mixes what you wrote with what it thinks, and you do not know which is which.

## Inside

- **Each claim points to a note.** Number, mechanism and recommendation come with the link beside them.
- **Not finding is an answer.** No number, study or source from memory.
- **Grade of evidence alongside.** A note with an evidence field states the grade; a note without the field is called
  "ungraded". Raising a grade requires opening the source.
- **Separate currencies**: health, time and energy, money, freedom. They are not converted into one another; the
  choice belongs to whoever asks.
- **Safety stop before anything else**: a real emergency and risk to life go to your country's emergency
  service, before any note. Medication and dose are not decided by notes.
- **Consultation log, written by the tool.** `python3 tools/ask.py cite <answer> --log` appends one line to
  `vault/memory/ask-log.jsonl`: the date and the notes the answer cited, and **never the question**. It writes only when
  every citation exists, and `search` never writes. The file is in `.gitignore`: it stays on your machine.
- **What was missing goes in the answer only.** It is not logged, so a gap is not counted for you: if the same gap
  comes back three times, you notice it and decide on the agenda for a new note.
- **The number that matters:** which notes were used for something and which never appeared. `tools/usage.py` reads
  the log and counts a note cited by an answer as used.

## What belongs to the author, and what is method

| belongs to the author (swap or cut) | is method (take it) |
|---|---|
| their notes and the areas they cover | a claim only with a note beside it |
| their health topics and what they take | say "does not cover" instead of inventing |
| the exact format of the evidence field | label common sense and grade of evidence |
| the search order across their folders | log date and notes cited, never the question, and count the notes that never appear |

## What it costs

It is only worth it with **enough notes on the subject**. With a small collection, almost every answer will be "does not
cover", which is honest but not very useful: before adapting, count the notes on the topic.

## When NOT to use

A decision with several paths and real cost (that is a case for looking from different angles), text to publish,
or a question about code or about the workbench itself.

## Questions to decide whether it fits you

1. When was the last time you had a note about something and decided without consulting it?
2. How many of your notes cover the topics you usually ask about?
3. Do you prefer the answer to come only from the collection, or do you accept common sense as long as it is labeled?
