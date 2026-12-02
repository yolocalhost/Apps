from __future__ import annotations

import base64
import difflib
import json
import os
import queue
import re
import subprocess
import threading
import time
import unicodedata
from collections import Counter
from contextlib import suppress
from datetime import datetime
from pathlib import Path

try:
    import webview
except ModuleNotFoundError as exc:
    raise SystemExit(
        "pywebview is missing. Run: python3 -m pip install -r requirements.txt"
    ) from exc

import meeting_notes

try:
    import AppKit
    import Quartz
    import Vision
except ImportError:
    AppKit = None
    Quartz = None
    Vision = None


DEFAULT_MODEL_PATH = (
    Path.home()
    / "Downloads"
    / "Resources"
    / "Models"
    / "MiLMMT-46-4B-v0.1-6bit"
)
MODEL_PATH = Path(
    os.environ.get("TEAMS_TRANSLATOR_MODEL_PATH", str(DEFAULT_MODEL_PATH))
).expanduser()
NAMES_PATH = Path(__file__).with_name("names.txt")
TRANSCRIPTS_PATH = Path(__file__).with_name("transcripts")
KNOWN_WORDS_PATH = Path(__file__).with_name("known_words.txt")
VOCABULARY_TRANSLATIONS_PATH = Path(__file__).with_name("vocabulary_translations.txt")
UI_PATH = Path(__file__).with_name("ui")
PREVIEW_MAX_SIZE = 640
MEETING_NOTES_ENABLED = os.environ.get("TEAMS_TRANSLATOR_MEETING_NOTES", "1") != "0"
SCAN_INTERVAL = 1.0
CAPTURE_STOP_TIMEOUT = 30.0
VOCABULARY_LIMIT = 20
WORD_PATTERN = re.compile(r"[A-Za-zÀ-ž]+(?:['’-][A-Za-zÀ-ž]+)?")
OCR_TEXT_PATTERN = re.compile(r"[A-Za-zÀ-ž]{2,}")
COMPARABLE_WORD_PATTERN = re.compile(r"[A-Za-zÀ-ž0-9]+")
MIN_OCR_OVERLAP_WORDS = 3
OCR_MATCH_RATIO = 0.9
CLIPPED_EDGE_PX = 1.0
# Vision ends a box cut by the right or bottom edge 2 px before it; full lines end 4+ px away.
CLIPPED_FAR_EDGE_PX = 2.5
CAPTION_MARGIN_PX = 12
AREA_FOLLOW_INTERVAL = 5.0
AREA_FOLLOW_MIN_SHIFT = 4
SPEAKER_BADGE_PATTERN = re.compile(
    r"[A-ZÀ-Ž][A-Za-zÀ-ž.'-]*(?:\s+[A-ZÀ-Ž][A-Za-zÀ-ž.'-]*){1,4}"
    r"\s+\d{3,8}(?:\s+[A-Za-zÀ-ž]{2,6})?"
)
NAME_BADGE_PATTERN = re.compile(r"\d{1,8}(?:\s+[A-Za-zÀ-ž]{2,6})?")
KEPT_BADGE_PATTERN = re.compile(r"\d{3,8}(?:\s+[A-Za-zÀ-ž]{2,6})?")
CLOCK_TIME = r"\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?[Mm]\.?)?"
SPEAKER_TIME_PATTERN = re.compile(
    rf"^(?P<prefix>{CLOCK_TIME}\s+)?(?P<label>.+?)(?P<suffix>\s+{CLOCK_TIME})?$"
)
ICON_NOISE_PATTERN = re.compile(r"^[a-z]{1,2}\s+|\s+[a-z]{1,2}$")
AVATAR_INITIALS_LINE_PATTERN = re.compile(r"[A-ZÀ-Ž]{2}")
NAME_MATCH_RATIO = 0.85
BADGED_NAME_MATCH_RATIO = 0.8
ATTENDEE_STATUS_WORDS = frozenset(
    (
        "accept accepted attendee attendees declined organiser organizer optional "
        "required respond responded response sent tentative tracking"
    ).split()
)
ATTENDEE_SKIP_PATTERN = re.compile(r"[@:/\"“”]")
AVATAR_INITIALS_PATTERN = re.compile(r"^[A-ZÀ-Ž]{1,3}\s+(?=\S+\s+\S)")
ATTENDEE_STATUS_MATCH_RATIO = 0.75
STOPWORDS = {
    "English": frozenset(
        (
        "a about after all also am an and any are as at be because been before being "
        "but by can could did do does doing for from had has have he her here hers "
        "him his how i if in into is it its just me more most my no not of on or "
        "our ours she should so some than that the their theirs them then there "
        "these they this those to too was we were what when where which who why will "
        "with would you your yours"
        ).split()
    ),
    "German": frozenset(
        (
        "aber alle allem allen aller alles als also an andere auch auf aus bei bin "
        "bis da dann das dass dein dem den der des die dies doch du durch ein eine "
        "einer eines eine es für gegen hat haben hier ich im in ist ja kein keine "
        "mit nach nicht noch nur oder ohne sehr sie sind so über um und vom von vor "
        "war was weil weiter wie wir wo zu zum zur"
        ).split()
    ),
}
OCR_LANGUAGES = ["de-DE", "en-US"]
# "am" and "will" are common German words too ("am Montag", "ich will").
ENGLISH_ONLY_WORDS = STOPWORDS["English"] - STOPWORDS["German"] - {"am", "will"}
GERMAN_ONLY_WORDS = STOPWORDS["German"] - STOPWORDS["English"]
GERMAN_LETTER_PATTERN = re.compile(r"[äöüßÄÖÜ]")
SENTENCE_BREAK_PATTERN = re.compile(r"(?<=[.!?])\s+(?=[A-ZÀ-Ž0-9_\"„“])")
TRANSLATION_CACHE_LIMIT = 5000

events = queue.Queue()
translation_requests = queue.Queue()
translation_worker_lock = threading.Lock()
vocabulary_translation_lock = threading.Lock()
translation_worker = None
vocabulary_translations = {}
state = {
    "running": False,
    "session": 0,
    "capture_thread": None,
    "region": None,
    "entries": [],
    "next_entry_id": 0,
    "active_entry_id": None,
    "revision_entry_id": None,
    "area_checked_at": 0.0,
    "clip_warned": False,
    "current_speaker": "",
    "model": None,
    "tokenizer": None,
    "last_language": "English",
    "translation_cache": {},
    "transcript_saved": False,
    "saved_paths": None,
    "names": [],
    "saved_names": [],
    "names_dirty": False,
    "attendee_region": None,
}


def normalize_names(lines):
    names = []
    seen = set()
    for line in lines:
        name = line.strip()
        key = name.casefold()
        if not name or name.lstrip().startswith("#") or key in seen:
            continue
        seen.add(key)
        names.append(name)
    return sorted(names, key=len, reverse=True)


def load_names():
    if not NAMES_PATH.exists():
        return []
    return normalize_names(NAMES_PATH.read_text(encoding="utf-8").splitlines())


def save_names(names):
    normalized = normalize_names(names)
    contents = "\n".join(normalized)
    if contents:
        contents += "\n"
    NAMES_PATH.write_text(contents, encoding="utf-8")


def save_pending_names():
    if not state["names_dirty"]:
        return False
    names = normalize_names(state["names"])
    save_names(names)
    state["names"] = names
    state["saved_names"] = list(names)
    state["names_dirty"] = False
    return True


def load_known_words(path=KNOWN_WORDS_PATH):
    if not path.exists():
        return set()

    known_words = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        language, separator, word = line.partition("\t")
        word = word.strip().casefold()
        if separator and language in STOPWORDS and word:
            known_words.add((language, word))
    return known_words


def save_known_word(source_language, word, path=KNOWN_WORDS_PATH):
    key = (source_language, word.casefold().strip())
    if not key[1] or key in load_known_words(path):
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as known_file:
        known_file.write(f"{key[0]}\t{key[1]}\n")
    return True


def remove_known_words(source_language, words, path=KNOWN_WORDS_PATH):
    if not path.exists():
        return 0
    removed = {(source_language, word.casefold().strip()) for word in words}
    kept = []
    count = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        language, _, word = line.partition("\t")
        if (language, word.strip().casefold()) in removed:
            count += 1
            continue
        kept.append(line)
    write_text_atomic(path, "".join(f"{line}\n" for line in kept))
    return count


def load_vocabulary_translations(path=VOCABULARY_TRANSLATIONS_PATH):
    if not path.exists():
        return {}

    translations = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        language, separator, rest = line.partition("\t")
        word, separator, translation = rest.partition("\t")
        word = word.strip().casefold()
        translation = translation.strip()
        if separator and language in STOPWORDS and word and translation:
            translations[(language, word)] = translation
    return translations


def save_vocabulary_translation(source_language, word, translation):
    key = (source_language, word.casefold().strip())
    translation = translation.strip().replace("\t", " ")
    if not key[1] or not translation:
        return False

    with vocabulary_translation_lock:
        if key in vocabulary_translations:
            return False
        VOCABULARY_TRANSLATIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with VOCABULARY_TRANSLATIONS_PATH.open("a", encoding="utf-8") as translations_file:
            translations_file.write(f"{key[0]}\t{key[1]}\t{translation}\n")
        vocabulary_translations[key] = translation
    return True


vocabulary_translations.update(load_vocabulary_translations())


class AreaSelection:
    """JS API of the full-screen overlay used to drag over a screen area."""

    def __init__(self, kind, callback):
        self._kind = kind
        self._callback = callback
        self._window = None
        self._done = False

    def kind(self):
        return self._kind

    def finish(self, left, top, width, height):
        if self._done:
            return
        self._done = True
        # macOS keeps the overlay below the menu bar, so add its screen position.
        region = (
            int(self._window.x + left),
            int(self._window.y + top),
            int(width),
            int(height),
        )
        self._close(region if width >= 10 and height >= 10 else None)

    def cancel(self):
        if self._done:
            return
        self._done = True
        self._close(None)

    def _close(self, region):
        def close():
            self._window.destroy()
            self._callback(region)

        # pywebview returns this JS call's result through the overlay, so it must
        # still exist then; destroying it first leaves a thread waiting forever.
        timer = threading.Timer(0.15, close)
        timer.daemon = True
        timer.start()


def select_region(kind, callback):
    screen = webview.screens[0]
    selection = AreaSelection(kind, callback)
    selection._window = webview.create_window(
        "Select area",
        url=str(UI_PATH / "select.html"),
        js_api=selection,
        x=screen.x,
        y=screen.y,
        width=screen.width,
        height=screen.height,
        frameless=True,
        easy_drag=False,
        transparent=True,
        on_top=True,
        background_color="#000000",
    )


def preview_data_url(image):
    """Return a small JPEG data URL of a captured CGImage for the area preview."""
    if AppKit is None:
        return None
    width = Quartz.CGImageGetWidth(image)
    height = Quartz.CGImageGetHeight(image)
    scale = min(1.0, PREVIEW_MAX_SIZE / max(width, height, 1))
    if scale < 1.0:
        small_width = max(1, int(width * scale))
        small_height = max(1, int(height * scale))
        context = Quartz.CGBitmapContextCreate(
            None,
            small_width,
            small_height,
            8,
            0,
            Quartz.CGColorSpaceCreateDeviceRGB(),
            Quartz.kCGImageAlphaPremultipliedLast,
        )
        Quartz.CGContextSetInterpolationQuality(context, Quartz.kCGInterpolationHigh)
        Quartz.CGContextDrawImage(
            context, Quartz.CGRectMake(0, 0, small_width, small_height), image
        )
        image = Quartz.CGBitmapContextCreateImage(context)
    bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
    jpeg = bitmap.representationUsingType_properties_(
        AppKit.NSBitmapImageFileTypeJPEG, {AppKit.NSImageCompressionFactor: 0.75}
    )
    return "data:image/jpeg;base64," + base64.b64encode(bytes(jpeg)).decode("ascii")


def capture_image(region):
    if Quartz is None:
        raise RuntimeError(
            "macOS dependencies are missing. Run: python3 -m pip install -r requirements.txt"
        )

    x, y, width, height = region
    image = Quartz.CGWindowListCreateImage(
        Quartz.CGRectMake(x, y, width, height),
        Quartz.kCGWindowListOptionOnScreenOnly,
        Quartz.kCGNullWindowID,
        Quartz.kCGWindowImageDefault,
    )
    if image is None:
        raise RuntimeError(
            "The screen area cannot be captured. Allow Screen Recording in System Settings > "
            "Privacy & Security."
        )
    return image


def recognize_text_boxes(image, languages=OCR_LANGUAGES, language_correction=True):
    """Return (text, left, top, width, height) in pixels, ordered top to bottom."""
    if Vision is None:
        raise RuntimeError(
            "Apple Vision is missing. Run: python3 -m pip install -r requirements.txt"
        )

    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(languages)
    request.setUsesLanguageCorrection_(language_correction)

    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(image, {})
    handler.performRequests_error_([request], None)
    observations = list(request.results() or [])
    observations.sort(key=lambda item: (-item.boundingBox().origin.y, item.boundingBox().origin.x))

    image_width = Quartz.CGImageGetWidth(image) if Quartz is not None else 1
    image_height = Quartz.CGImageGetHeight(image) if Quartz is not None else 1
    boxes = []
    for observation in observations:
        candidates = observation.topCandidates_(1)
        if not candidates:
            continue
        value = str(candidates[0].string()).strip()
        if not value:
            continue
        box = observation.boundingBox()
        boxes.append(
            (
                value,
                box.origin.x * image_width,
                (1 - box.origin.y - box.size.height) * image_height,
                box.size.width * image_width,
                box.size.height * image_height,
            )
        )
    return boxes


def clipped_edges(box, width, height):
    _, left, top, box_width, box_height = box
    edges = set()
    if top <= CLIPPED_EDGE_PX:
        edges.add("top")
    if top + box_height >= height - CLIPPED_FAR_EDGE_PX:
        edges.add("bottom")
    if left <= CLIPPED_EDGE_PX:
        edges.add("left")
    if left + box_width >= width - CLIPPED_FAR_EDGE_PX:
        edges.add("right")
    return edges


def pane_is_full(boxes, height):
    """Return True when captions reach the bottom of the area, so older ones scroll out at the top."""
    tallest = max(box[4] for box in boxes)
    last = boxes[-1]
    return last[2] + last[4] >= height - 2 * tallest


def recognize_text(image, names=()):
    """Return fully visible lines and the side edges of the area that cut through text."""
    width = Quartz.CGImageGetWidth(image)
    height = Quartz.CGImageGetHeight(image)
    kept = []
    side_edges = set()
    for box in recognize_text_boxes(image):
        edges = clipped_edges(box, width, height)
        side_edges |= edges & {"left", "right"}
        # A caption scrolling out at the top is half visible and OCR turns it into garbage
        # such as "scneucnenegger unristan ou7o tu". A left edge cuts off speaker names and
        # line starts ("ould find a slot"). A line cut on the right only misses its end.
        if not edges & {"top", "bottom", "left"}:
            kept.append(box)
    # Teams also clips the top caption at its own pane edge, inside the area, which OCR reads
    # as "IVEVEITICIESS" or "Balazs 60/6 ED". Every caption was read in full lower in the
    # pane before it scrolled up, so the top line is dropped unless it is a speaker name.
    if (
        len(kept) > 1
        and pane_is_full(kept, height)
        and not canonical_speaker_label(normalize_line(kept[0][0]), names)
    ):
        kept = kept[1:]
    return [box[0] for box in kept], side_edges


def normalize_line(line):
    clean = re.sub(r"\s+", " ", line).strip()
    if not OCR_TEXT_PATTERN.search(clean):
        return ""
    return clean


def name_tokens(text):
    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return [token for token in re.split(r"[^0-9a-z]+", folded) if token]


def is_badge_tokens(tokens):
    return bool(NAME_BADGE_PATTERN.fullmatch(" ".join(tokens)))


def badge_suffix(rest):
    badge = " ".join(rest)
    if not KEPT_BADGE_PATTERN.fullmatch(badge):
        return ""
    return " ".join(token.upper() if token.isalpha() else token for token in rest)


def match_speaker_name(label, names):
    label_tokens = name_tokens(label)
    if not label_tokens:
        return "", []

    label_text = "".join(label_tokens)
    for name in names:
        name_parts = name_tokens(name)
        size = len(name_parts)
        if not size:
            continue

        head = label_tokens[:size]
        rest = label_tokens[size:]
        if head == name_parts and (not rest or is_badge_tokens(rest)):
            return name, rest

        if size == 1:
            continue

        if len(label_tokens) == size:
            if label_text == "".join(name_parts):
                return name, []
            ratio = difflib.SequenceMatcher(
                None, label_text, "".join(name_parts)
            ).ratio()
            if ratio >= NAME_MATCH_RATIO:
                return name, []

        if (
            len(head) == size
            and is_badge_tokens(rest)
            and len(label_text) >= 8
            and difflib.SequenceMatcher(
                None, "".join(head), "".join(name_parts)
            ).ratio()
            >= BADGED_NAME_MATCH_RATIO
        ):
            return name, rest

    for name in names:
        name_parts = name_tokens(name)
        size = len(name_parts)
        if size < 3:
            continue
        if label_tokens == name_parts[: size - 1]:
            return name, []
        if label_tokens[: size - 1] == name_parts[: size - 1]:
            rest = label_tokens[size - 1 :]
            if is_badge_tokens(rest):
                return name, rest
    return "", []


def canonical_speaker_label(line, names):
    clean = normalize_line(line)
    if not clean:
        return ""

    # Teams shows the time before the name in transcripts and after the name and badge in chat.
    timestamp_match = SPEAKER_TIME_PATTERN.match(clean)
    prefix = timestamp_match.group("prefix") or ""
    time_suffix = timestamp_match.group("suffix") or ""
    label = timestamp_match.group("label").strip()
    speaker = match_speaker_label(label, names)
    if not speaker:
        # Icons next to a caption name are read as stray letters, e.g. "Jim Osborne io".
        stripped = ICON_NOISE_PATTERN.sub("", label).strip()
        if stripped != label:
            speaker = match_speaker_label(stripped, names)
    return prefix + speaker + time_suffix if speaker else ""


def match_speaker_label(label, names):
    folded_label = label.casefold()
    for name in names:
        folded_name = name.casefold()
        if folded_label == folded_name:
            return name
        if folded_label.startswith(folded_name + " "):
            suffix = label[len(name):].strip()
            if NAME_BADGE_PATTERN.fullmatch(suffix):
                kept = badge_suffix(name_tokens(suffix))
                return f"{name} {kept}".rstrip()

    matched_name, rest = match_speaker_name(label, names)
    if matched_name:
        suffix = badge_suffix(rest)
        return f"{matched_name} {suffix}".rstrip()

    trimmed = label.strip(" \t•*.:>|")
    if SPEAKER_BADGE_PATTERN.fullmatch(trimmed):
        return trimmed
    return ""


def speaker_initials(label):
    words = re.findall(r"[A-Za-zÀ-ž]+", speaker_without_time(label))
    return "".join(word[0] for word in words[:2]).upper()


def speaker_without_time(label):
    match = SPEAKER_TIME_PATTERN.match(label.strip())
    return match.group("label").strip() if match else label.strip()


def is_attendee_status(text):
    folded = " ".join(name_tokens(text))
    if folded.startswith("sent on"):
        return True
    return any(
        difflib.SequenceMatcher(None, folded, word).ratio() >= ATTENDEE_STATUS_MATCH_RATIO
        for word in ("required", "optional")
    )


def has_status_below(box, status_boxes):
    _, left, top, _, height = box
    bottom = top + height
    return any(
        abs(status_left - left) <= 2 * height
        and -0.5 * height <= status_top - bottom <= 1.5 * height
        for _, status_left, status_top, _, _ in status_boxes
    )


def parse_attendee_boxes(boxes, names):
    """Return new participant names from an OCR scan of an Outlook/Teams attendee list.

    Attendee rows show "Required"/"Optional" (the organizer "Sent on ...") directly below the
    name, so when such lines exist only text sitting right above one of them is accepted.
    """
    status_boxes = [box for box in boxes if is_attendee_status(box[0])]
    known = list(names)
    known_keys = {name.casefold() for name in known}
    found = []
    for box in boxes:
        if status_boxes and not has_status_below(box, status_boxes):
            continue
        name = re.sub(r"\s+", " ", box[0]).strip(" \t•·|>›∨").replace("İ", "I")
        # Avatar initials (for example "PE") can be read on the same line as the name.
        name = AVATAR_INITIALS_PATTERN.sub("", name)
        tokens = name_tokens(name)
        words = [token for token in tokens if token.isalpha() and len(token) > 1]
        if (
            len(words) < 2
            or len(name) > 60
            or ATTENDEE_SKIP_PATTERN.search(name)
            or ATTENDEE_STATUS_WORDS.intersection(tokens)
            or name.casefold() in known_keys
            or match_speaker_name(name, known)[0]
        ):
            continue
        found.append(name)
        known.append(name)
        known_keys.add(name.casefold())
    return found


def fold_text(text):
    # OCR often drops umlauts between scans ("lässt"/"lasst"), so compare without them.
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def comparable_line(line):
    return re.sub(r"[^\wÀ-ž]+", " ", fold_text(line)).strip()


def comparable_words(line):
    return COMPARABLE_WORD_PATTERN.findall(fold_text(line))


def similar_text(left, right):
    if not left or not right:
        return False
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    return (
        matcher.real_quick_ratio() >= OCR_MATCH_RATIO
        and matcher.quick_ratio() >= OCR_MATCH_RATIO
        and matcher.ratio() >= OCR_MATCH_RATIO
    )


def fuzzy_revision(old_value, new_value):
    """Compare lines that differ only by OCR noise, such as a misread last word."""
    if len(new_value) > len(old_value) and similar_text(old_value, new_value[: len(old_value)]):
        return "longer"
    if similar_text(old_value, new_value):
        return "same"
    size = len(new_value)
    if size < len(old_value) and (
        similar_text(new_value, old_value[:size]) or similar_text(new_value, old_value[-size:])
    ):
        return "shorter"
    return "different"


def contains_word_sequence(container, candidate):
    if not candidate or len(candidate) > len(container):
        return False
    size = len(candidate)
    return any(
        container[index : index + size] == candidate
        for index in range(len(container) - size + 1)
    )


def boundary_overlap(left_words, right_words):
    for size in range(min(len(left_words), len(right_words)), 0, -1):
        if left_words[-size:] == right_words[:size]:
            return size, "right"
        if right_words[-size:] == left_words[:size]:
            return size, "left"
    return 0, ""


def meaningful_overlap(left_words, right_words, overlap):
    shorter = min(len(left_words), len(right_words))
    return overlap >= MIN_OCR_OVERLAP_WORDS and overlap * 3 >= shorter


def line_revision(old_line, new_line):
    old_value = comparable_line(old_line)
    new_value = comparable_line(new_line)
    if not old_value or not new_value:
        return "different"
    if old_value == new_value:
        return "same"
    if new_value.startswith(old_value):
        return "longer"
    if old_value.startswith(new_value):
        return "shorter"
    old_words = comparable_words(old_line)
    new_words = comparable_words(new_line)
    if contains_word_sequence(new_words, old_words):
        return "longer"
    if contains_word_sequence(old_words, new_words):
        return "shorter"
    overlap, _direction = boundary_overlap(old_words, new_words)
    if meaningful_overlap(old_words, new_words, overlap):
        return "overlap"
    if min(len(old_words), len(new_words)) >= MIN_OCR_OVERLAP_WORDS:
        return fuzzy_revision(old_value, new_value)
    return "different"


def text_after_words(text, count):
    matches = list(COMPARABLE_WORD_PATTERN.finditer(text))
    if count >= len(matches):
        return ""
    return text[matches[count].start() :].strip()


def strip_join_punctuation(text):
    return re.sub(r"[\s,.;:!?]+$", "", text).strip()


def merge_ocr_text(old_line, new_line):
    old_clean = normalize_line(old_line)
    new_clean = normalize_line(new_line)
    revision = line_revision(old_clean, new_clean)
    if revision == "longer":
        return new_clean
    if revision in ("same", "shorter"):
        return old_clean

    old_words = comparable_words(old_clean)
    new_words = comparable_words(new_clean)
    overlap, direction = boundary_overlap(old_words, new_words)
    if not meaningful_overlap(old_words, new_words, overlap):
        return new_clean

    if direction == "right":
        tail = text_after_words(new_clean, overlap)
        if not tail:
            return old_clean
        return f"{old_clean} {tail}".strip()

    tail = text_after_words(old_clean, overlap)
    if not tail:
        return new_clean
    return f"{new_clean} {tail}".strip()


def merge_ocr_fragments(lines):
    merged = []
    for line in lines:
        clean = normalize_line(line)
        if not clean:
            continue

        words = comparable_words(clean)
        if not merged:
            merged.append(clean)
            continue

        previous = merged[-1]
        previous_words = comparable_words(previous)
        revision = line_revision(previous, clean)
        if revision == "same":
            continue
        if revision == "longer":
            merged[-1] = clean
            continue
        if (
            revision == "shorter"
            and (
                comparable_line(previous).startswith(comparable_line(clean))
                or previous_words[: len(words)] == words
                or previous_words[-len(words) :] == words
            )
        ):
            continue
        if revision == "overlap":
            merged[-1] = merge_ocr_text(merged[-1], clean)
            continue

        overlap, direction = boundary_overlap(previous_words, words)
        if (
            direction == "right"
            and overlap == 1
            and len(previous_words) <= 4
            and len(words) > 1
            and not re.search(r"[.!?]$", previous)
        ):
            tail = text_after_words(clean, overlap)
            merged[-1] = f"{strip_join_punctuation(previous)} {tail}".strip()
        else:
            merged.append(clean)

    return " ".join(merged)


def find_live_entry(line, speaker, orphan=False):
    comparable = comparable_line(line)
    recent_entries = list(reversed(state["entries"][-40:]))
    for entry in recent_entries:
        if entry["speaker"] or entry["context"] != speaker:
            continue
        if comparable_line(entry["source"]) == comparable:
            return entry, "same"

    revision_entry_id = state.get("revision_entry_id")
    if revision_entry_id is not None:
        for entry in recent_entries:
            if (
                entry["id"] == revision_entry_id
                and not entry["speaker"]
                and entry["context"] == speaker
            ):
                revision = line_revision(entry["source"], line)
                if revision in ("longer", "shorter", "overlap"):
                    return entry, revision

    # Text that scrolled up keeps showing after its speaker heading left the area, so it
    # is attributed to the current speaker. Skip it when any recent entry already has it.
    if orphan or len(comparable_words(line)) >= MIN_OCR_OVERLAP_WORDS:
        for entry in recent_entries:
            if not entry["speaker"] and line_revision(entry["source"], line) in ("same", "shorter"):
                return entry, "shorter"

    latest = True
    for entry in recent_entries:
        if entry["speaker"] or entry["context"] != speaker:
            continue
        revision = line_revision(entry["source"], line)
        if latest and revision in ("longer", "overlap"):
            return entry, revision
        if revision == "longer" and len(comparable_words(entry["source"])) >= MIN_OCR_OVERLAP_WORDS:
            return entry, revision
        latest = False
    return None, "different"


def add_entry(source, translation, speaker, context):
    entry = {
        "id": state["next_entry_id"],
        "source": source,
        "translation": translation,
        "speaker": speaker,
        "context": context,
    }
    state["next_entry_id"] += 1
    state["entries"].append(entry)
    state["active_entry_id"] = entry["id"]
    return ("upsert", entry["id"], source, translation, speaker, context)


def upsert_ocr_line(line, names, speaker_context=None, orphan=False):
    clean = normalize_line(line)
    if not clean:
        return None

    speaker_label = canonical_speaker_label(clean, names)
    if speaker_label:
        speaker_context = speaker_label
        state["current_speaker"] = speaker_label
        state["active_entry_id"] = None
        for entry in reversed(state["entries"][-40:]):
            if entry["speaker"] and comparable_line(entry["source"]) == comparable_line(speaker_label):
                return None
        return add_entry(speaker_label, speaker_label, True, speaker_label)

    speaker = (
        state["current_speaker"]
        if speaker_context is None
        else speaker_context
    )
    entry, revision = find_live_entry(clean, speaker, orphan)
    if entry is not None:
        state["active_entry_id"] = entry["id"]
        if revision in ("same", "shorter"):
            return None
        source = merge_ocr_text(entry["source"], clean)
        entry["source"] = source
        entry["translation"] = translate_line(source, names)
        return (
            "upsert",
            entry["id"],
            entry["source"],
            entry["translation"],
            False,
            entry["context"],
        )

    translated = translate_line(clean, names)
    return add_entry(clean, translated, False, speaker)


def starts_inline_block(tail):
    if not tail:
        return True
    stripped = tail.lstrip(" \t,;:-")
    if stripped == tail:
        return False
    return stripped[:1].isupper() or stripped[:1].isdigit()


def consume_badge_tail(tail):
    """Return the length of a badge and chat time after a name, and whether a time was found."""
    match = re.match(
        rf"(?:\s*\d{{1,8}}(?![:\d])(?:\s+[A-ZÀ-Ž]{{2,6}}(?![A-Za-zÀ-ž]))?)?(?P<time>\s+{CLOCK_TIME})?",
        tail,
    )
    return match.end(), bool(match.group("time"))


def split_embedded_speaker(text, names):
    """Split text where a participant badge was read inline so it starts a speaker block."""
    segments = []
    remaining = text.strip()
    while remaining:
        found = None
        lowered = remaining.casefold()
        for name in names:
            if len(name_tokens(name)) < 2:
                continue
            needle = name.casefold()
            position = lowered.find(needle)
            while position != -1:
                end = position + len(name)
                tail = remaining[end:]
                badge_length, has_time = consume_badge_tail(tail)
                starts_block = position == 0 or bool(
                    re.search(r"[.!?][\s•*·>|\-]*$", remaining[:position])
                )
                ends_word = end >= len(remaining) or not remaining[end].isalnum()
                if (
                    starts_block
                    and ends_word
                    and (has_time or starts_inline_block(tail[badge_length:]))
                    and (found is None or position < found[0])
                ):
                    found = (position, end, badge_length, name)
                    break
                position = lowered.find(needle, position + 1)
        if found is None:
            break

        position, end, badge_length, name = found
        head = remaining[:position].strip()
        if re.search(r"[.!?][\s•*·>|\-]*$", head):
            head = re.sub(r"[\s•*·>|\-]+$", "", head)
        if head:
            segments.append(head)
        segments.append(name + remaining[end : end + badge_length].rstrip())
        remaining = remaining[end + badge_length :].lstrip(" \t,;:-").strip()
    if remaining:
        segments.append(remaining)
    return segments


def is_avatar_initials(line, nearby_labels):
    """Return True for an avatar such as "JO" that OCR read next to Jim Osborne's caption."""
    return bool(AVATAR_INITIALS_LINE_PATTERN.fullmatch(line)) and any(
        label and speaker_initials(label) == line for label in nearby_labels
    )


def process_ocr_lines(lines, names):
    state["revision_entry_id"] = state["active_entry_id"]
    scan_speaker = state["current_speaker"]
    heading_seen = False
    text_lines = []

    def flush_text():
        nonlocal text_lines, scan_speaker, heading_seen
        text = merge_ocr_fragments(text_lines)
        text_lines = []
        if not text:
            return
        for segment in split_embedded_speaker(text, names):
            event = upsert_ocr_line(
                segment,
                names,
                speaker_context=scan_speaker,
                orphan=not heading_seen,
            )
            if event is not None:
                events.put(event)
            if canonical_speaker_label(segment, names):
                scan_speaker = state["current_speaker"]
                heading_seen = True

    cleaned = [clean for clean in (normalize_line(line) for line in lines) if clean]
    labels = [canonical_speaker_label(clean, names) for clean in cleaned]
    for index, (clean, speaker_label) in enumerate(zip(cleaned, labels)):
        if is_avatar_initials(clean, labels[max(index - 1, 0) : index + 2]):
            continue
        if speaker_label:
            flush_text()
            scan_speaker = speaker_label
            heading_seen = True
            event = upsert_ocr_line(
                clean,
                names,
                speaker_context=scan_speaker,
            )
            if event is not None:
                events.put(event)
        else:
            text_lines.append(clean)
    flush_text()


def split_speaker(line):
    match = re.match(
        r"^(?P<prefix>(?:(?:\[[^]]+\]|\d{1,2}:\d{2}(?::\d{2})?)\s*)?"
        r"(?P<speaker>[A-Za-zÀ-ž][^:]{0,60}?):\s+)(?P<body>.+)$",
        line,
    )
    if not match:
        return "", line

    speaker = match.group("speaker").strip()
    if len(speaker.split()) > 5 or re.fullmatch(r"\d+", speaker):
        return "", line
    return match.group("prefix"), match.group("body")


def is_speaker_label(line, names):
    return bool(canonical_speaker_label(line, names))


def available_transcripts(root=TRANSCRIPTS_PATH):
    if not root.is_dir():
        return []
    return sorted(
        (path for path in root.rglob("*_original.txt") if path.is_file()),
        reverse=True,
    )


def transcript_label(path, root=TRANSCRIPTS_PATH):
    relative = path.relative_to(root).as_posix()
    return relative.removesuffix("_original.txt")


def open_transcripts_folder(root=TRANSCRIPTS_PATH):
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["open", str(root)], check=False)


def resolve_transcript(label, root=TRANSCRIPTS_PATH):
    """Map a transcript label from the UI back to its _original.txt inside the transcripts folder."""
    path = (root / f"{label}_original.txt").resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise RuntimeError(f"Transcript not found: {label}")
    return path


def read_transcript_blocks(path, names):
    """Split a saved transcript file into speaker blocks.

    Saved files put a blank line before every speaker heading, so the first line after a blank
    line is a heading. The very first line is a heading only if it is a known speaker.
    """
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    blocks = []
    after_blank = False
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            after_blank = True
            continue
        if index == 0:
            next_lines = [item.strip() for item in lines[1:]]
            heading = bool(canonical_speaker_label(line, names)) or line in {
                next_lines[position + 1]
                for position, item in enumerate(next_lines[:-1])
                if not item and next_lines[position + 1]
            }
            if heading:
                blocks.append({"speaker": line, "lines": []})
            else:
                blocks.append({"speaker": "", "lines": [line]})
        elif after_blank or not blocks:
            blocks.append({"speaker": line, "lines": []})
        else:
            blocks[-1]["lines"].append(line)
        after_blank = False
    return blocks


def transcript_summary(path, root=TRANSCRIPTS_PATH):
    label = transcript_label(path, root)
    year, month, day, stem = label.split("/", 3)
    clock = re.search(r"(\d{2})(\d{2})(\d{2})", stem)
    speakers = []
    line_count = 0
    # The first line is usually a speaker heading; a long sentence means it is not.
    after_blank = True
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            after_blank = True
            continue
        is_heading = after_blank and (
            line_count or speakers or (len(line.split()) <= 6 and line[-1] not in ".?!,")
        )
        if is_heading:
            speaker = speaker_without_time(line)
            if speaker not in speakers:
                speakers.append(speaker)
        else:
            line_count += 1
        after_blank = False
    return {
        "label": label,
        "date": f"{year}-{month}-{day}",
        "time": f"{clock[1]}:{clock[2]}" if clock else "",
        "speakers": speakers,
        "lines": line_count,
        "has_notes": path.with_name(path.name.replace("_original.txt", "_notes.md")).is_file(),
    }


def load_transcript_entries(path, names):
    entries = []
    current_speaker = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        clean = normalize_line(line)
        if not clean:
            continue

        speaker_label = canonical_speaker_label(clean, names)
        speaker = bool(speaker_label)
        if speaker:
            clean = speaker_label
            current_speaker = speaker_label
        entries.append(
            {
                "source": clean,
                "translation": clean if speaker else "",
                "speaker": speaker,
                "context": current_speaker,
            }
        )
    return entries


def parse_displayed_entries(text, names, headings=()):
    """Rebuild entries from the OCR panel.

    Body lines are rendered indented by two spaces, so speaker-like text inside a sentence cannot
    turn into a heading. `headings` keeps previously used context labels recognized as headings
    even when they no longer resolve to a participant name.
    """
    known_headings = {comparable_line(heading) for heading in headings if heading}
    entries = []
    context = ""
    for raw_line in text.splitlines():
        clean = normalize_line(raw_line)
        if not clean:
            continue

        if not raw_line.startswith("  "):
            speaker_label = canonical_speaker_label(clean, names)
            if not speaker_label and comparable_line(clean) in known_headings:
                speaker_label = clean
            if speaker_label:
                context = speaker_label
                entries.append(
                    {
                        "source": speaker_label,
                        "translation": speaker_label,
                        "speaker": True,
                        "context": speaker_label,
                    }
                )
                continue

        entries.append(
            {"source": clean, "translation": "", "speaker": False, "context": context}
        )
    return entries


def entry_key(entry):
    prefix = "S:" if entry["speaker"] else "B:"
    return prefix + comparable_line(entry["source"])


def align_edited_entries(existing, parsed):
    """Pair edited lines with the live entries so ids and unchanged translations survive."""
    entries = []
    changed_ids = set()
    old_entries = list(existing)
    state["next_entry_id"] = max(
        state["next_entry_id"],
        max((entry["id"] for entry in old_entries), default=-1) + 1,
    )
    matcher = difflib.SequenceMatcher(
        None,
        [entry_key(entry) for entry in old_entries],
        [entry_key(entry) for entry in parsed],
        autojunk=False,
    )

    def build(new, old=None):
        entry = dict(new)
        if old is None:
            entry["id"] = state["next_entry_id"]
            state["next_entry_id"] += 1
            if not entry["speaker"]:
                changed_ids.add(entry["id"])
            entries.append(entry)
            return

        entry["id"] = old["id"]
        if entry["speaker"]:
            entry["translation"] = entry["source"]
        elif comparable_line(entry["source"]) == comparable_line(old["source"]):
            entry["translation"] = old.get("translation", "")
        else:
            entry["translation"] = ""
            changed_ids.add(entry["id"])
        entries.append(entry)

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for old, new in zip(old_entries[i1:i2], parsed[j1:j2]):
                build(new, old)
        elif tag == "replace":
            for offset, new in enumerate(parsed[j1:j2]):
                old = old_entries[i1 + offset] if i1 + offset < i2 else None
                build(new, old)
        elif tag == "insert":
            for new in parsed[j1:j2]:
                build(new)
    return entries, changed_ids


def apply_edited_entries(text, names, existing=None):
    base = state["entries"] if existing is None else existing
    headings = {
        entry.get("context", "") for entry in base if entry.get("context")
    }
    return align_edited_entries(base, parse_displayed_entries(text, names, headings))


def transcript_text(entries, field):
    lines = []
    displayed_speaker = ""
    for entry in entries:
        value = entry.get(field, "").strip()
        if not value:
            continue
        if entry.get("speaker") and lines:
            lines.append("")
        if entry.get("speaker"):
            displayed_speaker = entry.get("context") or value
        else:
            context = entry.get("context", "")
            if context and context != displayed_speaker:
                if lines:
                    lines.append("")
                lines.append(context)
                displayed_speaker = context
        lines.append(value)
    return "\n".join(lines).strip() + "\n" if lines else ""


def write_text_atomic(path, text):
    temp_path = path.with_name(f".{path.name}.tmp")
    try:
        temp_path.write_text(text, encoding="utf-8")
        os.replace(temp_path, path)
    finally:
        with suppress(OSError):
            temp_path.unlink()


def write_transcript_files(entries, original_path, translation_path):
    write_text_atomic(original_path, transcript_text(entries, "source"))
    write_text_atomic(translation_path, transcript_text(entries, "translation"))
    return original_path, translation_path


def transcript_has_text(entries):
    return bool(
        transcript_text(entries, "source") or transcript_text(entries, "translation")
    )


def save_transcript(entries, root=TRANSCRIPTS_PATH, saved_at=None):
    if not transcript_has_text(entries):
        return None

    saved_at = saved_at or datetime.now()
    day_path = root / f"{saved_at:%Y}" / f"{saved_at:%m}" / f"{saved_at:%d}"
    day_path.mkdir(parents=True, exist_ok=True)

    stem = f"transcript_{saved_at:%H%M%S}"
    original_path = day_path / f"{stem}_original.txt"
    translation_path = day_path / f"{stem}_translation.txt"
    suffix = 1
    while original_path.exists() or translation_path.exists():
        stem_with_suffix = f"{stem}_{suffix}"
        original_path = day_path / f"{stem_with_suffix}_original.txt"
        translation_path = day_path / f"{stem_with_suffix}_translation.txt"
        suffix += 1

    return write_transcript_files(entries, original_path, translation_path)


def extract_meeting_notes(original_path):
    def run():
        events.put(("status", "Transcript saved. Correcting transcript and extracting meeting notes…"))
        try:
            notes, _, memory_error = meeting_notes.process_transcript(original_path)
        except Exception as exc:
            events.put(("error", f"Meeting notes failed: {exc}"))
            return
        if memory_error:
            events.put(("error", f"Meeting notes saved locally; memory failed: {memory_error}"))
        else:
            events.put(("status", f"Meeting notes: {meeting_notes.summary_line(notes)}"))

    threading.Thread(target=run, daemon=True).start()


def save_current_transcript():
    if state["transcript_saved"]:
        return None

    saved_paths = save_transcript(state["entries"])
    if saved_paths is not None:
        state["transcript_saved"] = True
        state["saved_paths"] = saved_paths
    return saved_paths


def resave_transcript():
    saved_paths = state.get("saved_paths")
    if not saved_paths:
        return None
    return write_transcript_files(state["entries"], *saved_paths)


def retranslate_entries(entry_ids):
    # Start replaces state["entries"] with a new list, so this one stays bound to its session.
    session = state["session"]
    entries = state["entries"]
    def run():
        saved_paths = state["saved_paths"]
        for entry_id in entry_ids:
            entry = next((item for item in entries if item["id"] == entry_id), None)
            if entry is None or entry["speaker"] or entry["translation"]:
                continue
            source = entry["source"]
            try:
                translation = translate_line(source, tuple(state["names"]))
            except Exception as exc:
                events.put(("error", f"Translating edits failed: {exc}"))
                return
            if entry["source"] != source:
                continue
            entry["translation"] = translation
            if state["session"] == session:
                saved_paths = state["saved_paths"]
                events.put(
                    ("upsert", entry["id"], source, translation, False, entry["context"])
                )
        if state["session"] == session:
            saved_paths = state["saved_paths"]
        if not saved_paths:
            events.put(("status", "Edits translated."))
            return
        try:
            write_transcript_files(entries, *saved_paths)
        except Exception as exc:
            events.put(("error", f"Saving edits failed: {exc}"))
            return
        events.put(("status", "Edits translated and saved."))

    threading.Thread(target=run, daemon=True).start()


def protect_names(text, names):
    replacements = {}
    protected = text
    for index, name in enumerate(names):
        token = f"__NAME_{index}__"
        pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.IGNORECASE)
        if pattern.search(protected):
            protected = pattern.sub(token, protected)
            replacements[token] = name
    return protected, replacements


def restore_names(text, replacements):
    result = text
    for token, name in replacements.items():
        result = result.replace(token, name).replace(token.lower(), name)
    return result


def load_model():
    if not MODEL_PATH.is_dir():
        raise RuntimeError(f"Model neexistuje: {MODEL_PATH}")
    from mlx_lm import load

    state["model"], state["tokenizer"] = load(str(MODEL_PATH))


def translate_text_in_worker(text, source_language):
    if state["model"] is None:
        events.put(("status", "Loading the translation model…"))
        load_model()

    from mlx_lm import generate

    prompt = (
        f"Translate this from {source_language} to Slovak:\n"
        f"{source_language}: {text}\n"
        "Slovak:"
    )
    encoded = state["tokenizer"].encode(prompt, add_special_tokens=False)
    response = generate(
        state["model"],
        state["tokenizer"],
        prompt=encoded,
        max_tokens=128,
        verbose=False,
    ).strip()
    if "Slovak:" in response:
        response = response.rsplit("Slovak:", 1)[-1].strip()
    return response.splitlines()[0].strip() if response else ""


def translation_loop():
    while True:
        text, source_language, result_queue = translation_requests.get()
        try:
            result = translate_text_in_worker(text, source_language)
        except Exception as exc:
            result = exc
        result_queue.put(result)


def ensure_translation_worker():
    global translation_worker
    with translation_worker_lock:
        if translation_worker is None or not translation_worker.is_alive():
            translation_worker = threading.Thread(
                target=translation_loop,
                name="mlx-translation",
                daemon=True,
            )
            translation_worker.start()


def translate_text(text, source_language):
    ensure_translation_worker()
    result_queue = queue.Queue(maxsize=1)
    translation_requests.put((text, source_language, result_queue))
    result = result_queue.get()
    if isinstance(result, Exception):
        raise result
    return result


def language_score(text):
    """Positive for English, negative for German, 0 when the text gives no hint."""
    words = [word.casefold() for word in WORD_PATTERN.findall(text)]
    english = sum(word in ENGLISH_ONLY_WORDS for word in words)
    german = sum(word in GERMAN_ONLY_WORDS for word in words)
    return english - german - len(GERMAN_LETTER_PATTERN.findall(text))


def detect_language(text, fallback):
    score = language_score(text)
    if score > 0:
        return "English"
    if score < 0:
        return "German"
    return fallback


def split_sentences(text):
    return [sentence.strip() for sentence in SENTENCE_BREAK_PATTERN.split(text) if sentence.strip()]


def language_sentences(text, fallback):
    """Yield (language, sentence); short replies such as "OK" take the language of the line."""
    line_language = detect_language(text, fallback)
    for sentence in split_sentences(text):
        yield detect_language(sentence, line_language), sentence


def translate_sentence(sentence, language):
    cache = state["translation_cache"]
    key = (language, sentence)
    if key not in cache:
        if len(cache) >= TRANSLATION_CACHE_LIMIT:
            cache.clear()
        cache[key] = translate_text(sentence, language)
    return cache[key]


def translate_line(line, names):
    speaker_label = canonical_speaker_label(line, names)
    if speaker_label:
        return speaker_label
    prefix, body = split_speaker(line)
    protected, replacements = protect_names(body, names)
    # Meetings switch between English and German, so each sentence is translated from its
    # own language. Unchanged sentences of a growing caption come from the cache.
    state["last_language"] = detect_language(protected, state["last_language"])
    translated = " ".join(
        translate_sentence(sentence, language)
        for language, sentence in language_sentences(protected, state["last_language"])
    )
    return prefix + restore_names(translated, replacements)


def frequent_words(
    entries,
    source_language,
    names,
    limit=VOCABULARY_LIMIT,
    known_words=None,
):
    counts = Counter()
    first_seen = {}
    known_words = known_words if known_words is not None else load_known_words()
    name_words = {
        word.casefold()
        for name in names
        for word in WORD_PATTERN.findall(name)
    }
    stopwords = STOPWORDS[source_language]
    line_language = source_language

    for entry in entries:
        if entry.get("speaker"):
            continue
        _, body = split_speaker(entry["source"])
        line_language = detect_language(body, line_language)
        sentences = [
            sentence
            for language, sentence in language_sentences(body, line_language)
            if language == source_language
        ]
        for token in WORD_PATTERN.findall(" ".join(sentences)):
            word = token.casefold()
            if (
                len(word) < 3
                or word in stopwords
                or word in name_words
                or (source_language, word) in known_words
            ):
                continue
            if word not in first_seen:
                first_seen[word] = len(first_seen)
            counts[word] += 1

    return sorted(
        counts.items(), key=lambda item: (-item[1], first_seen[item[0]])
    )[:limit]


def translate_vocabulary(words, source_language, request_id):
    try:
        for index, (word, _count) in enumerate(words):
            key = (source_language, word.casefold().strip())
            with vocabulary_translation_lock:
                translation = vocabulary_translations.get(key)
            if translation is None:
                translation = translate_text(word, source_language)
                save_vocabulary_translation(source_language, word, translation)
            events.put(
                (
                    "vocabulary-row",
                    request_id,
                    index,
                    translation,
                )
            )
    except Exception as exc:
        events.put(("vocabulary-error", request_id, str(exc)))
        return
    events.put(("vocabulary-done", request_id))


def capture_active(session):
    return state["running"] and state["session"] == session


def caption_column(region, names):
    """Return the screen x of the Teams speaker names nearest to the area, or None."""
    x, y, width, height = region
    screen = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    search_x = max(screen.origin.x, x - width)
    search_width = min(screen.origin.x + screen.size.width, x + 2 * width) - search_x
    image = capture_image((search_x, y, search_width, height))
    scale = Quartz.CGImageGetWidth(image) / search_width
    lefts = [
        search_x + box[1] / scale
        for box in recognize_text_boxes(image)
        if box[1] > CLIPPED_EDGE_PX and canonical_speaker_label(normalize_line(box[0]), names)
    ]
    if not lefts:
        return None
    return min((abs(left - x), left) for left in lefts)[1]


def follow_captions(side_edges, names):
    """Move the area when Teams shifts its centred captions, e.g. after the chat panel opens."""
    now = time.monotonic()
    if now - state["area_checked_at"] < AREA_FOLLOW_INTERVAL:
        return
    state["area_checked_at"] = now
    region = state["region"]
    column = caption_column(region, names)
    if column is not None:
        x = max(0, int(round(column - CAPTION_MARGIN_PX)))
        if abs(x - region[0]) >= AREA_FOLLOW_MIN_SHIFT:
            moved = [x, region[1], region[2], region[3]]
            state["region"] = moved
            state["clip_warned"] = False
            try:
                preview = preview_data_url(capture_image(moved))
            except Exception:
                preview = None
            events.put(
                {
                    "type": "area",
                    "kind": "transcript",
                    "region": moved,
                    "preview": preview,
                    "message": "Teams captions moved, so the transcript area followed them.",
                }
            )
            return
        # The names already sit just inside the area, so the text at the left edge is an
        # avatar or icon, not a caption.
        side_edges = side_edges - {"left"}
    if side_edges and not state["clip_warned"]:
        state["clip_warned"] = True
        side = " and ".join(sorted(side_edges))
        events.put(
            {
                "type": "error",
                "title": "Captions are cut off",
                "message": (
                    f"Teams captions are cut off at the {side} edge of the area, so speaker "
                    "names or line starts are lost. Select the area again."
                ),
            }
        )


def capture_loop(session):
    while capture_active(session):
        started = time.monotonic()
        try:
            image = capture_image(state["region"])
            names = tuple(state["names"])
            lines, side_edges = recognize_text(image, names)
            if side_edges:
                follow_captions(side_edges, names)
            else:
                state["clip_warned"] = False
            process_ocr_lines(lines, names)
            if capture_active(session):
                events.put(("status", "Transcribing"))
        except Exception as exc:
            if capture_active(session):
                state["running"] = False
                events.put(("capture-error", str(exc), session))
            break

        remaining = SCAN_INTERVAL - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)


def start_capture():
    if state["region"] is None:
        raise RuntimeError("Select the transcript area first.")
    if state["running"]:
        return
    if not wait_for_capture_thread():
        raise RuntimeError("The previous scan is still finishing. Try again in a moment.")

    state["session"] += 1
    state["running"] = True
    state["translation_cache"] = {}
    state["entries"] = []
    state["transcript_saved"] = False
    state["saved_paths"] = None
    state["next_entry_id"] = 0
    state["active_entry_id"] = None
    state["current_speaker"] = ""
    state["revision_entry_id"] = None
    state["area_checked_at"] = 0.0
    state["clip_warned"] = False
    events.put(("reset",))
    events.put(("status", "Starting OCR…"))
    thread = threading.Thread(target=capture_loop, args=(state["session"],), daemon=True)
    state["capture_thread"] = thread
    thread.start()


def wait_for_capture_thread(timeout=CAPTURE_STOP_TIMEOUT):
    """Let a scan that is still translating finish, so its lines are saved. Return True when done."""
    thread = state["capture_thread"]
    if thread is None or thread is threading.current_thread():
        return True
    thread.join(timeout)
    return not thread.is_alive()


def stop_capture(changed_ids=()):
    """Stop OCR and save participants and the transcript. Return (message, errors)."""
    state["running"] = False
    wait_for_capture_thread()
    errors = []
    names_saved = False
    saved_paths = None
    try:
        names_saved = save_pending_names()
    except Exception as exc:
        errors.append(f"Participants: {exc}")
    try:
        saved_paths = save_current_transcript()
    except Exception as exc:
        errors.append(f"Transcript: {exc}")
    resaved = False
    if not errors and saved_paths is None and state["saved_paths"]:
        # A previous Stop already wrote this session's files, so keep them in sync with edits.
        try:
            resaved = resave_transcript() is not None
        except Exception as exc:
            errors.append(f"Transcript: {exc}")
    if errors:
        return "Stopped, but saving failed.", errors

    messages = []
    if names_saved:
        messages.append("Participants saved.")
    if saved_paths:
        messages.append("Transcript saved.")
    elif resaved:
        messages.append("Transcript updated with your edits.")
    if changed_ids:
        retranslate_entries(changed_ids)
    if saved_paths and MEETING_NOTES_ENABLED:
        extract_meeting_notes(saved_paths[0])
    return " ".join(messages) or "Stopped. Nothing to save.", []


def entry_payload(entry):
    return {
        "id": entry["id"],
        "source": entry["source"],
        "translation": entry.get("translation", ""),
        "speaker": bool(entry["speaker"]),
        "context": entry.get("context", ""),
    }


def editable_text(entries):
    """Render entries as editable text: speaker headings, phrases indented by two spaces."""
    lines = []
    displayed_speaker = ""
    for entry in entries:
        heading = entry["source"] if entry["speaker"] else entry.get("context", "")
        if heading and (entry["speaker"] or heading != displayed_speaker):
            if lines:
                lines.append("")
            lines.append(heading)
            displayed_speaker = heading
        if not entry["speaker"]:
            lines.append("  " + entry["source"])
    return "\n".join(lines) + ("\n" if lines else "")


def event_payload(event):
    if isinstance(event, dict):
        return event
    kind = event[0]
    if kind == "upsert":
        entry_id, source, translation, speaker, context = event[1:]
        return {
            "type": "upsert",
            "entry": {
                "id": entry_id,
                "source": source,
                "translation": translation,
                "speaker": bool(speaker),
                "context": context,
            },
        }
    if kind in ("status", "error"):
        return {"type": kind, "message": event[1]}
    if kind == "reset":
        return {"type": "reset"}
    if kind == "vocabulary-row":
        _, request_id, index, translation = event
        return {
            "type": kind,
            "request_id": request_id,
            "index": index,
            "translation": translation,
        }
    if kind == "vocabulary-done":
        return {"type": kind, "request_id": event[1]}
    if kind == "vocabulary-error":
        return {"type": kind, "request_id": event[1], "message": event[2]}
    return None


class Api:
    """Methods the web UI in ui/app.js calls through pywebview."""

    def __init__(self):
        self._window = None
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._edit = {"active": False, "snapshot": [], "draft": None}
        self._close_warned = False

    # Live transcription

    def ready(self):
        self._ready.set()
        return self.snapshot()

    def snapshot(self):
        return {
            "running": state["running"],
            "region": state["region"],
            "attendee_area": state["attendee_region"] is not None,
            "entries": [entry_payload(entry) for entry in list(state["entries"])],
            "editing": self._edit["active"],
            "names": list(state["names"]),
            "names_dirty": state["names_dirty"],
            "saved": state["saved_paths"] is not None,
        }

    def select_area(self, kind):
        def done(region):
            if region is None:
                events.put({"type": "area-cancelled", "kind": kind})
                return
            if kind == "attendees":
                state["attendee_region"] = region
                events.put({"type": "area", "kind": kind, "region": region})
                return
            state["region"] = region
            # Let the overlay disappear before the preview is captured.
            time.sleep(0.3)
            preview, preview_error = None, None
            try:
                preview = preview_data_url(capture_image(region))
            except Exception as exc:
                preview_error = str(exc)
            events.put(
                {
                    "type": "area",
                    "kind": kind,
                    "region": region,
                    "preview": preview,
                    "preview_error": preview_error,
                }
            )

        select_region(kind, done)

    def start(self, draft=None):
        with self._lock:
            if self._edit["active"]:
                self._apply_edit(draft, translate=False)
            start_capture()
            return self.snapshot()

    def stop(self, draft=None):
        with self._lock:
            state["running"] = False
            changed_ids = set()
            edit_error = None
            if self._edit["active"]:
                result = self._apply_edit(draft, translate=False)
                changed_ids = result["changed_ids"]
                edit_error = result["error"]
            message, errors = stop_capture(changed_ids)
            if edit_error:
                errors.insert(0, edit_error)
            return {"message": message, "errors": errors, "snapshot": self.snapshot()}

    # Editing

    def begin_edit(self):
        with self._lock:
            snapshot = [dict(entry) for entry in state["entries"]]
            self._edit.update(active=True, snapshot=snapshot, draft=None)
            return editable_text(snapshot)

    def set_edit_draft(self, text):
        if self._edit["active"]:
            self._edit["draft"] = text

    def cancel_edit(self):
        with self._lock:
            self._edit.update(active=False, snapshot=[], draft=None)
            return self.snapshot()

    def apply_edit(self, text):
        with self._lock:
            result = self._apply_edit(text, translate=True)
            return {
                "message": result["message"],
                "error": result["error"],
                "snapshot": self.snapshot(),
            }

    def _apply_edit(self, text, translate):
        if not self._edit["active"]:
            return {"changed_ids": set(), "message": "No changes.", "error": None}
        text = self._edit["draft"] if text is None else text
        snapshot = self._edit["snapshot"]
        if text is None:
            self._edit.update(active=False, snapshot=[], draft=None)
            return {"changed_ids": set(), "message": "No changes.", "error": None}

        entries, changed_ids = apply_edited_entries(text, tuple(state["names"]), snapshot)

        # Lines scanned while the text was being edited are not part of it; keep them.
        snapshot_by_id = {entry["id"]: entry for entry in snapshot}
        live_by_id = {entry["id"]: entry for entry in state["entries"]}
        for entry in entries:
            live = live_by_id.get(entry["id"])
            old = snapshot_by_id.get(entry["id"])
            if live is None or old is None or entry["speaker"]:
                continue
            if comparable_line(entry["source"]) == comparable_line(old["source"]):
                # Untouched line: OCR may have extended it meanwhile, so the live version wins.
                entry["source"] = live["source"]
                entry["translation"] = live.get("translation", "")
        edited_ids = {entry["id"] for entry in entries}
        entries.extend(
            entry
            for entry in state["entries"]
            if entry["id"] not in edited_ids and entry["id"] not in snapshot_by_id
        )
        state["entries"][:] = entries
        state["active_entry_id"] = None
        state["revision_entry_id"] = None
        state["current_speaker"] = entries[-1]["context"] if entries else ""
        self._edit.update(active=False, snapshot=[], draft=None)

        try:
            saved = resave_transcript()
        except Exception as exc:
            return {
                "changed_ids": changed_ids,
                "message": "Edits applied.",
                "error": f"Saving edits failed: {exc}",
            }

        if changed_ids and translate:
            message = "Translating edited lines…"
            retranslate_entries(changed_ids)
        elif changed_ids:
            message = "Edits saved; translation follows after Stop." if saved else "Edits applied."
        else:
            message = "Edits saved." if saved else "Edits applied."
        return {"changed_ids": changed_ids, "message": message, "error": None}

    # Participants

    def save_participants(self, text):
        with self._lock:
            names = normalize_names(text.splitlines())
            state["names"] = names
            state["names_dirty"] = names != state["saved_names"]
            if state["running"]:
                message = "Participants updated. They are saved when you stop."
            else:
                message = "Participants saved." if save_pending_names() else "No changes."
            return {"message": message, "names": list(state["names"])}

    def scan_attendees(self, text):
        if state["attendee_region"] is None:
            return {"needs_area": True}
        boxes = recognize_text_boxes(
            capture_image(state["attendee_region"]),
            ["en-US"],
            language_correction=False,
        )
        current = normalize_names(text.splitlines())
        found = parse_attendee_boxes(boxes, current)
        result = {"found": found, "text": text}
        if found:
            result["text"] = "\n".join(filter(None, [text.rstrip("\n"), *found]))
            result.update(self.save_participants(result["text"]))
        return result

    # History

    def list_transcripts(self):
        summaries = []
        for path in available_transcripts():
            with suppress(OSError, ValueError, UnicodeDecodeError):
                summaries.append(transcript_summary(path))
        return summaries

    def get_transcript(self, label):
        path = resolve_transcript(label)
        names = tuple(state["names"])
        notes_path = path.with_name(path.name.replace("_original.txt", "_notes.md"))
        translation_path = path.with_name(
            path.name.replace("_original.txt", "_translation.txt")
        )
        return {
            "summary": transcript_summary(path),
            "original": read_transcript_blocks(path, names),
            "translation": read_transcript_blocks(translation_path, names),
            "notes": notes_path.read_text(encoding="utf-8") if notes_path.is_file() else None,
        }

    def reveal_transcript(self, label):
        subprocess.run(["open", "-R", str(resolve_transcript(label))], check=False)

    def open_transcripts_folder(self):
        open_transcripts_folder()

    # Vocabulary

    def load_vocabulary(self, label, language, request_id):
        if state["running"]:
            raise RuntimeError("Stop transcription to review session words.")
        if language not in STOPWORDS:
            raise RuntimeError(f"Unsupported language: {language}")
        names = load_names()
        if label:
            entries = load_transcript_entries(resolve_transcript(label), names)
        else:
            entries = state["entries"]
        rows = frequent_words(entries, language, names)

        with vocabulary_translation_lock:
            cached = dict(vocabulary_translations)
        if rows:
            threading.Thread(
                target=translate_vocabulary,
                args=(rows, language, request_id),
                daemon=True,
            ).start()
        return {
            "rows": [
                {
                    "word": word,
                    "count": count,
                    "translation": cached.get((language, word.casefold().strip())),
                }
                for word, count in rows
            ],
        }

    def mark_known(self, language, words):
        return sum(save_known_word(language, word) for word in words)

    def unmark_known(self, language, words):
        return remove_known_words(language, words)

    # Window plumbing

    def _dispatch_events(self):
        self._ready.wait()
        while True:
            event = events.get()
            if isinstance(event, tuple) and event[0] == "capture-error":
                with self._lock:
                    if event[2] != state["session"]:
                        continue
                    message, errors = stop_capture()
                payload = {
                    "type": "capture-error",
                    "message": event[1],
                    "stop": {"message": message, "errors": errors},
                    "snapshot": self.snapshot(),
                }
            else:
                payload = event_payload(event)
            if payload is None:
                continue
            with suppress(Exception):
                self._window.run_js(f"window.app && window.app.onEvent({json.dumps(payload)})")

    def _on_closing(self):
        state["running"] = False
        wait_for_capture_thread(timeout=5.0)
        errors = []
        if self._edit["active"]:
            with suppress(Exception):
                result = self._apply_edit(None, translate=False)
                if result["error"]:
                    errors.append(result["error"])
        for label, action in (
            ("Participants", save_pending_names),
            ("Transcript", save_current_transcript),
            ("Edits", resave_transcript),
        ):
            try:
                action()
            except Exception as exc:
                errors.append(f"{label}: {exc}")
        if errors and not self._close_warned:
            self._close_warned = True
            # Capture and editing already ended above; let the UI show that.
            events.put({"type": "sync", "snapshot": self.snapshot()})
            events.put(
                (
                    "error",
                    "Could not save before closing. Close the window again to quit anyway. "
                    + " ".join(errors),
                )
            )
            return False
        return True


def system_prefers_dark():
    result = subprocess.run(
        ["defaults", "read", "-g", "AppleInterfaceStyle"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() == "Dark"


def main():
    state["names"] = load_names()
    state["saved_names"] = list(state["names"])
    state["names_dirty"] = False

    api = Api()
    window = webview.create_window(
        "Teams Transcript Translator",
        url=str(UI_PATH / "index.html"),
        js_api=api,
        width=1280,
        height=820,
        min_size=(760, 520),
        background_color="#1c1c1f" if system_prefers_dark() else "#f5f5f7",
        text_select=True,
    )
    api._window = window
    window.events.closing += api._on_closing
    threading.Thread(target=api._dispatch_events, name="ui-events", daemon=True).start()
    webview.start()
    # Everything is saved by the closing handler. pywebview can leave threads waiting
    # for a window that no longer exists, so do not wait for them.
    os._exit(0)


if __name__ == "__main__":
    main()
