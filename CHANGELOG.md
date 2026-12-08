# Changelog

## [Unreleased]

### Added

- Anyone with chat access can use `/compact` in their own tab. Local and Venice chats keep recent messages and excerpts from earlier exchanges. The Hermes gateway plugin uses Hermes’s built-in compression.

### Fixed

- Hermes `/status` describes the configured connection. It previously implied that the gateway had passed a live check.

- Anyone who can chat with the agent can now use `/clear` or `/clearcontext` to reset their own tab's model context and keep its transcript. Both commands appear in `/help`.

## [0.1.3] - 2026-11-27

### Added

- **PDF attachments.** Send a PDF with selectable text and ask a question in the same message. For longer documents, the agent picks relevant passages and lists their page numbers. Scans without a text layer need OCR before sending.

## [0.1.2] - 2026-11-27

### Added

- **Conversation tabs.** The agent replies in the tab where you messaged it. Each tab has its own chat context.
- **Clear chat context.** The owner can send `/clear` or `/clearcontext` to start fresh in the current tab and keep its transcript.
- **ZIP attachments.** Send a ZIP of supported text files with your question. The agent tells you when it skips entries or shortens the text to fit the model.

### Fixed and improved

- The default prompt gives the agent a consistent assistant role across generated contact names.
- Text attachments keep their extensions when filenames are shortened or sanitized. A duplicate delivery preserves the file the agent already received.
- Hermes now gets the text from supported files and ZIPs along with your question.
