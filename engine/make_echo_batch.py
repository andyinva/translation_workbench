#!/usr/bin/env python3
"""
make_echo_batch.py  (place this file in translation_workbench/engine/)

Builds a CSV of proposed glossary entries from the "hidden echoes" list that
translation_prep writes (output/<Book>_echoes.json, from evaluate.py), ready
for `glossary.py load`.

A hidden echo is a Hebrew or Greek word used two or more times in a book
where the KJV changes its English, so a reader never sees that the word
comes back (H1540 "uncover" in Ruth 3:4 and 3:7, "advertise" in 4:4). The
echoes file also lists the translations that keep one English word every
time. A fixed glossary rendering keeps the echo in this translation.

How it works:
  1. EchoList reads the JSON file. By default it takes the two hidden echo
     lists of the report's Top findings page (top_echoes in the JSON): the
     echoes every translation loses (go'el, chayil in Ruth) and those some
     translations keep (wing, uncover, cling). With --all it takes every
     hidden echo kept by at least --min-keepers translations (default 2),
     as before. Echoes with a note (for example a possible homograph) are
     not proposed; the report shows them.
     An echo no translation keeps has no English word to copy. It is still
     proposed, with the lexicon gloss as a starting word, and the report
     marks it CHOOSE THE WORD.
  1b. Root echoes (root_echoes in the JSON, from scripture_motifs_v2's
     echoes.db): Strong's numbers that share a Hebrew root (go'el the verb
     and ge'ullah the noun). The first --roots of them (default 5, as on
     the report's Top findings page; the JSON lists them with the most KJV
     changes first), and any that hold a word of the Top findings lists,
     are taken. A member used only once in the book gets no row of its own. Each member gets a rule
     tying it to the others (one English root for the family), added to its
     row; a member with no row yet gets one, with the lexicon gloss. A
     member whose glossary entry is still proposed and has no rule gets a
     row repeating that entry with the rule added, so loading changes only
     the rule. Approved entries are never touched.
  2. LemmaFinder looks up each Strong's number in the source database.
       - one lemma has the number: it is used
       - several lemmas share it (H7704 sadeh / saday): the one used most in
         the book is taken, and the report says so; when none of them occurs
         in the book, no row is written and a human must pick
       - none: no row, and the report says so
  3. The rendering is the word kept by the most translations, written as
     the lexicon gloss when they match ("wing" for "wings"). When the
     keepers are tied on different words (SLT "adhered", YLT "clave"), the
     lexicon gloss is used and the report asks for a check. The other kept
     words go in allowed variants. Everything is put in its dictionary form
     by the part of speech in strongs_entries: verbs plain ("found" ->
     "find", "acquired" -> "acquire"), nouns singular ("goats" -> "goat"),
     and a compound spelled as the gloss spells it ("threshingfloor" ->
     "threshing-floor"). /usr/share/dict/words, when present, checks each
     guessed form.
  4. Lemmas that already have a glossary entry are never touched. They are
     listed in the report with the stored rendering, so an approved entry is
     never replaced by a proposal.
  5. The source and project databases are opened read only. Only the CSV and
     the report are written. Every row has status "proposed"; a lexical
     session approves or rejects them.

Example:
    python3 make_echo_batch.py \\
        --echoes ~/projects/translation_prep/output/Ruth_echoes.json \\
        --source ../sources/source_texts.db \\
        --project ../projects/english_literal/project.db \\
        --out ../projects/english_literal/proposals/echoes_ruth.csv

Then, in an open lexical session N:
    python3 glossary.py load --project ../projects/english_literal/project.db \\
        --source ../sources/source_texts.db --session N \\
        ../projects/english_literal/proposals/echoes_ruth.csv
"""

import argparse
import csv
import json
import os
import re
import sqlite3
import sys

# books.py sits next to this file, whether run as a script or as part of a package.
try:
    from books import book_number
except ImportError:
    from engine.books import book_number

# Source text names in source_texts.db: Hebrew Old Testament, Greek New Testament.
TEXT_FOR = {"H": "OSHB", "G": "TAGNT"}


def strongs_key(text):
    """Turn 'H0430', 'H430' or 'H430a' into 'H430' (G numbers too). None when
    there is no number."""
    match = re.match(r"\s*([HG])0*(\d+)", text or "")
    return match.group(1) + match.group(2) if match else None


# Small words trimmed from the edges of a kept wording, so "to the heart of
# your" becomes "heart" and "his neighbour" becomes "neighbour".
EDGE_WORDS = {"to", "the", "a", "an", "of", "his", "her", "your", "thy", "thine", "my",
              "our", "their", "its", "and", "even", "will", "would", "shall", "did",
              "didst", "was", "is", "be", "do", "dost"}


def rough_stem(word):
    """A very rough root so 'wings' / 'wing' and 'judges' / 'judge' match.
    Only used to compare kept words with each other and with the lexicon
    gloss."""
    word = word.lower().strip()
    for ending in ("ing", "ed", "s"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[: -len(ending)]
            break
    if word.endswith("e") and len(word) > 3:
        word = word[:-1]
    return word


def trim(label):
    """A kept wording without the small words at its edges."""
    words = label.lower().split()
    while words and words[0] in EDGE_WORDS:
        words.pop(0)
    while words and words[-1] in EDGE_WORDS:
        words.pop()
    return " ".join(words) or label.lower()


def stems_of(label):
    """The rough stems of every word of a wording."""
    return {rough_stem(w) for w in label.lower().split()}


# Allowed variants longer than this many words are left out.
MAX_VARIANT_WORDS = 3

# Past forms that rules cannot undo. Used to give verbs their base form.
IRREGULAR_VERBS = {
    "found": "find", "fled": "flee", "awoke": "awake", "withheld": "withhold",
    "left": "leave", "drew": "draw", "went": "go", "gone": "go", "came": "come",
    "took": "take", "taken": "take", "gave": "give", "given": "give",
    "brought": "bring", "sold": "sell", "bought": "buy", "told": "tell",
    "kept": "keep", "slew": "slay", "slain": "slay", "smote": "smite",
    "saw": "see", "seen": "see", "ate": "eat", "eaten": "eat", "rose": "rise",
    "risen": "rise", "arose": "arise", "bore": "bear", "bare": "bear",
    "made": "make", "said": "say", "laid": "lay", "dwelt": "dwell",
    "begat": "beget", "knew": "know", "known": "know", "spake": "speak",
    "spoke": "speak", "spoken": "speak", "heard": "hear", "held": "hold",
    "sought": "seek", "fell": "fall", "fallen": "fall", "sat": "sit",
    "stood": "stand", "wept": "weep", "clave": "cleave", "clung": "cling",
    "dried": "dry", "lay": "lay", "shed": "shed", "drunk": "drunk",
}

# Plurals that rules cannot undo. Used to give nouns their singular.
IRREGULAR_PLURALS = {"oxen": "ox", "men": "man", "women": "woman", "children": "child",
                     "feet": "foot", "teeth": "tooth", "geese": "goose", "mice": "mouse"}


def load_word_list(path="/usr/share/dict/words"):
    """English words, lower case, used to check a guessed base form. An empty
    set when the list is missing; the rules are then used without a check."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as handle:
            return {line.strip().lower() for line in handle if line.strip()}
    except OSError:
        return set()


WORDS = load_word_list()


def _known(word):
    """True when the word list has the word (or there is no word list)."""
    return not WORDS or word in WORDS


def base_verb(word):
    """'found' -> 'find', 'acquired' -> 'acquire', 'quarreled' -> 'quarrel',
    'moves' -> 'move', 'cried' -> 'cry'. Unknown forms are returned as given."""
    if word in IRREGULAR_VERBS:
        return IRREGULAR_VERBS[word]
    candidates = []
    if word.endswith("ied") and len(word) > 4:
        candidates.append(word[:-3] + "y")
    if word.endswith("ed") and len(word) > 4:
        stem = word[:-2]
        candidates += [stem + "e", stem]
        if len(stem) > 2 and stem[-1] == stem[-2]:
            candidates.append(stem[:-1])           # stopped -> stop
    if word.endswith("ing") and len(word) > 5:
        stem = word[:-3]
        candidates += [stem + "e", stem]
        if len(stem) > 2 and stem[-1] == stem[-2]:
            candidates.append(stem[:-1])
    if word.endswith("ies") and len(word) > 4:
        candidates.append(word[:-3] + "y")
    if word.endswith("es") and len(word) > 4:
        candidates.append(word[:-2])
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        candidates.append(word[:-1])
    # "acquired": acquire and acquir are tried in that order, and the word
    # list keeps the real word. "considered": considere is not a word.
    for cand in candidates:
        if WORDS and cand in WORDS:
            return cand
    return word if WORDS or not candidates else candidates[0]


def singular(word):
    """'goats' -> 'goat', 'oxen' -> 'ox', 'spices' -> 'spice'. Words that are
    not plural are returned as given."""
    if word in IRREGULAR_PLURALS:
        return IRREGULAR_PLURALS[word]
    if word.endswith("ss") or len(word) <= 3:
        return word
    for cand in ([word[:-3] + "y"] if word.endswith("ies") else []) + \
            ([word[:-2]] if word.endswith("es") else []) + \
            ([word[:-1]] if word.endswith("s") else []):
        if _known(cand):
            return cand
    return word


def base_form(rendering, pos):
    """The dictionary form of a rendering, by part of speech: the plain form
    of a verb ("dried up" -> "dry up") or the singular of a noun ("goats" ->
    "goat"). Only the first word of a verb phrase and the last word of a
    noun phrase change. Other parts of speech are left alone."""
    words = rendering.split()
    if not words or not pos:
        return rendering
    if pos.startswith("v"):
        words[0] = base_verb(words[0])
    elif pos.startswith("n"):
        words[-1] = singular(words[-1])
    return " ".join(words)


def same_letters(a, b):
    """True for two spellings of one compound ("threshingfloor",
    "threshing floor", "threshing-floor")."""
    return re.sub(r"[^a-z]", "", a.lower()) == re.sub(r"[^a-z]", "", b.lower())


class EchoList:
    """Reads the echoes JSON file written by translation_prep/evaluate.py."""

    def __init__(self, path):
        path = os.path.expanduser(path)
        if not os.path.isfile(path):
            sys.exit(f"Echoes file not found: {path}")
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        self.book = data.get("book", "")
        self.echoes = data.get("echoes", [])
        # Present in files from evaluate.py after the Top findings page was
        # added; older files have neither.
        self.top = data.get("top_echoes") or {}
        self.roots = data.get("root_echoes") or []
        self.path = path

    def book_number(self):
        """The book number (1 to 66) of the file's book. A chapter range in
        the title ('Genesis 1-11') is ignored."""
        name = re.sub(r"\s+\d+(-\d+)?$", "", self.book).strip()
        return book_number(name)


class LemmaFinder:
    """Finds source lemmas by Strong's number, counts their uses in a book,
    and checks the glossary for existing entries."""

    def __init__(self, source_path, project_path):
        for path in (source_path, project_path):
            if not os.path.isfile(path):
                sys.exit(f"File not found: {path}")
        # Both databases are opened read only.
        self.source = sqlite3.connect("file:" + os.path.abspath(source_path) + "?mode=ro", uri=True)
        self.project = sqlite3.connect("file:" + os.path.abspath(project_path) + "?mode=ro", uri=True)
        self.project.row_factory = sqlite3.Row      # so columns can be read by name
        self.by_key = {}
        for lemma_id, number, headword, translit, gloss in self.source.execute(
                "SELECT lemma_id, strongs, headword, transliteration, gloss_hint FROM lemmas"):
            key = strongs_key(number)
            if key:
                self.by_key.setdefault(key, []).append(
                    {"lemma_id": lemma_id, "headword": headword or "", "translit": translit or "",
                     "gloss": gloss or ""})
        self.text_ids = dict((name, tid) for tid, name in self.source.execute(
            "SELECT text_id, name FROM texts"))
        # Part of speech by Strong's number ("v", "n-m", "a" and so on).
        self.pos = {strongs_key(num): (pos or "") for num, pos in self.source.execute(
            "SELECT strongs, pos FROM strongs_entries")}

    def lemmas(self, key):
        """The lemma dicts that carry this Strong's number."""
        return self.by_key.get(key, [])

    def uses_in_book(self, lemma_id, key, book):
        """How many words of the book have this lemma."""
        text_id = self.text_ids.get(TEXT_FOR.get(key[0], ""))
        if text_id is None:
            return 0
        return self.source.execute(
            "SELECT COUNT(*) FROM words WHERE text_id = ? AND book = ? AND lemma_id = ?",
            (text_id, book, lemma_id)).fetchone()[0]

    def existing(self, lemma_id):
        """Every stored glossary row for this lemma (any sense)."""
        return self.project.execute(
            "SELECT * FROM glossary WHERE lemma_id = ?",
            (lemma_id,)).fetchall()


class BatchBuilder:
    """Combines the echoes and the finder into CSV rows and a report."""

    COLUMNS = ["lemma_id", "sense", "category", "tier", "rendering", "allowed", "rule", "reason", "status"]

    def __init__(self, echoes, finder, min_keepers, take_all=False, roots=5):
        self.echoes = echoes
        self.root_limit = roots
        self.finder = finder
        self.min_keepers = min_keepers
        # Without the Top findings lists in the file, every echo is looked at.
        self.take_all = take_all or not echoes.top
        self.rows = []
        self.report = []

    @staticmethod
    def _kjv_text(kjv):
        """'field 2:2, 2:3; country 1:1' from {'field': [...], 'country': [...]}."""
        return "; ".join(f"{word} {', '.join(refs)}" for word, refs in
                         sorted(kjv.items(), key=lambda item: -len(item[1])))

    def _choose(self, keepers, gloss):
        """(rendering, allowed variants, needs a check) from the kept words.

        keepers maps each kept wording to the translations that keep it.
        """
        # Merge wordings that are the same word once trimmed ("wings" and
        # "his wings"), adding up their translations.
        merged = {}
        for label, codes in keepers.items():
            key = trim(label)
            merged.setdefault(key, set()).update(codes)
        labels = sorted(merged, key=lambda label: -len(merged[label]))
        gloss_word = gloss.split(",")[0].split(";")[0].strip().lower()
        # The wordings kept by the most translations (several on a tie).
        most = len(merged[labels[0]])
        top = [label for label in labels if len(merged[label]) == most]
        if gloss_word and any(rough_stem(gloss_word) in stems_of(label) for label in top):
            # The lexicon gloss is one of the most kept words ("wing").
            rendering, check = gloss_word, False
        elif len(top) == 1:
            rendering, check = top[0], False
        else:
            # A tie on different words (SLT "adhered", YLT "clave").
            rendering, check = (gloss_word or top[0]), True
        allowed = [label for label in labels if not (stems_of(label) & stems_of(rendering))]
        return rendering, allowed, check

    @staticmethod
    def _dictionary_forms(rendering, allowed, gloss, pos):
        """Give the rendering and the allowed variants their base form
        (verbs plain, nouns singular), write a compound the way the lexicon
        gloss writes it ("threshingfloor" -> "threshing-floor"), and drop
        variants that became the same as the rendering."""
        gloss_word = gloss.split(",")[0].split(";")[0].strip().lower()

        def fix(text):
            text = base_form(text, pos)
            if gloss_word and same_letters(text, gloss_word):
                text = gloss_word
            return text

        rendering = fix(rendering)
        out = []
        for variant in allowed:
            variant = fix(variant)
            # A variant over three words is a reworded passage, not a word
            # choice ("lord of the country positively testified").
            if (not same_letters(variant, rendering) and variant not in out
                    and len(variant.split()) <= MAX_VARIANT_WORDS):
                out.append(variant)
        return rendering, out

    def build(self):
        """Go through every echo and fill self.rows and self.report."""
        book = self.echoes.book_number()
        top = {strongs_key(n): group for group, nums in self.echoes.top.items() for n in nums}
        for echo in self.echoes.echoes:
            key = strongs_key(echo.get("strongs"))
            keepers = echo.get("keep_one_word", {})
            n_keepers = sum(len(codes) for codes in keepers.values())
            kept = "; ".join(f"{label}: {' '.join(codes)}" for label, codes in keepers.items())
            if key is None:
                continue
            if not self.take_all and key not in top:
                continue        # not on the Top findings lists
            if self.take_all and n_keepers < self.min_keepers:
                self.report.append(f"TOO FEW KEEPERS ({n_keepers})        {key}: {kept}")
                continue
            if echo.get("note"):
                self.report.append(f"CHECK FIRST                {key}: {echo['note']}")
                continue
            lemmas = self.finder.lemmas(key)
            if not lemmas:
                self.report.append(f"NO LEMMA FOUND             {key}")
                continue
            chosen = lemmas[0]
            if len(lemmas) > 1:
                counted = sorted(((self.finder.uses_in_book(l["lemma_id"], key, book), l)
                                  for l in lemmas), key=lambda x: -x[0])
                names = ", ".join(f"{l['lemma_id']} {l['translit'] or l['headword']} ({n} uses)"
                                  for n, l in counted)
                if counted[0][0] == 0 or counted[0][0] == counted[1][0]:
                    self.report.append(f"PICK THE LEMMA BY HAND      {key}: {names}")
                    continue
                chosen = counted[0][1]
                self.report.append(f"LEMMA CHOSEN BY USE        {key}: {names}; took {chosen['lemma_id']}")
            lemma_id = chosen["lemma_id"]
            name = chosen["translit"] or chosen["headword"]
            lost = not keepers
            if lost:
                # No translation keeps one word: the gloss is only a start.
                rendering, allowed, check = self._gloss_word(chosen["gloss"]), [], True
            else:
                rendering, allowed, check = self._choose(keepers, chosen["gloss"])
            rendering, allowed = self._dictionary_forms(rendering, allowed, chosen["gloss"],
                                                        self.finder.pos.get(key, ""))
            old = self.finder.existing(lemma_id)
            if old:
                stored = ", ".join(f"'{r['rendering']}' ({r['sense_label']}) [{r['status']}]" for r in old)
                agree = any(rough_stem(r["rendering"].split()[-1]) == rough_stem(rendering.split()[-1])
                            for r in old if r["rendering"].strip())
                self.report.append(
                    f"ALREADY HAS AN ENTRY       {key} {lemma_id} {name}: {stored}, left unchanged"
                    + (" (agrees with the echo)" if agree else f" (the echo suggests '{rendering}')"))
                continue
            reason = (f"Hidden echo in {self.echoes.book}: the same word {echo.get('uses')} times, but the"
                      f" KJV varies its English ({self._kjv_text(echo.get('kjv', {}))}). One English"
                      " word throughout keeps the echo. "
                      + (f"Kept by: {kept}." if kept else
                         "No translation keeps one word; the lexicon gloss is a starting point, so"
                         " choose the word before approving.")
                      + " From translation_prep evaluate.py.")
            self.rows.append({
                "lemma_id": lemma_id, "sense": "main", "category": "word", "tier": "",
                "rendering": rendering, "allowed": "; ".join(allowed),
                "rule": "", "reason": reason, "status": "proposed", "_key": key})
            if lost:
                label = "CHOOSE THE WORD            "
            elif check:
                label = "CHECK THE RENDERING        "
            else:
                label = "PROPOSED                   "
            self.report.append(
                label + f"{key} {lemma_id} {name}: '{rendering}'"
                + (f" (also: {', '.join(allowed)})" if allowed else "")
                + (" - no translation keeps one word; KJV: " + self._kjv_text(echo.get("kjv", {}))
                   if lost else "")
                + (" - the keeping translations use different words" if check and not lost else ""))
        self._add_roots(book, top)

    @staticmethod
    def _gloss_word(gloss):
        """The first word or phrase of a lexicon gloss ('redeem' from
        'redeem; act as kinsman')."""
        return gloss.split(",")[0].split(";")[0].strip().lower()

    def _add_roots(self, book, top):
        """Root echoes: add a rule tying each family's members together,
        and a row for a member that has none yet (unless the glossary
        already has it)."""
        by_key = {row["_key"]: row for row in self.rows}
        for number, root in enumerate(self.echoes.roots):
            members = [strongs_key(n) for n in root.get("strongs", [])]
            wanted = number < self.root_limit or any(m in top for m in members)
            if not wanted:
                continue
            if not root.get("confirmed", True):
                self.report.append(f"ROOT NOT CONFIRMED         {root.get('root')} {' '.join(members)}:"
                                   " linked by Strong's only, not proposed")
                continue
            names = []
            found = []
            for key in members:
                lemmas = self.finder.lemmas(key)
                if not lemmas:
                    continue
                lemma = max(lemmas, key=lambda l: self.finder.uses_in_book(l["lemma_id"], key, book))
                found.append((key, lemma))
                names.append(f"{lemma['translit'] or lemma['headword']} ({key})")
            if not found:
                continue
            where = ("key word of " + ", ".join(root["key_word_of"]) + "; ") if root.get("key_word_of") else ""
            rule = (f"Root echo {root.get('root')}: {', '.join(names)}, {root.get('uses')} uses in"
                    f" {self.echoes.book} ({where}KJV {self._kjv_text(root.get('kjv', {}))})."
                    + (" Keep one English word for every use." if len(found) == 1 else
                       " Keep one English root across these words (verb, noun and so on), so the"
                       " reader hears the family."))
            for key, lemma in found:
                if key in by_key:
                    row = by_key[key]
                    row["rule"] = rule
                    self.report.append(f"ROOT RULE ADDED            {key} {lemma['lemma_id']}: {root.get('root')}")
                    continue
                old = self.finder.existing(lemma["lemma_id"])
                if old:
                    main = next((r for r in old if r["sense_label"] == "main"), None)
                    if main is not None and main["status"] == "proposed" and not main["rule"]:
                        # A proposed entry with no rule yet: the row repeats
                        # it as stored and adds the root rule, so loading
                        # changes the rule only (and the decision log says so).
                        row = {"lemma_id": lemma["lemma_id"], "sense": "main",
                               "category": main["category"], "tier": main["tier"] or "",
                               "rendering": main["rendering"], "allowed": main["allowed_variants"] or "",
                               "rule": rule, "reason": main["reason"] or "",
                               "status": "proposed", "_key": key}
                        self.rows.append(row)
                        by_key[key] = row
                        self.report.append(f"ROOT RULE ADDED TO ENTRY   {key} {lemma['lemma_id']}:"
                                           f" '{main['rendering']}' [proposed] kept, rule added")
                    else:
                        stored = ", ".join(f"'{r['rendering']}' [{r['status']}]" for r in old)
                        self.report.append(f"ROOT MEMBER HAS AN ENTRY   {key} {lemma['lemma_id']}: {stored};"
                                           " left unchanged (approved, or it has a rule already)")
                    continue
                uses = self.finder.uses_in_book(lemma["lemma_id"], key, book)
                if uses < 2:
                    self.report.append(f"ROOT MEMBER USED ONCE      {key} {lemma['lemma_id']}"
                                       f" {lemma['translit'] or lemma['headword']}: no row")
                    continue
                rendering, _ = self._dictionary_forms(self._gloss_word(lemma["gloss"]), [], lemma["gloss"],
                                                      self.finder.pos.get(key, ""))
                row = {"lemma_id": lemma["lemma_id"], "sense": "main", "category": "word", "tier": "",
                       "rendering": rendering, "allowed": "", "rule": rule,
                       "reason": (f"Root echo in {self.echoes.book} (from scripture_motifs_v2 echoes.db"
                                  " via translation_prep). The lexicon gloss is a starting point; choose"
                                  " the word so it matches the rest of the family before approving."),
                       "status": "proposed", "_key": key}
                self.rows.append(row)
                by_key[key] = row
                self.report.append(f"CHOOSE THE WORD (ROOT)     {key} {lemma['lemma_id']}"
                                   f" {lemma['translit'] or lemma['headword']}: '{rendering}'")

    def write(self, out_path):
        """Write the CSV (only when there are rows) and return the report text."""
        if self.rows:
            with open(out_path, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=self.COLUMNS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(self.rows)
        lines = [f"Echoes file: {self.echoes.path} ({self.echoes.book})",
                 f"{len(self.rows)} proposal(s)" + (f" written to {out_path}" if self.rows else ", no CSV written"),
                 ""]
        return "\n".join(lines + self.report) + "\n"


def main():
    parser = argparse.ArgumentParser(
        description="Turn translation_prep hidden echoes into proposed glossary entries (CSV).")
    parser.add_argument("--echoes", required=True, help="<Book>_echoes.json from translation_prep")
    parser.add_argument("--source", required=True, help="path to source_texts.db")
    parser.add_argument("--project", required=True, help="path to project.db (read only)")
    parser.add_argument("--out", required=True, help="CSV file to write")
    parser.add_argument("--all", action="store_true",
                        help="every hidden echo instead of the Top findings lists")
    parser.add_argument("--roots", type=int, default=5,
                        help="root echoes to take from the top of the list (default 5), besides those"
                             " holding a Top findings word")
    parser.add_argument("--min-keepers", type=int, default=2,
                        help="with --all, propose only echoes kept by at least this many translations"
                             " (default 2)")
    args = parser.parse_args()

    builder = BatchBuilder(EchoList(args.echoes), LemmaFinder(args.source, args.project),
                           args.min_keepers, take_all=args.all, roots=args.roots)
    builder.build()
    report = builder.write(args.out)
    report_path = os.path.splitext(args.out)[0] + "_report.txt"
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write(report)
    sys.stdout.write(report)
    print(f"Report written to {report_path}")


if __name__ == "__main__":
    main()
