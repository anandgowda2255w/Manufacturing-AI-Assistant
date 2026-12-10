"""Resolve machine references against FactoryDB's configured machine registry.

No machine names, aliases, or IDs are maintained in Python. The registry is
loaded from the existing FactoryDB-backed analytics catalogue and refreshed
periodically so newly configured machines become resolvable without a code
change. Ambiguous names deliberately do not resolve to an arbitrary machine.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict

from analytics.analytics_engine import get_all_machines
from llm.fuzzy_match import fuzzy_resolve_entity, MIN_FUZZY_TOKEN_LEN


class MachineResolver:
    """Lazy, case-insensitive resolver backed only by FactoryDB configuration."""

    def __init__(self, refresh_seconds: float = 30.0, clock=time.monotonic):
        self._machines: list[dict] | None = None
        self._aliases: dict[str, set[str]] = {}
        self._machine_by_id: dict[str, dict] = {}
        self._fuzzy_canonical_map: dict[str, set[str]] = {}
        self._refresh_seconds = max(0.0, float(refresh_seconds))
        self._clock = clock
        self._loaded_at = float("-inf")

    @staticmethod
    def _key(raw: str) -> str:
        value = re.sub(r"\bmachine\b", " ", str(raw or ""), flags=re.IGNORECASE)
        return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))

    @staticmethod
    def _tokens(raw: str) -> list[str]:
        """Letter-run / digit-run tokens, so "VC-38", "VC38" and "vc 38" are identical.

        Digit runs are compared by value ("NOVA-02" == "NOVA-2"); leading zeros are not significant.
        """
        return [t.lstrip("0") or "0" if t.isdigit() else t
                for t in re.findall(r"[a-z]+|\d+", str(raw or "").casefold())]

    @staticmethod
    def name_variants(name: str) -> list[str]:
        """The configured name plus the names it is written as.

        FactoryDB names such as ``NOVA-02(SR-32)`` carry a second designation in parentheses; operators
        say "NOVA-02" or "SR-32". Variants come only from the configured name itself (no hardcoding).
        """
        name = str(name or "").strip()
        variants = [name]
        inner = re.findall(r"\(([^()]*)\)", name)
        outer = re.sub(r"\([^()]*\)", " ", name).strip()
        if inner and outer:
            variants.append(outer)
        variants += [v.strip() for v in inner if v.strip()]
        return [v for i, v in enumerate(variants) if v and v not in variants[:i]]

    @classmethod
    def _name_regex(cls, name: str):
        tokens = cls._tokens(name)
        if not tokens:
            return None
        body = r"[\s_\-./]*".join(("0*" + re.escape(t)) if t.isdigit() else re.escape(t) for t in tokens)
        return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.IGNORECASE)

    def find_in_text(self, text: str) -> list[str]:
        """See :func:`find_machine_names`; uses this resolver's loaded registry."""
        self._load()
        return find_machine_names(text, self._machines or [])

    def refresh(self, force: bool = False) -> None:
        now = self._clock()
        if not force and self._machines is not None and now - self._loaded_at < self._refresh_seconds:
            return

        # If the data source is unavailable, let its controlled source error
        # propagate. An empty/fabricated catalogue would create false matches.
        machines = get_all_machines()
        by_id: dict[str, dict] = {}
        aliases: dict[str, set[str]] = defaultdict(set)
        fuzzy: dict[str, set[str]] = defaultdict(set)
        for source in machines:
            machine_id = str(source.get("machine_id") or "").strip()
            machine_name = str(source.get("machine_name") or "").strip()
            if not machine_id or not machine_name:
                continue
            machine = {**source, "machine_id": machine_id, "machine_name": machine_name}
            # Case-insensitive duplicate IDs are not safe to resolve.
            key_id = machine_id.casefold()
            if key_id in by_id and by_id[key_id]["machine_id"] != machine_id:
                continue
            by_id[key_id] = machine
            canonical = machine_id
            for name in (machine_id, *self.name_variants(machine_name)):
                key = self._key(name)
                if key:
                    aliases[key].add(canonical)
                    fuzzy[canonical].add(key)

        self._machines = list(by_id.values())
        self._machine_by_id = by_id
        self._aliases = dict(aliases)
        self._fuzzy_canonical_map = dict(fuzzy)
        self._loaded_at = now

    def _load(self):
        self.refresh()

    def all_machines(self) -> list[dict]:
        """Return the current FactoryDB-configured reportable machine catalogue."""
        self._load()
        return [dict(machine) for machine in (self._machines or [])]

    def resolve(self, raw: str) -> str | None:
        """Return a uniquely configured machine ID, or None when unknown/ambiguous."""
        if not raw:
            return None
        self._load()
        key = self._key(raw)
        matches = self._aliases.get(key, set())
        if len(matches) == 1:
            return next(iter(matches))


        words = key.split()
        if not words:
            return None
        # Whole-token comparison only: substring tests let "vc 3" match "vc 38".
        partial = {
            machine["machine_id"] for machine in (self._machines or [])
            if any(self._tokens(" ".join(words)) == self._tokens(v)
                   for v in self.name_variants(machine["machine_name"]))
        } or {
            machine["machine_id"] for machine in (self._machines or [])
            if all(word in self._tokens(machine["machine_name"]) for word in self._tokens(" ".join(words)))
        }
        if not partial:
            partial = {
                machine_id for alias, ids in self._aliases.items()
                if all(word in alias.split() for word in words) for machine_id in ids
            }
        if len(partial) == 1:
            return next(iter(partial))
        if partial:
            return None

        # spelling tolerance for the letters only - a different number is a different machine ("VC-99" is not VC-9)
        if len(key) >= MIN_FUZZY_TOKEN_LEN:
            fuzzy_id, _candidates = fuzzy_resolve_entity(key, self._fuzzy_canonical_map)
            if fuzzy_id and self._same_numbers(key, fuzzy_id):
                return fuzzy_id
        return None

    def _same_numbers(self, raw: str, machine_id: str) -> bool:
        """True when ``raw`` carries exactly the numbers of the machine's name (or has none): "hturn65" may be
        H-TURN65, but "VC-99" is never VC-9."""
        wanted = [int(t) for t in self._tokens(raw) if t.isdigit()]
        if not wanted:
            return True
        machine = self._machine_by_id.get(str(machine_id).casefold()) or {}
        names = (machine.get("machine_name") or "", machine.get("machine_id") or "")
        return any([int(t) for t in self._tokens(n) if t.isdigit()] == wanted for n in names)

    def get_ambiguous_matches(self, raw: str) -> list[dict]:
        if not raw:
            return []
        self._load()
        key = self._key(raw)
        exact_ids = self._aliases.get(key, set())
        candidate_ids = set(exact_ids)
        if not candidate_ids:
            words = key.split()
            candidate_ids = {
                machine["machine_id"] for machine in (self._machines or [])
                if words and all(word in self._tokens(machine["machine_name"]) for word in words)
            }
        # Spelling tolerance is for the letters only: the number identifies the machine, so "VC-99" is
        # never offered as a near match for VC-9 (it is reported as unknown).
        if not candidate_ids and len(key) >= MIN_FUZZY_TOKEN_LEN:
            _matched, candidate_ids = fuzzy_resolve_entity(key, self._fuzzy_canonical_map)
            candidate_ids = {mid for mid in candidate_ids if self._same_numbers(key, mid)}
        return [dict(self._machine_by_id[mid.casefold()]) for mid in sorted(candidate_ids)
                if mid.casefold() in self._machine_by_id]

    def get_display_name(self, machine_id: str) -> str:
        """The machine's configured name - what users see in answers, tables, charts and reports. The internal
        FactoryDB ID is added only when another machine has the same name, so the two can still be told apart."""
        self._load()
        machine = self._machine_by_id.get(str(machine_id or "").casefold())
        if not machine:
            return str(machine_id)
        name = machine["machine_name"]
        same_name = sum(1 for m in (self._machines or [])
                        if str(m["machine_name"]).strip().casefold() == str(name).strip().casefold())
        return f"{name} ({machine['machine_id']})" if same_name > 1 else name

    def get_name(self, machine_id: str) -> str:
        self._load()
        machine = self._machine_by_id.get(str(machine_id or "").casefold())
        return machine["machine_name"] if machine else str(machine_id)

    _NAME_LIKE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]+(?:-[A-Za-z]+)?)[\s_\-./]*(\d{1,4})(?![A-Za-z0-9])")
    # a word written right after "machine", "of", "for", "called" or "named" (letters first, may hold - _ . /)
    # a name after "machine", "of", "for", "called", "named" - or after a list separator ("HMC-2, ABC-1 and QQ-5")
    _EXPLICIT_REF = re.compile(
        r"(?:\b(?:machines?|of|for|called|named|and|or|vs|versus|with)\s+|[,&]\s*)"
        r"(?=([A-Za-z][A-Za-z0-9]*(?:[-_./][A-Za-z0-9]+)*)(?![A-Za-z0-9]))",
        re.I)
    # letter+digit words that are periods, shifts, rankings, programs or orders, never machine names
    _NOT_A_MACHINE = re.compile(
        r"^(?:q[1-4]|h[12]|fy\d{2,4}|w\d{1,2}|wk\d{1,2}|(?:shift|week|day|month|year|top|last|past|next|alarm|"
        r"order|program|prg|o|p|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|[a-z]+day|[a-z]+ber|"
        r"january|february|march|april|june|july|august)[-_./]?\d+)$", re.I)

    def unknown_names(self, text: str) -> list[tuple[str, str | None]]:
        """Machine names written in ``text`` that match no configured machine exactly: [(as written, closest name)].

        A word counts as a machine name only when it is written like one of the configured names - the same
        letters before the number (CY-9 next to CY-52, VC-39 next to VC-9) - so "shift 2" or "top 3" are never
        reported. Case, spaces, hyphens and leading zeros do not matter (hmc2 == HMC -2); a near miss is never
        treated as the machine it resembles."""
        self._load()
        machines = self._machines or []
        prefixes: dict[str, list[str]] = defaultdict(list)
        for machine in machines:
            for name in (machine["machine_id"], *self.name_variants(machine["machine_name"])):
                toks = self._tokens(name)
                letters = "".join(t for t in toks[:next((i for i, t in enumerate(toks) if t.isdigit()), len(toks))])
                if letters:
                    prefixes[letters].append(machine["machine_name"])
        known_spans = []
        for machine in machines:
            for variant in self.name_variants(machine["machine_name"]):
                rx = self._name_regex(variant)
                if rx:
                    known_spans += [(m.start(), m.end()) for m in rx.finditer(text or "")]
        found, found_spans = [], []
        for match in self._NAME_LIKE.finditer(text or ""):
            if any(s < match.end() and match.start() < e for s, e in known_spans):
                continue                                         # a configured name (or part of one)
            letters = "".join(self._tokens(match.group(1)))
            if letters not in prefixes:
                continue                                         # not written like a machine name
            written = match.group(0).strip()
            if self._aliases.get(self._key(written)):
                continue                                         # an exact machine ID or alias
            number = int(match.group(2))

            def distance(name):
                digits = [int(t) for t in self._tokens(name) if t.isdigit()]
                return abs(digits[0] - number) if digits else 10 ** 6
            closest = min(prefixes[letters], key=distance) if prefixes[letters] else None
            if written not in [w for w, _ in found]:
                found.append((written, closest))
            found_spans.append((match.start(), match.end()))
        # Handling machine status when machine name doesn't exist
        for match in self._EXPLICIT_REF.finditer(text or ""):
            start, end = match.span(1)
            written = match.group(1)
            if (any(s < end and start < e for s, e in known_spans + found_spans)
                    or not re.search(r"\d", written) or self._NOT_A_MACHINE.match(written)):
                continue
            if self.resolve(written) or self._aliases.get(self._key(written)):
                continue                                         # an exact machine ID or alias
            if written.casefold() not in [w.casefold() for w, _ in found]:
                found.append((written, None))
            found_spans.append((start, end))
        return found

    # "VC machines", "the TC family/group/series", "all VC", "every TC": the whole family, not one machine
    _FAMILY_NAMED = re.compile(r"\b([A-Za-z]+?)s?[\s-]*(?:machines|family|group|series)\b", re.I)
    _FAMILY_ALL = re.compile(r"\b(?:all|every|each)\s+(?:of\s+)?(?:the\s+)?([A-Za-z]+?)s?\b(?![\s\-_./]*\d)", re.I)
    # several families listed before one family word: "TC and VC machines", "tc, vc & vtl machine", "all TC and VC"
    _FAMILY_LIST = re.compile(
        r"\b((?:[A-Za-z]+\s*(?:,\s*(?:and\s+)?|\band\b\s*|&\s*))+[A-Za-z]+?)s?[\s-]*"
        r"(?:machines?|families|family|groups?|series)\b(?![\s\-_./]*\d)", re.I)
    _FAMILY_ALL_LIST = re.compile(
        r"\b(?:all|every|each)\s+(?:of\s+)?(?:the\s+)?((?:[A-Za-z]+\s*(?:,\s*(?:and\s+)?|\band\b\s*|&\s*))+[A-Za-z]+)"
        r"\b(?![\s\-_./]*\d)", re.I)

    def family(self, prefix: str) -> list[dict]:
        """Machines whose name starts with the letters ``prefix`` (VC -> VC-9, VC-37, ...); [] when fewer than two
        machines share it (one machine is not a family)."""
        self._load()
        want = str(prefix or "").casefold()
        members = [dict(m) for m in (self._machines or [])
                   if (toks := self._tokens(m["machine_name"])) and toks[0].casefold() == want and not want.isdigit()]
        return members if len(members) >= 2 else []

    def family_in_text(self, text: str) -> tuple[str, list[dict]] | None:
        """(prefix as configured, members) when ``text`` asks for a machine family as a group ("VC machines",
        "all TC"); several listed families give their combined members ("TC and VC machines" -> ("TC and VC", ...)).
        None otherwise. A bare prefix ("status of VC") is not a family request: it is ambiguous."""
        for rx in (self._FAMILY_LIST, self._FAMILY_ALL_LIST):
            for match in rx.finditer(text or ""):
                names = [w for w in re.split(r"\s*(?:,|\band\b|&)\s*", match.group(1), flags=re.I) if w]
                groups = []
                for w in names:
                    members = self.family(re.sub(r"s$", "", w, flags=re.I)) or self.family(w)
                    if not members and (single := self.resolve(w)):      # "HMC and VC machines": HMC is one machine
                        members = [dict(self._machine_by_id[single.casefold()])]
                    if members:
                        groups.append(members)
                if len(groups) >= 2 and any(len(g) >= 2 for g in groups):
                    shown = [re.match(r"[A-Za-z]+", g[0]["machine_name"]).group(0) for g in groups]
                    label = ", ".join(shown[:-1]) + " and " + shown[-1]
                    members = list({m["machine_id"]: m for g in groups for m in g}.values())
                    return label, members
        for rx in (self._FAMILY_NAMED, self._FAMILY_ALL):
            for match in rx.finditer(text or ""):
                members = self.family(match.group(1))
                if members:
                    shown = re.match(r"[A-Za-z]+", members[0]["machine_name"]).group(0)
                    return shown, members
        return None

    def id_from_name_or_id(self, raw: str) -> tuple[str | None, list[dict]]:
        machine_id = self.resolve(raw)
        if machine_id:
            return machine_id, []
        return None, self.get_ambiguous_matches(raw)



def find_machine_names(text: str, machines: list[dict]) -> list[str]:
    """Machines whose configured NAME appears in ``text`` (registry-driven, no hardcoding).

    * Token-boundary matching: "VC-3" never matches inside "VC-38".
    * Separators are optional/flexible: "VC-38", "VC38" and "vc 38" are the same name.
    * Overlapping candidates resolve longest-first, so a machine whose name is a prefix of
      another's is not reported alongside it.
    * A name shared by several machines is ambiguous and never resolved arbitrarily.
    Returns canonical machine IDs in order of appearance.
    """
    owners: dict = defaultdict(set)
    for machine in machines:
        for variant in MachineResolver.name_variants(machine.get("machine_name")):
            toks = tuple(MachineResolver._tokens(variant))
            if toks:
                owners[toks].add(machine["machine_id"])
    spans = []
    for toks, ids in owners.items():
        if len(ids) != 1:
            continue
        rx = MachineResolver._name_regex(" ".join(toks))
        for m in rx.finditer(text or ""):
            spans.append((m.start(), m.end(), next(iter(ids))))
    spans.sort(key=lambda sp: (-(sp[1] - sp[0]), sp[0]))
    taken, chosen = [], []
    for start, end, mid in spans:
        if any(start < e and st < end for st, e in taken):
            continue
        taken.append((start, end))
        chosen.append((start, mid))
    found: list[str] = []
    for _start, mid in sorted(chosen):
        if mid not in found:
            found.append(mid)
    return found

_resolver: MachineResolver | None = None


def get_resolver() -> MachineResolver:
    global _resolver
    if _resolver is None:
        _resolver = MachineResolver()
    return _resolver
