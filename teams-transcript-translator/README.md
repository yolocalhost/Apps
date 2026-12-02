# Teams Transcript Translator

Simple local macOS application for OCR of an English or German Teams transcript and translation to Slovak.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 app.py
```

Run these commands from the repository directory. The window is a native macOS window built with [pywebview](https://pywebview.flowrl.com/); its interface lives in `ui/` (plain HTML, CSS, and JavaScript, no build step) and follows the system light or dark appearance.

The model is loaded from:

```text
~/Downloads/Resources/Models/MiLMMT-46-4B-v0.1-6bit
```

Set `TEAMS_TRANSLATOR_MODEL_PATH` before starting the app to use a different model location.

## Use

The sidebar has four sections: `Live`, `History`, `Vocabulary`, and `Participants`.

### Live

1. Click `Select area` and drag over the Teams live transcript on the primary display. `Esc` or a right click cancels. A preview of the captured area appears, so you can check that it covers the transcript before you start; the toolbar button shows the area size and selects a different area later.
2. Click `Start`. Speaker blocks appear with the original text on the left and the Slovak translation on the right. Lines still being translated show `Translating…`. The view follows new text; when you scroll up, a `Jump to latest` button brings you back.
3. `Show` switches between `Both`, `Slovak` only, and `Original` only.
4. Click `Stop` to save the transcript.

After clicking `Stop`, the current transcript is saved automatically as two UTF-8 text files: one original and one Slovak translation. Each `Start` begins a new transcript: it clears the previous one and `Stop` writes a new file pair under `transcripts/YYYY/MM/DD/` with a time-based filename, so a later session never appends to or continues an earlier file. If the app is closed while OCR is running, the current transcript is saved then as well. If saving fails, the app shows the error and closes only when you close the window again.

### History

`History` lists saved transcripts grouped by day, newest first, with speakers, line count, and a `Notes` badge when meeting notes exist. Search by date or speaker. Select a transcript to read it `Side by side`, in `Slovak`, in the `Original`, or as `Meeting notes`. `Review words` opens it in `Vocabulary`, `Show in Finder` reveals the files, and `Open folder` opens the `transcripts` folder.

### Vocabulary

When transcription is stopped, `Vocabulary` shows the most frequent words of a session with Slovak translations. Choose `Current session` or a saved transcript and the word language; only words from sentences detected in that language are counted. Common helper words, names, and words already marked as known are omitted. Translations appear as the model finishes them.

Select the words you already know and click `Mark as known`; `Undo` in the notification restores them. The known-word list is stored locally in `known_words.txt` and is reused in future sessions. Completed vocabulary translations are cached in `vocabulary_translations.txt`, so reloading the list does not translate the same word again. While transcription runs, the list is paused so the model stays free for the live meeting.

### Participants

Edit names one per line and click `Save`; `Revert` discards unsaved changes. Lines starting with `#` are ignored and duplicates are removed. While transcription runs, OCR uses the changes on the next scan and `Stop` saves them to `names.txt`; while stopped, `Save` writes them immediately.

### Keyboard shortcuts

| Shortcut | Action |
|----------|--------|
| `⌘1` – `⌘4` | Live, History, Vocabulary, Participants |
| `⌘↩` | Start or stop |
| `⌘E` | Edit text, or apply edits while editing |
| `Esc` | Cancel editing or area selection |
| `⌘S` | Save participants |
| `⌘F` | Search history |

### Editing the transcript

`Edit text` turns the live transcript into an editor and pauses live refresh, so OCR updates no longer overwrite what you type. Correct the words that OCR misread and click `Apply edits`; `Cancel` asks before discarding changes.

- The text is read back into phrases. A line that matches a participant name stays a speaker heading, so keep headings on their own line; phrase lines are indented by two spaces and that indentation protects speaker-like text inside a sentence.
- Unchanged lines keep their existing Slovak translation. Edited or newly typed lines are retranslated in the background and the view updates when the model finishes.
- Lines deleted in the editor disappear from the files. Text scanned while you were editing is appended after your corrections.
- Applying edits after `Stop` rewrites the same `_original.txt` and `_translation.txt` pair instead of creating a new one. Pressing `Stop` while editing applies the pending text first.
- Meeting notes are generated from the corrected original when `Stop` saves a new file. Notes are not regenerated for edits applied after `Stop`; rerun `python3 meeting_notes.py --force <transcript>_original.txt` when you want them refreshed.

### Importing meeting attendees

`Participants` can read attendees from the screen, so you do not have to type them:

1. Open the meeting in Outlook or the Teams calendar and click `Tracking` to show the attendee list. Keep this window beside it, not over it.
2. Click `Scan attendees`. The first time, drag over the attendee list; `Change area` selects a different area later.
3. Scroll the list and click `Scan attendees` again until the end of the list. Only new names are added.

Names are added as displayed, including suffixes such as `6076 ED` or `BCR`, and are saved to `names.txt` immediately (after `Stop` while transcription runs). Only text directly above a `Required`, `Optional`, or `Sent on` line counts as an attendee, which skips the meeting description, headings, avatar initials, and e-mail addresses. Names already covered by an existing entry, for example `Plaskur Daniel 6076 ED` when `Plaskur Daniel` exists, are not duplicated. A row cut off at the bottom of the area is picked up after scrolling. OCR can drop diacritics such as `Ćorović` → `Corović`; fix those in the editor and click `Save`.

There is no language switch. OCR reads English and German together, and each sentence is translated from its detected language, so meetings that switch between English and German need no input. Detection uses language-specific function words and German letters (`ä ö ü ß`); a sentence without such hints, such as `OK`, keeps the language of its line or the previous line.

Speaker context is taken from names visible in the current scan and retained between scans. If the selected area starts in the middle of a message and no previous speaker is known, that first fragment remains without a speaker until a name is recognized.

OCR lines belonging to the same visible speaker block are shown as one paragraph. Repeated fragments, shorter OCR fragments, and overlapping revisions are merged when they clearly refer to the same text. Matching ignores diacritics and tolerates small OCR differences, and text that scrolled up after its speaker name left the area is skipped when a recent line already contains it. A line cut off at the top edge of the area is ignored, because it was read in full before it scrolled up. Lines cut off at the bottom or left edge are ignored too. While the captions fill the area and scroll, the topmost line is also ignored unless it is a speaker name, because Teams cuts it at its own pane edge and it was already read lower down. Teams centres its captions, so they shift sideways when the stage width changes, for example when the meeting chat opens or closes. When text touches the left or right edge, the app looks for the speaker-name column next to the area and moves the area to it; if no names are found, or the captions are wider than the area, it asks you to select the area again.

When a speaker returns after another speaker, the speaker heading is shown again. This keeps a short utterance from absorbing the next speaker's text.

Names from `names.txt` are kept as the canonical speaker labels. Teams speaker badges are matched tolerantly: bullet or punctuation noise before and after the name, separated or joined words, stray badge characters, `Name Surname` alone, and the numeric Teams suffix are all recognized, so a badge such as `Vlad Radu | BCR` or `Vlad Radu BCR 6076 ED` still resolves to the configured participant. Numeric Teams suffixes are kept in the label. Message times in Teams chat headings, such as `Freingruber Rene 6076 ED 14:53` or `… 2:54 PM`, are also recognized and kept, even for names not in `names.txt`. Stray letters that OCR reads from the icons next to a live-caption name (`Jim Osborne io`, `Jared Walker co`) are ignored, and so is the avatar's initials line (`JO`) next to that speaker. A participant badge that OCR reads in the middle of a paragraph starts a new speaker block instead of becoming part of the previous speaker's text.

Obvious OCR fragments without normal text, such as `-**+` or `***`, are ignored.

macOS must allow the terminal or Python process to use Screen Recording in System Settings > Privacy & Security.

The OCR and translation are local-only. Screenshots never leave the machine. Transcript text is sent only to the internal ECP LLM for meeting notes, described below.

## Meeting notes for Codex and Copilot

After `Stop` saves a transcript, `meeting_notes.py` runs in the background. It:

1. Removes repeated OCR fragments from `transcript_*_original.txt`.
2. Asks the ECP LLM (`https://llm.ecp.erste.ai/v1`, default model `ECP-DeepSeek-V4.1-Flash-1017`, fallback `ECP-GLM-5.3-Flash`) to correct OCR and Teams speech-recognition errors. It restores participant names from `names.txt`, fixes misheard terms only when the context is clear, and drops unreadable lines. The result is saved as `transcript_*_corrected.txt`; the original file is not changed. If a reply loses more than half of the text, that part stays uncorrected.
3. Asks the ECP LLM for English notes from the corrected text: decisions, facts, action items, open questions, and contacts.
4. Assigns each note to a project folder in `~/Downloads/Projects`, for example `bindplane`. Notes that fit no project use the scope `meetings`.
5. Compares the notes with existing memories in all affected scopes and writes new ones, updates earlier meeting notes, or skips duplicates in the `memory` MCP server (`http://127.0.0.1:8765/mcp`). Memories written by agents or by hand are never rewritten. Each note has scope `repo:<project>`, a title starting with the meeting date (`YYYY-MM-DD: ...`), and tags `meeting`, the note type, and the meeting date.
6. Saves a readable copy next to the transcript as `transcript_*_notes.md`. If the memory server is unreachable, the notes are still saved locally and the error is written into this file.

Newer meetings win. Transcripts are always processed from the oldest meeting to the newest, including with `--all`. A note may update only a memory from the same or an earlier meeting. When a newer memory covers the same subject, notes from older transcripts are skipped, even if they are processed later.

Projects whose `AGENTS.md` tells the agent to run `memory_search` with `tag="meeting"`, such as `bindplane`, then show the notes in every new Codex or Copilot session.

Store the ECP API key once in the macOS Keychain (the command prompts for the key):

```bash
security add-generic-password -U -s "ECP LLM API Key" -a ecp -w
```

`ECP_API_KEY` in the environment overrides the Keychain. The memory token is read from `MEMORY_TOKEN` or the existing Keychain item `aiMemory MCP Token`.

Process older transcripts or retry from the command line:

```bash
python3 meeting_notes.py --all                       # every transcript without a notes file
python3 meeting_notes.py --dry-run transcripts/2026/11/18/transcript_110035_original.txt
python3 meeting_notes.py --force transcripts/2026/11/18/transcript_110035_original.txt
```

Optional settings: `MEETING_NOTES_MODEL`, `MEETING_NOTES_FALLBACK_MODEL`, `MEETING_NOTES_PROJECTS_PATH`, `MEMORY_URL`. Set `TEAMS_TRANSLATOR_MEETING_NOTES=0` to turn off the automatic run after `Stop`.
