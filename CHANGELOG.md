# Changelog

## [0.1.4] - 2026-12-09

- Send `/compact` to give the agent a shorter version of a long chat. It keeps recent messages and key details from earlier ones. You can still scroll back through the whole conversation.
- Anyone who can chat can use `/clear` or `/clearcontext` to start fresh in their own tab. This clears the summary too and keeps the transcript.
- Repeating a contact draft request keeps your original wording. If a request times out, you choose whether to try again.
- In the Hermes private beta, `/status` now shows how the connection is set up.

## [0.1.3] - 2026-11-27

- Attach a PDF and ask a question in the same message. For longer documents, the agent cites the pages it used. Scanned PDFs need a searchable text layer.

## [0.1.2] - 2026-11-27

- Each tab has its own conversation. The agent replies in the tab where you messaged it.
- Owners can use `/clear` or `/clearcontext` to start fresh in a tab and keep the transcript.
- Send a ZIP of text files with your question. The agent tells you if it skips a file or shortens the text.
- The agent keeps its assistant role even when its contact name changes.
- Text attachments keep their file extensions when renamed. Receiving the same attachment twice preserves the original file.
- Hermes can read text files and ZIPs you send with a question.
